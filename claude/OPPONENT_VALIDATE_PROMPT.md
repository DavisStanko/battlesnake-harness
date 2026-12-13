# Prompt for the coding agent (tests the candidates and builds opponents.json)

Fill in the `[FILL IN]` items, then paste everything below the line into the coding agent. Give it the `claude/` folder. The web agent's pull request adds `claude/candidates/candidates.json` and `claude/candidates/candidates.md`. Merge that PR first.

---

Build the opponent lists for my A/B test. A web agent collected public candidates in `claude/candidates/candidates.json` (with a readable table in `candidates.md`). You test them from this machine and choose the final lists. You can run games and measure timeouts, so you are the one who decides what is technically usable.

First read these (in `claude/`): `README.md` sections "Game format and opponents", "Statistical soundness", "Open assumptions", and "Pilot"; and `pilot_check.py`. They say what the opponents are for and what the test needs.

## Context

Every test game has four snakes: my variant, my baseline, and two opponents from the mode's list. I compare variant and baseline placement points in the same game. Modes: standard, royale, constrictor, four-player. No duel. A full run plays up to 800 games per mode with the opponent pair rotated evenly, so each opponent gets heavy traffic.

- My baseline: [FILL IN how to run it locally]
- My rank per mode: [FILL IN, about 25th overall]
- This machine is in Ottawa, Canada. Latency to each opponent matters.
- You may use the official `battlesnake` CLI or the repo's own game runner. Choose what is easier to run well.

## Decisions already made (tell me if one does not fit; do not change it silently)

1. 6 snakes per mode (min 4, max 10).
2. A separate list per mode. A snake may be in several lists only if it passes each mode.
3. Somewhat better than my baseline, not far better. The baseline finishes ahead of each snake about 25%-45% of the time, 30%-40% on average per list. Aim for about half near my level (40%-45%) and half moderately stronger (25%-35%). Reject snakes the baseline beats more than 50% of the time (too weak) or less than about 20% (too strong). The baseline should average 0.9-1.3 placement points (3/2/1/0, ties split) in a four-snake game with two of the opponents.
4. Candidates come from the per-mode leaderboards. Rank is only a hint. Your measurements decide.

## Process

**Step 1. Triage `claude/candidates/candidates.json`.** Read terms and license notes. Drop snakes whose owner asks people not to use them, and snakes that are mine, copies of mine, or the same author as a better candidate already kept. Do not hit any endpoint before this step is done.

**Step 2. Make each candidate runnable.**
- Public endpoint: check it answers the info call.
- Repo only: build and run it locally (Docker if there is a Dockerfile). Note the effort and any problems.
- Record which candidates can run locally. I prefer self-hostable snakes, because remote ones add latency and load on strangers' servers. Tell me the compute cost if you self-host.

**Step 3. Technical screening, with timeout flags.** From this machine, for each candidate and mode:
- Run real games (not synthetic requests) until you have at least 200 move requests.
- Report latency p50, p95, p99, and the first-request latency after idle time (cold start).
- Count timeouts and errors per 1,000 move requests. Use the 500 ms limit.
- Check the snake handles the rules of the mode (royale hazards, constrictor). Many snakes only handle standard.
- **Flag timeouts.** For each snake, state the timeout rate, whether timeouts cluster (cold starts, free-tier sleeping, certain game phases, time of day), and the likely cause: my network, a slow snake, or crashes. Use these rules:
  - above about 1% timeouts: drop it, or self-host it if it is open source,
  - between 0.2% and 1%: keep only with a note, and show me the numbers,
  - below 0.2%: fine.
  A timeout rate that my network causes is not "as in real games". Say so when you think that is the cause, and test again from a different time of day.
- Timeouts during the real A/B test are not dropped or replayed. You are only deciding which snakes are reliable enough to use.

**Step 4. Measure strength in the real format.** Two copies of my baseline plus two candidates, in the mode being tested, with seats randomized.
- First pass: at least 60 appearances per candidate per mode.
- Finalists: at least 150 appearances.
- For each candidate record "baseline ahead" (share of games where a baseline copy finishes ahead of it, ties count half), the baseline's average points, and the candidate's timeouts. Report the uncertainty (about ±4 points at 150 appearances).

**Step 5. Choose.** Per mode pick 6 snakes that meet the strength targets, come from different authors (at most one per author), pass the timeout rules, and can be self-hosted if possible.

**Step 6. Final check.** Per mode, play at least 300 games with two baseline copies and two opponents drawn from your final list, pair rotation as even as you can, seats randomized. Check:
- the baseline averages 0.9-1.3 points,
- each snake's "baseline ahead" is in 25%-45%,
- timeouts per snake stay low.

Log each game as one JSON line with the keys at the top of `claude/pilot_check.py` (`mode`, `variant_points`, `baseline_points`, `variant_seat`, `baseline_seat`, `opponents`, `opponent_points`, `timeouts`). Use baseline copy A as `variant` and copy B as `baseline`. Run `pilot_check.py` on the file and paste the output. This is an early check. I will repeat it in the refactored harness.

## Load and politeness

- Testing limits: at most 3 games at a time and 5 move requests per second per remote snake.
- A full A/B run sends roughly 50,000 move requests to each snake in each mode (800 games per mode, about 200 turns per game, 2 opponents per game, spread over 6 snakes). For each remote snake, tell me whether that load is reasonable for its host and whether it can run locally.
- Do not send more than screening load to a public snake without asking me.

## Deliverables

1. `opponents.json`, one list per mode, 6 per list:

```json
{
  "constrictor": [
    {"slug": "", "url": "", "author": "", "repo": "", "self_hostable": true, "version": "commit or date"}
  ],
  "royale": [],
  "standard": []
}
```

2. `opponent_report.md`. Per mode: the final list with rank and rating, author, host type, latency p50/p95/p99, **timeout rate with the flags above**, games played, "baseline ahead" with its error, terms and self-hosting notes; the rejected candidates with a reason each; the final-check numbers.
3. `ab_games_opponent_check.jsonl` and the `pilot_check.py` output.
4. A short list of anything you want me to decide.

## Do not

- change harness code, constants or the spec,
- pick snakes only because they rank high,
- drop a game for any reason after you start counting it in the strength measurements.

## Stop and ask me if

- a mode has fewer than 4 usable snakes,
- the strength targets cannot be met with public snakes (for example every candidate is far too strong),
- an owner does not allow automated testing,
- my baseline or my rank is unclear.
