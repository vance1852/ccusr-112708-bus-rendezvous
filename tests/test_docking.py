"""实靠、泊位与车门/坡板动作轮次规则。"""
import unittest

from transferhub.engine import (
    BERTH_NOT_ACCESSIBLE,
    DOOR_NOT_OPEN,
    NO_ACTIVE_DOCKING,
    RAMP_NOT_CONFIRMED,
)
from tests._helpers import FrameFactory, fresh_engine, replay_recorded


class DockingTest(unittest.TestCase):
    def setUp(self):
        self.f = FrameFactory()
        self.engine = fresh_engine()

    def feed(self, *specs):
        for source, type_, values, at in specs:
            self.engine.ingest(self.f.frame(source, type_, values, received=at))

    def test_door_seq_scoped_to_docking_round(self):
        self.feed(
            ("ops", "assign", {"泊位": "west", "车辆": "B22"}, 10),
            ("hub", "dock", {"车辆": "B22", "泊位": "west", "实靠号": "D1"}, 11),
            ("B22", "door", {"车辆": "B22", "动作号": "k1", "状态": "open"}, 12),
            ("hub", "depart", {"车辆": "B22", "泊位": "west", "实靠号": "D1"}, 13),
            ("ops", "assign", {"泊位": "east", "车辆": "B22"}, 14),
            ("hub", "dock", {"车辆": "B22", "泊位": "east", "实靠号": "D2"}, 15),
            # 旧轮次 k1 在新实靠后补报，不得当作 D2 的开门
            ("B22", "door", {"车辆": "B22", "动作号": "k1", "状态": "closed"}, 16),
        )
        d2 = self.engine.dockings["D2"]
        self.assertTrue(all(e.stale for e in d2.door_events))
        self.assertIsNone(d2.latest_live_door())
        self.assertTrue(any(a.code == "STALE_ACTION" for a in self.engine.audits))

    def test_duplicate_action_seq_in_same_round_is_stale(self):
        self.feed(
            ("hub", "dock", {"车辆": "B22", "泊位": "west", "实靠号": "D1"}, 11),
            ("B22", "door", {"车辆": "B22", "动作号": "k1", "状态": "open"}, 12),
            ("B22", "door", {"车辆": "B22", "动作号": "k1", "状态": "open"}, 13),
        )
        d1 = self.engine.dockings["D1"]
        self.assertFalse(d1.door_events[0].stale)
        self.assertTrue(d1.door_events[1].stale)

    def test_wheelchair_blocked_by_berth_and_missing_ramp_not_other_passengers(self):
        # 无障碍组靠 east（不可无障碍）且无坡板；普通组不应受坡板牵连
        self.feed(
            ("desk", "transfer", {"转乘号": "W", "群组": "pair", "人数": 2,
                                   "需要坡板": "wheelchair", "首班": "A11"}, 5),
            ("desk", "transfer", {"转乘号": "R", "群组": "family", "人数": 2,
                                   "需要坡板": "regular", "首班": "A11"}, 6),
            ("hub", "dock", {"车辆": "A11", "泊位": "east", "实靠号": "D11"}, 10),
            ("hub", "arrival", {"车辆": "A11", "实靠号": "D11", "下车人数": 4}, 11),
            ("A11", "door", {"车辆": "A11", "动作号": "k1", "状态": "open"}, 12),
        )
        eligibility = {e["transfer_id"]: e for e in self.engine.eligibility("A11")}
        w_codes = {b["code"] for b in eligibility["W"]["blockers"]}
        self.assertIn(BERTH_NOT_ACCESSIBLE, w_codes)
        self.assertIn(RAMP_NOT_CONFIRMED, w_codes)
        self.assertFalse(eligibility["W"]["boardable"])
        # 普通旅客只看开门，不被坡板问题一并留下
        self.assertTrue(eligibility["R"]["boardable"])

    def test_no_active_docking_after_departure(self):
        self.feed(
            ("desk", "transfer", {"转乘号": "R", "群组": "family", "人数": 1,
                                   "需要坡板": "regular", "首班": "A11"}, 5),
            ("hub", "dock", {"车辆": "A11", "泊位": "east", "实靠号": "DA"}, 8),
            ("hub", "arrival", {"车辆": "A11", "实靠号": "DA", "下车人数": 1}, 9),
            ("hub", "dock", {"车辆": "B22", "泊位": "west", "实靠号": "D1"}, 10),
            ("B22", "door", {"车辆": "B22", "动作号": "k1", "状态": "open"}, 12),
            ("hub", "depart", {"车辆": "B22", "泊位": "west", "实靠号": "D1"}, 13),
        )
        item = self.engine.dispatch_plan("B22")
        self.assertTrue(item["closed"])
        self.assertEqual(item["items"], [])

    def test_first_arrival_and_docking_verified_separately(self):
        engine, _ = replay_recorded()
        fact = next(a for a in engine.arrivals if a.vehicle == "A11")
        self.assertTrue(fact.matched)
        # 编造一个对不上实靠号的到站事实
        engine.ingest(self.f.frame(
            "hub", "arrival", {"车辆": "A11", "实靠号": "NOPE", "下车人数": 1},
            received=50))
        bad = engine.arrivals[-1]
        self.assertFalse(bad.matched)
        self.assertTrue(any(a.code == "DOCKING_NOT_MATCHED" for a in engine.audits))


if __name__ == "__main__":
    unittest.main()
