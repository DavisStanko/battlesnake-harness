#!/usr/bin/env python3
# battlesnake-harness: an A/B testing harness and simulation engine for Battlesnake AI strategies.
# Copyright (C) 2026 Davis Stanko (https://davisstanko.com)
# License: GPL-3.0-only (see LICENSE.md).
"""
ab_test.py — Automated A/B Testing Harness for Battlesnake Strategies

Combines deterministic safety checks, official Battlesnake binary smoke-testing,
and high-speed in-process parallel simulation streaming live to the web dashboard.

Workflow:
1. Deterministic Safety & Binary Verification:
   - Runs the external snakecheck suite against the variant over HTTP.
   - Launches strategy servers and executes a 1-game smoke test with the official
     Battlesnake CLI binary to verify Flask routing, JSON contracts, and runtime health.
2. Fast In-Process A/B Simulation:
   - Evaluates moves in-process using simulator.py and multiprocessing across CPU cores.
   - Enforces 500ms Battlesnake move timeout ceiling with exact timing.
   - Streams live match updates, standings, and win rates to http://localhost:8888.
3. Automated Checkpoints & Early Stopping:
   - Checks every 100 games after 200 games.
   - Early stops at >60.0% win share (KEEP) or <40.0% win share (REVERT).
4. Decision Policy:
   - Bug fix (desc contains 'fix'/'bug'/'blunder'): KEEP if win share >= 50.0%.
   - General improvement: KEEP if win share >= 51.5%.

Usage:
    python ab_test.py [--desc "Description of your change"]
"""

import argparse
import concurrent.futures
import copy
import csv
from datetime import datetime
import json
import math
import multiprocessing as mp
import multiprocessing.pool
import os
from pathlib import Path
import random
import re
import requests
import signal
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional, Tuple, Sequence

# Ensure harness and project root are on sys.path
HARNESS_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = HARNESS_DIR.parent if (HARNESS_DIR.parent / "strategies").exists() else HARNESS_DIR
if str(HARNESS_DIR) not in sys.path:
    sys.path.insert(0, str(HARNESS_DIR))
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import importlib
import inspect
import importlib.util

from ab_dashboard import DashboardClient, ensure_dashboard_running
from simulator import simulate_turn
import zoo_adapter

if (HARNESS_DIR.parent / "strategies").exists():
    DEFAULT_BASELINE_MODULE: str = "strategies.strategy_baseline"
    DEFAULT_VARIANT_MODULE: str = "strategies.strategy_variant"
else:
    DEFAULT_BASELINE_MODULE: str = "example_snakes.baseline"
    DEFAULT_VARIANT_MODULE: str = "example_snakes.variant"

_strategy_baseline: Any = None
_strategy_variant: Any = None
_baseline_module_name: str = DEFAULT_BASELINE_MODULE
_variant_module_name: str = DEFAULT_VARIANT_MODULE


def load_strategy_module(module_or_path: str) -> Any:
    """
    Dynamically loads a Battlesnake strategy module from a dotted module path
    or a Python file path.
    """
    path_candidate = Path(module_or_path)
    if module_or_path.endswith(".py") or path_candidate.is_file():
        mod_name = path_candidate.stem
        spec = importlib.util.spec_from_file_location(mod_name, str(path_candidate.resolve()))
        if spec is None or spec.loader is None:
            raise ImportError(f"Could not load specification for strategy file: {module_or_path}")
        mod = importlib.util.module_from_spec(spec)
        sys.modules[mod_name] = mod
        spec.loader.exec_module(mod)
    else:
        mod = importlib.import_module(module_or_path)

    # Ensure required interface is present:
    # 1. INFO: dict
    if not hasattr(mod, "INFO") or not isinstance(getattr(mod, "INFO"), dict):
        setattr(mod, "INFO", {"apiversion": "1", "author": "Battlesnake", "color": "#888888", "head": "default", "tail": "default"})

    # 2. choose_move(game_state, wrap=False, constrictor=False) -> str
    if not hasattr(mod, "choose_move"):
        if hasattr(mod, "move"):
            orig_move = getattr(mod, "move")
            def wrapped_choose_move(game_state: Dict[str, Any], wrap: bool = False, constrictor: bool = False) -> str:
                res = orig_move(game_state)
                if isinstance(res, dict):
                    return res.get("move", "up")
                return str(res)
            setattr(mod, "choose_move", wrapped_choose_move)
        else:
            raise AttributeError(f"Strategy module '{module_or_path}' must define 'choose_move(game_state, wrap, constrictor)' or 'move(game_state)'")

    return mod


def init_strategies(baseline_module: str, variant_module: str) -> None:
    global _strategy_baseline, _strategy_variant, _baseline_module_name, _variant_module_name
    _baseline_module_name = baseline_module
    _variant_module_name = variant_module
    _strategy_baseline = load_strategy_module(baseline_module)
    _strategy_variant = load_strategy_module(variant_module)


def _init_worker(baseline_module: str, variant_module: str) -> None:
    init_strategies(baseline_module, variant_module)


def create_worker_pool(
    threads: int = 5,
    baseline_module: str = DEFAULT_BASELINE_MODULE,
    variant_module: str = DEFAULT_VARIANT_MODULE,
) -> mp.pool.Pool:
    """Creates a persistent multiprocessing worker pool pre-initialized with strategy modules."""
    return mp.Pool(
        processes=threads,
        initializer=_init_worker,
        initargs=(baseline_module, variant_module),
    )


# Pre-initialize defaults so imported helpers work unconditionally
init_strategies(_baseline_module_name, _variant_module_name)

# ---------------------------------------------------------------------------
# Project Configuration Constants
# ---------------------------------------------------------------------------
THREADS = 8                 # Fixed simulation worker process count
MIN_GAMES = 30             # Minimum games before evaluating dynamic statistical early stop (rethought from fixed 50)
MAX_GAMES = 200            # Maximum games to play before hard stop
CHECK_INTERVAL = 1         # Evaluate statistical confidence dynamically on every completed game (>= MIN_GAMES)
Z_CRIT_EARLY = 2.80        # Z-score cutoff for early stop (>99.5% confidence, p < 0.0026)
Z_CRIT_REGRESSION = 1.645  # Z-score cutoff at MAX_GAMES for regression detection (95% confidence, p < 0.05)
Z_CRIT_KEEP = 1.645        # one-sided 95% significance required for KEEP at MAX_GAMES
EARLY_STOP_HIGH = 60.0     # Base nominal upper cutoff in 1v1
EARLY_STOP_LOW = 40.0      # Base nominal lower cutoff in 1v1
EARLY_STOP_HIGH_4P = 35.0  # Base nominal upper cutoff in 4-player
EARLY_STOP_LOW_4P = 18.0   # Base nominal lower cutoff in 4-player
THRESHOLD_IMPROVEMENT = 51.5  # Win share threshold (%) required for general improvements in 1v1
THRESHOLD_BUG_FIX = 50.0      # Win share threshold (%) required for bug fixes in 1v1
THRESHOLD_4P_IMPROVEMENT = 25.5 # Win share threshold (%) required for general improvements in 4p
THRESHOLD_4P_BUG_FIX = 25.0     # Win share threshold (%) required for bug fixes in 4p
DEFAULT_POOL_GAMES = 50       # Default paired games per mode for external pool evaluation (Updated per user instruction: 50)
DEFAULT_POOL_CONFIG_PATH = str(PROJECT_ROOT / "battlesnake-harness" / "pool_snakes.json")
MOVE_TIMEOUT_SEC = 0.500   # 500ms official Battlesnake turn time limit
ACHIEVABLE_DIFFS_4P = [
    -3.0, -2.5, -2.0, -1.5, -1.0, -0.5, 0.0, 0.5, 1.0, 1.5, 2.0, 2.5, 3.0
]
ENABLE_VERDICT_SEAL: bool = (os.environ.get("BS_DISABLE_VERDICT_SEAL") != "1")


def get_statistical_thresholds(total_played: int, num_snakes: int, z_crit: float = Z_CRIT_EARLY) -> Tuple[float, float]:
    """
    Computes dynamic continuous early-stop thresholds based on binomial standard error at sample size N.
    High Stop: min(100.0, p0 + z_crit * SE)
    Low Stop: max(0.0, p0 - z_crit * SE)
    """
    p0 = 50.0 if num_snakes == 2 else 25.0
    p0_frac = p0 / 100.0
    if total_played <= 0:
        return 100.0, 0.0
    se = math.sqrt(p0_frac * (1.0 - p0_frac) / total_played) * 100.0
    high_stop = min(100.0, p0 + z_crit * se)
    low_stop = max(0.0, p0 - z_crit * se)
    return high_stop, low_stop


def self_play_delta_pct(win_share: float, target_share: float, num_snakes: int) -> float:
    """Self-play delta for display/ledger purposes.

    Duels have a single baseline opponent, so the head-to-head delta is
    candidate win share minus baseline win share (which is 100 - candidate).
    4-player modes keep the excess-over-parity delta.
    """
    if num_snakes == 2:
        return win_share - (100.0 - win_share)
    return win_share - target_share


def compute_z_score(win_share: float, total_played: int, num_snakes: int) -> Tuple[float, float]:
    """
    Computes standard error and z-score vs parity.
    Returns: (z_score, se_percentage)
    """
    p0 = 50.0 if num_snakes == 2 else 25.0
    p0_frac = p0 / 100.0
    if total_played <= 0:
        return 0.0, 0.0
    se = math.sqrt(p0_frac * (1.0 - p0_frac) / total_played) * 100.0
    z = (win_share - p0) / se if se > 0 else 0.0
    return z, se


def compute_points_z_score(
    cand_points: Sequence[float],
) -> Tuple[float, float, float]:
    """
    Computes (z_score, se, mean_difference) for candidate 4P placement points in self-play.
    Per game:
      d_i = P_cand,i - (2.0 - P_cand,i / 3.0) = (4/3) * P_cand,i - 2.0
    Returns:
      (z_score, se_of_mean_diff, mean_diff)
    """
    if not cand_points:
        return 0.0, 0.0, 0.0

    N = len(cand_points)
    diffs = [(4.0 / 3.0) * float(p) - 2.0 for p in cand_points]
    mean_d = sum(diffs) / N

    if N > 1:
        var_d = sum((d - mean_d) ** 2 for d in diffs) / (N - 1)
        se = math.sqrt(var_d / N)
        if se < 1e-6 and abs(mean_d) > 1e-6:
            # Fallback to theoretical null variance if sample variance is near zero
            # Null variance of P in symmetric 4P is 1.25, var(d) = (16/9)*1.25 = 20/9
            se = math.sqrt((20.0 / 9.0) / N)
    else:
        var_d = 0.0
        se = 0.0

    z = (mean_d / se) if se > 1e-6 else 0.0
    return z, se, mean_d


def compute_4p_verdict_bounds(
    diffs: Sequence[float],
    target_games: int = MAX_GAMES,
    min_diff: float = -3.0,
    max_diff: float = 3.0,
    achievable_diffs: Optional[Sequence[float]] = None,
) -> Tuple[float, float, float, float, float, float]:
    """
    Computes (z_min, z_max, mean_min, mean_max, se_min, se_max) over every completion
    of the remaining games in 4-player modes.
    Paired difference is bounded in [min_diff, max_diff] (default [-3.0, +3.0]).
    Final mean is bounded by all-worst and all-best completions.
    Standard deviation is maximized by evaluating all r+1 endpoint splits,
    and minimized by placing remaining differences as close to running mean
    as achievable point values allow.
    """
    if achievable_diffs is None:
        achievable_diffs = ACHIEVABLE_DIFFS_4P
    n = len(diffs)
    if n == 0:
        return 0.0, 0.0, 0.0, 0.0, 0.0, 0.0
    r = target_games - n
    if r < 0:
        r = 0
        target_games = n

    s1 = sum(diffs)
    s2 = sum(d * d for d in diffs)

    if r == 0:
        mean_d = s1 / target_games
        var_d = (s2 - target_games * mean_d * mean_d) / (target_games - 1) if target_games > 1 else 0.0
        se = math.sqrt(max(0.0, var_d) / target_games)
        if se < 1e-6 and abs(mean_d) > 1e-6:
            se = math.sqrt((20.0 / 9.0) / target_games)
        z = (mean_d / se) if se > 1e-6 else 0.0
        return z, z, mean_d, mean_d, se, se

    mean_min = (s1 + r * min_diff) / target_games
    mean_max = (s1 + r * max_diff) / target_games

    # Maximum standard error: evaluate all r+1 endpoint splits
    se_max = 0.0
    for k in range(r + 1):
        s1_k = s1 + k * min_diff + (r - k) * max_diff
        s2_k = s2 + k * (min_diff ** 2) + (r - k) * (max_diff ** 2)
        m_k = s1_k / target_games
        v_k = (s2_k - target_games * m_k * m_k) / (target_games - 1)
        se_k = math.sqrt(max(0.0, v_k) / target_games)
        if se_k > se_max:
            se_max = se_k
    if se_max < 1e-6:
        se_max = math.sqrt((20.0 / 9.0) / target_games)

    # Minimum standard error: place remaining differences as close to running mean as achievable
    running_mean = s1 / n
    v_low = max([v for v in achievable_diffs if v <= running_mean] or [achievable_diffs[0]])
    v_high = min([v for v in achievable_diffs if v >= running_mean] or [achievable_diffs[-1]])
    se_min = float("inf")
    for m in range(r + 1):
        s1_m = s1 + m * v_low + (r - m) * v_high
        s2_m = s2 + m * (v_low ** 2) + (r - m) * (v_high ** 2)
        m_m = s1_m / target_games
        v_m = (s2_m - target_games * m_m * m_m) / (target_games - 1)
        se_m = math.sqrt(max(0.0, v_m) / target_games)
        if se_m < se_min:
            se_min = se_m
    if se_min < 1e-6:
        se_min = math.sqrt((20.0 / 9.0) / target_games)

    z_min = min(mean_min / se_max, mean_min / se_min)
    z_max = max(mean_max / se_min, mean_max / se_max)
    return z_min, z_max, mean_min, mean_max, se_min, se_max


def compute_duel_verdict_bounds(
    wins: float,
    draws: float,
    total_played: int,
    target_games: int = MAX_GAMES,
) -> Tuple[float, float, float, float]:
    """
    Computes (z_min, z_max, ws_min, ws_max) for Duels (1v1).
    Final win-share z is strictly monotone in the final win count.
    Evaluates the two extreme completions (all remaining losses vs all remaining wins).
    """
    r = target_games - total_played
    if r < 0:
        r = 0
    pts = wins + 0.5 * draws
    se = math.sqrt(0.25 / target_games) * 100.0
    ws_min = (pts / target_games) * 100.0
    ws_max = ((pts + r) / target_games) * 100.0
    z_min = (ws_min - 50.0) / se
    z_max = (ws_max - 50.0) / se
    return z_min, z_max, ws_min, ws_max


def check_verdict_seal(
    num_snakes: int,
    target: str,
    total_played: int,
    target_games: int = MAX_GAMES,
    cand_points: Optional[Sequence[float]] = None,
    diffs: Optional[Sequence[float]] = None,
    wins: float = 0.0,
    draws: float = 0.0,
    keep_threshold: Optional[float] = None,
    min_diff: float = -3.0,
    max_diff: float = 3.0,
    achievable_diffs: Optional[Sequence[float]] = None,
) -> Tuple[bool, Optional[str], Optional[str], Tuple[float, float]]:
    """
    Checks if the final verdict is mathematically sealed over every completion
    of the remaining games.
    Returns:
      (is_sealed, sealed_verdict, stop_reason, (z_min, z_max))
    """
    if total_played < 2:
        return False, None, None, (0.0, 0.0)

    norm_target = target.upper()
    if norm_target in ("IMPROVEMENT", "EVAL_IMPROVEMENT"):
        norm_target = "IMPROVEMENT"

    if num_snakes == 2:
        if keep_threshold is None:
            keep_threshold = THRESHOLD_BUG_FIX if norm_target != "IMPROVEMENT" else THRESHOLD_IMPROVEMENT
        z_min, z_max, ws_min, ws_max = compute_duel_verdict_bounds(wins, draws, total_played, target_games)
        is_keep = (z_min >= Z_CRIT_KEEP and ws_min >= keep_threshold)
        is_revert = (z_max <= -Z_CRIT_REGRESSION)
        is_parity = (z_min > -Z_CRIT_REGRESSION and (z_max < Z_CRIT_KEEP or ws_max < keep_threshold))
    else:
        if diffs is None and cand_points is not None:
            diffs = [(4.0 / 3.0) * float(p) - 2.0 for p in cand_points]
        if diffs is None or len(diffs) == 0:
            return False, None, None, (0.0, 0.0)

        z_min, z_max, mean_min, mean_max, se_min, se_max = compute_4p_verdict_bounds(
            diffs, target_games, min_diff=min_diff, max_diff=max_diff, achievable_diffs=achievable_diffs
        )
        is_keep = (z_min >= Z_CRIT_KEEP and mean_min > 0)
        is_revert = (z_max <= -Z_CRIT_REGRESSION and mean_max < 0)
        is_parity = (z_min > -Z_CRIT_REGRESSION and z_max < Z_CRIT_KEEP)

    if is_keep:
        sealed_decision = "KEEP"
        stop_reason = (
            f"Mode verdict sealed as KEEP at game {total_played}/{target_games} "
            f"(final z guaranteed in [{z_min:+.2f}, {z_max:+.2f}] >= +{Z_CRIT_KEEP:.2f}). Confident improvement."
        )
        return True, sealed_decision, stop_reason, (round(z_min, 2), round(z_max, 2))
    elif is_revert:
        sealed_decision = "REVERT"
        stop_reason = (
            f"Mode verdict sealed as REVERT at game {total_played}/{target_games} "
            f"(final z guaranteed in [{z_min:+.2f}, {z_max:+.2f}] <= -{Z_CRIT_REGRESSION:.2f}). Confident regression."
        )
        return True, sealed_decision, stop_reason, (round(z_min, 2), round(z_max, 2))
    elif is_parity:
        sealed_decision = "PARITY"
        stop_reason = (
            f"Mode verdict sealed as PARITY at game {total_played}/{target_games} "
            f"(final z guaranteed in [{z_min:+.2f}, {z_max:+.2f}] within parity confidence band). Confident no regression."
        )
        return True, sealed_decision, stop_reason, (round(z_min, 2), round(z_max, 2))

    return False, None, None, (round(z_min, 2), round(z_max, 2))


