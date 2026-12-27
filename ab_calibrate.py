"""
ab_calibrate.py - simulate, calibrate and verify the merged A/B test (variant, baseline, 2 strong snakes).

  python ab_calibrate.py selftest                         # scalar code == vector code, seal is verdict-neutral
  python ab_calibrate.py calibrate --alpha 0.025          # find C_BETTER, C_WORSE for one scenario
  python ab_calibrate.py grid --scenarios 0,1,2           # calibrate several scenarios, results go to grid_results.json
  python ab_calibrate.py grid --summary                   # constants that hold across all scenarios run so far
  python ab_calibrate.py verify --cb 2.6 --cw 2.6 --R 100000   # PASS/FAIL vs alpha (whole procedure, chunked)
  python ab_calibrate.py report --cb 2.6 --cw 2.6         # power table and expected games

MODEL (stand-in for real snakes; replace with pilot data, see README "Pilot"):
  Plackett-Luce finishing order. Log-strength: baseline 0, variant `delta`, each strong opponent drawn
  from --opp (default 1.0). Ties: per-mode chance for each pair of neighbouring places (--ties).
  Opponent strength 1.0 means the baseline finishes ahead of one such snake 27% of the time.
"""
from __future__ import annotations

import argparse
import json
import math
import os

import numpy as np

import ab_decision as ab

MAXG = ab.MAX_GAMES
MODES = ab.MODES
Q4_BY_MODE = dict(constrictor=0.067, royale=0.0, standard=0.05)
OPP = [1.0]


def _tie_table():
    pts = [3, 2, 1, 0]
    t = np.zeros((8, 4))
    for cfg in range(8):
        tie = [(cfg >> 2) & 1, (cfg >> 1) & 1, cfg & 1]
        for p in range(4):
            lo = p
            while lo > 0 and tie[lo - 1]:
                lo -= 1
            hi = p
            while hi < 3 and tie[hi]:
                hi += 1
            t[cfg, p] = np.mean(pts[lo:hi + 1])
    return t


TIE_TABLE = _tie_table()

SCENARIOS = [
    ("base: opponents 1.0, ties 6.7/0/5.0", dict(opp=[1.0], ties=dict(constrictor=.067, royale=0.0, standard=.05))),
    ("weaker opponents 0.5", dict(opp=[0.5], ties=dict(constrictor=.067, royale=0.0, standard=.05))),
    ("stronger opponents 1.5", dict(opp=[1.5], ties=dict(constrictor=.067, royale=0.0, standard=.05))),
    ("very strong opponents 2.0", dict(opp=[2.0], ties=dict(constrictor=.067, royale=0.0, standard=.05))),
    ("mixed opponents 0.5/1.0/1.5", dict(opp=[0.5, 1.0, 1.5], ties=dict(constrictor=.067, royale=0.0, standard=.05))),
    ("no ties", dict(opp=[1.0], ties=dict(constrictor=0.0, royale=0.0, standard=0.0))),
    ("high ties 15/10/15", dict(opp=[1.0], ties=dict(constrictor=.15, royale=.10, standard=.15))),
]


def set_scenario(sc):
    global OPP
    OPP = list(sc["opp"])
    Q4_BY_MODE.update(sc["ties"])


# ----------------------------------------------------------------------------- generator
def gen_d(mode, delta, rng, r, n):
    """d = P_V - P_B for r runs of n games."""
    g = rng.gumbel(size=(r, n, 4))
    g[..., 0] += delta
    if len(OPP) == 1:
        g[..., 2:] += OPP[0]
    else:
        g[..., 2:] += rng.choice(np.array(OPP), size=(r, n, 2))
    posV = (g > g[..., [0]]).sum(-1)
    posB = (g > g[..., [1]]).sum(-1)
    tie = rng.random((r, n, 3)) < Q4_BY_MODE[mode]
    cfg = tie[..., 0] * 4 + tie[..., 1] * 2 + tie[..., 2]
    return TIE_TABLE[cfg, posV] - TIE_TABLE[cfg, posB]


