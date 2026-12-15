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
        self.assertEqual(dec.MAX_GAMES, 800)
        self.assertEqual(dec.MIN_GAMES, 30)
        self.assertEqual(dec.C_BETTER, 2.70)
        self.assertEqual(dec.C_WORSE, 2.70)

    def test_boundary(self):
        self.assertAlmostEqual(dec.boundary(800, 2.70), 2.70)
        self.assertAlmostEqual(dec.boundary(30, 2.70), 2.70 * math.sqrt(800 / 30))
        self.assertAlmostEqual(dec.barrier(2.70), 2.70 * math.sqrt(800))

    def test_monitor_keep_improvement(self):
        m = dec.ModeMonitor("IMPROVEMENT")
        res = n = None
        n = 0
        while res is None and n < 800:
            n += 1
            res = m.update(3.0)
        self.assertIsNotNone(res)
        self.assertEqual(res[0], "KEEP")
        self.assertLess(n, 60)

    def test_monitor_revert(self):
        m = dec.ModeMonitor("IMPROVEMENT")
        res = None
        n = 0
        while res is None and n < 800:
            n += 1
            res = m.update(-3.0)
        self.assertIsNotNone(res)
        self.assertEqual(res[0], "REVERT")

    def test_parity_target_run_verdict(self):
        # A mode may cross BETTER and stop under a PARITY target, but the run verdict stays PARITY.
        def src(mode):
            for _ in range(800):
                yield 3.0

        self.assertEqual(dec.run_ab_test("PARITY", src)["verdict"], "PARITY")

    def test_run_logic_keep_revert(self):
        def src_pos(mode):
            for _ in range(800):
                yield 3.0 if mode == "standard" else 0.0

        self.assertEqual(dec.run_ab_test("IMPROVEMENT", src_pos)["verdict"], "KEEP")

        def src_neg(mode):
            for _ in range(800):
                yield -3.0 if mode == "constrictor" else 0.0

        res = dec.run_ab_test("IMPROVEMENT", src_neg)
        self.assertEqual(res["verdict"], "REVERT")
        self.assertEqual(res["mode"], "constrictor")


if __name__ == "__main__":
    unittest.main()