def classify_max_games_outcome(
    var_win_share: float,
    z_final: float,
    keep_threshold: float,
    num_snakes: int,
    max_opp_win_share: float = 0.0,
    se: Optional[float] = None,
    cand_mean_pts: Optional[float] = None,
    base_mean_pts: Optional[float] = None,
    delta_pts: Optional[float] = None,
) -> Tuple[str, bool, str]:
    """
    Evaluates the final outcome when MAX_GAMES are played without early stop.

    Outcomes:
    - In 1v1 (num_snakes == 2):
      Judged on win share vs parity (50%).
      KEEP: win share >= keep_threshold AND z_final >= Z_CRIT_KEEP (one-sided p < 0.05).
      REVERT: z_final <= -Z_CRIT_REGRESSION (statistically significantly below parity).
      PARITY: all other cases within the parity confidence band.
    - In 4-player modes (num_snakes == 4):
      Judged on placement points difference:
      KEEP: z_final >= Z_CRIT_KEEP (1.645) and delta_pts > 0.
      REVERT: z_final <= -Z_CRIT_REGRESSION (-1.645) and delta_pts < 0.
      PARITY: within 95% parity confidence band (-1.645 < z < 1.645).

    Returns:
        (decision, passed, reason)
    """
    if num_snakes == 2:
        is_improvement = (var_win_share >= keep_threshold and z_final >= Z_CRIT_KEEP)
        is_regression = (z_final <= -Z_CRIT_REGRESSION)

        if is_improvement:
            passed = True
            decision = "KEEP"
            stop_reason = (
                f"Variant achieved win share {var_win_share:.1f}% >= target {keep_threshold:.1f}% "
                f"(z={z_final:+.2f} vs parity). Confident improvement."
            )
        elif is_regression:
            passed = False
            decision = "REVERT"
            stop_reason = (
                f"Variant win share {var_win_share:.1f}% is statistically significantly below parity "
                f"(z={z_final:+.2f} <= -{Z_CRIT_REGRESSION:.2f}, p<0.05). Confident regression."
            )
        else:
            passed = True
            decision = "PARITY"
            se_str = f", SE={se:.1f}%" if se is not None else ""
            stop_reason = (
                f"Variant achieved win share {var_win_share:.1f}% within parity confidence band "
                f"(z={z_final:+.2f}{se_str}). Confident no regression."
            )
        return decision, passed, stop_reason
    else:
        # 4-player modes: judged on placement points difference when points are provided
        has_points = (cand_mean_pts is not None or base_mean_pts is not None or delta_pts is not None)
        if has_points:
            if delta_pts is None and cand_mean_pts is not None and base_mean_pts is not None:
                delta_pts = cand_mean_pts - base_mean_pts

            is_improvement = (z_final >= Z_CRIT_KEEP and (delta_pts is None or delta_pts > 0))
            is_regression = (z_final <= -Z_CRIT_REGRESSION and (delta_pts is None or delta_pts < 0))

            pts_info = f" {cand_mean_pts:.2f} vs {base_mean_pts:.2f} baseline" if (cand_mean_pts is not None and base_mean_pts is not None) else ""
            d_info = f" (diff {delta_pts:+.2f})" if delta_pts is not None else ""

            if is_improvement:
                passed = True
                decision = "KEEP"
                stop_reason = (
                    f"Variant achieved mean placement points{pts_info}{d_info} "
                    f"(z={z_final:+.2f} >= +{Z_CRIT_KEEP:.2f} vs parity). Confident improvement."
                )
            elif is_regression:
                passed = False
                decision = "REVERT"
                stop_reason = (
                    f"Variant mean placement points{pts_info}{d_info} is statistically significantly below parity "
                    f"(z={z_final:+.2f} <= -{Z_CRIT_REGRESSION:.2f}, p<0.05). Confident regression."
                )
            else:
                passed = True
                decision = "PARITY"
                se_str = f", SE={se:.2f}" if se is not None else ""
                stop_reason = (
                    f"Variant achieved mean placement points{pts_info}{d_info} within parity confidence band "
                    f"(z={z_final:+.2f}{se_str}). Confident no regression."
                )
            return decision, passed, stop_reason
        else:
            # Legacy fallback when placement points are not provided: win-share based evaluation
            is_improvement = (
                var_win_share >= keep_threshold
                and var_win_share >= max_opp_win_share
                and z_final >= Z_CRIT_KEEP
            )
            is_regression = (z_final <= -Z_CRIT_REGRESSION)

            if is_improvement:
                passed = True
                decision = "KEEP"
                stop_reason = (
                    f"Variant achieved win share {var_win_share:.1f}% >= target {keep_threshold:.1f}% "
                    f"(z={z_final:+.2f} vs parity). Confident improvement."
                )
            elif is_regression:
                passed = False
                decision = "REVERT"
                stop_reason = (
                    f"Variant win share {var_win_share:.1f}% is statistically significantly below parity "
                    f"(z={z_final:+.2f} <= -{Z_CRIT_REGRESSION:.2f}, p<0.05). Confident regression."
                )
            else:
                passed = True
                decision = "PARITY"
                se_str = f", SE={se:.1f}%" if se is not None else ""
                stop_reason = (
                    f"Variant achieved win share {var_win_share:.1f}% within parity confidence band "
                    f"(z={z_final:+.2f}{se_str}). Confident no regression."
                )
            return decision, passed, stop_reason


# Smoke Test Ports & Services
PORT_BASELINE = 8000
PORT_VARIANT = 8001
DASHBOARD_PORT = 8888

STRATEGY_BASELINE = "baseline"
STRATEGY_VARIANT = "variant"

MODES_MATRIX = [
    {
        "mode": "constrictor",
        "name": "Constrictor 4P",
        "num_snakes": 4,
        "target_share": 25.0,
        "high_stop": EARLY_STOP_HIGH_4P,
        "low_stop": EARLY_STOP_LOW_4P,
    },
    {
        "mode": "royale",
        "name": "Royale 4P",
        "num_snakes": 4,
        "target_share": 25.0,
        "high_stop": EARLY_STOP_HIGH_4P,
        "low_stop": EARLY_STOP_LOW_4P,
    },
    {
        "mode": "duel",
        "name": "Duel 1v1",
        "num_snakes": 2,
        "target_share": 50.0,
        "high_stop": EARLY_STOP_HIGH,
        "low_stop": EARLY_STOP_LOW,
    },
    {
        "mode": "standard",
        "name": "Standard 4P",
        "num_snakes": 4,
        "target_share": 25.0,
        "high_stop": EARLY_STOP_HIGH_4P,
        "low_stop": EARLY_STOP_LOW_4P,
    },
]

_WINNER_RE = re.compile(r"Game completed after (\d+) turns\. (.+?) was the winner\.")
_DRAW_RE = re.compile(r"Game completed after (\d+) turns\..* tied\.")
_COMPLETED_RE = re.compile(r"Game completed after (\d+) turns\.")
_CONN_ERR_RE = re.compile(r"(connection refused|Error getting snake metadata|dial tcp)", re.I)


# ── In-Process Simulation Engine ─────────────────────────────────────────────

def _move_kwargs(move_fn: Any, turn_cache: Dict[str, Any]) -> Dict[str, Any]:
    """Passes the shared turn cache only to strategies whose choose_move accepts it.

    The documented strategy interface is choose_move(game_state, wrap, constrictor).
    The cache is a harness-side optimization for strategies built to use it; a
    black-box strategy must never be handed harness internals it did not ask for.
    """
    try:
        params = inspect.signature(move_fn).parameters
    except (TypeError, ValueError):
        return {}
    if "turn_cache" in params or any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
    ):
        return {"turn_cache": turn_cache}
    return {}


def _run_timed_move(
    move_fn: Any,
    game_state: Dict[str, Any],
    wrap: bool = False,
    constrictor: bool = False,
    **kwargs: Any,
) -> Tuple[Optional[str], float]:
    """Executes a strategy move function and tracks elapsed time."""
    t0 = time.perf_counter()
    chosen_move = move_fn(game_state, wrap=wrap, constrictor=constrictor, **kwargs)
    elapsed = time.perf_counter() - t0
    return chosen_move, elapsed