def points_gain(delta, R=400000, seed=1):
    """(variant points gain, baseline points change, mean d) per game for strength delta (standard mode)."""
    rng = np.random.default_rng(seed)
    g = rng.gumbel(size=(R, 4))
    g[:, 2:] += rng.choice(np.array(OPP), size=(R, 2))
    g0 = g.copy()
    g[:, 0] += delta
    out = []
    for gg in (g0, g):
        pV = (gg > gg[:, [0]]).sum(-1)
        pB = (gg > gg[:, [1]]).sum(-1)
        tie = rng.random((R, 3)) < Q4_BY_MODE["standard"]
        cfg = tie[:, 0] * 4 + tie[:, 1] * 2 + tie[:, 2]
        out.append((TIE_TABLE[cfg, pV].mean(), TIE_TABLE[cfg, pB].mean()))
    return out[1][0] - out[0][0], out[1][1] - out[0][1], (out[1][0] - out[1][1])


# ----------------------------------------------------------------------------- path statistics
class Paths:
    """z (and optional seal state) after every game n = MIN_GAMES .. N, for R independent runs of one mode."""

    def __init__(self, N, n_vec, z, S=None, ssdev=None):
        self.N, self.n_vec, self.z, self.S, self.ssdev = N, n_vec, z, S, ssdev
        self.L = len(n_vec)

    @staticmethod
    def from_values(d, N, keep_state=False, compact=False):
        v = np.asarray(d, dtype=np.float64)[:, :N]
        n = np.arange(1, N + 1, dtype=np.float64)
        i0 = min(ab.MIN_GAMES, N) - 1
        S = v.cumsum(1)
        ss = (v * v).cumsum(1)
        ssdev = np.maximum(ss - S * S / n, 0.0)
        se = np.sqrt(ssdev / np.maximum(n - 1, 1) / n)
        mean = S / n
        se = np.where((se < 1e-6) & (np.abs(mean) > 1e-6), np.sqrt(ab.THEORY_VAR / n), se)
        with np.errstate(all="ignore"):
            z = np.where(se > 1e-6, mean / se, 0.0)
        z = z[:, i0:]
        if compact:
            z = z.astype(np.float32)
        return Paths(N, n[i0:], z, S[:, i0:] if keep_state else None, ssdev[:, i0:] if keep_state else None)

    @staticmethod
    def concat(parts):
        p0 = parts[0]
        kw = {k: (np.concatenate([getattr(p, k) for p in parts]) if getattr(p0, k) is not None else None)
              for k in ("z", "S", "ssdev")}
        return Paths(p0.N, p0.n_vec, **kw)

    def n_at(self, idx):
        return self.n_vec[np.minimum(idx, self.L - 1)]

    def first_cross(self, cb, cw):
        root = np.sqrt(self.N / self.n_vec)
        worse = self.z <= -(cw * root)[None, :]
        better = self.z >= (cb * root)[None, :]
        iw = np.where(worse.any(1), worse.argmax(1), self.L)
        ib = np.where(better.any(1), better.argmax(1), self.L)
        out = np.where(ib < iw, 1, np.where(iw < ib, -1, 0))
        return out, np.minimum(ib, iw)

    def seal_idx(self, cb, cw, need_better, is_last_mode=False):
        N = self.N
        r = N - self.n_vec
        kb, kw = ab.barrier(cb, N), ab.barrier(cw, N)
        s_lb = np.sqrt(self.ssdev / (N - 1))
        no_worse = self.S + r * ab.D_LO + kw * s_lb > 0.0
        no_better = self.S + r * ab.D_HI - kb * s_lb < 0.0
        sealed = (no_worse & (no_better | ~need_better[:, None])).copy()
        if is_last_mode:
            sealed |= no_better & need_better[:, None]
        sealed[:, -1] = False
        return np.where(sealed.any(1), sealed.argmax(1), self.L)


def build_world(R, seed, deltas=None, N=None, keep_state=False, compact=False, chunk=2000):
    N = MAXG if N is None else N
    deltas = deltas or {}
    rng = np.random.default_rng(seed)
    world = dict(R=R, N=N)
    for m in MODES:
        parts = []
        for i in range(0, R, chunk):
            d = gen_d(m, deltas.get(m, 0.0), rng, min(chunk, R - i), N)
            parts.append(Paths.from_values(d, N, keep_state, compact))
        world[m] = Paths.concat(parts)
    return world


