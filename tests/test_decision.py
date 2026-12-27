import math
import unittest

import ab_test

dec = ab_test.dec


class TestDecision(unittest.TestCase):
    def test_placement_points(self):
        self.assertEqual(dec.placement_points([1, 2, 3, 4]), [3, 2, 1, 0])
        self.assertEqual(dec.placement_points([1, 1, 3, 4]), [2.5, 2.5, 1, 0])
        self.assertEqual(dec.placement_points([1, 1, 1, 4]), [2, 2, 2, 0])
        self.assertEqual(dec.placement_points([1, 2, 2, 4]), [3, 1.5, 1.5, 0])
        self.assertEqual(dec.placement_points([1, 1, 1, 1]), [1.5, 1.5, 1.5, 1.5])
        self.assertEqual(dec.placement_points([1, 2, 3, 3]), [3, 2, 0.5, 0.5])

    def test_constants(self):
        self.assertEqual(dec.MODES, ["constrictor", "royale", "standard"])
        self.assertEqual(dec.MAX_GAMES, 400)
        self.assertEqual(dec.MIN_GAMES, 30)
        self.assertEqual(dec.C_WORSE, 2.70)

    def test_boundary(self):
        self.assertAlmostEqual(dec.boundary(400, 2.70), 2.70)
        self.assertAlmostEqual(dec.boundary(30, 2.70), 2.70 * math.sqrt(400 / 30))
        self.assertAlmostEqual(dec.barrier(2.70), 2.70 * math.sqrt(400))

    def test_monitor_pass_early(self):
        m = dec.ModeMonitor(max_games=100)
        res = None
        n = 0
        while res is None and n < 100:
            n += 1
            res = m.update(3.0)
        self.assertIsNotNone(res)
        self.assertEqual(res[0], "PASS")
        self.assertLess(n, 60)

    def test_monitor_regression(self):
        m = dec.ModeMonitor()
        res = None
        n = 0
        while res is None and n < 400:
            n += 1
            res = m.update(-3.0)
        self.assertIsNotNone(res)
        self.assertEqual(res[0], "REGRESSION")
        self.assertLess(n, 60)

    def test_monitor_neutral_keeps_at_cap(self):
        m = dec.ModeMonitor(max_games=60)
        res = None
        for i in range(60):
            res = m.update(1.0 if i % 2 == 0 else -1.0)
        self.assertIsNotNone(res)
        self.assertEqual(res[0], "PASS")
        self.assertIn("no regression in 60 games", res[1])

    def test_run_logic_keep_revert(self):
        def src_pos(mode):
            for _ in range(400):
                yield 3.0

        res = dec.run_ab_test(src_pos)
        self.assertEqual(res["verdict"], "KEEP")
        self.assertTrue(all(v == "PASS" for v in res["modes"].values()))

        def src_neg(mode):
            for _ in range(400):
                yield -3.0 if mode == "constrictor" else 0.0

        res = dec.run_ab_test(src_neg)
        self.assertEqual(res["verdict"], "REVERT")
        self.assertEqual(res["mode"], "constrictor")

    def test_no_improvement_required_for_keep(self):
        def src_neutral(mode):
            for i in range(400):
                yield 1.0 if i % 2 == 0 else -1.0

        res = dec.run_ab_test(src_neutral, modes=["standard"])
        self.assertEqual(res["verdict"], "KEEP")
        self.assertEqual(res["modes"]["standard"], "PASS")


if __name__ == "__main__":
    unittest.main()
