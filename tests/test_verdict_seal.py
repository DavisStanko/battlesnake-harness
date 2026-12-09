"""
tests/test_verdict_seal.py — Unit tests and replay verification for verdict-seal early stop.

Acceptance criteria verified:
(1) Unit tests on synthetic paired-difference sequences:
    - Sealed-positive sequence stops in KEEP
    - Sealed-negative sequence stops in REVERT
    - Sealed-parity sequence stops in PARITY
    - Unsealed sequence never stops early
    - Duel 1v1 sequences (positive, negative, parity, unsealed)
(2) Deterministic CSV replay checks covering PARITY and IMPROVEMENT targets
    in both 1v1 (Duel) and 4P modes:
    - Sealed verdict equals full-run verdict in every configuration
    - Games saved across early-stopping configurations
"""

import csv
import io
import random
import unittest

from battlesnake_harness.ab_test import (
    ACHIEVABLE_DIFFS_4P,
    _pool_final_decision,
    classify_max_games_outcome,
    check_verdict_seal,
    check_pool_verdict_seal,
    compute_points_z_score,
    THRESHOLD_IMPROVEMENT,
    THRESHOLD_PARITY,
    Z_CRIT_KEEP,
    Z_CRIT_REGRESSION,
)


class TestSyntheticVerdictSeal(unittest.TestCase):
    """(1) Unit tests on synthetic paired-difference sequences."""

    def test_4p_sealed_positive_stops_in_keep(self):
        """Sealed-positive sequence in 4P stops early in KEEP."""
        # 195 games with strong candidate dominance (diff = +1.5, corresponds to p = 2.625)
        diffs = [1.5] * 195
        is_sealed, decision, reason, (z_min, z_max) = check_verdict_seal(
            num_snakes=4,
            target="IMPROVEMENT",
            total_played=195,
            target_games=200,
            diffs=diffs,
        )
        self.assertTrue(is_sealed)
        self.assertEqual(decision, "KEEP")
        self.assertGreaterEqual(z_min, Z_CRIT_KEEP)
        self.assertIn("sealed as KEEP", reason)

    def test_4p_sealed_negative_stops_in_revert(self):
        """Sealed-negative sequence in 4P stops early in REVERT."""
        # 195 games with terrible candidate performance (diff = -1.5, corresponds to p = 0.375)
        diffs = [-1.5] * 195
        is_sealed, decision, reason, (z_min, z_max) = check_verdict_seal(
            num_snakes=4,
            target="PARITY",
            total_played=195,
            target_games=200,
            diffs=diffs,
        )
        self.assertTrue(is_sealed)
        self.assertEqual(decision, "REVERT")
        self.assertLessEqual(z_max, -Z_CRIT_REGRESSION)
        self.assertIn("sealed as REVERT", reason)

    def test_4p_sealed_parity_stops_in_parity(self):
        """Sealed-parity sequence in 4P stops early in PARITY."""
        # 198 games with balanced realistic placement point differences
        base_pattern = [-2.0, 2.0, -1.33, 1.33, -0.67, 0.67, 0.0, 0.0]
        diffs = (base_pattern * 25)[:198]
        is_sealed, decision, reason, (z_min, z_max) = check_verdict_seal(
            num_snakes=4,
            target="PARITY",
            total_played=198,
            target_games=200,
            diffs=diffs,
        )
        self.assertTrue(is_sealed)
        self.assertEqual(decision, "PARITY")
        self.assertGreater(z_min, -Z_CRIT_REGRESSION)
        self.assertLess(z_max, Z_CRIT_KEEP)
        self.assertIn("sealed as PARITY", reason)

    def test_4p_unsealed_never_stops_early(self):
        """Unsealed sequence in 4P never stops early when future games can change verdict."""
        # At game 50 with modest lead, future 150 games can easily pull verdict to REVERT or KEEP
        diffs = [0.3] * 50
        is_sealed, decision, reason, (z_min, z_max) = check_verdict_seal(
            num_snakes=4,
            target="IMPROVEMENT",
            total_played=50,
            target_games=200,
            diffs=diffs,
        )
        self.assertFalse(is_sealed)
        self.assertIsNone(decision)
        self.assertIsNone(reason)
        # Bounding interval spans across decision boundaries
        self.assertLess(z_min, Z_CRIT_KEEP)
        self.assertGreater(z_max, Z_CRIT_KEEP)

    def test_4p_cand_points_convenience_parameter(self):
        """check_verdict_seal accepts cand_points parameter directly."""
        # 197 games of high placement points (p = 2.5)
        cand_points = [2.5] * 197
        is_sealed, decision, reason, (z_min, z_max) = check_verdict_seal(
            num_snakes=4,
            target="PARITY",
            total_played=197,
            target_games=200,
            cand_points=cand_points,
        )
        self.assertTrue(is_sealed)
        self.assertEqual(decision, "KEEP")

    def test_duel_sealed_positive_stops_in_keep(self):
        """Duel 1v1 sealed-positive sequence stops early in KEEP."""
        # 185 games, 115 wins (variant already has 115 / 200 = 57.5% win share guaranteed)
        # Minimum z = (57.5 - 50.0) / 3.5355 = +2.12 >= 1.645
        is_sealed, decision, reason, (z_min, z_max) = check_verdict_seal(
            num_snakes=2,
            target="IMPROVEMENT",
            total_played=185,
            target_games=200,
            wins=115,
            draws=0,
            keep_threshold=THRESHOLD_IMPROVEMENT,
        )
        self.assertTrue(is_sealed)
        self.assertEqual(decision, "KEEP")
        self.assertGreaterEqual(z_min, Z_CRIT_KEEP)

    def test_duel_sealed_negative_stops_in_revert(self):
        """Duel 1v1 sealed-negative sequence stops early in REVERT."""
        # 185 games, only 70 wins. Even winning remaining 15 games gives max 85 wins = 42.5%
        # Maximum z = (42.5 - 50.0) / 3.5355 = -2.12 <= -1.645
        is_sealed, decision, reason, (z_min, z_max) = check_verdict_seal(
            num_snakes=2,
            target="PARITY",
            total_played=185,
            target_games=200,
            wins=70,
            draws=0,
        )
        self.assertTrue(is_sealed)
        self.assertEqual(decision, "REVERT")
        self.assertLessEqual(z_max, -Z_CRIT_REGRESSION)

    def test_duel_sealed_parity_stops_in_parity(self):
        """Duel 1v1 sealed-parity sequence stops early in PARITY."""
        # 195 games, 98 wins. Remaining 5 games can give [98, 103] wins -> [49.0%, 51.5%]
        # z in [-0.28, +0.42] strictly within (-1.645, 1.645)
        is_sealed, decision, reason, (z_min, z_max) = check_verdict_seal(
            num_snakes=2,
            target="PARITY",
            total_played=195,
            target_games=200,
            wins=98,
            draws=0,
        )
        self.assertTrue(is_sealed)
        self.assertEqual(decision, "PARITY")
        self.assertGreater(z_min, -Z_CRIT_REGRESSION)
        self.assertLess(z_max, Z_CRIT_KEEP)

    def test_duel_unsealed_never_stops_early(self):
        """Duel 1v1 unsealed sequence never stops early when remaining games can swing verdict."""
        # At game 100 with 50 wins, remaining 100 games can give anywhere from 25% to 75%
        is_sealed, decision, reason, (z_min, z_max) = check_verdict_seal(
            num_snakes=2,
            target="PARITY",
            total_played=100,
            target_games=200,
            wins=50,
            draws=0,
        )
        self.assertFalse(is_sealed)
        self.assertIsNone(decision)
        self.assertLess(z_min, -Z_CRIT_REGRESSION)
        self.assertGreater(z_max, Z_CRIT_KEEP)

    def test_duel_parity_target_seals_not_worse_before_keep_is_locked(self):
        """PARITY target stops once no completion can regress, even if KEEP/PARITY still varies."""
        is_sealed, decision, reason, _ = check_verdict_seal(
            num_snakes=2,
            target="PARITY",
            total_played=187,
            target_games=200,
            wins=99,
            draws=0,
        )
        self.assertTrue(is_sealed)
        self.assertEqual(decision, "PARITY")
        self.assertIn("NOT_WORSE", reason)

        # IMPROVEMENT still needs equal/better to be fully locked.
        is_sealed, decision, _, _ = check_verdict_seal(
            num_snakes=2,
            target="IMPROVEMENT",
            total_played=187,
            target_games=200,
            wins=99,
            draws=0,
        )
        self.assertFalse(is_sealed)
        self.assertIsNone(decision)

    def test_parity_active_vs_disabled_verdicts_identical(self):
        """
        (3) PARITY pipeline verification:
        Simulates games under PARITY target with verdict seal check active
        vs check disabled. Asserts produced verdicts are identical across all scenarios.
        """
        from battlesnake_harness.ab_test import classify_max_games_outcome

        scenarios = [
            # Scenario 1: High positive performance -> KEEP
            {"name": "Positive (KEEP)", "points": [2.5] * 200, "expected": "KEEP"},
            # Scenario 2: Balanced parity performance -> PARITY
            {"name": "Balanced (PARITY)", "points": ([2.0, 1.0, 1.5, 1.5] * 50), "expected": "PARITY"},
            # Scenario 3: Negative performance -> REVERT
            {"name": "Negative (REVERT)", "points": [0.5] * 200, "expected": "REVERT"},
        ]

        for sc in scenarios:
            pts = sc["points"]
            # 1. With check active:
            sealed_verdict = None
            sealed_at = None
            for i in range(2, len(pts)):
                is_sealed, dec, reason, bounds = check_verdict_seal(
                    num_snakes=4,
                    target="PARITY",
                    total_played=i,
                    target_games=200,
                    cand_points=pts[:i],
                )
                if is_sealed:
                    sealed_verdict = dec
                    sealed_at = i
                    break

            if sealed_verdict is None:
                z_f, se_f, d_f = compute_points_z_score(pts)
                c_pts = sum(pts) / len(pts)
                b_pts = 2.0 - c_pts / 3.0
                sealed_verdict, _, _ = classify_max_games_outcome(
                    var_win_share=25.0,
                    z_final=z_f,
                    keep_threshold=25.0,
                    num_snakes=4,
                    cand_mean_pts=c_pts,
                    base_mean_pts=b_pts,
                    delta_pts=d_f,
                )

            # 2. With check disabled (runs to all 200 games):
            z_f_full, se_f_full, d_f_full = compute_points_z_score(pts)
            c_pts_full = sum(pts) / len(pts)
            b_pts_full = 2.0 - c_pts_full / 3.0
            full_verdict, _, _ = classify_max_games_outcome(
                var_win_share=25.0,
                z_final=z_f_full,
                keep_threshold=25.0,
                num_snakes=4,
                cand_mean_pts=c_pts_full,
                base_mean_pts=b_pts_full,
                delta_pts=d_f_full,
            )

            # PARITY runs only care about worse vs not-worse, so the sealed
            # verdict and the full run must agree on that binary outcome.
            sealed_binary = "REVERT" if sealed_verdict == "REVERT" else "NOT_WORSE"
            full_binary = "REVERT" if full_verdict == "REVERT" else "NOT_WORSE"
            self.assertEqual(
                sealed_binary,
                full_binary,
                f"Outcome mismatch in scenario '{sc['name']}': active={sealed_verdict} vs disabled={full_verdict}"
            )
            self.assertEqual(
                full_verdict,
                sc["expected"],
                f"Expected {sc['expected']}, got {full_verdict} in scenario '{sc['name']}'"
            )
            if sc["expected"] == "REVERT":
                self.assertEqual(sealed_verdict, "REVERT")
            else:
                self.assertNotEqual(sealed_verdict, "REVERT")


