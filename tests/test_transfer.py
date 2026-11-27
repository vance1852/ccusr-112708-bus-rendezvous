"""转乘保留、离线补报、缺证区间与席位/分组规则。"""
import unittest

from transferhub.engine import (
    ATOMIC_CANNOT_SPLIT,
    BOARD_AFTER_DEPART,
    COUNT_EXCEEDS_GROUP,
    DOCKING_NOT_MATCHED,
    HEADWAY_TOO_SHORT,
    HOLD_NOT_CONFIRMED,
)
from tests._helpers import FrameFactory, fresh_engine, replay_recorded


class RecordedScenarioTest(unittest.TestCase):
    def test_recorded_scenario_end_state(self):
        engine, _ = replay_recorded()
        g1, g2 = engine.groups["G1"], engine.groups["G2"]

        # G1 没上 B21，完整证实后改由 B22 接走
        self.assertEqual(g1.boarded_total, 2)
        self.assertEqual(g1.proven_spill, 2)
        self.assertIsNone(g1.uncertain_range)
        self.assertEqual(g1.boardings[0].vehicle, "B22")

        # G2 补报 2 人上 B21（backfill），剩 1 人证实溢出，可上 B22
        self.assertEqual(g2.boarded_total, 2)
        self.assertEqual(g2.proven_spill, 1)
        self.assertTrue(g2.boardings[0].backfill)
        plan_b22 = engine.dispatch_plan("B22")
        item = next(i for i in plan_b22["items"] if i["transfer_id"] == "G2")
        self.assertEqual(item["take_now"], 1)

        # 两条等待令均因 B21 离站 broken；G1 的确认是离站前形成、离站后补达
        book = {h["transfer_id"]: h for h in engine.hold_book()}
        self.assertEqual(book["G1"]["state"], "broken")
        self.assertEqual(book["G1"]["confirmed_at"], 30)
        self.assertTrue(book["G1"]["over_max_hold"])
        self.assertEqual(book["G2"]["state"], "broken")
        self.assertIsNone(book["G2"]["confirmed_at"])

        # headway：B22 最早 59s 才能发车
        self.assertTrue(plan_b22["headway_blocked"])
        self.assertEqual(plan_b22["earliest_depart"], 59)
        violations = [a for a in engine.audits if a.code == HEADWAY_TOO_SHORT]
        self.assertTrue(any("B21" in a.message for a in violations))

        # 站务追踪：G2 剩 1 人由 B22 接续，无需引导去下一站
        trace = engine.trace_transfer("G2")
        self.assertEqual(trace["guide_to_next_stop"], 0)
        self.assertEqual([o["vehicle"] for o in trace["open_options"]], ["B22"])
        self.assertIn(HEADWAY_TOO_SHORT, {b["code"] for b in trace["blockers"]})

    def test_hold_decision_after_departure_cannot_be_seen_by_driver(self):
        engine, _ = replay_recorded()
        f = FrameFactory()
        # 车辆已离站后才发的等待令，直接 broken，不保留为可兑现
        engine.ingest(f.frame("desk", "hold", {
            "车辆": "B21", "转乘号": "G1", "截至秒": 80}, received=60))
        late = engine.groups["G1"].holds[-1]
        self.assertEqual(late.state, "broken")
        self.assertIn("已离站", late.note)


