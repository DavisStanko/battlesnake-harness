import threading
import time
import unittest
from unittest import mock

import ab_test
from ab_test import GameStats, Opponent


class TestScheduler(unittest.TestCase):
    def test_eight_concurrent_games_no_author_rule(self):
        opps = [Opponent(f"o{i}", f"O{i}", f"http://x{i}", "same-author") for i in range(4)]
        active = [0]
        max_active = [0]
        lock = threading.Lock()

        def fake(mode, v, bl, a, b, gnum, seed, drop_sink=None):
            with lock:
                active[0] += 1
                max_active[0] = max(max_active[0], active[0])
            time.sleep(0.05)
            with lock:
                active[0] -= 1
            gs = GameStats()
            gs.turns = 1
            gs.d = 0.0
            return gs

        with mock.patch.object(ab_test, "simulate_game", side_effect=fake):
            res = ab_test.run_mode("standard", opps, None, None, "PARITY", False, max_games=16)
        self.assertEqual(max_active[0], 8)
        self.assertEqual(res["games"], 16)

    def test_revert_stops_run_early(self):
        opps = [Opponent("a", "A", "http://a", "authA"), Opponent("b", "B", "http://b", "authB")]

        def fake(mode, v, bl, a, b, gnum, seed, drop_sink=None):
            gs = GameStats()
            gs.turns = 1
            gs.d = -3.0
            return gs

        with mock.patch.object(ab_test, "simulate_game", side_effect=fake):
            res = ab_test.run_mode("standard", opps, None, None, "IMPROVEMENT", False, max_games=200)
        self.assertEqual(res["result"], "REVERT")
        self.assertLess(res["games"], 60)

    def test_keep_improvement(self):
        opps = [Opponent("a", "A", "http://a", "authA"), Opponent("b", "B", "http://b", "authB")]

        def fake(mode, v, bl, a, b, gnum, seed, drop_sink=None):
            gs = GameStats()
            gs.turns = 1
            gs.d = 3.0
            return gs

        with mock.patch.object(ab_test, "simulate_game", side_effect=fake):
            res = ab_test.run_mode("standard", opps, None, None, "IMPROVEMENT", False, max_games=200)
        self.assertEqual(res["result"], "KEEP")
        self.assertLess(res["games"], 60)


if __name__ == "__main__":
    unittest.main()
