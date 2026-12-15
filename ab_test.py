#!/usr/bin/env python3
# battlesnake-harness: an A/B testing harness and simulation engine for Battlesnake AI strategies.
# Copyright (C) 2026 Davis Stanko (https://davisstanko.com)
# License: GPL-3.0-only (see LICENSE.md).
"""
ab_test.py — Single-stage 4-snake A/B harness (see claude/README.md).

Every game: variant + baseline + 2 external opponents (from opponents.json),
all four seats randomized, candidate pairs balanced in shuffled cycles.
Per-game statistic d = placement points(variant) - placement points(baseline).
Decision: sequential moving-boundary test implemented in claude/ab_decision.py.

Execution model:
  * Local strategies run in separate processes, one process per local snake per
    game (variant and baseline compute in parallel; no global lock).
  * Opponent move requests are issued async, in parallel with local compute.
    A turn advances when both local moves are done and every opponent reply has
    arrived or the 500 ms deadline passes. A missed deadline or opponent error
    makes that snake move straight, counts as a timeout for the health alarm,
    and the turn proceeds (never waits past the deadline, never replays).
  * Concurrency: up to 3 concurrent games, bounded by available cores at 2 cores
    per game and at most 1 concurrent game per opponent author.
  * Games end when snakes die. A game that reaches 2,000 turns aborts as a
    harness error and is reported (never scored as a tie).

Opponent health alarm (per run only): drop an opponent for the rest of the run
when timeouts/HTTP errors exceed 2% over its rolling last 1,000 move requests
(minimum 500 requests before the trigger can fire) or after 5 consecutive
timeouts/errors. A drop is logged with opponent, trigger and game number. If a
drop leaves a mode under 2 opponents, that mode aborts INCONCLUSIVE.
"""
from __future__ import annotations

import argparse
import collections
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
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