class OfflineEvidenceTest(unittest.TestCase):
    def setUp(self):
        self.f = FrameFactory()
        self.engine = fresh_engine()

    def feed(self, *specs):
        for source, type_, values, at in specs:
            kwargs = {}
            if isinstance(at, tuple):
                at, captured = at
                kwargs["captured"] = captured
            self.engine.ingest(
                self.f.frame(source, type_, values, received=at, **kwargs))

    def test_no_boarding_presumed_while_offline_then_backfill_settles(self):
        self.feed(
            ("desk", "transfer", {"转乘号": "G", "群组": "family", "人数": 3,
                                   "需要坡板": "regular", "首班": "A11"}, 5),
            ("hub", "dock", {"车辆": "A11", "泊位": "east", "实靠号": "DA"}, 8),
            ("hub", "arrival", {"车辆": "A11", "实靠号": "DA", "下车人数": 3}, 9),
            ("hub", "dock", {"车辆": "B22", "泊位": "west", "实靠号": "D1"}, 10),
            ("B22", "door", {"车辆": "B22", "动作号": "k1", "状态": "open"}, 11),
            ("B22", "link", {"连接态": "offline"}, 12),
            ("hub", "depart", {"车辆": "B22", "泊位": "west", "实靠号": "D1"}, 14),
        )
        g = self.engine.groups["G"]
        docking = self.engine.dockings["D1"]
        # 失联离站、未补报：证据不完整，不能推定上车也不能证实没上车
        self.assertFalse(docking.settled)
        self.assertEqual(g.boarded_total, 0)
        self.assertEqual(g.uncertain_range, (0, 3))
        self.assertIn("现场核对", g.uncertain_note)

        # 恢复连接后补交登车 2 人：证据补齐，缺证区间收敛为证实溢出 1 人
        self.feed(
            ("B22", "board", {"转乘号": "G", "车辆": "B22", "人数": 2,
                              "实靠号": "D1"}, (20, 13)),
        )
        self.assertTrue(docking.settled)
        self.assertEqual(g.boarded_total, 2)
        self.assertEqual(g.proven_spill, 1)
        self.assertIsNone(g.uncertain_range)
        self.assertTrue(g.boardings[0].backfill)

    def test_board_after_departure_and_wrong_docking_rejected(self):
        self.feed(
            ("desk", "transfer", {"转乘号": "G", "群组": "family", "人数": 3,
                                   "需要坡板": "regular", "首班": "A11"}, 5),
            ("hub", "dock", {"车辆": "A11", "泊位": "east", "实靠号": "DA"}, 8),
            ("hub", "arrival", {"车辆": "A11", "实靠号": "DA", "下车人数": 3}, 9),
            ("hub", "dock", {"车辆": "B22", "泊位": "west", "实靠号": "D1"}, 10),
            ("B22", "door", {"车辆": "B22", "动作号": "k1", "状态": "open"}, 12),
            ("hub", "depart", {"车辆": "B22", "泊位": "west", "实靠号": "D1"}, 13),
            ("B22", "board", {"转乘号": "G", "车辆": "B22", "人数": 1,
                              "实靠号": "D1"}, (15, 14)),
            ("B22", "board", {"转乘号": "G", "车辆": "B22", "人数": 1,
                              "实靠号": "NOPE"}, 16),
        )
        codes = [a.code for a in self.engine.audits]
        self.assertIn(BOARD_AFTER_DEPART, codes)
        self.assertIn(DOCKING_NOT_MATCHED, codes)
        self.assertEqual(self.engine.groups["G"].boarded_total, 0)

    def test_board_count_cannot_exceed_application(self):
        self.feed(
            ("desk", "transfer", {"转乘号": "G", "群组": "family", "人数": 2,
                                   "需要坡板": "regular", "首班": "A11"}, 5),
            ("hub", "dock", {"车辆": "A11", "泊位": "east", "实靠号": "DA"}, 8),
            ("hub", "arrival", {"车辆": "A11", "实靠号": "DA", "下车人数": 2}, 9),
            ("hub", "dock", {"车辆": "B22", "泊位": "west", "实靠号": "D1"}, 10),
            ("B22", "door", {"车辆": "B22", "动作号": "k1", "状态": "open"}, 12),
            ("B22", "board", {"转乘号": "G", "车辆": "B22", "人数": 2,
                              "实靠号": "D1"}, 13),
            ("B22", "board", {"转乘号": "G", "车辆": "B22", "人数": 1,
                              "实靠号": "D1"}, 14),
        )
        self.assertEqual(self.engine.groups["G"].boarded_total, 2)
        self.assertIn(COUNT_EXCEEDS_GROUP, [a.code for a in self.engine.audits])


