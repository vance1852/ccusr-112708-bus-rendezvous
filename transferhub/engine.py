"""转乘保留与实际发车协调的事件引擎。

引擎按接收顺序吃设备帧，维护车辆、泊位、实靠轮次、转乘组与等待令的
事实状态，并在事实之上给出：

* 某车当前能接哪些组、各有什么泊位/坡板/席位/发车间隔阻塞；
* 某转乘申请的全程追踪（去了哪班、缺证区间、下一站引导）；
* 等待令在站台改发或 headway 受限时还能否兑现。

设计约定：

* 车门/坡板动作号只在同一实靠轮次内有效，换泊位后的旧轮次补报标 stale；
* 设备失联期间不推定任何上车，补报帧按原 captured 时刻归位并标记 backfill；
* 只有实靠关闭且证据完整（在线离站，或失联后补报齐）才能证实“没上原车”，
  否则给出需要现场核对的人数区间；
* 席位按当前实靠轮次的有效上车计数，已兑现的历史轮次不占新车名额。
"""
from __future__ import annotations

from .model import (
    DOOR_OPEN,
    RAMP_DOWN,
    LINK_OFFLINE,
    LINK_ONLINE,
    ActionEvent,
    ArrivalFact,
    AuditEntry,
    BoardEvidence,
    Berth,
    Docking,
    GroupState,
    HeadwayGuard,
    Hold,
    VehicleSpec,
)
from .wire import decode_frame

# 阻塞原因码
BERTH_NOT_ACCESSIBLE = "BERTH_NOT_ACCESSIBLE"   # 泊位不具备无障碍条件
RAMP_NOT_CONFIRMED = "RAMP_NOT_CONFIRMED"       # 需坡板但未见本轮放下
DOOR_NOT_OPEN = "DOOR_NOT_OPEN"                 # 本轮没有有效开门动作
NO_ACTIVE_DOCKING = "NO_ACTIVE_DOCKING"         # 车辆没有未关闭的实靠
DOCKING_NOT_MATCHED = "DOCKING_NOT_MATCHED"     # 实靠号对不上
FIRST_ARRIVAL_UNPROVEN = "FIRST_ARRIVAL_UNPROVEN"  # 首班到站事实未核对
HEADWAY_TOO_SHORT = "HEADWAY_TOO_SHORT"         # 推算发车间隔低于下限
INSUFFICIENT_SEATS = "INSUFFICIENT_SEATS"       # 席位不足
ATOMIC_CANNOT_SPLIT = "ATOMIC_CANNOT_SPLIT"     # 不可拆分组凑不满整车
WINDOW_EXPIRED = "WINDOW_EXPIRED"               # 超过最大转乘时长
HOLD_NOT_CONFIRMED = "HOLD_NOT_CONFIRMED"       # 车端未确认等待
BOARD_AFTER_DEPART = "BOARD_AFTER_DEPART"       # 上车时刻晚于离站
COUNT_EXCEEDS_GROUP = "COUNT_EXCEEDS_GROUP"     # 累计上车超过申请人数
BERTH_REASSIGNED = "BERTH_REASSIGNED"           # 站台在轮次未关时改发他车


