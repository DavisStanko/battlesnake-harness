"""
ab_decision.py - reference decision logic for the merged A/B test.

GAME FORMAT
  Four snakes in one game: variant V, baseline B and two strong external snakes.
  Modes: constrictor, royale, standard. No duel. No separate pool stage.

PER-GAME STATISTIC
  d = P_V - P_B          P = placement points 3/2/1/0 for 1st..4th, ties split evenly.
  Range of d is [-3, +3]. Under "variant == baseline" the mean of d is 0.

DECISION RULE (per mode, checked after every game from MIN_GAMES)
  z_n = S_n / (s_n * sqrt(n))             S_n = sum of d, s_n = sample sd (n-1 divisor)
  REVERT  when z_n <= -b_worse(n)          b_worse(n) = c * sqrt(MAX_GAMES / n)
  PASS    otherwise, once the WORSE boundary can no longer be crossed (seal) or MAX_GAMES is reached.
  Because b(n) * sqrt(n) is constant, this is the same as  S_n <= -K * s_n with K = c * sqrt(MAX_GAMES).

RUN LOGIC
  Modes run in order. The first REGRESSION ends the run with verdict REVERT.
  Every mode asks "worse or not?". The run verdict is KEEP iff no mode regresses.

SEAL (early exit that never changes a verdict)
  A mode stops early when no completion of its remaining games can cross the WORSE boundary.
  Proven with the value range and the fact that the sum of squared deviations never decreases
  when games are added.

CONSTANTS come from `ab_calibrate.py calibrate` / `grid` and are verified with `verify`.
Do not edit them by hand.
"""
from __future__ import annotations

import math
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple

MAX_GAMES = 400
MIN_GAMES = 30
C_WORSE = 2.70           # calibrated and verified, see README "Constants". Do not edit by hand.
THEORY_VAR = 3.0         # fallback variance of d when the sample variance is ~0 (never in practice)
D_LO, D_HI = -3.0, 3.0

MODES: List[str] = ["constrictor", "royale", "standard"]


# ----------------------------------------------------------------------------- scoring helpers
def placement_points(ranks: Sequence[int]) -> List[float]:
    """Points for each snake from its finishing rank (1 = best). Equal ranks are ties.

    Four snakes: 1st 3, 2nd 2, 3rd 1, 4th 0. A tie shares the average of the places it covers:
    a two-way tie for 1st -> 2.5 each, a three-way tie for 1st -> 2.0 each, a two-way tie for 2nd -> 1.5 each.
    Ranks may be given as 1,1,3,4 (competition ranking) or 1,1,2,3; only equality matters, plus order.
    """
    order = sorted(range(len(ranks)), key=lambda i: ranks[i])
    pts = [0.0] * len(ranks)
    pos = 0
    while pos < len(order):
        end = pos
        while end + 1 < len(order) and ranks[order[end + 1]] == ranks[order[pos]]:
            end += 1
        places = range(pos, end + 1)                      # 0-based places covered by the tie
        avg = sum((len(ranks) - 1 - p) for p in places) / len(places)
        for p in places:
            pts[order[p]] = avg
        pos = end + 1
    return pts


def game_d(points_variant: float, points_baseline: float) -> float:
    return points_variant - points_baseline


# ----------------------------------------------------------------------------- statistics
def boundary(n: int, c: float, max_games: int = MAX_GAMES) -> float:
    return c * math.sqrt(max_games / n)


def barrier(c: float, max_games: int = MAX_GAMES) -> float:
    """K = b(n) * sqrt(n)."""
    return c * math.sqrt(max_games)


def sample_z(n: int, s: float, ss: float) -> Tuple[float, float]:
    """z of the mean of n values (sum s, sum of squares ss). Returns (z, SSdev)."""
    mean = s / n
    ssdev = max(ss - s * s / n, 0.0)
    se = math.sqrt(ssdev / (n - 1) / n) if n > 1 else 0.0
    if se < 1e-6 and abs(mean) > 1e-6:
        se = math.sqrt(THEORY_VAR / n)
    z = mean / se if se > 1e-6 else 0.0
    return z, ssdev


def no_worse_possible(n: int, s: float, ssdev: float, max_games: int, k_worse: float,
                      lo: float = D_LO) -> bool:
    """True when no completion of remaining games can cross the WORSE boundary.

    For any completion and any n' in (n, max_games]:
      S_n' >= s + (n'-n)*lo,   s_n' >= sqrt(ssdev / (n'-1)).
    Both bounds are monotone in n', so n' = max_games covers all later games.
    """
    r = max_games - n
    s_lb = math.sqrt(ssdev / (max_games - 1))
    return s + r * lo + k_worse * s_lb > 0.0


class ModeMonitor:
    """One mode. Call update(d) after every game. Returns None, or (result, reason).

    result: PASS or REGRESSION.
    """

    def __init__(self, c_worse: float = C_WORSE, max_games: int = MAX_GAMES,
                 min_games: int = MIN_GAMES, use_seal: bool = True):
        self.c_worse = c_worse
        self.max_games, self.min_games = max_games, min_games
        self.use_seal = use_seal
        self.n = 0
        self.s = 0.0
        self.ss = 0.0

    def update(self, d: float) -> Optional[Tuple[str, str]]:
        self.n += 1
        self.s += d
        self.ss += d * d
        n = self.n
        if n < self.min_games:
            return None
        z, ssdev = sample_z(n, self.s, self.ss)
        bw = boundary(n, self.c_worse, self.max_games)
        if z <= -bw:
            return "REGRESSION", f"z={z:+.2f} <= -{bw:.2f} at game {n}"
        if n >= self.max_games:
            return "PASS", f"no regression in {n} games (z={z:+.2f})"
        if self.use_seal and no_worse_possible(
            n, self.s, ssdev, self.max_games, barrier(self.c_worse, self.max_games)
        ):
            return "PASS", f"sealed at game {n}: no regression crossing possible"
        return None


def run_ab_test(source: Callable[[str], Iterable[float]],
                c_worse: float = C_WORSE, max_games: int = MAX_GAMES,
                use_seal: bool = True,
                modes: Sequence[str] = MODES) -> Dict:
    """Run modes in order. `source(mode)` yields d per game. First REGRESSION ends the run."""
    results: Dict[str, str] = {}
    total = 0
    for mode in modes:
        mon = ModeMonitor(c_worse=c_worse, max_games=max_games, use_seal=use_seal)
        it = iter(source(mode))
        res = None
        while res is None:
            res = mon.update(next(it))
        total += mon.n
        results[mode] = res[0]
        if res[0] == "REGRESSION":
            return dict(verdict="REVERT", mode=mode, games=total, modes=results)
    return dict(verdict="KEEP", mode=None, games=total, modes=results)


if __name__ == "__main__":
    # tiny self-check of the scoring helper (matches the point rules in the README)
    assert placement_points([1, 2, 3, 4]) == [3, 2, 1, 0]
    assert placement_points([1, 1, 3, 4]) == [2.5, 2.5, 1, 0]
    assert placement_points([1, 1, 1, 4]) == [2, 2, 2, 0]
    assert placement_points([1, 2, 2, 4]) == [3, 1.5, 1.5, 0]
    assert placement_points([1, 1, 1, 1]) == [1.5, 1.5, 1.5, 1.5]
    assert placement_points([1, 2, 3, 3]) == [3, 2, 0.5, 0.5]
    print("placement_points OK")