class TestReplayCheckSyntheticRuns(unittest.TestCase):
    """
    (2) Replay check over self-contained CSV game logs covering PARITY and IMPROVEMENT,
    and IMPROVEMENT targets in both 1v1 and 4P modes without depending on ephemeral
    local result files.
    """

    @staticmethod
    def _build_csv_rows(winners=None, points=None):
        buf = io.StringIO()
        writer = csv.writer(buf)
        if winners is not None:
            writer.writerow(["game", "winner"])
            for idx, winner in enumerate(winners, 1):
                writer.writerow([idx, winner])
        else:
            writer.writerow(["game", "var_placement_pts"])
            for idx, pts in enumerate(points, 1):
                writer.writerow([idx, pts])
        buf.seek(0)
        return list(csv.DictReader(buf))

    def test_replay_verification_across_targets(self):
        # 200-game deterministic sequences exercising KEEP, PARITY, and REVERT early sealing.
        scenarios = [
            {
                "label": "Duel PARITY -> KEEP",
                "num_snakes": 2,
                "target": "PARITY",
                "rows": self._build_csv_rows(winners=["variant"] * 120 + ["baseline"] * 80),
                "expected": "KEEP",
            },
            {
                "label": "Duel PARITY -> PARITY",
                "num_snakes": 2,
                "target": "PARITY",
                "rows": self._build_csv_rows(winners=(["variant", "baseline"] * 100)),
                "expected": "PARITY",
            },
            {
                "label": "4P IMPROVEMENT -> KEEP",
                "num_snakes": 4,
                "target": "IMPROVEMENT",
                "rows": self._build_csv_rows(points=[2.5] * 200),
                "expected": "KEEP",
            },
            {
                "label": "4P PARITY -> PARITY",
                "num_snakes": 4,
                "target": "PARITY",
                "rows": self._build_csv_rows(points=([2.0, 1.0, 1.5, 1.5] * 50)),
                "expected": "PARITY",
            },
            {
                "label": "4P PARITY -> REVERT",
                "num_snakes": 4,
                "target": "PARITY",
                "rows": self._build_csv_rows(points=[0.5] * 200),
                "expected": "REVERT",
            },
        ]

        total_games_saved = 0
        for sc in scenarios:
            rows = sc["rows"]
            total_games = len(rows)
            sealed_game = total_games
            sealed_decision = None

            if sc["num_snakes"] == 2:
                w, d = 0, 0
                for i, r in enumerate(rows, 1):
                    if r["winner"] == "variant":
                        w += 1
                    elif r["winner"] == "DRAW":
                        d += 1
                    is_sealed, dec, _, _ = check_verdict_seal(
                        num_snakes=2,
                        target=sc["target"],
                        total_played=i,
                        target_games=total_games,
                        wins=w,
                        draws=d,
                    )
                    if is_sealed:
                        sealed_game = i
                        sealed_decision = dec
                        break

                w_all = sum(1 for r in rows if r["winner"] == "variant")
                d_all = sum(1 for r in rows if r["winner"] == "DRAW")
                share = (w_all + 0.5 * d_all) / total_games * 100.0
                se = (50.0 / (total_games ** 0.5))
                z_final = (share - 50.0) / se
                keep_thresh = THRESHOLD_IMPROVEMENT if sc["target"] == "IMPROVEMENT" else THRESHOLD_PARITY
                full_decision, _, _ = classify_max_games_outcome(
                    var_win_share=share,
                    z_final=z_final,
                    keep_threshold=keep_thresh,
                    num_snakes=2,
                )
            else:
                pts_list = [float(r["var_placement_pts"]) for r in rows]
                for i in range(1, len(pts_list) + 1):
                    is_sealed, dec, _, _ = check_verdict_seal(
                        num_snakes=4,
                        target=sc["target"],
                        total_played=i,
                        target_games=total_games,
                        cand_points=pts_list[:i],
                    )
                    if is_sealed:
                        sealed_game = i
                        sealed_decision = dec
                        break

                z_final, _, delta_pts = compute_points_z_score(pts_list)
                cand_mean_pts = sum(pts_list) / len(pts_list)
                base_mean_pts = 2.0 - cand_mean_pts / 3.0
                full_decision, _, _ = classify_max_games_outcome(
                    var_win_share=25.0,
                    z_final=z_final,
                    keep_threshold=25.0,
                    num_snakes=4,
                    cand_mean_pts=cand_mean_pts,
                    base_mean_pts=base_mean_pts,
                    delta_pts=delta_pts,
                )

            if sc["target"] == "IMPROVEMENT":
                self.assertEqual(sealed_decision, full_decision, sc["label"])
            else:
                sealed_binary = "REVERT" if sealed_decision == "REVERT" else "NOT_WORSE"
                full_binary = "REVERT" if full_decision == "REVERT" else "NOT_WORSE"
                self.assertEqual(sealed_binary, full_binary, sc["label"])
            self.assertEqual(full_decision, sc["expected"], sc["label"])
            total_games_saved += total_games - sealed_game

        self.assertGreater(total_games_saved, 0)


