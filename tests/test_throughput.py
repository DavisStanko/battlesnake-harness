import json
import os
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

import ab_test
from ab_test import GameStats, HarnessGameError, Opponent


class _UpHandler(BaseHTTPRequestHandler):
    def do_POST(self):
        n = int(self.headers.get("Content-Length", "0"))
        self.rfile.read(n)
        body = json.dumps({"move": "up"}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


class TestThroughput(unittest.TestCase):
    def test_score_roles_when_both_locals_die_same_turn_opponents_draw(self):
        role_of = {"variant_variant": "variant", "baseline_baseline": "baseline",
                   "opp_oa": "opp", "opp_ob": "opp"}
        death = {"variant_variant": 10, "baseline_baseline": 10,
                 "opp_oa": None, "opp_ob": None}
        pts = ab_test.score_roles(role_of, death)
        self.assertAlmostEqual(pts["variant"], 0.5)
        self.assertAlmostEqual(pts["baseline"], 0.5)
        self.assertEqual(pts["variant"], pts["baseline"])
        self.assertAlmostEqual(pts["opp"], 2.5)

    def test_both_locals_dead_helper(self):
        role_of = {"variant_variant": "variant", "baseline_baseline": "baseline",
                   "opp_oa": "opp", "opp_ob": "opp"}
        alive_both_opps = [{"id": "opp_oa"}, {"id": "opp_ob"}]
        self.assertTrue(ab_test.both_locals_dead(alive_both_opps, role_of))
        self.assertFalse(ab_test.both_locals_dead(
            alive_both_opps + [{"id": "variant_variant"}], role_of))
        self.assertFalse(ab_test.both_locals_dead(
            alive_both_opps + [{"id": "baseline_baseline"}], role_of))

    def test_concurrent_games_is_eight(self):
        self.assertEqual(ab_test.MAX_CONCURRENT_GAMES, 8)
        self.assertFalse(hasattr(ab_test, "author_concurrency_cap"))
        self.assertFalse(hasattr(ab_test, "_LocalWorker"))

    def test_turn_limit_is_2000_and_not_scored(self):
        self.assertEqual(ab_test.HARNESS_TURN_LIMIT, 2000)
        self.assertFalse(hasattr(ab_test, "MAX_TURNS"))
        opps = [Opponent("a", "A", "http://a", "authA"), Opponent("b", "B", "http://b", "authB")]

        def fake(*args, **kwargs):
            raise HarnessGameError("reached 2000 turns")

        with mock.patch.object(ab_test, "simulate_game", side_effect=fake):
            res = ab_test.run_mode("standard", opps, None, None, "PARITY", False, max_games=3)
        self.assertEqual(res["games"], 0)

    def test_local_move_pool_computes_moves(self):
        pool = ab_test.LocalMovePool("example_snakes.baseline", "example_snakes.baseline", workers=2)
        try:
            pool.warmup()
            snakes = [
                {"id": "variant_a", "name": "variant", "health": 100,
                 "body": [{"x": 5, "y": 5}] * 3, "head": {"x": 5, "y": 5}, "length": 3},
                {"id": "baseline_b", "name": "baseline", "health": 100,
                 "body": [{"x": 1, "y": 1}] * 3, "head": {"x": 1, "y": 1}, "length": 3},
            ]
            payload = ab_test.build_payload("standard", "g1", 0, snakes, [], [], snakes[0])
            futs = [pool.submit("baseline", payload, "standard") for _ in range(2)]
            for fut in futs:
                mv, dt = fut.result()
                self.assertIn(mv, ("up", "down", "left", "right"))
                self.assertGreaterEqual(dt, 0.0)
        finally:
            pool.shutdown()

    def test_simulate_game_constrictor_with_local_mock_opponents(self):
        srv = ThreadingHTTPServer(("127.0.0.1", 0), _UpHandler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            port = srv.server_address[1]
            oa = Opponent("oa", "OA", f"http://127.0.0.1:{port}", "AuthA")
            ob = Opponent("ob", "OB", f"http://127.0.0.1:{port}", "AuthB")
            pool = ab_test.LocalMovePool("example_snakes.baseline",
                                         "example_snakes.baseline", workers=2)
            try:
                gs = ab_test.simulate_game("constrictor", "example_snakes.baseline",
                                           "example_snakes.baseline", oa, ob, 1, 123,
                                           local_pool=pool)
            finally:
                pool.shutdown()
            self.assertGreater(gs.turns, 0)
            self.assertLess(gs.turns, 2000)
            self.assertIn("variant", gs.points)
            self.assertIn("baseline", gs.points)
            self.assertGreaterEqual(gs.d, -3.0)
            self.assertLessEqual(gs.d, 3.0)
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
