# Battlesnake A/B Testing Harness

Statistically rigorous A/B testing harness and in-process simulation engine for Battlesnake AI strategies.

![Battlesnake A/B Test Dashboard](assets/dashboard.png)

> **Status.** This file is the target design and the statistical standard. If the code differs, fix the code, or recalibrate and update the numbers here. Do not leave them out of step.
>
> Changing or reviewing the test logic? Read [Statistical soundness](#statistical-soundness-reference-for-agents-and-reviewers) first. It has the numbers and the pass criteria.

## Overview

- **One stage, three modes.** Every game has four snakes: the variant, the baseline, and two strong external snakes. The modes are Constrictor, Royale and Standard. There is no duel and no separate pool stage.
- **One number per game.** `d = variant points - baseline points` in the same game. The variant and the baseline always face the same opponents on the same board.
- **Stated error rates.** For a variant that is identical to the baseline, a run gives a false IMPROVEMENT at most 2.5% of the time and a false REVERT at most 2.5% of the time. See [Goals and guarantees](#goals-and-guarantees).
- **Sequential testing with a moving boundary.** Results are checked after every game from game 30. The evidence bar starts very high and falls smoothly to one final threshold at game 800. See [Statistics](#statistics).
- **Target-driven questions.** Every run declares a target (IMPROVEMENT or PARITY). The target decides which question each mode asks.
- **Early exit that never changes a verdict.** A proven seal stops a mode when no future game can change what the run needs.
- **Live web dashboard** with persistent per-mode timing history and total-run ETA.

## Statistical soundness: reference for agents and reviewers

Read this section before you change or review any test logic (`ab_test.py`, the decision code, the seal, thresholds, game counts, scoring, opponents). Use it when asked to "make sure it is statistically sound". The numbers below are the standard. Do not guess new numbers.

### Reference numbers

| Item | Value |
| :--- | :--- |
| Game | variant, baseline, 2 strong external snakes; modes constrictor, royale, standard |
| Per-game statistic | `d = P_variant - P_baseline`, points 3/2/1/0, ties split evenly, range -3 to +3 |
| Games | `MAX_GAMES` 800 per mode (2,400 per run at most), `MIN_GAMES` 30 |
| Checks | after every game from game 30, one boundary shape |
| Boundary | `b(n) = c * sqrt(800 / n)`, `C_BETTER = 2.70`, `C_WORSE = 2.70` |
| Error budget | at most 2.5% false IMPROVEMENT and at most 2.5% false REVERT, each, for the whole run, when the variant is identical to the baseline |
| Tests that share the budget | BETTER: 3 modes. WORSE: 3 modes |
| Calibration target | 95% of the limit (2.375%), so Monte Carlo noise stays under the limit |
| Final check | at least 100,000 simulated runs (error about +-0.09%). Pass when estimate plus error is at most the limit |
| Smallest gain with 80% power (one mode) | about +0.155 points per game for the variant, about -0.16 for a loss |
| Seal ranges | `d` in [-3, +3] |

### A change to the test logic is statistically sound only if all of these are true

1. **Error rates are measured, not argued.** `python ab_calibrate.py verify --cb 2.70 --cw 2.70 --alpha 0.025 --R 100000` prints PASS for false IMPROVEMENT and false REVERT. The whole procedure is simulated: all modes, every check, the seal.
2. **Every look is inside the boundary.** No fixed z cutoff at any game. No extra stop rule that is not part of the simulated procedure.
3. **Every test is in the budget.** Adding a mode, a metric, or any other test that can fire BETTER or WORSE needs a new calibration.
4. **The seal changes no verdict.** `python ab_calibrate.py selftest` shows 0 verdict differences and 0 seal violations.
5. **The code matches the simulation.** `selftest` shows 0 mismatches between the scalar decision code and the vector simulation.
6. **Power did not silently drop.** The table in [What the games can detect](#what-the-games-can-detect) is reproduced within 3 points (`python ab_calibrate.py report`).
7. **Inputs are the best available.** Tie rates, the sd of `d`, and opponent strength come from measured pilot data when it exists (see [Open assumptions](#open-assumptions) and [Pilot](#pilot-run-this-before-you-trust-the-constants)).

If you did not run `verify` and `selftest`, do not call the logic "sound". Say it is "not verified".

### Changes that need a recalibration

Re-run `calibrate` or `grid`, then `verify`, then `selftest`, after any of these:

- `MAX_GAMES`, `MIN_GAMES`, or the error limit
- adding, removing or reordering modes
- the scoring (point values, tie handling) or the definition of `d`
- the statistic (sample standard deviation, paired vs unpaired)
- the boundary shape, `C_BETTER`, `C_WORSE`, or any new threshold
- the seal rules, the per-game ranges, or any other early-exit rule
- how the run aggregates modes
- the opponent set, or a large change in their strength, in the timeout rate, or in the tie rate

### Known mistakes (do not bring them back)

| Mistake | Measured effect |
| :--- | :--- |
| The previous harness: fixed cutoffs (2.8 early, 1.645 at the cap, checked after every game) and a pool gate with four tests at z <= -1.645 | false IMPROVEMENT 14.9%, false REVERT 38.0% (the pool gate alone: 19.8%). A real improvement of +0.25 points in one mode was reverted 34% of the time (model estimates) |
| A fixed z of 1.96 checked after every game from game 30 | wrong result in about a quarter of runs or more, not 5% |
| Several independent 5% tests, one per mode | about 14% chance that at least one fires for three tests |
| Reading PARITY as "equal" | PARITY means no difference was found. It does not prove equality |
| Extending a run, adding games, or changing `MAX_GAMES` after you look at the data | breaks the error control |
| Re-running a variant until it passes | each run has its own chance of a false KEEP. After k runs the chance is up to `1 - (1 - 0.025)^k` |
| Dropping, replaying or excluding games because of how they ended (for example a web snake timeout) | breaks the pairing and biases `d`. Timeouts are part of the game |
| Changing the opponent set in the middle of a run | mixes two different experiments |
| Treating a KEEP as certain | see [What a KEEP means](#what-a-keep-means) |

### Open assumptions

Update this table, then recalibrate, when you get better data.

| Input | Value used | Source | Status |
| :--- | :--- | :--- | :--- |
| Opponent strength | baseline finishes ahead of one strong snake 27% of the time (baseline averages about 1.04 points) | design choice | verified for 12% to 50% per snake. The selection target (25% to 45%) is inside that range. `pilot_check.py` measures it per opponent |
| sd of `d` | 1.51 to 1.83 from the model, depending on opponent strength (1.77 at 27%) | model | **not measured. Run the pilot** |
| 4-snake tie chance per neighbouring pair | constrictor 6.7%, royale 0%, standard 5.0% | last 20 arena games per mode, arena opponents | very small sample. The grid covers 0 to 15% |
| Web snake timeouts and errors | part of the game | design choice | adds noise. The pilot measures it |
| Seat or port bias | none | assumed | untested. The pilot checks it |
| Variant and baseline interact like other pairs | yes (model) | assumed | similar snakes may collide more. The pilot checks the sd |
| Modes are independent | yes | assumption | conservative if the modes are positively correlated |

### How to report on soundness

Give these items, with real numbers:

1. The constants and games: `C_BETTER`, `C_WORSE`, `MAX_GAMES`, the error limit.
2. The output of `verify`: both error rates, the error bars, PASS or FAIL, the number of runs, the scenario.
3. The output of `selftest`: mismatches, verdict differences, seal violations.
4. The output of `pilot_check.py` on the latest pilot, or "no pilot yet".
5. Which assumptions in the table above are measured and which are guesses.
6. The smallest effect the test can find, from the tables.

## Goals and guarantees

### What a run promises

| Promise | Value | How it is checked |
| :--- | :--- | :--- |
| False IMPROVEMENT (variant identical to baseline) | at most 2.5% | simulation of the whole procedure: 2.0% in the two hardest scenarios tested, 100,000 runs each |
| False REVERT (variant identical to baseline) | at most 2.5% | same simulation: 2.0% |
| Maximum games | 800 per mode | `MAX_GAMES` |
| Minimum games before any exit | 30 | `MIN_GAMES`. The boundary at game 30 is about 13.9, so a real exit needs a large effect and many games |

"Identical" means the variant plays like the baseline in every mode. The two error rates are controlled separately, per direction, across the three modes together.

A run can never prove that two snakes are equal. PARITY means "no difference was found in the games played".

### What the games can detect

One mode has a true effect, the other two are unchanged. Opponents are moderately strong (the baseline finishes ahead of one of them 27% of the time). "Gain" is the change in the variant's average points per game. In this setup the baseline averages about 1.04 points.

| True change in the variant's points | `d` (variant minus baseline) | Result flagged | Chance (whole run) | Games per run (of 2,400) |
| ---: | ---: | :--- | ---: | ---: |
| -0.18 | -0.25 | WORSE | 94% | 2,038 |
| -0.09 | -0.13 | WORSE | 34% | 2,250 |
| 0 | 0 | false KEEP / false REVERT | 2.1% / 1.9% | 2,289 |
| +0.06 | +0.09 | BETTER | 15% | 2,278 |
| +0.10 | +0.14 | BETTER | 34% | 2,247 |
| +0.16 | +0.23 | BETTER | 82% | 2,108 |
| +0.23 | +0.32 | BETTER | 98% | 1,959 |

These numbers are model estimates (error about +-1%). The pilot replaces the model with real data. Games per run assume the IMPROVEMENT target with the seal on. A PARITY run uses about 40 fewer games when nothing changes.

Rules of thumb:

- With 800 games, one mode shows a gain of about +0.155 points per game 80% of the time. Smaller gains usually end as PARITY.
- A PARITY pass means "no regression larger than about 0.16 points per game was found". It does not mean "no regression".
- Detecting half the effect with the same chance needs about 4 times the games. Changing `MAX_GAMES` needs a recalibration.
- A variant that does nothing uses almost the full budget: about 2,290 of 2,400 games. Early exit pays on clear results.
- If the real sd of `d` is 20% larger than the model, you need about 44% more games for the same chances.

### Compute cost

A null variant plays about 2,290 of the 2,400 games (IMPROVEMENT target; about 2,250 for PARITY). The wall-clock time depends on two numbers you must measure: the time per move of your own snakes (the variant and the baseline run locally) and the number of turns per game. The opponents are called asynchronously, so their latency is hidden as long as enough games run at the same time to keep the cores busy.

```
wall-clock  ~  games x turns per game x 2 local snakes x time per move / cores
```

Table for a null run, 200 turns per game, 8 cores (replace with measured numbers):

| Time per move of the variant and baseline | 800 games per mode (2,289 games) | 400 games per mode (1,126 games) |
| ---: | ---: | ---: |
| 50 ms | 1.6 h | 0.8 h |
| 100 ms | 3.2 h | 1.6 h |
| 250 ms | 7.9 h | 3.9 h |
| 500 ms (worst case) | 15.9 h | 7.8 h |

If the opponents answer more slowly than your snakes, a turn takes as long as the slowest opponent. Run more games at the same time, so the cores stay busy while the games wait. Do not run more threads than cores. A starved local snake times out and is weaker than in a real game.

What halving `MAX_GAMES` costs (one mode changes, the other two do not; constants calibrated and verified for each row; model estimates):

| `MAX_GAMES` | Error limit | c | Gain caught 80% of the time | KEEP at gain +0.06 / +0.10 / +0.16 / +0.23 | REVERT at gain -0.09 / -0.18 | Games for a null run |
| ---: | ---: | ---: | ---: | :--- | :--- | ---: |
| 800 | 2.5% | 2.70 | about +0.155 | 15 / 34 / 82 / 98% | 34 / 94% | 2,289 |
| 400 | 2.5% | 2.70 | about +0.22 | 7 / 16 / 48 / 82% | 17 / 66% | 1,126 |
| 400 | 5% | 2.43 | about +0.20 | 14 / 25 / 60 / 87% | 26 / 75% | 1,122 |

The detectable gain scales with `1 / sqrt(MAX_GAMES)`. Halving the games makes the smallest reliable gain about 40% larger. Early exit saves little, so the cost of a run is close to its maximum.

Other ways to cut the cost: run only the mode that a change touches (`--modes royale` costs a third and keeps the same constants, with a lower error rate), and use the PARITY target for refactors (a few percent fewer games).

### Power versus error

These are two different percentages.

- **Error rate:** "If the two snakes are the same, how often does the test still say BETTER (or WORSE)?" You set this. Here it is 2.5% for each direction. The number of games does not change it. The boundary moves with the games so that it stays at 2.5%.
- **Power:** "If the variant is really better by this much, how often does the test say BETTER?" This depends on the games and on the size of the real gain.

So "X games gives Y% confidence" is not one number. A large real gain is caught in few games. A tiny gain needs thousands. A gain of exactly zero is never proven. The third outcome means "could not tell", and small differences hide there.

For a fixed number of games, a lower error rate raises the bar and lowers power. More games give power back, or let you keep the power and lower the error rate.

### What a KEEP means

A KEEP is not "97.5% sure it is better". The 2.5% applies to variants that do nothing. Suppose 1 in 5 of your variants really helps and the test catches 80% of them. Then 89% of the KEEPs are real at 2.5% error, and 80% are real at 5%. An independent second KEEP on the same variant lowers the false KEEP chance for a do-nothing variant to about 0.06%.

## Game format and opponents

- **Four snakes per game:** the variant, the baseline, and two external strong snakes.
- **Same game for both.** The variant and the baseline play on the same board against the same opponents. This removes opponent drift and board luck from `d`.
- **Seats.** Randomize or balance the starting slots of all four snakes. The pilot checks for seat bias.
- **Opponent set.** Keep a fixed list per mode in `opponents.json`: at least 2 external snakes per mode (6 is the target). The harness fails loudly at startup if `opponents.json` is missing or any mode lists fewer than 2 opponents. The same snake may appear in more than one mode. Rotate the pairs evenly within a mode. Record names and versions. Do not change a list in the middle of a run.
- **Randomization.** Pick the opponent pair by balanced rotation (every pair equally often, order shuffled inside each cycle) and randomize all four seats. The constants were calibrated with independent random pair draws. A simulation with six opponents spread over the selection band gave the same error rates (2.0% and 2.0% with random pairs, 2.0% and 2.2% with balanced rotation) and the same power (a gain of about +0.16 points: KEEP 86% with both). Either is valid. Do not use a repeating order that can line up with something else, such as the time of day or the variant's seat.
- **Opponent strength.** Choose snakes that are somewhat better than the baseline, not far better. The baseline should finish ahead of each chosen snake about 25% to 45% of the time (30% to 40% on average over a mode's list), and it should average about 0.9 to 1.3 points in the four-snake game. Snakes closer to the baseline's level give more signal per game. Very strong opponents cost up to 2 times the games, because the variant and baseline rarely beat them. Snakes that the baseline beats more than half of the time add little.
- **Timeouts and errors.** Web snakes may time out or error exactly as they do in real games. The game goes on with the engine's default behaviour. Never drop, replay or exclude a game because of this. Log the counts per snake as a diagnostic.
- **Local compute and concurrency.** Variant and baseline run in separate processes, one process per local snake per game, so they compute in parallel (no shared lock). Up to `min(3, cores // 2)` games run concurrently, and at most one concurrent game touches any one opponent author's endpoints. Each turn issues opponent requests async in parallel with local compute and advances when both local moves are done and every opponent reply has arrived or the 500 ms deadline passes; a missed deadline or opponent error makes that snake move straight, counts as a timeout for the health alarm, and the turn proceeds (never waits past the deadline, never replays).
- **Opponent health alarm (per run).** Within one run (no state between runs), drop an opponent for the rest of the run when timeouts/HTTP errors exceed 2% over its rolling last 1,000 move requests (minimum 500 requests before the trigger can fire) or after 5 consecutive timeouts/errors. Log the drop with opponent, trigger, and game number. If a drop leaves a mode with fewer than 2 opponents, that mode aborts as INCONCLUSIVE.
- **Harness failures.** A game that the harness itself failed to run (a crash, not a snake error) is not a result. Run it again with a new seed. This is allowed only when the failure does not depend on how the variant or baseline played. A game that reaches 2,000 turns aborts as a harness error and is reported, not scored as a tie.
- **Placement points.** 3/2/1/0 for 1st to 4th. Ties share the average of the places they cover: a two-way tie for first gives 2.5 each, a three-way tie for first gives 2.0 each, a two-way tie for second gives 1.5 each. See `placement_points` in `ab_decision.py`.

## How a run decides

Each mode asks one of two questions. The target decides which one.

| Question | Meaning | Ends the mode when |
| :--- | :--- | :--- |
| **Better or worse?** | Is there proof of an improvement, or of a regression? | the BETTER boundary is crossed (KEEP), the WORSE boundary is crossed (REVERT), or neither can still be crossed (PARITY) |
| **Worse or not?** | Is there proof of a regression? An improvement no longer matters. | the WORSE boundary is crossed (REVERT), or it can no longer be crossed (not worse) |

```mermaid
flowchart TD
    A["Start: target is IMPROVEMENT or PARITY"] --> B["Next mode<br/>constrictor, royale, standard"]
    B --> C{"Question for this mode"}
    C -->|"IMPROVEMENT target and no mode KEEP yet"| D["better or worse?"]
    C -->|"PARITY target, or an earlier mode is KEEP"| E["worse or not?"]
    D -->|"crosses BETTER"| K["mode KEEP"]
    D -->|"crosses WORSE"| R["REVERT: run ends"]
    D -->|"no crossing possible, or 800 games"| P["mode PARITY"]
    E -->|"crosses WORSE"| R
    E -->|"cannot cross WORSE, or 800 games"| N["mode not worse"]
    K --> G{"more modes?"}
    P --> G
    N --> G
    G -->|"yes"| B
    G -->|"no"| V["Verdict (see table)"]
```

Rules that follow from the flow:

- The first REVERT ends the run. The remaining games are not played.
- After one mode reaches KEEP in an IMPROVEMENT run, the remaining modes only ask "worse or not?".
- In a PARITY run, every mode only asks "worse or not?".
- A mode that crosses BETTER in a PARITY run stops. It cannot regress after that.

## Targets & Acceptance

| Target | Self-play matrix (the one stage) | Run verdict |
| :--- | :--- | :--- |
| **IMPROVEMENT** | no mode crosses WORSE, and at least one mode crosses BETTER | KEEP; otherwise PARITY (no improvement shown) |
| **PARITY** | no mode crosses WORSE | PARITY (pass); any REVERT fails the run |

## The Pipeline

There is one stage. It plays the three modes in order: Constrictor 4P, Royale 4P, Standard 4P. Up to 800 games per mode. Each mode is checked after every game from game 30 against the BETTER and WORSE boundaries. A REVERT in any mode rejects the run.

### Verdict Sealing (Early Exit)

A mode stops as soon as no completion of its remaining games can cross a boundary that still matters for the run. This rule never changes a verdict. It only saves games.

- **"Better or worse?" modes:** stop when neither boundary can be crossed (mode is PARITY).
- **"Worse or not?" modes:** stop when the WORSE boundary can no longer be crossed (mode is not worse). The mode may still have finished better. That does not matter for the run.

The seal uses proven bounds, not estimates. See [Seal bounds](#seal-bounds).

## Statistics

### Per-game statistic

`d = P_variant - P_baseline`. The points are 3/2/1/0 with ties split evenly. `d` ranges from -3 to +3. Under "variant equals baseline" the mean of `d` is 0.

### Test statistic

After `n` games, with `S_n` the sum of `d` and `s_n` the sample standard deviation (n-1 divisor):

```
z_n = S_n / (s_n * sqrt(n))
```

### Moving boundary

```
b(n) = c * sqrt(MAX_GAMES / n)

KEEP    when  z_n >=  b_better(n)      c = C_BETTER
REVERT  when  z_n <= -b_worse(n)       c = C_WORSE
```

The boundary is checked after every game from `MIN_GAMES`. At the last game (`n = 800`) it equals `c`, so there is no separate final threshold.

Because `b(n) * sqrt(n)` is constant, the rule is the same as a fixed target on the cumulative sum:

```
KEEP    when  S_n >=  K_better * s_n       K_better = C_BETTER * sqrt(800)
REVERT  when  S_n <= -K_worse  * s_n       K_worse  = C_WORSE  * sqrt(800)
```

| Game n | boundary (c = 2.70) |
| ---: | ---: |
| 30 | 13.94 |
| 100 | 7.64 |
| 200 | 5.40 |
| 400 | 3.82 |
| 600 | 3.12 |
| 800 | 2.70 |

**Why the boundary moves.** Checking a fixed z after every game gives many chances to cross by luck. A fixed z of 1.96 checked after every game gives a wrong result in a quarter of runs or more, not 5%. A high early bar spends almost no error early. The falling bar then lets clear results exit as soon as the evidence is strong enough.

### Constants and error budget

| Constant | Value | Meaning |
| :--- | ---: | :--- |
| `MAX_GAMES` | 800 | games per mode |
| `MIN_GAMES` | 30 | first game at which a boundary is checked |
| `C_BETTER` | 2.70 | BETTER boundary constant |
| `C_WORSE` | 2.70 | WORSE boundary constant |

The error budget is 2.5% per direction for the whole run:

- **False IMPROVEMENT:** at most 2.5%. Three modes can each cross BETTER by chance.
- **False REVERT:** at most 2.5%. Three modes can each cross WORSE by chance.

The constants come from simulation of the whole procedure (all modes, sequential checks, the seal), not from a formula. Calibration at a 2.5% limit gave `c` between 2.61 and 2.67 across 7 scenarios: opponent strength 0.5 to 2.0 (the baseline finishes ahead of one strong snake 38% down to 12% of the time), mixed opponent strengths, no ties, and high ties (15%/10%/15%). The shipped value 2.70 sits above all of them. A check with 100,000 fresh runs gave 2.0% false IMPROVEMENT and 2.0% false REVERT in the high-tie scenario and in the strong-opponent scenario (limit 2.5%). Use `verify` to repeat the check.

The same check also passed with opponents at the top of the selection band (baseline ahead 45%: 2.0% false IMPROVEMENT, 2.1% false REVERT) and with equal-strength opponents (50%: 2.0% and 2.0%). The constants hardly depend on `MAX_GAMES`: calibration at 400, 600 and 800 games per mode gave 2.62 to 2.68, and `verify` passed at 400 games with 2.70 (2.1% and 2.1%).

To use another error limit, recalibrate. At 800 games the constants are about 2.4 for 5%, about 2.65 for 2.5%, and about 2.95 for 1% (rough values from small runs, not for use).

### Seal bounds

For a mode with `n` games played, `N = MAX_GAMES`, and per-game values in `[lo, hi] = [-3, +3]`:

```
no WORSE crossing possible   when   S_n + (N-n)*lo + K_worse  * sqrt(SSdev_n / (N-1)) > 0
no BETTER crossing possible  when   S_n + (N-n)*hi - K_better * sqrt(SSdev_n / (N-1)) < 0
```

`SSdev_n` is the sum of squared deviations of the games so far. Adding games never lowers it, so the future standard deviation is at least `sqrt(SSdev_n / (n' - 1))`. Both sides are monotone in `n'`, so checking `n' = N` covers every later game.

The seal was tested three ways: the scalar code matches the vector simulation game for game (0 of 1,200 runs differ), the seal changed no verdict in 8,000 simulated runs, and no hostile completion crossed a boundary after a seal (5,656 sealed prefixes).

### What "equal" means

A mode that crosses neither boundary in 800 games has no detected difference. The dashboard chip `EQUAL` means exactly that. It is not a proof of equality. Use the tables in [What the games can detect](#what-the-games-can-detect) to see how large a difference the test could have found.

### Calibration

Re-run the calibration when you change `MAX_GAMES`, the error limit, the number of modes, the scoring, or the opponents. Also re-run it when the pilot shows a different sd of `d` or different tie rates.

```bash
python ab_calibrate.py selftest                                   # scalar code == vector simulation, seal soundness
python ab_calibrate.py calibrate --alpha 0.025                    # constants for one scenario
python ab_calibrate.py grid --scenarios 0,1,2,3                   # several scenarios, saved to grid_results.json
python ab_calibrate.py grid --summary                             # constants that hold every scenario run so far
python ab_calibrate.py verify --cb 2.70 --cw 2.70 --alpha 0.025 --R 100000
python ab_calibrate.py report --cb 2.70 --cw 2.70                 # power table and expected games
```

Options for any command: `--opp 0.5,1.0,1.5` (opponent strengths), `--ties constrictor=0.067,royale=0,standard=0.05`.

Files: `ab_decision.py` (decision logic, monitor, seal, scoring helper), `ab_calibrate.py` (simulation and calibration), `pilot_check.py` (checks a base-vs-base pilot).

The simulation is a stand-in for real snakes (Plackett-Luce finishing order, per-pair tie chances). It sets the constants only as well as it matches the pilot data.

### Pilot (run this before you trust the constants)

The constants hold across a wide grid, but the grid is a model. Run a base-vs-base pilot in the real four-snake format and check it:

1. Put the same snake code on the variant and baseline slots. Use the real opponents, seats, timeouts and web latency.
2. Play at least 300 games in each mode. Write one JSON line per game to `ab_games.jsonl` (keys are listed at the top of `pilot_check.py`, including `opponent_points`, which the strength check needs).
3. Run `python pilot_check.py ab_games.jsonl`.
4. Resolve every WARN:
   - **Mean of `d` away from 0:** seat or port bias, or the snakes are not identical.
   - **sd of `d` more than 10% away from the model for your opponents:** scale `MAX_GAMES` by `(sd / model sd)^2` and recalibrate.
   - **An opponent outside the calibrated strength range (baseline ahead 12% to 50%):** replace it, or recalibrate with the `--opp` values the script prints.
   - **Baseline average points outside 0.9 to 1.3:** change the opponents.
5. Put the measured values into [Open assumptions](#open-assumptions) and recalibrate.

### Trust gate (before the verdicts decide what ships)

The error rates come from simulation. Real games can only show that the model fits. Real base-vs-base runs cannot verify a 2.5% error rate: five runs give at least one false verdict about 20% of the time even when everything is right (about 4% per run). Use real runs to check bias and spread, not rates.

The new verdicts may decide what ships only after all of these pass:

1. **Pilot.** `pilot_check.py` on at least 300 base-vs-base games per mode shows no WARN: no bias, the sd of `d` within 10% of the model, every opponent's strength inside the calibrated range (baseline ahead 12% to 50%), the baseline's average points in range.
2. **Simulation at the measured inputs.** `verify` and `selftest` pass, using the `--opp` values and the sd that the pilot measured.
3. **Strong rungs.** Make a clearly weaker version of your snake (for example a small chance of a random move, or a smaller time or depth limit) so that it loses at least 0.4 points per game in the pilot format. Run 5 full A/B runs with the weak version as the variant: all 5 must end REVERT. Run 5 with the weak version as the baseline and the IMPROVEMENT target: all 5 must end KEEP.
4. **Shadow period.** Run the next 5 to 10 real variants through both harnesses (the old one is in `legacy/`). Explain every disagreement before the old harness is retired.

Moderate rungs (0.1 to 0.2 points) cannot be checked with a few runs. Their detection rates come from the simulation tables.

## Language Support: Python vs Non-Python

The harness runs your snakes directly inside parallel worker processes, avoiding HTTP round-trips, JSON serialization, and socket overhead for the variant and baseline. The two external opponents are reached over HTTP with asynchronous requests.

- **Python Strategies (First-Class)**: Direct in-process import exposing `choose_move(game_state, wrap, constrictor) -> str` (or standard `move(game_state)`).
- **Non-Python Strategies (Go, TypeScript, Rust, etc.)**: Called over HTTP via the `zoo_adapter.py` HTTP shim. Network overhead lowers throughput compared to in-process engines.

## Quick Start

`--target` is required on every run. Flag names below follow the target design. Match them to the code.

```bash
# All three modes (Constrictor 4P, Royale 4P, Standard 4P)
python ab_test.py --desc "Full regression suite" --target PARITY --modes all --opponents opponents.json --skip-smoke

# Improvement candidate, one mode
python ab_test.py --desc "Starter variant improvement test" --target IMPROVEMENT --modes standard --opponents opponents.json --skip-smoke
```

`--skip-smoke` skips the pre-flight binary smoke test.

Running a subset of modes (`--modes`) uses fewer tests, so the error rate is lower than the limit. The constants stay valid.

## Opponent snakes

The two opponents in each game come from `opponents.json` (local only — never commit it). The file has one list per mode, with at least 2 snakes in each list (6 is the target):

```json
{
  "constrictor": [
    { "slug": "snake-a", "name": "Snake A", "url": "https://example.com/snake-a", "author": "one" },
    { "slug": "snake-b", "url": "http://localhost:8002/snake-b" }
  ],
  "royale":   [ ],
  "standard": [ ]
}
```

Each entry needs `slug` and `url` (the base info URL; `/move` is appended). `name` and `author` are optional records; `author` is used to enforce at most one concurrent game per author.

Users supply their own opponent list. Self-host where possible; only use documented public endpoints; do not publish your list. The harness sends a browser `User-Agent` on every opponent request, caps each endpoint at 5 move requests per second, runs at most one concurrent game per opponent author and at most three concurrent games, and issues opponent requests async in parallel with local baseline/variant compute.

Non-Python snakes are called through the `zoo_adapter.py` HTTP shim.

## Web Dashboard & Blended Multi-Mode ETA

The live dashboard (`ab_dashboard.py`) runs at `http://localhost:8888`:

```bash
python ab_dashboard.py --port 8888
```

- **One stage:** a single Self-Play Matrix card with three mode rows (Constrictor, Royale, Standard). There is no pool card and no duel row.
- **Standardized Chip Taxonomy:**
  - **Individual Rows & Stage Rail:** Strictly `QUEUED` (neutral grey), `WORSE` (red), `BETTER` (green), and `EQUAL` (amber/yellow). `EQUAL` means "no difference detected", not "proven equal".
  - **Header Status Badge:** Displays the overall run status: `IDLE`, `RUNNING`, `WORSE`, `BETTER`, or `EQUAL` alongside the target chip (`🎯 PARITY`, `🎯 IMPROVEMENT`, etc.).
- **Persistent Timing History:** Completed mode durations are appended to `mode_timings.json`.
- **Total Run ETA:** Blends the active mode's live pace (once at least 20 games have finished) with historical medians for the upcoming modes.

## Strategy Interface

Custom strategies implement:
- `INFO: dict` — Snake metadata (`apiversion`, `author`, `color`, `head`, `tail`)
- `choose_move(game_state: dict, wrap: bool, constrictor: bool) -> str` — Returns `"up"`, `"down"`, `"left"`, or `"right"`. (Alternatively, standard Battlesnake `move(game_state: dict)` returning `{"move": "..."}`).

See `example_snakes/baseline.py` and `example_snakes/variant.py` for reference implementations.

## License

This project uses the GPL-3.0 license. See the [LICENSE.md](LICENSE.md) file for details.