class HubEngine:
    def __init__(self, profile: dict):
        self.profile = profile
        self.wire_fields = profile["wire_fields"]
        rules = profile["rules"]
        self.min_headway_s = rules["min_headway_s"]
        self.max_hold_s = rules["max_hold_s"]
        self.max_transfer_s = rules["max_transfer_s"]

        self.vehicles: dict[str, VehicleSpec] = {
            vid: VehicleSpec(
                vid=vid,
                route=spec["route"],
                ramp=spec.get("ramp", False),
                seats=spec.get("seats"),
            )
            for vid, spec in profile["vehicles"].items()
        }
        self.berths: dict[str, Berth] = {
            name: Berth(name=name, accessible=spec["accessible"])
            for name, spec in profile["berths"].items()
        }
        self.groups: dict[str, GroupState] = {}
        self.dockings: dict[str, Docking] = {}
        self.vehicle_dockings: dict[str, list[str]] = {}
        self.arrivals: list[ArrivalFact] = []
        self.headways: list[HeadwayGuard] = []
        self.audits: list[AuditEntry] = []
        self.queries: list[tuple[int, str]] = []

        self.link: dict[str, str] = {}
        self._offline_intervals: dict[str, list[list[int]]] = {}
        self.clock = 0

    # ------------------------------------------------------------------ 入口
    def ingest(self, frame: dict) -> None:
        """处理一帧原始设备消息（含重复帧，重复帧也会留痕）。"""
        ev = decode_frame(frame, self.wire_fields)
        ev["type"] = frame["type"]
        self.clock = max(self.clock, frame["received"])
        handler = getattr(self, f"_on_{ev['type']}", None)
        if handler is None:  # pragma: no cover - 协议与 profile 同步
            raise ValueError(f"未知消息类型 {ev['type']}")
        handler(ev, frame)

    # ------------------------------------------------------------- 消息处理
    def _on_transfer(self, ev, frame):
        kind = ev["群组"]
        atomic = self.profile["group_policy"][kind] == "atomic"
        self.groups[ev["转乘号"]] = GroupState(
            transfer_id=ev["转乘号"],
            group_kind=kind,
            headcount=ev["人数"],
            wheelchair=ev["需要坡板"] == "wheelchair",
            first_vehicle=ev["首班"],
            atomic=atomic,
            created_received=frame["received"],
        )

    def _on_assign(self, ev, frame):
        berth = self.berths[ev["泊位"]]
        vehicle = ev["车辆"]
        if berth.assigned and berth.assigned != vehicle and berth.active_docking:
            self._audit(frame, "warning", BERTH_REASSIGNED,
                        f"{berth.name} 尚有未关闭实靠 {berth.active_docking}，改发 {vehicle}",
                        {"berth": berth.name, "old": berth.assigned, "new": vehicle})
        berth.assigned = vehicle
        berth.assignments.append((frame["captured"], vehicle))

    def _on_dock(self, ev, frame):
        vid, berth_name, docking_id = ev["车辆"], ev["泊位"], ev["实靠号"]
        if docking_id in self.dockings:
            self._audit(frame, "warning", DOCKING_NOT_MATCHED,
                        f"实靠号 {docking_id} 重复报到", {"vehicle": vid})
            return
        berth = self.berths[berth_name]
        if berth.assigned and berth.assigned != vid:
            self._audit(frame, "warning", DOCKING_NOT_MATCHED,
                        f"{vid} 靠 {berth_name}，但该泊位当前指派给 {berth.assigned}",
                        {"vehicle": vid, "berth": berth_name})
        docking = Docking(
            docking_id=docking_id, vehicle=vid, berth=berth_name,
            dock_captured=frame["captured"],
        )
        self.dockings[docking_id] = docking
        self.vehicle_dockings.setdefault(vid, []).append(docking_id)
        berth.active_docking = docking_id

    def _on_door(self, ev, frame):
        self._note_link_if_needed(ev["车辆"], frame)
        self._record_action("door_events", ev["车辆"], ev["动作号"], ev["状态"], frame)

    def _on_ramp(self, ev, frame):
        self._note_link_if_needed(ev["车辆"], frame)
        self._record_action("ramp_events", ev["车辆"], ev["动作号"], ev["状态"], frame)

    def _on_link(self, ev, frame):
        vid = frame["source"]
        state = ev["连接态"]
        if state == LINK_OFFLINE:
            self.link[vid] = LINK_OFFLINE
            self._offline_intervals.setdefault(vid, []).append([frame["captured"], None])
            self._audit(frame, "info", "LINK_OFFLINE", f"{vid} 车载失联", {"vehicle": vid})
        elif state == LINK_ONLINE:
            self._mark_online(vid, frame["captured"])
            self._audit(frame, "info", "LINK_ONLINE", f"{vid} 恢复连接", {"vehicle": vid})

    def _on_arrival(self, ev, frame):
        vid, docking_id, alighting = ev["车辆"], ev["实靠号"], ev["下车人数"]
        docking = self.dockings.get(docking_id)
        fact = ArrivalFact(
            vehicle=vid, docking_id=docking_id, alighting=alighting,
            captured=frame["captured"],
        )
        if docking is None or docking.vehicle != vid:
            fact.matched = False
            fact.note = "到站事实没有对应的实靠记录"
            self._audit(frame, "warning", DOCKING_NOT_MATCHED, fact.note,
                        {"vehicle": vid, "docking": docking_id})
        else:
            fact.matched = True
        self.arrivals.append(fact)

    def _on_depart(self, ev, frame):
        vid, docking_id = ev["车辆"], ev["实靠号"]
        docking = self.dockings.get(docking_id)
        if docking is None or docking.vehicle != vid:
            self._audit(frame, "warning", DOCKING_NOT_MATCHED,
                        f"离站帧实靠号 {docking_id} 与 {vid} 不符", {})
            return
        if docking.berth != ev["泊位"]:
            self._audit(frame, "warning", DOCKING_NOT_MATCHED,
                        f"离站泊位 {ev['泊位']} 与实靠泊位 {docking.berth} 不符", {})
        docking.depart_captured = frame["captured"]
        docking.offline_at_depart = self._is_offline_at(vid, frame["captured"])
        berth = self.berths[docking.berth]
        if berth.active_docking == docking_id:
            berth.active_docking = None
        self._audit(frame, "info", "DEPART",
                    f"{vid} 离站（{docking_id}）",
                    {"offline": docking.offline_at_depart})
        # 驾驶端可能没看到等待令就按原时限离站：等待令先挂 broken，
        # 后续若补报证实已上车再回补兑现情况。
        for group in self.groups.values():
            for hold in group.holds:
                if hold.vehicle == vid and hold.state in ("proposed", "confirmed"):
                    was_confirmed = hold.state == "confirmed"
                    hold.state = "broken"
                    reason = ("车端已确认等待但车辆仍离站" if was_confirmed
                              else "驾驶端未见等待决定，车辆按原时限离站")
                    hold.note = f"车辆于 {docking.depart_captured}s 离站，{reason}"
        self._try_settle(docking, frame)
        self._check_headway_against(docking, frame)

    def _on_hold(self, ev, frame):
        vid, tid, deadline = ev["车辆"], ev["转乘号"], ev["截至秒"]
        group = self.groups.get(tid)
        if group is None:
            self._audit(frame, "warning", HOLD_NOT_CONFIRMED,
                        f"等待令引用未知转乘组 {tid}", {})
            return
        over_max = deadline - frame["received"] > self.max_hold_s
        hold = Hold(
            vehicle=vid, transfer_id=tid, deadline=deadline,
            created_received=frame["received"], over_max=over_max,
        )
        latest = self._latest_docking(vid)
        if latest is not None and latest.closed:
            hold.state = "broken"
            hold.note = "等待令到达时车辆已离站，驾驶端不可能看到该决定"
        if over_max:
            hold.note = (hold.note + "；" if hold.note else "") + \
                f"等待 {deadline - frame['received']}s 超过 max_hold_s={self.max_hold_s}"
        group.holds.append(hold)

    def _on_confirm(self, ev, frame):
        self._note_link_if_needed(ev["车辆"], frame)
        vid, tid = ev["车辆"], ev["转乘号"]
        group = self.groups.get(tid)
        hold = self._find_hold(vid, tid)
        if hold is None:
            self._audit(frame, "warning", HOLD_NOT_CONFIRMED,
                        f"收到 {vid} 对 {tid} 的等待确认，但没有对应等待令", {})
            return
        hold.confirmed_at = frame["captured"]
        if hold.state == "broken":
            # 离站前形成、离站后才补达的确认：回正确认事实，但等待仍无法兑现
            latest = self._latest_closed_docking(vid)
            if latest is not None and frame["captured"] <= latest.depart_captured:
                hold.note = (
                    f"车辆于 {latest.depart_captured}s 离站；车端已于 {frame['captured']}s "
                    "确认等待，但确认在离站后才补达，等待事实上无法兑现"
                )
            else:
                note = "确认补报晚于离站，等待事实上无法兑现"
                if note not in hold.note:
                    hold.note = (hold.note + "；" if hold.note else "") + note
            self._audit(frame, "warning", HOLD_NOT_CONFIRMED,
                        f"{vid} 对 {tid} 的等待确认在离站后才形成", {})
            return
        hold.state = "confirmed"

    def _on_board(self, ev, frame):
        self._note_link_if_needed(ev["车辆"], frame)
        tid, vid, count, docking_id = ev["转乘号"], ev["车辆"], ev["人数"], ev["实靠号"]
        group = self.groups.get(tid)
        docking = self.dockings.get(docking_id)
        backfill = self._is_backfill(vid, frame["captured"])
        valid = True
        notes = []
        if group is None:
            valid = False
            notes.append("未知转乘组")
        if docking is None or docking.vehicle != vid:
            valid = False
            notes.append(f"实靠号 {docking_id} 与车辆 {vid} 对不上")
        elif docking.closed and frame["captured"] > docking.depart_captured:
            valid = False
            notes.append("上车时刻晚于离站时刻")
        if group is not None and group.boarded_total + count > group.headcount:
            valid = False
            notes.append(f"累计上车 {group.boarded_total + count} 超过申请 {group.headcount} 人")
        evidence = BoardEvidence(
            transfer_id=tid, vehicle=vid, count=count, docking_id=docking_id,
            captured=frame["captured"], arrival=frame["arrival"],
            backfill=backfill, valid=valid, note="；".join(notes),
        )
        if docking is not None:
            docking.boardings.append(evidence)
        if group is not None:
            group.boardings.append(evidence)
        if valid:
            audit_code = "BOARD"
        elif docking is None or docking.vehicle != vid:
            audit_code = DOCKING_NOT_MATCHED
        elif docking.closed and frame["captured"] > docking.depart_captured:
            audit_code = BOARD_AFTER_DEPART
        else:
            audit_code = COUNT_EXCEEDS_GROUP
        self._audit(frame, "info" if valid else "warning", audit_code,
                    f"{tid} 在 {vid} 上车 {count} 人"
                    + ("（补报）" if backfill else "")
                    + (f"：{evidence.note}" if notes else ""),
                    {"valid": valid, "backfill": backfill})
        # 回补到达后重新判定等待令兑现与缺证状态
        if docking is not None:
            self._refresh_hold_after_board(group, docking)
            self._try_settle(docking, frame)

    def _on_headway(self, ev, frame):
        route, next_stop, last_depart = ev["线路"], ev["下一站"], ev["最近离站秒"]
        travel = self.profile["routes_travel_s"][route].get(f"HUB_to_{next_stop}")
        if travel is None:
            self._audit(frame, "warning", HEADWAY_TOO_SHORT,
                        f"缺少 HUB 到 {next_stop} 的运行时长配置", {})
            return
        guard = HeadwayGuard(
            route=route, next_stop=next_stop, last_depart=last_depart,
            captured=frame["captured"],
            min_hub_depart=last_depart + self.min_headway_s - travel,
            travel_s=travel,
        )
        self.headways.append(guard)
        self._audit(frame, "info", "HEADWAY",
                    f"{route} 到 {next_stop} 最近离站 {last_depart}s，"
                    f"HUB 最早发车 {guard.min_hub_depart}s", {})
        for docking in self.dockings.values():
            if docking.vehicle and self.vehicles[docking.vehicle].route == route:
                self._check_headway_against(docking, frame)

    def _on_ask(self, ev, frame):
        self.queries.append((frame["received"], ev["转乘号"]))

    # ------------------------------------------------------------- 事实工具
    def _record_action(self, attr, vid, seq, state, frame):
        docking = self._docking_active_at(vid, frame["captured"])
        stale = False
        note = ""
        if docking is None:
            docking = self._latest_docking(vid)
            stale = True
            note = "旧轮次动作补报：车辆当前没有未关闭实靠"
        else:
            prior = getattr(docking, attr)
            if any(e.seq == seq for e in prior):
                stale = True
                note = f"动作号 {seq} 在实靠 {docking.docking_id} 内重复，按重复帧留痕"
            elif any(
                seq in {e.seq for e in getattr(d, attr)}
                for d in (self.dockings[i] for i in self.vehicle_dockings.get(vid, ()))
                if d is not docking
            ):
                # 动作号在该车更早的实靠轮次出现过：旧设备一轮动作号，换轮次即失效
                stale = True
                note = (f"动作号 {seq} 属于 {vid} 更早的实靠轮次，"
                        f"不计入 {docking.docking_id}")
        if docking is None:
            self._audit(frame, "warning", DOCKING_NOT_MATCHED,
                        f"{vid} 的动作 {seq} 找不到任何实靠轮次", {})
            return
        event = ActionEvent(
            seq=seq, state=state, captured=frame["captured"],
            arrival=frame["arrival"], stale=stale,
        )
        getattr(docking, attr).append(event)
        if stale:
            self._audit(frame, "warning", "STALE_ACTION",
                        f"{vid} 动作 {seq}={state} 不计入 {docking.docking_id}：{note}", {})

    def _latest_docking(self, vid: str) -> Docking | None:
        ids = self.vehicle_dockings.get(vid)
        return self.dockings[ids[-1]] if ids else None

    def _docking_active_at(self, vid: str, captured: int) -> Docking | None:
        """返回现场时刻仍在进行中的实靠；已关闭的轮次不再接受有效动作。"""
        for docking_id in reversed(self.vehicle_dockings.get(vid, ())):
            docking = self.dockings[docking_id]
            if docking.dock_captured <= captured and not docking.closed:
                return docking
        return None

    def _note_link_if_needed(self, vid, frame):
        """收到车端数据帧本身说明链路已通（资料里可能没有显式 online 帧）。"""
        if self.link.get(vid) == LINK_OFFLINE:
            # 区间按现场时刻闭合：captured 早于闭合时刻的帧属于离线期补报
            self._mark_online(vid, frame["captured"])
            self._audit(frame, "info", "LINK_ONLINE",
                        f"{vid} 凭数据帧恢复连接", {"vehicle": vid})

    def _mark_online(self, vid, at_time):
        self.link[vid] = LINK_ONLINE
        for interval in reversed(self._offline_intervals.get(vid, [])):
            if interval[1] is None:
                interval[1] = at_time
                break

    def _is_offline_at(self, vid, captured) -> bool:
        return any(
            start <= captured and (end is None or captured <= end)
            for start, end in self._offline_intervals.get(vid, ())
        )

    def _is_backfill(self, vid, captured) -> bool:
        return self._is_offline_at(vid, captured)

    def _find_hold(self, vid, tid) -> Hold | None:
        group = self.groups.get(tid)
        if group is None:
            return None
        for hold in reversed(group.holds):
            if hold.vehicle == vid:
                return hold
        return None

    def _audit(self, frame, level, code, message, data):
        self.audits.append(AuditEntry(
            arrival=frame["arrival"], captured=frame["captured"],
            level=level, code=code, message=message, data=dict(data),
        ))

    # ----------------------------------------------------- 等待令与缺证核算
    def _refresh_hold_after_board(self, group: GroupState | None, docking: Docking):
        if group is None:
            return
        for hold in group.holds:
            if hold.vehicle != docking.vehicle:
                continue
            aboard = sum(
                b.count for b in group.boardings
                if b.valid and b.vehicle == docking.vehicle
            )
            if aboard >= group.headcount and hold.state in ("confirmed", "proposed", "broken"):
                hold.state = "fulfilled"
                hold.note = (hold.note + "；" if hold.note else "") + "补报证实全组已上车"

    def _try_settle(self, docking: Docking, frame):
        """实靠关闭后，在证据完整时落实“谁没上原车”。"""
        if not docking.closed or docking.settled:
            return
        if docking.offline_at_depart and self.link.get(docking.vehicle) != LINK_ONLINE:
            # 仍失联：不能把动作接收当成已完成上车，先立缺证区间等待补交
            docking.settled = False
            route = self.vehicles[docking.vehicle].route
            for group in self.groups.values():
                if group.pending and self.target_route(group) == route:
                    self._recompute_spill(group, frame)
            return
        docking.settled = True
        route = self.vehicles[docking.vehicle].route
        for group in self.groups.values():
            if group.pending and self.target_route(group) == route:
                self._recompute_spill(group, frame)
            else:
                impacted = any(h.vehicle == docking.vehicle for h in group.holds) or any(
                    b.docking_id == docking.docking_id for b in group.boardings
                )
                if impacted and group.pending:
                    self._recompute_spill(group, frame)

    def _recompute_spill(self, group: GroupState, frame):
        # 与该组转乘目标线路相关、且已经关闭的实靠：任一证据未齐即缺证
        target_route = self.target_route(group)
        closed_vids = {
            vid for vid, spec in self.vehicles.items()
            if spec.route == target_route
            and self._latest_closed_docking(vid) is not None
        }
        relevant_vids = closed_vids | {h.vehicle for h in group.holds} | {
            b.vehicle for b in group.boardings
        }
        unsettled = [
            vid for vid in relevant_vids
            if (d := self._latest_closed_docking(vid)) is not None and not d.settled
        ]
        pending = group.pending
        if unsettled:
            group.uncertain_range = (0, pending)
            group.uncertain_note = (
                f"车辆 {','.join(unsettled)} 失联离站且证据未齐，"
                f"需现场核对 0~{pending} 人是否已上原车"
            )
            self._audit(frame, "warning", "EVIDENCE_GAP",
                        f"{group.transfer_id} 缺证区间 0~{pending} 人", {})
        else:
            group.proven_spill = max(group.proven_spill, pending)
            group.uncertain_range = None
            group.uncertain_note = ""

    def _latest_closed_docking(self, vid) -> Docking | None:
        for docking_id in reversed(self.vehicle_dockings.get(vid, ())):
            docking = self.dockings[docking_id]
            if docking.closed:
                return docking
        return None

    # ------------------------------------------------------------- headway
    def _headway_guard(self, route: str) -> HeadwayGuard | None:
        guards = [g for g in self.headways if g.route == route]
        return guards[-1] if guards else None

    def _check_headway_against(self, docking: Docking, frame):
        spec = self.vehicles.get(docking.vehicle)
        if spec is None:
            return
        guard = self._headway_guard(spec.route)
        if guard is None or not docking.closed:
            return
        projected_arrival = docking.depart_captured + guard.travel_s
        if projected_arrival - guard.last_depart < self.min_headway_s:
            self._audit(frame, "violation", HEADWAY_TOO_SHORT,
                        f"{docking.vehicle} 若按 {docking.depart_captured}s 发车，"
                        f"到 {guard.next_stop} 间隔仅 "
                        f"{projected_arrival - guard.last_depart}s "
                        f"< {self.min_headway_s}s",
                        {"docking": docking.docking_id})

    # ------------------------------------------------------------- 读模型
    def first_arrival_matched(self, group: GroupState) -> bool:
        return any(
            f.matched and f.vehicle == group.first_vehicle for f in self.arrivals
        )

    def target_route(self, group: GroupState) -> str:
        """转乘目标线路：首班所属线路之外的另一条接驳线。"""
        first_route = self.vehicles[group.first_vehicle].route
        return next(
            route for route in self.profile["routes"] if route != first_route
        )

    def eligibility(self, vid: str) -> list[dict]:
        """某车当前实靠下，每个未走完转乘组的可接条件与阻塞原因。"""
        docking = self._latest_docking(vid)
        results = []
        for group in self.groups.values():
            if group.pending == 0:
                continue
            blockers = self._blockers(vid, docking, group)
            results.append({
                "transfer_id": group.transfer_id,
                "pending": group.pending,
                "atomic": group.atomic,
                "wheelchair": group.wheelchair,
                "boardable": not blockers,
                "blockers": blockers,
            })
        return results

    def _blockers(self, vid: str, docking: Docking | None, group: GroupState) -> list[dict]:
        blockers: list[dict] = []
        if not self.first_arrival_matched(group):
            blockers.append({"code": FIRST_ARRIVAL_UNPROVEN,
                             "detail": f"首班 {group.first_vehicle} 到站事实未核对"})
        if docking is None or docking.closed:
            blockers.append({"code": NO_ACTIVE_DOCKING, "detail": "车辆没有进行中的实靠"})
            return blockers
        berth = self.berths[docking.berth]
        door = docking.latest_live_door()
        if door is None or door.state != DOOR_OPEN:
            blockers.append({"code": DOOR_NOT_OPEN,
                             "detail": f"实靠 {docking.docking_id} 没有有效开门"})
        if group.wheelchair:
            if not berth.accessible:
                blockers.append({"code": BERTH_NOT_ACCESSIBLE,
                                 "detail": f"泊位 {berth.name} 不具备无障碍条件"})
            if not self.vehicles[vid].ramp:
                blockers.append({"code": RAMP_NOT_CONFIRMED,
                                 "detail": f"车型 {vid} 无坡板"})
            ramp = docking.latest_live_ramp()
            if ramp is None or ramp.state != RAMP_DOWN:
                blockers.append({"code": RAMP_NOT_CONFIRMED,
                                 "detail": f"实靠 {docking.docking_id} 未见本轮坡板放下"})
        if self.clock - group.created_received > self.max_transfer_s:
            blockers.append({"code": WINDOW_EXPIRED,
                             "detail": f"超过 max_transfer_s={self.max_transfer_s}"})
        return blockers

    def dispatch_plan(self, vid: str) -> dict:
        """给出某车当前这轮实靠的接人、席位与发车方案。"""
        spec = self.vehicles[vid]
        docking = self._latest_docking(vid)
        guard = self._headway_guard(spec.route)
        plan: dict = {
            "vehicle": vid,
            "route": spec.route,
            "docking": docking.docking_id if docking else None,
            "berth": docking.berth if docking else None,
            "closed": bool(docking and docking.closed),
            "seats": spec.seats,
            "boarded_this_docking": 0,
            "reserved": 0,
            "available": spec.seats,
            "earliest_depart": None,
            "headway_blocked": False,
            "items": [],
        }
        if docking is None:
            return plan
        plan["boarded_this_docking"] = sum(
            b.count for b in docking.boardings if b.valid
        )
        if docking.closed:
            # 已关闭的实靠只保留历史计数，不再参与接人与发车方案
            if spec.seats is not None:
                plan["available"] = max(
                    0, spec.seats - plan["boarded_this_docking"]
                )
            return plan
        # 已确认且仍可能兑现的等待令占用预留席位
        reserved = 0
        for group in self.groups.values():
            for hold in group.holds:
                if hold.vehicle == vid and hold.state == "confirmed" and group.pending:
                    reserved += group.pending
        plan["reserved"] = reserved
        if spec.seats is not None:
            plan["available"] = max(
                0, spec.seats - plan["boarded_this_docking"] - reserved
            )
        if guard is not None:
            plan["earliest_depart"] = guard.min_hub_depart
            plan["headway_blocked"] = self.clock < guard.min_hub_depart

        available = plan["available"] if spec.seats is not None else None
        for group in sorted(self.groups.values(), key=lambda g: g.created_received):
            if group.pending == 0 or self.target_route(group) != spec.route:
                continue
            blockers = self._blockers(vid, docking, group)
            amount = 0
            if not blockers:
                if group.atomic:
                    if available is None or available >= group.pending:
                        amount = group.pending
                    else:
                        blockers.append({"code": ATOMIC_CANNOT_SPLIT,
                                         "detail": f"不可拆分组需 {group.pending} 席，余 {available} 席"})
                else:
                    amount = group.pending if available is None else min(group.pending, available)
            if amount and available is not None:
                available -= amount
            plan["items"].append({
                "transfer_id": group.transfer_id,
                "pending": group.pending,
                "atomic": group.atomic,
                "take_now": amount,
                "blockers": blockers,
            })
        return plan

    def hold_book(self) -> list[dict]:
        """等待令台账：哪些还能兑现、被什么条件阻止。"""
        book = []
        for group in self.groups.values():
            for hold in group.holds:
                book.append({
                    "transfer_id": group.transfer_id,
                    "vehicle": hold.vehicle,
                    "deadline": hold.deadline,
                    "state": hold.state,
                    "confirmed_at": hold.confirmed_at,
                    "over_max_hold": hold.over_max,
                    "note": hold.note,
                })
        return book

    def trace_transfer(self, tid: str) -> dict:
        """站务追踪：一组人去了哪班、缺证、下一站引导与阻塞条件。"""
        group = self.groups[tid]
        legs = []
        for b in group.boardings:
            docking = self.dockings.get(b.docking_id)
            legs.append({
                "vehicle": b.vehicle,
                "docking": b.docking_id,
                "berth": docking.berth if docking else None,
                "count": b.count,
                "captured": b.captured,
                "backfill": b.backfill,
                "valid": b.valid,
                "note": b.note,
            })
        options = []
        guide_count = group.pending
        target_route = self.target_route(group)
        for vid, spec in self.vehicles.items():
            if spec.route != target_route:
                continue
            docking = self._latest_docking(vid)
            if docking is None or docking.closed:
                continue
            blockers = self._blockers(vid, docking, group)
            plan_item = next(
                (i for i in self.dispatch_plan(vid)["items"]
                 if i["transfer_id"] == tid), None
            )
            take = plan_item["take_now"] if plan_item else 0
            if take:
                guide_count = max(0, guide_count - take)
            options.append({
                "vehicle": vid,
                "berth": docking.berth,
                "take_now": take,
                "blockers": blockers,
            })
        return {
            "transfer_id": tid,
            "kind": group.group_kind,
            "atomic": group.atomic,
            "headcount": group.headcount,
            "boarded_total": group.boarded_total,
            "pending": group.pending,
            "proven_spill": group.proven_spill,
            "uncertain_range": list(group.uncertain_range) if group.uncertain_range else None,
            "uncertain_note": group.uncertain_note,
            "legs": legs,
            "holds": [
                {
                    "vehicle": h.vehicle, "deadline": h.deadline, "state": h.state,
                    "confirmed_at": h.confirmed_at, "over_max_hold": h.over_max,
                    "note": h.note,
                }
                for h in group.holds
            ],
            "open_options": options,
            "guide_to_next_stop": guide_count,
            "blockers": self._current_blocker_codes(group),
        }

    def _current_blocker_codes(self, group: GroupState) -> list[dict]:
        blockers = []
        target_route = self.target_route(group)
        for vid in self.vehicles:
            if self.vehicles[vid].route != target_route:
                continue
            docking = self._latest_docking(vid)
            if docking is None or docking.closed:
                continue
            for blocker in self._blockers(vid, docking, group):
                blockers.append({"vehicle": vid, **blocker})
            g = self._headway_guard(self.vehicles[vid].route)
            if g and self.clock < g.min_hub_depart:
                blockers.append({
                    "vehicle": vid, "code": HEADWAY_TOO_SHORT,
                    "detail": f"最早 {g.min_hub_depart}s 才能发车（当前 {self.clock}s）",
                })
        return blockers

    def dispatch_board_view(self) -> dict:
        """调度台总览。"""
        return {
            "clock": self.clock,
            "berths": [
                {
                    "name": b.name, "accessible": b.accessible,
                    "assigned": b.assigned, "active_docking": b.active_docking,
                }
                for b in self.berths.values()
            ],
            "vehicles": [
                {
                    "vehicle": vid, "route": spec.route, "seats": spec.seats,
                    "link": self.link.get(vid, LINK_ONLINE),
                    "plan": self.dispatch_plan(vid),
                }
                for vid, spec in self.vehicles.items()
            ],
            "headways": [
                {
                    "route": g.route, "next_stop": g.next_stop,
                    "last_depart": g.last_depart,
                    "min_hub_depart": g.min_hub_depart,
                }
                for g in self.headways
            ],
        }
