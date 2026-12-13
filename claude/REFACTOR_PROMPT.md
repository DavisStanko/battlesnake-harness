# Prompt for the refactor agent

Paste everything below the line into your agent.

---

Refactor the A/B harness to the design in `claude/README.md`. That file is the spec and the statistical standard. Read all of it first. Pay most attention to "Statistical soundness", "Game format and opponents", "How a run decides", and "Statistics".

Files I added in `claude/`:
- `README.md`: the target spec. It replaces the root README at the end.
- `ab_decision.py`: reference decision logic (ModeMonitor, run_ab_test, seal, `placement_points`). The formulas are final.
- `ab_calibrate.py`: simulation, `calibrate`, `grid`, `verify`, `report`, `selftest`.
- `pilot_check.py`: checks a base-vs-base pilot log.
- `REFACTOR_PROMPT.md`: this prompt.

## The design in one paragraph (do not reinterpret it)

Every game has four snakes: the variant, the baseline, and two strong external snakes (web snakes from `opponents.json`). The modes are constrictor, royale and standard. The duel is gone. The separate pool stage is gone. Per game, `d = P_variant - P_baseline` (placement points 3/2/1/0, ties split evenly). Each mode plays up to `MAX_GAMES = 800` games, checked after every game from game 30, against the moving boundary `b(n) = c * sqrt(800 / n)` with `C_BETTER = 2.70` and `C_WORSE = 2.70`. The first REVERT ends the run. IMPROVEMENT runs ask "better or worse?" until a mode is KEEP, then "worse or not?". PARITY runs always ask "worse or not?". The seal in `ab_decision.py` replaces the old seal.

## Step 1. Report before you edit

Do not edit anything yet. Compare the current code to the spec and send me:
1. Every difference. At least: the z cutoffs (`Z_CRIT_EARLY`, `Z_CRIT_KEEP`, `Z_CRIT_REGRESSION`, `EARLY_STOP_*`, `THRESHOLD_*`), the duel mode, the pool stage and pool gate code, `DEFAULT_POOL_CONFIG_PATH`, the old seal code, the CLI flags, the dashboard stages and rows, the game runner, and how placement points and ties are computed today.
2. What you will delete, what you will add, and what you will change.
3. Risks, and anything in the spec you think is wrong. If you think the spec is wrong, show evidence. Do not diverge silently.

Stop and wait for my reply.

## Step 2. Implement

a. **Game runner.** Add the four-snake game: the variant and baseline run in-process as today. The two opponents are chosen from the mode's list in `opponents.json` (one list per mode, at least 4 snakes each) by a balanced rotation of pairs (every pair equally often, shuffled inside each cycle), and are called over HTTP with asynchronous requests. Randomize the starting seats of all four snakes. Use the official 500 ms move timeout. Timeouts and errors of web snakes behave as in real games. Never drop, replay or exclude a game because of them. A game that the harness itself failed to run (a crash) is rerun with a new seed, and you count how often this happens. Make the concurrency configurable, with a limit per opponent.

b. **Scoring.** Compute placement points with ties split (3/2/1/0; two-way tie for 1st = 2.5 each, three-way = 2.0 each, two-way tie for 2nd = 1.5 each). Use the same rules as `placement_points` in `claude/ab_decision.py`. Then `d = P_variant - P_baseline`.

c. **Decision logic.** Put `ab_decision.py` into the harness package. Do not change the formulas or the constants. Wire `ab_test.py` to `ModeMonitor` and `run_ab_test`. Delete the old constants and the old verdict, seal and threshold code.

d. **Modes.** Keep constrictor, royale and standard. Remove the duel everywhere: modes matrix, CLI choices, dashboard rows, docs, tests. Keep `--modes` subsets working.

e. **One stage.** Remove Stage 1 (the zoo pool gate), the pool config and the pool CLI flags (`--pool`, `--pool-games`). The harness has one stage now. Update the dashboard to match: one stage card (Self-Play Matrix) with three mode rows, no pool card, no duel row. Update the stage rail, the `?stage=` and hash handling, the card height rules, the ETA code, and `mode_timings.json` handling. Keep the chip names (`QUEUED`, `WORSE`, `BETTER`, `EQUAL`) and their meaning.

