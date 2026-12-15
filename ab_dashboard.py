#!/usr/bin/env python3
# battlesnake-harness: an A/B testing harness and simulation engine for Battlesnake AI strategies.
# Copyright (C) 2026 Davis Stanko (https://davisstanko.com)
# License: GPL-3.0-only (see LICENSE.md).
"""
ab_dashboard.py — Single-screen live dashboard for the three-mode harness.

One stage, one Self-Play Matrix card with three rows (Constrictor, Royale, Standard).
No pool card, no duel row. Chips: QUEUED / BETTER / WORSE / EQUAL.
Header status: IDLE / RUNNING / WORSE / BETTER / EQUAL with the target chip.
Persistent per-mode timing history in mode_timings.json; total-run ETA blends the
active mode's live pace (after 20 games) with historical medians for upcoming modes.
"""
from __future__ import annotations

import argparse
import json
import os
import statistics
import subprocess
import sys
import threading
import time
import urllib.request
from collections import defaultdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

HARNESS_DIR = Path(__file__).resolve().parent
DEFAULT_TIMINGS_PATH = HARNESS_DIR / "mode_timings.json"

MODES: List[str] = ["constrictor", "royale", "standard"]
MODE_LABELS: Dict[str, str] = {
    "constrictor": "Constrictor 4P",
    "royale": "Royale 4P",
    "standard": "Standard 4P",
}
DEFAULT_SECONDS_PER_GAME: Dict[str, float] = {
    "constrictor": 1.2,
    "royale": 4.8,
    "standard": 23.0,
}
MIN_LIVE_GAMES = 20
FAVICON_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100"><text x="50" y="50" dominant-baseline="central" text-anchor="middle" font-size="80">🐍</text></svg>"""
VERDICT_CHIP = {"KEEP": "BETTER", "REVERT": "WORSE", "PARITY": "EQUAL", "NOT_WORSE": "EQUAL"}


# --------------------------------------------------------------------------- timing history
def load_mode_timings(path: Optional[Any] = None) -> List[Dict[str, Any]]:
    p = Path(path) if path is not None else DEFAULT_TIMINGS_PATH
    if not p.is_file():
        return []
    try:
        data = json.loads(p.read_text())
    except Exception:
        return []
    return data if isinstance(data, list) else []


