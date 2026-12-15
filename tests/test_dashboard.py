import json
import os
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path

import ab_dashboard as dash


class TestDashboard(unittest.TestCase):
    def test_modes_are_single_stage_three_modes(self):
        self.assertEqual(dash.MODES, ["constrictor", "royale", "standard"])
        self.assertEqual(list(dash.MODE_LABELS.keys()), dash.MODES)
        self.assertNotIn("duel", dash.MODES)
        self.assertNotIn("pool", dash.MODES)

    def test_timing_history_append_and_medians(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "mode_timings.json"
            self.assertEqual(dash.load_mode_timings(path), [])
            dash.append_mode_timing("standard", 10, 60.0, path=path)
            dash.append_mode_timing("standard", 10, 100.0, path=path)
            dash.append_mode_timing("standard", 10, 300.0, path=path)
            dash.append_mode_timing("royale", 0, 10.0, path=path)
            entries = dash.load_mode_timings(path)
            self.assertEqual(len(entries), 3)
            self.assertEqual(entries[0]["mode"], "standard")
            medians = dash.get_mode_medians(entries)
            self.assertAlmostEqual(medians["standard"], 10.0, places=2)
            self.assertNotIn("royale", medians)

    def test_eta_blends_live_pace_with_history_and_defaults(self):
        data = {
            "max_games": 100,
            "modes": [
                {"mode": "constrictor", "games": 8, "max_games": 100,
                 "status": "done", "result": "KEEP", "wall_seconds": 8.0},
                {"mode": "royale", "games": 40, "max_games": 100,
                 "status": "running", "wall_seconds": 400.0},
                {"mode": "standard", "games": 0, "max_games": 100,
                 "status": "queued"},
            ],
        }
        timings = [{"mode": "standard", "games": 10, "elapsed_seconds": 20.0}]
        eta = dash.calculate_eta(data, timings)
        # active royale has >=20 games -> live pace 400/40 = 10 s/game * 60 left
        # queued standard uses history median 20/10 = 2 s/game * 100 left
        breakdown = {b["mode"]: b for b in eta["breakdown"]}
        self.assertNotIn("constrictor", breakdown)
        self.assertEqual(breakdown["royale"]["rate_source"], "live")
        self.assertAlmostEqual(breakdown["royale"]["seconds_per_game"], 10.0, places=2)
        self.assertAlmostEqual(breakdown["royale"]["eta_seconds"], 600.0, places=1)
        self.assertEqual(breakdown["standard"]["rate_source"], "history")
        self.assertAlmostEqual(breakdown["standard"]["eta_seconds"], 200.0, places=1)
        self.assertAlmostEqual(eta["total_eta_seconds"], 800.0, places=1)
        self.assertTrue(eta["is_stable"])

    def test_eta_does_not_use_live_pace_before_20_games(self):
        data = {
            "max_games": 100,
            "modes": [{"mode": "royale", "games": 10, "max_games": 100,
                       "status": "running", "wall_seconds": 100.0}],
        }
        timings = [{"mode": "royale", "games": 10, "elapsed_seconds": 30.0}]
        eta = dash.calculate_eta(data, timings)
        b = eta["breakdown"][0]
        self.assertEqual(b["rate_source"], "history")
        self.assertAlmostEqual(b["seconds_per_game"], 3.0, places=2)
        self.assertFalse(eta["is_stable"])

    def test_eta_falls_back_to_default_without_history(self):
        data = {"max_games": 100,
                "modes": [{"mode": "standard", "games": 0, "max_games": 100,
                           "status": "queued"}]}
        eta = dash.calculate_eta(data, [])
        self.assertTrue(eta["eta_available"])
        self.assertEqual(eta["breakdown"][0]["rate_source"], "default")
        self.assertAlmostEqual(eta["breakdown"][0]["eta_seconds"],
                               100 * dash.DEFAULT_SECONDS_PER_GAME["standard"], places=1)

    def test_chips_and_header_status(self):
        st = dash.build_api_data({
            "target": "IMPROVEMENT", "verdict": None, "running": True,
            "modes": [
                {"mode": "constrictor", "result": "KEEP"},
                {"mode": "royale", "result": None},
                {"mode": "standard", "result": None},
            ],
        }, mode_timings=[])
        self.assertEqual(st["header_status"], "RUNNING")
        chips = {m["mode"]: m["chip"] for m in st["modes"]}
        self.assertEqual(chips["constrictor"], "BETTER")
        self.assertEqual(chips["royale"], "QUEUED")
        self.assertEqual(chips["standard"], "QUEUED")

        st2 = dash.build_api_data({
            "target": "PARITY", "verdict": "REVERT", "running": False,
            "modes": [
                {"mode": "constrictor", "result": "REVERT"},
                {"mode": "royale", "result": None},
                {"mode": "standard", "result": None},
            ],
        }, mode_timings=[])
        self.assertEqual(st2["header_status"], "WORSE")
        self.assertEqual(st2["modes"][0]["chip"], "WORSE")
        self.assertEqual(st2["modes"][1]["chip"], "QUEUED")

        st3 = dash.build_api_data({"target": "PARITY", "verdict": "PARITY",
                                   "running": False, "modes": [
                                       {"mode": "constrictor", "result": "PARITY"},
                                       {"mode": "royale", "result": "NOT_WORSE"},
                                       {"mode": "standard", "result": "PARITY"},
                                   ]}, mode_timings=[])
        self.assertEqual(st3["header_status"], "EQUAL")
        self.assertTrue(all(m["chip"] == "EQUAL" for m in st3["modes"]))

    def test_build_api_data_always_has_three_modes_in_order(self):
        data = dash.build_api_data({"modes": []}, mode_timings=[])
        self.assertEqual([m["mode"] for m in data["modes"]], dash.MODES)
        self.assertEqual([m["label"] for m in data["modes"]],
                         [dash.MODE_LABELS[m] for m in dash.MODES])
        self.assertIn("eta", data)
        self.assertNotIn("pool", json.dumps(data))
        self.assertNotIn("duel", json.dumps(data))

    def test_html_render_mentions_three_mode_matrix_not_pool_duel(self):
        html = dash.render_html_with_state(dash.build_api_data({}, mode_timings=[]))
        self.assertIn("Validation Pipeline", html)
        self.assertNotIn("Self-Play Matrix", html)
        for label in dash.MODE_LABELS.values():
            self.assertIn(label, html)
        self.assertNotIn("Duel", html)
        self.assertNotIn("Pool Gate", html)

    def test_reporter_streams_state_and_timings(self):
        import ab_test as ab
        dec = ab.dec

        class FakeDash:
            def __init__(self):
                self.updates = []
                self.timings = []
            def update(self, state):
                self.updates.append(state)
                return True
            def record_mode(self, mode, games, elapsed):
                self.timings.append((mode, games, elapsed))
                return True

        fd = FakeDash()
        rep = ab.DashboardReporter("desc", "IMPROVEMENT", dash.MODES, 800, fd)
        rep.start_mode("constrictor")
        mon = dec.ModeMonitor("IMPROVEMENT", max_games=800)
        mon.update(1.0)
        rep.update_game("constrictor", mon, 2.5)
        rep.finish_mode("constrictor", {"result": "KEEP", "reason": "ok",
                                        "games": 30, "sum_d": 30.0, "turns": 100}, 12.0)
        rep.finish_run("KEEP")
        self.assertGreaterEqual(len(fd.updates), 4)
        self.assertEqual(fd.updates[-1]["verdict"], "KEEP")
        self.assertFalse(fd.updates[-1]["running"])
        modes = {m["mode"]: m for m in fd.updates[-1]["modes"]}
        self.assertEqual(modes["constrictor"]["status"], "done")
        self.assertEqual(fd.timings, [("constrictor", 30, 12.0)])

    def test_server_client_update_and_record_mode(self):
        with tempfile.TemporaryDirectory() as td:
            timings_path = Path(td) / "mode_timings.json"
            state = dash.DashboardServerState(timings_path=timings_path)
            srv = dash.start_dashboard_server(state, port=0)
            thread = threading.Thread(target=srv.serve_forever, daemon=True)
            thread.start()
            try:
                port = srv.server_address[1]
                client = dash.DashboardClient(port=port)
                self.assertTrue(client.is_running())
                ok = client.update({
                    "desc": "test run", "target": "IMPROVEMENT", "running": True,
                    "verdict": None, "max_games": 800,
                    "modes": [{"mode": "constrictor", "games": 5, "max_games": 800,
                               "status": "running", "wall_seconds": 4.0}],
                })
                self.assertTrue(ok)
                with urllib.request.urlopen(
                        urllib.request.Request(f"http://127.0.0.1:{port}/api/data"),
                        timeout=2) as resp:
                    data = json.loads(resp.read().decode())
                self.assertEqual(data["header_status"], "RUNNING")
                self.assertEqual([m["mode"] for m in data["modes"]], dash.MODES)
                with urllib.request.urlopen(
                        urllib.request.Request(f"http://127.0.0.1:{port}/favicon.svg"),
                        timeout=2) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertIn("svg", resp.read().decode())
                self.assertTrue(client.record_mode("constrictor", 5, 4.0))
                time.sleep(0.05)
                self.assertTrue(timings_path.is_file())
                entries = json.loads(timings_path.read_text())
                self.assertEqual(entries[-1]["mode"], "constrictor")
            finally:
                srv.shutdown()
                srv.server_close()


if __name__ == "__main__":
    unittest.main()
