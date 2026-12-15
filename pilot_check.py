"""
pilot_check.py - check a base-vs-base pilot against the model used for calibration.

Input: JSON lines, one per finished game. Required keys:
  {"mode": "standard", "variant_points": 1.5, "baseline_points": 2.0}
Optional keys (used when present; the opponent keys are strongly recommended):
  "variant_seat": 0..3, "baseline_seat": 0..3,
  "opponents": ["snake-a", "snake-b"],
  "opponent_points": {"snake-a": 3.0, "snake-b": 0.5},        # placement points of each opponent in the game
  "timeouts": {"variant": 0, "baseline": 1, "snake-a": 3, "snake-b": 0}   # timeouts or errors in the game

The pilot must run the SAME code as variant and baseline (base vs base). Use at least 300 games per mode.

  python pilot_check.py pilot.jsonl

It checks, per mode: bias (mean of d), sd of d against the model for the measured opponent strength,
baseline average points, seat effects, and each opponent's strength against the range the constants were
verified for. Nothing here changes the constants. Resolve every WARN first.
"""
import json
import math
import sys
from collections import defaultdict

# Calibrated and verified range: baseline finishes ahead of ONE opponent 12% to 50% of the time.
# (strength s = ln(1/p - 1); s from 0.0 to 2.0). The selection target is 25% to 45% per snake.
CALIBRATED_AHEAD = (0.12, 0.50)
TARGET_AHEAD = (0.25, 0.45)
TARGET_AVG_AHEAD = (0.30, 0.40)
BASELINE_POINTS_RANGE = (0.9, 1.3)
# sd of d under the model, by opponent strength s (ties 5%)
SD_TABLE = [(0.0, 1.81), (0.2, 1.83), (0.5, 1.83), (1.0, 1.77), (1.5, 1.65), (2.0, 1.51)]
SD_TOLERANCE = 0.10


def mean_sd(x):
    n = len(x)
    m = sum(x) / n
    v = sum((a - m) ** 2 for a in x) / (n - 1) if n > 1 else 0.0
    return m, math.sqrt(v)


def strength_from_ahead(p):
    p = min(max(p, 0.01), 0.99)
    return math.log(1 / p - 1)


def model_sd(s):
    s = min(max(s, SD_TABLE[0][0]), SD_TABLE[-1][0])
    for (s0, v0), (s1, v1) in zip(SD_TABLE, SD_TABLE[1:]):
        if s0 <= s <= s1:
            return v0 + (v1 - v0) * (s - s0) / (s1 - s0)
    return SD_TABLE[-1][1]


def baseline_ahead(games):
    """Per opponent name: (games, share of games where a baseline copy finished ahead; ties count half)."""
    acc = defaultdict(lambda: [0, 0.0])
    for g in games:
        for name, pts in g.get("opponent_points", {}).items():
            a = acc[name]
            a[0] += 1
            # In a base-vs-base pilot both copies are the baseline, so use both (halves the noise).
            for own in (g["baseline_points"], g["variant_points"]):
                a[1] += (1.0 if own > pts else (0.5 if own == pts else 0.0)) / 2
    return {k: (n, w / n) for k, (n, w) in acc.items()}


