"""TCP 本地接入：跨进程模拟端与引擎的端到端联通。"""
import unittest

from device_replay import load_profile
from transferhub.net import HubClient, serve
from transferhub.sim import build_recorded_scenario


class NetEndToEndTest(unittest.TestCase):
    def test_three_kinds_of_endpoints_through_tcp(self):
        profile = load_profile()
        server = serve(profile, 0)
        port = server.server_address[1]
        try:
            with HubClient.connect(port) as client:
                for frame in build_recorded_scenario(profile).frames:
                    client.send(frame)
                trace = client.ask("G2", at=46)
            self.assertEqual(trace["transfer_id"], "G2")
            self.assertEqual(trace["boarded_total"], 2)
            self.assertEqual(trace["pending"], 1)
            self.assertEqual(trace["open_options"][0]["vehicle"], "B22")
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
