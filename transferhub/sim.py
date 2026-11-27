"""本地模拟端：车端、站台（hub/ops）与调度台通过进程内消息总线接入。

总线保持与资料帧完全相同的信封结构（arrival/received/captured/source/type/args），
引擎只认信封，因此模拟端产出的帧与 ``data/frames.jsonl`` 可逐字段比对。

车端离线期间产生的帧进入补发队列，恢复连接后按原 captured 时刻顺序 flush，
模拟“恢复连接会补交已经发生的登车和离站”。
"""
from __future__ import annotations

from dataclasses import dataclass, field

from .wire import encode_frame


class SimBus:
    def __init__(self, profile: dict):
        self.profile = profile
        self.frames: list[dict] = []
        self._arrival = 0

    def next_arrival(self) -> int:
        self._arrival += 1
        return self._arrival

    def emit(self, source: str, type_: str, values: dict, *,
             received: int, captured: int | None = None,
             defer: bool = False) -> dict:
        arrival = self.next_arrival()
        frame = encode_frame(
            type_, values, self.profile["wire_fields"],
            arrival=arrival, received=received,
            captured=received if captured is None else captured,
            source=source,
        )
        if not defer:
            self.frames.append(frame)
        return frame


@dataclass
class VehicleEndpoint:
    """车端模拟：实靠、车门/坡板、连接态与离线补发。"""
    vid: str
    bus: SimBus
    online: bool = True
    _pending: list[dict] = field(default_factory=list)
    _first_deferred_arrival: int | None = None

    def _send(self, type_: str, values: dict, *, at: int, captured: int | None = None):
        # 离线期间帧不进总线，进补发队列，恢复连接后统一 flush
        frame = self.bus.emit(
            self.vid, type_, values, received=at,
            captured=at if captured is None else captured,
            defer=not self.online,
        )
        if not self.online:
            if not self._pending:
                self._first_deferred_arrival = frame["arrival"]
            self._pending.append(frame)
        return frame

    def go_offline(self, at: int):
        self.online = False
        self.bus.emit(self.vid, "link", {"连接态": "offline"}, received=at)

    def go_online(self, at: int):
        self.online = True
        # 资料没有显式 online 帧：恢复连接后直接补交，引擎凭数据帧识别链路恢复
        queued = self._pending
        self._pending = []
        # flush 保持入队顺序（资料即如此）；arrival 号连续重排，
        # received 统一改为边缘实际收到时刻，captured 保留原现场时刻
        for offset, frame in enumerate(queued):
            frame["arrival"] = self._first_deferred_arrival + offset
            frame["received"] = at
            self.bus.frames.append(frame)
        self._first_deferred_arrival = None

    def door(self, seq: str, state: str, *, at: int):
        return self._send("door", {"车辆": self.vid, "动作号": seq, "状态": state}, at=at)

    def ramp(self, seq: str, state: str, *, at: int):
        return self._send("ramp", {"车辆": self.vid, "动作号": seq, "状态": state}, at=at)

    def board(self, tid: str, count: int, docking_id: str, *, at: int):
        return self._send("board", {
            "转乘号": tid, "车辆": self.vid, "人数": count, "实靠号": docking_id,
        }, at=at)

    def confirm_hold(self, tid: str, *, at: int, captured: int):
        return self._send("confirm", {"车辆": self.vid, "转乘号": tid},
                          at=at, captured=captured)


class HubEndpoint:
    """站台端：泊位指派、实靠/离站、到站事实与 headway 事实。"""

    def __init__(self, bus: SimBus):
        self.bus = bus

    def assign(self, berth: str, vid: str, *, at: int):
        return self.bus.emit("ops", "assign", {"泊位": berth, "车辆": vid},
                             received=at)

    def dock(self, vid: str, berth: str, docking_id: str, *, at: int):
        return self.bus.emit("hub", "dock", {
            "车辆": vid, "泊位": berth, "实靠号": docking_id,
        }, received=at)

    def depart(self, vid: str, berth: str, docking_id: str, *, at: int):
        return self.bus.emit("hub", "depart", {
            "车辆": vid, "泊位": berth, "实靠号": docking_id,
        }, received=at)

    def arrival(self, vid: str, docking_id: str, alighting: int, *, at: int):
        return self.bus.emit("hub", "arrival", {
            "车辆": vid, "实靠号": docking_id, "下车人数": alighting,
        }, received=at)

    def headway(self, route: str, next_stop: str, last_depart: int, *, at: int):
        return self.bus.emit("hub", "headway", {
            "线路": route, "下一站": next_stop, "最近离站秒": last_depart,
        }, received=at)


class DeskEndpoint:
    """调度台：转乘申请、等待令与问询。"""

    def __init__(self, bus: SimBus):
        self.bus = bus

    def transfer(self, tid: str, kind: str, count: int, access: str,
                 first_vehicle: str, *, at: int):
        return self.bus.emit("desk", "transfer", {
            "转乘号": tid, "群组": kind, "人数": count,
            "需要坡板": access, "首班": first_vehicle,
        }, received=at)

    def hold(self, vid: str, tid: str, deadline: int, *, at: int):
        return self.bus.emit("desk", "hold", {
            "车辆": vid, "转乘号": tid, "截至秒": deadline,
        }, received=at)

    def ask(self, tid: str, *, at: int):
        return self.bus.emit("desk", "ask", {"转乘号": tid}, received=at)


def build_recorded_scenario(profile: dict) -> SimBus:
    """用模拟端重放 data/frames.jsonl 的联调脚本。

    到达顺序、received/captured 与离线补发行为均与资料一致，
    可用于端到端核对模拟端与现场记录的等价性。
    """
    bus = SimBus(profile)
    hub, desk = HubEndpoint(bus), DeskEndpoint(bus)

    desk.transfer("G1", "pair", 2, "wheelchair", "A11", at=16)
    desk.transfer("G2", "family", 3, "regular", "A11", at=17)

    hub.assign("west", "B21", at=20)
    hub.dock("B21", "west", "D21", at=21)
    b21 = VehicleEndpoint("B21", bus)
    b21.door("k1", "open", at=22)
    b21.ramp("k1", "down", at=23)

    desk.hold("B21", "G1", 45, at=24)
    desk.hold("B21", "G2", 45, at=25)
    b21.go_offline(at=26)  # 驾驶端此后看不到等待令

    hub.dock("A11", "east", "D11", at=29)
    a11 = VehicleEndpoint("A11", bus)
    a11.door("k1", "open", at=30)
    hub.arrival("A11", "D11", 4, at=30)

    hub.depart("B21", "west", "D21", at=33)      # 失联中按原时限离站
    hub.headway("SCENE", "GATE", 56, at=35)
    hub.assign("west", "B22", at=36)
    hub.dock("B22", "west", "D22", at=38)
    b22 = VehicleEndpoint("B22", bus)
    b22.door("k1", "open", at=39)
    b22.ramp("k1", "down", at=40)

    # 离线期间已经发生的事实，恢复连接后补交（保留原现场时刻）。
    # flush 保持入队顺序，与资料帧的到达顺序一致。
    b21.board("G2", 2, "D21", at=31)
    b21.confirm_hold("G1", at=30, captured=30)
    b21.go_online(at=40)

    b22.board("G1", 2, "D22", at=44)
    desk.ask("G2", at=45)
    return bus
