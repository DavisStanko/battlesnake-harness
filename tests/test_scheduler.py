import threading
import time
import unittest
from unittest import mock

import ab_test
from ab_test import GameStats, Opponent


class TestScheduler(unittest.TestCase):
    def test_author_disjoint_and_at_most_3_concurrent(self):
        opps = [Opponent(f"o{i}", f"O{i}", f"http://x{i}", f"auth{i}") for i in range(6)]
        active = []
        max_active = [0]
        overlap = [False]
        lock = threading.Lock()

        def fake(mode, v, bl, a, b, gnum, seed, drop_sink=None):
            au = {a.author, b.author}
            with lock:
                for existing in active:
                    if existing & au:
                        overlap[0] = True
                active.append(au)
                max_active[0] = max(max_active[0], len(active))
            time.sleep(0.03)
            with lock:
                active.remove(au)
            gs = GameStats()
            gs.turns = 1
            gs.d = 0.0
            return gs

        with mock.patch.object(ab_test, "max_concurrent_games", return_value=3), \
                mock.patch.object(ab_test, "simulate_game", side_effect=fake):
            res = ab_test.run_mode("standard", opps, None, None, "PARITY", False, max_games=12)
        self.assertFalse(overlap[0])
        self.assertLessEqual(max_active[0], 3)
        self.assertGreaterEqual(max_active[0], 2)
        self.assertEqual(res["games"], 12)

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
