import threading
import time
import unittest
from unittest import mock

import ab_test
from ab_test import GameStats, PoolSnake


def _pool(n=4):
    return [PoolSnake(f"o{i}", f"O{i}", f"http://x{i}") for i in range(n)]


class TestScheduler(unittest.TestCase):
    def test_progress_callback_fires_per_evaluated_game(self):
        pool = _pool(2)
        calls = []

        def fake(mode, v, bl, a, b, gnum, seed, local_pool=None):
            gs = GameStats()
            gs.turns = 1
            gs.d = 0.0
            return gs

        with mock.patch.object(ab_test, "simulate_game", side_effect=fake):
            res = ab_test.run_mode(
                "standard", pool, None, None, "PARITY", False, max_games=5,
                progress_cb=lambda mode, mon, el, gs=None: calls.append((mode, mon.n)))
        self.assertEqual([n for _, n in calls], [1, 2, 3, 4, 5])
        self.assertTrue(all(m == "standard" for m, _ in calls))
        self.assertEqual(res["games"], 5)

    def test_eight_concurrent_games(self):
        pool = _pool(4)
        active = [0]
        max_active = [0]
        lock = threading.Lock()

        def fake(mode, v, bl, a, b, gnum, seed, local_pool=None):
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
            res = ab_test.run_mode("standard", pool, None, None, "PARITY", False, max_games=16)
        self.assertEqual(max_active[0], 8)
        self.assertEqual(res["games"], 16)

    def test_revert_stops_run_early(self):
        pool = _pool(2)

        def fake(mode, v, bl, a, b, gnum, seed, local_pool=None):
            gs = GameStats()
            gs.turns = 1
            gs.d = -3.0
            return gs

        with mock.patch.object(ab_test, "simulate_game", side_effect=fake):
            res = ab_test.run_mode("standard", pool, None, None, "IMPROVEMENT", False, max_games=200)
        self.assertEqual(res["result"], "REVERT")
        self.assertLess(res["games"], 60)

    def test_keep_improvement(self):
        pool = _pool(2)

        def fake(mode, v, bl, a, b, gnum, seed, local_pool=None):
            gs = GameStats()
            gs.turns = 1
            gs.d = 3.0
            return gs

        with mock.patch.object(ab_test, "simulate_game", side_effect=fake):
            res = ab_test.run_mode("standard", pool, None, None, "IMPROVEMENT", False, max_games=200)
        self.assertEqual(res["result"], "KEEP")
        self.assertLess(res["games"], 60)

    def test_last_improvement_mode_seals_when_improvement_impossible(self):
        pool = _pool(2)
        vals = []
        for _ in range(175):
            vals.extend((1.0, -1.0))
        vals.extend([-1.0] * 50)

        def fake(mode, v, bl, a, b, gnum, seed, local_pool=None):
            gs = GameStats()
            gs.turns = 1
            gs.d = vals[gnum - 1]
            return gs

        with mock.patch.object(ab_test, "simulate_game", side_effect=fake):
            res = ab_test.run_mode("standard", pool, None, None, "IMPROVEMENT", False,
                                   max_games=400, is_last_mode=True)
        self.assertEqual(res["result"], "PARITY")
        self.assertIn("no improvement crossing possible", res["reason"])
        self.assertLess(res["games"], 400)

        with mock.patch.object(ab_test, "simulate_game", side_effect=fake):
            res2 = ab_test.run_mode("standard", pool, None, None, "IMPROVEMENT", False,
                                    max_games=400, is_last_mode=False)
        self.assertEqual(res2["result"], "PARITY")
        self.assertNotIn("no improvement crossing possible", res2["reason"])
        self.assertGreater(res2["games"], res["games"])


if __name__ == "__main__":
    unittest.main()
