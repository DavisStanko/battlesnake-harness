import unittest
from unittest import mock

import ab_test
from ab_test import GameStats, Opponent


class TestHealthAlarm(unittest.TestCase):
    def test_five_consecutive_errors_drop(self):
        o = Opponent("a", "A", "http://x", "A")
        for i in range(4):
            self.assertIsNone(o.record(True, "standard", i + 1))
        trig = o.record(True, "standard", 5)
        self.assertIsNotNone(trig)
        self.assertIn("5 consecutive", trig)
        self.assertTrue(o.dropped)

    def test_min_500_before_rolling_trigger(self):
        o = Opponent("a", "A", "http://x", "A")
        # 499 requests with 11 errors interleaved (2.2% but total < 500) -> no drop
        for k in range(499):
            err = k in (0, 10, 20, 30, 40, 50, 60, 70, 80, 90, 100)
            self.assertIsNone(o.record(err, "standard", k + 1))
        self.assertFalse(o.dropped)
        # 500th request (success): last-500 rate 11/500 = 2.2% > 2% -> drop
        trig = o.record(False, "standard", 500)
        self.assertIsNotNone(trig)
        self.assertIn("rolling", trig)
        self.assertTrue(o.dropped)

    def test_under_two_percent_does_not_drop(self):
        o = Opponent("a", "A", "http://x", "A")
        # 10 errors in 1000 requests = 1.0% -> stays alive
        for k in range(1000):
            err = k in {50, 100, 150, 200, 250, 300, 350, 400, 450, 500}
            self.assertIsNone(o.record(err, "standard", k + 1))
        self.assertFalse(o.dropped)

    def test_drop_leaves_mode_inconclusive(self):
        a = Opponent("a", "A", "http://a", "AuthA")
        b = Opponent("b", "B", "http://b", "AuthB")

        def fake(mode, v, bl, oa, ob, gnum, seed, drop_sink=None):
            oa.dropped = True
            oa.drop_trigger = "test"
            if drop_sink is not None:
                drop_sink.append((oa.name, "test", gnum))
            gs = GameStats()
            gs.turns = 1
            gs.d = 0.0
            return gs

        with mock.patch.object(ab_test, "simulate_game", side_effect=fake):
            res = ab_test.run_mode("standard", [a, b], None, None, "PARITY", False, max_games=10)
        self.assertEqual(res["result"], "INCONCLUSIVE")
        self.assertIn(("A", "test", 1), res["drops"])


if __name__ == "__main__":
    unittest.main()