def evaluate(world, cb, cw, target="IMPROVEMENT", use_seal=False):
    R = world["R"]
    target = target.upper()
    saw = np.zeros(R, bool)
    outs, stops = [], []
    viol = 0
    for mode_idx, m in enumerate(MODES):
        P = world[m]
        out, ic = P.first_cross(cb, cw)
        idx = ic
        if use_seal:
            need = (~saw) if target == "IMPROVEMENT" else np.zeros(R, bool)
            isl = P.seal_idx(cb, cw, need, is_last_mode=(mode_idx == len(MODES) - 1))
            sf = isl < ic
            viol += int(((out == -1) & sf & ~need).sum() + ((out == 1) & sf & need).sum())
            out = np.where(sf, 0, out)
            idx = np.minimum(ic, isl)
        saw = saw | (out == 1)
        outs.append(out)
        stops.append(P.n_at(idx))
    revert = np.zeros(R, bool)
    for o in outs:
        revert |= o == -1
    keep = (~revert) & saw if target == "IMPROVEMENT" else np.zeros(R, bool)
    alive = np.ones(R, bool)
    games = np.zeros(R)
    for o, s in zip(outs, stops):
        games += np.where(alive, s, 0)
        alive &= o != -1
    return dict(keep=keep, revert=revert, games=games, viol=viol, outs=outs)


def bisect(pred, lo=1.8, hi=5.0, steps=14):
    for _ in range(steps):
        mid = (lo + hi) / 2
        if pred(mid):
            hi = mid
        else:
            lo = mid
    return hi


def calibrate(world, alpha, iters=3):
    rate = alpha * 0.95            # margin for Monte Carlo noise
    cb = cw = 2.6
    for _ in range(iters):
        cw = bisect(lambda c: evaluate(world, cb, c)["revert"].mean() <= rate)
        cb = bisect(lambda c: evaluate(world, c, cw)["keep"].mean() <= rate)
    return cb, cw


def ci(p, R):
    return 1.96 * math.sqrt(max(p * (1 - p), 1e-12) / R)


def verify(cb, cw, R, alpha, seed, chunk=5000):
    """Whole procedure, variant == baseline, chunked so memory stays small."""
    nk = nr = done = 0
    games = 0.0
    while done < R:
        r = min(chunk, R - done)
        w = build_world(r, seed + done, compact=True)
        e = evaluate(w, cb, cw)
        nk += int(e["keep"].sum())
        nr += int(e["revert"].sum())
        done += r
    ok = True
    for name, k in (("false IMPROVEMENT", nk), ("false REVERT", nr)):
        p = k / R
        hi = p + ci(p, R)
        ok &= hi <= alpha
        print(f"{name}: {p:.4f} +-{ci(p, R):.4f}  upper {hi:.4f}  limit {alpha}  {'PASS' if hi <= alpha else 'FAIL'}")
    print(f"c_better {cb}  c_worse {cw}  games per mode {MAXG}  runs {R}  opp {OPP}  ->  {'PASS' if ok else 'FAIL'}"
          + ("" if R >= 100000 else "   (use --R 100000 or more for the final check)"))
    return ok


