"""站台改发、转乘窗口与等待令预留席位规则。"""
import unittest

from transferhub.engine import (
    BERTH_REASSIGNED,
    HEADWAY_TOO_SHORT,
    WINDOW_EXPIRED,
)
from tests._helpers import FrameFactory, fresh_engine


class ReassignAndWindowTest(unittest.TestCase):
    def setUp(self):
        self.f = FrameFactory()
        self.engine = fresh_engine()

    def feed(self, *specs):
        for source, type_, values, at in specs:
            self.engine.ingest(self.f.frame(source, type_, values, received=at))

    def test_berth_reassigned_while_docking_open_is_audited(self):
        self.feed(
            ("ops", "assign", {"泊位": "west", "车辆": "B21"}, 10),
            ("hub", "dock", {"车辆": "B21", "泊位": "west", "实靠号": "D21"}, 11),
            ("B21", "door", {"车辆": "B21", "动作号": "k1", "状态": "open"}, 12),
            # 实靠未关就把同一泊位改发给 B22
            ("ops", "assign", {"泊位": "west", "车辆": "B22"}, 14),
        )
        self.assertTrue(any(a.code == BERTH_REASSIGNED for a in self.engine.audits))
        self.assertEqual(self.engine.berths["west"].assigned, "B22")
        # 原实靠仍挂着，直到离站帧关闭
        self.assertEqual(self.engine.berths["west"].active_docking, "D21")

    def test_transfer_window_expiry_blocks_boarding(self):
        self.feed(
            ("desk", "transfer", {"转乘号": "G", "群组": "family", "人数": 1,
                                   "需要坡板": "regular", "首班": "A11"}, 5),
            ("hub", "dock", {"车辆": "A11", "泊位": "east", "实靠号": "DA"}, 10),
            ("hub", "arrival", {"车辆": "A11", "实靠号": "DA", "下车人数": 1}, 11),
            ("hub", "dock", {"车辆": "B22", "泊位": "west", "实靠号": "D1"}, 12),
            ("B22", "door", {"车辆": "B22", "动作号": "k1", "状态": "open"}, 13),
        )
        item = self.engine.dispatch_plan("B22")["items"][0]
        self.assertEqual(item["take_now"], 1)
        # 超过 max_transfer_s=75 后，窗口阻塞生效
        self.feed(
            ("hub", "headway", {"线路": "SCENE", "下一站": "GATE",
                                 "最近离站秒": 200}, 81),
        )
        eligibility = self.engine.eligibility("B22")[0]
        self.assertFalse(eligibility["boardable"])
        self.assertIn(WINDOW_EXPIRED, {b["code"] for b in eligibility["blockers"]})

    def test_confirmed_hold_reserves_seats_but_proposed_does_not(self):
        self.feed(
            ("desk", "transfer", {"转乘号": "G", "群组": "pair", "人数": 4,
                                   "需要坡板": "regular", "首班": "A11"}, 5),
            ("hub", "dock", {"车辆": "A11", "泊位": "east", "实靠号": "DA"}, 8),
            ("hub", "arrival", {"车辆": "A11", "实靠号": "DA", "下车人数": 4}, 9),
            ("hub", "dock", {"车辆": "B22", "泊位": "west", "实靠号": "D1"}, 10),
            ("B22", "door", {"车辆": "B22", "动作号": "k1", "状态": "open"}, 11),
            # 仅调度台发出等待令、车端未确认：不占预留席位
            ("desk", "hold", {"车辆": "B22", "转乘号": "G", "截至秒": 30}, 12),
        )
        plan = self.engine.dispatch_plan("B22")
        self.assertEqual(plan["reserved"], 0)
        self.assertEqual(plan["available"], 6)
        # 车端确认后，4 个席位被预留，只剩 2 席给后来的人
        self.feed(
            ("B22", "confirm", {"车辆": "B22", "转乘号": "G"}, 13),
            ("desk", "transfer", {"转乘号": "H", "群组": "family", "人数": 4,
                                   "需要坡板": "regular", "首班": "A11"}, 14),
        )
        plan = self.engine.dispatch_plan("B22")
        self.assertEqual(plan["reserved"], 4)
        self.assertEqual(plan["available"], 2)
        h_item = next(i for i in plan["items"] if i["transfer_id"] == "H")
        self.assertEqual(h_item["take_now"], 2)  # split 组分批走 2 人


if __name__ == "__main__":
    unittest.main()
