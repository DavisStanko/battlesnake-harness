#!/usr/bin/env python3
"""
test_pool_gate_enforcement.py — Tests enforcing the 3-stage pipeline:
Depth Benchmark (Stage 1) -> Zoo Pool Gate (Stage 2) -> Self-Play Matrix (Stage 3).

Verifies:
1. Stage 2 Pool Gate fails loudly if pool cannot run when target requires pool.
2. Stage 2 Pool Gate REVERT immediately rejects the candidate without running self-play.
3. Stage 2 Pool Gate PASS proceeds to Stage 3 Self-Play, recording both pool and self-play data.
4. For EVAL_IMPROVEMENT, self-play parity results in REVERT (improvement not proven),
   while self-play KEEP results in KEEP acceptance.
5. A Rule 3 BUG FIX completes without pool.
"""

import os
import sys
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
import ab_test
from ab_test import (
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
        (self.temp_dir / "ab_results").mkdir(parents=True, exist_ok=True)
        (self.temp_dir / "battlesnake-harness").mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        self.temp_dir_obj.cleanup()

    @patch("ab_test.ensure_dashboard_running")
    @patch("ab_test.run_snakecheck_preflight", return_value=(True, "All passed"))
    @patch("battlesnake_harness.depth_test.run_depth_test", return_value=(True, {"overall": {"passed": True}}))
    @patch("ab_test.print_matrix_summary")
    @patch("ab_test.append_results_ledger")
    def test_parity_fails_loudly_if_pool_cannot_run(
        self, mock_ledger, mock_summary, mock_depth, mock_unit, mock_dash_fn
    ):
        """A PARITY target must fail loudly in Stage 3 if pool config is missing, writing no completed history."""
        mock_dash = MagicMock()
        mock_dash_fn.return_value = mock_dash

        # Point PROJECT_ROOT and DEFAULT_POOL_CONFIG_PATH to empty temp dir with NO pool_snakes.json
        with patch("ab_test.PROJECT_ROOT", self.temp_dir):
            with patch("ab_test.DEFAULT_POOL_CONFIG_PATH", self.temp_dir / "nonexistent_pool.json"):
                with self.assertRaises(RuntimeError) as ctx:
                    run_ab_test_engine(
                        desc="Refactor test",
                        modes="standard",
                        target="PARITY",
                        skip_smoke=True,
                    )
                self.assertIn("External pool gate required", str(ctx.exception))

        # Check history file: must NOT contain a MATRIX_COMPLETE record
        history_file = self.temp_dir / "ab_results" / "ab_history.json"
        if history_file.exists():
            records = json.loads(history_file.read_text())
            for r in records:
                self.assertNotEqual(r.get("stop_type"), "MATRIX_COMPLETE")

    @patch("ab_test.ensure_dashboard_running")
    @patch("ab_test.run_snakecheck_preflight", return_value=(True, "All passed"))
    @patch("battlesnake_harness.depth_test.run_depth_test", return_value=(True, {"overall": {"passed": True}}))
    @patch("ab_test.print_matrix_summary")
    @patch("ab_test.append_results_ledger")
    @patch("ab_test.run_pool_stage")
    @patch("ab_test._run_single_mode_simulation")
    def test_pool_revert_rejects_without_self_play(
        self, mock_sim, mock_pool_stage, mock_ledger, mock_summary, mock_depth, mock_unit, mock_dash_fn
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

        with patch("ab_test.PROJECT_ROOT", self.temp_dir):
            run_ab_test_engine(
                desc="Regressed candidate",
                modes="standard",
                target="PARITY",
                skip_smoke=True,
            )

        mock_pool_stage.assert_called_once()
        mock_sim.assert_not_called()

        history_file = self.temp_dir / "ab_results" / "ab_history.json"
        self.assertTrue(history_file.exists())
        records = json.loads(history_file.read_text())
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["recommendation"], "REVERT")
        self.assertEqual(records[0]["stop_type"], "POOL_FAILED")

    @patch("ab_test.ensure_dashboard_running")
    @patch("ab_test.run_snakecheck_preflight", return_value=(True, "All passed"))
    @patch("battlesnake_harness.depth_test.run_depth_test", return_value=(True, {"overall": {"passed": True}}))
    @patch("ab_test.print_matrix_summary")
    @patch("ab_test.append_results_ledger")
    @patch("ab_test.run_pool_stage")
    def test_parity_pool_pass_proceeds_to_self_play_and_records_pool_data(
        self, mock_pool_stage, mock_ledger, mock_summary, mock_depth, mock_unit, mock_dash_fn
    ):
        """A PARITY target whose pool passes proceeds to self-play, producing final history with both pool and matrix data."""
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

        with patch("ab_test.PROJECT_ROOT", self.temp_dir):
            with patch("ab_test._run_single_mode_simulation", return_value=parity_result):
                run_ab_test_engine(
                    desc="Refactor test",
                    modes="standard",
                    target="PARITY",
                    skip_smoke=True,
                )

        mock_pool_stage.assert_called_once()

        history_file = self.temp_dir / "ab_results" / "ab_history.json"
        self.assertTrue(history_file.exists())
        records = json.loads(history_file.read_text())
        self.assertEqual(len(records), 1)
        self.assertIsNotNone(records[0].get("pool_data"))
        self.assertEqual(records[0]["stop_type"], "MATRIX_COMPLETE")
        self.assertEqual(records[0]["recommendation"], "PARITY")

    @patch("ab_test.ensure_dashboard_running")
    @patch("ab_test.run_snakecheck_preflight", return_value=(True, "All passed"))
    @patch("battlesnake_harness.depth_test.run_depth_test", return_value=(True, {"overall": {"passed": True}}))
    @patch("ab_test.print_matrix_summary")
    @patch("ab_test.append_results_ledger")
    @patch("ab_test.run_pool_stage")
    def test_eval_improvement_requires_self_play_improvement(
        self, mock_pool_stage, mock_ledger, mock_summary, mock_depth, mock_unit, mock_dash_fn
    ):
        """EVAL_IMPROVEMENT reverts if self-play only reaches parity, and accepts if self-play achieves KEEP."""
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
        with patch("ab_test.PROJECT_ROOT", self.temp_dir):
            with patch("ab_test._run_single_mode_simulation", return_value=parity_result):
                run_ab_test_engine(
                    desc="Eval improvement candidate",
                    modes="standard",
                    target="EVAL_IMPROVEMENT",
                    skip_smoke=True,
                )

        history_file = self.temp_dir / "ab_results" / "ab_history.json"
        records = json.loads(history_file.read_text())
        self.assertEqual(records[-1]["recommendation"], "REVERT")
        self.assertEqual(records[-1]["stop_type"], "MATRIX_PARITY_FAILED_TARGET")

        # Case 2: At least 1 mode KEEP -> KEEP
        keep_result = dict(parity_result)
        keep_result["decision"] = "KEEP"
        keep_result["var_win_share"] = 32.0
        keep_result["z_score"] = 2.4

        with patch("ab_test.PROJECT_ROOT", self.temp_dir):
            with patch("ab_test._run_single_mode_simulation", return_value=keep_result):
                run_ab_test_engine(
                    desc="Eval improvement candidate",
                    modes="standard",
                    target="EVAL_IMPROVEMENT",
                    skip_smoke=True,
                )

        records = json.loads(history_file.read_text())
        self.assertEqual(records[-1]["recommendation"], "KEEP")
        self.assertEqual(records[-1]["stop_type"], "MATRIX_COMPLETE")

    @patch("ab_test.ensure_dashboard_running")
    @patch("ab_test.run_snakecheck_preflight", return_value=(True, "All passed"))
    @patch("battlesnake_harness.depth_test.run_depth_test", return_value=(True, {"overall": {"passed": True}}))
    @patch("ab_test.print_matrix_summary")
    @patch("ab_test.append_results_ledger")
    @patch("ab_test.run_pool_stage")
    def test_rule3_bug_fix_runs_pool_unconditionally(
        self, mock_pool_stage, mock_ledger, mock_summary, mock_depth, mock_unit, mock_dash_fn
    ):
        """Under Rule 3, all 4 stages (including Stage 3 Zoo Pool) execute unconditionally for BUG FIX."""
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

        with patch("ab_test.PROJECT_ROOT", self.temp_dir):
            with patch("ab_test._run_single_mode_simulation", return_value=parity_result):
                run_ab_test_engine(
                    desc="fix: avoid illegal corner trap",
                    modes="standard",
                    target="BUG FIX",
                    skip_smoke=True,
                )

        mock_pool_stage.assert_called_once()

        history_file = self.temp_dir / "ab_results" / "ab_history.json"
        self.assertTrue(history_file.exists())
        records = json.loads(history_file.read_text())
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["stop_type"], "MATRIX_COMPLETE")
        self.assertEqual(records[0]["recommendation"], "PARITY")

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
        with patch("ab_test._pool_worker_init"), patch("ab_test._pool_worker_run", side_effect=mock_worker_run):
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
        self.assertEqual(mode_stats[0]["games"], 10)
        self.assertEqual(len(all_games), 10)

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
        with patch("ab_test._pool_worker_init"), patch("ab_test._pool_worker_run", side_effect=mock_worker_run):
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
        """A round with no reverts runs every mode and returns results identical to today (empty unrun_modes)."""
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

        with patch("ab_test._pool_worker_init"), patch("ab_test._pool_worker_run", side_effect=mock_worker_run):
            mode_stats, all_games, opps, unrun_modes = execute_pool_evaluation_round(
                pool_snakes=pool_snakes,
                active_matrix=active_matrix,
                variant_module="strategies.strategy_variant",
                baseline_module="strategies.strategy_baseline",
                pool_games=10,
                threads=1,
                seed_offset=1000,
            )

        # Runs all modes
        self.assertEqual(len(mode_stats), 2)
        self.assertEqual(mode_stats[0]["mode"], "duel")
        self.assertEqual(mode_stats[1]["mode"], "standard")
        self.assertEqual(mode_stats[0]["decision"], "PARITY")
        self.assertEqual(mode_stats[1]["decision"], "PARITY")
        self.assertEqual(unrun_modes, [])
        self.assertEqual(len(all_games), 20)

    @patch("ab_test.requests.get")
    @patch("ab_test.zoo_adapter.register_pool")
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

        with patch("ab_test._pool_worker_init"), patch("ab_test._pool_worker_run", side_effect=mock_worker_run):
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

    @patch("ab_test.requests.get")
    @patch("ab_test.zoo_adapter.register_pool")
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

        with patch("ab_test._pool_worker_init"), patch("ab_test._pool_worker_run", side_effect=mock_worker_run):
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
            self.assertEqual(pm["games"], 10)


if __name__ == "__main__":
    unittest.main()