# ----------------------------------------------------------------------------- tests
def selftest(R=300, seed=5):
    rng = np.random.default_rng(seed)
    cb = cw = 2.5
    raw = {m: gen_d(m, 0.12 if m == "standard" else 0.0, rng, R, MAXG) for m in MODES}
    world = dict(R=R, N=MAXG)
    for m in MODES:
        world[m] = Paths.from_values(raw[m], MAXG, True)
    for target in ("IMPROVEMENT", "PARITY"):
        for seal in (False, True):
            ev = evaluate(world, cb, cw, target, use_seal=seal)
            bad = 0
            for i in range(R):
                res = ab.run_ab_test(target, lambda m, i=i: raw[m][i], cb, cw, MAXG, seal)
                v = "REVERT" if ev["revert"][i] else ("KEEP" if ev["keep"][i] else "PARITY")
                bad += not (res["verdict"] == v and res["games"] == ev["games"][i])
            print(f"scalar vs vector  target={target:11s} seal={seal!s:5s} mismatches {bad}/{R}   seal violations {ev['viol']}")
    w2 = build_world(4000, 11, deltas={"standard": 0.15}, keep_state=True)
    for target in ("IMPROVEMENT", "PARITY"):
        a = evaluate(w2, cb, cw, target, use_seal=False)
        b = evaluate(w2, cb, cw, target, use_seal=True)
        if target == "IMPROVEMENT":
            # Both REVERT and PARITY reject an IMPROVEMENT run; only KEEP vs
            # rejected is part of the run decision.
            diff = int((a["keep"] != b["keep"]).sum())
        else:
            diff = int((a["revert"] != b["revert"]).sum())
        print(f"seal neutrality   target={target:11s} decision differences {diff}/4000   seal violations {b['viol']}"
              f"   games {a['games'].mean():.0f} -> {b['games'].mean():.0f}")
    adversarial_test()
    print("placement points helper:", end=" ")
    import subprocess, sys
    subprocess.run([sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "ab_decision.py")])


def adversarial_test(trials=30000, seed=3):
    rng = np.random.default_rng(seed)
    N = MAXG
    lo, hi = ab.D_LO, ab.D_HI
    cover = dict(worse=0, better=0)
    viol = 0
    for _ in range(trials):
        n0 = int(rng.integers(30, N))
        r = N - n0
        grid = np.linspace(lo, hi, 13)
        w = rng.dirichlet(np.ones(13) * rng.choice([0.2, 1.0, 5.0]))
        pre = rng.choice(grid, size=n0, p=w)
        cb, cw = rng.uniform(2.0, 3.4, 2)
        S0, ss0 = pre.sum(), (pre ** 2).sum()
        ssdev = max(ss0 - S0 * S0 / n0, 0.0)
        nw, nb = ab.no_cross(n0, S0, ssdev, N, ab.barrier(cb, N), ab.barrier(cw, N))
        if not (nw or nb):
            continue
        k = int(rng.integers(0, r + 1))
        comps = np.array([np.full(r, lo), np.full(r, hi), np.full(r, S0 / n0),
                          np.r_[np.full(k, lo), np.full(r - k, hi)], np.r_[np.full(k, hi), np.full(r - k, lo)],
                          rng.choice([lo, hi], size=r), rng.uniform(lo, hi, size=r)])
        n = n0 + np.arange(1, r + 1)
        S = S0 + comps.cumsum(1)
        ss = ss0 + (comps ** 2).cumsum(1)
        sd = np.maximum(ss - S * S / n, 0.0)
        se = np.sqrt(sd / (n - 1) / n)
        mean = S / n
        se = np.where((se < 1e-6) & (np.abs(mean) > 1e-6), np.sqrt(ab.THEORY_VAR / n), se)
        with np.errstate(all="ignore"):
            z = np.where(se > 1e-6, mean / se, 0.0)
        if nw:
            cover["worse"] += 1
            viol += int((z <= -cw * np.sqrt(N / n)).any())
        if nb:
            cover["better"] += 1
            viol += int((z >= cb * np.sqrt(N / n)).any())
    print(f"adversarial seal  sealed prefixes tested: worse {cover['worse']}, better {cover['better']}   violations {viol}")


