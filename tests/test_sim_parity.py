"""资料帧与本地模拟端的等价性：解码后载荷逐字段一致。"""
import unittest

from device_replay import load_profile, read_frames
from transferhub.sim import build_recorded_scenario
from transferhub.wire import decode_frame


class SimParityTest(unittest.TestCase):
    def test_simulated_bus_matches_recorded_frames(self):
        profile = load_profile()
        recorded = list(read_frames())
        simulated = build_recorded_scenario(profile).frames
        # 线路帧的参数按协议都是字符串，逐帧比较解码后的类型化载荷
        self.assertEqual(len(simulated), len(recorded))
        for sim, raw in zip(simulated, recorded):
            with self.subTest(arrival=raw["arrival"]):
                self.assertEqual(sim["arrival"], raw["arrival"])
                self.assertEqual(sim["received"], raw["received"])
                self.assertEqual(sim["captured"], raw["captured"])
                self.assertEqual(sim["source"], raw["source"])
                self.assertEqual(sim["type"], raw["type"])
                self.assertEqual(
                    decode_frame(sim, profile["wire_fields"]),
                    decode_frame(raw, profile["wire_fields"]),
                )

    def test_backfill_frames_keep_original_captured_time(self):
        profile = load_profile()
        frames = build_recorded_scenario(profile).frames
        backfills = [f for f in frames if f["type"] in ("board", "confirm")
                     and f["source"] == "B21"]
        self.assertEqual(len(backfills), 2)
        for frame in backfills:
            self.assertLessEqual(frame["captured"], frame["received"])
        self.assertTrue(any(f["captured"] < f["received"] for f in backfills))


if __name__ == "__main__":
    unittest.main()
