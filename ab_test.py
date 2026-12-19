#!/usr/bin/env python3
# battlesnake-harness: an A/B testing harness and simulation engine for Battlesnake AI strategies.
# Copyright (C) 2026 Davis Stanko (https://davisstanko.com)
# License: GPL-3.0-only (see LICENSE.md).
"""
ab_test.py — Single-stage 4-snake A/B harness (see README.md).

Every game: variant + baseline + 2 local pool snakes, all four seats randomized,
pool pairs balanced in shuffled cycles. Per-game statistic
d = placement points(variant) - placement points(baseline).
Decision: sequential moving-boundary test implemented in ab_decision.py.

Execution model:
  * Pool snakes are the existing local pool implementations (local snake-zoo
    containers configured in pool_snakes.json).
  * Local moves (variant and baseline) go onto a shared work queue consumed by
    fixed 8 worker processes; each move is computed with its full budget.
  * Up to 8 games run in flight: at turn open a game fires both pool requests
    and queues both local moves; the turn resolves when both local moves are
    done and both pool replies have arrived. Resolving a turn immediately opens
    that game's next turn.
  * Games end when snakes die. A game that reaches 2,000 turns aborts as a
    harness error and is reported (never scored as a tie). If both variant and
    baseline are eliminated, the game ends immediately and remaining pool snakes
    are scored as tied survivors.
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import importlib
import importlib.util
import json
import multiprocessing as mp
import os
import random
import sys
import threading
import time
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

HARNESS_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = HARNESS_DIR.parent if (HARNESS_DIR.parent / "strategies").exists() else HARNESS_DIR
for _p in (str(HARNESS_DIR), str(PROJECT_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import ab_decision as dec  # noqa: E402
from simulator import simulate_turn  # noqa: E402
from ab_dashboard import DashboardClient, ensure_dashboard_running  # noqa: E402

MODES: List[str] = list(dec.MODES)
MAX_GAMES: int = dec.MAX_GAMES
MIN_GAMES: int = dec.MIN_GAMES

W = H = 11
HARNESS_TURN_LIMIT = 2000
LOCAL_WAIT_S = 5.0
MOVE_TIMEOUT_MS = 500
MAX_CONCURRENT_GAMES = 8
LOCAL_WORKERS = 8  # fixed local worker-process count (not configurable, not os.cpu_count)

HEADERS = {"Content-Type": "application/json"}

DEFAULT_POOL_PATH = str(HARNESS_DIR / "pool_snakes.json")
# Lightweight local pool implementations (negligible move computation, <2 ms).
# Heavy pool snakes (devious-devin / hovering-hobbs / improbable-irene) take
# ~50-400 ms per move and are excluded so pool compute stays negligible.
LIGHTWEIGHT_POOL_SLUGS = ["bombastic-bob", "famished-frank",
                          "amphibious-arthur", "constant-carter"]

if (HARNESS_DIR.parent / "strategies").exists():
    DEFAULT_BASELINE_MODULE = "strategies.strategy_baseline"
    DEFAULT_VARIANT_MODULE = "strategies.strategy_variant"
else:
    DEFAULT_BASELINE_MODULE = "example_snakes.baseline"
    DEFAULT_VARIANT_MODULE = "example_snakes.variant"


class HarnessGameError(Exception):
    pass


# --------------------------------------------------------------------------- strategy loading
def load_strategy_module(module_or_path: str) -> Any:
    path_candidate = Path(module_or_path)
    if module_or_path.endswith(".py") or path_candidate.is_file():
        mod_name = path_candidate.stem
        spec = importlib.util.spec_from_file_location(mod_name, str(path_candidate.resolve()))
        if spec is None or spec.loader is None:
            raise ImportError(f"Could not load strategy file: {module_or_path}")
        mod = importlib.util.module_from_spec(spec)
        sys.modules[mod_name] = mod
        spec.loader.exec_module(mod)
    else:
        mod = importlib.import_module(module_or_path)
    if not hasattr(mod, "INFO") or not isinstance(getattr(mod, "INFO"), dict):
        setattr(mod, "INFO", {"apiversion": "1", "author": "Battlesnake",
                              "color": "#888888", "head": "default", "tail": "default"})
    if not hasattr(mod, "choose_move"):
        if hasattr(mod, "move"):
            orig_move = getattr(mod, "move")

            def wrapped_choose_move(game_state: Dict[str, Any], wrap: bool = False,
                                    constrictor: bool = False) -> str:
                res = orig_move(game_state)
                return res.get("move", "up") if isinstance(res, dict) else str(res)

            setattr(mod, "choose_move", wrapped_choose_move)
        else:
            raise AttributeError(
                f"Strategy module '{module_or_path}' must define choose_move(...) or move(...)"
            )
    return mod


_WORKER_MODS: Dict[str, Any] = {}


def _pool_init(variant_spec: str, baseline_spec: str) -> None:
    _WORKER_MODS["variant"] = load_strategy_module(variant_spec)
    _WORKER_MODS["baseline"] = load_strategy_module(baseline_spec)


def _warm_task() -> None:
    time.sleep(0.02)


def _pool_move(which: str, payload: Dict[str, Any], mode: str) -> Tuple[Optional[str], float]:
    mod = _WORKER_MODS.get(which)
    t0 = time.perf_counter()
    try:
        mv = mod.choose_move(payload, wrap=False, constrictor=(mode == "constrictor")) if mod else None
    except Exception:
        mv = None
    dt = time.perf_counter() - t0
    if mv not in ("up", "down", "left", "right"):
        mv = None
    return mv, dt


class LocalMovePool:
    """Shared local move work queue: fixed 8 worker processes pulling moves."""

    def __init__(self, variant_spec: str, baseline_spec: str):
        self.workers = LOCAL_WORKERS
        ctx = mp.get_context("spawn")
        self._ex = cf.ProcessPoolExecutor(
            max_workers=self.workers, mp_context=ctx,
            initializer=_pool_init, initargs=(variant_spec, baseline_spec))
        self._lock = threading.Lock()
        self._pending = 0
        self._measuring = False
        self._last_t = 0.0
        self.empty_queue_s = 0.0

    def warmup(self) -> None:
        futs = [self._ex.submit(_warm_task) for _ in range(self.workers * 2)]
        for f in futs:
            f.result()

    def submit(self, which: str, payload: Dict[str, Any], mode: str):
        with self._lock:
            if self._measuring and self._pending == 0:
                now = time.perf_counter()
                self.empty_queue_s += now - self._last_t
                self._last_t = now
            self._pending += 1
        fut = self._ex.submit(_pool_move, which, payload, mode)
        fut.add_done_callback(self._done)
        return fut

    def _done(self, _fut) -> None:
        with self._lock:
            self._pending -= 1
            if self._measuring and self._pending == 0:
                self._last_t = time.perf_counter()

    def start_measure(self) -> None:
        with self._lock:
            self._pending = 0
            self.empty_queue_s = 0.0
            self._measuring = True
            self._last_t = time.perf_counter()

    def stop_measure(self) -> float:
        with self._lock:
            if self._measuring and self._pending == 0:
                self.empty_queue_s += time.perf_counter() - self._last_t
            self._measuring = False
            return self.empty_queue_s

    def shutdown(self) -> None:
        self._ex.shutdown(wait=True)


def _xy(p: Any) -> Tuple[int, int]:
    if isinstance(p, dict):
        return (int(p["x"]), int(p["y"]))
    return (int(p[0]), int(p[1]))


def default_move(body: Any) -> str:
    if len(body) >= 2:
        h, n = _xy(body[0]), _xy(body[1])
        if h[0] == n[0] + 1:
            return "right"
        if h[0] == n[0] - 1:
            return "left"
        if h[1] == n[1] + 1:
            return "up"
        if h[1] == n[1] - 1:
            return "down"
    return "up"


# --------------------------------------------------------------------------- local pool snakes
class PoolSnake:
    """One local pool snake endpoint (snake-zoo container)."""

    def __init__(self, slug: str, name: str, url: str):
        self.slug = slug
        self.name = name or slug
        base = url.rstrip("/")
        self.move_url = base if base.endswith("/move") else base + "/move"

    def request_move(self, payload: Dict[str, Any]) -> Tuple[Optional[str], float]:
        req = urllib.request.Request(self.move_url, data=json.dumps(payload).encode(),
                                     headers=HEADERS)
        t0 = time.perf_counter()
        try:
            with urllib.request.urlopen(req) as resp:
                body = resp.read().decode("utf-8", "replace")
            dt = time.perf_counter() - t0
            try:
                mv = json.loads(body).get("move")
            except Exception:
                return None, dt
            if mv not in ("up", "down", "left", "right"):
                return None, dt
            return mv, dt
        except Exception:
            return None, time.perf_counter() - t0


def load_pool(path: Optional[str] = None) -> List[PoolSnake]:
    """Load the local pool snakes from pool_snakes.json; fail loudly if missing."""
    p = Path(path or DEFAULT_POOL_PATH)
    if not p.is_file():
        raise SystemExit(f"ERROR: local pool config not found: {p}")
    try:
        data = json.loads(p.read_text())
    except Exception as exc:
        raise SystemExit(f"ERROR: could not parse pool config {p}: {exc}")
    if not isinstance(data, list):
        raise SystemExit(f"ERROR: pool config {p} must be a JSON list of {{slug, url}}")
    by_slug = {e.get("slug"): e for e in data if isinstance(e, dict)}
    pool: List[PoolSnake] = []
    for slug in LIGHTWEIGHT_POOL_SLUGS:
        e = by_slug.get(slug)
        if not e or not e.get("url"):
            raise SystemExit(
                f"ERROR: local pool config {p} is missing lightweight pool snake '{slug}'")
        pool.append(PoolSnake(slug, e.get("name") or slug, e["url"]))
    if len(pool) < 2:
        raise SystemExit(f"ERROR: at least 2 local pool snakes are required (found {len(pool)})")
    return pool


# --------------------------------------------------------------------------- game state
def spawn_positions(game_num: int) -> List[Tuple[int, int]]:
    mn, md, mx = 1, (W - 1) // 2, W - 2
    corners = [(mn, mn), (mn, mx), (mx, mn), (mx, mx)]
    cardinals = [(mn, md), (md, mn), (md, mx), (mx, md)]
    return list(corners) if ((game_num - 1) // 4) % 2 == 0 else list(cardinals)


def ruleset(mode: str) -> Dict[str, Any]:
    settings: Dict[str, Any] = {
        "foodSpawnChance": 0 if mode == "constrictor" else 15,
        "minimumFood": 0 if mode == "constrictor" else 1,
        "hazardDamagePerTurn": 14 if mode == "royale" else 0,
        "squad": {
            "allowBodyCollisions": False, "sharedElimination": False,
            "sharedHealth": False, "sharedLength": False,
        },
    }
    if mode == "royale":
        settings["royale"] = {"shrinkEveryNTurns": 25}
    return {"name": mode, "version": "v1.2.3", "settings": settings}


def build_payload(mode: str, game_id: str, turn: int, snakes: List[Dict[str, Any]],
                  food: List[Dict[str, Any]], hazards: List[Dict[str, Any]],
                  you: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "game": {"id": game_id, "ruleset": ruleset(mode), "map": "standard",
                 "timeout": MOVE_TIMEOUT_MS, "source": "harness"},
        "turn": turn,
        "board": {"width": W, "height": H, "food": food, "hazards": hazards,
                  "snakes": [dict(s) for s in snakes]},
        "you": dict(you),
    }


def free_cells(snakes: List[Dict[str, Any]], food: List[Dict[str, Any]],
               hazards: List[Dict[str, Any]]) -> List[Tuple[int, int]]:
    occ = set()
    for s in snakes:
        for p in s["body"]:
            occ.add(_xy(p))
    for f in food:
        occ.add((f["x"], f["y"]))
    for hz in hazards:
        occ.add((hz["x"], hz["y"]))
    return [(x, y) for x in range(W) for y in range(H) if (x, y) not in occ]


@dataclass
class GameStats:
    turns: int = 0
    wall_s: float = 0.0
    local_s: float = 0.0
    pool_s: float = 0.0
    exposed_pool_s: float = 0.0
    overhead_s: float = 0.0
    d: float = 0.0
    points: Dict[str, float] = field(default_factory=dict)


def both_locals_dead(alive_snakes: List[Dict[str, Any]], role_of: Dict[str, str]) -> bool:
    roles = {role_of[s["id"]] for s in alive_snakes}
    return "variant" not in roles and "baseline" not in roles


def score_roles(role_of: Dict[str, str], death_turn: Dict[str, Optional[int]]) -> Dict[str, float]:
    ids = list(death_turn)
    dt_map = {i: (death_turn[i] if death_turn[i] is not None else 10 ** 9) for i in ids}
    order = sorted(ids, key=lambda i: -dt_map[i])
    ranks: Dict[str, int] = {}
    rank = 1
    k = 0
    while k < len(order):
        j = k
        while j + 1 < len(order) and dt_map[order[j + 1]] == dt_map[order[k]]:
            j += 1
        for m in range(k, j + 1):
            ranks[order[m]] = rank
        rank += j - k + 1
        k = j + 1
    pts = dec.placement_points([ranks[i] for i in ids])
    by_role: Dict[str, float] = {}
    for idx, sid in enumerate(ids):
        by_role[role_of[sid]] = pts[idx]
    return by_role


def simulate_game(mode: str, variant_spec: str, baseline_spec: str,
                  pool_a: PoolSnake, pool_b: PoolSnake, game_num: int, seed: int,
                  local_pool: Optional[LocalMovePool] = None) -> GameStats:
    rng = random.Random(seed)
    roles = [("variant", "variant"), ("baseline", "baseline"),
             ("pool", pool_a.slug), ("pool", pool_b.slug)]
    rng.shuffle(roles)
    spawns = spawn_positions(game_num)
    snakes: List[Dict[str, Any]] = []
    role_of: Dict[str, str] = {}
    pool_of: Dict[str, Optional[PoolSnake]] = {}
    for (role, name), pos in zip(roles, spawns):
        sid = f"{role}_{name}" if role != "pool" else f"pool_{name}"
        role_of[sid] = role
        pool_of[sid] = (pool_a if name == pool_a.slug else pool_b) if role == "pool" else None
        snakes.append({"id": sid, "name": name, "health": 100,
                       "body": [{"x": pos[0], "y": pos[1]}] * 3,
                       "head": {"x": pos[0], "y": pos[1]}, "length": 3})
    game_id = f"{mode}_{game_num}_{seed}"
    death_turn: Dict[str, Optional[int]] = {s["id"]: None for s in snakes}
    food: List[Dict[str, Any]] = []
    turn = 0
    stats = GameStats()
    local_s = 0.0
    pool_s = 0.0
    exposed_pool_s = 0.0
    overhead_s = 0.0
    t_game0 = time.perf_counter()
    own_pool = local_pool is None
    move_pool = local_pool if local_pool is not None else LocalMovePool(
        variant_spec, baseline_spec)
    pool_ex = cf.ThreadPoolExecutor(max_workers=2)
    try:
        while True:
            alive = list(snakes)
            if len(alive) <= 1:
                break
            if turn >= HARNESS_TURN_LIMIT:
                raise HarnessGameError(
                    f"game {game_id} reached {HARNESS_TURN_LIMIT} turns without ending")
            if mode == "royale":
                depth = min(turn // 25, (W + 1) // 2)
                hazards = [{"x": x, "y": y} for x in range(W) for y in range(H)
                           if depth > 0 and min(x, W - 1 - x, y, H - 1 - y) < depth]
            else:
                hazards = []
            if mode != "constrictor":
                if not food or rng.random() < 0.15:
                    fc = free_cells(alive, food, hazards)
                    if fc:
                        fx, fy = rng.choice(fc)
                        food.append({"x": fx, "y": fy})
            else:
                food = []

            payloads = {s["id"]: build_payload(mode, game_id, turn, alive, food, hazards, s)
                        for s in alive}
            local_ids = [s["id"] for s in alive if role_of[s["id"]] in ("variant", "baseline")]
            pool_ids = [s["id"] for s in alive if role_of[s["id"]] == "pool"]

            # turn open: fire both pool requests and queue both local moves
            t_open = time.perf_counter()
            pool_futs = {sid: pool_ex.submit(pool_of[sid].request_move, payloads[sid])
                         for sid in pool_ids}
            local_futs = {sid: move_pool.submit(role_of[sid], payloads[sid], mode)
                          for sid in local_ids}

            local_dts = []
            local_moves: Dict[str, Optional[str]] = {}
            for sid in local_ids:
                mv, dt = local_futs[sid].result()
                local_moves[sid] = mv
                local_dts.append(dt)
                local_s += dt
            t_local_done = time.perf_counter()

            moves: Dict[str, str] = {}
            for sid in local_ids:
                mv = local_moves.get(sid)
                if mv is None:
                    body = next(s["body"] for s in alive if s["id"] == sid)
                    mv = default_move(body)
                moves[sid] = mv
            for sid in pool_ids:
                mv, dt = pool_futs[sid].result()
                pool_s += dt
                if mv is None:
                    body = next(s["body"] for s in alive if s["id"] == sid)
                    mv = default_move(body)
                moves[sid] = mv
            t_resolved = time.perf_counter()
            exposed_pool_s += max(0.0, t_resolved - t_local_done)

            board = {"width": W, "height": H, "food": food, "hazards": hazards}
            nb, all_s = simulate_turn(
                board, alive, moves, wrap=False,
                constrictor=(mode == "constrictor"), hazard_damage=14,
                return_all_snakes=True, turn=turn)
            food = nb["food"]
            snakes = [s for s in all_s if not s["eliminated"]]
            for s in all_s:
                if s["eliminated"] and death_turn.get(s["id"]) is None:
                    death_turn[s["id"]] = turn
            turn_wall = time.perf_counter() - t_open
            overhead_s += max(0.0, turn_wall - (t_resolved - t_open))
            turn += 1
            if both_locals_dead(snakes, role_of):
                break
    finally:
        pool_ex.shutdown(wait=False)
        if own_pool:
            move_pool.shutdown()

    by_role = score_roles(role_of, death_turn)
    stats.turns = turn
    stats.wall_s = time.perf_counter() - t_game0
    stats.local_s = local_s
    stats.pool_s = pool_s
    stats.exposed_pool_s = exposed_pool_s
    stats.overhead_s = overhead_s
    stats.points = by_role
    stats.d = by_role["variant"] - by_role["baseline"]
    return stats


# --------------------------------------------------------------------------- scheduling
def _pairs(items: List[Any]) -> List[Tuple[Any, Any]]:
    return [(items[i], items[j]) for i in range(len(items)) for j in range(i + 1, len(items))]


class DashboardReporter:
    def __init__(self, desc: str, target: str, modes: List[str], max_games: int,
                 dashboard: Optional[DashboardClient]):
        self.dashboard = dashboard
        self.desc = desc
        self.target = target.upper()
        self.max_games = max_games
        self.start_time = time.time()
        self.order = list(modes)
        self.modes = {
            m: {"mode": m, "games": 0, "max_games": max_games, "status": "queued",
                "result": None, "reason": None, "wall_seconds": 0.0, "turns": 0,
                "started_at": None, "sum_d": 0.0, "mean_d": 0.0, "sd_d": 0.0, "z": None}
            for m in modes
        }
        self._var_sum = {m: 0.0 for m in modes}
        self._base_sum = {m: 0.0 for m in modes}
        self.verdict = None
        self.running = True
        self._post()

    def _snapshot(self) -> Dict[str, Any]:
        return {
            "desc": self.desc,
            "target": self.target,
            "verdict": self.verdict,
            "running": self.running,
            "active_pid": os.getpid(),
            "started_at": self.start_time,
            "elapsed_seconds": round(time.time() - self.start_time, 1),
            "max_games": self.max_games,
            "workers": LOCAL_WORKERS,
            "threads": LOCAL_WORKERS,
            "modes": [dict(self.modes[m]) for m in self.order],
        }

    def _post(self) -> None:
        if self.dashboard is not None:
            try:
                self.dashboard.update(self._snapshot())
            except Exception:
                pass

    def start_mode(self, mode: str) -> None:
        self.modes[mode]["status"] = "running"
        self.modes[mode]["started_at"] = time.time()
        self._post()

    def update_game(self, mode: str, monitor: Any, elapsed: float,
                    gs: Optional[GameStats] = None) -> None:
        m = self.modes[mode]
        if gs is not None and getattr(gs, "points", None):
            self._var_sum[mode] += float(gs.points.get("variant", 0.0))
            self._base_sum[mode] += float(gs.points.get("baseline", 0.0))
        n = monitor.n
        if n > 0:
            z, ssdev = dec.sample_z(n, monitor.s, monitor.ss)
            mean = monitor.s / n
            sd = (ssdev / (n - 1)) ** 0.5 if n > 1 else 0.0
            m.update(games=n, sum_d=round(monitor.s, 4), mean_d=round(mean, 4),
                     sd_d=round(sd, 4), z=round(z, 2), wall_seconds=round(elapsed, 2),
                     variant_points=round(self._var_sum[mode] / n, 2),
                     baseline_points=round(self._base_sum[mode] / n, 2))
        self._post()

    def finish_mode(self, mode: str, res: Dict[str, Any], mode_wall: float) -> None:
        m = self.modes[mode]
        m.update(status="done", result=res["result"], reason=res["reason"],
                 games=res["games"], wall_seconds=round(mode_wall, 2), turns=res["turns"],
                 sum_d=round(res["sum_d"], 4))
        if m["games"] > 0:
            # Sealed modes finish before the configured cap; show the decided game
            # count as the denominator (e.g. 375 / 375, not 375 / 400).
            m["max_games"] = m["games"]
            m["mean_d"] = round(res["sum_d"] / m["games"], 4)
        self._post()

    def finish_run(self, verdict: str) -> None:
        self.verdict = verdict
        self.running = False
        self._post()


def run_mode(mode: str, pool_snakes: List[PoolSnake], variant_spec: Any, baseline_spec: Any,
             target: str, saw_improvement: bool, max_games: int = MAX_GAMES,
             rng: Optional[random.Random] = None,
             local_pool: Optional[LocalMovePool] = None,
             progress_cb: Optional[Any] = None,
             is_last_mode: bool = False) -> Dict[str, Any]:
    rng = rng or random.Random()
    monitor = dec.ModeMonitor(target, saw_improvement=saw_improvement, max_games=max_games,
                              is_last_mode=is_last_mode)
    t_mode0 = time.perf_counter()
    inflight: Dict[Any, int] = {}
    results_buffer: Dict[int, Optional[GameStats]] = {}
    cycle_pairs: List[Tuple[PoolSnake, PoolSnake]] = []
    game_launched = 0
    next_eval = 1
    monitor_result: Optional[Tuple[str, str]] = None
    evaluated: List[GameStats] = []
    conc = MAX_CONCURRENT_GAMES

    def launch_one(ex: cf.ThreadPoolExecutor) -> bool:
        nonlocal game_launched
        if not cycle_pairs:
            pairs = _pairs(pool_snakes)
            rng.shuffle(pairs)
            cycle_pairs.extend(pairs)
        if not cycle_pairs:
            return False
        a, b = cycle_pairs.pop(0)
        game_launched += 1
        gnum = game_launched
        seed = rng.randint(1, 2 ** 31 - 1)
        if local_pool is None:
            fut = ex.submit(simulate_game, mode, variant_spec, baseline_spec, a, b, gnum, seed)
        else:
            fut = ex.submit(simulate_game, mode, variant_spec, baseline_spec, a, b, gnum, seed,
                            local_pool)
        inflight[fut] = gnum
        return True

    def finish(fut) -> None:
        gnum = inflight.pop(fut)
        try:
            results_buffer[gnum] = fut.result()
        except HarnessGameError as exc:
            print(f"[HARNESS ERROR] mode={mode} game={gnum}: {exc} — aborted, not scored",
                  flush=True)
            results_buffer[gnum] = None
        except Exception as exc:
            print(f"[WARN] harness game failure mode={mode} game={gnum} (not counted): {exc}",
                  flush=True)
            results_buffer[gnum] = None

    with cf.ThreadPoolExecutor(max_workers=conc) as ex:
        while monitor_result is None:
            while monitor_result is None and next_eval in results_buffer:
                gs = results_buffer.pop(next_eval)
                next_eval += 1
                if gs is None:
                    continue
                evaluated.append(gs)
                res = monitor.update(gs.d)
                if progress_cb is not None:
                    try:
                        progress_cb(mode, monitor, time.perf_counter() - t_mode0, gs)
                    except Exception:
                        pass
                if res is not None:
                    monitor_result = res
                    break
            if monitor_result is not None:
                break
            while len(inflight) < conc and game_launched < max_games:
                if not launch_one(ex):
                    break
            if not inflight:
                break
            done_futs, _ = cf.wait(list(inflight), return_when=cf.FIRST_COMPLETED)
            for fut in done_futs:
                finish(fut)
        for fut in list(inflight):
            finish(fut)

    if monitor_result is not None:
        result, reason = monitor_result
    else:
        result, reason = "PARITY", f"no crossing in {monitor.n} games"
    return {
        "mode": mode,
        "result": result,
        "reason": reason,
        "games": len(evaluated),
        "monitor_n": monitor.n,
        "sum_d": sum(g.d for g in evaluated),
        "turns": sum(g.turns for g in evaluated),
        "wall_s": sum(g.wall_s for g in evaluated),
        "local_s": sum(g.local_s for g in evaluated),
        "pool_s": sum(g.pool_s for g in evaluated),
        "exposed_pool_s": sum(g.exposed_pool_s for g in evaluated),
        "evaluated": evaluated,
    }


def run_ab_test(target: str, modes: List[str], pool_snakes: List[PoolSnake],
                variant_spec: Any, baseline_spec: Any, max_games: int = MAX_GAMES,
                seed: int = 1, dashboard: Optional[DashboardClient] = None,
                desc: str = "") -> Dict[str, Any]:
    target = target.upper()
    saw = False
    mode_results: List[Dict[str, Any]] = []
    verdict = None
    reporter = DashboardReporter(desc, target, modes, max_games, dashboard)
    pool = LocalMovePool(variant_spec, baseline_spec)
    pool.warmup()
    try:
        for mode_idx, mode in enumerate(modes):
            reporter.start_mode(mode)
            t_mode0 = time.perf_counter()

            def cb(_mode: str, monitor: Any, elapsed: float, gs: Any = None) -> None:
                reporter.update_game(_mode, monitor, elapsed, gs)

            res = run_mode(mode, pool_snakes, variant_spec, baseline_spec,
                           target, saw, max_games=max_games, rng=random.Random(seed),
                           local_pool=pool, progress_cb=cb,
                           is_last_mode=(mode_idx == len(modes) - 1))
            mode_wall = time.perf_counter() - t_mode0
            mode_results.append(res)
            print(f"[{mode}] {res['result']} — {res['reason']} "
                  f"(games={res['games']}, sum_d={res['sum_d']:+.1f})", flush=True)
            reporter.finish_mode(mode, res, mode_wall)
            if res["result"] == "REVERT":
                verdict = "REVERT"
                break
            if res["result"] == "KEEP":
                saw = True
    finally:
        pool.shutdown()
    if verdict is None:
        verdict = "KEEP" if (target == "IMPROVEMENT" and saw) else "PARITY"
    reporter.finish_run(verdict)
    return {"verdict": verdict, "target": target, "modes": mode_results}


def benchmark(modes: List[str], pool_snakes: List[PoolSnake], baseline_spec: Any,
              games_per_mode: int, seed: int = 1) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    pool = LocalMovePool(baseline_spec, baseline_spec)
    pool.warmup()
    try:
        for mode in modes:
            effective = MAX_CONCURRENT_GAMES
            pool.start_measure()
            t0 = time.perf_counter()
            res = run_benchmark_mode(mode, pool_snakes, baseline_spec, games_per_mode, seed,
                                     effective, local_pool=pool)
            wall = time.perf_counter() - t0
            empty_s = pool.stop_measure()
            gpm = res["games"] / (wall / 60.0) if wall > 0 else 0.0
            workers = pool.workers
            capacity = workers * wall
            busy = res["local_s"]
            util = busy / capacity if capacity > 0 else 0.0
            empty_idle_core = workers * empty_s
            partial_idle_core = max(0.0, capacity - busy - empty_idle_core)
            turns = res["turns"]
            pool_compute = res["pool_s"]
            pool_share_local = (pool_compute / busy) if busy > 0 else 0.0
            pool_share_wall = (pool_compute / wall) if wall > 0 else 0.0
            failure = util < 0.90
            reason = None
            if failure:
                idle_core = max(0.0, capacity - busy)
                reason = (f"core_utilization {util:.1%} < 90%; idle_core_s={idle_core:.1f} "
                          f"(empty_queue={empty_idle_core:.1f}s [no local moves queued], "
                          f"partial_queue={partial_idle_core:.1f}s)")
            out[mode] = {
                "games": res["games"],
                "harness_errors": res["harness_errors"],
                "wall_s": round(wall, 2),
                "games_per_min": round(gpm, 2),
                "turns": turns,
                "avg_turns_per_game": round(turns / max(1, res["games"]), 1),
                "concurrent_games": effective,
                "workers": workers,
                "busy_core_s": round(busy, 2),
                "capacity_core_s": round(capacity, 2),
                "core_utilization": round(util, 3),
                "empty_queue_wall_s": round(empty_s, 2),
                "empty_queue_idle_core_s": round(empty_idle_core, 2),
                "partial_idle_core_s": round(partial_idle_core, 2),
                "pool_compute_s": round(pool_compute, 3),
                "pool_compute_share_of_local": round(pool_share_local, 5),
                "pool_compute_share_of_wall": round(pool_share_wall, 5),
                "exposed_pool_wait_s": round(res["exposed_pool_s"], 3),
                "exposed_pool_wait_per_turn_ms": round(
                    1000.0 * res["exposed_pool_s"] / max(1, turns), 2),
                "scheduler_failure": failure,
                "scheduler_failure_reason": reason,
                "est_300_games_min": round(300.0 / gpm, 1) if gpm else None,
                "est_400_games_min": round(400.0 / gpm, 1) if gpm else None,
                "est_800_games_min": round(800.0 / gpm, 1) if gpm else None,
            }
    finally:
        pool.shutdown()
    return out


def run_benchmark_mode(mode: str, pool_snakes: List[PoolSnake], baseline_spec: Any,
                       games: int, seed: int, concurrency: int,
                       local_pool: Optional[LocalMovePool] = None) -> Dict[str, Any]:
    rng = random.Random(seed)
    concurrency = max(1, concurrency)
    stats: List[GameStats] = []
    harness_errors = 0
    inflight: Dict[Any, int] = {}
    cycle: List[Tuple[PoolSnake, PoolSnake]] = []
    launched = 0
    game_num = 0

    def launch_one(ex: cf.ThreadPoolExecutor) -> bool:
        nonlocal launched, game_num
        if launched >= games:
            return False
        if not cycle:
            pairs = _pairs(pool_snakes)
            rng.shuffle(pairs)
            cycle.extend(pairs)
        if not cycle:
            return False
        a, b = cycle.pop(0)
        launched += 1
        game_num += 1
        fut = ex.submit(simulate_game, mode, baseline_spec, baseline_spec, a, b,
                        game_num, rng.randint(1, 2 ** 31 - 1), local_pool)
        inflight[fut] = game_num
        return True

    with cf.ThreadPoolExecutor(max_workers=concurrency) as ex:
        while launched < games or inflight:
            while len(inflight) < concurrency and launched < games:
                if not launch_one(ex):
                    break
            if not inflight:
                break
            done_futs, _ = cf.wait(list(inflight), return_when=cf.FIRST_COMPLETED)
            for fut in done_futs:
                inflight.pop(fut)
                try:
                    stats.append(fut.result())
                except HarnessGameError as exc:
                    harness_errors += 1
                    print(f"[HARNESS ERROR] mode={mode}: {exc} — aborted, not scored", flush=True)
                except Exception as exc:
                    harness_errors += 1
                    print(f"[WARN] benchmark game failure mode={mode}: {exc}", flush=True)
    return {
        "games": len(stats),
        "harness_errors": harness_errors,
        "wall_s": sum(s.wall_s for s in stats),
        "local_s": sum(s.local_s for s in stats),
        "pool_s": sum(s.pool_s for s in stats),
        "exposed_pool_s": sum(s.exposed_pool_s for s in stats),
        "turns": sum(s.turns for s in stats),
    }


# --------------------------------------------------------------------------- CLI
def parse_modes(raw: str) -> List[str]:
    raw = (raw or "all").strip().lower()
    if raw in ("all", "", "default"):
        return list(MODES)
    seen = {t.strip() for t in raw.replace(",", " ").split() if t.strip()}
    if "ffa" in seen:
        seen.add("standard")
    selected = [m for m in MODES if m in seen]
    if not selected:
        raise SystemExit(f"ERROR: no valid modes in '{raw}' (choose from {', '.join(MODES)})")
    return selected


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="Battlesnake single-stage 4-snake A/B harness")
    ap.add_argument("--desc", "-d", default="Unspecified Experiment")
    ap.add_argument("--target", required=False, choices=["PARITY", "IMPROVEMENT"],
                    help="Required for A/B runs.")
    ap.add_argument("--modes", default="all", help="all or comma/space separated subset")
    ap.add_argument("--pool", default=DEFAULT_POOL_PATH,
                    help="local pool snake config (default pool_snakes.json)")
    ap.add_argument("--baseline-module", default=DEFAULT_BASELINE_MODULE)
    ap.add_argument("--variant-module", default=DEFAULT_VARIANT_MODULE)
    ap.add_argument("--benchmark-games", type=int, default=0,
                    help="run a base-vs-base throughput benchmark of N games/mode and exit")
    ap.add_argument("--dashboard-port", type=int, default=8888,
                    help="port for the live dashboard (default 8888)")
    ap.add_argument("--seed", type=int, default=1)
    return ap.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)
    modes = parse_modes(args.modes)
    pool_snakes = load_pool(args.pool)
    load_strategy_module(args.baseline_module)

    if args.benchmark_games > 0:
        print(f"Benchmark: {args.benchmark_games} base-vs-base games/mode, modes={modes}")
        result = benchmark(modes, pool_snakes, args.baseline_module, args.benchmark_games,
                           args.seed)
        print(json.dumps(result, indent=2))
        return 0

    if not args.target:
        raise SystemExit("ERROR: --target is required (PARITY or IMPROVEMENT)")
    load_strategy_module(args.variant_module)
    print(f"A/B target={args.target} modes={modes} pool={args.pool}")
    try:
        dashboard = ensure_dashboard_running(args.dashboard_port)
    except Exception as exc:
        raise SystemExit(f"ERROR: live dashboard unavailable: {exc}")
    if not dashboard.is_running():
        raise SystemExit(f"ERROR: live dashboard unavailable at {dashboard.url}")
    result = run_ab_test(args.target, modes, pool_snakes, args.variant_module,
                         args.baseline_module, max_games=MAX_GAMES, seed=args.seed,
                         dashboard=dashboard, desc=args.desc)
    print(f"\nVERDICT: {result['verdict']} (target {result['target']})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