# ----------------------------------------------------------------------------- reports
def report(cb, cw, R, seed):
    print(f"c_better {cb}  c_worse {cw}  games per mode {MAXG}  opp {OPP}  ties {Q4_BY_MODE}")
    w = build_world(R, seed, keep_state=True, compact=True)
    for target in ("IMPROVEMENT", "PARITY"):
        e = evaluate(w, cb, cw, target, use_seal=True)
        line = f"  null variant   {target:11s} P(REVERT) {e['revert'].mean():.3f}"
        if target == "IMPROVEMENT":
            line += f"  P(KEEP) {e['keep'].mean():.3f}"
        print(line + f"  games {e['games'].mean():.0f} of {len(MODES) * MAXG}")
    print("  one mode better or worse (standard mode). 'gain' = change in the variant's average points per game")
    for delta in (0.10, 0.15, 0.25, 0.35, -0.15, -0.30):
        gain, _, dmean = points_gain(delta)
        w = build_world(R, seed + 1, deltas={"standard": delta}, keep_state=True, compact=True)
        e = evaluate(w, cb, cw, "IMPROVEMENT", use_seal=True)
        if delta > 0:
            print(f"  delta {delta:+.2f} gain {gain:+.2f} pts (d {dmean:+.2f}): P(KEEP) {e['keep'].mean():.2f}"
                  f"  P(REVERT) {e['revert'].mean():.3f}  games {e['games'].mean():.0f}")
        else:
            print(f"  delta {delta:+.2f} gain {gain:+.2f} pts (d {dmean:+.2f}): P(REVERT) {e['revert'].mean():.2f}"
                  f"  games {e['games'].mean():.0f}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["selftest", "calibrate", "grid", "verify", "report"])
    ap.add_argument("--alpha", type=float, default=0.025)
    ap.add_argument("--cb", type=float, default=ab.C_BETTER)
    ap.add_argument("--cw", type=float, default=ab.C_WORSE)
    ap.add_argument("--R", type=int, default=None)
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--games", type=int, default=None, help="MAX_GAMES per mode for this calculation (default: ab_decision.MAX_GAMES)")
    ap.add_argument("--opp", default=None, help="strong opponent log-strengths, e.g. 1.0 or 0.5,1.0,1.5")
    ap.add_argument("--ties", default=None, help="constrictor=0.067,royale=0,standard=0.05")
    ap.add_argument("--scenarios", default=None, help="indexes for grid, e.g. 0,1,2")
    ap.add_argument("--summary", action="store_true")
    ap.add_argument("--out", default="grid_results.json")
    a = ap.parse_args()
    global OPP, MAXG
    if a.games:
        MAXG = a.games
        ab.MAX_GAMES = a.games
    if a.opp:
        OPP = [float(x) for x in a.opp.split(",")]
    if a.ties:
        Q4_BY_MODE.update({k: float(v) for k, v in (kv.split("=") for kv in a.ties.split(","))})
    if a.cmd == "selftest":
        selftest()
    elif a.cmd == "calibrate":
        R = a.R or 30000
        w = build_world(R, a.seed, compact=True)
        cb, cw = calibrate(w, a.alpha)
        print(f"calibrated on {R} runs, alpha {a.alpha}: c_better {cb:.3f}  c_worse {cw:.3f}   (opp {OPP})")
    elif a.cmd == "verify":
        verify(a.cb, a.cw, a.R or 100000, a.alpha, a.seed)
    elif a.cmd == "report":
        report(a.cb, a.cw, a.R or 8000, a.seed)
    elif a.cmd == "grid":
        res = json.load(open(a.out)) if os.path.exists(a.out) else {}
        if a.summary:
            if not res:
                print("no results yet")
                return
            for name, v in res.items():
                print(f"{name:40s} c_better {v['cb']:.3f}  c_worse {v['cw']:.3f}")
            cbs = [v["cb"] for v in res.values()]
            cws = [v["cw"] for v in res.values()]
            print(f"\nacross {len(res)} scenarios: c_better {min(cbs):.2f}..{max(cbs):.2f}   c_worse {min(cws):.2f}..{max(cws):.2f}")
            print(f"constants that hold every scenario (alpha {list(res.values())[0]['alpha']}): "
                  f"c_better {max(cbs):.2f}  c_worse {max(cws):.2f}")
            return
        idx = [int(x) for x in a.scenarios.split(",")] if a.scenarios else range(len(SCENARIOS))
        for i in idx:
            name, sc = SCENARIOS[i]
            set_scenario(sc)
            w = build_world(a.R or 30000, a.seed + i, compact=True)
            cb, cw = calibrate(w, a.alpha)
            res[name] = dict(cb=cb, cw=cw, alpha=a.alpha, opp=sc["opp"], ties=sc["ties"])
            json.dump(res, open(a.out, "w"), indent=1)
            print(f"{name:40s} c_better {cb:.3f}  c_worse {cw:.3f}", flush=True)


if __name__ == "__main__":
    main()