def _setup_initial_board(
    seed: int,
    game_num: int = 1,
    width: int = 11,
    height: int = 11,
    num_snakes: int = 2,
    mode: str = "standard",
) -> Tuple[Dict[str, Any], List[Dict[str, Any]], random.Random]:
    """Initializes a standard 11x11 board matching official spawn rules for 2 or 4 snakes with balanced rotation."""
    rng = random.Random(seed)
    mn, md, mx = 1, (width - 1) // 2, width - 2
    corners = [(mn, mn), (mn, mx), (mx, mn), (mx, mx)]
    cardinals = [(mn, md), (md, mn), (md, mx), (mx, md)]

    if num_snakes == 4:
        # Perfectly balanced spawn and seating rotation:
        # Alternate between corners and cardinals every 4 games
        use_corners = ((game_num - 1) // 4) % 2 == 0
        base_spawns = list(corners) if use_corners else list(cardinals)

        # Rotate snake slot assignment cyclically: variant takes slot 0, 1, 2, 3 in turn
        # and receives base_spawns[slot] to visit every physical spawn position uniformly
        var_slot = (game_num - 1) % 4
        snake_defs: List[Optional[Dict[str, str]]] = [None] * 4
        snake_defs[var_slot] = {"id": STRATEGY_VARIANT, "name": STRATEGY_VARIANT}
        baselines = [
            {"id": f"{STRATEGY_BASELINE}_1", "name": f"{STRATEGY_BASELINE}_1"},
            {"id": f"{STRATEGY_BASELINE}_2", "name": f"{STRATEGY_BASELINE}_2"},
            {"id": f"{STRATEGY_BASELINE}_3", "name": f"{STRATEGY_BASELINE}_3"},
        ]
        b_idx = 0
        for slot in range(4):
            if snake_defs[slot] is None:
                snake_defs[slot] = baselines[b_idx]
                b_idx += 1

        snakes = [
            {
                "id": sdef["id"],
                "name": sdef["name"],
                "health": 100,
                "body": [{"x": pt[0], "y": pt[1]}] * 3,
                "head": {"x": pt[0], "y": pt[1]},
                "length": 3,
            }
            for sdef, pt in zip(snake_defs, base_spawns)
        ]
    else:
        # 2-player mode: alternate corners and cardinals every 4 games
        # with mirrored pairwise swaps across opposing positions
        use_corners = ((game_num - 1) // 4) % 2 == 0
        pool = list(corners) if use_corners else list(cardinals)
        step = (game_num - 1) % 4
        pairs = [(pool[0], pool[3]), (pool[3], pool[0]), (pool[1], pool[2]), (pool[2], pool[1])]
        p_var, p_base = pairs[step]

        if (game_num - 1) % 2 == 0:
            s_first, s_second = (STRATEGY_BASELINE, p_base), (STRATEGY_VARIANT, p_var)
        else:
            s_first, s_second = (STRATEGY_VARIANT, p_var), (STRATEGY_BASELINE, p_base)

        snakes = [
            {
                "id": s_first[0],
                "name": s_first[0],
                "health": 100,
                "body": [{"x": s_first[1][0], "y": s_first[1][1]}] * 3,
                "head": {"x": s_first[1][0], "y": s_first[1][1]},
                "length": 3,
            },
            {
                "id": s_second[0],
                "name": s_second[0],
                "health": 100,
                "body": [{"x": s_second[1][0], "y": s_second[1][1]}] * 3,
                "head": {"x": s_second[1][0], "y": s_second[1][1]},
                "length": 3,
            },
        ]

    center = (md, (height - 1) // 2)
    if mode == "constrictor":
        food = []
    else:
        food = [{"x": center[0], "y": center[1]}]
        for sn in snakes:
            hx, hy = sn["head"]["x"], sn["head"]["y"]
            candidates = [(hx - 1, hy - 1), (hx - 1, hy + 1), (hx + 1, hy - 1), (hx + 1, hy + 1)]
            valid = []
            for c in candidates:
                if not (0 <= c[0] < width and 0 <= c[1] < height):
                    continue
                if c == center:
                    continue
                if (c[0] in (0, width - 1)) and (c[1] in (0, height - 1)):
                    continue
                is_away = False
                if c[0] < hx < center[0] or center[0] < hx < c[0]:
                    is_away = True
                elif c[1] < hy < center[1] or center[1] < hy < c[1]:
                    is_away = True
                if is_away and not any(f["x"] == c[0] and f["y"] == c[1] for f in food):
                    valid.append(c)
            if valid:
                chosen = rng.choice(valid)
                food.append({"x": chosen[0], "y": chosen[1]})

    board = {
        "width": width,
        "height": height,
        "food": food,
        "hazards": [],
        "snakes": snakes,
    }
    return board, snakes, rng


def _build_game_state(
    current_snake: Dict[str, Any],
    active_snakes: List[Dict[str, Any]],
    current_food: List[Dict[str, Any]],
    board_width: int,
    board_height: int,
    turn: int,
    game_id: str,
    mode: str = "standard",
    hazards: Optional[List[Dict[str, Any]]] = None,
    turn_cache: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Constructs isolated game_state dictionary matching the Battlesnake API."""
    if hazards is None:
        hazards = []

    if turn_cache is not None and "board_dict" in turn_cache:
        board_dict = turn_cache["board_dict"]
    else:
        board_dict = {
            "width": board_width,
            "height": board_height,
            "snakes": [
                {
                    "id": s["id"],
                    "name": s["name"],
                    "health": s["health"],
                    "body": [{"x": pt["x"], "y": pt["y"]} for pt in s["body"]],
                    "head": {"x": s["head"]["x"], "y": s["head"]["y"]},
                    "length": s["length"],
                }
                for s in active_snakes
            ],
            "food": [{"x": f["x"], "y": f["y"]} for f in current_food],
            "hazards": [{"x": hz["x"], "y": hz["y"]} for hz in hazards],
        }
        if turn_cache is not None:
            turn_cache["board_dict"] = board_dict

    state = {
        "game": {
            "id": game_id,
            "ruleset": {
                "name": mode,
                "version": "v1.2.3",
                "settings": {
                    "foodSpawnChance": 15 if mode != "constrictor" else 0,
                    "minimumFood": 1 if mode != "constrictor" else 0,
                    "hazardDamagePerTurn": 14,
                    "royale": {
                        "shrinkEveryNTurns": 25,
                    },
                    "squad": {
                        "allowBodyCollisions": False,
                        "sharedElimination": False,
                        "sharedHealth": False,
                        "sharedLength": False,
                    },
                },
            },
            "map": "standard",
            "timeout": 500,
            "source": "custom",
        },
        "turn": turn,
        "board": board_dict,
        "you": {
            "id": current_snake["id"],
            "name": current_snake["name"],
            "health": current_snake["health"],
            "body": [{"x": pt["x"], "y": pt["y"]} for pt in current_snake["body"]],
            "head": {"x": current_snake["head"]["x"], "y": current_snake["head"]["y"]},
            "length": current_snake["length"],
        },
    }
    if turn_cache is not None:
        state["_turn_cache"] = turn_cache
    return state


def compute_placement_points(
    graded_id: str,
    all_snake_ids: Sequence[str],
    elimination_turns: Dict[str, int],
) -> float:
    """Computes placement points for graded_id in a 4-player game (0.0 to 3.0).

    Per opponent:
    - 1.0 if opponent eliminated before our snake
    - 0.5 if opponent eliminated on the same turn as our snake
    - 0.0 if opponent outlived our snake (or survived while our snake died)
    """
    if len(all_snake_ids) != 4:
        return 0.0
    pts = 0.0
    t_graded = elimination_turns.get(graded_id)
    for opp_id in all_snake_ids:
        if opp_id == graded_id:
            continue
        t_opp = elimination_turns.get(opp_id)
        if t_graded is None:
            # Graded snake survived to game end
            if t_opp is not None:
                pts += 1.0
            else:
                pts += 0.5
        else:
            # Graded snake was eliminated at turn t_graded
            if t_opp is None:
                pts += 0.0
            elif t_opp < t_graded:
                pts += 1.0
            elif t_opp == t_graded:
                pts += 0.5
            else:
                pts += 0.0
    return pts


def simulate_single_game(
    game_num: int,
    seed: int,
    max_turns: int = 1000,
    mode: str = "duel",
) -> Dict[str, Any]:
    """Runs a complete in-process game simulation between baseline and variant."""
    t_game_start = time.perf_counter()
    num_snakes = 4 if mode in ("standard", "ffa", "royale", "constrictor") else 2
    wrap = mode in ("wrapped", "wrapped-constrictor", "spicy-meteors")
    constrictor = mode in ("constrictor", "wrapped-constrictor")

    board, snakes, rng = _setup_initial_board(seed, game_num=game_num, num_snakes=num_snakes, mode=mode)
    all_snake_ids = [s["id"] for s in snakes]
    elimination_turns: Dict[str, int] = {}
    turn = 0
    winner = None
    tied_snakes: List[str] = []
    base_depths: List[int] = []
    var_depths: List[int] = []

    if hasattr(_strategy_variant, "reset_elim_placement_decision_changes"):
        _strategy_variant.reset_elim_placement_decision_changes()

    while turn < max_turns:
        if len(snakes) == 0:
            winner = "DRAW"
            break
        elif len(snakes) == 1:
            winner = snakes[0]["id"]
            break

        # In Royale mode, concentric hazard ring expands every 25 turns inward
        if mode == "royale":
            sauce_depth = min(turn // 25, (board["width"] + 1) // 2)
            if sauce_depth > 0:
                w, h = board["width"], board["height"]
                board["hazards"] = [
                    {"x": x, "y": y}
                    for x in range(w)
                    for y in range(h)
                    if min(x, w - 1 - x, y, h - 1 - y) < sauce_depth
                ]
            else:
                board["hazards"] = []

        moves: Dict[str, str] = {}
        last_alive_snakes = [s["id"] for s in snakes]

        # Rotate evaluation and board snake ordering turn-by-turn to prevent structural seating bias
        turn_offset = turn % len(snakes)
        ordered_snakes = snakes[turn_offset:] + snakes[:turn_offset]

        timed_out_ids: set = set()
        turn_cache: Dict[str, Any] = {}
        for sn in ordered_snakes:
            s_id = sn["id"]
            strat_module = _strategy_variant if s_id == STRATEGY_VARIANT else _strategy_baseline
            if strat_module is None:
                init_strategies(_baseline_module_name, _variant_module_name)
                strat_module = _strategy_variant if s_id == STRATEGY_VARIANT else _strategy_baseline
            move_fn = strat_module.choose_move
            game_state = _build_game_state(
                current_snake=sn,
                active_snakes=ordered_snakes,
                current_food=board["food"],
                board_width=board["width"],
                board_height=board["height"],
                turn=turn,
                game_id=f"game_{game_num}_{seed}",
                mode=mode,
                hazards=board.get("hazards", []),
                turn_cache=turn_cache,
            )

            chosen_move, elapsed = _run_timed_move(
                move_fn, game_state, wrap=wrap, constrictor=constrictor, **_move_kwargs(move_fn, turn_cache)
            )
            if elapsed > MOVE_TIMEOUT_SEC:
                # Over the arena move limit: the reply is denied and the snake is eliminated.
                timed_out_ids.add(s_id)
                continue
            moves[s_id] = chosen_move if (chosen_move in ("up", "down", "left", "right")) else "up"
            d = getattr(strat_module, "LAST_SEARCH_DEPTH", 0)
            if d > 0:
                if s_id == STRATEGY_VARIANT:
                    var_depths.append(d)
                else:
                    base_depths.append(d)

        if timed_out_ids:
            snakes = [s for s in snakes if s["id"] not in timed_out_ids]
            if not snakes:
                turn += 1
                for s_id in last_alive_snakes:
                    elimination_turns[s_id] = turn
                winner = "DRAW"
                tied_snakes = list(last_alive_snakes)
                break

        board, snakes = simulate_turn(board, snakes, moves, wrap=wrap, constrictor=constrictor, hazard_damage=14)
        turn += 1
        surviving_ids = {s["id"] for s in snakes}
        for s_id in last_alive_snakes:
            if s_id not in surviving_ids:
                elimination_turns[s_id] = turn

        if len(snakes) == 1:
            winner = snakes[0]["id"]
            if winner.startswith(f"{STRATEGY_BASELINE}_"):
                winner = STRATEGY_BASELINE
            break
        elif len(snakes) == 0:
            winner = "DRAW"
            tied_snakes = list(last_alive_snakes)
            break

        # Early exit optimization: In multiplayer games (> 2 snakes), if the variant snake is eliminated
        # while 2 or more baseline snakes remain alive, the variant has definitively lost.
        # Stop simulation early to eliminate redundant minimax self-play compute between identical baselines.
        if num_snakes > 2:
            var_alive = any(s["id"] == STRATEGY_VARIANT for s in snakes)
            if not var_alive:
                winner = STRATEGY_BASELINE
                break

        # Food spawn (only if not constrictor)
        if not constrictor:
            occupied = {(seg["x"], seg["y"]) for sn in snakes for seg in sn["body"]}
            occupied.update((f["x"], f["y"]) for f in board["food"])
            unoccupied = [
                (x, y)
                for x in range(board["width"])
                for y in range(board["height"])
                if (x, y) not in occupied
            ]
            num_food = len(board["food"])
            food_needed = 0
            if num_food < 1:
                food_needed = 1 - num_food
            elif rng.randint(1, 100) <= 15:
                food_needed = 1

            if food_needed > 0 and unoccupied:
                rng.shuffle(unoccupied)
                for p in unoccupied[:food_needed]:
                    board["food"].append({"x": p[0], "y": p[1]})
        else:
            board["food"] = []

    if winner is None:
        winner = "DRAW"
        tied_snakes = [s["id"] for s in snakes]

    var_placement_pts = (
        compute_placement_points(STRATEGY_VARIANT, all_snake_ids, elimination_turns)
        if num_snakes == 4
        else None
    )

    duration_ms = (time.perf_counter() - t_game_start) * 1000.0
    var_search_depths = [d for d in var_depths if d != 99]
    var_elim_changes = (
        _strategy_variant.get_elim_placement_decision_changes()
        if hasattr(_strategy_variant, "get_elim_placement_decision_changes")
        else 0
    )
    return {
        "game": game_num,
        "seed": seed,
        "winner": winner,
        "tied_snakes": tied_snakes,
        "turns": turn,
        "duration_ms": round(duration_ms, 2),
        "base_avg_depth": round(sum(base_depths) / len(base_depths), 2) if base_depths else 0.0,
        "var_avg_depth": round(sum(var_search_depths) / len(var_search_depths), 2) if var_search_depths else (round(sum(var_depths) / len(var_depths), 2) if var_depths else 0.0),
        "var_placement_pts": var_placement_pts,
        "var_book_hits": sum(1 for d in var_depths if d == 99),
        "var_total_moves": len(var_depths),
        "var_elim_decision_changes": var_elim_changes,
    }


def _setup_pool_initial_board(
    seed: int,
    game_num: int = 1,
    eval_id: str = STRATEGY_VARIANT,
    pool_opponents: Optional[List[Dict[str, str]]] = None,
    width: int = 11,
    height: int = 11,
    num_snakes: int = 2,
    mode: str = "standard",
) -> Tuple[Dict[str, Any], List[Dict[str, Any]], random.Random]:
    """Initializes board for pool evaluation matching spawn rules and balanced rotation."""
    if pool_opponents is None or not pool_opponents:
        pool_opponents = [{"slug": "unknown_pool_snake", "url": ""}]

    rng = random.Random(seed)
    mn, md, mx = 1, (width - 1) // 2, width - 2
    corners = [(mn, mn), (mn, mx), (mx, mn), (mx, mx)]
    cardinals = [(mn, md), (md, mn), (md, mx), (mx, md)]

    def initial_body(head: Tuple[int, int]) -> List[Dict[str, int]]:
        if not (0 <= head[0] < width and 0 <= head[1] < height):
            raise ValueError(f"Pool spawn head falls outside the board at {head}.")
        return [{"x": head[0], "y": head[1]} for _ in range(3)]

    if num_snakes == 4:
        use_corners = ((game_num - 1) // 4) % 2 == 0
        base_spawns = list(corners) if use_corners else list(cardinals)

        eval_slot = (game_num - 1) % 4
        snake_defs: List[Optional[Dict[str, str]]] = [None] * 4
        snake_defs[eval_slot] = {"id": eval_id, "name": eval_id}

        opp_idx = 0
        for slot in range(4):
            if snake_defs[slot] is None:
                opp = pool_opponents[opp_idx % len(pool_opponents)]
                snake_defs[slot] = {"id": f"{opp['slug']}_{opp_idx}", "name": opp["slug"]}
                opp_idx += 1

        snakes = [
            {
                "id": sdef["id"],
                "name": sdef["name"],
                "health": 100,
                "body": initial_body(pt),
                "head": {"x": pt[0], "y": pt[1]},
                "length": 3,
            }
            for sdef, pt in zip(snake_defs, base_spawns)
        ]
    else:
        use_corners = ((game_num - 1) // 4) % 2 == 0
        pool_pts = list(corners) if use_corners else list(cardinals)
        step = (game_num - 1) % 4
        pairs = [(pool_pts[0], pool_pts[3]), (pool_pts[3], pool_pts[0]), (pool_pts[1], pool_pts[2]), (pool_pts[2], pool_pts[1])]
        p_eval, p_opp = pairs[step]

        opp = pool_opponents[0]
        opp_def = {"id": opp["slug"], "name": opp["slug"]}

        if (game_num - 1) % 2 == 0:
            s_first, s_second = ({"id": eval_id, "name": eval_id}, p_eval), (opp_def, p_opp)
        else:
            s_first, s_second = (opp_def, p_opp), ({"id": eval_id, "name": eval_id}, p_eval)

        snakes = [
            {
                "id": s_first[0]["id"],
                "name": s_first[0]["name"],
                "health": 100,
                "body": initial_body(s_first[1]),
                "head": {"x": s_first[1][0], "y": s_first[1][1]},
                "length": 3,
            },
            {
                "id": s_second[0]["id"],
                "name": s_second[0]["name"],
                "health": 100,
                "body": initial_body(s_second[1]),
                "head": {"x": s_second[1][0], "y": s_second[1][1]},
                "length": 3,
            },
        ]

    center = (md, (height - 1) // 2)
    if mode == "constrictor":
        food = []
    else:
        food = [{"x": center[0], "y": center[1]}]
        for sn in snakes:
            hx, hy = sn["head"]["x"], sn["head"]["y"]
            candidates = [(hx - 1, hy - 1), (hx - 1, hy + 1), (hx + 1, hy - 1), (hx + 1, hy + 1)]
            valid = []
            for c in candidates:
                if not (0 <= c[0] < width and 0 <= c[1] < height):
                    continue
                if c == center:
                    continue
                if (c[0] in (0, width - 1)) and (c[1] in (0, height - 1)):
                    continue
                is_away = False
                if c[0] < hx < center[0] or center[0] < hx < c[0]:
                    is_away = True
                elif c[1] < hy < center[1] or center[1] < hy < c[1]:
                    is_away = True
                if is_away and not any(f["x"] == c[0] and f["y"] == c[1] for f in food):
                    valid.append(c)
            if valid:
                chosen = rng.choice(valid)
                food.append({"x": chosen[0], "y": chosen[1]})

    board = {
        "width": width,
        "height": height,
        "food": food,
        "hazards": [],
        "snakes": snakes,
    }
    return board, snakes, rng


def simulate_single_pool_game(
    game_num: int,
    seed: int,
    mode: str,
    eval_id: str,
    eval_strategy: Any,
    pool_opponents: List[Dict[str, str]],
    max_turns: int = 1000,
) -> Dict[str, Any]:
    """Runs a complete in-process game simulation between an evaluation strategy and pool opponents."""
    t_game_start = time.perf_counter()
    num_snakes = 4 if mode in ("standard", "ffa", "royale", "constrictor") else 2
    wrap = mode in ("wrapped", "wrapped-constrictor", "spicy-meteors")
    constrictor = mode in ("constrictor", "wrapped-constrictor")

    board, snakes, rng = _setup_pool_initial_board(
        seed=seed,
        game_num=game_num,
        eval_id=eval_id,
        pool_opponents=pool_opponents,
        num_snakes=num_snakes,
        mode=mode,
    )
    all_snake_ids = [s["id"] for s in snakes]
    elimination_turns: Dict[str, int] = {}

    # Initial /start calls on turn 0
    for sn in snakes:
        init_state = _build_game_state(
            current_snake=sn,
            active_snakes=snakes,
            current_food=board["food"],
            board_width=board["width"],
            board_height=board["height"],
            turn=0,
            game_id=f"pool_{eval_id}_{game_num}_{seed}",
            mode=mode,
            hazards=board.get("hazards", []),
        )
        if sn["id"] == eval_id:
            if hasattr(eval_strategy, "start"):
                eval_strategy.start(init_state)
        else:
            zoo_adapter.start(init_state)

    turn = 1
    winner = None
    tied_snakes: List[str] = []
    eval_depths: List[int] = []
    if hasattr(eval_strategy, "reset_elim_placement_decision_changes"):
        eval_strategy.reset_elim_placement_decision_changes()

    while turn < max_turns:
        if len(snakes) == 0:
            winner = "DRAW"
            break
        elif len(snakes) == 1:
            winner = snakes[0]["id"]
            break

        if mode == "royale":
            sauce_depth = min(turn // 25, (board["width"] + 1) // 2)
            if sauce_depth > 0:
                w, h = board["width"], board["height"]
                board["hazards"] = [
                    {"x": x, "y": y}
                    for x in range(w)
                    for y in range(h)
                    if min(x, w - 1 - x, y, h - 1 - y) < sauce_depth
                ]
            else:
                board["hazards"] = []

        moves: Dict[str, str] = {}
        last_alive_snakes = [s["id"] for s in snakes]
        turn_offset = turn % len(snakes)
        ordered_snakes = snakes[turn_offset:] + snakes[:turn_offset]

        zoo_snakes = [sn for sn in ordered_snakes if sn["id"] != eval_id]
        zoo_moves: Dict[str, str] = {}
        eval_move = None
        eval_timed_out = False

        if zoo_snakes:
            with concurrent.futures.ThreadPoolExecutor(max_workers=len(zoo_snakes)) as executor:
                future_to_snake = {
                    executor.submit(
                        zoo_adapter.choose_move,
                        _build_game_state(
                            current_snake=sn,
                            active_snakes=ordered_snakes,
                            current_food=board["food"],
                            board_width=board["width"],
                            board_height=board["height"],
                            turn=turn,
                            game_id=f"pool_{eval_id}_{game_num}_{seed}",
                            mode=mode,
                            hazards=board.get("hazards", []),
                        ),
                        wrap=wrap,
                        constrictor=constrictor,
                    ): sn["id"]
                    for sn in zoo_snakes
                }
                eval_snake = next((sn for sn in ordered_snakes if sn["id"] == eval_id), None)
                if eval_snake is not None:
                    eval_game_state = _build_game_state(
                        current_snake=eval_snake,
                        active_snakes=ordered_snakes,
                        current_food=board["food"],
                        board_width=board["width"],
                        board_height=board["height"],
                        turn=turn,
                        game_id=f"pool_{eval_id}_{game_num}_{seed}",
                        mode=mode,
                        hazards=board.get("hazards", []),
                    )
                    eval_move, eval_elapsed = _run_timed_move(
                        eval_strategy.choose_move, eval_game_state, wrap=wrap, constrictor=constrictor
                    )
                    if eval_elapsed > MOVE_TIMEOUT_SEC:
                        eval_timed_out = True
                    else:
                        eval_depths.append(getattr(eval_strategy, "LAST_SEARCH_DEPTH", 0))

                for fut in concurrent.futures.as_completed(future_to_snake):
                    sn_id = future_to_snake[fut]
                    zoo_moves[sn_id] = fut.result()
        else:
            eval_snake = next((sn for sn in ordered_snakes if sn["id"] == eval_id), None)
            if eval_snake is not None:
                eval_game_state = _build_game_state(
                    current_snake=eval_snake,
                    active_snakes=ordered_snakes,
                    current_food=board["food"],
                    board_width=board["width"],
                    board_height=board["height"],
                    turn=turn,
                    game_id=f"pool_{eval_id}_{game_num}_{seed}",
                    mode=mode,
                    hazards=board.get("hazards", []),
                )
                eval_move, eval_elapsed = _run_timed_move(
                    eval_strategy.choose_move, eval_game_state, wrap=wrap, constrictor=constrictor
                )
                if eval_elapsed > MOVE_TIMEOUT_SEC:
                    eval_timed_out = True
                else:
                    eval_depths.append(getattr(eval_strategy, "LAST_SEARCH_DEPTH", 0))

        for sn in ordered_snakes:
            s_id = sn["id"]
            if s_id == eval_id:
                chosen_move = eval_move
            else:
                chosen_move = zoo_moves[s_id]
            moves[s_id] = chosen_move if (chosen_move in ("up", "down", "left", "right")) else "up"

        if eval_timed_out:
            # Over the arena move limit: the reply is denied and the snake is eliminated.
            moves.pop(eval_id, None)
            snakes = [s for s in snakes if s["id"] != eval_id]
            if not snakes:
                winner = "DRAW"
                tied_snakes = list(last_alive_snakes)
                break

        board, snakes = simulate_turn(board, snakes, moves, wrap=wrap, constrictor=constrictor, hazard_damage=14)
        turn += 1
        surviving_ids = {s["id"] for s in snakes}
        for s_id in last_alive_snakes:
            if s_id not in surviving_ids:
                elimination_turns[s_id] = turn

        if len(snakes) == 1:
            winner = snakes[0]["id"]
            break
        elif len(snakes) == 0:
            winner = "DRAW"
            tied_snakes = list(last_alive_snakes)
            break

        if num_snakes > 2:
            eval_alive = any(s["id"] == eval_id for s in snakes)
            if not eval_alive:
                winner = "POOL_OPPONENTS"
                break

        if not constrictor:
            occupied = {(seg["x"], seg["y"]) for sn in snakes for seg in sn["body"]}
            occupied.update((f["x"], f["y"]) for f in board["food"])
            unoccupied = [
                (x, y)
                for x in range(board["width"])
                for y in range(board["height"])
                if (x, y) not in occupied
            ]
            num_food = len(board["food"])
            food_needed = 0
            if num_food < 1:
                food_needed = 1 - num_food
            elif rng.randint(1, 100) <= 15:
                food_needed = 1

            if food_needed > 0 and unoccupied:
                rng.shuffle(unoccupied)
                for p in unoccupied[:food_needed]:
                    board["food"].append({"x": p[0], "y": p[1]})
        else:
            board["food"] = []

    if winner is None:
        winner = "DRAW"
        tied_snakes = [s["id"] for s in snakes]

    if winner == eval_id:
        score = 1.0
        won = True
    elif winner == "DRAW":
        if eval_id in tied_snakes:
            score = 1.0 / len(tied_snakes)
            won = False
        else:
            score = 0.0
            won = False
    else:
        score = 0.0
        won = False

    duration_ms = (time.perf_counter() - t_game_start) * 1000.0
    eval_placement_pts = (
        compute_placement_points(eval_id, all_snake_ids, elimination_turns)
        if num_snakes == 4
        else None
    )
    eval_elim_changes = (
        eval_strategy.get_elim_placement_decision_changes()
        if hasattr(eval_strategy, "get_elim_placement_decision_changes")
        else 0
    )
    return {
        "game_num": game_num,
        "seed": seed,
        "eval_id": eval_id,
        "winner": winner,
        "won": won,
        "score": score,
        "turns": turn,
        "duration_ms": round(duration_ms, 2),
        "placement_pts": eval_placement_pts,
        "book_hits": sum(1 for d in eval_depths if d == 99),
        "total_moves": len(eval_depths),
        "elim_decision_changes": eval_elim_changes,
    }


_pool_worker_cand_strat = None
_pool_worker_base_strat = None


def _pool_worker_init(pool_snakes: List[Dict[str, str]], cand_module: str, base_module: str) -> None:
    global _pool_worker_cand_strat, _pool_worker_base_strat
    zoo_adapter.register_pool(pool_snakes)
    _pool_worker_cand_strat = load_strategy_module(cand_module)
    _pool_worker_base_strat = load_strategy_module(base_module)


def _pool_worker_run(args: Tuple[int, int, str, List[Dict[str, str]]]) -> Dict[str, Any]:
    game_num, seed, mode, opponents = args
    cand_res = simulate_single_pool_game(
        game_num=game_num,
        seed=seed,
        mode=mode,
        eval_id=STRATEGY_VARIANT,
        eval_strategy=_pool_worker_cand_strat,
        pool_opponents=opponents,
    )
    base_res = simulate_single_pool_game(
        game_num=game_num,
        seed=seed,
        mode=mode,
        eval_id=STRATEGY_BASELINE,
        eval_strategy=_pool_worker_base_strat,
        pool_opponents=opponents,
    )
    diff = cand_res["score"] - base_res["score"]
    return {
        "game_num": game_num,
        "seed": seed,
        "mode": mode,
        "opponents": [o["slug"] for o in opponents],
        "cand": cand_res,
        "base": base_res,
        "diff": diff,
    }


def _worker_wrapper(args: Tuple) -> Dict[str, Any]:
    if len(args) == 3:
        game_num, seed, mode = args
    else:
        game_num, seed = args
        mode = "standard"
    return simulate_single_game(game_num, seed, mode=mode)


# ── Battlesnake Binary Smoke Test ───────────────────────────────────────────

def find_battlesnake_cli() -> str:
    cli = os.environ.get("BATTLESNAKE_CLI", str(Path.home() / "go" / "bin" / "battlesnake"))
    if not Path(cli).exists():
        cli_in_path = subprocess.run(["which", "battlesnake"], capture_output=True, text=True).stdout.strip()
        if cli_in_path:
            return cli_in_path
    return cli


def find_python_interpreter() -> str:
    venv_python = Path(__file__).parent / ".venv" / "bin" / "python"
    if venv_python.exists():
        return str(venv_python)
    return sys.executable


def launch_server(python_bin: str, strategy: str, port: int) -> subprocess.Popen:
    env = {**os.environ, "STRATEGY_NAME": strategy, "PORT": str(port)}
    return subprocess.Popen(
        [python_bin, "main.py"],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def wait_for_server(url: str, timeout: float = 10.0, interval: float = 0.25) -> bool:
    import urllib.request
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=1):
                return True
        except Exception:
            time.sleep(interval)
    return False


def kill_servers(*procs: subprocess.Popen) -> None:
    for proc in procs:
        if proc and proc.poll() is None:
            try:
                proc.terminate()
            except Exception:
                pass
    time.sleep(0.3)
    for proc in procs:
        if proc and proc.poll() is None:
            try:
                proc.kill()
            except Exception:
                pass


def run_snakecheck_preflight(python_bin: str, port: int) -> Tuple[bool, str]:
    """Serve the variant over HTTP and gate the run on the external snakecheck tool."""
    checker = PROJECT_ROOT / "snakecheck" / "snakecheck.py"
    if not checker.exists():
        return False, f"snakecheck not found at {checker}"

    proc = None
    try:
        proc = launch_server(python_bin, STRATEGY_VARIANT, port)
        base_url = f"http://127.0.0.1:{port}"
        if not wait_for_server(base_url, timeout=10.0):
            return False, f"Variant server failed to respond at {base_url}"

        res = subprocess.run(
            [python_bin, str(checker), base_url],
            capture_output=True,
            text=True,
            timeout=180,
        )
        output = (res.stdout or "") + (res.stderr or "")
        print(output.rstrip())
        if res.returncode != 0:
            return False, output.strip()
        return True, "OK"
    except Exception as exc:  # noqa: BLE001 - report any launch/check failure
        return False, f"snakecheck pre-flight exception: {exc}"
    finally:
        kill_servers(proc)


def run_binary_smoke_test(
    cli_path: str,
    python_bin: str,
    port_base: int,
    port_var: int,
    mode: str = "standard",
) -> Tuple[bool, str]:
    """Runs a 1-game smoke test with the official Battlesnake CLI to verify full HTTP stack."""
    url_base = f"http://127.0.0.1:{port_base}"
    url_var = f"http://127.0.0.1:{port_var}"

    if not Path(cli_path).exists():
        return False, f"Battlesnake CLI binary not found at '{cli_path}'"

    proc_base = proc_var = None
    try:
        proc_base = launch_server(python_bin, STRATEGY_BASELINE, port_base)
        proc_var = launch_server(python_bin, STRATEGY_VARIANT, port_var)

        if not wait_for_server(url_base, timeout=8.0):
            return False, f"Baseline server failed to respond at {url_base}"
        if not wait_for_server(url_var, timeout=8.0):
            return False, f"Variant server failed to respond at {url_var}"

        cmd = [
            cli_path, "play",
            "-W", "7", "-H", "7",
            "-u", url_base, "-n", STRATEGY_BASELINE,
            "-u", url_var, "-n", STRATEGY_VARIANT,
            "-r", "12345",
        ]
        if mode != "standard":
            cmd.extend(["-g", mode])

        res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=300,
        )
        output = res.stdout + res.stderr
        if res.returncode != 0 or _CONN_ERR_RE.search(output):
            return False, f"CLI smoke test failed: {output.strip()}"
        return True, "OK"
    except Exception as e:
        return False, f"CLI smoke test exception: {e}"
    finally:
        kill_servers(proc_base, proc_var)


# ── History & Reporting ──────────────────────────────────────────────────────

def export_history_csv(history: list, csv_path: Path) -> None:
    with csv_path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(["Date & Time", "Tested Change", "Baseline", "Draws", "Variant", "Decision"])
        for run in history:
            timestamp = run.get("timestamp", "-")
            desc = run.get("experiment_desc") or run.get("description") or "Unspecified Experiment"
            total = run.get("total_games", 0)

            base = run.get("baseline", {})
            b_wins = base.get("wins", 0) if base else 0
            b_rate = base.get("rate") if base else None
            if b_rate is None and total > 0:
                b_rate = round((b_wins / total) * 100.0, 1)
            b_str = f"{b_rate:.1f}% ({b_wins}W)" if b_rate is not None else "-"

            var = run.get("variant", {})
            v_wins = var.get("wins", 0) if var else 0
            v_rate = var.get("rate") if var else None
            if v_rate is None and total > 0:
                v_rate = round((v_wins / total) * 100.0, 1)
            v_str = f"{v_rate:.1f}% ({v_wins}W)" if v_rate is not None else "-"

            d_count = None
            if "draws" in run and isinstance(run["draws"], (int, float)):
                d_count = run["draws"]
            elif base and isinstance(base.get("draws"), (int, float)):
                d_count = base["draws"]
            elif "draws" in run and isinstance(run["draws"], dict) and isinstance(run["draws"].get("count"), (int, float)):
                d_count = run["draws"]["count"]

            if d_count is not None:
                d_rate = round((d_count / total * 100.0), 1) if total > 0 else 0.0
                d_cnt_str = f"{d_count:.2f}".rstrip('0').rstrip('.') if isinstance(d_count, float) else f"{d_count}"
                draw_str = f"{d_rate:.1f}% ({d_cnt_str}D)"
            else:
                draw_str = "-"

            rec = run.get("recommendation", "PENDING")
            writer.writerow([timestamp, desc, b_str, draw_str, v_str, rec])


def save_run_history(
    strategy_baseline: str,
    strategy_variant: str,
    total_games: int,
    results: dict,
    stop_type: str,
    stop_reason: str,
    recommendation: str,
    experiment_desc: str = "Unspecified Experiment",
    matrix_results: Optional[List[dict]] = None,
    game_mode: str = "standard",
    results_dir: Optional[Path] = None,
    depth_results: Optional[dict] = None,
    unit_tests_data: Optional[dict] = None,
    pool_data: Optional[Any] = None,
) -> Path:
    out_dir = Path(results_dir) if results_dir is not None else (PROJECT_ROOT / "ab_results")
    out_dir.mkdir(parents=True, exist_ok=True)
    history_file = out_dir / "ab_history.json"
    history_csv_file = out_dir / "ab_history.csv"

    w_base = round(results[strategy_baseline]["wins"], 2) if isinstance(results[strategy_baseline]["wins"], float) else results[strategy_baseline]["wins"]
    l_base = round(results[strategy_baseline]["losses"], 2) if isinstance(results[strategy_baseline]["losses"], float) else results[strategy_baseline]["losses"]
    d_base = round(results[strategy_baseline]["draws"], 2) if isinstance(results[strategy_baseline]["draws"], float) else results[strategy_baseline]["draws"]
    rate_base = round((w_base / total_games * 100.0) if total_games > 0 else 0.0, 1)

    w_var = round(results[strategy_variant]["wins"], 2) if isinstance(results[strategy_variant]["wins"], float) else results[strategy_variant]["wins"]
    l_var = round(results[strategy_variant]["losses"], 2) if isinstance(results[strategy_variant]["losses"], float) else results[strategy_variant]["losses"]
    d_var = round(results[strategy_variant]["draws"], 2) if isinstance(results[strategy_variant]["draws"], float) else results[strategy_variant]["draws"]
    rate_var = round((w_var / total_games * 100.0) if total_games > 0 else 0.0, 1)

    history = []
    if history_file.exists():
        with history_file.open("r", encoding="utf-8") as f:
            data = json.load(f)
            if isinstance(data, list):
                history = data

    sanitized_matrix = None
    if matrix_results is not None:
        sanitized_matrix = []
        for mr in matrix_results:
            mr_copy = dict(mr)
            if "results" in mr_copy and isinstance(mr_copy["results"], dict):
                mr_copy["results"] = {
                    s: {
                        k: (round(v, 2) if isinstance(v, float) else v)
                        for k, v in s_res.items()
                    } if isinstance(s_res, dict) else s_res
                    for s, s_res in mr_copy["results"].items()
                }
            sanitized_matrix.append(mr_copy)

    # Check if this run should merge into an existing recent entry with the same description
    # (e.g., external pool benchmark following self-play matrix for the same experiment)
    matched_idx = None
    if history:
        for i in range(len(history) - 1, max(-1, len(history) - 6), -1):
            prev = history[i]
            prev_desc = prev.get("experiment_desc") or prev.get("description")
            if experiment_desc and prev_desc == experiment_desc:
                has_mr_prev = prev.get("matrix_results") is not None
                has_mr_curr = sanitized_matrix is not None
                has_pool_prev = prev.get("pool_data") is not None
                has_pool_curr = pool_data is not None

                if (has_mr_prev and not has_pool_prev and has_pool_curr) or \
                   (has_pool_prev and not has_mr_prev and has_mr_curr):
                    matched_idx = i
                    break

    if matched_idx is not None:
        existing = history[matched_idx]
        if pool_data is not None:
            existing["pool_data"] = pool_data
        if sanitized_matrix is not None:
            existing["matrix_results"] = sanitized_matrix
        if depth_results is not None:
            existing["depth_results"] = depth_results
        if total_games > existing.get("total_games", 0):
            existing["total_games"] = total_games
            existing["baseline"] = {"wins": w_base, "losses": l_base, "draws": d_base, "rate": rate_base}
            existing["variant"] = {"wins": w_var, "losses": l_var, "draws": d_var, "rate": rate_var}
        existing["timestamp"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        existing["recommendation"] = recommendation
        existing["stop_type"] = stop_type
        existing["stop_reason"] = stop_reason
        if unit_tests_data is not None and existing.get("unit_tests") is None:
            existing["unit_tests"] = unit_tests_data
    else:
        run_entry = {
            "run_id": len(history) + 1,
            "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "experiment_desc": experiment_desc,
            "strategy_baseline": strategy_baseline,
            "strategy_variant": strategy_variant,
            "game_mode": game_mode,
            "total_games": total_games,
            "baseline": {"wins": w_base, "losses": l_base, "draws": d_base, "rate": rate_base},
            "variant": {"wins": w_var, "losses": l_var, "draws": d_var, "rate": rate_var},
            "recommendation": recommendation,
            "stop_type": stop_type,
            "stop_reason": stop_reason,
        }
        if sanitized_matrix is not None:
            run_entry["matrix_results"] = sanitized_matrix
        if depth_results is not None:
            run_entry["depth_results"] = depth_results
        if unit_tests_data is not None:
            run_entry["unit_tests"] = unit_tests_data
        if pool_data is not None:
            run_entry["pool_data"] = pool_data
        history.append(run_entry)
    history = history[-10:]

    with history_file.open("w", encoding="utf-8") as f:
        json.dump(history, f, indent=2, default=str)

    export_history_csv(history, history_csv_file)
    return history_file


def append_results_ledger(
    description: str,
    self_play_delta: Optional[str] = None,
    pool_delta: Optional[str] = None,
    decision: str = "PARITY",
    run_date: Optional[str] = None,
    ledger_path: Optional[Path] = None,
) -> Path:
    """
    Appends one row per experiment to battlesnake-harness/results_ledger.csv:
    date, description, self-play delta if run, pool delta per mode, decision.
    """
    if ledger_path is None:
        ledger_path = HARNESS_DIR / "results_ledger.csv"
    if run_date is None:
        run_date = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    file_exists = ledger_path.exists()
    header = ["date", "description", "self-play delta if run", "pool delta per mode", "decision"]

    with open(ledger_path, "a", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        if not file_exists:
            writer.writerow(header)
        writer.writerow([
            run_date,
            description,
            self_play_delta if self_play_delta is not None else "",
            pool_delta if pool_delta is not None else "",
            decision,
        ])
    return ledger_path


# ── Checkpoint Persistence & Resumption ──────────────────────────────────────

CHECKPOINT_FILE_NAME = ".active_checkpoint.json"


def get_checkpoint_path(results_dir: Path) -> Path:
    return results_dir / CHECKPOINT_FILE_NAME


def load_checkpoint(results_dir: Path) -> Optional[Dict[str, Any]]:
    path = get_checkpoint_path(results_dir)
    if not path.is_file():
        return None
    with path.open("r", encoding="utf-8") as f:
        data = json.load(f)
    if isinstance(data, dict):
        return data
    return None


def save_checkpoint(results_dir: Path, data: Dict[str, Any]) -> None:
    results_dir.mkdir(parents=True, exist_ok=True)
    path = get_checkpoint_path(results_dir)
    tmp_path = path.with_suffix(".json.tmp")
    with tmp_path.open("w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, default=str)
    tmp_path.replace(path)


def clear_checkpoint(results_dir: Path) -> None:
    path = get_checkpoint_path(results_dir)
    if path.is_file():
        path.unlink()
    tmp_path = path.with_suffix(".json.tmp")
    if tmp_path.is_file():
        tmp_path.unlink()


def print_summary(
    total_games: int,
    results: dict,
    stop_type: str,
    stop_reason: str,
    history_path: Path,
    experiment_desc: str = "Unspecified Experiment",
    recommendation: str = None,
    keep_threshold: float = THRESHOLD_IMPROVEMENT,
    total_wall_sec: float = 0.0,
    game_mode: str = "standard",
    num_snakes: int = 2,
    snakes_stats: Optional[Dict[str, dict]] = None,
) -> None:
    w_base = results[STRATEGY_BASELINE]["wins"]
    l_base = results[STRATEGY_BASELINE]["losses"]
    d_base = results[STRATEGY_BASELINE]["draws"]
    rate_base = (w_base / total_games * 100.0) if total_games > 0 else 0.0

    w_var = results[STRATEGY_VARIANT]["wins"]
    l_var = results[STRATEGY_VARIANT]["losses"]
    d_var = results[STRATEGY_VARIANT]["draws"]
    rate_var = (w_var / total_games * 100.0) if total_games > 0 else 0.0

    draw_share = 0.25 if num_snakes == 4 else 0.5
    var_win_share = ((w_var + draw_share * d_var) / total_games * 100.0) if total_games > 0 else (25.0 if num_snakes == 4 else 50.0)

    if recommendation is None:
        z_score, _ = compute_z_score(var_win_share, total_games, num_snakes)
        max_opp = 0.0
        if num_snakes == 4 and snakes_stats:
            max_opp = max(
                ((s["wins"] + 0.25 * s["draws"]) / total_games * 100.0)
                for s_id, s in snakes_stats.items()
                if s_id != STRATEGY_VARIANT
            ) if total_games > 0 else 25.0
        recommendation, _, _ = classify_max_games_outcome(
            var_win_share=var_win_share,
            z_final=z_score,
            keep_threshold=keep_threshold,
            num_snakes=num_snakes,
            max_opp_win_share=max_opp,
        )

    throughput = (total_games / total_wall_sec) if total_wall_sec > 0 else 0.0

    sep = "=" * 76
    sub_sep = "-" * 76

    print()
    print(sep)
    print("                        A/B TEST SUMMARY")
    print(sep)
    print(f"Tested Change:          {experiment_desc}")
    print(f"Game Mode:              {game_mode.upper()} ({num_snakes} Snakes)")
    print(f"Total Games Played:     {total_games}")
    print(f"Total Elapsed Time:     {total_wall_sec:.2f}s ({throughput:.3f} games/sec)")
    print(f"Stop Decision:          {stop_type}")
    print(f"Stop Reason:            {stop_reason}")
    print(f"Required Win Share:     >={keep_threshold:.1f}%")
    print(f"Final Win Share:        {var_win_share:.1f}% (Variant: {rate_var:.1f}%, Baseline: {rate_base:.1f}%)")
    print()
    if num_snakes == 4 and snakes_stats:
        if len(snakes_stats) == 2:
            print("4-Player Standings Performance (Variant vs 3-Snake Baseline Team):")
            print(sub_sep)
            print(f"{'Entity':<24} {'Wins':>8} {'Losses':>8} {'Draws':>8} {'Win Rate':>12} {'Win Share':>12} {'Target':>15}")
            print(sub_sep)
            for s_id, s_data in sorted(snakes_stats.items(), key=lambda x: x[1]["wins"], reverse=True):
                sw = s_data["wins"]
                sl = s_data["losses"]
                sd = s_data["draws"]
                srt = (sw / total_games * 100.0) if total_games > 0 else 0.0
                is_var = (s_id == STRATEGY_VARIANT)
                sws = ((sw + (0.25 if is_var else 0.75) * sd) / total_games * 100.0) if total_games > 0 else (25.0 if is_var else 75.0)
                target_str = "25.0% (1 Snake)" if is_var else "75.0% (3 Snakes)"
                sname = f"{s_id.upper()} (VARIANT)" if is_var else f"{s_id.upper()} (3 BASELINES)"
                print(f"{sname:<24} {sw:>8} {sl:>8} {sd:>8} {srt:>11.1f}% {sws:>11.1f}% {target_str:>15}")
            print(sub_sep)
        else:
            print("4-Player Standings Performance:")
            print(sub_sep)
            print(f"{'Snake':<18} {'Wins':>8} {'Losses':>8} {'Draws':>8} {'Win Rate':>12} {'Win Share':>12}")
            print(sub_sep)
            for s_id, s_data in sorted(snakes_stats.items(), key=lambda x: x[1]["wins"] + 0.25 * x[1]["draws"], reverse=True):
                sw = s_data["wins"]
                sl = s_data["losses"]
                sd = s_data["draws"]
                srt = (sw / total_games * 100.0) if total_games > 0 else 0.0
                sws = ((sw + 0.25 * sd) / total_games * 100.0) if total_games > 0 else 25.0
                sname = s_id.upper().replace("_", " ")
                print(f"{sname:<18} {sw:>8} {sl:>8} {sd:>8} {srt:>11.1f}% {sws:>11.1f}%")
            print(sub_sep)
    else:
        print("Strategy Performance:")
        print(sub_sep)
        print(f"{'Strategy':<15} {'Wins':>8} {'Losses':>8} {'Draws':>8} {'Win Rate':>12}")
        print(sub_sep)
        print(f"{STRATEGY_BASELINE:<15} {w_base:>8} {l_base:>8} {d_base:>8} {rate_base:>11.1f}%")
        print(f"{STRATEGY_VARIANT:<15} {w_var:>8} {l_var:>8} {d_var:>8} {rate_var:>11.1f}%")
        print(sub_sep)
    print()
    print(f"Final Recommendation:   {recommendation} (Win Share: {var_win_share:.1f}% vs Target: {keep_threshold:.1f}%)")
    print(f"History File:           {history_path}")
    print(sep)
    print()


def print_matrix_summary(
    matrix_results: List[Dict[str, Any]],
    overall_recommendation: str,
    overall_stop_reason: str,
    total_games: int,
    total_wall_sec: float,
    experiment_desc: str,
    history_path: Path,
    depth_results: Optional[dict] = None,
) -> None:
    sep = "=" * 88
    sub_sep = "-" * 88
    throughput = (total_games / total_wall_sec) if total_wall_sec > 0 else 0.0

    print()
    print(sep)
    print("                MULTI-MODE A/B REGRESSION MATRIX SCORECARD")
    print(sep)
    print(f"Tested Change:          {experiment_desc}")
    print(f"Total Games Played:     {total_games} across {len(matrix_results)} ranked modes")
    print(f"Total Elapsed Time:     {total_wall_sec:.2f}s ({throughput:.3f} games/sec)")
    print(f"Matrix Status:          {overall_stop_reason}")
    print()
    print(f"{'Mode':<14} {'Snakes':>6} {'Games':>7} {'Win Share':>10} {'Points (V/B)':>13} {'Target':>8} {'Depth (V/B)':>13} {'Result':>12}")
    print(sub_sep)
    for m in matrix_results:
        if m.get("stop_type") == "USER_SKIPPED":
            res_badge = "⏭️ SKIPPED"
        elif m.get("decision") == "KEEP":
            res_badge = "✅ KEEP"
        elif m.get("decision") == "PARITY":
            res_badge = "🟡 PARITY"
        else:
            res_badge = "❌ REVERT"
        name = m.get("name", m.get("mode", "").upper())
        snakes = m.get("num_snakes", 2)
        games = m.get("total_played", 0)
        ws = m.get("var_win_share", 0.0)
        target = m.get("target_share", 50.0 if snakes == 2 else 25.0)
        vd = m.get("var_avg_depth", 0.0)
        bd = m.get("base_avg_depth", 0.0)
        depth_str = f"{vd:.1f}/{bd:.1f}" if (vd > 0 or bd > 0) else "N/A"
        if snakes == 4 and m.get("cand_mean_pts") is not None and m.get("base_mean_pts") is not None:
            pts_str = f"{m['cand_mean_pts']:.2f}/{m['base_mean_pts']:.2f}"
        else:
            pts_str = "N/A"
        print(f"{name:<14} {snakes:>6} {games:>7} {ws:>9.1f}% {pts_str:>13} {target:>7.1f}% {depth_str:>13} {res_badge:>12}")
    print(sub_sep)
    for m in matrix_results:
        if m.get("verdict_sealed"):
            s_int = m.get("seal_interval", [0.0, 0.0])
            name = m.get("name", m.get("mode", "").upper())
            print(f"  [Verdict Sealed] {name}: sealed as {m.get('decision')} at {m.get('total_played')} games (final z in [{s_int[0]:+.2f}, {s_int[1]:+.2f}])")
    print()
    if overall_recommendation == "KEEP":
        matrix_status_note = "Passed regression criteria with confirmed improvement"
    elif overall_recommendation == "PARITY":
        matrix_status_note = "Confirmed parity across all tested modes (no regression detected)"
    elif overall_recommendation == "INCOMPLETE":
        matrix_status_note = "All tested modes skipped"
    else:
        matrix_status_note = "Regression confirmed in one or more modes"
    print(f"Final Matrix Decision:  {overall_recommendation} ({matrix_status_note})")
    total_elim_changes = sum(m.get("total_elim_decision_changes", 0) for m in matrix_results)
    if total_elim_changes > 0:
        print(f"Total Root Elim Decision Changes: {total_elim_changes}")
    print(f"History File:           {history_path}")
    if depth_results:
        from battlesnake_harness.depth_test import format_depth_markdown_table
        print()
        print("Depth Benchmark Scorecard (Stage 1 - Table for PR body):")
        print(format_depth_markdown_table(depth_results))
    print(sep)
    print()


def _run_single_mode_simulation(
    mode: str,
    mode_name: str,
    num_snakes: int,
    target_share: float,
    high_stop: float,
    low_stop: float,
    min_games: int,
    max_games: int,
    check_interval: int,
    dash_client: DashboardClient,
    desc: str,
    is_bug_fix: bool,
    keep_threshold: float,
    target: str,
    threads: int = THREADS,
    matrix_progress: Optional[List[dict]] = None,
    results_dir: Optional[Path] = None,
    base_seed: int = 42_000,
    resume_mode_state: Optional[Dict[str, Any]] = None,
    checkpoint_callback: Optional[Any] = None,
    pool: Optional[mp.pool.Pool] = None,
    suite_start_time: Optional[float] = None,
    pool_games: int = DEFAULT_POOL_GAMES,
) -> Dict[str, Any]:
    if not target:
        raise ValueError("Missing mandatory parameter: 'target'")
    if results_dir is None:
        results_dir = PROJECT_ROOT / "ab_results"
    results_dir.mkdir(parents=True, exist_ok=True)
    timestamp_str = datetime.now().strftime("%Y%m%d_%H%M%S")
    csv_path = results_dir / f"ab_test_{mode}_{timestamp_str}.csv"

    print(f"  --> Running {mode_name} ({num_snakes} snakes, up to {max_games} games)...")

    dash_client.init_test(
        strategy_baseline=STRATEGY_BASELINE,
        strategy_variant=STRATEGY_VARIANT,
        min_games=min_games,
        max_games=max_games,
        check_interval=check_interval,
        early_stop_high=high_stop,
        early_stop_low=low_stop,
        threads=threads,
        experiment_desc=desc,
        game_mode=mode,
        num_snakes=num_snakes,
        target_win_share=target_share,
        target=target,
        matrix_progress=matrix_progress,
        suite_start_time=suite_start_time,
        pool_enabled=target in ("PARITY", "IMPROVEMENT"),
        pool_games_per_mode=pool_games,
    )

    if resume_mode_state and resume_mode_state.get("mode") == mode and resume_mode_state.get("total_played", 0) > 0:
        total_played = resume_mode_state["total_played"]
        results = copy.deepcopy(resume_mode_state["results"])
        snakes_stats = copy.deepcopy(resume_mode_state["snakes_stats"])
        rows = list(resume_mode_state.get("rows", []))
        total_var_depth = float(resume_mode_state.get("total_var_depth", 0.0))
        total_base_depth = float(resume_mode_state.get("total_base_depth", 0.0))
        total_var_placement_pts = float(resume_mode_state.get("total_var_placement_pts", 0.0))
        if total_var_placement_pts == 0.0 and rows:
            total_var_placement_pts = sum(float(r.get("var_placement_pts", 0.0)) for r in rows if r.get("var_placement_pts") is not None)
        completed_games = {r["game"] for r in rows}
        if completed_games:
            remaining_games = [i for i in range(1, max_games + 1) if i not in completed_games]
        else:
            remaining_games = [i for i in range(total_played + 1, max_games + 1)]
        task_args = [(i, base_seed + i, mode) for i in remaining_games]
        var_w = snakes_stats.get(STRATEGY_VARIANT, {}).get("wins", 0)
        print(f"  [Resume] Resuming {mode_name} with {len(remaining_games)} games remaining ({total_played} prior games restored, {var_w} variant wins)...")
        if resume_mode_state.get("csv_path") and Path(resume_mode_state["csv_path"]).parent.exists():
            csv_path = Path(resume_mode_state["csv_path"])
    else:
        total_played = 0
        total_var_depth = 0.0
        total_base_depth = 0.0
        total_var_placement_pts = 0.0
        rows = []
        snakes_stats = {
            STRATEGY_VARIANT: {"wins": 0, "losses": 0, "draws": 0},
            STRATEGY_BASELINE: {"wins": 0, "losses": 0, "draws": 0},
        }
        results = {
            STRATEGY_BASELINE: {"wins": 0, "losses": 0, "draws": 0},
            STRATEGY_VARIANT: {"wins": 0, "losses": 0, "draws": 0},
        }
        task_args = [(i, base_seed + i, mode) for i in range(1, max_games + 1)]

    stop_type = "MAXIMUM_REACHED"
    stop_reason = f"Reached maximum configured game limit ({max_games} games)."
    verdict_sealed = False
    seal_interval = None
    var_d_avg = (total_var_depth / total_played) if total_played else 0.0
    base_d_avg = (total_base_depth / total_played) if total_played else 0.0
    t_start = time.perf_counter()

    local_pool = None
    if pool is None or getattr(pool, "_state", None) != mp.pool.RUN:
        local_pool = create_worker_pool(threads, _baseline_module_name, _variant_module_name)
        active_pool = local_pool
    else:
        active_pool = pool

    try:
        iterator = active_pool.imap_unordered(_worker_wrapper, task_args, chunksize=1)
        last_skip_check = time.time()
        try:
            while True:
                try:
                    res = iterator.next(timeout=0.25)
                except (TimeoutError, mp.TimeoutError):
                    if dash_client.check_skip():
                        stop_type = "USER_SKIPPED"
                        stop_reason = f"Mode '{mode_name}' skipped by user via dashboard."
                        print(f"\n[⏭️] Mode '{mode_name}' skipped by user via dashboard.\n")
                        active_pool.terminate()
                        break
                    continue
                except StopIteration:
                    break

                now = time.time()
                if (total_played % 5 == 0) or (now - last_skip_check > 0.1):
                    last_skip_check = now
                    if dash_client.check_skip():
                        stop_type = "USER_SKIPPED"
                        stop_reason = f"Mode '{mode_name}' skipped by user via dashboard."
                        print(f"\n[⏭️] Mode '{mode_name}' skipped by user via dashboard.\n")
                        active_pool.terminate()
                        break

                total_played += 1
                winner = res["winner"]
                turns = res["turns"]
                g_num = res["game"]
                dur_ms = res["duration_ms"]
                rows.append(res)

                draw_share = 0.25 if num_snakes == 4 else 0.5

                if winner == "DRAW":
                    tied_snakes = res.get("tied_snakes", [])
                    if not tied_snakes:
                        tied_snakes = list(snakes_stats.keys())
                    k = len(tied_snakes)
                    draw_units = num_snakes / k

                    if STRATEGY_VARIANT in tied_snakes:
                        results[STRATEGY_VARIANT]["draws"] += draw_units
                        snakes_stats[STRATEGY_VARIANT]["draws"] += draw_units
                    else:
                        results[STRATEGY_VARIANT]["losses"] += 1
                        snakes_stats[STRATEGY_VARIANT]["losses"] += 1

                    for s_id in snakes_stats:
                        if s_id != STRATEGY_VARIANT:
                            if s_id in tied_snakes:
                                snakes_stats[s_id]["draws"] += draw_units
                            else:
                                snakes_stats[s_id]["losses"] += 1

                    baseline_tied = [s for s in tied_snakes if s != STRATEGY_VARIANT]
                    if baseline_tied:
                        results[STRATEGY_BASELINE]["draws"] += draw_units * (len(baseline_tied) / (num_snakes - 1 if num_snakes > 1 else 1))
                    else:
                        results[STRATEGY_BASELINE]["losses"] += 1

                    winner_label = f"DRAW ({', '.join(tied_snakes)})" if len(tied_snakes) < num_snakes else "DRAW"
                elif winner == STRATEGY_VARIANT:
                    results[STRATEGY_VARIANT]["wins"] += 1
                    results[STRATEGY_BASELINE]["losses"] += 1
                    if winner in snakes_stats:
                        snakes_stats[winner]["wins"] += 1
                    for s_id in snakes_stats:
                        if s_id != winner:
                            snakes_stats[s_id]["losses"] += 1
                    winner_label = f"Winner: {STRATEGY_VARIANT}"
                else:
                    results[STRATEGY_BASELINE]["wins"] += 1
                    results[STRATEGY_VARIANT]["losses"] += 1
                    if winner in snakes_stats:
                        snakes_stats[winner]["wins"] += 1
                    elif STRATEGY_BASELINE in snakes_stats:
                        snakes_stats[STRATEGY_BASELINE]["wins"] += 1
                    for s_id in snakes_stats:
                        if s_id != winner and s_id != STRATEGY_BASELINE:
                            snakes_stats[s_id]["losses"] += 1
                    winner_label = f"Winner: {STRATEGY_BASELINE}"

                dash_client.update_game(
                    g_num,
                    res["seed"],
                    winner,
                    turns=turns,
                    cand_placement_pts=res.get("var_placement_pts"),
                )

                var_w = snakes_stats[STRATEGY_VARIANT]["wins"]
                var_d = snakes_stats[STRATEGY_VARIANT]["draws"]
                var_pts = var_w + draw_share * var_d
                var_win_share = (var_pts / total_played * 100.0) if total_played else target_share

                total_var_depth += res.get("var_avg_depth", 0.0)
                total_base_depth += res.get("base_avg_depth", 0.0)
                if res.get("var_placement_pts") is not None:
                    total_var_placement_pts += float(res["var_placement_pts"])
                var_d_avg = (total_var_depth / total_played) if total_played else 0.0
                base_d_avg = (total_base_depth / total_played) if total_played else 0.0
                cand_mean_pts = (total_var_placement_pts / total_played) if total_played else 0.0
                base_mean_pts = 2.0 - (cand_mean_pts / 3.0)

                if num_snakes == 4:
                    lead_vs_parity = var_win_share - 25.0
                    lead_str = f"{'+' if lead_vs_parity >= 0 else ''}{lead_vs_parity:.1f}% vs 25% Parity"
                    base_w = snakes_stats.get(STRATEGY_BASELINE, {}).get("wins", results[STRATEGY_BASELINE]["wins"])
                    base_d = snakes_stats.get(STRATEGY_BASELINE, {}).get("draws", results[STRATEGY_BASELINE]["draws"])
                    base_pts = base_w + (1.0 - draw_share) * base_d
                    base_win_share = (base_pts / total_played * 100.0) if total_played else 75.0
                    print(
                        f"    Game {total_played:>3}/{max_games} (Sim #{g_num:>3}) -> {winner_label:<20} "
                        f"({turns:>3} turns, {dur_ms:>5.0f}ms) | Var Share: {var_win_share:>5.1f}% ({lead_str}) [Var: {var_win_share:.1f}% vs Base Team: {base_win_share:.1f}%] | Pts: V {cand_mean_pts:.2f} vs B {base_mean_pts:.2f} | Depth: V {var_d_avg:.1f} vs B {base_d_avg:.1f}"
                    )
                else:
                    base_w = results[STRATEGY_BASELINE]["wins"]
                    base_d = results[STRATEGY_BASELINE]["draws"]
                    base_pts = base_w + draw_share * base_d
                    base_win_share = (base_pts / total_played * 100.0) if total_played else 50.0
                    print(
                        f"    Game {total_played:>3}/{max_games} (Sim #{g_num:>3}) -> {winner_label:<20} "
                        f"({turns:>3} turns, {dur_ms:>5.0f}ms) | Win Share: {var_win_share:>5.1f}% (Var: {var_win_share:.1f}% vs Base: {base_win_share:.1f}%) | Depth: V {var_d_avg:.1f} vs B {base_d_avg:.1f}"
                    )

                if checkpoint_callback and (total_played % 2 == 0 or total_played >= max_games):
                    checkpoint_callback(
                        mode=mode,
                        mode_name=mode_name,
                        total_played=total_played,
                        results=results,
                        snakes_stats=snakes_stats,
                        rows=rows,
                        total_var_depth=total_var_depth,
                        total_base_depth=total_base_depth,
                        total_var_placement_pts=total_var_placement_pts,
                        csv_path=str(csv_path),
                    )

                # Continuous verdict-sealing early stop check
                if ENABLE_VERDICT_SEAL and total_played >= 2 and total_played < max_games:
                    if num_snakes == 2:
                        var_w = snakes_stats[STRATEGY_VARIANT]["wins"]
                        var_d = snakes_stats[STRATEGY_VARIANT]["draws"]
                        is_sealed, sealed_decision, seal_reason, seal_bounds = check_verdict_seal(
                            num_snakes=2,
                            target=target,
                            total_played=total_played,
                            target_games=max_games,
                            wins=var_w,
                            draws=var_d,
                            keep_threshold=keep_threshold,
                        )
                    else:
                        pts_list = [r["var_placement_pts"] for r in rows if r.get("var_placement_pts") is not None]
                        is_sealed, sealed_decision, seal_reason, seal_bounds = check_verdict_seal(
                            num_snakes=4,
                            target=target,
                            total_played=total_played,
                            target_games=max_games,
                            cand_points=pts_list,
                        )

                    if is_sealed:
                        stop_type = f"SEALED_{sealed_decision}"
                        stop_reason = seal_reason
                        verdict_sealed = True
                        seal_interval = (round(seal_bounds[0], 2), round(seal_bounds[1], 2))
                        print(
                            f"\n      [Verdict Sealed @ Game {total_played}/{max_games}] Decision: {sealed_decision} | "
                            f"Final z interval: [{seal_bounds[0]:+.2f}, {seal_bounds[1]:+.2f}]\n"
                        )
                        active_pool.terminate()
                        break

                # Continuous dynamic statistical confidence check
                if total_played >= min_games:
                    if num_snakes == 2:
                        curr_high_stop, curr_low_stop = get_statistical_thresholds(total_played, num_snakes)
                        z_curr, se_curr = compute_z_score(var_win_share, total_played, num_snakes)

                        # Periodic checkpoint update (at min_games and every 25 games thereafter)
                        if total_played == min_games or total_played % 25 == 0:
                            print(
                                f"\n      [Confidence Check @ Game {total_played}] Var Share: {var_win_share:.1f}% "
                                f"(z={z_curr:+.2f}, SE={se_curr:.1f}%) | Early Stop Bounds: <{curr_low_stop:.1f}% or >{curr_high_stop:.1f}%\n"
                            )

                        if var_win_share > curr_high_stop:
                            stop_type = "EARLY_STOP_HIGH"
                            stop_reason = (
                                f"Variant win share ({var_win_share:.1f}%) exceeded statistical upper threshold "
                                f"({curr_high_stop:.1f}%, z={z_curr:+.2f} vs parity) at game {total_played}. Confident improvement."
                            )
                            pool.terminate()
                            break
                        elif var_win_share < curr_low_stop:
                            stop_type = "EARLY_STOP_LOW"
                            stop_reason = (
                                f"Variant win share ({var_win_share:.1f}%) fell below statistical lower threshold "
                                f"({curr_low_stop:.1f}%, z={z_curr:+.2f} vs parity) at game {total_played}. Confident regression."
                            )
                            pool.terminate()
                            break
                    else:
                        # 4-player modes: dynamic confidence check on placement points difference
                        pts_list = [r["var_placement_pts"] for r in rows if r.get("var_placement_pts") is not None]
                        if pts_list:
                            z_curr, se_curr, mean_d_curr = compute_points_z_score(pts_list)
                            curr_high_stop = Z_CRIT_EARLY * se_curr
                            curr_low_stop = -Z_CRIT_EARLY * se_curr

                            if total_played == min_games or total_played % 25 == 0:
                                print(
                                    f"\n      [Confidence Check @ Game {total_played}] Pts: V {cand_mean_pts:.2f} vs B {base_mean_pts:.2f} "
                                    f"(Δ={mean_d_curr:+.2f}, z={z_curr:+.2f}, SE={se_curr:.2f}) | Early Stop Bounds: Δ < {curr_low_stop:+.2f} or > {curr_high_stop:+.2f}\n"
                                )

                            if z_curr >= Z_CRIT_EARLY and mean_d_curr > 0:
                                stop_type = "EARLY_STOP_HIGH"
                                stop_reason = (
                                    f"Variant placement points ({cand_mean_pts:.2f} vs {base_mean_pts:.2f} baseline, diff {mean_d_curr:+.2f}) "
                                    f"exceeded statistical upper threshold (z={z_curr:+.2f} >= +{Z_CRIT_EARLY:.2f}) at game {total_played}. Confident improvement."
                                )
                                pool.terminate()
                                break
                            elif z_curr <= -Z_CRIT_EARLY and mean_d_curr < 0:
                                stop_type = "EARLY_STOP_LOW"
                                stop_reason = (
                                    f"Variant placement points ({cand_mean_pts:.2f} vs {base_mean_pts:.2f} baseline, diff {mean_d_curr:+.2f}) "
                                    f"fell below statistical lower threshold (z={z_curr:+.2f} <= -{Z_CRIT_EARLY:.2f}) at game {total_played}. Confident regression."
                                )
                                pool.terminate()
                                break
                        else:
                            curr_high_stop, curr_low_stop = get_statistical_thresholds(total_played, num_snakes)
                            z_curr, se_curr = compute_z_score(var_win_share, total_played, num_snakes)
                            if var_win_share > curr_high_stop:
                                stop_type = "EARLY_STOP_HIGH"
                                stop_reason = f"Early stop high at game {total_played}"
                                pool.terminate()
                                break
                            elif var_win_share < curr_low_stop:
                                stop_type = "EARLY_STOP_LOW"
                                stop_reason = f"Early stop low at game {total_played}"
                                pool.terminate()
                                break
        except KeyboardInterrupt:
            print("\n[!] Interrupted by user. Terminating worker pool...")
            if checkpoint_callback and total_played > 0:
                checkpoint_callback(
                    mode=mode,
                    mode_name=mode_name,
                    total_played=total_played,
                    results=results,
                    snakes_stats=snakes_stats,
                    rows=rows,
                    total_var_depth=total_var_depth,
                    total_base_depth=total_base_depth,
                    total_var_placement_pts=total_var_placement_pts,
                    csv_path=str(csv_path),
                )
            active_pool.terminate()
            active_pool.join()
            dash_client.set_finished(
                stop_type="MANUAL_ABORT",
                stop_reason="Simulation interrupted by user",
                recommendation="PENDING",
                csv_path="",
            )
            sys.exit(130)
    finally:
        if local_pool is not None:
            try:
                local_pool.close()
                local_pool.join()
            except Exception:
                pass

    duration_sec = time.perf_counter() - t_start

    # Export CSV results
    rows.sort(key=lambda r: r["game"])
    with open(csv_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=["game", "seed", "winner", "turns", "duration_ms", "var_placement_pts"], extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)

    if total_played == 0 and stop_type != "USER_SKIPPED":
        raise RuntimeError(f"FATAL: Simulation failed for mode '{mode_name}': 0 games were played! Simulation aborted.")

    draw_share = 0.25 if num_snakes == 4 else 0.5
    var_w = snakes_stats[STRATEGY_VARIANT]["wins"]
    var_d = snakes_stats[STRATEGY_VARIANT]["draws"]
    var_pts = var_w + draw_share * var_d
    var_win_share = (var_pts / total_played * 100.0) if total_played else target_share

    if num_snakes == 4:
        pts_list = [r["var_placement_pts"] for r in rows if r.get("var_placement_pts") is not None]
        if pts_list:
            z_final, se_final, delta_pts_final = compute_points_z_score(pts_list)
            cand_mean_pts_final = round(total_var_placement_pts / total_played, 2) if total_played > 0 else 0.0
            base_mean_pts_final = round(2.0 - (cand_mean_pts_final / 3.0), 2)
        else:
            z_final, se_final = compute_z_score(var_win_share, total_played, num_snakes)
            cand_mean_pts_final = None
            base_mean_pts_final = None
            delta_pts_final = None
    else:
        z_final, se_final = compute_z_score(var_win_share, total_played, num_snakes)
        cand_mean_pts_final = None
        base_mean_pts_final = None
        delta_pts_final = None

    # 3-Outcome Decision Classification:
    # 1. KEEP: Confident improvement (Early stop high OR points diff with z >= 1.645 vs parity in 4p / win share in 1v1)
    # 2. REVERT: Confident regression (Early stop low OR statistically significantly below parity z <= -1.645)
    # 3. PARITY: Confident no regression (Played to max games within the 95% parity confidence band)
    if stop_type == "USER_SKIPPED":
        passed = False
        decision = "SKIPPED"
    elif stop_type == "EARLY_STOP_HIGH":
        passed = True
        decision = "KEEP"
    elif stop_type == "EARLY_STOP_LOW":
        passed = False
        decision = "REVERT"
    elif stop_type.startswith("SEALED_"):
        decision = stop_type[len("SEALED_"):]
        passed = (decision != "REVERT")
    else:
        # Reached MAX_GAMES (all 200 games played without triggering early cutoff)
        decision, passed, stop_reason = classify_max_games_outcome(
            var_win_share=var_win_share,
            z_final=z_final,
            keep_threshold=keep_threshold,
            num_snakes=num_snakes,
            max_opp_win_share=0.0,
            se=se_final,
            cand_mean_pts=cand_mean_pts_final,
            base_mean_pts=base_mean_pts_final,
            delta_pts=delta_pts_final,
        )

    mode_var_book_hits = sum(r.get("var_book_hits", 0) for r in rows)
    mode_var_moves = sum(r.get("var_total_moves", 0) for r in rows)
    if mode_var_moves > 0:
        hit_pct = (mode_var_book_hits / mode_var_moves) * 100.0
        print(f"  [Book Telemetry - {mode_name}] Candidate Book Hits: {mode_var_book_hits}/{mode_var_moves} ({hit_pct:.1f}%)", flush=True)

    mode_var_elim_changes = sum(r.get("var_elim_decision_changes", 0) for r in rows)
    if mode_var_elim_changes > 0:
        print(f"  [Elim Placement Decisions - {mode_name}] Root decision changes: {mode_var_elim_changes}", flush=True)

    return {
        "mode": mode,
        "name": mode_name,
        "num_snakes": num_snakes,
        "target_share": target_share,
        "total_played": total_played,
        "var_win_share": round(var_win_share, 1),
        "var_avg_depth": round(var_d_avg, 2),
        "base_avg_depth": round(base_d_avg, 2),
        "z_score": round(z_final, 2),
        "se_pct": round(se_final, 2),
        "results": results,
        "snakes_stats": snakes_stats,
        "stop_type": stop_type,
        "stop_reason": stop_reason,
        "passed": passed,
        "decision": decision,
        "duration_sec": duration_sec,
        "csv_path": str(csv_path),
        "rows": rows,
        "cand_mean_pts": cand_mean_pts_final,
        "base_mean_pts": base_mean_pts_final,
        "delta_pts": round(delta_pts_final, 2) if delta_pts_final is not None else None,
        "total_elim_decision_changes": mode_var_elim_changes,
        "verdict_sealed": verdict_sealed,
        "seal_interval": list(seal_interval) if seal_interval else None,
    }


def parse_selected_modes(raw_modes: str) -> List[Dict[str, Any]]:
    """
    Parses user-specified modes string into a validated list of mode specs from MODES_MATRIX.

    Supported inputs:
      - 'all' or empty: all 4 ranked modes (Constrictor 4P, Royale 4P, Duel 1v1, Standard 4P)
      - 'multi': all 3 multiplayer modes (Constrictor 4P, Royale 4P, Standard 4P)
      - Comma-separated or space-separated mode names: e.g. 'constrictor', 'royale', 'standard,royale', 'duel,standard'
      - Aliases: 'ffa' -> 'standard', 'wrapped' -> 'standard', '1v1' -> 'duel', '4p' -> 'standard'

    CAUTION & WARNING:
      Running an isolated subset of modes (e.g. '--modes royale') saves substantial execution
      time during mode-specific hypothesis exploration. However, running isolated mode tests
      risks introducing undetected regressions in omitted modes. The snakecheck pre-flight
      ALWAYS executes regardless of selected modes, but passing PRs into production/test
      must either run the full regression matrix ('--modes all') or explicitly justify
      why omitted modes are unaffected.
    """
    if not raw_modes or raw_modes.strip().lower() in ("all", "default"):
        return list(MODES_MATRIX)

    if raw_modes.strip().lower() == "multi":
        return [m for m in MODES_MATRIX if m["mode"] != "duel"]

    tokens = [t.strip().lower() for t in re.split(r"[\s,]+", raw_modes) if t.strip()]
    alias_map = {
        "ffa": "standard",
        "wrapped": "standard",
        "1v1": "duel",
        "4p": "standard",
    }

    seen = set()
    for token in tokens:
        canon = alias_map.get(token, token)
        matching = next((m for m in MODES_MATRIX if m["mode"] == canon), None)
        if matching is None:
            valid_names = ", ".join([m["mode"] for m in MODES_MATRIX] + list(alias_map.keys()) + ["all", "multi"])
            sys.exit(f"[!] Error: Unknown game mode '{token}'. Valid options: {valid_names}")
        seen.add(canon)

    # Always preserve canonical MODES_MATRIX order (fastest to slowest: Constrictor -> Royale -> Duel -> Standard)
    # to minimize execution time on early rejections
    selected_modes = [m for m in MODES_MATRIX if m["mode"] in seen]
    if not selected_modes:
        return list(MODES_MATRIX)
    return selected_modes


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Automated Fast A/B Testing Harness for Battlesnake Strategies.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "--desc", "-d", "--description",
        type=str,
        default="Unspecified Experiment",
        help="Short description of the tested variant change",
    )
    parser.add_argument(
        "--modes", "--mode", "-m",
        dest="modes",
        type=str,
        default="all",
        help=(
            "Target game mode(s) to execute. Can be 'all', 'multi', a single mode, or a comma-separated "
            "list of 1-4 modes (e.g. '--modes royale' or '--modes standard,royale'). "
            "WARNING: Testing an isolated subset of modes risks introducing regressions in omitted modes."
        ),
    )
    parser.add_argument(
        "--baseline-module",
        type=str,
        default=DEFAULT_BASELINE_MODULE,
        help=f"Module name or file path for baseline snake strategy (default: {DEFAULT_BASELINE_MODULE})",
    )
    parser.add_argument(
        "--variant-module",
        type=str,
        default=DEFAULT_VARIANT_MODULE,
        help=f"Module name or file path for variant snake strategy (default: {DEFAULT_VARIANT_MODULE})",
    )
    parser.add_argument(
        "--dashboard-port",
        type=int,
        default=DASHBOARD_PORT,
        help=f"Port for the real-time web monitoring dashboard (default: {DASHBOARD_PORT})",
    )
    parser.add_argument(
        "--resume",
        action="store_true",
        help="Resume an interrupted A/B benchmark run from the last saved checkpoint in ab_results/",
    )
    parser.add_argument(
        "--target",
        type=str,
        required=True,
        choices=["EVAL_IMPROVEMENT", "DEPTH_IMPROVEMENT", "PARITY", "IMPROVEMENT", "BUG FIX", "HARNESS VERIFICATION"],
        help="Mandatory target outcome classification (EVAL_IMPROVEMENT, DEPTH_IMPROVEMENT, PARITY)",
    )
    return parser.parse_args()


# ── Main Engine Runner ───────────────────────────────────────────────────────

def run_ab_test_engine(
    desc: str = "Unspecified Experiment",
    modes: str = "all",
    baseline_module: Optional[str] = None,
    variant_module: Optional[str] = None,
    skip_smoke: bool = False,
    resume: bool = False,
    threads: int = THREADS,
    min_games: int = MIN_GAMES,
    max_games: int = MAX_GAMES,
    check_interval: int = CHECK_INTERVAL,
    port_base: int = PORT_BASELINE,
    port_var: int = PORT_VARIANT,
    dashboard_port: int = DASHBOARD_PORT,
    pool: Optional[str] = None,
    pool_games: int = DEFAULT_POOL_GAMES,
    target: Optional[str] = None,
) -> None:
    if not target:
        raise ValueError("Missing mandatory parameter: 'target'. Must specify --target (EVAL_IMPROVEMENT, DEPTH_IMPROVEMENT, PARITY).")
    target = target.strip().upper()
    if target == "IMPROVEMENT":
        target = "EVAL_IMPROVEMENT"

    # Clean any [TARGET: ...] tag from desc so it never appears in the title
    desc = re.sub(r"\s*\[TARGET:\s*[^\]]+\]", "", desc, flags=re.I).strip()

    if pool is not None:
        run_pool_benchmark(
            pool_config_path=pool,
            pool_games=pool_games,
            desc=desc,
            modes=modes,
            baseline_module=baseline_module,
            variant_module=variant_module,
            threads=threads,
            skip_smoke=skip_smoke,
            dashboard_port=dashboard_port,
            target=target,
        )
        return
    if baseline_module is None:
        baseline_module = DEFAULT_BASELINE_MODULE
    if variant_module is None:
        variant_module = DEFAULT_VARIANT_MODULE
    init_strategies(baseline_module, variant_module)
    cli_path = find_battlesnake_cli()
    python_bin = find_python_interpreter()

    is_bug_fix = any(k in desc.lower() for k in ("fix", "bug", "blunder", "issue", "patch", "repair"))

    active_matrix = parse_selected_modes(modes)
    is_partial_matrix = len(active_matrix) < len(MODES_MATRIX)
    mode_names = ", ".join([m["name"] for m in active_matrix])

    print("=" * 76)
    print("         BATTLESNAKE AUTOMATED MULTI-MODE A/B TESTING HARNESS")
    print("=" * 76)
    print(f"  Tested Change:    {desc}")
    print(f"  Baseline Snake:   {baseline_module}")
    print(f"  Variant Snake:    {variant_module}")
    print(f"  Evaluation:       {mode_names if is_partial_matrix else 'Full 4-Mode Ranked Regression Matrix'}")
    if is_partial_matrix:
        print(f"  [⚠️ WARNING]      Running ISOLATED mode test for {len(active_matrix)} mode(s): {mode_names}")
        print(f"                    Danger: Changes may introduce undetected regressions in omitted modes!")
    print(f"  Target Policy:    {'Bug Fix (>= 50% in 1v1, >= 25% in 4p)' if is_bug_fix else 'General Improvement (>= 51.5% in 1v1, >= 25.5% in 4p)'}")
    print(f"  Sample Budget:    {max_games} max games/mode (Min: {min_games}, Checkpoint: Every {check_interval})")
    print(f"  Workers:          {threads} parallel worker processes (In-Process Simulator)")
    print(f"  Dashboard:        http://localhost:{dashboard_port} (Browser Live View)")
    print("=" * 76 + "\n")

    dash_client = ensure_dashboard_running(port=dashboard_port)
    if not dash_client.is_running():
        sys.exit(f"[!] Fatal error: Failed to connect to dashboard at port {dashboard_port}. An A/B test cannot run without showing in the browser.")

    t_suite_start = time.time()

    if dash_client is not None:
        init_matrix_progress = [
            {
                "mode": m["mode"],
                "name": m["name"],
                "num_snakes": m["num_snakes"],
                "status": "PENDING",
                "win_share": 0.0,
                "games": 0,
                "max_games": max_games,
                "target_share": m["target_share"],
                "decision": "PENDING",
                "reason": "",
                "z_score": None,
            }
            for m in active_matrix
        ]
        dash_client.init_test(
            strategy_baseline=_baseline_module_name,
            strategy_variant=_variant_module_name,
            min_games=min_games,
            max_games=max_games,
            check_interval=check_interval,
            early_stop_high=EARLY_STOP_HIGH,
            early_stop_low=EARLY_STOP_LOW,
            threads=threads,
            experiment_desc=desc,
            game_mode=active_matrix[0]["mode"] if active_matrix else "standard",
            num_snakes=active_matrix[0]["num_snakes"] if active_matrix else 4,
            target_win_share=active_matrix[0]["target_share"] if active_matrix else 25.0,
            matrix_progress=init_matrix_progress,
            suite_start_time=t_suite_start,
            run_type="self",
            target=target,
            pool_enabled=target in ("PARITY", "IMPROVEMENT"),
            pool_games_per_mode=pool_games,
        )

    # ── Pre-flight: external snakecheck gate ──
    print("[1/3] Running snakecheck pre-flight on variant...")
    t_preflight_start = time.perf_counter()
    preflight_ok, preflight_msg = run_snakecheck_preflight(python_bin, port_var)
    preflight_dur = round(time.perf_counter() - t_preflight_start, 2)
    if not preflight_ok:
        print("\n[❌] SNAKECHECK PRE-FLIGHT FAILED FOR STRATEGY VARIANT!")
        stop_type = "TEST_FAILURE"
        stop_reason = f"snakecheck pre-flight failed: {preflight_msg}"
        recommendation = "TEST_FAILURE"
        results = {
            STRATEGY_BASELINE: {"wins": 0, "losses": 0, "draws": 0},
            STRATEGY_VARIANT: {"wins": 0, "losses": 0, "draws": 0},
        }
        history_path = save_run_history(
            STRATEGY_BASELINE, STRATEGY_VARIANT, 0, results,
            stop_type, stop_reason, recommendation, experiment_desc=desc,
        )
        if dash_client is not None:
            dash_client.set_finished(stop_type, stop_reason, recommendation, str(history_path), duration_sec=preflight_dur)
        print_summary(0, results, stop_type, stop_reason, history_path, experiment_desc=desc, recommendation=recommendation)
        return
    print("  [✓] Variant passed the snakecheck pre-flight.\n")

    # ── Pre-flight Binary Smoke Test (skippable via --skip-smoke) ──
    if not skip_smoke:
        main_py = PROJECT_ROOT / "main.py"
        if Path(cli_path).exists() and main_py.exists():
            print("  --> Running pre-flight binary smoke test with official Battlesnake CLI...")
            smoke_ok, smoke_err = run_binary_smoke_test(cli_path, python_bin, port_base, port_var)
            if not smoke_ok:
                if dash_client is not None:
                    dash_client.set_finished("TEST_FAILURE", f"CLI smoke test failed: {smoke_err}", "TEST_FAILURE", "")
                raise RuntimeError(f"Pre-flight binary smoke test FAILED: {smoke_err}")
            print("  [✓] Battlesnake CLI smoke test passed.\n")
        else:
            print("  [i] Pre-flight binary smoke test skipped (CLI binary or main.py not found).\n")
    else:
        print("  [i] Pre-flight binary smoke test skipped via --skip-smoke.\n")

    # ── Step 2: Simulation Execution ─────────────────────────────────────────
    results_dir = PROJECT_ROOT / "ab_results"
    results_dir.mkdir(parents=True, exist_ok=True)
    t_wall_start = time.perf_counter()
    if "t_suite_start" not in locals() or t_suite_start is None:
        t_suite_start = time.time()

    checkpoint_data: Dict[str, Any] = {
        "desc": desc,
        "modes": modes,
        "completed_modes": [],
        "current_mode_state": None,
    }

    if resume:
        loaded = load_checkpoint(results_dir)
        if loaded:
            print(f"  [Resume] Active checkpoint found for '{loaded.get('desc', 'Previous Run')}'. Resuming...")
            checkpoint_data = loaded
        else:
            print("  [Resume] No active checkpoint file found in ab_results/. Starting fresh run.")
    else:
        clear_checkpoint(results_dir)

    def _checkpoint_callback(
        mode: str,
        mode_name: str,
        total_played: int,
        results: dict,
        snakes_stats: dict,
        rows: list,
        total_var_depth: float,
        total_base_depth: float,
        total_var_placement_pts: float = 0.0,
        csv_path: str = "",
    ) -> None:
        checkpoint_data["current_mode_state"] = {
            "mode": mode,
            "mode_name": mode_name,
            "total_played": total_played,
            "results": copy.deepcopy(results),
            "snakes_stats": copy.deepcopy(snakes_stats),
            "rows": list(rows),
            "total_var_depth": total_var_depth,
            "total_base_depth": total_base_depth,
            "total_var_placement_pts": total_var_placement_pts,
            "csv_path": csv_path,
        }
        save_checkpoint(results_dir, checkpoint_data)

    matrix_title = f"Selected Modes Matrix ({mode_names})" if is_partial_matrix else "Full 4-Mode Ranked Regression Matrix Suite"

    # ── Step 1: Stage 1 Fixed-Position Depth Benchmark Suite (Unconditional) ──
    depth_results = checkpoint_data.get("depth_results")
    if depth_results:
        print("[1/3] Stage 1 Depth Benchmark Suite (Loaded from checkpoint)...")
        depth_ok = depth_results.get("overall", {}).get("passed", True)
    else:
        print("[1/3] Executing Stage 1 Fixed-Position Depth Benchmark Suite...")
        from battlesnake_harness.depth_test import run_depth_test, format_depth_markdown_table, DEFAULT_FIXTURES_DIR
        print(f"      Testing {len(active_matrix) * 3} standard position fixtures (5 interleaved repeats per side)...")
        depth_ok, depth_results = run_depth_test(
            baseline_strat=_baseline_module_name,
            variant_strat=_variant_module_name,
            repeats=5,
            fixtures_dir=DEFAULT_FIXTURES_DIR,
            modes=[m["mode"] for m in active_matrix],
            turns=[25, 50, 75],
            dashboard_port=dashboard_port,
            enable_dashboard=(dash_client is not None),
            dash_client=dash_client,
            is_stage=True,
            target=target,
        )
        if not depth_results:
            raise RuntimeError("CRITICAL: Depth benchmark suite failed to produce results.")
        checkpoint_data["depth_results"] = depth_results
        save_checkpoint(results_dir, checkpoint_data)
        print("\n  [✓] Depth benchmark table formatted for PR body:")
        print(format_depth_markdown_table(depth_results))
        print()

    if not depth_ok:
        flagged = depth_results.get("flagged_regressions") or []
        flagged_str = ", ".join(flagged) if flagged else "depth or throughput regression"
        print("\n[❌] CRITICAL: Stage 1 Fixed-Position Depth Benchmark FAILED!")
        print(f"     Flagged regressions: {flagged_str}")
        print(f"     Target '{target}' mandates zero throughput or depth regressions. Aborting before matrix self-play.\n")

        stop_type = "REVERT"
        stop_reason = f"Stage 1 Depth Benchmark failed ({flagged_str})"
        recommendation = "REVERT"
        results = {
            STRATEGY_BASELINE: {"wins": 0, "losses": 0, "draws": 0},
            STRATEGY_VARIANT: {"wins": 0, "losses": 0, "draws": 0},
        }
        history_path = save_run_history(
            STRATEGY_BASELINE, STRATEGY_VARIANT, 0, results,
            stop_type, stop_reason, recommendation, experiment_desc=desc,
            depth_results=depth_results,
        )
        if dash_client is not None:
            dash_client.set_finished(stop_type, stop_reason, recommendation, str(history_path), duration_sec=time.perf_counter() - t_wall_start)
        print_summary(0, results, stop_type, stop_reason, history_path, experiment_desc=desc, recommendation=recommendation)
        return

    # ── Stage 2: External Pool / Zoo Evaluation Gate (Fast Anti-Regression Filter) ──
    pool_data = checkpoint_data.get("pool_data")
    pool_stage_res = None

    if pool_data:
        print("[2/3] Stage 2 External Pool Gate (Loaded from checkpoint)...")
        pool_stage_res = {
            "success": True,
            "decision": "PARITY",
            "stop_type": "POOL_COMPLETE",
            "stop_reason": "Loaded from checkpoint",
            "pool_data": pool_data,
        }
    else:
        print("\n[2/3] Executing Stage 2 External Pool Evaluation Gate (Fast Anti-Regression Filter)...")
        pool_config_file = pool if pool is not None else DEFAULT_POOL_CONFIG_PATH
        try:
            pool_stage_res = run_pool_stage(
                pool_config_path=pool_config_file,
                active_matrix=active_matrix,
                pool_games=pool_games,
                threads=threads,
                desc=desc,
                target=target,
                baseline_module=_baseline_module_name,
                variant_module=_variant_module_name,
                dash_client=dash_client,
            )
        except Exception as e:
            fail_reason = f"External pool gate required for target '{target}', but pool failed to run: {e}"
            if dash_client is not None:
                dash_client.set_finished(
                    stop_type="FAILED",
                    stop_reason=fail_reason,
                    recommendation="FAILED",
                    csv_path="",
                    duration_sec=time.perf_counter() - t_wall_start,
                )
            print(f"\n[❌] FATAL ERROR: {fail_reason}\n", file=sys.stderr)
            raise RuntimeError(fail_reason) from e

        if not pool_stage_res.get("success", False):
            # Regression confirmed in pool gate. Fast abort without running self-play!
            pool_mode_stats = pool_stage_res.get("pool_data", [])
            overall_recommendation = "REVERT"
            overall_stop_type = pool_stage_res.get("stop_type", "POOL_FAILED")
            overall_stop_reason = pool_stage_res.get("stop_reason", "External pool gate confirmed regression.")
            total_wall_sec = time.perf_counter() - t_wall_start

            history_path = save_run_history(
                _baseline_module_name,
                _variant_module_name,
                sum(m["games"] for m in pool_mode_stats),
                {
                    _baseline_module_name: {"wins": 0, "losses": 0, "draws": 0},
                    _variant_module_name: {"wins": 0, "losses": 0, "draws": 0},
                },
                overall_stop_type,
                overall_stop_reason,
                overall_recommendation,
                experiment_desc=desc,
                matrix_results=None,
                game_mode=modes,
                depth_results=depth_results,
                pool_data=pool_mode_stats,
            )

            if dash_client is not None:
                dash_client.set_finished(
                    overall_stop_type,
                    overall_stop_reason,
                    overall_recommendation,
                    str(history_path),
                    duration_sec=total_wall_sec,
                    pool_modes=pool_mode_stats,
                    opponents=pool_stage_res.get("opponents", []),
                )
            pool_deltas = []
            for m in pool_mode_stats:
                if m.get("decision") in ("NOT_RUN", "NOT RUN"):
                    d = f"{m['mode']}: NOT_RUN"
                else:
                    d = f"{m['mode']}: {m['delta']:+.1f}% (z={m['z_score']:+.2f}"
                    if m.get("cand_mean_pts") is not None and m.get("base_mean_pts") is not None:
                        d += f", pts {m['cand_mean_pts']:.2f}/{m['base_mean_pts']:.2f}"
                    d += ")"
                pool_deltas.append(d)
            pool_delta_per_mode = ", ".join(pool_deltas)
            ledger_path = append_results_ledger(
                description=desc,
                self_play_delta="",
                pool_delta=pool_delta_per_mode,
                decision=overall_recommendation,
            )
            print(f"  Results Ledger:   Appended row to {ledger_path.resolve()}")
            print_matrix_summary(
                matrix_results=[],
                overall_recommendation=overall_recommendation,
                overall_stop_reason=overall_stop_reason,
                total_games=sum(m["games"] for m in pool_mode_stats),
                total_wall_sec=total_wall_sec,
                experiment_desc=desc,
                history_path=history_path,
                depth_results=depth_results,
            )
            clear_checkpoint(results_dir)
            return

        checkpoint_data["pool_data"] = pool_stage_res.get("pool_data")
        save_checkpoint(results_dir, checkpoint_data)
        print("  [✓] Stage 2 External Pool Gate passed (no regression vs zoo snakes).\n")

    # ── Stage 3: Self-Play Matrix (Proving Ground & Acceptor) ──
    stage_header = "[3/3]"
    print(f"{stage_header} Executing {matrix_title}...")
    matrix_progress = [
        {
            "mode": m["mode"],
            "name": m["name"],
            "num_snakes": m["num_snakes"],
            "status": "PENDING",
            "win_share": 0.0,
            "games": 0,
            "max_games": max_games,
            "target_share": m["target_share"],
            "decision": "PENDING",
            "reason": "",
            "z_score": None,
        }
        for m in active_matrix
    ]

    matrix_results = []
    total_games_all = 0
    agg_results = {
        STRATEGY_BASELINE: {"wins": 0, "losses": 0, "draws": 0},
        STRATEGY_VARIANT: {"wins": 0, "losses": 0, "draws": 0},
    }

    shared_pool = create_worker_pool(threads, _baseline_module_name, _variant_module_name)

    try:
        for idx, m_spec in enumerate(active_matrix):
            m_mode = m_spec["mode"]
            m_name = m_spec["name"]
            num_snakes = m_spec["num_snakes"]
            target_share = m_spec["target_share"]
            high_stop = m_spec["high_stop"]
            low_stop = m_spec["low_stop"]
            m_keep_thresh = (
                (THRESHOLD_BUG_FIX if is_bug_fix else THRESHOLD_IMPROVEMENT)
                if num_snakes == 2
                else (THRESHOLD_4P_BUG_FIX if is_bug_fix else THRESHOLD_4P_IMPROVEMENT)
            )

            completed_entry = next(
                (c for c in checkpoint_data.get("completed_modes", []) if c.get("mode") == m_mode),
                None,
            )

            if completed_entry:
                res = completed_entry
                print(
                    f"\n  --> [Resume] Skipping '{m_name}' (already completed in checkpoint: "
                    f"{res.get('total_played', 0)} games, Var Share: {res.get('var_win_share', 0.0):.1f}%, Decision: {res.get('decision', 'N/A')})"
                )
            else:
                matrix_progress[idx]["status"] = "RUNNING"
                dash_client.update_matrix(matrix_progress)

                resume_mode_state = None
                if (
                    checkpoint_data.get("current_mode_state")
                    and checkpoint_data["current_mode_state"].get("mode") == m_mode
                ):
                    resume_mode_state = checkpoint_data["current_mode_state"]

                if shared_pool is None or getattr(shared_pool, "_state", None) != mp.pool.RUN:
                    shared_pool = create_worker_pool(threads, _baseline_module_name, _variant_module_name)

                res = _run_single_mode_simulation(
                    mode=m_mode,
                    mode_name=m_name,
                    num_snakes=num_snakes,
                    target_share=target_share,
                    high_stop=high_stop,
                    low_stop=low_stop,
                    min_games=min_games,
                    max_games=max_games,
                    check_interval=check_interval,
                    threads=threads,
                    dash_client=dash_client,
                    desc=desc,
                    is_bug_fix=is_bug_fix,
                    keep_threshold=m_keep_thresh,
                    target=target,
                    matrix_progress=matrix_progress,
                    results_dir=results_dir,
                    base_seed=42_000 + idx * 10_000,
                    resume_mode_state=resume_mode_state,
                    checkpoint_callback=_checkpoint_callback,
                    pool=shared_pool,
                    suite_start_time=t_suite_start,
                    pool_games=pool_games,
                )

                # Record this mode as completed in checkpoint
                checkpoint_data["completed_modes"] = [
                    c for c in checkpoint_data.get("completed_modes", []) if c.get("mode") != m_mode
                ] + [res]
                checkpoint_data["current_mode_state"] = None
                save_checkpoint(results_dir, checkpoint_data)

            matrix_results.append(res)
            total_games_all += res["total_played"]
            from ab_dashboard import append_mode_timing
            append_mode_timing(
                mode=res["mode"],
                run_type="self",
                games=res["total_played"],
                elapsed_seconds=res["duration_sec"],
            )
            for k in ("wins", "losses", "draws"):
                agg_results[STRATEGY_BASELINE][k] += res["results"][STRATEGY_BASELINE][k]
                agg_results[STRATEGY_VARIANT][k] += res["results"][STRATEGY_VARIANT][k]

            if res["stop_type"] == "USER_SKIPPED":
                matrix_progress[idx]["status"] = "SKIPPED"
                matrix_progress[idx]["decision"] = "SKIPPED"
            elif res["decision"] == "KEEP":
                matrix_progress[idx]["status"] = "PASSED"
                matrix_progress[idx]["decision"] = "KEEP"
            elif res["decision"] == "PARITY":
                matrix_progress[idx]["status"] = "PARITY"
                matrix_progress[idx]["decision"] = "PARITY"
            else:
                matrix_progress[idx]["status"] = "FAILED"
                matrix_progress[idx]["decision"] = "REVERT"
            matrix_progress[idx]["win_share"] = res["var_win_share"]
            matrix_progress[idx]["games"] = res["total_played"]
            matrix_progress[idx]["reason"] = res["stop_reason"]
            matrix_progress[idx]["duration_sec"] = res["duration_sec"]
            matrix_progress[idx]["z_score"] = res.get("z_score")
            matrix_progress[idx]["cand_mean_pts"] = res.get("cand_mean_pts")
            matrix_progress[idx]["base_mean_pts"] = res.get("base_mean_pts")
            if res.get("verdict_sealed"):
                matrix_progress[idx]["verdict_sealed"] = True
                matrix_progress[idx]["seal_interval"] = res.get("seal_interval")
            dash_client.update_matrix(matrix_progress)

            # Early stoppage: ONLY halt remaining matrix modes if a regression is confirmed (REVERT)
            if res["decision"] == "REVERT" and res.get("stop_type") != "USER_SKIPPED":
                if m_spec["num_snakes"] == 4 and res.get("cand_mean_pts") is not None and res.get("base_mean_pts") is not None:
                    print(f"\n[🛑] EARLY STOPPAGE: Mode '{m_name}' confirmed regression ({res['cand_mean_pts']:.2f} vs {res['base_mean_pts']:.2f} baseline pts, diff {res.get('delta_pts', 0.0):+.2f}).")
                else:
                    print(f"\n[🛑] EARLY STOPPAGE: Mode '{m_name}' confirmed regression ({res['var_win_share']:.1f}% vs {target_share:.1f}% target).")
                print("     Halting remaining matrix modes early as regression is confirmed.\n")
                for rem_idx in range(idx + 1, len(active_matrix)):
                    matrix_progress[rem_idx]["status"] = "SKIPPED"
                    matrix_progress[rem_idx]["decision"] = "SKIPPED"
                    matrix_progress[rem_idx]["reason"] = f"Skipped: Prior mode '{m_name}' confirmed regression"
                dash_client.update_matrix(matrix_progress)
                break
    finally:
        if shared_pool is not None:
            try:
                shared_pool.close()
                shared_pool.join()
            except Exception:
                pass

    total_wall_sec = time.perf_counter() - t_wall_start
    revert_modes = [r for r in matrix_results if r["decision"] == "REVERT" and r.get("stop_type") != "USER_SKIPPED"]
    keep_modes = [r for r in matrix_results if r["decision"] == "KEEP"]
    parity_modes = [r for r in matrix_results if r["decision"] == "PARITY"]
    skipped_modes = [r for r in matrix_results if r.get("stop_type") == "USER_SKIPPED"]

    if revert_modes:
        overall_recommendation = "REVERT"
        overall_stop_type = "MATRIX_FAILED"
        if len(matrix_results) < len(active_matrix):
            rev = revert_modes[0]
            if rev.get("num_snakes") == 4 and rev.get("cand_mean_pts") is not None and rev.get("base_mean_pts") is not None:
                pts_stat = f"{rev['cand_mean_pts']:.2f} vs {rev['base_mean_pts']:.2f} baseline pts"
            else:
                pts_stat = f"{rev['var_win_share']:.1f}% vs {rev['target_share']:.1f}%"
            overall_stop_reason = (
                f"Mode '{rev['name']}' confirmed regression ({pts_stat}). "
                f"Early stoppage triggered ({len(active_matrix) - len(matrix_results)} remaining modes aborted)."
            )
        else:
            overall_stop_reason = f"{len(revert_modes)} of {len(active_matrix)} tested modes confirmed regression."
        if is_partial_matrix:
            overall_stop_reason += f" [Note: Isolated mode test on {mode_names}]"

        history_path = save_run_history(
            STRATEGY_BASELINE,
            STRATEGY_VARIANT,
            total_games_all,
            agg_results,
            overall_stop_type,
            overall_stop_reason,
            overall_recommendation,
            experiment_desc=desc,
            matrix_results=matrix_results,
            game_mode=modes,
            depth_results=depth_results,
        )

        dash_client.set_finished(overall_stop_type, overall_stop_reason, overall_recommendation, str(history_path), duration_sec=total_wall_sec)
        time.sleep(0.3)

        print_matrix_summary(
            matrix_results=matrix_results,
            overall_recommendation=overall_recommendation,
            overall_stop_reason=overall_stop_reason,
            total_games=total_games_all,
            total_wall_sec=total_wall_sec,
            experiment_desc=desc,
            history_path=history_path,
            depth_results=depth_results,
        )

        clear_checkpoint(results_dir)

        self_play_deltas = []
        for r in matrix_results:
            mode_delta = self_play_delta_pct(r["var_win_share"], r["target_share"], r.get("num_snakes", 2))
            d = f"{r['mode']}: {mode_delta:+.1f}%"
            if r.get("num_snakes") == 4 and r.get("cand_mean_pts") is not None and r.get("base_mean_pts") is not None:
                d += f" (pts {r['cand_mean_pts']:.2f}/{r['base_mean_pts']:.2f})"
            if r.get("verdict_sealed"):
                s_int = r.get("seal_interval", [0.0, 0.0])
                d += f" [sealed {r['decision']} @ {r['total_played']}g, z in [{s_int[0]:+.2f}, {s_int[1]:+.2f}]]"
            self_play_deltas.append(d)
        append_results_ledger(
            description=desc,
            self_play_delta=", ".join(self_play_deltas),
            pool_delta="",
            decision=overall_recommendation,
        )
        return

    elif skipped_modes and not keep_modes and not parity_modes:
        overall_recommendation = "INCOMPLETE"
        overall_stop_type = "MATRIX_PARTIAL"
        overall_stop_reason = "All tested modes skipped by user."
        if is_partial_matrix:
            overall_stop_reason += f" [Note: Isolated mode test on {mode_names}]"

        history_path = save_run_history(
            STRATEGY_BASELINE,
            STRATEGY_VARIANT,
            total_games_all,
            agg_results,
            overall_stop_type,
            overall_stop_reason,
            overall_recommendation,
            experiment_desc=desc,
            matrix_results=matrix_results,
            game_mode=modes,
            depth_results=depth_results,
        )
        dash_client.set_finished(overall_stop_type, overall_stop_reason, overall_recommendation, str(history_path), duration_sec=total_wall_sec)
        clear_checkpoint(results_dir)
        return

    # ── Stage 3 Self-Play Completion: Acceptance / Verdict Evaluation ──
    self_play_deltas = []
    for r in matrix_results:
        mode_delta = self_play_delta_pct(r["var_win_share"], r["target_share"], r.get("num_snakes", 2))
        d = f"{r['mode']}: {mode_delta:+.1f}%"
        if r.get("num_snakes") == 4 and r.get("cand_mean_pts") is not None and r.get("base_mean_pts") is not None:
            d += f" (pts {r['cand_mean_pts']:.2f}/{r['base_mean_pts']:.2f})"
        if r.get("verdict_sealed"):
            s_int = r.get("seal_interval", [0.0, 0.0])
            d += f" [sealed {r['decision']} @ {r['total_played']}g, z in [{s_int[0]:+.2f}, {s_int[1]:+.2f}]]"
        self_play_deltas.append(d)

    pool_mode_stats = (pool_stage_res.get("pool_data") if pool_stage_res else None) or checkpoint_data.get("pool_data") or []
    pool_deltas = []
    for m in pool_mode_stats:
        d = f"{m['mode']}: {m['delta']:+.1f}% (z={m['z_score']:+.2f}"
        if m.get("cand_mean_pts") is not None and m.get("base_mean_pts") is not None:
            d += f", pts {m['cand_mean_pts']:.2f}/{m['base_mean_pts']:.2f}"
        d += ")"
        pool_deltas.append(d)

    if target in ("EVAL_IMPROVEMENT", "IMPROVEMENT"):
        if keep_modes:
            overall_recommendation = "KEEP"
            overall_stop_type = "MATRIX_COMPLETE"
            overall_stop_reason = f"Passed all stages! Stage 2 Pool confirmed non-regression and Stage 3 Self-Play confirmed improvement in {len(keep_modes)} mode(s)."
        else:
            overall_recommendation = "REVERT"
            overall_stop_type = "MATRIX_PARITY_FAILED_TARGET"
            overall_stop_reason = f"Targeted {target} but variant achieved only parity across all modes in self-play (0 improved, {len(parity_modes)} at parity)."
    elif target == "DEPTH_IMPROVEMENT":
        overall_recommendation = "KEEP"
        overall_stop_type = "MATRIX_COMPLETE"
        overall_stop_reason = f"Passed all stages! Stage 1 Depth Benchmark confirmed search gains and Stage 3 Self-Play confirmed non-regression ({len(keep_modes)} improved, {len(parity_modes)} at parity)."
    else:  # PARITY, BUG FIX, HARNESS VERIFICATION
        overall_recommendation = "KEEP" if keep_modes else "PARITY"
        overall_stop_type = "MATRIX_COMPLETE"
        overall_stop_reason = f"Passed all stages! Non-regression confirmed across all {len(matrix_results)} tested modes in self-play."

    if is_partial_matrix:
        overall_stop_reason += f" [Note: Isolated mode test on {mode_names}]"

    history_path = save_run_history(
        STRATEGY_BASELINE,
        STRATEGY_VARIANT,
        total_games_all,
        agg_results,
        overall_stop_type,
        overall_stop_reason,
        overall_recommendation,
        experiment_desc=desc,
        matrix_results=matrix_results,
        game_mode=modes,
        depth_results=depth_results,
        pool_data=pool_mode_stats,
    )

    if dash_client is not None:
        dash_client.set_finished(
            overall_stop_type,
            overall_stop_reason,
            overall_recommendation,
            str(history_path),
            duration_sec=total_wall_sec,
            pool_modes=pool_mode_stats,
            opponents=pool_stage_res.get("opponents", []) if pool_stage_res else [],
        )
    time.sleep(0.3)

    print_matrix_summary(
        matrix_results=matrix_results,
        overall_recommendation=overall_recommendation,
        overall_stop_reason=overall_stop_reason,
        total_games=total_games_all,
        total_wall_sec=total_wall_sec,
        experiment_desc=desc,
        history_path=history_path,
        depth_results=depth_results,
    )

    clear_checkpoint(results_dir)

    append_results_ledger(
        description=desc,
        self_play_delta=", ".join(self_play_deltas),
        pool_delta=", ".join(pool_deltas),
        decision=overall_recommendation,
    )
    return


def execute_pool_evaluation_round(
    pool_snakes: List[Dict[str, str]],
    active_matrix: List[Dict[str, Any]],
    variant_module: str,
    baseline_module: str,
    pool_games: int,
    threads: int,
    seed_offset: int,
    dash_client: Optional[Any] = None,
    round_label: str = "Pool Gate",
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]]]:
    """
    Executes one round of paired games vs external pool snakes across all active modes using Common Random Numbers.
    Returns (all_mode_stats, all_games, overall_opp_list, unrun_modes).
    """
    all_mode_stats = []
    all_games = []
    unrun_modes: List[Dict[str, Any]] = []

    for idx, m_spec in enumerate(active_matrix):
        m_mode = m_spec["mode"]
        m_name = m_spec["name"]
        num_snakes = m_spec["num_snakes"]
        base_seed = seed_offset + idx * 10_000

        print(f"\n>>> Running {round_label} - Mode: {m_name} ({pool_games} paired games)...")
        print("-" * 80)

        tasks = []
        for g in range(1, pool_games + 1):
            seed = base_seed + g
            if num_snakes == 2:
                opponents = [pool_snakes[(g - 1) % len(pool_snakes)]]
            else:
                if len(pool_snakes) >= 3:
                    opponents = [pool_snakes[(g - 1 + i) % len(pool_snakes)] for i in range(3)]
                else:
                    opponents = [pool_snakes[i % len(pool_snakes)] for i in range(3)]
            tasks.append((g, seed, m_mode, opponents))

        mode_results = []
        t_mode_start = time.perf_counter()
        worker_count = min(threads, len(tasks))

        if worker_count > 1:
            with mp.Pool(
                worker_count,
                initializer=_pool_worker_init,
                initargs=(pool_snakes, variant_module, baseline_module),
            ) as p:
                for res in p.imap_unordered(_pool_worker_run, tasks, chunksize=1):
                    mode_results.append(res)
                    opp_str = ", ".join(res["opponents"])
                    cand_res = res["cand"]
                    base_res = res["base"]
                    c_outcome = "WIN" if cand_res["won"] else ("DRAW" if cand_res["score"] > 0 else "LOSS")
                    b_outcome = "WIN" if base_res["won"] else ("DRAW" if base_res["score"] > 0 else "LOSS")
                    d_str = f"{res['diff']:+.1f}" if res["diff"] != 0 else " 0.0"
                    print(
                        f"  [Game {len(mode_results):2d}/{pool_games}] vs {opp_str:<22s} | "
                        f"Cand: {c_outcome:<4s} ({cand_res['turns']:3d}t) | "
                        f"Base: {b_outcome:<4s} ({base_res['turns']:3d}t) | Δ: {d_str}"
                    )
                    if dash_client is not None:
                        completed_games = len(mode_results)
                        if round_label == "Fresh-Seed Replication":
                            completed_games += pool_games
                        dash_client.update_pool_game(
                            game_num=completed_games,
                            max_games=pool_games * 2 if round_label == "Fresh-Seed Replication" else pool_games,
                            mode=m_mode,
                            cand_score=cand_res["score"],
                            base_score=base_res["score"],
                            cand_won=bool(cand_res.get("won", False)),
                            base_won=bool(base_res.get("won", False)),
                            opponents=res["opponents"],
                            turns=max(cand_res.get("turns", 0), base_res.get("turns", 0)),
                            round_label=round_label,
                            cand_placement_pts=cand_res.get("placement_pts"),
                            base_placement_pts=base_res.get("placement_pts"),
                        )
        else:
            _pool_worker_init(pool_snakes, variant_module, baseline_module)
            for task in tasks:
                res = _pool_worker_run(task)
                mode_results.append(res)
                opp_str = ", ".join(res["opponents"])
                cand_res = res["cand"]
                base_res = res["base"]
                c_outcome = "WIN" if cand_res["won"] else ("DRAW" if cand_res["score"] > 0 else "LOSS")
                b_outcome = "WIN" if base_res["won"] else ("DRAW" if base_res["score"] > 0 else "LOSS")
                d_str = f"{res['diff']:+.1f}" if res["diff"] != 0 else " 0.0"
                print(
                    f"  [Game {len(mode_results):2d}/{pool_games}] vs {opp_str:<22s} | "
                    f"Cand: {c_outcome:<4s} ({cand_res['turns']:3d}t) | "
                    f"Base: {b_outcome:<4s} ({base_res['turns']:3d}t) | Δ: {d_str}"
                )
                if dash_client is not None:
                    completed_games = len(mode_results)
                    if round_label == "Fresh-Seed Replication":
                        completed_games += pool_games
                    dash_client.update_pool_game(
                        game_num=completed_games,
                        max_games=pool_games * 2 if round_label == "Fresh-Seed Replication" else pool_games,
                        mode=m_mode,
                        cand_score=cand_res["score"],
                        base_score=base_res["score"],
                        cand_won=bool(cand_res.get("won", False)),
                        base_won=bool(base_res.get("won", False)),
                        opponents=res["opponents"],
                        turns=max(cand_res.get("turns", 0), base_res.get("turns", 0)),
                        round_label=round_label,
                        cand_placement_pts=cand_res.get("placement_pts"),
                        base_placement_pts=base_res.get("placement_pts"),
                    )

        mode_results.sort(key=lambda r: r["game_num"])
        N = len(mode_results)
        if N == 0:
            raise RuntimeError(f"FATAL: Pool evaluation failed for mode '{m_name}': 0 games were completed! Simulation aborted.")
        if N < pool_games:
            raise RuntimeError(f"FATAL: Pool evaluation failed for mode '{m_name}': only {N}/{pool_games} games completed! Simulation aborted.")

        cand_total = sum(r["cand"]["score"] for r in mode_results)
        base_total = sum(r["base"]["score"] for r in mode_results)
        cand_win_share = (cand_total / N) * 100.0 if N > 0 else 0.0
        base_win_share = (base_total / N) * 100.0 if N > 0 else 0.0
        delta = cand_win_share - base_win_share

        if num_snakes == 4:
            cand_pts_list = [r["cand"]["placement_pts"] for r in mode_results if r["cand"].get("placement_pts") is not None]
            base_pts_list = [r["base"]["placement_pts"] for r in mode_results if r["base"].get("placement_pts") is not None]
            cand_mean_pts = round(sum(cand_pts_list) / len(cand_pts_list), 2) if cand_pts_list else None
            base_mean_pts = round(sum(base_pts_list) / len(base_pts_list), 2) if base_pts_list else None

            # 4-player gate: verdict judged on paired difference in placement points
            pts_diffs = [
                r["cand"]["placement_pts"] - r["base"]["placement_pts"]
                for r in mode_results
                if r["cand"].get("placement_pts") is not None and r["base"].get("placement_pts") is not None
            ]
            mean_d_pts = sum(pts_diffs) / len(pts_diffs) if pts_diffs else 0.0
            if len(pts_diffs) > 1:
                var_d_pts = sum((d - mean_d_pts) ** 2 for d in pts_diffs) / (len(pts_diffs) - 1)
                se_d = math.sqrt(var_d_pts / len(pts_diffs))
                if se_d < 1e-6 and abs(mean_d_pts) > 1e-6:
                    se_d = math.sqrt((20.0 / 9.0) / len(pts_diffs))
            else:
                var_d_pts = 0.0
                se_d = 0.0

            z_score = (mean_d_pts / se_d) if se_d > 1e-6 else 0.0
            delta_for_decision = mean_d_pts
        else:
            cand_mean_pts = None
            base_mean_pts = None

            # 1v1 mode (Duel): judged on win share difference
            diffs = [r["diff"] for r in mode_results]
            mean_d = sum(diffs) / N if N > 0 else 0.0
            if N > 1:
                var_d = sum((d - mean_d) ** 2 for d in diffs) / (N - 1)
                se_d = math.sqrt(var_d / N) * 100.0
            else:
                var_d = 0.0
                se_d = 0.0

            z_score = (delta / se_d) if se_d > 1e-6 else 0.0
            delta_for_decision = delta

        if z_score >= 1.645 and delta_for_decision > 0:
            decision = "KEEP"
            decision_desc = "Confident improvement (z >= +1.645)"
        elif z_score <= -1.645 and delta_for_decision < 0:
            decision = "REVERT"
            decision_desc = "Confident regression (z <= -1.645)"
        else:
            decision = "PARITY"
            decision_desc = "Parity (within confidence band)"

        t_mode_elapsed = time.perf_counter() - t_mode_start
        try:
            from ab_dashboard import append_mode_timing
            append_mode_timing(
                mode=m_mode,
                run_type="pool",
                games=N,
                elapsed_seconds=t_mode_elapsed,
            )
        except Exception:
            pass

        opp_stats: Dict[str, Dict[str, Any]] = {}
        for r in mode_results:
            for opp in r["opponents"]:
                if opp not in opp_stats:
                    opp_stats[opp] = {"games": 0, "cand_score": 0.0, "base_score": 0.0}
                opp_stats[opp]["games"] += 1
                opp_stats[opp]["cand_score"] += r["cand"]["score"]
                opp_stats[opp]["base_score"] += r["base"]["score"]

        mode_opp_list = [
            {
                "opponent": opp,
                "games": s["games"],
                "cand_win_pct": round((s["cand_score"] / s["games"]) * 100.0, 1) if s["games"] > 0 else 0.0,
                "base_win_pct": round((s["base_score"] / s["games"]) * 100.0, 1) if s["games"] > 0 else 0.0,
                "delta": round(((s["cand_score"] - s["base_score"]) / s["games"]) * 100.0, 1) if s["games"] > 0 else 0.0,
            }
            for opp, s in sorted(opp_stats.items())
        ]
        all_games.extend(mode_results)

        all_mode_stats.append({
            "mode": m_mode,
            "name": m_name,
            "games": N,
            "max_games": pool_games,
            "cand_games": N,
            "base_games": N,
            "cand_win_share": cand_win_share,
            "base_win_share": base_win_share,
            "delta": delta,
            "z_score": z_score,
            "decision": decision,
            "duration_sec": t_mode_elapsed,
            "cand_mean_pts": cand_mean_pts,
            "base_mean_pts": base_mean_pts,
        })

        if dash_client is not None:
            dash_client.update_pool_mode(
                mode=m_mode,
                cand_share=cand_win_share,
                base_share=base_win_share,
                delta=delta,
                z_score=z_score,
                decision=decision,
                games=N + (pool_games if round_label == "Fresh-Seed Replication" else 0),
                max_games=pool_games * 2 if round_label == "Fresh-Seed Replication" else pool_games,
                cand_games=N + (pool_games if round_label == "Fresh-Seed Replication" else 0),
                base_games=N + (pool_games if round_label == "Fresh-Seed Replication" else 0),
                duration_sec=t_mode_elapsed,
                opponents=mode_opp_list,
                round_label=round_label,
                cand_mean_pts=cand_mean_pts,
                base_mean_pts=base_mean_pts,
            )

        cand_book_hits = sum(r["cand"].get("book_hits", 0) for r in mode_results)
        cand_moves = sum(r["cand"].get("total_moves", 0) for r in mode_results)
        if cand_moves > 0:
            hit_pct = (cand_book_hits / cand_moves) * 100.0
            print(f"  [Book Telemetry - {round_label} - {m_name}] Candidate Book Hits: {cand_book_hits}/{cand_moves} ({hit_pct:.1f}%)", flush=True)

        if decision == "REVERT":
            unrun_modes = list(active_matrix[idx + 1:])
            print(f"\n[!] Pool Gate Fast-Abort: Mode '{m_name}' confirmed regression ({decision}, z={z_score:+.2f}, Δ={delta_for_decision:+.1f}%).")
            if unrun_modes:
                unrun_names = ", ".join(m["name"] for m in unrun_modes)
                print(f"    Halting {round_label} immediately. Modes not run: {unrun_names}")
            if dash_client is not None:
                for unm in unrun_modes:
                    dash_client.update_pool_mode(
                        mode=unm["mode"],
                        cand_share=0.0,
                        base_share=0.0,
                        delta=0.0,
                        z_score=0.0,
                        decision="NOT_RUN",
                        games=0,
                        max_games=pool_games * 2 if round_label == "Fresh-Seed Replication" else pool_games,
                        cand_games=0,
                        base_games=0,
                        duration_sec=0.0,
                        opponents=[],
                        round_label=round_label,
                        cand_mean_pts=None,
                        base_mean_pts=None,
                    )
            break

    all_opp_stats: Dict[str, Dict[str, Any]] = {}
    for r in all_games:
        for opp in r.get("opponents", []):
            if opp not in all_opp_stats:
                all_opp_stats[opp] = {"games": 0, "cand_score": 0.0, "base_score": 0.0}
            all_opp_stats[opp]["games"] += 1
            all_opp_stats[opp]["cand_score"] += r["cand"]["score"]
            all_opp_stats[opp]["base_score"] += r["base"]["score"]
    overall_opp_list = [
        {
            "opponent": opp,
            "games": s["games"],
            "cand_win_pct": round((s["cand_score"] / s["games"]) * 100.0, 1) if s["games"] > 0 else 0.0,
            "base_win_pct": round((s["base_score"] / s["games"]) * 100.0, 1) if s["games"] > 0 else 0.0,
            "delta": round(((s["cand_score"] - s["base_score"]) / s["games"]) * 100.0, 1) if s["games"] > 0 else 0.0,
        }
        for opp, s in sorted(all_opp_stats.items())
    ]

    return all_mode_stats, all_games, overall_opp_list, unrun_modes


def run_pool_stage(
    pool_config_path: str,
    active_matrix: List[Dict[str, Any]],
    pool_games: int,
    threads: int,
    desc: str,
    target: str,
    baseline_module: str,
    variant_module: str,
    dash_client: Optional[Any] = None,
) -> Dict[str, Any]:
    """
    Executes Stage 2: External Pool Gate (+ automatic replication if criterion is met).
    Validates pool config and snake zoo reachability, failing loudly if not ready.
    """
    pool_file = Path(pool_config_path)
    if not pool_file.is_file():
        raise RuntimeError(
            f"External pool config file '{pool_config_path}' not found. "
            f"Pool evaluation gate is strictly required for target '{target}'."
        )

    try:
        with open(pool_file, "r", encoding="utf-8") as f:
            pool_snakes = json.load(f)
    except Exception as e:
        raise RuntimeError(
            f"Failed to parse pool config '{pool_config_path}': {e}. "
            f"Pool evaluation gate is strictly required for target '{target}'."
        )

    if not isinstance(pool_snakes, list) or not pool_snakes:
        raise RuntimeError(
            f"Pool config '{pool_config_path}' must contain a non-empty list of snakes. "
            f"Pool evaluation gate is strictly required for target '{target}'."
        )

    for item in pool_snakes:
        if not isinstance(item, dict) or "slug" not in item or "url" not in item:
            raise RuntimeError(
                f"Invalid pool entry: {item}. Each entry must have 'slug' and 'url'. "
                f"Pool evaluation gate is strictly required for target '{target}'."
            )

    # Verify snake zoo reachability
    unreachable = []
    for item in pool_snakes:
        url = item.get("url", "")
        slug = item.get("slug", "")
        try:
            resp = requests.get(url, timeout=2.0)
            if resp.status_code >= 500:
                unreachable.append(f"{slug} ({url} returned HTTP {resp.status_code})")
        except Exception as e:
            unreachable.append(f"{slug} ({url} connection error: {e})")

    if unreachable:
        raise RuntimeError(
            f"Pool evaluation gate required for target '{target}', but snake zoo is unreachable: "
            + "; ".join(unreachable)
        )

    zoo_adapter.register_pool(pool_snakes)

    # 1. Primary Pool Evaluation
    if dash_client is not None:
        pool_progress = [
            {
                "mode": m["mode"],
                "name": m["name"],
                "num_snakes": m["num_snakes"],
                "status": "PENDING",
                "games": 0,
                "max_games": pool_games * 2,
                "decision": "PENDING",
            }
            for m in active_matrix
        ]
        first_mode = active_matrix[0] if active_matrix else {}
        dash_client.init_test(
            strategy_baseline=baseline_module,
            strategy_variant=variant_module,
            min_games=pool_games,
            max_games=pool_games * 2,
            check_interval=pool_games,
            early_stop_high=100.0,
            early_stop_low=0.0,
            threads=threads,
            experiment_desc=desc,
            game_mode=first_mode.get("mode", "standard"),
            num_snakes=first_mode.get("num_snakes", 4),
            target_win_share=first_mode.get("target_share", 25.0),
            matrix_progress=pool_progress,
            run_type="pool",
            target=target,
            pool_enabled=True,
            pool_games_per_mode=pool_games,
        )

    print("=" * 80)
    print("             STAGE 3: EXTERNAL POOL EVALUATION GATE")
    print("=" * 80)
    print(f"  Target:           {target} (Fast anti-regression filter)")
    print(f"  External Pool:    {len(pool_snakes)} snakes")
    print(f"  Sample Budget:    {pool_games} paired games per mode")
    print("=" * 80 + "\n")

    round1_stats, round1_games, round1_opps, unrun_modes = execute_pool_evaluation_round(
        pool_snakes=pool_snakes,
        active_matrix=active_matrix,
        variant_module=variant_module,
        baseline_module=baseline_module,
        pool_games=pool_games,
        threads=threads,
        seed_offset=42_000,
        dash_client=dash_client,
        round_label="Primary Pool Gate",
    )

    round1_reverts = [m for m in round1_stats if m["decision"] == "REVERT"]
    round1_keeps = [m for m in round1_stats if m["decision"] == "KEEP"]

    criterion_met = (len(round1_reverts) == 0)

    if not criterion_met:
        overall_decision = "REVERT"
        revert_mode = round1_reverts[0]
        unrun_names = [m["name"] if isinstance(m, dict) else str(m) for m in unrun_modes]
        if unrun_names:
            overall_reason = (
                f"Stage 2 External pool evaluation confirmed regression in {revert_mode['name']} "
                f"(z={revert_mode['z_score']:+.2f}, Δ={revert_mode['delta']:+.1f}%). "
                f"Modes not run: {', '.join(unrun_names)}."
            )
        else:
            overall_reason = (
                f"Stage 2 External pool evaluation confirmed regression in {revert_mode['name']} "
                f"(z={revert_mode['z_score']:+.2f}, Δ={revert_mode['delta']:+.1f}%)."
            )

        pool_mode_stats = list(round1_stats)
        for m_spec in unrun_modes:
            pool_mode_stats.append({
                "mode": m_spec["mode"],
                "name": m_spec["name"],
                "games": 0,
                "max_games": pool_games,
                "cand_games": 0,
                "base_games": 0,
                "cand_win_share": 0.0,
                "base_win_share": 0.0,
                "delta": 0.0,
                "z_score": 0.0,
                "decision": "NOT_RUN",
                "status": "NOT_RUN",
                "duration_sec": 0.0,
                "cand_mean_pts": None,
                "base_mean_pts": None,
            })

        return {
            "success": False,
            "decision": overall_decision,
            "stop_type": "POOL_FAILED",
            "stop_reason": overall_reason,
            "pool_data": pool_mode_stats,
            "all_games": round1_games,
            "opponents": round1_opps,
            "replicated": False,
            "modes_not_run": unrun_names,
        }

    overall_decision = "KEEP" if len(round1_keeps) > 0 else "PARITY"
    overall_reason = f"Passed Stage 2 External Pool Gate with zero regressions across {len(round1_stats)} mode(s)."

    return {
        "success": True,
        "decision": overall_decision,
        "stop_type": "POOL_COMPLETE",
        "stop_reason": overall_reason,
        "pool_data": round1_stats,
        "all_games": round1_games,
        "opponents": round1_opps,
        "replicated": False,
    }


def run_pool_benchmark(
    pool_config_path: str,
    pool_games: int = DEFAULT_POOL_GAMES,
    desc: str = "Unspecified Pool Experiment",
    modes: str = "all",
    baseline_module: Optional[str] = None,
    variant_module: Optional[str] = None,
    threads: int = THREADS,
    skip_smoke: bool = False,
    dashboard_port: int = DASHBOARD_PORT,
    target: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Evaluates candidate strategy vs pool and baseline strategy vs pool using the same seed stream.
    Reports win share per mode for both, the difference, and the paired z-score.
    Appends experiment results to battlesnake-harness/results_ledger.csv.
    """
    if not target:
        raise ValueError("Missing mandatory parameter: 'target'. Must specify --target (e.g. PARITY or IMPROVEMENT).")
    target = target.strip().upper()

    # Clean any [TARGET: ...] tag from desc so it never appears in the title
    desc = re.sub(r"\s*\[TARGET:\s*[^\]]+\]", "", desc, flags=re.I).strip()

    if baseline_module is None:
        baseline_module = DEFAULT_BASELINE_MODULE
    if variant_module is None:
        variant_module = DEFAULT_VARIANT_MODULE
    init_strategies(baseline_module, variant_module)

    pool_file = Path(pool_config_path)
    if not pool_file.is_file():
        raise FileNotFoundError(f"Pool config file '{pool_config_path}' not found.")
    with open(pool_file, "r", encoding="utf-8") as f:
        pool_snakes = json.load(f)

    if not isinstance(pool_snakes, list) or not pool_snakes:
        raise ValueError(f"Pool config '{pool_config_path}' must contain a non-empty list of {{slug, url}} objects.")

    for item in pool_snakes:
        if not isinstance(item, dict) or "slug" not in item or "url" not in item:
            raise ValueError(f"Each entry in pool config must have 'slug' and 'url' keys: {item}")

    zoo_adapter.register_pool(pool_snakes)

    active_matrix = parse_selected_modes(modes)
    is_partial_matrix = len(active_matrix) < len(MODES_MATRIX)
    mode_names = ", ".join([m["name"] for m in active_matrix])
    pool_slugs = [s.get("slug", "unknown") for s in pool_snakes]

    print("=" * 80)
    print("             BATTLESNAKE EXTERNAL POOL EVALUATION HARNESS")
    print("=" * 80)
    print(f"  Tested Change:    {desc}")
    print(f"  Candidate Snake:  {variant_module}")
    print(f"  Baseline Snake:   {baseline_module}")
    print(f"  External Pool:    {len(pool_snakes)} snakes ({', '.join(pool_slugs)})")
    print(f"  Evaluation Modes: {mode_names if is_partial_matrix else 'Full 4-Mode Matrix'}")
    if is_partial_matrix:
        print(f"  [⚠️ WARNING]      Running ISOLATED mode test for {len(active_matrix)} mode(s): {mode_names}")
    print(f"  Sample Budget:    {pool_games} paired games per mode (Common Random Numbers)")
    print(f"  Workers:          {threads} parallel worker processes")
    print("=" * 80 + "\n")

    dash_client = None
    if ensure_dashboard_running is not None:
        dash_client = ensure_dashboard_running(port=dashboard_port)

    # Step 1: external snakecheck pre-flight
    python_bin = find_python_interpreter()
    print("[1/2] Running snakecheck pre-flight on variant...")
    preflight_ok, preflight_msg = run_snakecheck_preflight(python_bin, PORT_VARIANT)
    if not preflight_ok:
        if dash_client is not None:
            dash_client.set_finished("TEST_FAILURE", f"snakecheck pre-flight failed: {preflight_msg}", "TEST_FAILURE")
        print("\n[❌] SNAKECHECK PRE-FLIGHT FAILED FOR STRATEGY VARIANT!")
        sys.exit(1)
    print("  [✓] Variant passed the snakecheck pre-flight.\n")

    print("[2/2] Executing External Pool Evaluation Suite...")
    t_suite_start = time.time()

    if dash_client is not None:
        dash_client.init_test(
            strategy_baseline=baseline_module,
            strategy_variant=variant_module,
            min_games=pool_games,
            max_games=pool_games,
            check_interval=pool_games,
            early_stop_high=100.0,
            early_stop_low=0.0,
            threads=threads,
            experiment_desc=desc,
            game_mode=active_matrix[0]["mode"] if active_matrix else "standard",
            num_snakes=active_matrix[0]["num_snakes"] if active_matrix else 2,
            target_win_share=50.0,
            matrix_progress=None,
            suite_start_time=t_suite_start,
            target=target,
        )

    pool_res = run_pool_stage(
        pool_config_path=pool_config_path,
        active_matrix=active_matrix,
        pool_games=pool_games,
        threads=threads,
        desc=desc,
        target=target,
        baseline_module=baseline_module,
        variant_module=variant_module,
        dash_client=dash_client,
    )

    all_mode_stats = pool_res["pool_data"]
    overall_decision = pool_res["decision"]
    overall_reason = pool_res["stop_reason"]
    overall_stop_type = pool_res["stop_type"]
    overall_opp_list = pool_res.get("opponents", [])
    total_wall_sec = time.time() - t_suite_start

    print("\n" + "=" * 80)
    print("                         POOL EVALUATION SUMMARY")
    print("=" * 80)
    print(f"  {'Mode':<18s} {'Games':>6s} {'Candidate':>10s} {'Baseline':>10s} {'Delta (Δ)':>10s} {'Points (C/B)':>13s} {'Paired z':>9s} {'Decision':>10s}")
    print("  " + "-" * 88)
    for m in all_mode_stats:
        if m.get("decision") in ("NOT_RUN", "NOT RUN"):
            print(f"  {m['name']:<18s} {'--':>6s} {'--':>10s} {'--':>10s} {'--':>10s} {'N/A':>13s} {'--':>9s} {'NOT_RUN':>10s}")
        else:
            pts_str = f"{m['cand_mean_pts']:.2f}/{m['base_mean_pts']:.2f}" if m.get("cand_mean_pts") is not None else "N/A"
            print(f"  {m['name']:<18s} {m['games']:6d} {m['cand_win_share']:9.1f}% {m['base_win_share']:9.1f}% {m['delta']:+9.1f}% {pts_str:>13s} {m['z_score']:+8.2f} {m['decision']:>10s}")
    print("=" * 80)
    print(f"  Overall Decision: {overall_decision}")
    print(f"  Reason:           {overall_reason}")
    print(f"  Total Wall Time:  {total_wall_sec:.1f}s")

    pool_deltas = []
    for m in all_mode_stats:
        if m.get("decision") in ("NOT_RUN", "NOT RUN"):
            d = f"{m['mode']}: NOT_RUN"
        else:
            d = f"{m['mode']}: {m['delta']:+.1f}% (z={m['z_score']:+.2f}"
            if m.get("cand_mean_pts") is not None and m.get("base_mean_pts") is not None:
                d += f", pts {m['cand_mean_pts']:.2f}/{m['base_mean_pts']:.2f}"
            d += ")"
        pool_deltas.append(d)
    pool_delta_per_mode = ", ".join(pool_deltas)
    ledger_path = append_results_ledger(
        description=desc,
        self_play_delta="",
        pool_delta=pool_delta_per_mode,
        decision=overall_decision,
    )
    print(f"  Results Ledger:   Appended row to {ledger_path.resolve()}")
    print("=" * 80 + "\n")

    history_path = save_run_history(
        strategy_baseline=baseline_module,
        strategy_variant=variant_module,
        total_games=sum(m["games"] for m in all_mode_stats),
        results={
            baseline_module: {"wins": 0, "losses": 0, "draws": 0},
            variant_module: {"wins": 0, "losses": 0, "draws": 0},
        },
        stop_type=overall_stop_type,
        stop_reason=overall_reason,
        recommendation=overall_decision,
        experiment_desc=desc,
        matrix_results=None,
        game_mode=modes,
        pool_data=all_mode_stats,
    )

    if dash_client is not None:
        dash_client.set_finished(
            stop_type=overall_stop_type,
            stop_reason=overall_reason,
            recommendation=overall_decision,
            csv_path=str(ledger_path.resolve()),
            duration_sec=total_wall_sec,
            pool_modes=all_mode_stats,
            opponents=overall_opp_list,
        )

    return {
        "all_mode_stats": all_mode_stats,
        "overall_decision": overall_decision,
        "total_wall_sec": total_wall_sec,
    }


def main():
    args = parse_args()
    run_ab_test_engine(
        desc=args.desc,
        modes=args.modes,
        baseline_module=args.baseline_module,
        variant_module=args.variant_module,
        resume=args.resume,
        dashboard_port=args.dashboard_port,
        target=args.target,
    )


if __name__ == "__main__":
    main()
