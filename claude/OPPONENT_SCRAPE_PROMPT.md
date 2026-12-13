# Prompt for the web agent (finds candidates, opens a PR, no testing)

Paste everything below the line into the web agent.

---

I am building a list of public Battlesnake snakes to use as opponents in my A/B testing. You already know my snake. Your job is only to find candidates, collect facts from public web pages, and open a pull request with the results. You cannot test anything, and you must not try to. Another agent will test the candidates and choose.

## What I need

Candidates from the leaderboards of three game types: **Standard, Royale and Constrictor**, the four-player (free-for-all) versions. Ignore duels, Wrapped and any other game type. Use each game type's own leaderboard, not the overall ranking, which mixes game types.

Look up my snake's rank on each of those leaderboards. For each game type collect about 20 candidates:
- the snakes ranked just above mine, skipping ranks 1 to 3,
- plus up to 3 snakes ranked just below mine.

Prefer rating gaps over rank positions if the page shows ratings. Each candidate may end up as one of two opponents in a four-snake game with my snake and a copy of it. I want snakes that are somewhat better than mine, not the very best. A snake that appears on more than one leaderboard gets one entry with all its leaderboards.

Also look at the official Battlesnake community resources (for example the `snake-zoo` project and the official community pages) for snakes that fit.

## What to collect for each candidate

- Snake name, owner or author handle, profile page URL.
- For each leaderboard it appears on: rank, rating, record (games or win rate if shown), the leaderboard URL, and the date you saw it.
- Source code: repo URL, license, main language, date of the last commit, whether it has a Dockerfile or run instructions.
- A **public endpoint URL**, only if the owner documents one publicly (README, profile page, official listing). Record where you found it. Never guess a URL. Never search for hidden endpoints. If there is no public endpoint but there is a repo, mark it `self_host_only`.
- Which game types the README or code says it supports (standard, royale, constrictor, wrapped). Quote the line or link it.
- Anything about terms of use: a license, a note asking people not to hit the endpoint, a request for contact before heavy use.
- Hosting hints (for example a free hosting tier) that suggest it may sleep or rate-limit.
- Flags: same owner as another candidate, looks like a clone or fork of another candidate, abandoned (no commits for 12 months), or private/login-only.

## Rules

- Use only public pages. Respect each site's terms and robots rules. Go slowly. Do not log in to anything unless I tell you to.
- **Do not send any request to a snake's move, start or end endpoint, or to any snake endpoint at all.** Another agent tests those, from my machine, with proper limits.
- Do not judge strength beyond the leaderboard numbers. Do not rank candidates. Do not drop a candidate because you think it is too strong or too weak.
- Give a source link for every fact. Write "not found" when you cannot find something. Do not fill gaps with guesses.
- Do not include my own snakes or copies of them.

## Deliverable: a pull request

Open a pull request in my project repo that adds only these two files:

- `claude/candidates/candidates.json`
- `claude/candidates/candidates.md`

Use a new branch named `opponent-candidates`. Title: "Add opponent candidates (public snakes)". In the description, give the number of candidates per game type, what you could not find, and anything you want me to decide. Do not change any other file. Do not merge. Follow the repo's contribution rules if it has any.

`candidates.json` format:

```json
{
  "collected_at": "date",
  "my_snake": {"name": "", "ranks": {"standard": 0, "royale": 0, "constrictor": 0}},
  "candidates": [
    {
      "name": "", "owner": "", "profile_url": "",
      "leaderboards": {"standard": {"rank": 0, "rating": 0, "record": "", "url": "", "seen": "date"}},
      "repo_url": "", "license": "", "language": "", "last_commit": "", "has_dockerfile": false,
      "endpoint_url": null, "endpoint_source": "", "self_host_only": false,
      "game_type_notes": "", "terms_notes": "", "hosting_hints": "",
      "flags": [], "evidence_links": []
    }
  ],
  "skipped": [{"name": "", "reason": ""}]
}
```

`candidates.md`: one table per game type (rank, name, owner, rating, endpoint found yes/no, repo yes/no, license, flags), then a short list of anything unclear.

## Stop and ask me if

- you cannot find my rank, or a game type has no public leaderboard,
- leaderboards need a login,
- you find fewer than 12 candidates for a game type.
