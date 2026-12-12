#!/usr/bin/env python3
"""
test_pool_gate_enforcement.py — Tests enforcing the 2-stage pipeline:
Zoo Pool Gate (Stage 1) -> Self-Play Matrix (Stage 2).

Verifies:
1. Stage 1 Pool Gate fails loudly if pool cannot run when target requires pool.
2. Stage 1 Pool Gate REVERT immediately rejects the candidate without running self-play.
3. Stage 1 Pool Gate PASS proceeds to Stage 2 Self-Play, recording both pool and self-play data.
4. For IMPROVEMENT, self-play parity results in REVERT (improvement not proven),
   while self-play KEEP results in KEEP acceptance.
5. A Rule 3 run (PARITY with a reproducing scenario) executes the pool stage and completes.
"""

import os
import sys
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
import battlesnake_harness.ab_test as ab_test
from battlesnake_harness.ab_test import (
    run_ab_test_engine,
    STRATEGY_BASELINE,
    STRATEGY_VARIANT,
    execute_pool_evaluation_round,
    run_pool_stage,
)


class TestPoolGateEnforcement(unittest.TestCase):
    def setUp(self):
        self.temp_dir_obj = tempfile.TemporaryDirectory()
        self.temp_dir = Path(self.temp_dir_obj.name)
        (self.temp_dir / "battlesnake-harness").mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        self.temp_dir_obj.cleanup()

    @patch("battlesnake_harness.ab_test.ensure_dashboard_running")
    @patch("battlesnake_harness.ab_test.print_matrix_summary")
    def test_parity_fails_loudly_if_pool_cannot_run(
        self, mock_summary, mock_dash_fn
    ):
        """A PARITY target must fail loudly in Stage 3 if pool config is missing, reporting no completed run."""
        mock_dash = MagicMock()
        mock_dash_fn.return_value = mock_dash

        # Point PROJECT_ROOT and DEFAULT_POOL_CONFIG_PATH to empty temp dir with NO pool_snakes.json
        with patch("battlesnake_harness.ab_test.PROJECT_ROOT", self.temp_dir):
            with patch("battlesnake_harness.ab_test.DEFAULT_POOL_CONFIG_PATH", self.temp_dir / "nonexistent_pool.json"):
                with self.assertRaises(RuntimeError) as ctx:
                    run_ab_test_engine(
                        desc="Refactor test",
                        modes="standard",
                        target="PARITY",
                        skip_smoke=True,
                    )
                self.assertIn("External pool gate required", str(ctx.exception))

        mock_dash.set_finished.assert_called_once()
        self.assertEqual(mock_dash.set_finished.call_args.kwargs["stop_type"], "FAILED")

    @patch("battlesnake_harness.ab_test.ensure_dashboard_running")
    @patch("battlesnake_harness.ab_test.print_matrix_summary")
    @patch("battlesnake_harness.ab_test.run_pool_stage")
    @patch("battlesnake_harness.ab_test._run_single_mode_simulation")
    def test_pool_revert_rejects_without_self_play(
        self, mock_sim, mock_pool_stage, mock_summary, mock_dash_fn
    ):
        """A Stage 3 pool REVERT rejects immediately without running self-play."""
        mock_dash = MagicMock()
        mock_dash_fn.return_value = mock_dash

        mock_pool_stage.return_value = {
            "success": False,
            "decision": "REVERT",
            "stop_type": "POOL_FAILED",
            "stop_reason": "External pool evaluation confirmed regression in 1 of 1 mode(s).",
            "pool_data": [{"mode": "standard", "games": 50, "delta": -4.0, "z_score": -2.1, "decision": "REVERT"}],
            "all_games": [{"game_num": 1}],
            "opponents": [],
            "replicated": False,
        }

        with patch("battlesnake_harness.ab_test.PROJECT_ROOT", self.temp_dir):
            run_ab_test_engine(
                desc="Regressed candidate",
                modes="standard",
                target="PARITY",
                skip_smoke=True,
            )

        mock_pool_stage.assert_called_once()
        mock_sim.assert_not_called()

        mock_dash.set_finished.assert_called_once()
        args = mock_dash.set_finished.call_args.args
        self.assertEqual(args[2], "REVERT")
        self.assertEqual(args[0], "POOL_FAILED")

    @patch("battlesnake_harness.ab_test.ensure_dashboard_running")
    @patch("battlesnake_harness.ab_test.print_matrix_summary")
    @patch("battlesnake_harness.ab_test.run_pool_stage")
    def test_parity_pool_pass_proceeds_to_self_play_and_records_pool_data(
        self, mock_pool_stage, mock_summary, mock_dash_fn
    ):
        """A PARITY target whose pool passes proceeds to self-play, producing final results with both pool and matrix data."""
        mock_dash = MagicMock()
        mock_dash_fn.return_value = mock_dash

        mock_pool_stage.return_value = {
            "success": True,
            "decision": "PARITY",
            "stop_type": "POOL_COMPLETE",
            "stop_reason": "Passed Stage 3 external pool gate with zero regressions.",
            "pool_data": [{"mode": "standard", "games": 50, "delta": 0.0, "z_score": 0.0, "decision": "PARITY"}],
            "all_games": [{"game_num": 1}],
            "opponents": [],
            "replicated": False,
        }

        parity_result = {
            "mode": "standard",
            "name": "Standard 4P",
            "num_snakes": 4,
            "target_share": 25.0,
            "total_played": 200,
            "var_win_share": 25.0,
            "var_avg_depth": 5.0,
            "base_avg_depth": 5.0,
            "z_score": 0.0,
            "se_pct": 3.0,
            "results": {
                STRATEGY_BASELINE: {"wins": 150, "losses": 50, "draws": 0},
                STRATEGY_VARIANT: {"wins": 50, "losses": 150, "draws": 0},
            },
            "snakes_stats": {},
            "stop_type": "MAXIMUM_REACHED",
            "stop_reason": "Parity confirmed",
            "passed": True,
            "decision": "PARITY",
            "duration_sec": 1.0,
            "csv_path": "fake.csv",
        }

        with patch("battlesnake_harness.ab_test.PROJECT_ROOT", self.temp_dir):
            with patch("battlesnake_harness.ab_test._run_single_mode_simulation", return_value=parity_result):
                run_ab_test_engine(
                    desc="Refactor test",
                    modes="standard",
                    target="PARITY",
                    skip_smoke=True,
                )

        mock_pool_stage.assert_called_once()

        mock_dash.set_finished.assert_called_once()
        args = mock_dash.set_finished.call_args.args
        kwargs = mock_dash.set_finished.call_args.kwargs
        self.assertTrue(kwargs.get("pool_modes"))
        self.assertEqual(args[0], "MATRIX_COMPLETE")
        self.assertEqual(args[2], "PARITY")

    @patch("battlesnake_harness.ab_test.ensure_dashboard_running")
    @patch("battlesnake_harness.ab_test.print_matrix_summary")
    @patch("battlesnake_harness.ab_test.run_pool_stage")
    def test_improvement_requires_self_play_improvement(
        self, mock_pool_stage, mock_summary, mock_dash_fn
    ):
        """IMPROVEMENT reverts if self-play only reaches parity, and accepts if self-play achieves KEEP."""
        mock_dash = MagicMock()
        mock_dash_fn.return_value = mock_dash

        mock_pool_stage.return_value = {
            "success": True,
            "decision": "PARITY",
            "stop_type": "POOL_COMPLETE",
            "stop_reason": "Passed Stage 3 external pool gate.",
            "pool_data": [{"mode": "standard", "games": 50, "delta": 0.0, "z_score": 0.0, "decision": "PARITY"}],
            "all_games": [{"game_num": 1}],
            "opponents": [],
            "replicated": False,
        }

        parity_result = {
            "mode": "standard",
            "name": "Standard 4P",
            "num_snakes": 4,
            "target_share": 25.0,
            "total_played": 200,
            "var_win_share": 25.0,
            "var_avg_depth": 5.0,
            "base_avg_depth": 5.0,
            "z_score": 0.0,
            "se_pct": 3.0,
            "results": {
                STRATEGY_BASELINE: {"wins": 150, "losses": 50, "draws": 0},
                STRATEGY_VARIANT: {"wins": 50, "losses": 150, "draws": 0},
            },
            "snakes_stats": {},
            "stop_type": "MAXIMUM_REACHED",
            "stop_reason": "Parity confirmed",
            "passed": True,
            "decision": "PARITY",
            "duration_sec": 1.0,
            "csv_path": "fake.csv",
        }

        # Case 1: All modes parity -> REVERT
        with patch("battlesnake_harness.ab_test.PROJECT_ROOT", self.temp_dir):
            with patch("battlesnake_harness.ab_test._run_single_mode_simulation", return_value=parity_result):
                run_ab_test_engine(
                    desc="Eval improvement candidate",
                    modes="standard",
                    target="IMPROVEMENT",
                    skip_smoke=True,
                )

        args = mock_dash.set_finished.call_args.args
        self.assertEqual(args[2], "REVERT")
        self.assertEqual(args[0], "MATRIX_PARITY_FAILED_TARGET")
        mock_dash.reset_mock()

        # Case 2: At least 1 mode KEEP -> KEEP
        keep_result = dict(parity_result)
        keep_result["decision"] = "KEEP"
        keep_result["var_win_share"] = 32.0
        keep_result["z_score"] = 2.4

        with patch("battlesnake_harness.ab_test.PROJECT_ROOT", self.temp_dir):
            with patch("battlesnake_harness.ab_test._run_single_mode_simulation", return_value=keep_result):
                run_ab_test_engine(
                    desc="Eval improvement candidate",
                    modes="standard",
                    target="IMPROVEMENT",
                    skip_smoke=True,
                )

        args = mock_dash.set_finished.call_args.args
        self.assertEqual(args[2], "KEEP")
        self.assertEqual(args[0], "MATRIX_COMPLETE")

    @patch("battlesnake_harness.ab_test.ensure_dashboard_running")
    @patch("battlesnake_harness.ab_test.print_matrix_summary")
    @patch("battlesnake_harness.ab_test.run_pool_stage")
    def test_improvement_confirmed_switches_remaining_modes_to_parity_seal(
        self, mock_pool_stage, mock_summary, mock_dash_fn
    ):
        """After any mode confirms KEEP, later modes use the binary not-worse seal."""
        mock_dash = MagicMock()
        mock_dash_fn.return_value = mock_dash

        def pool_result(pool_decision):
            return {
                "success": True,
                "decision": pool_decision,
                "stop_type": "POOL_COMPLETE",
                "stop_reason": "Passed pool gate.",
                "pool_data": [
                    {
                        "mode": "standard",
                        "games": 50,
                        "delta": 0.0,
                        "z_score": 0.0,
                        "decision": pool_decision,
                    }
                ],
                "all_games": [],
                "opponents": [],
                "replicated": False,
            }

        def make_result(mode, decision):
            return {
                "mode": mode,
                "name": mode.upper(),
                "num_snakes": 2 if mode == "duel" else 4,
                "target_share": 50.0 if mode == "duel" else 25.0,
                "total_played": 50,
                "var_win_share": 55.0,
                "var_avg_depth": 5.0,
                "base_avg_depth": 5.0,
                "z_score": 1.7 if decision == "KEEP" else 0.0,
                "se_pct": 3.0,
                "results": {
                    STRATEGY_BASELINE: {"wins": 20, "losses": 25, "draws": 5},
                    STRATEGY_VARIANT: {"wins": 25, "losses": 20, "draws": 5},
                },
                "snakes_stats": {},
                "stop_type": "SEALED_" + decision,
                "stop_reason": "sealed",
                "passed": decision != "REVERT",
                "decision": decision,
                "duration_sec": 1.0,
                "csv_path": "fake.csv",
            }

        # Case 1: pool has no KEEP; first self-play mode establishes it, so the
        # second self-play mode must switch to the binary seal.
        mock_pool_stage.return_value = pool_result("PARITY")
        calls = []

        def fake_run(**kwargs):
            calls.append(kwargs.get("improvement_already_confirmed"))
            return make_result(kwargs["mode"], "KEEP" if len(calls) == 1 else "PARITY")

        with patch("battlesnake_harness.ab_test.PROJECT_ROOT", self.temp_dir):
            with patch("battlesnake_harness.ab_test._run_single_mode_simulation", side_effect=fake_run):
                run_ab_test_engine(
                    desc="Eval improvement candidate",
                    modes="duel,standard",
                    target="IMPROVEMENT",
                    skip_smoke=True,
                )

        self.assertEqual(len(calls), 2)
        self.assertFalse(calls[0])
        self.assertTrue(calls[1])

        # Case 2: a pool KEEP already satisfies the improvement requirement, so
        # even the first self-play mode switches to the binary seal.
        mock_pool_stage.return_value = pool_result("KEEP")
        calls.clear()

        def fake_run_2(**kwargs):
            calls.append(kwargs.get("improvement_already_confirmed"))
            return make_result(kwargs["mode"], "PARITY")

        with patch("battlesnake_harness.ab_test.PROJECT_ROOT", self.temp_dir):
            with patch("battlesnake_harness.ab_test._run_single_mode_simulation", side_effect=fake_run_2):
                run_ab_test_engine(
                    desc="Eval improvement candidate",
                    modes="duel,standard",
                    target="IMPROVEMENT",
                    skip_smoke=True,
                )

        self.assertEqual(len(calls), 2)
        self.assertTrue(all(calls))

    @patch("battlesnake_harness.ab_test.ensure_dashboard_running")
    @patch("battlesnake_harness.ab_test.print_matrix_summary")
    @patch("battlesnake_harness.ab_test.run_pool_stage")
    def test_rule3_parity_run_runs_pool_unconditionally(
        self, mock_pool_stage, mock_summary, mock_dash_fn
    ):
        """Under Rule 3, a proven blunder fix runs as PARITY: the pool stage executes and the run completes."""
        mock_dash = MagicMock()
        mock_dash_fn.return_value = mock_dash
        mock_pool_stage.return_value = {
            "success": True,
            "overall_pass": True,
            "decision": "KEEP",
            "opponents": [],
            "pool_data": {},
        }

        parity_result = {
            "mode": "standard",
            "name": "Standard 4P",
            "num_snakes": 4,
            "target_share": 25.0,
            "total_played": 200,
            "var_win_share": 25.0,
            "var_avg_depth": 5.0,
            "base_avg_depth": 5.0,
            "z_score": 0.0,
            "se_pct": 3.0,
            "results": {
                STRATEGY_BASELINE: {"wins": 150, "losses": 50, "draws": 0},
                STRATEGY_VARIANT: {"wins": 50, "losses": 150, "draws": 0},
            },
            "snakes_stats": {},
            "stop_type": "MAXIMUM_REACHED",
            "stop_reason": "Parity confirmed",
            "passed": True,
            "decision": "PARITY",
            "duration_sec": 1.0,
            "csv_path": "fake.csv",
        }

        with patch("battlesnake_harness.ab_test.PROJECT_ROOT", self.temp_dir):
            with patch("battlesnake_harness.ab_test._run_single_mode_simulation", return_value=parity_result):
                run_ab_test_engine(
                    desc="fix: avoid illegal corner trap",
                    modes="standard",
                    target="PARITY",
                    skip_smoke=True,
                )

        mock_pool_stage.assert_called_once()

        mock_dash.set_finished.assert_called_once()
        args = mock_dash.set_finished.call_args.args
        self.assertEqual(args[0], "MATRIX_COMPLETE")
        self.assertEqual(args[2], "PARITY")

    def test_execute_pool_evaluation_round_fast_abort_on_revert(self):
        """A round whose first mode reverts runs no later mode, returns exactly one mode of stats, and records unrun modes."""
        active_matrix = [
            {"mode": "duel", "name": "Duel 1v1", "num_snakes": 2, "target_share": 50.0},
            {"mode": "standard", "name": "Standard 4P", "num_snakes": 4, "target_share": 25.0},
            {"mode": "royale", "name": "Royale 4P", "num_snakes": 4, "target_share": 25.0},
        ]
        pool_snakes = [{"slug": "bot_a", "url": "http://127.0.0.1:8000"}]

        def mock_worker_run(task):
            g, seed, mode, opps = task
            if mode != "duel":
                raise AssertionError(f"Worker must NOT be called for mode '{mode}' after Duel 1v1 reverted!")
            # 8 losses, 2 ties -> delta = -80.0%, z = -6.00 <= -1.645 (confident REVERT)
            if g <= 2:
                return {
                    "game_num": g,
                    "seed": seed,
                    "mode": mode,
                    "opponents": [o["slug"] for o in opps],
                    "cand": {"won": True, "score": 1.0, "turns": 20},
                    "base": {"won": True, "score": 1.0, "turns": 20},
                    "diff": 0.0,
                }
            return {
                "game_num": g,
                "seed": seed,
                "mode": mode,
                "opponents": [o["slug"] for o in opps],
                "cand": {"won": False, "score": 0.0, "turns": 20},
                "base": {"won": True, "score": 1.0, "turns": 20},
                "diff": -1.0,
            }

        mock_dash = MagicMock()
        with patch("battlesnake_harness.ab_test._pool_worker_init"), patch("battlesnake_harness.ab_test._pool_worker_run", side_effect=mock_worker_run):
            mode_stats, all_games, opps, unrun_modes = execute_pool_evaluation_round(
                pool_snakes=pool_snakes,
                active_matrix=active_matrix,
                variant_module="strategies.strategy_variant",
                baseline_module="strategies.strategy_baseline",
                pool_games=10,
                threads=1,
                seed_offset=1000,
                dash_client=mock_dash,
                round_label="Primary Pool Gate",
            )

        # (a) Exactly one mode of stats returned
        self.assertEqual(len(mode_stats), 1)
        self.assertEqual(mode_stats[0]["mode"], "duel")
        self.assertEqual(mode_stats[0]["decision"], "REVERT")
        # With two ties then losses the remaining game cannot erase the REVERT,
        # so the verdict seals at game 9 and the 10th game is skipped.
        self.assertEqual(mode_stats[0]["games"], 9)
        self.assertTrue(mode_stats[0]["verdict_sealed"])
        self.assertEqual(len(all_games), 9)

        # Unrun modes recorded
        self.assertEqual(len(unrun_modes), 2)
        self.assertEqual(unrun_modes[0]["mode"], "standard")
        self.assertEqual(unrun_modes[1]["mode"], "royale")

        # Dashboard updated for unrun modes with NOT_RUN
        not_run_calls = [
            call for call in mock_dash.update_pool_mode.call_args_list
            if call.kwargs.get("decision") == "NOT_RUN"
        ]
        self.assertEqual(len(not_run_calls), 2)
        unrun_reported_modes = {c.kwargs.get("mode") for c in not_run_calls}
        self.assertEqual(unrun_reported_modes, {"standard", "royale"})

        # (b) Also verifies Point 2: applies to Fresh-Seed Replication round
        mock_dash.reset_mock()
        with patch("battlesnake_harness.ab_test._pool_worker_init"), patch("battlesnake_harness.ab_test._pool_worker_run", side_effect=mock_worker_run):
            rep_stats, rep_games, rep_opps, rep_unrun = execute_pool_evaluation_round(
                pool_snakes=pool_snakes,
                active_matrix=active_matrix,
                variant_module="strategies.strategy_variant",
                baseline_module="strategies.strategy_baseline",
                pool_games=10,
                threads=1,
                seed_offset=2000,
                dash_client=mock_dash,
                round_label="Fresh-Seed Replication",
            )
        self.assertEqual(len(rep_stats), 1)
        self.assertEqual(len(rep_unrun), 2)

    def test_execute_pool_evaluation_round_no_revert_runs_all_modes(self):
        """A round with no reverts runs every mode; sealed parity modes may stop before the full budget."""
        active_matrix = [
            {"mode": "duel", "name": "Duel 1v1", "num_snakes": 2, "target_share": 50.0},
            {"mode": "standard", "name": "Standard 4P", "num_snakes": 4, "target_share": 25.0},
        ]
        pool_snakes = [{"slug": "bot_a", "url": "http://127.0.0.1:8000"}]

        def mock_worker_run(task):
            g, seed, mode, opps = task
            if mode == "duel":
                return {
                    "game_num": g,
                    "seed": seed,
                    "mode": mode,
                    "opponents": [o["slug"] for o in opps],
                    "cand": {"won": True, "score": 1.0, "turns": 20},
                    "base": {"won": True, "score": 1.0, "turns": 20},
                    "diff": 0.0,
                }
            else:
                return {
                    "game_num": g,
                    "seed": seed,
                    "mode": mode,
                    "opponents": [o["slug"] for o in opps],
                    "cand": {"won": False, "score": 0.25, "turns": 30, "placement_pts": 2.0},
                    "base": {"won": False, "score": 0.25, "turns": 30, "placement_pts": 2.0},
                    "diff": 0.0,
                }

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

        # Runs all modes, but each parity verdict seals before the full budget.
        self.assertEqual(len(mode_stats), 2)
        self.assertEqual(mode_stats[0]["mode"], "duel")
        self.assertEqual(mode_stats[1]["mode"], "standard")
        self.assertEqual(mode_stats[0]["decision"], "PARITY")
        self.assertEqual(mode_stats[1]["decision"], "PARITY")
        self.assertEqual(unrun_modes, [])
        for stat in mode_stats:
            self.assertTrue(stat["verdict_sealed"])
            self.assertLess(stat["games"], 10)
        self.assertEqual(len(all_games), sum(stat["games"] for stat in mode_stats))

    def test_pool_round_switches_later_modes_to_parity_seal_after_keep(self):
        """Once one pool mode confirms KEEP, the remaining pool modes use the binary seal."""
        active_matrix = [
            {"mode": "duel", "name": "Duel 1v1", "num_snakes": 2, "target_share": 50.0},
            {"mode": "standard", "name": "Standard 4P", "num_snakes": 4, "target_share": 25.0},
        ]
        pool_snakes = [{"slug": "bot_a", "url": "http://127.0.0.1:8000"}]

        def mock_worker_run(task):
            g, seed, mode, opps = task
            if mode == "duel":
                cand_score = 0.0 if g == 9 else 1.0
                base_score = 1.0 if g == 9 else 0.0
                return {
                    "game_num": g,
                    "seed": seed,
                    "mode": mode,
                    "opponents": [o["slug"] for o in opps],
                    "cand": {"won": cand_score > 0, "score": cand_score, "turns": 20},
                    "base": {"won": base_score > 0, "score": base_score, "turns": 20},
                    "diff": cand_score - base_score,
                }
            return {
                "game_num": g,
                "seed": seed,
                "mode": mode,
                "opponents": [o["slug"] for o in opps],
                "cand": {"won": False, "score": 0.25, "turns": 30, "placement_pts": 2.0},
                "base": {"won": False, "score": 0.25, "turns": 30, "placement_pts": 0.0},
                "diff": 0.0,
            }

        calls = []
        original = ab_test.check_pool_verdict_seal

        def spy(*args, **kwargs):
            calls.append(kwargs.get("target"))
            return original(*args, **kwargs)

        with patch("battlesnake_harness.ab_test._pool_worker_init"), patch("battlesnake_harness.ab_test._pool_worker_run", side_effect=mock_worker_run), patch(
            "battlesnake_harness.ab_test.check_pool_verdict_seal", side_effect=spy
        ):
            mode_stats, _, _, _ = execute_pool_evaluation_round(
                pool_snakes=pool_snakes,
                active_matrix=active_matrix,
                variant_module="strategies.strategy_variant",
                baseline_module="strategies.strategy_baseline",
                pool_games=10,
                threads=1,
                seed_offset=1000,
                target="IMPROVEMENT",
            )

        self.assertEqual(mode_stats[0]["decision"], "KEEP")
        self.assertIn("IMPROVEMENT", calls)
        self.assertIn("PARITY", calls)
        self.assertEqual(calls[-1], "PARITY")

    @patch("battlesnake_harness.ab_test.requests.get")
    @patch("battlesnake_harness.ab_test.zoo_adapter.register_pool")
    def test_run_pool_stage_fast_abort_stop_reason_and_not_run_records(self, mock_reg, mock_get):
        """run_pool_stage stop_reason names aborting mode with z and delta, notes unrun modes, and records NOT_RUN."""
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_get.return_value = mock_resp

        pool_file = self.temp_dir / "pool.json"
        pool_file.write_text(json.dumps([{"slug": "bot_a", "url": "http://127.0.0.1:8000"}]))

        active_matrix = [
            {"mode": "duel", "name": "Duel 1v1", "num_snakes": 2, "target_share": 50.0},
            {"mode": "standard", "name": "Standard 4P", "num_snakes": 4, "target_share": 25.0},
            {"mode": "royale", "name": "Royale 4P", "num_snakes": 4, "target_share": 25.0},
        ]

        def mock_worker_run(task):
            g, seed, mode, opps = task
            if mode != "duel":
                raise AssertionError(f"Worker called for '{mode}' after abort!")
            # 8 losses, 2 ties -> delta = -80.0%, z = -6.00 <= -1.645 (confident REVERT)
            if g <= 2:
                return {
                    "game_num": g,
                    "seed": seed,
                    "mode": mode,
                    "opponents": [o["slug"] for o in opps],
                    "cand": {"won": True, "score": 1.0, "turns": 20},
                    "base": {"won": True, "score": 1.0, "turns": 20},
                    "diff": 0.0,
                }
            return {
                "game_num": g,
                "seed": seed,
                "mode": mode,
                "opponents": [o["slug"] for o in opps],
                "cand": {"won": False, "score": 0.0, "turns": 20},
                "base": {"won": True, "score": 1.0, "turns": 20},
                "diff": -1.0,
            }

        with patch("battlesnake_harness.ab_test._pool_worker_init"), patch("battlesnake_harness.ab_test._pool_worker_run", side_effect=mock_worker_run):
            res = run_pool_stage(
                pool_config_path=str(pool_file),
                active_matrix=active_matrix,
                pool_games=10,
                threads=1,
                desc="test regression",
                target="PARITY",
                baseline_module="strategies.strategy_baseline",
                variant_module="strategies.strategy_variant",
            )

        self.assertFalse(res["success"])
        self.assertEqual(res["decision"], "REVERT")
        self.assertEqual(res["stop_type"], "POOL_FAILED")
        self.assertIn("Duel 1v1", res["stop_reason"])
        self.assertIn("z=", res["stop_reason"])
        self.assertIn("Δ=", res["stop_reason"])
        self.assertIn("Modes not run: Standard 4P, Royale 4P", res["stop_reason"])
        self.assertEqual(res["modes_not_run"], ["Standard 4P", "Royale 4P"])

        # Check pool_data records
        pool_data = res["pool_data"]
        self.assertEqual(len(pool_data), 3)
        self.assertEqual(pool_data[0]["mode"], "duel")
        self.assertEqual(pool_data[0]["decision"], "REVERT")

        self.assertEqual(pool_data[1]["mode"], "standard")
        self.assertEqual(pool_data[1]["decision"], "NOT_RUN")
        self.assertEqual(pool_data[1]["status"], "NOT_RUN")
        self.assertEqual(pool_data[1]["games"], 0)

        self.assertEqual(pool_data[2]["mode"], "royale")
        self.assertEqual(pool_data[2]["decision"], "NOT_RUN")
        self.assertEqual(pool_data[2]["status"], "NOT_RUN")
        self.assertEqual(pool_data[2]["games"], 0)

    @patch("battlesnake_harness.ab_test.requests.get")
    @patch("battlesnake_harness.ab_test.zoo_adapter.register_pool")
    def test_run_pool_stage_no_revert_success(self, mock_reg, mock_get):
        """run_pool_stage with no reverts completes successfully across all modes without NOT_RUN."""
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_get.return_value = mock_resp

        pool_file = self.temp_dir / "pool.json"
        pool_file.write_text(json.dumps([{"slug": "bot_a", "url": "http://127.0.0.1:8000"}]))

        active_matrix = [
            {"mode": "duel", "name": "Duel 1v1", "num_snakes": 2, "target_share": 50.0},
            {"mode": "standard", "name": "Standard 4P", "num_snakes": 4, "target_share": 25.0},
        ]

        def mock_worker_run(task):
            g, seed, mode, opps = task
            return {
                "game_num": g,
                "seed": seed,
                "mode": mode,
                "opponents": [o["slug"] for o in opps],
                "cand": {"won": True, "score": 1.0, "turns": 20, "placement_pts": 4.0},
                "base": {"won": True, "score": 1.0, "turns": 20, "placement_pts": 4.0},
                "diff": 0.0,
            }

        with patch("battlesnake_harness.ab_test._pool_worker_init"), patch("battlesnake_harness.ab_test._pool_worker_run", side_effect=mock_worker_run):
            res = run_pool_stage(
                pool_config_path=str(pool_file),
                active_matrix=active_matrix,
                pool_games=10,
                threads=1,
                desc="test pass",
                target="PARITY",
                baseline_module="strategies.strategy_baseline",
                variant_module="strategies.strategy_variant",
            )

        self.assertTrue(res["success"])
        self.assertIn(res["decision"], ("KEEP", "PARITY"))
        self.assertEqual(res["stop_type"], "POOL_COMPLETE")
        self.assertIn("zero regressions across 2 mode(s)", res["stop_reason"])
        self.assertEqual(len(res["pool_data"]), 2)
        for pm in res["pool_data"]:
            self.assertNotEqual(pm["decision"], "NOT_RUN")
            self.assertTrue(pm["verdict_sealed"])
            self.assertLess(pm["games"], 10)


if __name__ == "__main__":
    unittest.main()
