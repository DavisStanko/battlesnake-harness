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
        self.assertEqual(dec.C_BETTER, 2.70)
        self.assertEqual(dec.C_WORSE, 2.70)

    def test_boundary(self):
        self.assertAlmostEqual(dec.boundary(400, 2.70), 2.70)
        self.assertAlmostEqual(dec.boundary(30, 2.70), 2.70 * math.sqrt(400 / 30))
        self.assertAlmostEqual(dec.barrier(2.70), 2.70 * math.sqrt(400))

    def test_monitor_keep_improvement(self):
        m = dec.ModeMonitor("IMPROVEMENT")
        res = n = None
        n = 0
        while res is None and n < 400:
            n += 1
            res = m.update(3.0)
        self.assertIsNotNone(res)
        self.assertEqual(res[0], "KEEP")
        self.assertLess(n, 60)

    def test_monitor_revert(self):
        m = dec.ModeMonitor("IMPROVEMENT")
        res = None
        n = 0
        while res is None and n < 400:
            n += 1
            res = m.update(-3.0)
        self.assertIsNotNone(res)
        self.assertEqual(res[0], "REVERT")

    def test_parity_target_run_verdict(self):
        # A mode may cross BETTER and stop under a PARITY target, but the run verdict stays PARITY.
        def src(mode):
            for _ in range(400):
                yield 3.0

        self.assertEqual(dec.run_ab_test("PARITY", src)["verdict"], "PARITY")

    def test_run_logic_keep_revert(self):
        def src_pos(mode):
            for _ in range(400):
                yield 3.0 if mode == "standard" else 0.0

        self.assertEqual(dec.run_ab_test("IMPROVEMENT", src_pos)["verdict"], "KEEP")

        def src_neg(mode):
            for _ in range(400):
                yield -3.0 if mode == "constrictor" else 0.0

        res = dec.run_ab_test("IMPROVEMENT", src_neg)
        self.assertEqual(res["verdict"], "REVERT")
        self.assertEqual(res["mode"], "constrictor")

    def test_last_improvement_mode_seals_when_improvement_impossible(self):
        # At game 380: S=-30, ssdev~378 -> BETTER impossible, WORSE still possible.
        vals = []
        for _ in range(175):
            vals.extend((1.0, -1.0))
        vals.extend([-1.0] * 30)
        last = dec.ModeMonitor("IMPROVEMENT", saw_improvement=False,
                               is_last_mode=True)
        res = None
        n = 0
        for d in vals:
            n += 1
            res = last.update(d)
            if res is not None:
                break
        self.assertIsNotNone(res)
        self.assertEqual(res[0], "PARITY")
        self.assertIn("no improvement crossing possible", res[1])
        self.assertLess(n, 400)

        # The same state in a non-last mode still needs both boundaries closed.
        non_last = dec.ModeMonitor("IMPROVEMENT", saw_improvement=False,
                                   is_last_mode=False)
        for d in vals:
            self.assertIsNone(non_last.update(d))

    def test_run_ab_test_passes_last_mode_flag(self):
        vals = []
        for _ in range(175):
            vals.extend((1.0, -1.0))
        vals.extend([-1.0] * 30)
        res = dec.run_ab_test("IMPROVEMENT", lambda mode: iter(vals), modes=["standard"])
        self.assertEqual(res["verdict"], "PARITY")
        self.assertLess(res["games"], 400)


if __name__ == "__main__":
    unittest.main()
