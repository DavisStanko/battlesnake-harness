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
<title>Battlesnake A/B Harness</title>
<style>
:root{--bg:#0f172a;--card:#111827;--line:#1f2937;--text:#e5e7eb;--muted:#9ca3af;--grey:#6b7280;--red:#ef4444;--green:#22c55e;--amber:#f59e0b;--blue:#38bdf8}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);font:14px/1.4 system-ui,Segoe UI,Roboto,sans-serif}
.wrap{max-width:960px;margin:0 auto;padding:24px}
header{display:flex;align-items:center;gap:12px;flex-wrap:wrap;margin-bottom:18px}
h1{font-size:20px;margin:0} .desc{color:var(--muted);margin-top:4px}
.badge,.chip,.target{display:inline-block;padding:3px 10px;border-radius:999px;font-weight:700;font-size:12px;letter-spacing:.03em}
.target{background:#1e293b;color:var(--blue)} .chip.queued,.badge.idle{background:#374151;color:#d1d5db}
.chip.better,.badge.better{background:rgba(34,197,94,.18);color:var(--green)}
.chip.worse,.badge.worse{background:rgba(239,68,68,.18);color:var(--red)}
.chip.equal,.badge.equal{background:rgba(245,158,11,.18);color:var(--amber)}
.badge.running{background:rgba(56,189,248,.18);color:var(--blue)}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:18px;margin-bottom:18px}
.card h2{margin:0 0 12px;font-size:15px;color:var(--muted);text-transform:uppercase;letter-spacing:.06em}
table{width:100%;border-collapse:collapse}th,td{text-align:left;padding:10px 8px;border-bottom:1px solid var(--line)}
th{font-size:11px;color:var(--muted);text-transform:uppercase;letter-spacing:.05em}
.bar{height:6px;background:#1f2937;border-radius:4px;overflow:hidden;min-width:100px}.bar>i{display:block;height:100%;background:var(--blue)}
.meta{font-variant-numeric:tabular-nums;color:var(--muted)} .stat{font-variant-numeric:tabular-nums}
.footer{color:var(--muted);font-size:12px;display:flex;gap:18px;flex-wrap:wrap}
#err{color:var(--red);font-size:12px}
</style></head><body><div class="wrap">
<header><div><h1 id="title">Battlesnake A/B Harness</h1><div class="desc" id="desc">Idle</div></div>
<span class="badge idle" id="status">IDLE</span><span class="target" id="target">TARGET: PARITY</span></header>
<div class="card"><h2>Self-Play Matrix</h2>
<table><thead><tr><th>Mode</th><th>Status</th><th>Games</th><th>Progress</th><th>Mean d</th><th>z</th><th>Result</th><th>ETA</th></tr></thead>
<tbody id="rows"></tbody></table></div>
<div class="footer"><span id="elapsed">Elapsed --</span><span id="eta">Total ETA --</span><span id="speed"></span></div>
<div id="err"></div></div>
<script>
const MODES=["constrictor","royale","standard"];
const LABELS={constrictor:"Constrictor 4P",royale:"Royale 4P",standard:"Standard 4P"};
function fmt(sec){if(sec===null||sec===undefined)return "--";sec=Math.max(0,Number(sec)); if(sec<60)return Math.round(sec)+"s"; const m=Math.floor(sec/60),s=Math.round(sec%60); if(m<60)return m+"m "+String(s).padStart(2,"0")+"s"; const h=Math.floor(m/60); return h+"h "+String(m%60).padStart(2,"0")+"m";}
function esc(s){return String(s??"").replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));}
function render(data){
  const status=data.header_status||"IDLE";
  const badge=document.getElementById("status"); badge.textContent=status; badge.className="badge "+status.toLowerCase();
  document.getElementById("desc").textContent=data.desc||"Idle";
  document.getElementById("target").textContent="TARGET: "+(data.target||"PARITY");
  const modes={}; (data.modes||[]).forEach(m=>modes[m.mode]=m);
  const eta_by={}; ((data.eta||{}).breakdown||[]).forEach(b=>eta_by[b.mode]=b);
  const rows=document.getElementById("rows"); rows.innerHTML="";
  MODES.forEach(mode=>{
    const m=modes[mode]||{games:0,max_games:800,chip:"QUEUED"};
    const chip=(m.chip||"QUEUED"); const pct=m.max_games?Math.min(100,100*m.games/m.max_games):0;
    const eb=eta_by[mode]; const eta=eb?fmt(eb.eta_seconds):"--";
    const tr=document.createElement("tr");
    tr.innerHTML=`<td>${esc(LABELS[mode])}</td><td><span class="chip ${chip.toLowerCase()}">${chip}</span></td>
      <td class="stat">${m.games||0}/${m.max_games||800}</td><td><div class="bar"><i style="width:${pct}%"></i></div></td>
      <td class="stat">${m.mean_d===undefined||m.mean_d===null?"--":Number(m.mean_d).toFixed(3)}</td>
      <td class="stat">${m.z===undefined||m.z===null?"--":Number(m.z).toFixed(2)}</td>
      <td>${esc(m.reason||m.result||"")}</td><td class="stat">${eta}</td>`;
    rows.appendChild(tr);
  });
  document.getElementById("elapsed").textContent="Elapsed "+fmt(data.elapsed_seconds);
  document.getElementById("eta").textContent="Total ETA "+((data.eta&&data.eta.total_eta_seconds!=null)?fmt(data.eta.total_eta_seconds):"--");
  const active=(data.modes||[]).find(m=>m.status==="running");
  document.getElementById("speed").textContent=active&&active.games>0&&active.wall_seconds?"Pace "+fmt(active.wall_seconds/active.games)+"/game":"";
}
async function poll(){try{const r=await fetch('/api/data',{cache:'no-store'}); if(!r.ok) throw new Error(r.status); render(await r.json()); document.getElementById('err').textContent='';}
catch(e){document.getElementById('err').textContent='Dashboard disconnected ('+e+')';}}
render(__INITIAL_DATA__); poll(); setInterval(poll,1000);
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