f. **Logging.** Write one JSON line per finished game to `ab_games.jsonl` with the keys listed at the top of `claude/pilot_check.py` (mode, variant_points, baseline_points, variant_seat, baseline_seat, opponents, opponent_points, timeouts, seed).

g. **Calibration code.** Copy `ab_calibrate.py` and `pilot_check.py` next to `ab_decision.py`. Keep imports working. Do not change the formulas.

h. **CLI.** Remove `--pool` and `--pool-games`. Add `--opponents <path>`. Keep `--target`, `--modes` and `--desc`.

i. **Old harness.** Move the old pool and duel code to `legacy/` and keep it. I will use it for a shadow comparison. Do not delete it until I say so.

## Step 3. Prove it (paste the full output of every command)

1. `python ab_calibrate.py selftest`. It must show 0 mismatches, 0 verdict differences and 0 seal violations.
2. A test that replays recorded random game sequences through the real `ab_test.py` decision path and through `ab_decision.run_ab_test`. Verdicts and game counts must match exactly.
3. Unit tests for placement points with tie cases (2.5, 2.0, 1.5, four-way tie 1.5).
4. `python ab_calibrate.py verify --cb 2.70 --cw 2.70 --alpha 0.025 --R 100000`. It must print PASS.
5. A throughput benchmark: games per minute per mode with the real web opponents, the mean time per move of the variant and baseline, and the mean turns per game. Then project the wall-clock time of a null run (about 2,290 games at 800 games per mode, about 1,126 at 400) with the formula in README "Compute cost". Report the numbers. If 800 games per mode is impractical, tell me. Do not change the constants. Do not run more threads than cores.

## Step 4. Pilot

Run a base-vs-base pilot in the real format: the same code in the variant and baseline slots, the real opponents, at least 300 games per mode. Run `python pilot_check.py ab_games.jsonl` and paste the output. It checks each opponent's strength against the calibrated range, so the log must include `opponent_points`. Do not edit constants or `MAX_GAMES`. If there are WARN lines, report them with your suggestion. I decide next.

## Step 4b. Trust gate

The new verdicts must not decide what ships until the "Trust gate" in `claude/README.md` passes. Prepare it: build the weak version of my snake (a small chance of a random move, or a smaller time or depth limit, with a loss of at least 0.4 points per game in the pilot format), and tell me what you need to run the 5 + 5 strong-rung A/B runs and the shadow comparison against `legacy/`. Do not claim the new harness is trusted before I confirm the gate passed.

## Step 5. Documentation

1. Replace the root `README.md` with `claude/README.md`. Change only repo-specific details (flag names, file paths, commands) so they match the code. Keep every statistical section word for word.
2. Add this to `AGENTS.md`: "Before changing or reviewing any test logic (thresholds, game counts, scoring, opponents, seal, early exit), read README 'Statistical soundness'. Run `verify` and `selftest`. Do not call the logic sound without their output."
3. Add a `CHANGELOG` entry with the date: the old design (fixed cutoffs, pool gate, duel; modeled false IMPROVEMENT 14.9%, false REVERT 38.0%) and the new design (two constants, one stage, three modes; false rates 2.0% in the verification).

## Rules

- Do not change `MAX_GAMES`, `MIN_GAMES`, `C_BETTER`, `C_WORSE`, the boundary, the scoring or the seal without running `calibrate` or `grid`, then `verify`, then `selftest`. Do not edit numbers in the README by hand.
- Do not add tests that can fire BETTER or WORSE. Do not make the number of games adaptive. Do not look at the data and then extend a run.
- Never drop or replay a game because of how it ended.
- Do not hit the opponent snakes harder than their limits allow.
- If something blocks you, stop and tell me. Do not work around it.

When you finish, give me the soundness report in the format at the end of the README section "Statistical soundness".
