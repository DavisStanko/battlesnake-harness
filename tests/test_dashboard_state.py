"""Unit tests for dashboard state derivation and calculation logic.

Validates the explicit 4-state UI derivation: EMPTY, RUNNING, COMPLETE, ABORTED,
completeness summary computation, interrupted stage detection, and data-presence rules.
Runs in <1 second (rendering/calculation tests only, zero screenshots).
"""

import time
import unittest
from battlesnake_harness.ab_dashboard import (
    DASHBOARD_HTML,
    DashboardState,
    calculate_eta,
    compute_completeness_line,
    derive_ui_state,
    determine_interrupted_stage,
    format_left_duration,
    format_decisive_mode_cell,
    format_history_date,
    render_html_with_state,
)


class TestDashboardStateDerivation(unittest.TestCase):
    """Test derive_ui_state() with fixture /api/data payloads."""

    def test_empty_state_variants(self):
        # Empty dictionary / None
        self.assertEqual(derive_ui_state({}), "EMPTY")
        self.assertEqual(derive_ui_state(None), "EMPTY")

        # Missing or blank experiment_desc
        self.assertEqual(derive_ui_state({"experiment_desc": ""}), "EMPTY")
        self.assertEqual(derive_ui_state({"experiment_desc": "   "}), "EMPTY")
        self.assertEqual(derive_ui_state({"total_planned_games": 800}), "EMPTY")

        # total_planned_games == 0
        self.assertEqual(
            derive_ui_state({"experiment_desc": "Test Run", "total_planned_games": 0}),
            "EMPTY",
        )
        self.assertEqual(
            derive_ui_state({"experiment_desc": "Test Run", "total_planned_games": "0"}),
            "EMPTY",
        )

        # DISCONNECTED or FAILED with no run must NEVER be DISCONNECTED or ABORTED - always EMPTY
        self.assertEqual(
            derive_ui_state({
                "runner_alive": False,
                "status": "DISCONNECTED",
                "stop_type": "DISCONNECTED",
                "experiment_desc": "",
            }),
            "EMPTY",
        )
        self.assertEqual(
            derive_ui_state({
                "runner_alive": False,
                "status": "DISCONNECTED",
                "stop_type": "DISCONNECTED",
                "experiment_desc": "Some Experiment",
                "total_planned_games": 0,
            }),
            "EMPTY",
        )

    def test_running_state(self):
        # runner_alive == True always derives RUNNING
        payload = {
            "experiment_desc": "Fast Bitmask Adjacency",
            "total_planned_games": 800,
            "runner_alive": True,
            "status": "RUNNING",
        }
        self.assertEqual(derive_ui_state(payload), "RUNNING")

        # Even if status is IDLE or something else, runner_alive == True is RUNNING
        payload_idle_runner = {
            "experiment_desc": "Fast Bitmask Adjacency",
            "total_planned_games": 800,
            "runner_alive": True,
            "status": "IDLE",
        }
        self.assertEqual(derive_ui_state(payload_idle_runner), "RUNNING")

    def test_complete_state_verdicts(self):
        verdicts = [
            "KEEP",
            "PARITY",
            "REVERT",
            "MATRIX_COMPLETE",
            "FINISHED",
            "TEST_FAILURE",
            "MAXIMUM_REACHED",
            "EARLY_STOP_HIGH",
            "EARLY_STOP_LOW",
            "USER_SKIPPED",
        ]
        for v in verdicts:
            payload = {
                "experiment_desc": "Fast Bitmask Adjacency",
                "total_planned_games": 800,
                "runner_alive": False,
                "stop_type": v,
            }
            self.assertEqual(
                derive_ui_state(payload),
                "COMPLETE",
                f"Expected COMPLETE for stop_type={v}",
            )

        # status == FINISHED or TEST_FAILURE
        self.assertEqual(
            derive_ui_state({
                "experiment_desc": "Fast Bitmask Adjacency",
                "total_planned_games": 800,
                "runner_alive": False,
                "status": "FINISHED",
            }),
            "COMPLETE",
        )
        self.assertEqual(
            derive_ui_state({
                "experiment_desc": "Fast Bitmask Adjacency",
                "total_planned_games": 800,
                "runner_alive": False,
                "status": "TEST_FAILURE",
            }),
            "COMPLETE",
        )

        # Recommendation / stop_reason without DISCONNECTED/FAILED
        self.assertEqual(
            derive_ui_state({
                "experiment_desc": "Fast Bitmask Adjacency",
                "total_planned_games": 800,
                "runner_alive": False,
                "recommendation": "KEEP",
            }),
            "COMPLETE",
        )

    def test_aborted_state(self):
        # runner_alive == False and stop_type in (DISCONNECTED, FAILED) with active experiment
        payload_disconnected = {
            "experiment_desc": "Fast Bitmask Adjacency",
            "total_planned_games": 800,
            "runner_alive": False,
            "stop_type": "DISCONNECTED",
            "stop_reason": "Process killed by SIGTERM",
        }
        self.assertEqual(derive_ui_state(payload_disconnected), "ABORTED")

        payload_failed = {
            "experiment_desc": "Fast Bitmask Adjacency",
            "total_planned_games": 800,
            "runner_alive": False,
            "stop_type": "FAILED",
            "stop_reason": "Pre-flight unit test failure",
        }
        self.assertEqual(derive_ui_state(payload_failed), "ABORTED")


