#!/usr/bin/env python3
"""
test_pool_gate_enforcement.py — Tests enforcing the 4-stage pipeline:
Unit Tests -> Depth Benchmark -> Zoo Pool Gate (Stage 3) -> Self-Play Matrix (Stage 4).

Verifies:
1. Stage 3 Pool Gate fails loudly if pool cannot run when target requires pool.
2. Stage 3 Pool Gate REVERT immediately rejects the candidate without running self-play.
3. Stage 3 Pool Gate PASS proceeds to Stage 4 Self-Play, recording both pool and self-play data.
4. For EVAL_IMPROVEMENT, self-play parity results in REVERT (improvement not proven),
   while self-play KEEP results in KEEP acceptance.
5. A Rule 3 BUG FIX completes without pool.
"""

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import ab_test
from ab_test import run_ab_test_engine, STRATEGY_BASELINE, STRATEGY_VARIANT


class TestPoolGateEnforcement(unittest.TestCase):
    def setUp(self):
        self.temp_dir_obj = tempfile.TemporaryDirectory()
        self.temp_dir = Path(self.temp_dir_obj.name)
        (self.temp_dir / "ab_results").mkdir(parents=True, exist_ok=True)
        (self.temp_dir / "harness").mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        self.temp_dir_obj.cleanup()

    @patch("ab_test.ensure_dashboard_running")
    @patch("tests.test_strategy.run_variant_unit_tests", return_value=(True, "All passed"))
    @patch("harness.depth_test.run_depth_test", return_value=(True, {"overall": {"passed": True}}))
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
    @patch("tests.test_strategy.run_variant_unit_tests", return_value=(True, "All passed"))
    @patch("harness.depth_test.run_depth_test", return_value=(True, {"overall": {"passed": True}}))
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
    @patch("tests.test_strategy.run_variant_unit_tests", return_value=(True, "All passed"))
    @patch("harness.depth_test.run_depth_test", return_value=(True, {"overall": {"passed": True}}))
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
    @patch("tests.test_strategy.run_variant_unit_tests", return_value=(True, "All passed"))
    @patch("harness.depth_test.run_depth_test", return_value=(True, {"overall": {"passed": True}}))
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
    @patch("tests.test_strategy.run_variant_unit_tests", return_value=(True, "All passed"))
    @patch("harness.depth_test.run_depth_test", return_value=(True, {"overall": {"passed": True}}))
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


if __name__ == "__main__":
    unittest.main()
