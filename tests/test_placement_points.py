"""Unit tests for placement points calculation and reporting in the A/B test pipeline.

Verifies:
1. compute_placement_points scoring rules:
   - 1.0 if opponent eliminated before our snake
   - 0.5 if opponent eliminated on the same turn
   - 0.0 if opponent outlived our snake
2. A simulated game where the candidate dies 2nd records 2 points while scoring a loss.
3. A simulated game where a same-turn double elimination records 0.5 points.
4. Zero-sum derived baseline average: baseline_avg = 2.0 - candidate_pts / 3.0.
5. External pool game simulation records placement points.
"""

import unittest
from unittest.mock import patch
from typing import Dict, Any, List

from battlesnake_harness.ab_test import (
    compute_placement_points,
    simulate_single_game,
    simulate_single_pool_game,
    STRATEGY_VARIANT,
    STRATEGY_BASELINE,
)


class TestPlacementPoints(unittest.TestCase):
    def test_compute_placement_points_edge_cases(self):
        all_ids = ["cand", "opp1", "opp2", "opp3"]

        # Only 4-player games compute placement points
        self.assertEqual(compute_placement_points("cand", ["cand", "opp1"], {}), 0.0)

        # Candidate wins alone: all 3 opponents eliminated earlier
        elim_win = {"opp1": 10, "opp2": 20, "opp3": 30}
        self.assertEqual(compute_placement_points("cand", all_ids, elim_win), 3.0)

        # Candidate dies 4th (first to die at turn 5, opponents outlived)
        elim_4th = {"cand": 5, "opp1": 10, "opp2": 20, "opp3": 30}
        pts_4th = compute_placement_points("cand", all_ids, elim_4th)
        self.assertEqual(pts_4th, 0.0)

        # Candidate dies 3rd (opp1 died at turn 5, cand at turn 10, opp2/3 outlived)
        elim_3rd = {"opp1": 5, "cand": 10, "opp2": 20}
        self.assertEqual(compute_placement_points("cand", all_ids, elim_3rd), 1.0)

        # Candidate dies 2nd (opp1 at 5, opp2 at 10, cand at 15, opp3 outlived)
        elim_2nd = {"opp1": 5, "opp2": 10, "cand": 15}
        pts_2nd = compute_placement_points("cand", all_ids, elim_2nd)
        self.assertEqual(pts_2nd, 2.0)

        # A 2nd-place finish records 2 points and strictly outscores a 4th-place finish
        self.assertGreater(pts_2nd, pts_4th, "A 2nd-place finish (2.0 pts) must outscore a 4th-place finish (0.0 pts)")

        # Same-turn double elimination (cand and opp1 die on turn 10; opp2, opp3 outlive)
        elim_same_turn = {"cand": 10, "opp1": 10}
        pts_same_turn = compute_placement_points("cand", all_ids, elim_same_turn)
        self.assertEqual(pts_same_turn, 0.5, "Same-turn elimination must record 0.5 points")

        # All 4 die on same turn (4-way draw)
        elim_4way_tie = {"cand": 10, "opp1": 10, "opp2": 10, "opp3": 10}
        self.assertEqual(compute_placement_points("cand", all_ids, elim_4way_tie), 1.5)

        # Triple same-turn tie after 1 opponent died earlier
        elim_triple_tie = {"opp1": 5, "cand": 20, "opp2": 20, "opp3": 20}
        # opp1 died before (1.0) + opp2 same turn (0.5) + opp3 same turn (0.5) = 2.0
        self.assertEqual(compute_placement_points("cand", all_ids, elim_triple_tie), 2.0)

    def test_simulated_game_candidate_dies_second_scores_loss_and_two_points(self):
        """A simulated game where candidate dies 2nd records 2 points while scoring a loss."""
        # In a 4-player game:
        # Turn 1: baseline_1 eliminated.
        # Turn 2: baseline_2 eliminated.
        # Turn 3: candidate (STRATEGY_VARIANT) eliminated. baseline_0 survives.
        # Early exit halts when not var_alive.
        turn_count = 0

        def mock_simulate_turn(board, snakes, moves, **kwargs):
            nonlocal turn_count
            turn_count += 1
            if turn_count == 1:
                # Eliminate baseline_1 (leaves baseline_0, baseline_2, variant)
                survivors = [s for s in snakes if s["id"] != f"{STRATEGY_BASELINE}_1"]
            elif turn_count == 2:
                # Eliminate baseline_2 (leaves baseline_0, variant)
                survivors = [s for s in snakes if s["id"] != f"{STRATEGY_BASELINE}_2"]
            elif turn_count == 3:
                # Eliminate variant (leaves baseline_0)
                survivors = [s for s in snakes if s["id"] != STRATEGY_VARIANT]
            else:
                survivors = list(snakes)
            return board, survivors

        with patch("battlesnake_harness.ab_test.simulate_turn", side_effect=mock_simulate_turn):
            with patch("battlesnake_harness.ab_test._run_timed_move", return_value=("up", 0.001)):
                res = simulate_single_game(game_num=1, seed=12345, mode="standard")

        # Candidate lost the game
        self.assertNotEqual(res["winner"], STRATEGY_VARIANT)
        self.assertEqual(res["winner"], STRATEGY_BASELINE)

        # Candidate died 2nd (opponents 1 and 2 eliminated earlier, opponent 0 outlived)
        # -> Exactly 2 points!
        self.assertEqual(res["var_placement_pts"], 2.0)

        # Zero-sum derived baseline average
        cand_pts = res["var_placement_pts"]
        base_avg = 2.0 - (cand_pts / 3.0)
        self.assertAlmostEqual(base_avg, 2.0 - 2.0 / 3.0, places=4)

    def test_simulated_game_same_turn_double_elimination_records_half_point(self):
        """A simulated game with a same-turn double elimination records 0.5 points."""
        # In a 4-player game:
        # Turn 1: candidate (STRATEGY_VARIANT) and baseline_1 die on the same turn.
        # baseline_0 and baseline_2 survive.
        # Early exit halts when not var_alive.
        turn_count = 0

        def mock_simulate_turn(board, snakes, moves, **kwargs):
            nonlocal turn_count
            turn_count += 1
            if turn_count == 1:
                # Both variant and baseline_1 die simultaneously
                survivors = [s for s in snakes if s["id"] not in (STRATEGY_VARIANT, f"{STRATEGY_BASELINE}_1")]
            else:
                survivors = list(snakes)
            return board, survivors

        with patch("battlesnake_harness.ab_test.simulate_turn", side_effect=mock_simulate_turn):
            with patch("battlesnake_harness.ab_test._run_timed_move", return_value=("up", 0.001)):
                res = simulate_single_game(game_num=2, seed=12345, mode="standard")

        # Candidate lost the game
        self.assertEqual(res["winner"], STRATEGY_BASELINE)

        # Candidate and baseline_1 died on the same turn (0.5), baseline_0 and baseline_2 outlived (0.0 each)
        # -> Exactly 0.5 points!
        self.assertEqual(res["var_placement_pts"], 0.5)

        # Zero-sum derived baseline average
        cand_pts = res["var_placement_pts"]
        base_avg = 2.0 - (cand_pts / 3.0)
        self.assertAlmostEqual(base_avg, 2.0 - 0.5 / 3.0, places=4)

    def test_pool_game_placement_points(self):
        """In zoo pool stage, placement points are recorded for 4-player games."""
        pool_opponents = [
            {"slug": "bot_a", "url": "http://localhost:8001"},
            {"slug": "bot_b", "url": "http://localhost:8002"},
            {"slug": "bot_c", "url": "http://localhost:8003"},
        ]

        turn_count = 0

        def mock_simulate_turn(board, snakes, moves, **kwargs):
            nonlocal turn_count
            turn_count += 1
            if turn_count == 1:
                # Opponent 1 eliminated (bot_a)
                survivors = [s for s in snakes if not s["id"].startswith("bot_a")]
            elif turn_count == 2:
                # Opponent 2 eliminated (bot_b)
                survivors = [s for s in snakes if not s["id"].startswith("bot_b")]
            elif turn_count == 3:
                # Graded snake eliminated
                survivors = [s for s in snakes if s["id"] != STRATEGY_VARIANT]
            else:
                survivors = list(snakes)
            return board, survivors

        class DummyStrategy:
            @staticmethod
            def choose_move(*args, **kwargs):
                return "up"

        with patch("battlesnake_harness.ab_test.zoo_adapter.start"), patch("battlesnake_harness.ab_test.zoo_adapter.choose_move", return_value="up"):
            with patch("battlesnake_harness.ab_test.simulate_turn", side_effect=mock_simulate_turn):
                with patch("battlesnake_harness.ab_test._run_timed_move", return_value=("up", 0.001)):
                    res = simulate_single_pool_game(
                        game_num=1,
                        seed=42,
                        mode="standard",
                        eval_id=STRATEGY_VARIANT,
                        eval_strategy=DummyStrategy,
                        pool_opponents=pool_opponents,
                    )

        self.assertFalse(res["won"])
        self.assertEqual(res["score"], 0.0)
        self.assertEqual(res["placement_pts"], 2.0)

    def test_dashboard_format_mode_stat_line_with_placement_points(self):
        from battlesnake_harness.ab_dashboard import (
            format_mode_stat_line,
            get_history_matrix_mode,
            get_history_pool_mode,
            get_history_mode_cell,
        )

        # 4P formatting without points renders clean dash (no legacy win share fallback)
        line_no_pts = format_mode_stat_line(27.5, 2.5)
        self.assertIn("&mdash;", line_no_pts)
        self.assertNotIn("pts not recorded", line_no_pts)
        self.assertNotIn("27.5%", line_no_pts)

        # Duel formatting (win share stays primary)
        line_duel = format_mode_stat_line(52.5, 2.5, mode_key="duel")
        self.assertIn("52.5%", line_duel)
        self.assertIn("(+2.5%)", line_duel)

        # Formatting with placement points (4P strictly displays points)
        line_with_pts = format_mode_stat_line(27.5, 2.5, 1.85, 2.05)
        self.assertIn("1.85/2.05", line_with_pts)
        self.assertIn("(-0.20", line_with_pts)
        self.assertNotIn("27.5%", line_with_pts)

        # Run history cell extraction
        sample_run = {
            "matrix_results": [
                {
                    "mode": "constrictor",
                    "total_played": 200,
                    "var_win_share": 27.5,
                    "target_share": 25.0,
                    "cand_mean_pts": 1.85,
                    "base_mean_pts": 2.05,
                }
            ],
            "pool_data": [
                {
                    "mode": "constrictor",
                    "games": 50,
                    "cand_win_share": 28.0,
                    "base_win_share": 26.0,
                    "delta": 2.0,
                    "cand_mean_pts": 1.90,
                    "base_mean_pts": 2.00,
                }
            ]
        }

        m_stat = get_history_matrix_mode(sample_run, "constrictor")
        self.assertIsNotNone(m_stat)
        self.assertEqual(m_stat[0], 27.5)
        self.assertEqual(m_stat[1], 2.5)
        self.assertEqual(m_stat[2], 1.85)
        self.assertEqual(m_stat[3], 2.05)

        p_stat = get_history_pool_mode(sample_run, "constrictor")
        self.assertIsNotNone(p_stat)
        self.assertEqual(p_stat[0], 28.0)
        self.assertEqual(p_stat[1], 2.0)
        self.assertEqual(p_stat[2], 1.90)
        self.assertEqual(p_stat[3], 2.00)

        cell = get_history_mode_cell(sample_run, "constrictor")
        self.assertIn("1.85/2.05", cell)
        self.assertIn("1.90/2.00", cell)

    def test_self_play_duel_delta_is_full_head_to_head_gap(self):
        from battlesnake_harness.ab_test import self_play_delta_pct
        from battlesnake_harness.ab_dashboard import (
            get_history_matrix_mode,
            self_play_delta_pct as dashboard_self_play_delta_pct,
        )

        # 52.2% candidate implies 47.8% baseline -> 4.4% head-to-head delta, not 2.2%
        self.assertAlmostEqual(self_play_delta_pct(52.2, 50.0, 2), 4.4)
        self.assertAlmostEqual(dashboard_self_play_delta_pct(52.2, 50.0, 2), 4.4)

        # 4-player modes keep the excess-over-parity delta
        self.assertAlmostEqual(self_play_delta_pct(27.5, 25.0, 4), 2.5)

        sample_run = {
            "matrix_results": [
                {
                    "mode": "duel",
                    "total_played": 200,
                    "var_win_share": 52.2,
                    "target_share": 50.0,
                    "num_snakes": 2,
                }
            ]
        }
        stat = get_history_matrix_mode(sample_run, "duel")
        self.assertIsNotNone(stat)
        self.assertAlmostEqual(stat[0], 52.2)
        self.assertAlmostEqual(stat[1], 4.4)

    def test_candidate_converts_4ths_into_2nds_with_zero_wins_passes_parity_on_points(self):
        """A candidate that converts 4ths into 2nds with zero wins passes PARITY on points while win share is flat."""
        from battlesnake_harness.ab_test import (
            compute_points_z_score,
            compute_z_score,
            classify_max_games_outcome,
        )

        total_played = 200
        # Candidate has 0 wins across 200 games -> flat 0.0% win share
        var_win_share = 0.0
        z_ws, se_ws = compute_z_score(var_win_share, total_played, num_snakes=4)
        # Under win share, z is strongly negative (z ≈ -8.16 <= -1.645) -> REVERT
        self.assertLessEqual(z_ws, -1.645)

        # Candidate converted 4ths into 2nds and 3rds:
        # e.g., 100 games finishing 2nd (2.0 pts) and 100 games finishing 3rd (1.0 pts)
        # Candidate mean placement points = 1.50
        # Derived baseline average = 2.0 - 1.50 / 3.0 = 1.50 (exact parity, diff = 0.0)
        pts_list_parity = [2.0] * 100 + [1.0] * 100
        z_pts, se_pts, delta_pts = compute_points_z_score(pts_list_parity)
        self.assertAlmostEqual(delta_pts, 0.0, places=4)
        self.assertAlmostEqual(z_pts, 0.0, places=4)
        self.assertGreater(z_pts, -1.645)

        # On placement points, the outcome is PARITY despite flat 0% win share!
        decision, passed, reason = classify_max_games_outcome(
            var_win_share=var_win_share,
            z_final=z_pts,
            keep_threshold=25.5,
            num_snakes=4,
            se=se_pts,
            cand_mean_pts=1.50,
            base_mean_pts=1.50,
            delta_pts=delta_pts,
        )
        self.assertEqual(decision, "PARITY")
        self.assertTrue(passed)
        self.assertIn("parity confidence band", reason)

        # Also verify candidate converting even more 4ths into 2nds (150 2nds, 50 3rds):
        # Candidate mean points = (150*2 + 50*1) / 200 = 1.75 vs 1.42 baseline avg
        pts_list_improved = [2.0] * 150 + [1.0] * 50
        z_pts_imp, se_pts_imp, delta_pts_imp = compute_points_z_score(pts_list_improved)
        self.assertGreater(delta_pts_imp, 0.0)
        self.assertGreater(z_pts_imp, 0.0)
        self.assertGreater(z_pts_imp, -1.645)

        decision_imp, passed_imp, _ = classify_max_games_outcome(
            var_win_share=var_win_share,
            z_final=z_pts_imp,
            keep_threshold=25.5,
            num_snakes=4,
            se=se_pts_imp,
            cand_mean_pts=1.75,
            base_mean_pts=1.42,
            delta_pts=delta_pts_imp,
        )
        self.assertTrue(passed_imp)
        self.assertIn(decision_imp, ("PARITY", "KEEP"))

    def test_pool_gate_4player_verdict_uses_points_difference(self):
        """In 4-player modes, pool gate verdict is decided on paired difference in placement points."""
        from battlesnake_harness.ab_test import execute_pool_evaluation_round
        from unittest.mock import patch, MagicMock

        pool_snakes = [{"slug": "bot_a"}, {"slug": "bot_b"}, {"slug": "bot_c"}]
        active_matrix = [{"mode": "standard", "name": "Standard 4P", "num_snakes": 4, "target_share": 25.0}]

        # Construct 10 paired games where:
        # Candidate won 0 games (0% win share), but in each paired game:
        # Candidate died 2nd (2.0 pts) while baseline died 4th (0.0 pts)
        mock_results = []
        for g in range(1, 11):
            mock_results.append({
                "game_num": g,
                "seed": 1000 + g,
                "mode": "standard",
                "opponents": ["bot_a", "bot_b", "bot_c"],
                "cand": {"won": False, "score": 0.0, "turns": 25, "placement_pts": 2.0},
                "base": {"won": False, "score": 0.0, "turns": 10, "placement_pts": 0.0},
                "diff": 0.0,  # win share diff is 0.0
            })

        def mock_worker_run(task):
            g, seed, mode, opps = task
            return mock_results[g - 1]

        with patch("battlesnake_harness.ab_test._pool_worker_init"), patch("battlesnake_harness.ab_test._pool_worker_run", side_effect=mock_worker_run):
            mode_stats, all_games, opps, unrun_modes = execute_pool_evaluation_round(
                pool_snakes=pool_snakes,
                active_matrix=active_matrix,
                variant_module="strategies.strategy_variant",
                baseline_module="strategies.strategy_baseline",
                pool_games=10,
                threads=1,
                seed_offset=1000,
            )

        self.assertEqual(len(mode_stats), 1)
        self.assertEqual(unrun_modes, [])
        stat = mode_stats[0]
        # Win share delta is 0.0% (both sides had 0 wins)
        self.assertEqual(stat["delta"], 0.0)
        # But placement points: Cand 2.0 vs Base 0.0 -> mean diff +2.0
        self.assertEqual(stat["cand_mean_pts"], 2.0)
        self.assertEqual(stat["base_mean_pts"], 0.0)
        # Verdict on points is KEEP (improvement on points, z >= 1.645)
        self.assertEqual(stat["decision"], "KEEP")
        self.assertGreaterEqual(stat["z_score"], 1.645)


if __name__ == "__main__":
    unittest.main()
