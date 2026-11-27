"""领域模型：车辆、泊位、实靠轮次、转乘申请与等待令。

所有对象都只承载状态，决策规则集中在 :mod:`transferhub.engine`。
"""
from __future__ import annotations

from dataclasses import dataclass, field

# 车门/坡板状态枚举（按现场协议原值）
DOOR_OPEN, DOOR_CLOSED = "open", "closed"
RAMP_DOWN, RAMP_UP = "down", "up"
LINK_ONLINE, LINK_OFFLINE = "online", "offline"


@dataclass
class VehicleSpec:
    vid: str
    route: str
    ramp: bool
    seats: int | None  # None 表示该车型席位不受本地计数约束


@dataclass
class Berth:
    name: str
    accessible: bool
    assigned: str | None = None          # 当前指派的车辆
    active_docking: str | None = None    # 当前未关闭的实靠号
    assignments: list[tuple[int, str]] = field(default_factory=list)


@dataclass
class ActionEvent:
    """一轮车门/坡板动作。动作号只在同一实靠轮次内有效。"""
    seq: str
    state: str
    captured: int
    arrival: int
    stale: bool = False


@dataclass
class BoardEvidence:
    transfer_id: str
    vehicle: str
    count: int
    docking_id: str
    captured: int
    arrival: int
    backfill: bool
    valid: bool
    note: str = ""


@dataclass
class Docking:
    docking_id: str
    vehicle: str
    berth: str
    dock_captured: int
    depart_captured: int | None = None
    door_events: list[ActionEvent] = field(default_factory=list)
    ramp_events: list[ActionEvent] = field(default_factory=list)
    boardings: list[BoardEvidence] = field(default_factory=list)
    settled: bool = False
    # 车辆在本轮离站时是否仍失联：失联离站且未补报，本轮证据不完整
    offline_at_depart: bool = False

    @property
    def closed(self) -> bool:
        return self.depart_captured is not None

    def latest_live_door(self) -> ActionEvent | None:
        live = [e for e in self.door_events if not e.stale]
        return live[-1] if live else None

    def latest_live_ramp(self) -> ActionEvent | None:
        live = [e for e in self.ramp_events if not e.stale]
        return live[-1] if live else None


@dataclass
class Hold:
    """调度台对某车某转乘组发出的等待令及其兑现状态。"""
    vehicle: str
    transfer_id: str
    deadline: int
    created_received: int
    over_max: bool = False
    # proposed: 车端未确认；confirmed: 车端确认；fulfilled: 该车实际接走；
    # broken: 车已离站未兑现；expired: 超过等待时限；superseded: 站台改发他车
    state: str = "proposed"
    confirmed_at: int | None = None
    note: str = ""


@dataclass
class GroupState:
    transfer_id: str
    group_kind: str          # pair=atomic, family=split（按 group_policy 解释）
    headcount: int
    wheelchair: bool
    first_vehicle: str
    atomic: bool
    created_received: int
    boardings: list[BoardEvidence] = field(default_factory=list)
    holds: list[Hold] = field(default_factory=list)
    # 已证实没有上原车、可计入后续班次的人数
    proven_spill: int = 0
    # 两边都缺证时需要现场核对的人数区间 [下限, 上限]
    uncertain_range: tuple[int, int] | None = None
    uncertain_note: str = ""
    # 承诺被阻止的原因码列表（泊位/发车条件）
    blockers: list[dict] = field(default_factory=list)

    @property
    def boarded_total(self) -> int:
        return sum(b.count for b in self.boardings if b.valid)

    @property
    def pending(self) -> int:
        return max(0, self.headcount - self.boarded_total)


@dataclass
class ArrivalFact:
    """首班接驳车的到站事实（hub 的 arrival 帧与实靠记录分别核对）。"""
    vehicle: str
    docking_id: str
    alighting: int
    captured: int
    matched: bool = False
    note: str = ""


@dataclass
class HeadwayGuard:
    route: str
    next_stop: str
    last_depart: int
    captured: int
    min_hub_depart: int          # 推算的本站最早可发车时刻
    travel_s: int


@dataclass
class AuditEntry:
    arrival: int
    captured: int
    level: str                   # info / warning / violation
    code: str
    message: str
    data: dict = field(default_factory=dict)