def main(path):
    games = [json.loads(line) for line in open(path) if line.strip()]
    by_mode = defaultdict(list)
    for g in games:
        by_mode[g["mode"]].append(g)
    flags = 0
    all_d = []
    print(f"{len(games)} games\n")
    for mode, gs in by_mode.items():
        d = [g["variant_points"] - g["baseline_points"] for g in gs]
        all_d += d
        m, sd = mean_sd(d)
        n = len(d)
        print(f"[{mode}] games {n}" + ("   (fewer than 300: results are rough)" if n < 300 else ""))
        z = m / (sd / math.sqrt(n)) if sd > 0 else 0.0
        ok = abs(z) <= 3
        flags += not ok
        print(f"  mean d {m:+.3f}  z {z:+.2f}  {'PASS' if ok else 'WARN: bias. Seat or port effect, or the two snakes are not identical'}")
        ahead = baseline_ahead(gs)
        if ahead:
            rows = []
            for name, (k, p) in sorted(ahead.items()):
                inside = CALIBRATED_AHEAD[0] <= p <= CALIBRATED_AHEAD[1]
                target = TARGET_AHEAD[0] <= p <= TARGET_AHEAD[1]
                flags += not inside
                rows.append((name, k, p, inside, target))
            for name, k, p, inside, target in rows:
                err = 1.96 * math.sqrt(max(p * (1 - p), 1e-9) / k)
                if target:
                    tag = "PASS"
                elif not inside:
                    tag = "WARN: outside the calibrated range. Replace the snake, or recalibrate with --opp"
                else:
                    tag = "note: inside the calibrated range but outside the selection target"
                print(f"  baseline ahead of {name:22s} {p:5.1%} +-{err:.1%} (n={k})  {tag}")
            avg = sum(r[2] for r in rows) / len(rows)
            okavg = TARGET_AVG_AHEAD[0] <= avg <= TARGET_AVG_AHEAD[1]
            print(f"  average over opponents {avg:.1%}  target {TARGET_AVG_AHEAD[0]:.0%}-{TARGET_AVG_AHEAD[1]:.0%}  "
                  f"{'PASS' if okavg else 'note: outside the target'}")
            strengths = sorted({round(strength_from_ahead(r[2]), 2) for r in rows})
            s_mean = sum(strength_from_ahead(r[2]) for r in rows) / len(rows)
            print(f"  implied strengths for ab_calibrate.py:  --opp {','.join(str(s) for s in strengths)}")
            expected = model_sd(s_mean)
        else:
            expected = 1.77
            print("  no opponent_points in the log: opponent strength NOT checked, using sd 1.77")
        ratio = sd / expected
        ok = abs(ratio - 1) <= SD_TOLERANCE
        flags += not ok
        print(f"  sd of d {sd:.2f}  model for these opponents {expected:.2f}  ratio {ratio:.2f}  "
              f"{'PASS' if ok else 'WARN'}  games needed vs model x{ratio ** 2:.2f}")
        bp = sum(g["baseline_points"] for g in gs) / n
        ok = BASELINE_POINTS_RANGE[0] <= bp <= BASELINE_POINTS_RANGE[1]
        flags += not ok
        print(f"  baseline average points {bp:.2f}  target {BASELINE_POINTS_RANGE[0]}-{BASELINE_POINTS_RANGE[1]}  "
              f"{'PASS' if ok else 'WARN: opponents too strong (below) or too weak (above)'}")
        seats = defaultdict(list)
        for g, x in zip(gs, d):
            if "variant_seat" in g:
                seats[g["variant_seat"]].append(x)
        if seats:
            out = []
            for s in sorted(seats):
                mm, ss = mean_sd(seats[s]) if len(seats[s]) > 1 else (seats[s][0], 0)
                zz = mm / (ss / math.sqrt(len(seats[s]))) if ss > 0 else 0.0
                out.append(f"seat {s}: {mm:+.2f} (n={len(seats[s])}, z {zz:+.1f})")
            print("  mean d by variant seat: " + "  ".join(out))
        print()
    to = defaultdict(lambda: [0, 0])
    for g in games:
        for name, k in g.get("timeouts", {}).items():
            to[name][0] += k
            to[name][1] += 1
    if to:
        print("timeouts or errors per game, by snake (informational; games are never dropped):")
        for name, (k, n) in sorted(to.items()):
            print(f"  {name:24s} {k / n:.3f}")
    m, sd = mean_sd(all_d)
    print(f"\nall modes: mean d {m:+.3f}, sd {sd:.2f}. WARN count: {flags}")
    if flags:
        print("Resolve every WARN before you trust the constants. A larger sd means more games, not a looser boundary.")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "pilot.jsonl")