def append_mode_timing(mode: str, games: int, elapsed_seconds: float,
                       path: Optional[Any] = None) -> List[Dict[str, Any]]:
    if mode not in MODES or int(games) <= 0 or float(elapsed_seconds) <= 0:
        return load_mode_timings(path)
    p = Path(path) if path is not None else DEFAULT_TIMINGS_PATH
    timings = load_mode_timings(p)
    timings.append({
        "mode": mode,
        "games": int(games),
        "elapsed_seconds": round(float(elapsed_seconds), 3),
        "recorded_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    })
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(timings, indent=1))
    return timings


def get_mode_medians(timings: Optional[List[Dict[str, Any]]] = None) -> Dict[str, float]:
    by_mode: Dict[str, List[float]] = defaultdict(list)
    for entry in timings or []:
        if not isinstance(entry, dict):
            continue
        mode = entry.get("mode")
        games = entry.get("games")
        elapsed = entry.get("elapsed_seconds")
        if mode in MODES and games and games > 0 and elapsed and elapsed > 0:
            by_mode[mode].append(float(elapsed) / float(games))
    return {mode: statistics.median(vals) for mode, vals in by_mode.items()}


# --------------------------------------------------------------------------- ETA
def calculate_eta(data: Optional[Dict[str, Any]],
                  mode_timings: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    """Blend active mode live pace (>= MIN_LIVE_GAMES) with historical medians."""
    timings = mode_timings if mode_timings is not None else load_mode_timings()
    medians = get_mode_medians(timings)
    data = data or {}
    default_max = int(data.get("max_games", 800) or 800)
    modes_by = {m.get("mode"): m for m in data.get("modes", []) if isinstance(m, dict)}
    breakdown: List[Dict[str, Any]] = []
    total = 0.0
    available = False
    live_active = False
    for mode in MODES:
        if mode not in modes_by:
            continue
        m = modes_by.get(mode, {})
        status = m.get("status", "queued")
        if status == "done":
            continue
        games = int(m.get("games", 0) or 0)
        max_games = int(m.get("max_games", default_max) or default_max)
        left = max(0, max_games - games)
        if left <= 0:
            continue
        wall = m.get("wall_seconds")
        spg = None
        source = None
        if status == "running" and games >= MIN_LIVE_GAMES and wall and wall > 0:
            spg = float(wall) / games
            source = "live"
            live_active = True
        elif mode in medians:
            spg = medians[mode]
            source = "history"
        elif mode in DEFAULT_SECONDS_PER_GAME:
            spg = DEFAULT_SECONDS_PER_GAME[mode]
            source = "default"
        if spg is None:
            continue
        eta = left * spg
        total += eta
        available = True
        breakdown.append({
            "mode": mode,
            "games_left": left,
            "seconds_per_game": round(spg, 2),
            "rate_source": source,
            "eta_seconds": round(eta, 1),
        })
    return {
        "total_eta_seconds": round(total, 1) if available else None,
        "eta_available": available,
        "is_stable": live_active,
        "breakdown": breakdown,
    }


# --------------------------------------------------------------------------- chips / state
def mode_chip(mode_state: Optional[Dict[str, Any]]) -> str:
    result = (mode_state or {}).get("result")
    return VERDICT_CHIP.get(result, "QUEUED")


def header_status(data: Optional[Dict[str, Any]]) -> str:
    if not data:
        return "IDLE"
    verdict = data.get("verdict")
    if verdict:
        return VERDICT_CHIP.get(verdict, "IDLE")
    for m in data.get("modes", []):
        if isinstance(m, dict) and mode_chip(m) == "WORSE":
            return "WORSE"
    if data.get("running"):
        return "RUNNING"
    return "IDLE"


def build_api_data(state: Optional[Dict[str, Any]], mode_timings: Optional[List] = None,
                   timings_path: Optional[Any] = None) -> Dict[str, Any]:
    timings = mode_timings if mode_timings is not None else load_mode_timings(timings_path)
    data = dict(state or {})
    data.setdefault("desc", "")
    data.setdefault("target", "PARITY")
    data.setdefault("verdict", None)
    data.setdefault("running", False)
    data.setdefault("max_games", 800)
    data.pop("any_worse", None)
    provided = {m.get("mode"): m for m in data.get("modes", []) if isinstance(m, dict)}
    modes: List[Dict[str, Any]] = []
    for mode in MODES:
        m = dict(provided.get(mode, {}))
        m.setdefault("mode", mode)
        m.setdefault("label", MODE_LABELS[mode])
        m.setdefault("games", 0)
        m.setdefault("max_games", data.get("max_games", 800))
        m.setdefault("status", "queued")
        m.setdefault("result", None)
        m.setdefault("wall_seconds", 0.0)
        m.setdefault("turns", 0)
        m["chip"] = mode_chip(m)
        modes.append(m)
    data["modes"] = modes
    data["header_status"] = header_status(data)
    data["eta"] = calculate_eta(data, timings)
    data["mode_timings"] = timings
    return data


def format_duration(seconds: Optional[float], default: str = "--") -> str:
    if seconds is None:
        return default
    seconds = max(0.0, float(seconds))
    if seconds < 60:
        return f"{seconds:.0f}s"
    minutes, sec = divmod(int(round(seconds)), 60)
    if minutes < 60:
        return f"{minutes}m {sec:02d}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes:02d}m"


def render_html_with_state(data: Optional[Dict[str, Any]] = None) -> str:
    initial = json.dumps(data or {}, ensure_ascii=False).replace("</", "<\\/")
    html = _HTML_TEMPLATE.replace("__INITIAL_DATA__", initial)
    return html


# --------------------------------------------------------------------------- server
class DashboardServerState:
    def __init__(self, timings_path: Optional[Any] = None):
        self.timings_path = Path(timings_path) if timings_path is not None else DEFAULT_TIMINGS_PATH
        self._lock = threading.Lock()
        self._state: Dict[str, Any] = {}

    def update(self, state: Dict[str, Any]) -> None:
        with self._lock:
            self._state = dict(state or {})

    def record_mode(self, mode: str, games: int, elapsed_seconds: float) -> None:
        with self._lock:
            append_mode_timing(mode, games, elapsed_seconds, path=self.timings_path)

    def api_data(self) -> Dict[str, Any]:
        with self._lock:
            state = dict(self._state)
        return build_api_data(state, timings_path=self.timings_path)


class DashboardHandler(BaseHTTPRequestHandler):
    server_version = "BattlesnakeHarnessDashboard/2"

    def _send_json(self, payload: Dict[str, Any], status: int = 200) -> None:
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            data = self.server.dashboard_state.api_data()
            body = render_html_with_state(data).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif path in ("/favicon.ico", "/favicon.svg"):
            body = FAVICON_SVG.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "image/svg+xml")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif path == "/api/ping":
            self._send_json({"ok": True})
        elif path in ("/api/data", "/api/state"):
            self._send_json(self.server.dashboard_state.api_data())
        else:
            self._send_json({"error": "not found"}, 404)

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        length = int(self.headers.get("Content-Length", "0") or 0)
        try:
            body = json.loads(self.rfile.read(length).decode() or "{}")
        except Exception:
            self._send_json({"ok": False, "error": "bad json"}, 400)
            return
        if path == "/api/update":
            state = body.get("data", body) if isinstance(body, dict) else {}
            self.server.dashboard_state.update(state if isinstance(state, dict) else {})
            self._send_json({"ok": True})
        elif path == "/api/record_mode":
            try:
                self.server.dashboard_state.record_mode(
                    str(body.get("mode")), int(body.get("games", 0)),
                    float(body.get("elapsed_seconds", 0.0)))
                self._send_json({"ok": True})
            except Exception as exc:
                self._send_json({"ok": False, "error": str(exc)}, 400)
        else:
            self._send_json({"error": "not found"}, 404)

    def log_message(self, *args: Any) -> None:
        pass


def start_dashboard_server(state: DashboardServerState, port: int = 8888) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer(("127.0.0.1", port), DashboardHandler)
    server.dashboard_state = state  # type: ignore[attr-defined]
    return server


class DashboardClient:
    def __init__(self, port: int = 8888, timeout: float = 1.0):
        self.port = int(port)
        self.url = f"http://127.0.0.1:{self.port}"
        self.timeout = timeout

    def _post(self, path: str, payload: Dict[str, Any]) -> bool:
        try:
            req = urllib.request.Request(
                self.url + path, data=json.dumps(payload).encode(),
                headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return 200 <= resp.status < 300
        except Exception:
            return False

    def is_running(self) -> bool:
        try:
            with urllib.request.urlopen(self.url + "/api/ping", timeout=0.5) as resp:
                return resp.status == 200
        except Exception:
            return False

    def update(self, state: Dict[str, Any]) -> bool:
        return self._post("/api/update", state)

    def record_mode(self, mode: str, games: int, elapsed_seconds: float) -> bool:
        return self._post("/api/record_mode", {
            "mode": mode, "games": games, "elapsed_seconds": elapsed_seconds})


def ensure_dashboard_running(port: int = 8888, wait_seconds: float = 5.0) -> DashboardClient:
    client = DashboardClient(port=port)
    if client.is_running():
        print(f"  [Dashboard] Connected to active dashboard at http://localhost:{port}")
        return client
    try:
        subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve()), "--port", str(port)],
            cwd=str(HARNESS_DIR), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception as exc:
        print(f"  [!] Could not start dashboard: {exc}")
        return client
    deadline = time.time() + wait_seconds
    while time.time() < deadline:
        if client.is_running():
            print(f"  [Dashboard] Started dashboard at http://localhost:{port}")
            return client
        time.sleep(0.1)
    print(f"  [!] Dashboard did not answer on port {port}")
    return client


