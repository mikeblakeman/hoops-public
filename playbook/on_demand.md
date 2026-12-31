# On-demand questions

Follow `playbook/common.md` first.

- Quick questions (one command, read-only, made for light models): `python3 -I tools/ask.py snapshots <today|games|fa|alt NAME|player NAME> --teams ~/teams.json`.
  `alt "Wendell Carter Jr."` = he was taken or is out, who replaces him; `--taken/--added/--dropped NAME` correct for
  moves made in ESPN after the data run. `--activate NAME` = Mike moved him off IR (pair it with `--dropped` for the
  player he cut); never use `--added` for a player who was already on his roster. `python3 -I tools/ask.py -h` lists
  every option. ask.py applies the brief's IR activation on its own and says so in a note.
  `today` also prints "Fix in ESPN": Mike's saved ESPN lineup (as of the data run) vs the brief's lineup, with the
  players to start (and their tip times) and to bench. Lead the answer with it when it lists anyone. Morning data
  comes before his moves, so say to check again after the adds; moves passed with --added/--dropped are applied
  (an added player sits on the bench until he is started, as in ESPN).
- "Check my lineup" (since 2026-12-26): the live answer, not the last data run. Never ask Mike for a screenshot. Add
  the private repo to the session (push access), run `gh workflow run check-lineup.yml -R <private repo> --ref main`
  (its full name is in the operating manual; never write it here, the mirror's leak scan blocks the publish), wait
  about 20 seconds, then read the text between "===== LINEUP CHECK =====" and "===== END =====" in
  `gh run view <id> -R <private repo> --log`. Pass on its first line and its fixes in order. It is read-only.
  Player values come from the last data run; rosters, slots and injury tags are live. Mike can also start it himself:
  Actions, Check my lineup, Run workflow; the answer is on the run's page. Code: `tools/check_lineup.py`.
- Lineup check: before any "what should I do today" answer, check `lineup_check` in the brief doc (or ask.py
  `today`). A brief starter on Mike's ESPN bench is the first thing to fix, ahead of adds. Never answer "no moves
  today" while it lists anyone.
- Roster deadline: adds, drops and IR moves close for the whole day at the day's first tip (`roster_deadline` in the
  brief doc; ask.py says so in a note). After it, answer with lineup swaps only and save pickups for tomorrow.
- IR first: before any add/drop answer, check that every player in Mike's IR slots is still out. A healthy player on
  IR blocks every add in ESPN, so the answer starts with "drop X, then move him off IR" (`ir_activations` in
  brief_data.json names X). An entry marked `hold` means the opposite for today: he has no game left, so keep him on
  IR and make no adds. A player ESPN still tags Out may stay on IR even after his listed return date. Dropping a player
  straight from IR opens no active spot, so the add still needs its own drop. Never recommend an add ahead of an IR activation.
- Who to start / what to do today: `python tools/brief.py snapshots out/brief.json --no-log --teams ~/teams.json`;
  check news for any starter listed as day-to-day.
- Week planning: `snapshots/brief_data.json` `week_plan` has slot coverage for every remaining day, the day-by-day
  streaming plan (`stream_plan.plans.daily` and `low_effort`), a second-spot test and trade ideas. Use it for "what
  should I do the rest of the week" questions; run `python -m relay.weekplan snapshots [YYYY-MM-DD]` to refresh it.
- Next opponent (last 3 days of a matchup): `week_plan.next_opponent` in brief_data.json (forecast, games by day,
  their form, roster and injuries). Its streaming advice lives in the stream plan (`carry`); answer next-week questions
  from it and never recommend a next-week move that costs this week more than `carry.max_cost`.
- Pickups: `snapshots/brief_data.json` `week_plan` first, then moves and alternatives, plus `snapshots/valuations.csv` (free agents by
  `vorp_pg`, `team_games_this_matchup`). Explain in categories.
- Trade offers ("someone offered me X", "is this a good deal?"): start from `week_plan.trades.offers` (each open
  ESPN offer scored mostly on the title weeks for Mike with a `verdict`: accept, close call or decline, plus `keeper` and
  `counter`). An offer nobody has accepted is not a pending trade: never add it to `claude/league/pending-trades.json`
  and never plan the roster around it. If the offer is not in the data yet (it came in after the last run), score it
  with `relay.weekplan.trade_search(D, X, offers=[{"id", "kind": "offer_received", "partner_team_id", "out", "in"}])`.
  Only after Mike says he accepted does it go in the pending-trades file.
- Trades: start from `week_plan.trades.top` (ideas that clearly help both sides: Mike +0.20 and the partner +0.10
  categories a week or more. Mike's score puts 80% on the two title weeks, Mar 29 to Apr 11, and 20% on all other
  weeks; `my_season_cats_per_week` is his gain over the whole rest of the season, so say it when it is negative. The
  partner's score is rest of season with playoff weeks double. 1-for-1 up to 2-for-2) and `week_plan.trades.near`, then check rest-of-season value (`vorp_season`), category fit, games during fantasy playoff weeks
  (`schedule_grid.csv`), next-season keeper value (age in `player_bio.csv`).
- Strategy questions ("how is fill every slot doing?"): read `ledger/lab/summary.json` (and `ledger/lab/weeks.csv` in
  hoops-relay); explain edge, weeks, live weeks and confidence in plain words. The paper teams are simulated; say so.
- "Switch to <id>" from Mike: if `lab.ready.id` is not that id, say what is missing (weeks, live weeks, edge,
  confidence) and ask once more; if he confirms, switch anyway, since it is his call. To switch (session with push access to
  hoops-relay): set `relay/strategy.json` to `{"active": "<id>", "since": "<today>", "approved_by": "Mike",
  "previous": "<old active>"}`, run `python -m unittest discover -s tests -t .`, push, confirm the next data run is
  green and that `python tools/brief.py snapshots out/brief.json --no-log` shows `strategy.followed == "<id>"`, then
  log the switch in `claude/log/decisions.md` with the evidence. "Switch back" is the same edit with the ids swapped.
- "Turn on championship week" from Mike: only he approves it. Ask for his 2028 keepers if he did not name them, and
  check he is in the final. In hoops-relay set `relay/final_week.json` `enabled` true, `approved_by` "Mike" and
  `protect` to those players' ESPN ids (valuations.csv), plus anyone on his roster ESPN lists as undroppable. Run the
  tests, push, confirm the brief's note "Championship week rule is on", and log it. `enabled` false turns it off.
  Warn him that a dropped player can be added by his opponent.