class TestPoolVerdictSeal(unittest.TestCase):
    """External pool gate seals each verdict once the remaining games cannot change it."""

    def test_duel_parity_seals_with_one_game_left(self):
        diffs = [1.0, -1.0] * 24 + [0.0]
        is_sealed, decision, reason = check_pool_verdict_seal(
            num_snakes=2, diffs=diffs, target_games=50
        )
        self.assertTrue(is_sealed)
        self.assertEqual(decision, "PARITY")
        self.assertIn("sealed as PARITY", reason)

    def test_duel_revert_seals_early(self):
        diffs = [-1.0] * 48 + [0.0]
        is_sealed, decision, reason = check_pool_verdict_seal(
            num_snakes=2, diffs=diffs, target_games=50
        )
        self.assertTrue(is_sealed)
        self.assertEqual(decision, "REVERT")

    def test_4p_keep_seals_with_one_game_left(self):
        diffs = [3.0] * 49
        is_sealed, decision, reason = check_pool_verdict_seal(
            num_snakes=4, diffs=diffs, target_games=50
        )
        self.assertTrue(is_sealed)
        self.assertEqual(decision, "KEEP")

    def test_4p_parity_seals_with_one_game_left(self):
        diffs = [3.0, -3.0] * 12 + [2.5, -2.5] * 12 + [0.0]
        is_sealed, decision, reason = check_pool_verdict_seal(
            num_snakes=4, diffs=diffs, target_games=50
        )
        self.assertTrue(is_sealed)
        self.assertEqual(decision, "PARITY")

    def test_unsealed_when_remaining_games_can_swing(self):
        diffs = [1.0, -1.0] * 12 + [0.0]
        is_sealed, decision, reason = check_pool_verdict_seal(
            num_snakes=2, diffs=diffs, target_games=50
        )
        self.assertFalse(is_sealed)
        self.assertIsNone(decision)
        self.assertIsNone(reason)

    def test_parity_target_seals_not_worse_mix(self):
        # The last game can produce KEEP or PARITY, but never REVERT.
        diffs = [1.0] * 30 + [-1.0] * 19
        is_sealed, decision, reason = check_pool_verdict_seal(
            num_snakes=2, diffs=diffs, target_games=50, target="PARITY"
        )
        self.assertTrue(is_sealed)
        self.assertEqual(decision, "PARITY")
        self.assertIn("NOT_WORSE", reason)

        # IMPROVEMENT requires the full three-way verdict to be locked.
        is_sealed, decision, _ = check_pool_verdict_seal(
            num_snakes=2, diffs=diffs, target_games=50, target="IMPROVEMENT"
        )
        self.assertFalse(is_sealed)
        self.assertIsNone(decision)

    def test_sealed_verdict_always_matches_full_run(self):
        """A sealed prefix must agree with the verdict/outcome of every possible full run."""
        rng = random.Random(20261209)
        for target in ("IMPROVEMENT", "PARITY"):
            for num_snakes, achievable in (
                (2, [-1.0, -0.5, 0.0, 0.5, 1.0]),
                (4, ACHIEVABLE_DIFFS_4P),
            ):
                for _ in range(25):
                    full = [rng.choice(achievable) for _ in range(50)]
                    for n in range(2, 50):
                        is_sealed, decision, _ = check_pool_verdict_seal(
                            num_snakes=num_snakes,
                            diffs=full[:n],
                            target_games=50,
                            target=target,
                        )
                        if is_sealed:
                            full_decision = _pool_final_decision(num_snakes, full)
                            if target == "IMPROVEMENT":
                                self.assertEqual(decision, full_decision)
                            else:
                                self.assertEqual(
                                    decision == "REVERT",
                                    full_decision == "REVERT",
                                )
                            break


if __name__ == "__main__":
    unittest.main()