class SeatsAndPolicyTest(unittest.TestCase):
    def setUp(self):
        self.f = FrameFactory()
        self.engine = fresh_engine()

    def feed(self, *specs):
        for source, type_, values, at in specs:
            self.engine.ingest(self.f.frame(source, type_, values, received=at))

    def _open_scene_docking(self, vid="B22", berth="west", docking="D9", at=10):
        self.feed(
            ("hub", "dock", {"车辆": vid, "泊位": berth, "实靠号": docking}, at),
            (vid, "door", {"车辆": vid, "动作号": "k1", "状态": "open"}, at + 1),
        )

    def _first_bus_arrives(self, alighting: int, docking="DA11", at=9):
        """首班 A11 的实靠与到站事实分别核对。"""
        self.feed(
            ("hub", "dock", {"车辆": "A11", "泊位": "east", "实靠号": docking}, at),
            ("A11", "door", {"车辆": "A11", "动作号": "k1", "状态": "open"}, at + 1),
            ("hub", "arrival", {"车辆": "A11", "实靠号": docking,
                                 "下车人数": alighting}, at + 1),
        )

    def test_atomic_group_waits_for_enough_seats_and_split_group_drains_partial(self):
        self.feed(
            ("desk", "transfer", {"转乘号": "A", "群组": "pair", "人数": 5,
                                   "需要坡板": "regular", "首班": "A11"}, 5),
            ("desk", "transfer", {"转乘号": "S", "群组": "family", "人数": 4,
                                   "需要坡板": "regular", "首班": "A11"}, 6),
        )
        self._first_bus_arrives(alighting=9)
        self._open_scene_docking()
        plan = self.engine.dispatch_plan("B22")
        # 先到先得：atomic 5 人整车可走；split 组只剩 1 席，分批走 1 人
        a_item = next(i for i in plan["items"] if i["transfer_id"] == "A")
        s_item = next(i for i in plan["items"] if i["transfer_id"] == "S")
        self.assertEqual(a_item["take_now"], 5)
        self.assertEqual(s_item["take_now"], 1)

        # 席位被占满后再来一个 atomic 大组：无法拆散，只能等下一班
        self.feed(
            ("desk", "transfer", {"转乘号": "B", "群组": "pair", "人数": 3,
                                   "需要坡板": "regular", "首班": "A11"}, 20),
            ("B22", "board", {"转乘号": "A", "车辆": "B22", "人数": 5,
                              "实靠号": "D9"}, 21),
            ("B22", "board", {"转乘号": "S", "车辆": "B22", "人数": 1,
                              "实靠号": "D9"}, 22),
        )
        plan = self.engine.dispatch_plan("B22")
        b_item = next(i for i in plan["items"] if i["transfer_id"] == "B")
        self.assertEqual(b_item["take_now"], 0)
        self.assertIn(ATOMIC_CANNOT_SPLIT, {x["code"] for x in b_item["blockers"]})

    def test_fulfilled_boarding_does_not_consume_next_docking_seats(self):
        self.feed(
            ("desk", "transfer", {"转乘号": "G", "群组": "family", "人数": 6,
                                   "需要坡板": "regular", "首班": "A11"}, 5),
        )
        self._first_bus_arrives(alighting=6, docking="DA11", at=8)
        self._open_scene_docking(vid="B21", docking="D21", at=10)
        self.feed(
            ("B21", "board", {"转乘号": "G", "车辆": "B21", "人数": 6,
                              "实靠号": "D21"}, 12),
            ("hub", "depart", {"车辆": "B21", "泊位": "west", "实靠号": "D21"}, 13),
        )
        # 换班/新一轮实靠：B22 的 6 席全部可用
        self._open_scene_docking(vid="B22", docking="D22", at=20)
        plan = self.engine.dispatch_plan("B22")
        self.assertEqual(plan["available"], 6)
        self.assertEqual(plan["items"], [])  # G 已兑现，不再排队

    def test_headway_guard_blocks_dispatch_but_not_boarding(self):
        self.feed(
            ("desk", "transfer", {"转乘号": "G", "群组": "family", "人数": 2,
                                   "需要坡板": "regular", "首班": "A11"}, 5),
        )
        self._first_bus_arrives(alighting=2)
        self._open_scene_docking(at=12)
        self.feed(
            ("hub", "headway", {"线路": "SCENE", "下一站": "GATE",
                                 "最近离站秒": 56}, 12),
        )
        plan = self.engine.dispatch_plan("B22")
        self.assertTrue(plan["headway_blocked"])
        self.assertEqual(plan["earliest_depart"], 59)
        item = plan["items"][0]
        self.assertEqual(item["take_now"], 2)  # 可以先上车，发车须等


if __name__ == "__main__":
    unittest.main()
