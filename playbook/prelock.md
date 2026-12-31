# Pre-lock check (daily, late afternoon Central)

Follow `playbook/common.md` first.

1. ArtifactData get `brief/latest` on the brief page (note its version).
1b. LINEUP CHECK FIRST (since 2026-12-21; Dec 16 cost about 58 points, 22 rebounds and 21 assists). The pre-lock
   build's `lineup_check` compares Mike's saved ESPN lineup (from the data run just before this check) with the brief's lineup. When
   `lineup_check.needed` is true, the build's first action (kind `lineup`, right after any IR activation) reads
   "Set your lineup in ESPN: start X (tip), ...; bench Y, ...". Then:
   - the FIRST prelock note is that action's text, word for word (every player with his tip time);
   - set `headline` to it, and put `lineup_check` and the pre-lock `actions` (lineup action first) in `brief/latest`;
   - never drop or shorten it for news, never move it below another note, and never write "No moves today" (or
     "nothing to do") anywhere while it is needed. If news rules out one of the players to start, keep the action
     and add a second note with the change.
   Players in `lineup_check.too_late` already tipped: mention them only in the action's why. When `needed` is false,
   copy `lineup_check` as it is and add nothing.
1c. ROSTER DEADLINE (since 2026-12-31): when the pre-lock build's `roster_deadline.closed` is true, the day's first
   game has tipped and no add, drop or IR move can count today. The first note is the `deadline` action's text, then
   the lineup check. Replace the morning's `actions`, `moves` and `alternatives` with the pre-lock build's, and suggest
   no pickup or IR move in steps 2b, 3, 3b or 3c, only lineup swaps. If an action is marked `early_tomorrow`, its text
   is always a note, closed or not.
1d. EARLY CHECK (since 2026-12-31): on days whose first tip comes before the evening check, an extra run starts about
   75 minutes before that tip. It is the last chance for roster moves that day, so it lists every add, drop and IR move
   still to make, in order, with backups and the deadline. It saves `briefs/<date>-early`. The evening check still
   runs, for lineup swaps only.
2. Fresh pre-lock build: `~/out/prelock.json` (from `prebuilt/brief_prelock.json` with names restored, see
   common.md 3b; built by the newest data run with the `daily` plan). If `brief/latest` used another
   `week.plan_used`, keep the morning's actions and week card and use the pre-lock build only for injuries and the
   lineup. (Interactive sessions: `python tools/brief.py snapshots out/prelock.json --kind prelock --no-log
   --teams ~/teams.json --plan <plan_used>`.)
2b. Active strategy other than `current` (`strategy.followed`, for example `fill_all` since 2026-11-23): the
   pre-lock build re-runs the strategy on the afternoon data, so a starter ruled out since the morning already has
   his slot filled there. Use its `actions` and `lineup` for tonight, keep every add's `backups`, and say which adds
   are new since the morning. If a recommended add has been taken by another team, swap in his first backup and take
   that backup's lineup card from `lineup_options` (key = backup's player id). There is no stream plan to edit.
3. Search for late news on the user's starters with games tonight (ruled out, minutes limit, rest) and on the
   recommended pickups.
3b. Check the week plan in the rebuilt brief: if tomorrow has a planned add, confirm the player is healthy and note it
   so Mike can add him in the morning (adds should be made before the first tip). If today's planned add was not made
   and the player tips later tonight, say so.
3c. IR check: confirm every player in `lineup.ir` is still out (ESPN's tag decides, not his listed return date).
   For each action marked `due_back`, look up his status and say it in the notes. If one is healthy now (or the pre-lock build has an
   `activate` action the morning did not), the first note is "Drop X, then move Y off IR" (the pre-lock build names
   X). ESPN blocks every add until that is done, so never put an add ahead of it. If the pre-lock build says "Keep X
   on IR today" (marked `hold`), that is the first note instead: no activation and no adds tonight. If a "Plan ahead: <day>: X is
   expected back" action is for tomorrow, check his status and add a note if it changed (back early, or out longer).
4. Compare with the morning brief (after the lineup check in step 1b, which always comes first). Write `prelock = {checked_ct, notes[]}` with only what changed: a starter now out
   and who replaces him, a better pickup for tonight, a bench swap. If nothing changed, notes = [].
   If the lineup changed, also replace `lineup` and `actions` with the pre-lock versions.
5. ArtifactData update `brief/latest` (pinned with `if_version`) and set `briefs/<date>-prelock`.
6. End with a one-line summary. When the lineup check is needed, the summary line starts with it.