class TestDashboardCalculations(unittest.TestCase):
    """Test completeness line and interrupted stage detection."""

    def test_self_play_eta_includes_queued_pool_without_timing_history(self):
        eta = calculate_eta(
            matrix_progress=[
                {"mode": "standard", "status": "RUNNING", "games": 30, "max_games": 200},
            ],
            current_mode="standard",
            current_played=30,
            current_max_games=200,
            current_mode_elapsed=300,
            run_type="self",
            mode_timings=[],
            unit_tests_data={"status": "PASSED"},
            depth_data={"passed": True, "duration_sec": 24},
            include_pool_stage=True,
        )

        self.assertGreater(eta["stage_etas"]["pool"], 0)
        self.assertEqual(len([item for item in eta["breakdown"] if item.get("stage") == "pool"]), 1)
        pool_mode = next(item for item in eta["breakdown"] if item.get("stage") == "pool")
        self.assertEqual(pool_mode["games_left"], 100)

    def test_pool_progress_separates_replication_rate_from_cumulative_games(self):
        state = DashboardState()
        state.handle_update({
            "action": "init",
            "target": "PARITY",
            "run_type": "pool",
            "pool_enabled": True,
            "pool_games_per_mode": 50,
            "min_games": 50,
            "max_games": 100,
            "experiment_desc": "Pool ETA regression",
            "game_mode": "standard",
            "num_snakes": 4,
            "matrix_progress": [{
                "mode": "standard",
                "name": "Standard",
                "status": "PENDING",
                "games": 0,
                "max_games": 100,
            }],
        })
        state.handle_update({
            "action": "update_pool_game",
            "mode": "standard",
            "game_num": 50,
            "max_games": 100,
            "round_label": "Primary Pool Gate",
            "cand_score": 0.0,
            "base_score": 0.0,
        })
        state.handle_update({
            "action": "update_pool_game",
            "mode": "standard",
            "game_num": 51,
            "max_games": 100,
            "round_label": "Fresh-Seed Replication",
            "cand_score": 0.0,
            "base_score": 0.0,
        })

        data = state.to_dict()
        self.assertEqual(data["current_mode_played"], 51)
        self.assertEqual(data["current_mode_rate_played"], 1)
        self.assertGreater(data["eta_seconds"], 0)
        self.assertEqual(data["matrix_progress"][0]["max_games"], 100)
        self.assertEqual(data["eta_breakdown"][0]["games_left"], 49)

    def test_zero_eta_is_rendered_as_zero_time_left(self):
        self.assertEqual(format_left_duration(0), "0:00")
        rendered = render_html_with_state(
            DASHBOARD_HTML,
            {
                "experiment_desc": "Completed benchmark",
                "total_planned_games": 100,
                "runner_alive": True,
                "status": "RUNNING",
                "eta_seconds": 0,
            },
        )
        self.assertIn('id="headerStatLeft">0:00</strong>', rendered)

    def test_compute_completeness_line(self):
        # Matrix complete, pool unplayed
        data1 = {
            "matrix_progress": [
                {"status": "PASSED", "games": 200, "max_games": 200},
                {"status": "PASSED", "games": 200, "max_games": 200},
                {"status": "PASSED", "games": 200, "max_games": 200},
                {"status": "PASSED", "games": 200, "max_games": 200},
            ],
            "pool_data": {"total_games": 0},
        }
        self.assertEqual(
            compute_completeness_line(data1),
            "Partial results — matrix complete (800/800), pool unplayed.",
        )

        # Matrix partial, pool unplayed
        data2 = {
            "matrix_progress": [
                {"status": "PASSED", "games": 200, "max_games": 200},
                {"status": "RUNNING", "games": 150, "max_games": 200},
            ],
            "pool_data": {"total_games": 0},
        }
        self.assertEqual(
            compute_completeness_line(data2),
            "Partial results — matrix partial (350/400), pool unplayed.",
        )

        # Matrix complete, pool partial
        data3 = {
            "matrix_progress": [
                {"status": "PASSED", "games": 200, "max_games": 200},
                {"status": "PASSED", "games": 200, "max_games": 200},
                {"status": "PASSED", "games": 200, "max_games": 200},
                {"status": "PASSED", "games": 200, "max_games": 200},
            ],
            "pool_data": {"total_games": 42},
        }
        self.assertEqual(
            compute_completeness_line(data3),
            "Partial results — matrix complete (800/800), pool partial (42 games).",
        )

    def test_determine_interrupted_stage(self):
        self.assertEqual(
            determine_interrupted_stage({"stop_reason": "Pre-flight snakecheck failed"}),
            "depth",
        )
        self.assertEqual(
            determine_interrupted_stage({"stop_reason": "Depth benchmark regression on turn 50"}),
            "depth",
        )
        self.assertEqual(
            determine_interrupted_stage({"stop_reason": "Self-play simulation terminated"}),
            "self",
        )
        self.assertEqual(
            determine_interrupted_stage({"stop_reason": "Zoo pool evaluation aborted"}),
            "pool",
        )
        self.assertEqual(
            determine_interrupted_stage({"run_type": "depth", "stop_reason": "Process killed"}),
            "depth",
        )
        self.assertEqual(
            determine_interrupted_stage({"run_type": "pool", "stop_reason": "Process killed"}),
            "pool",
        )


class TestDashboardRunHistory(unittest.TestCase):
    """Test Phase 3 Run History: date format and delta color calculations."""

    def test_date_formatting(self):
        self.assertEqual(format_history_date("2026-11-02 07:15:24"), "Nov 2 07:15")
        self.assertEqual(format_history_date("2026-10-24 09:18:44"), "Oct 24 09:18")

    def test_delta_color_threshold(self):
        # > 0.5 is green
        green_cell = format_decisive_mode_cell("POOL", 75.0, 1.2)
        self.assertIn("var(--pipeline-green)", green_cell)
        # < -0.5 is red
        red_cell = format_decisive_mode_cell("POOL", 65.0, -1.2)
        self.assertIn("var(--pipeline-red)", red_cell)
        # within +-0.5 is muted
        muted_cell_pos = format_decisive_mode_cell("SELF", 25.3, 0.3)
        self.assertIn("var(--pipeline-text-muted)", muted_cell_pos)
        muted_cell_neg = format_decisive_mode_cell("SELF", 24.8, -0.2)
        self.assertIn("var(--pipeline-text-muted)", muted_cell_neg)


if __name__ == "__main__":
    unittest.main()
