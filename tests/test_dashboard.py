import json
import threading
import unittest
import urllib.request

import ab_dashboard as dash


class TestDashboard(unittest.TestCase):
    def test_modes_are_single_stage_three_modes(self):
        self.assertEqual(dash.MODES, ["constrictor", "royale", "standard"])
        self.assertEqual(list(dash.MODE_LABELS.keys()), dash.MODES)
        self.assertNotIn("duel", dash.MODES)
        self.assertNotIn("pool", dash.MODES)

    def test_eta_includes_running_and_queued_modes(self):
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
        eta = dash.calculate_eta(data)
        breakdown = {b["mode"]: b for b in eta["breakdown"]}
        self.assertEqual(list(breakdown), ["royale", "standard"])
        # Running royale uses live pace: 40 / 400 * 60 = 6 s/game -> 600s.
        self.assertEqual(breakdown["royale"]["rate_source"], "live")
        self.assertAlmostEqual(breakdown["royale"]["games_per_second"], 0.1, places=4)
        self.assertAlmostEqual(breakdown["royale"]["seconds_per_game"], 10.0, places=2)
        self.assertAlmostEqual(breakdown["royale"]["eta_seconds"], 600.0, places=1)
        # Queued standard is scaled from live royale pace by mode cost ratio.
        std_spg = 10.0 * (dash.MODE_RELATIVE_COST["standard"] /
                          dash.MODE_RELATIVE_COST["royale"])
        self.assertEqual(breakdown["standard"]["rate_source"], "scaled")
        self.assertAlmostEqual(
            breakdown["standard"]["seconds_per_game"], std_spg, places=2)
        self.assertAlmostEqual(
            breakdown["standard"]["eta_seconds"], 100 * std_spg, places=1)
        self.assertAlmostEqual(
            eta["total_eta_seconds"], 600.0 + 100 * std_spg, places=1)
        self.assertTrue(eta["eta_available"])

    def test_eta_scales_queued_modes_from_running_constrictor(self):
        data = {
            "max_games": 100,
            "modes": [
                {"mode": "constrictor", "games": 10, "max_games": 100,
                 "status": "running", "wall_seconds": 20.0},
                {"mode": "royale", "games": 0, "max_games": 100, "status": "queued"},
                {"mode": "standard", "games": 0, "max_games": 100, "status": "queued"},
            ],
        }
        eta = dash.calculate_eta(data)
        breakdown = {b["mode"]: b for b in eta["breakdown"]}
        self.assertEqual(breakdown["constrictor"]["rate_source"], "live")
        self.assertAlmostEqual(breakdown["constrictor"]["seconds_per_game"], 2.0, places=2)
        self.assertEqual(breakdown["royale"]["rate_source"], "scaled")
        self.assertAlmostEqual(
            breakdown["royale"]["seconds_per_game"], 2.0 * dash.MODE_RELATIVE_COST["royale"], places=2)
        self.assertEqual(breakdown["standard"]["rate_source"], "scaled")
        self.assertAlmostEqual(
            breakdown["standard"]["seconds_per_game"], 2.0 * dash.MODE_RELATIVE_COST["standard"], places=2)
        expected = (90 * 2.0 + 100 * 2.0 * dash.MODE_RELATIVE_COST["royale"]
                    + 100 * 2.0 * dash.MODE_RELATIVE_COST["standard"])
        self.assertAlmostEqual(eta["total_eta_seconds"], expected, places=1)

    def test_eta_uses_completed_mode_anchor_before_next_mode_has_games(self):
        data = {
            "max_games": 100,
            "modes": [
                {"mode": "constrictor", "games": 100, "max_games": 100,
                 "status": "done", "result": "PARITY", "wall_seconds": 200.0},
                {"mode": "royale", "games": 0, "max_games": 100,
                 "status": "running", "wall_seconds": 0.0},
                {"mode": "standard", "games": 0, "max_games": 100, "status": "queued"},
            ],
        }
        eta = dash.calculate_eta(data)
        breakdown = {b["mode"]: b for b in eta["breakdown"]}
        self.assertEqual(breakdown["royale"]["rate_source"], "scaled")
        self.assertAlmostEqual(
            breakdown["royale"]["seconds_per_game"], 2.0 * dash.MODE_RELATIVE_COST["royale"], places=2)
        self.assertAlmostEqual(
            breakdown["standard"]["seconds_per_game"], 2.0 * dash.MODE_RELATIVE_COST["standard"], places=2)
        self.assertTrue(eta["eta_available"])

    def test_eta_blank_when_nothing_running(self):
        for data in (
            {},
            {"max_games": 100, "modes": [
                {"mode": "constrictor", "games": 0, "max_games": 100, "status": "queued"},
                {"mode": "royale", "games": 12, "max_games": 100, "status": "done", "wall_seconds": 50.0},
            ]},
        ):
            eta = dash.calculate_eta(data)
            self.assertIsNone(eta["total_eta_seconds"])
            self.assertFalse(eta["eta_available"])
            self.assertEqual(eta["breakdown"], [])

    def test_eta_blank_while_running_before_first_game(self):
        data = {"max_games": 100, "modes": [
            {"mode": "standard", "games": 0, "max_games": 100,
             "status": "running", "wall_seconds": 4.0},
        ]}
        eta = dash.calculate_eta(data)
        self.assertIsNone(eta["total_eta_seconds"])
        self.assertFalse(eta["eta_available"])

    def test_chips_and_header_status(self):
        st = dash.build_api_data({
            "target": "IMPROVEMENT", "verdict": None, "running": True,
            "modes": [
                {"mode": "constrictor", "result": "KEEP"},
                {"mode": "royale", "result": None},
                {"mode": "standard", "result": None},
            ],
        })
        self.assertEqual(st["header_status"], "RUNNING")
        chips = {m["mode"]: m["chip"] for m in st["modes"]}
        self.assertEqual(chips["constrictor"], "BETTER")
        self.assertEqual(chips["royale"], "QUEUED")
        self.assertEqual(chips["standard"], "QUEUED")

        active = dash.build_api_data({
            "target": "PARITY", "verdict": None, "running": True,
            "modes": [{"mode": "royale", "status": "running", "result": None}],
        })
        self.assertEqual([m["mode"] for m in active["modes"]], ["royale"])
        self.assertEqual(active["modes"][0]["chip"], "RUNNING")

        st2 = dash.build_api_data({
            "target": "PARITY", "verdict": "REVERT", "running": False,
            "modes": [
                {"mode": "constrictor", "result": "REVERT"},
                {"mode": "royale", "result": None},
                {"mode": "standard", "result": None},
            ],
        })
        self.assertEqual(st2["header_status"], "WORSE")
        self.assertEqual(st2["modes"][0]["chip"], "WORSE")
        self.assertEqual(st2["modes"][1]["chip"], "QUEUED")

        st3 = dash.build_api_data({"target": "PARITY", "verdict": "PARITY",
                                   "running": False, "modes": [
                                       {"mode": "constrictor", "result": "PARITY"},
                                       {"mode": "royale", "result": "NOT_WORSE"},
                                       {"mode": "standard", "result": "PARITY"},
                                   ]})
        self.assertEqual(st3["header_status"], "EQUAL")
        self.assertTrue(all(m["chip"] == "EQUAL" for m in st3["modes"]))

        st4 = dash.build_api_data({"target": "PARITY", "verdict": "PARITY",
                                   "running": False, "modes": [
                                       {"mode": "constrictor", "result": "NOT_WORSE"},
                                       {"mode": "royale", "result": "KEEP"},
                                       {"mode": "standard", "result": "PARITY"},
                                   ]})
        self.assertEqual(st4["header_status"], "BETTER")
        chips4 = {m["mode"]: m["chip"] for m in st4["modes"]}
        self.assertEqual(chips4["royale"], "BETTER")

        st5 = dash.build_api_data({"target": "PARITY", "verdict": "REVERT",
                                   "running": False, "modes": [
                                       {"mode": "constrictor", "result": "KEEP"},
                                       {"mode": "royale", "result": "REVERT"},
                                       {"mode": "standard", "result": None},
                                   ]})
        self.assertEqual(st5["header_status"], "WORSE")

    def test_build_api_data_always_has_three_modes_in_order(self):
        data = dash.build_api_data({"modes": []})
        self.assertEqual([m["mode"] for m in data["modes"]], dash.MODES)
        self.assertEqual([m["label"] for m in data["modes"]],
                         [dash.MODE_LABELS[m] for m in dash.MODES])
        self.assertIn("eta", data)
        self.assertIsInstance(data["server_time"], float)
        self.assertNotIn("pool", json.dumps(data))
        self.assertNotIn("duel", json.dumps(data))

    def test_build_api_data_only_selected_modes(self):
        data = dash.build_api_data({
            "max_games": 100, "running": True,
            "modes": [{"mode": "royale", "games": 10, "wall_seconds": 50.0,
                       "status": "running"}],
        })
        self.assertEqual([m["mode"] for m in data["modes"]], ["royale"])
        self.assertEqual(data["modes"][0]["label"], "Royale 4P")
        self.assertEqual(data["modes"][0]["chip"], "RUNNING")
        self.assertEqual([b["mode"] for b in data["eta"]["breakdown"]], ["royale"])

    def test_html_render_mentions_three_mode_matrix_not_pool_duel(self):
        html = dash.render_html_with_state(dash.build_api_data({}))
        self.assertIn("Validation Pipeline", html)
        self.assertNotIn("Self-Play Matrix", html)
        for label in dash.MODE_LABELS.values():
            self.assertIn(label, html)
        self.assertNotIn("Duel", html)
        self.assertNotIn("Pool Gate", html)

    def test_reporter_streams_state(self):
        import ab_test as ab
        dec = ab.dec

        class FakeDash:
            def __init__(self):
                self.updates = []
            def update(self, state):
                self.updates.append(state)
                return True

        fd = FakeDash()
        rep = ab.DashboardReporter("desc", "IMPROVEMENT", dash.MODES, 800, fd)
        rep.start_mode("constrictor")
        started = {m["mode"]: m for m in fd.updates[-1]["modes"]}["constrictor"]
        self.assertIsInstance(started["started_at"], float)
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
        self.assertEqual(modes["constrictor"]["games"], 30)
        self.assertEqual(modes["constrictor"]["max_games"], 30)


    def test_dead_active_pid_clears_stale_running_and_eta(self):
        import os
        dead_pid = 99999999
        self.assertFalse(dash._pid_alive(dead_pid))
        data = dash.build_api_data({
            "desc": "stale run",
            "target": "IMPROVEMENT",
            "running": True,
            "active_pid": dead_pid,
            "started_at": 1000.0,
            "elapsed_seconds": 94.5,
            "max_games": 400,
            "modes": [{"mode": "royale", "games": 12, "max_games": 400,
                       "status": "running", "wall_seconds": 94.24}],
        })
        self.assertFalse(data["running"])
        self.assertTrue(data.get("aborted"))
        self.assertIsNone(data["eta"]["total_eta_seconds"])
        self.assertFalse(data["eta"]["eta_available"])
        self.assertEqual(data["modes"][0]["chip"], "ABORTED")
        # Live pid stays running.
        live = dash.build_api_data({
            "running": True, "active_pid": os.getpid(), "max_games": 10,
            "modes": [{"mode": "constrictor", "games": 2, "max_games": 10,
                       "status": "running", "wall_seconds": 4.0}],
        })
        self.assertTrue(live["running"])

    def test_server_client_update(self):
        state = dash.DashboardServerState()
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
            self.assertEqual([m["mode"] for m in data["modes"]], ["constrictor"])
            self.assertEqual(data["modes"][0]["chip"], "RUNNING")
            live_con = 4.0 / 5.0
            expected = 795 * live_con
            self.assertAlmostEqual(data["eta"]["total_eta_seconds"], expected, places=1)
            with urllib.request.urlopen(
                    urllib.request.Request(f"http://127.0.0.1:{port}/favicon.svg"),
                    timeout=2) as resp:
                self.assertEqual(resp.status, 200)
                self.assertIn("svg", resp.read().decode())
        finally:
            srv.shutdown()
            srv.server_close()

if __name__ == "__main__":
    unittest.main()
