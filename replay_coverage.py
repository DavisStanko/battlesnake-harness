#!/usr/bin/env python3
# battlesnake-harness: an A/B testing harness and simulation engine for Battlesnake AI strategies.
# Copyright (C) 2026 Davis Stanko (https://davisstanko.com)
# License: GPL-3.0-only (see LICENSE.md).
"""
replay_coverage.py — Opening Book Coverage Replay Tool

Replays Constrictor ladder games (from battlesnake-harness/constrictor_games/*.json)
turn-by-turn against the opening book, measuring the exact book hit rate
at each turn depth.

Demonstrates how the book covers opening positions.

Usage:
    python battlesnake-harness/replay_coverage.py
    python battlesnake-harness/replay_coverage.py --book book/constrictor_opening_book.json
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import sys
from typing import Any, Dict, List, Optional, Tuple

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, PROJECT_ROOT)

from strategies.strategy_baseline import _py_state_to_c
from strategies import opening_book

DEFAULT_GAMES_DIR = os.path.join(os.path.dirname(__file__), "constrictor_games")
DEFAULT_BOOK_PATH = os.path.join(os.path.dirname(__file__), "..", "book", "constrictor_opening_book.json")


def load_game_replay(path: str) -> Optional[Dict[str, Any]]:
    """Load and parse a saved Battlesnake game replay JSON file."""
    try:
        with open(path, "r") as f:
            return json.load(f)
    except Exception:
        return None


def extract_game_state_at_turn(
    replay_data: Dict[str, Any],
    turn_idx: int,
) -> Optional[Tuple[Dict[str, Any], str]]:
    """Extract (game_state, our_id) at the given turn index."""
    frames = replay_data.get("frames", [])
    if turn_idx >= len(frames):
        return None

    frame = frames[turn_idx]
    snakes = frame.get("Snakes", [])
    if not snakes:
        return None

    # Find our snake (author DavisStanko or name Python Python)
    our_snake_obj = None
    for s in snakes:
        if s.get("Author") == "DavisStanko" or s.get("Name") == "Python Python":
            our_snake_obj = s
            break
    if our_snake_obj is None and snakes:
        our_snake_obj = snakes[0]

    our_id = our_snake_obj.get("ID", "")
    # Check if our snake was eliminated prior to this turn
    death = our_snake_obj.get("Death")
    if death is not None and int(death.get("Turn", 999)) < turn_idx:
        return None
    if len(our_snake_obj.get("Body", [])) == 0:
        return None

    parsed_snakes = []
    for s in snakes:
        s_death = s.get("Death")
        body = [{"x": p["X"], "y": p["Y"]} for p in s.get("Body", [])]
        if s_death is not None and int(s_death.get("Turn", 999)) < turn_idx:
            continue
        if not body:
            continue
        parsed_snakes.append({
            "id": str(s.get("ID", "")),
            "name": str(s.get("Name", "")),
            "health": int(s.get("Health", 100)),
            "body": body,
            "head": body[0],
            "length": len(body),
        })

    # Ensure our snake is in parsed_snakes
    our_parsed = None
    for s in parsed_snakes:
        if s["id"] == our_id:
            our_parsed = s
            break
    if our_parsed is None:
        return None

    w = int(replay_data.get("game", {}).get("width", 11))
    h = int(replay_data.get("game", {}).get("height", 11))

    game_state = {
        "game": {
            "id": replay_data.get("game", {}).get("id", "replay"),
            "ruleset": {"name": "constrictor", "settings": {"hazardDamagePerTurn": 14}},
        },
        "turn": turn_idx,
        "board": {
            "width": w,
            "height": h,
            "food": [],
            "hazards": [],
            "snakes": parsed_snakes,
        },
        "you": our_parsed,
    }
    return game_state, our_id


def evaluate_coverage(
    book_entries: Dict[int, Any],
    games_dir: str = DEFAULT_GAMES_DIR,
    max_turns: int = 12,
) -> Dict[str, Any]:
    """Replays all games in games_dir against the book up to max_turns.

    Returns stats dict mapping turn -> {'hits': int, 'total': int, 'hit_rate': float}.
    """
    game_files = sorted(glob.glob(os.path.join(games_dir, "*.json")))
    if not game_files:
        return {"turns": {}, "total_games": 0}

    hits_by_turn: Dict[int, int] = {t: 0 for t in range(max_turns)}
    total_by_turn: Dict[int, int] = {t: 0 for t in range(max_turns)}

    for g_path in game_files:
        replay = load_game_replay(g_path)
        if not replay:
            continue

        for turn in range(max_turns):
            res = extract_game_state_at_turn(replay, turn)
            if res is None:
                continue

            gs, our_id = res
            cs = _py_state_to_c(gs, wrap=False, constrictor=True)
            pos_hash = opening_book.compute_book_hash(cs)

            total_by_turn[turn] += 1
            if pos_hash in book_entries or str(pos_hash) in book_entries:
                hits_by_turn[turn] += 1

    per_turn = {}
    for t in range(max_turns):
        tot = total_by_turn[t]
        hits = hits_by_turn[t]
        rate = (hits / tot * 100.0) if tot > 0 else 0.0
        per_turn[t] = {
            "hits": hits,
            "total": tot,
            "hit_rate": round(rate, 1),
        }

    return {
        "turns": per_turn,
        "total_games": len(game_files),
        "book_entries": len(book_entries),
    }


def print_coverage_table(stats: Dict[str, Any], title: str = "Coverage Report") -> None:
    """Print a clean formatted markdown/ASCII table of per-turn hit rates."""
    print(f"\n{'='*55}")
    print(f" {title}")
    print(f"{'='*55}")
    print(f"  Games evaluated: {stats['total_games']}")
    print(f"  Book entries:    {stats['book_entries']:,}")
    print(f"{'-'*55}")
    print(f"  {'Turn':>5} | {'Hits':>6} / {'Total':<6} | {'Hit Rate':>10}")
    print(f"  {'-'*5}-+-{'-'*15}-+-{'-'*10}")
    for t, data in sorted(stats["turns"].items()):
        if data["total"] > 0:
            print(f"  {t:>5} | {data['hits']:>6} / {data['total']:<6} | {data['hit_rate']:>9.1f}%")
        else:
            print(f"  {t:>5} |      - / -      |       N/A")
    print(f"{'='*55}\n")


def main():
    parser = argparse.ArgumentParser(description="Replay Constrictor games against opening book")
    parser.add_argument("--book", type=str, default=DEFAULT_BOOK_PATH, help="Opening book JSON file")
    parser.add_argument("--games-dir", type=str, default=DEFAULT_GAMES_DIR, help="Directory of game replays")
    parser.add_argument("--max-turns", type=int, default=11, help="Max turn depth to evaluate (default: 11 for turns 0-10)")
    args = parser.parse_args()

    book_entries = {}
    if os.path.exists(args.book):
        with open(args.book, "r") as f:
            book_entries = json.load(f)
        print(f"[*] Loaded opening book from {args.book} ({len(book_entries):,} entries)")
    else:
        print(f"[!] Warning: Book file {args.book} not found. Running with empty book (0 hits expected).")

    stats = evaluate_coverage(book_entries, games_dir=args.games_dir, max_turns=args.max_turns)
    print_coverage_table(stats, title=f"Opening Book Coverage Replay ({os.path.basename(args.book)})")


if __name__ == "__main__":
    main()


if __name__ == "__main__":
    main()