HARNESS_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = HARNESS_DIR.parent if (HARNESS_DIR.parent / "strategies").exists() else HARNESS_DIR
for _p in (str(HARNESS_DIR), str(HARNESS_DIR / "claude"), str(PROJECT_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import ab_decision as dec  # noqa: E402
from simulator import simulate_turn  # noqa: E402

MODES: List[str] = list(dec.MODES)
MAX_GAMES: int = dec.MAX_GAMES
MIN_GAMES: int = dec.MIN_GAMES

W = H = 11
HARNESS_TURN_LIMIT = 2000
LOCAL_WAIT_S = 5.0
PLAYER_DEADLINE_S = 0.5
TIMEOUT_S = 0.5
MOVE_TIMEOUT_MS = 500
RATE_PER_S = 5.0
MAX_CONCURRENT_GAMES = 3
CORES_PER_GAME = 2
HTTP_TIMEOUT_S = 10.0

UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/120.0 Safari/537.36")
HEADERS = {"Content-Type": "application/json", "User-Agent": UA, "Accept": "application/json"}

if (HARNESS_DIR.parent / "strategies").exists():
    DEFAULT_BASELINE_MODULE = "strategies.strategy_baseline"
    DEFAULT_VARIANT_MODULE = "strategies.strategy_variant"
else:
    DEFAULT_BASELINE_MODULE = "example_snakes.baseline"
    DEFAULT_VARIANT_MODULE = "example_snakes.variant"


class HarnessGameError(Exception):
    pass


def max_concurrent_games() -> int:
    cores = os.cpu_count() or 1
    return max(1, min(MAX_CONCURRENT_GAMES, cores // CORES_PER_GAME))


def author_concurrency_cap(opps: List["Opponent"]) -> int:
    counts: Dict[str, int] = {}
    for o in opps:
        counts[o.author] = counts.get(o.author, 0) + 1
    solo = sum(1 for c in counts.values() if c >= 2)
    singles = sum(1 for c in counts.values() if c == 1)
    return max(1, min(MAX_CONCURRENT_GAMES, solo + singles // 2))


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


def _local_worker_main(spec: str, conn: Any) -> None:
    try:
        mod = load_strategy_module(spec)
    except Exception:
        try:
            conn.send("error")
        except Exception:
            pass
        return
    conn.send("ready")
    while True:
        try:
            msg = conn.recv()
        except (EOFError, OSError):
            break
        if msg is None:
            break
        payload, mode = msg
        t0 = time.perf_counter()
        try:
            mv = mod.choose_move(payload, wrap=False, constrictor=(mode == "constrictor"))
        except Exception:
            mv = None
        dt = time.perf_counter() - t0
        if mv not in ("up", "down", "left", "right"):
            mv = None
        conn.send((mv, dt))
    try:
        conn.close()
    except Exception:
        pass


class _LocalWorker:
    """One local strategy process (one local snake for one game)."""

    def __init__(self, spec: str):
        ctx = mp.get_context("spawn")
        parent_conn, child_conn = ctx.Pipe()
        self.conn = parent_conn
        self.proc = ctx.Process(target=_local_worker_main, args=(spec, child_conn), daemon=True)
        self.proc.start()
        child_conn.close()
        if not self.conn.poll(LOCAL_WAIT_S):
            self.close()
            raise HarnessGameError("local strategy process failed to start")
        try:
            ready = self.conn.recv()
        except Exception:
            ready = "error"
        if ready != "ready":
            self.close()
            raise HarnessGameError(f"local strategy process failed to load '{spec}'")

    def send(self, payload: Dict[str, Any], mode: str) -> None:
        self.conn.send((payload, mode))

    def recv(self, timeout: float = LOCAL_WAIT_S) -> Tuple[Optional[str], float]:
        if not self.conn.poll(timeout):
            raise HarnessGameError(f"local strategy process did not respond within {timeout:.0f}s")
        return self.conn.recv()

    def close(self) -> None:
        try:
            self.conn.send(None)
        except Exception:
            pass
        try:
            self.conn.close()
        except Exception:
            pass
        self.proc.join(timeout=2.0)
        if self.proc.is_alive():
            self.proc.terminate()
            self.proc.join(timeout=2.0)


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


# --------------------------------------------------------------------------- opponents
class Opponent:
    """One remote opponent endpoint with rate limiting and per-run health state."""

    def __init__(self, slug: str, name: str, url: str, author: Optional[str] = None):
        self.slug = slug
        self.name = name or slug
        self.base_url = url.rstrip("/")
        self.move_url = self.base_url + "/move"
        self.author = author or self.name
        self.window: collections.deque = collections.deque(maxlen=1000)
        self.total_requests = 0
        self.consecutive_errors = 0
        self.dropped = False
        self.drop_trigger: Optional[str] = None
        self._health_lock = threading.Lock()
        self._rate_lock = threading.Lock()
        self._last_req = 0.0

    def rate_acquire(self) -> None:
        with self._rate_lock:
            now = time.perf_counter()
            wait = self._last_req + 1.0 / RATE_PER_S - now
            if wait > 0:
                time.sleep(wait)
                now = time.perf_counter()
            self._last_req = now

    def record(self, error: bool, mode: str, game_number: int) -> Optional[str]:
        with self._health_lock:
            self.total_requests += 1
            self.window.append(1 if error else 0)
            self.consecutive_errors = self.consecutive_errors + 1 if error else 0
            if self.dropped:
                return None
            trigger = None
            if self.total_requests >= 500 and len(self.window) >= 500:
                rate = sum(self.window) / len(self.window)
                if rate > 0.02:
                    trigger = (f"rolling error rate {rate:.2%} over last "
                               f"{len(self.window)} requests")
            if self.consecutive_errors >= 5:
                trigger = "5 consecutive timeouts/errors"
            if trigger:
                self.dropped = True
                self.drop_trigger = trigger
            return trigger


def load_opponents(path: str) -> Dict[str, List[Opponent]]:
    p = Path(path)
    if not p.is_file():
        raise SystemExit(f"ERROR: opponents file not found: {path}")
    try:
        data = json.loads(p.read_text())
    except Exception as exc:
        raise SystemExit(f"ERROR: could not parse opponents file {path}: {exc}")
    if not isinstance(data, dict):
        raise SystemExit(f"ERROR: opponents file {path} must be a JSON object keyed by mode")
    shared: Dict[str, Opponent] = {}
    by_mode: Dict[str, List[Opponent]] = {}
    for mode in MODES:
        entries = data.get(mode)
        if not isinstance(entries, list) or len(entries) < 2:
            raise SystemExit(
                f"ERROR: opponents file {path} must list at least 2 opponents for mode '{mode}'"
            )
        opps: List[Opponent] = []
        for e in entries:
            if not isinstance(e, dict):
                raise SystemExit(f"ERROR: invalid opponent entry in mode '{mode}'")
            url = e.get("url")
            slug = e.get("slug") or e.get("name")
            if not url or not slug:
                raise SystemExit(f"ERROR: opponent entry in mode '{mode}' needs 'slug' and 'url'")
            key = str(slug)
            if key in shared:
                opps.append(shared[key])
                continue
            opp = Opponent(key, e.get("name") or key, url, e.get("author"))
            shared[key] = opp
            opps.append(opp)
        by_mode[mode] = opps
    for mode in MODES:
        seen = set()
        uniq = []
        for o in by_mode[mode]:
            if id(o) not in seen:
                seen.add(id(o))
                uniq.append(o)
        if len(uniq) < 2:
            raise SystemExit(
                f"ERROR: opponents file {path} must have at least 2 distinct opponents "
                f"for mode '{mode}'"
            )
        by_mode[mode] = uniq
    return by_mode


def request_move(opp: Opponent, payload: Dict[str, Any]) -> Tuple[Optional[str], float, bool]:
    """POST /move. Returns (move or None, elapsed_s, is_error)."""
    opp.rate_acquire()
    data = json.dumps(payload).encode()
    req = urllib.request.Request(opp.move_url, data=data, headers=HEADERS)
    t0 = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_S) as resp:
            body = resp.read().decode("utf-8", "replace")
        dt = time.perf_counter() - t0
        try:
            mv = json.loads(body).get("move")
        except Exception:
            return None, dt, True
        if mv not in ("up", "down", "left", "right"):
            return None, dt, True
        return mv, dt, False
    except Exception:
        return None, time.perf_counter() - t0, True


def check_opponent_info(opp: Opponent) -> bool:
    req = urllib.request.Request(opp.base_url, headers=HEADERS)
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_S) as r:
            return 200 <= r.status < 300
    except Exception:
        return False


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
    opp_s: float = 0.0
    opp_exposed_s: float = 0.0
    overhead_s: float = 0.0
    d: float = 0.0
    points: Dict[str, float] = field(default_factory=dict)
    drops: List[Tuple[str, str, int]] = field(default_factory=list)


def simulate_game(mode: str, variant_spec: str, baseline_spec: str,
                  opp_a: Opponent, opp_b: Opponent, game_num: int, seed: int,
                  drop_sink: Optional[List] = None) -> GameStats:
    rng = random.Random(seed)
    roles = [("variant", "variant"), ("baseline", "baseline"),
             ("opp", opp_a.slug), ("opp", opp_b.slug)]
    rng.shuffle(roles)
    spawns = spawn_positions(game_num)
    snakes: List[Dict[str, Any]] = []
    role_of: Dict[str, str] = {}
    opp_of: Dict[str, Optional[Opponent]] = {}
    for (role, name), pos in zip(roles, spawns):
        sid = f"{role}_{name}" if role != "opp" else f"opp_{name}"
        role_of[sid] = role
        opp_of[sid] = (opp_a if name == opp_a.slug else opp_b) if role == "opp" else None
        snakes.append({"id": sid, "name": name, "health": 100,
                       "body": [{"x": pos[0], "y": pos[1]}] * 3,
                       "head": {"x": pos[0], "y": pos[1]}, "length": 3})
    game_id = f"{mode}_{game_num}_{seed}"
    death_turn: Dict[str, Optional[int]] = {s["id"]: None for s in snakes}
    food: List[Dict[str, Any]] = []
    turn = 0
    stats = GameStats()
    local_s = 0.0
    opp_s = 0.0
    opp_exposed_s = 0.0
    overhead_s = 0.0
    t_game0 = time.perf_counter()
    w_variant = w_baseline = None
    opp_ex = cf.ThreadPoolExecutor(max_workers=2)
    try:
        t_spawn0 = time.perf_counter()
        w_variant = _LocalWorker(variant_spec)
        w_baseline = _LocalWorker(baseline_spec)
        overhead_s += time.perf_counter() - t_spawn0
        while True:
            alive = list(snakes)
            if len(alive) <= 1:
                break
            if turn >= HARNESS_TURN_LIMIT:
                raise HarnessGameError(
                    f"game {game_id} reached {HARNESS_TURN_LIMIT} turns without ending")
            t_turn0 = time.perf_counter()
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

            # payload per snake
            payloads = {s["id"]: build_payload(mode, game_id, turn, alive, food, hazards, s)
                        for s in alive}
            local_ids = [s["id"] for s in alive if role_of[s["id"]] in ("variant", "baseline")]
            opp_ids = [s["id"] for s in alive if role_of[s["id"]] == "opp"]

            # issue async opponent requests and local worker calls in parallel
            t_issue = time.perf_counter()
            deadline = t_issue + PLAYER_DEADLINE_S
            opp_futs = {sid: opp_ex.submit(request_move, opp_of[sid], payloads[sid])
                        for sid in opp_ids}
            for sid in local_ids:
                worker = w_variant if role_of[sid] == "variant" else w_baseline
                worker.send(payloads[sid], mode)

            # local moves (both workers compute in parallel)
            local_dts = []
            local_moves: Dict[str, Optional[str]] = {}
            for sid in local_ids:
                worker = w_variant if role_of[sid] == "variant" else w_baseline
                mv, dt = worker.recv(LOCAL_WAIT_S)
                local_moves[sid] = mv
                local_dts.append(dt)
            local_turn = max(local_dts) if local_dts else 0.0
            local_s += local_turn

            # wait for opponent replies up to the 500 ms deadline (never past it)
            pending = [f for f in opp_futs.values() if not f.done()]
            if pending:
                remaining = deadline - time.perf_counter()
                if remaining > 0:
                    cf.wait(pending, timeout=remaining)

            moves: Dict[str, str] = {}
            opp_elapsed_max = 0.0
            for sid in local_ids:
                mv = local_moves.get(sid)
                if mv is None:
                    body = next(s["body"] for s in alive if s["id"] == sid)
                    mv = default_move(body)
                moves[sid] = mv
            for sid in opp_ids:
                opp = opp_of[sid]
                fut = opp_futs[sid]
                if fut.done():
                    mv, dt, is_err = fut.result()
                    opp_s += dt
                    opp_elapsed_max = max(opp_elapsed_max, dt)
                    err = bool(is_err) or mv is None or dt > PLAYER_DEADLINE_S
                else:
                    mv = None
                    opp_elapsed_max = max(opp_elapsed_max, PLAYER_DEADLINE_S)
                    err = True  # missed the 500 ms deadline
                trigger = opp.record(err, mode, game_num)
                if trigger:
                    stats.drops.append((opp.name, trigger, game_num))
                    if drop_sink is not None:
                        drop_sink.append((opp.name, trigger, game_num))
                if mv is None:
                    body = next(s["body"] for s in alive if s["id"] == sid)
                    mv = default_move(body)
                moves[sid] = mv

            opp_exposed_s += max(0.0, opp_elapsed_max - local_turn)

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
            turn_wall = time.perf_counter() - t_turn0
            overhead_s += max(0.0, turn_wall - max(local_turn, opp_elapsed_max))
            turn += 1
    finally:
        if w_variant is not None:
            w_variant.close()
        if w_baseline is not None:
            w_baseline.close()
        opp_ex.shutdown(wait=False)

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
    stats.turns = turn
    stats.wall_s = time.perf_counter() - t_game0
    stats.local_s = local_s
    stats.opp_s = opp_s
    stats.opp_exposed_s = opp_exposed_s
    stats.overhead_s = overhead_s
    stats.points = by_role
    stats.d = by_role["variant"] - by_role["baseline"]
    return stats


# --------------------------------------------------------------------------- scheduling
def _pairs(opps: List[Opponent]) -> List[Tuple[Opponent, Opponent]]:
    return [(opps[i], opps[j]) for i in range(len(opps)) for j in range(i + 1, len(opps))]


def run_mode(mode: str, mode_opponents: List[Opponent], variant_spec: Any, baseline_spec: Any,
             target: str, saw_improvement: bool, max_games: int = MAX_GAMES,
             rng: Optional[random.Random] = None) -> Dict[str, Any]:
    """Run one mode until the ModeMonitor decides or opponents fall below 2."""
    rng = rng or random.Random()
    monitor = dec.ModeMonitor(target, saw_improvement=saw_improvement)
    drop_log: List[Tuple[str, str, int]] = []
    inflight: Dict[Any, Tuple[int, set]] = {}
    busy_authors: set = set()
    results_buffer: Dict[int, Optional[GameStats]] = {}
    cycle_pairs: List[Tuple[Opponent, Opponent]] = []
    game_launched = 0
    next_eval = 1
    monitor_result: Optional[Tuple[str, str]] = None
    evaluated: List[GameStats] = []
    conc = max_concurrent_games()

    def available() -> List[Opponent]:
        return [o for o in mode_opponents if not o.dropped]

    def launch_one(ex: cf.ThreadPoolExecutor) -> bool:
        nonlocal game_launched
        avail = available()
        if len(avail) < 2:
            return False
        cycle_pairs[:] = [pr for pr in cycle_pairs if not (pr[0].dropped or pr[1].dropped)]
        if not cycle_pairs:
            pairs = _pairs(avail)
            rng.shuffle(pairs)
            cycle_pairs.extend(pairs)
        pick = None
        for i, (a, b) in enumerate(cycle_pairs):
            if {a.author, b.author} & busy_authors:
                continue
            pick = i
            break
        if pick is None:
            return False
        a, b = cycle_pairs.pop(pick)
        game_launched += 1
        gnum = game_launched
        au = {a.author, b.author}
        busy_authors.update(au)
        seed = rng.randint(1, 2 ** 31 - 1)
        fut = ex.submit(simulate_game, mode, variant_spec, baseline_spec, a, b, gnum, seed,
                        drop_log)
        inflight[fut] = (gnum, au)
        return True

    def finish(fut) -> None:
        gnum, au = inflight.pop(fut)
        busy_authors.difference_update(au)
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
                if res is not None:
                    monitor_result = res
                    break
            if monitor_result is not None:
                break
            if len(available()) < 2:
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

    inconclusive = monitor_result is None and len(available()) < 2
    if monitor_result is not None:
        result, reason = monitor_result
    elif inconclusive:
        result, reason = "INCONCLUSIVE", "fewer than 2 opponents remaining after health drops"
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
        "opp_s": sum(g.opp_s for g in evaluated),
        "opp_exposed_s": sum(g.opp_exposed_s for g in evaluated),
        "overhead_s": sum(g.overhead_s for g in evaluated),
        "drops": drop_log,
        "inconclusive": inconclusive,
        "evaluated": evaluated,
    }


def run_ab_test(target: str, modes: List[str], opponents: Dict[str, List[Opponent]],
                variant_spec: Any, baseline_spec: Any, max_games: int = MAX_GAMES,
                seed: int = 1) -> Dict[str, Any]:
    target = target.upper()
    saw = False
    mode_results: List[Dict[str, Any]] = []
    verdict = None
    for mode in modes:
        res = run_mode(mode, opponents[mode], variant_spec, baseline_spec,
                       target, saw, max_games=max_games, rng=random.Random(seed))
        mode_results.append(res)
        for name, trigger, gnum in res["drops"]:
            print(f"[DROP] opponent={name} mode={mode} game={gnum} trigger={trigger}", flush=True)
        print(f"[{mode}] {res['result']} — {res['reason']} "
              f"(games={res['games']}, sum_d={res['sum_d']:+.1f})", flush=True)
        if res["result"] == "REVERT":
            verdict = "REVERT"
            break
        if res["result"] == "INCONCLUSIVE":
            verdict = "INCONCLUSIVE"
            break
        if res["result"] == "KEEP":
            saw = True
    if verdict is None:
        verdict = "KEEP" if (target == "IMPROVEMENT" and saw) else "PARITY"
    return {"verdict": verdict, "target": target, "modes": mode_results}


def benchmark(modes: List[str], opponents: Dict[str, List[Opponent]], baseline_spec: Any,
              games_per_mode: int, seed: int = 1) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for mode in modes:
        mode_opps = opponents[mode]
        cores_cap = max_concurrent_games()
        author_cap = author_concurrency_cap(mode_opps)
        effective = min(cores_cap, author_cap)
        if author_cap < cores_cap:
            binding = "author"
        elif cores_cap < author_cap:
            binding = "cores"
        else:
            binding = "tie"
        t0 = time.perf_counter()
        res = run_benchmark_mode(mode, mode_opps, baseline_spec, games_per_mode, seed, effective)
        wall = time.perf_counter() - t0
        gpm = res["games"] / (wall / 60.0) if wall > 0 else 0.0
        out[mode] = {
            "games": res["games"],
            "harness_errors": res["harness_errors"],
            "wall_s": round(wall, 2),
            "games_per_min": round(gpm, 2),
            "turn_wall_s": round(res["wall_s"], 2),
            "local_compute_s": round(res["local_s"], 2),
            "local_compute_share": round(res["local_s"] / wall, 3) if wall else None,
            "opponent_request_s": round(res["opp_s"], 2),
            "opponent_exposed_s": round(res["opp_exposed_s"], 2),
            "overhead_s": round(res["overhead_s"], 2),
            "overhead_share": round(res["overhead_s"] / wall, 3) if wall else None,
            "turns": res["turns"],
            "avg_turns_per_game": round(res["turns"] / max(1, res["games"]), 1),
            "avg_game_wall_s": round(wall / max(1, res["games"]), 2),
            "avg_local_s_per_game": round(res["local_s"] / max(1, res["games"]), 3),
            "avg_opp_s_per_game": round(res["opp_s"] / max(1, res["games"]), 3),
            "cores_cap": cores_cap,
            "author_cap": author_cap,
            "effective_concurrency": effective,
            "binding_constraint": binding,
            "est_300_games_min": round(300.0 / gpm, 1) if gpm else None,
            "est_400_games_min": round(400.0 / gpm, 1) if gpm else None,
            "est_800_games_min": round(800.0 / gpm, 1) if gpm else None,
        }
    return out


def run_benchmark_mode(mode: str, mode_opponents: List[Opponent], baseline_spec: Any,
                       games: int, seed: int, concurrency: int) -> Dict[str, Any]:
    rng = random.Random(seed)
    concurrency = max(1, concurrency)
    stats: List[GameStats] = []
    harness_errors = 0
    busy_authors: set = set()
    inflight: Dict[Any, set] = {}
    cycle: List[Tuple[Opponent, Opponent]] = []
    launched = 0
    game_num = 0

    def launch_one(ex: cf.ThreadPoolExecutor) -> bool:
        nonlocal launched, game_num
        if launched >= games:
            return False
        if not cycle:
            pairs = _pairs(mode_opponents)
            rng.shuffle(pairs)
            cycle.extend(pairs)
        pick = None
        for i, (a, b) in enumerate(cycle):
            if {a.author, b.author} & busy_authors:
                continue
            pick = i
            break
        if pick is None:
            return False
        a, b = cycle.pop(pick)
        launched += 1
        game_num += 1
        au = {a.author, b.author}
        busy_authors.update(au)
        fut = ex.submit(simulate_game, mode, baseline_spec, baseline_spec, a, b,
                        game_num, rng.randint(1, 2 ** 31 - 1))
        inflight[fut] = au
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
                au = inflight.pop(fut)
                busy_authors -= au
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
        "opp_s": sum(s.opp_s for s in stats),
        "opp_exposed_s": sum(s.opp_exposed_s for s in stats),
        "overhead_s": sum(s.overhead_s for s in stats),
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
    ap.add_argument("--opponents", default=str(HARNESS_DIR / "opponents.json"),
                    help="per-mode opponent list (default opponents.json)")
    ap.add_argument("--baseline-module", default=DEFAULT_BASELINE_MODULE)
    ap.add_argument("--variant-module", default=DEFAULT_VARIANT_MODULE)
    ap.add_argument("--skip-smoke", action="store_true", help="skip pre-flight opponent info check")
    ap.add_argument("--benchmark-games", type=int, default=0,
                    help="run a base-vs-base throughput benchmark of N games/mode and exit")
    ap.add_argument("--seed", type=int, default=1)
    return ap.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)
    modes = parse_modes(args.modes)
    opponents = load_opponents(args.opponents)
    # validate both local strategy specs load before starting
    load_strategy_module(args.baseline_module)

    if args.benchmark_games > 0:
        print(f"Benchmark: {args.benchmark_games} base-vs-base games/mode, modes={modes}")
        result = benchmark(modes, opponents, args.baseline_module, args.benchmark_games, args.seed)
        print(json.dumps(result, indent=2))
        return 0

    if not args.target:
        raise SystemExit("ERROR: --target is required (PARITY or IMPROVEMENT)")
    load_strategy_module(args.variant_module)
    if not args.skip_smoke:
        for mode in modes:
            for opp in opponents[mode]:
                if not check_opponent_info(opp):
                    print(f"[WARN] opponent info call failed: {opp.name} ({opp.base_url})",
                          flush=True)
    print(f"A/B target={args.target} modes={modes} opponents={args.opponents}")
    result = run_ab_test(args.target, modes, opponents, args.variant_module,
                         args.baseline_module, max_games=MAX_GAMES, seed=args.seed)
    print(f"\nVERDICT: {result['verdict']} (target {result['target']})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