# --------------------------------------------------------------------------- HTML/JS
_HTML_TEMPLATE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Battlesnake A/B Test Monitor</title>
<link rel="icon" type="image/svg+xml" href="data:image/svg+xml,<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 100 100'><text x='50' y='50' dominant-baseline='central' text-anchor='middle' font-size='80'>🐍</text></svg>">
<link rel="alternate icon" href="/favicon.ico">
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Outfit:wght@400;500;600;700;800&family=JetBrains+Mono:wght@400;600;700&display=swap" rel="stylesheet">
<style>
  :root {
    --bg-dark: #090d16; --card-bg: rgba(18, 24, 38, 0.75);
    --card-border: rgba(255, 255, 255, 0.08); --text-main: #f3f4f6; --text-muted: #9ca3af;
    --baseline-color: #3b82f6; --variant-color: #10b981; --draw-color: #9ca3af; --danger-color: #ef4444;
    --pipeline-bg: rgba(0, 0, 0, 0.25); --pipeline-panel-bg: rgba(18, 24, 38, 0.65);
    --pipeline-border: rgba(255, 255, 255, 0.08); --pipeline-border-row: rgba(255, 255, 255, 0.04);
    --pipeline-th-bg: rgba(15, 20, 32, 0.95); --pipeline-row-hover: rgba(255, 255, 255, 0.035);
    --pipeline-row-active: rgba(59, 130, 246, 0.08);
    --pipeline-text-main: #f3f4f6; --pipeline-text-muted: #9ca3af;
    --pipeline-green: #10b981; --pipeline-red: #ef4444; --pipeline-amber: #f59e0b;
    --pipeline-blue: #3b82f6; --pipeline-grey: #9ca3af;
    --pipeline-radius-sm: 0.35rem; --pipeline-radius-md: 0.5rem; --pipeline-radius-lg: 0.75rem; --pipeline-radius-pill: 9999px;
    --pipeline-font-mono: 'JetBrains Mono', monospace;
    --pipeline-font-chip: 0.68rem; --pipeline-font-sm: 0.72rem; --pipeline-font-body: 0.86rem;
  }
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body {
    font-family: 'Outfit', sans-serif; background-color: var(--bg-dark);
    background-image:
      radial-gradient(at 15% 15%, rgba(59, 130, 246, 0.12) 0px, transparent 45%),
      radial-gradient(at 85% 85%, rgba(16, 185, 129, 0.12) 0px, transparent 45%);
    background-attachment: fixed; color: var(--text-main); min-height: 100vh; padding: 2rem;
  }
  .container { max-width: 1150px; margin: 0 auto; }
  header { display: flex; justify-content: space-between; align-items: center; margin-bottom: 2rem;
    padding-bottom: 1rem; border-bottom: 1px solid var(--card-border); gap: 1.25rem; flex-wrap: nowrap; }
  .logo-group { display: flex; align-items: center; gap: 0.75rem; min-width: 0; flex: 1; }
  .logo-icon { font-size: 2.2rem; filter: drop-shadow(0 0 12px rgba(16, 185, 129, 0.5)); flex-shrink: 0; }
  .logo-text { min-width: 0; flex: 1; overflow: hidden; }
  h1 { font-size: 1.65rem; font-weight: 800; letter-spacing: -0.02em;
    background: linear-gradient(135deg, #ffffff 0%, #cbd5e1 100%);
    -webkit-background-clip: text; -webkit-text-fill-color: transparent; white-space: nowrap; }
  #headerSubtext { font-size: 0.85rem; color: var(--text-muted); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .header-badges { display: flex; align-items: center; justify-content: flex-end; gap: 0.5rem; flex-wrap: nowrap; flex-shrink: 0; }
  .badge { display: inline-flex; align-items: center; gap: 0.45rem; padding: 0.4rem 0.8rem; border-radius: 9999px;
    font-size: 0.82rem; font-weight: 600; background: var(--card-bg); border: 1px solid var(--card-border);
    backdrop-filter: blur(12px); white-space: nowrap; }
  .status-dot { width: 9px; height: 9px; border-radius: 50%; background-color: var(--variant-color);
    box-shadow: 0 0 10px var(--variant-color); animation: pulse 1.5s infinite; }
  @keyframes pulse { 0%,100% { opacity: 1; } 50% { opacity: 0.4; } }
  .badge-status-idle { border-color: rgba(148,163,184,0.25); color: var(--text-muted); }
  .badge-status-idle .status-dot { background: var(--draw-color); box-shadow: none; animation: none; }
  .badge-status-running { border-color: rgba(56,189,248,0.4); background: rgba(56,189,248,0.1); color: #38bdf8; }
  .badge-status-running .status-dot { background: #38bdf8; box-shadow: 0 0 10px #38bdf8; }
  .badge-status-better { border-color: rgba(16,185,129,0.5); background: rgba(16,185,129,0.15); color: var(--variant-color); font-weight: 700; }
  .badge-status-better .status-dot { background: var(--variant-color); box-shadow: 0 0 10px var(--variant-color); animation: none; }
  .badge-status-equal { border-color: rgba(245,158,11,0.5); background: rgba(245,158,11,0.15); color: #f59e0b; font-weight: 700; }
  .badge-status-equal .status-dot { background: #f59e0b; box-shadow: 0 0 10px #f59e0b; animation: none; }
  .badge-status-worse { border-color: rgba(239,68,68,0.5); background: rgba(239,68,68,0.15); color: var(--danger-color); font-weight: 700; }
  .badge-status-worse .status-dot { background: var(--danger-color); box-shadow: 0 0 10px var(--danger-color); animation: none; }
  .badge-target { font-weight: 700; letter-spacing: 0.03em; font-size: 0.80rem;
    border-color: rgba(245,158,11,0.4); background: rgba(245,158,11,0.15); color: #f59e0b; }
  .banner { border-radius: var(--pipeline-radius-md); padding: 0.85rem 1rem; margin-bottom: 1.25rem; }
  .banner-title { font-size: 1.05rem; font-weight: 800; margin-bottom: 0.35rem; }
  .banner-desc { color: var(--text-muted); font-size: 0.85rem; }
  .header-progress-wrap { width: 100%; height: 3px; background: rgba(255,255,255,0.08);
    border-radius: 2px; overflow: hidden; margin-top: 0.35rem; margin-bottom: 0.65rem; }
  .header-progress-bar { height: 100%; width: 0%; background: linear-gradient(90deg, #3b82f6, var(--variant-color)); transition: width 0.3s ease; }
  .header-stat-line { display: flex; flex-wrap: nowrap; align-items: center; gap: 1.75rem;
    font-family: var(--pipeline-font-mono); font-size: 0.82rem; color: var(--text-muted); margin-bottom: 1.25rem; }
  .header-stat-item { display: inline-flex; align-items: center; gap: 0.45rem; }
  .header-stat-label { font-weight: 700; color: var(--text-muted); letter-spacing: 0.05em; font-size: 0.75rem; }
  .header-stat-val { color: var(--text-main); font-weight: 600; font-size: 0.85rem; }
  .stage-rail-card { background: var(--card-bg); border: 1px solid var(--card-border); border-radius: 1rem;
    padding: 1.25rem 1.5rem; margin-bottom: 1.5rem; backdrop-filter: blur(14px); box-shadow: 0 10px 30px rgba(0,0,0,0.35); }
  .stage-rail-header { display: flex; justify-content: space-between; align-items: center; margin-bottom: 0.85rem; }
  .pipeline-title { font-size: 1.05rem; font-weight: 800; letter-spacing: -0.01em; display: flex; align-items: center; gap: 0.5rem; }
  .pipeline-subtitle { font-size: 0.8rem; font-weight: 600; color: var(--text-muted); font-family: var(--pipeline-font-mono); }
  .stage-rail { display: grid; grid-template-columns: 1fr; gap: 0.5rem; background: rgba(0,0,0,0.45);
    border: 1px solid rgba(255,255,255,0.08); border-radius: 0.75rem; padding: 0.4rem; }
  .stage-segment { display: flex; flex-direction: row; align-items: center; gap: 0.5rem; padding: 0.5rem 0.75rem;
    border-radius: 0.55rem; border: 1px solid transparent; background: rgba(255,255,255,0.02); min-width: 0; }
  .stage-segment.active-running { background: rgba(59,130,246,0.14); border-color: var(--pipeline-blue); box-shadow: 0 0 14px rgba(59,130,246,0.25); }
  .stage-seg-index { display: inline-flex; align-items: center; justify-content: center; width: 20px; height: 20px; border-radius: 50%;
    background: rgba(255,255,255,0.08); font-size: 0.7rem; font-weight: 700; color: var(--text-muted); font-family: var(--pipeline-font-mono); flex-shrink: 0; }
  .stage-seg-info { display: flex; flex-direction: column; gap: 0.15rem; flex: 1; min-width: 0; }
  .stage-seg-name { font-size: 0.84rem; font-weight: 700; color: var(--pipeline-text-main); }
  .stage-seg-duration { font-family: var(--pipeline-font-mono); font-size: 0.72rem; color: var(--text-muted); font-weight: 600; }
  .stage-seg-status { font-size: var(--pipeline-font-chip); font-weight: 800; padding: 0.18rem 0.48rem; border-radius: var(--pipeline-radius-pill);
    text-transform: uppercase; font-family: var(--pipeline-font-mono); letter-spacing: 0.03em; flex-shrink: 0; }
  .stage-detail-panel { margin-top: 1rem; }
  .stage-panel { display: flex; flex-direction: column; background: var(--pipeline-panel-bg); border: 1px solid var(--pipeline-border);
    border-radius: var(--pipeline-radius-lg); padding: 0.75rem 1rem; overflow: hidden; }
  .panel-header { display: flex; justify-content: space-between; align-items: center; margin-bottom: 0.75rem; gap: 1rem; }
  .panel-header-title { font-family: var(--pipeline-font-mono); font-size: 0.88rem; font-weight: 700; color: var(--text-main);
    letter-spacing: 0.06em; text-transform: uppercase; display: flex; align-items: center; gap: 0.5rem; }
  .stage-panel-body { max-height: 260px; overflow-y: auto; }
  .data-table { width: 100%; border-collapse: collapse; font-family: var(--pipeline-font-mono); font-variant-numeric: tabular-nums; }
  .data-table th { background: var(--pipeline-th-bg); color: var(--text-muted); font-size: var(--pipeline-font-sm); font-weight: 700;
    text-transform: uppercase; letter-spacing: 0.05em; padding: 0.6rem 0.75rem; border-bottom: 1px solid var(--card-border);
    position: sticky; top: 0; z-index: 2; text-align: right; white-space: nowrap; }
  .data-table td { padding: 0.6rem 0.75rem; border-bottom: 1px solid var(--pipeline-border-row); font-size: var(--pipeline-font-body);
    vertical-align: middle; text-align: right; white-space: nowrap; }
  .data-table .th-left, .data-table .td-left { text-align: left; }
  .data-table tr:last-child td { border-bottom: none; }
  .data-table tr:hover td { background: var(--pipeline-row-hover); }
  .data-table tr.active-running td { background: var(--pipeline-row-active); }
  .status-chip { display: inline-flex; align-items: center; justify-content: center; min-width: 72px; padding: 0.22rem 0.6rem;
    border-radius: 9999px; font-size: 0.68rem; font-weight: 700; letter-spacing: 0.05em; text-transform: uppercase; border: 1px solid transparent; }
  .status-chip-queued { background: rgba(156,163,175,0.15); color: var(--text-muted); border-color: rgba(156,163,175,0.25); }
  .status-chip-better { background: rgba(16,185,129,0.15); color: var(--pipeline-green); border-color: rgba(16,185,129,0.35); }
  .status-chip-worse { background: rgba(239,68,68,0.15); color: var(--pipeline-red); border-color: rgba(239,68,68,0.35); }
  .status-chip-equal { background: rgba(245,158,11,0.15); color: var(--pipeline-amber); border-color: rgba(245,158,11,0.35); }
  .progress-track { height: 7px; min-width: 110px; background: rgba(255,255,255,0.08); border-radius: 9999px; overflow: hidden; }
  .progress-fill { height: 100%; background: linear-gradient(90deg, #3b82f6, var(--variant-color)); border-radius: 9999px; }
  .mode-name { font-family: 'Outfit', sans-serif; font-weight: 700; font-size: 0.92rem; }
  .mono { font-family: var(--pipeline-font-mono); font-variant-numeric: tabular-nums; }
  #err { color: var(--danger-color); font-size: 0.78rem; font-family: var(--pipeline-font-mono); margin-top: 0.75rem; }
  @media (max-width: 900px) { header { flex-direction: column; align-items: flex-start; gap: 1rem; }
    .header-badges { width: 100%; justify-content: flex-start; flex-wrap: wrap; } }
</style></head><body><div class="container">
<header>
  <div class="logo-group"><span class="logo-icon">🐍</span>
    <div class="logo-text"><h1>Battlesnake A/B Test Monitor</h1>
      <div id="headerSubtext">Testing: Unspecified Experiment</div></div>
  </div>
  <div class="header-badges">
    <div class="badge badge-target" id="targetBadge"><span id="targetText">🎯 PARITY</span></div>
    <div class="badge badge-status-idle" id="statusBadge"><span class="status-dot" id="statusDot"></span><span id="statusText">IDLE</span></div>
  </div>
</header>
<div id="abortedBanner" class="banner" style="display:none; border:2px solid var(--pipeline-amber); background:rgba(245,158,11,0.12);">
  <div class="banner-title" style="color:var(--pipeline-amber);">⚠️ SIMULATION ABORTED</div>
  <div class="banner-desc" id="abortedBannerReason" style="font-weight:600; font-family:var(--pipeline-font-mono); margin-bottom:0.25rem;"></div>
  <div class="banner-desc" id="abortedBannerDetail"></div>
</div>
<div class="header-progress-wrap" id="headerProgressWrap" title="Overall Run Progress"><div class="header-progress-bar" id="headerProgressBar"></div></div>
<div class="header-stat-line" id="headerStatLine">
  <div class="header-stat-item" id="headerStatItemElapsed"><span class="header-stat-label">ELAPSED</span><strong class="header-stat-val" id="headerStatElapsed">--</strong></div>
  <div class="header-stat-item" id="headerStatItemLeft"><span class="header-stat-label">LEFT</span><strong class="header-stat-val" id="headerStatLeft">--</strong></div>
  <div class="header-stat-item" id="headerStatItemRate"><span class="header-stat-label">RATE</span><strong class="header-stat-val" id="headerStatRate">--</strong></div>
  <div class="header-stat-item" id="headerStatItemThreads"><span class="header-stat-label">THREADS</span><strong class="header-stat-val" id="threadsCount">--</strong></div>
</div>
<div class="stage-rail-card" id="pipelineCard">
  <div class="stage-rail-header">
    <span class="pipeline-title">⚡ Validation Pipeline</span>
    <span class="pipeline-subtitle" id="pipelineSubtitle">Self-Play Matrix</span>
  </div>
  <div class="stage-rail" id="stageRail">
    <div class="stage-segment" id="railSegment-self">
      <span class="stage-seg-index">1</span>
      <div class="stage-seg-info"><span class="stage-seg-name">Self-Play Matrix</span><span class="stage-seg-duration" id="railDuration-self">--</span></div>
      <span class="stage-seg-status status-chip status-chip-queued" id="railStatus-self">QUEUED</span>
    </div>
  </div>
  <div class="stage-detail-panel" id="stageDetailPanel">
    <div class="stage-panel" id="matrixCard">
      <div class="panel-header"><div class="panel-header-title"><span>🏁</span><span>Self-Play Multi-Mode Matrix</span></div></div>
      <div class="stage-panel-body" id="matrixTableWrap">
        <table class="data-table live-matrix-table" id="matrixTable">
          <thead><tr>
            <th class="th-left">Mode</th><th>Games</th><th>Var Pts</th><th>Base Pts</th>
            <th>Δ (Delta)</th><th>SD(d)</th><th>Z-Score</th><th>Time</th><th>Status</th>
          </tr></thead>
          <tbody id="matrixTableBody"></tbody>
        </table>
      </div>
    </div>
  </div>
</div>
<div id="err"></div>
</div>
<script>
const MODES=["constrictor","royale","standard"];
const LABELS={constrictor:"Constrictor 4P",royale:"Royale 4P",standard:"Standard 4P"};
function formatDuration(sec,defaultVal='--'){if(sec==null||isNaN(sec)||Number(sec)<0)return defaultVal;const t=Math.round(Number(sec));const h=Math.floor(t/3600),m=Math.floor((t%3600)/60),s=t%60;if(h>0)return `${h}:${String(m).padStart(2,'0')}:${String(s).padStart(2,'0')}`;return `${m}:${String(s).padStart(2,'0')}`;}
function esc(s){return String(s??"").replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));}
function render(data){
  const status=(data.header_status||"IDLE");
  const badge=document.getElementById("statusBadge");badge.className="badge badge-status-"+status.toLowerCase();
  document.getElementById("statusText").textContent=status;
  document.getElementById("headerSubtext").textContent="Testing: "+(data.desc||"Unspecified Experiment");
  document.getElementById("targetText").textContent="🎯 "+(data.target||"PARITY");
  const modes={};(data.modes||[]).forEach(m=>modes[m.mode]=m);
  const eta_by={};((data.eta||{}).breakdown||[]).forEach(b=>eta_by[b.mode]=b);
  const rows=document.getElementById("matrixTableBody");rows.innerHTML="";
  let played=0,planned=0;let worst=null;
  MODES.forEach(mode=>{
    const m=modes[mode]||{games:0,max_games:800,chip:"QUEUED"};
    const chip=(m.chip||"QUEUED");const cls="status-chip status-chip-"+chip.toLowerCase();
    const pct=m.max_games?Math.min(100,100*m.games/m.max_games):0;
    played+=(m.games||0);planned+=(m.max_games||0);
    if(chip==="WORSE")worst=m;
    const eb=eta_by[mode];
    const timeVal=(m.wall_seconds&&m.wall_seconds>0)?m.wall_seconds:(m.status==="running"?m.wall_seconds:null);
    const timeText=timeVal?formatDuration(timeVal):(eb?formatDuration(eb.eta_seconds):"--");
    const mean=(m.mean_d===undefined||m.mean_d===null)?null:Number(m.mean_d);
    const deltaText=mean===null?"--":(mean>=0?"+":"")+mean.toFixed(3);
    const deltaColor=mean===null?"var(--text-muted)":(mean>0.05?"var(--pipeline-green)":(mean<-0.05?"var(--pipeline-red)":"var(--pipeline-amber)"));
    const z=(m.z===undefined||m.z===null)?null:Number(m.z);
    const zText=z===null?"--":(z>=0?"+":"")+z.toFixed(2);
    const zColor=z===null?"var(--text-muted)":(z>=1.645?"var(--pipeline-green)":(z<=-1.645?"var(--pipeline-red)":"var(--pipeline-amber)"));
    const varPts=(m.variant_points===undefined||m.variant_points===null)?"--":Number(m.variant_points).toFixed(2);
    const basePts=(m.baseline_points===undefined||m.baseline_points===null)?"--":Number(m.baseline_points).toFixed(2);
    const sd=(m.sd_d===undefined||m.sd_d===null)?"--":Number(m.sd_d).toFixed(3);
    const tr=document.createElement("tr");
    if(m.status==="running")tr.className="active-running";
    tr.innerHTML=`<td class="td-left"><span class="mode-name">${esc(LABELS[mode])}</span></td>
      <td>${m.games||0} / ${m.max_games||800}</td>
      <td style="color:var(--pipeline-green); font-weight:700;">${varPts}</td>
      <td style="color:var(--baseline-color); font-weight:700;">${basePts}</td>
      <td style="color:${deltaColor}; font-weight:700;">${deltaText}</td>
      <td>${sd}</td><td style="color:${zColor}; font-weight:600;">${zText}</td>
      <td class="muted">${timeText}</td>
      <td><span class="${cls}">${chip}</span></td>`;
    rows.appendChild(tr);
  });
  const totalEta=(data.eta&&data.eta.total_eta_seconds!=null)?data.eta.total_eta_seconds:null;
  document.getElementById("headerProgressBar").style.width=(planned?Math.min(100,100*played/planned):0)+"%";
  document.getElementById("headerStatElapsed").textContent=formatDuration(data.elapsed_seconds);
  document.getElementById("headerStatLeft").textContent=formatDuration(totalEta);
  document.getElementById("threadsCount").textContent=(data.threads!=null?data.threads:"--");
  const active=(data.modes||[]).find(m=>m.status==="running");
  if(active&&active.games>0&&active.wall_seconds>0){document.getElementById("headerStatRate").textContent=(active.games/active.wall_seconds*60).toFixed(1)+" games/min";}
  else{document.getElementById("headerStatRate").textContent="--";}
  document.getElementById("railDuration-self").textContent=formatDuration(data.elapsed_seconds);
  const railChip=(status==="BETTER"||status==="WORSE"||status==="EQUAL")?status:"QUEUED";
  const railStatus=document.getElementById("railStatus-self");
  railStatus.className="stage-seg-status status-chip status-chip-"+railChip.toLowerCase();
  railStatus.textContent=railChip;
  const seg=document.getElementById("railSegment-self");seg.className="stage-segment"+(status==="RUNNING"?" active-running":"");
  document.getElementById("pipelineSubtitle").textContent=data.desc||"Self-Play Matrix";
  const ab=document.getElementById("abortedBanner");
  if(worst||data.verdict==="REVERT"){
    ab.style.display="block";
    const m=worst||{};
    document.getElementById("abortedBannerReason").textContent=(m.mode?LABELS[m.mode]+": ":"")+(m.reason||"Variant worse — run ended.");
    document.getElementById("abortedBannerDetail").textContent="Games: "+played+" / "+planned;
  } else { ab.style.display="none"; }
}
async function poll(){try{const r=await fetch('/api/data',{cache:'no-store'});if(!r.ok)throw new Error(r.status);render(await r.json());document.getElementById('err').textContent='';}
catch(e){document.getElementById('err').textContent='Dashboard disconnected ('+e+')';}}
render(__INITIAL_DATA__);poll();setInterval(poll,1000);
</script></body></html>"""

def main() -> int:
    parser = argparse.ArgumentParser(description="Battlesnake A/B Harness Dashboard")
    parser.add_argument("--port", type=int, default=8888)
    args = parser.parse_args()
    state = DashboardServerState()
    server = start_dashboard_server(state, args.port)
    print(f"[Dashboard] Live dashboard at http://localhost:{args.port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
