# Morning brief (daily, ready by 8:00 AM Central)

Follow `playbook/common.md` first.

1. Brief: `~/out/morning.json` (from `prebuilt/brief_morning.json` with team names restored, see common.md 3b).
   Its `date` must be today; `prebuilt.data_run_ct` says which data run it used (say so if it is old). Do not
   rebuild it by hand unless `prebuilt/status.json` reports an error for `morning` or the date is not today.
   (Interactive sessions: `python tools/brief.py snapshots out/brief.json --kind morning --no-log --teams ~/teams.json`.)
   The actions and the page's Week ahead card must show ONE stream plan. `brief.py` uses `daily` (add on every day
   the gain is worth it; Mike's choice, 2026-10-22) unless you pass `--plan low_effort` (few adds, then hold); the doc's `week.plan_used` records which, and
   the card draws that plan. Pick the plan when you build. Never hand-write actions from the other plan (that is how
   the top section and the card once named different players). If the newest data run is from an earlier day,
   brief.py rebuilds EVERY section (lineup, odds, moves, week plan) for today from that data and adds a "Data warning"
   note; do not add your own notes about stale cards. A planned swap that adds nothing on its first day is moved to
   the day it starts paying off.
1b. Week plan: `out/brief.json` has a `week` block (day-by-day slot coverage, the streaming-spot plan) built
   by `relay/weekplan.py`. The action marked "Week plan" is today's call for the streaming spot; the "Plan ahead"
   action lists the later adds and the light days. The plan replaces the engine's single-day swap moves. Plan adds are
   made in the morning, before the day's first tip. Trade ideas live in their own `trades` block (the page's Trades
   card): `trades.ideas` passed both bars (clearly helps Mike and clearly helps the partner), `trades.near` are the
   closest misses. Do not invent trades and do not edit this block; if news rules out a player in an idea for weeks
   (new long injury), add one note saying that idea is off until he returns.
   `trades.offers` are open trade offers from ESPN (since 2026-11-24): `kind` `offer_received` (another team proposed
   it; Mike has not answered) or `offer_sent` (Mike proposed it). An offer is NOT an accepted trade: never plan
   around it, never call it "pending" or say it will process. brief.py puts a "Trade offer" action first (kind
   `trade_offer`) with the model's verdict (accept, close call or decline), the gain for each side (Mike's is scored mostly on the title weeks), the
   categories it moves, any keeper-four change, the best counter idea with that team, and when it lapses. Keep that
   action as written; if news changes a player in it (new long injury), add one sentence to its `why`.
1c. Next opponent (last 3 days of a matchup only): `out/brief.json` has a `next_opponent` block (forecast vs next
   week's opponent, games by day, how they have played, their key players and injuries) and the page shows it as the
   "Next opponent" card. Rule (Mike, 2026-10-24): this week comes first. The only next-week move is the streaming
   spot, and the planner already wrote it into the stream plan (days marked `carry`), so the actions, Week ahead card
   and this card agree. Never suggest any other move for next week (drops, trades, lineup) in notes or the summary.
   If news changes a carry add, edit the plan day as in step 2 and update `next_opponent.carry` to match: change
   `end_holder`, `end_holder_id` and `monday_holder` to the new end-of-week streamer and keep `changed: false`.
   Set `changed: true` only when you also fill `player`, `team`, `pos`, `from_date`, `this_week_cost`,
   `next_week_gain` and `replaces` (the page reads them; on Oct 25 a bare `changed: true` printed "add () on
   Invalid Date" and "NaN"). Do not mention
   the card on other days; `next_opponent` is null then.
1d. Lineup check (since 2026-12-21): `lineup_check` compares Mike's saved ESPN lineup (this morning's data, before
   his moves) with the lineup card. ESPN keeps a lineup from day to day, so after a light night of streamer adds the
   stars start the next day on the bench (Dec 16: AD, Trae Young and Darius Garland sat; about 58 points lost).
   When `lineup_check.needed` is true, brief.py already put the action "After today's adds, make sure your ESPN lineup
   is set: start ...; bench ..." first (right after any IR activation) and set `headline` to it. Keep both. Never
   write "No moves today" (or "nothing to do") in the headline or summary while it is needed; the summary says to
   set the lineup. An action with `lineup_warning` ("Tomorrow (N games): your stars will start on the bench after
   today's adds") stays as written; mention it in the summary. Do not edit `lineup_check`.
2. News check (about 5 searches): late injury, rest and lineup news for the user's players with games today, the
   top recommended pickups (today's planned add and the next day's), and the opponent's key players. If a planned
   player is hurt or his minutes are cut, use one of the step's `alternatives` (or hold the current streamer) and say
   why. Edit BOTH the action and that day in `week.stream_plan.plans[<plan_used>].days` (`occupant`, `team`, `drop`,
   `swap`) so the Week ahead card shows the same players; never leave a note explaining a mismatch. If news changes
   any other recommendation (a starter ruled out), edit `actions` and `lineup` together and say why.
   Backups: every add action carries `backups` (up to 3 players, best first; the page shows them as chips) and
   the "Plan ahead" action carries `plan` with backups for each day. Free-agent status is only as fresh as the
   data run, and another manager can take a player at any time. Never drop the backups when you edit an action,
   and if news rules out a planned add, promote the first healthy backup (its lineup card is in lineup_options).
   IR activations come first. A healthy player in an IR slot makes ESPN refuse EVERY add, so when
   `ir_activations` is not empty the brief's first action is "Drop X, then move Y off IR" (marked `activate`).
   "Drop Y from IR." (also marked `activate`, since 2026-12-31) means today's plan does not keep Y: he is cut from IR
   and never activated. That opens no active spot, so the add below it still names its own drop. Keep both.
   ESPN's tag decides who is healthy: a player ESPN still tags Out may stay on IR even when his listed return date
   has arrived, so do not write an activation for him until the tag changes.
   An action marked `deadline` (early first tip, or moves already closed) stays first, above everything, and its time
   goes in the headline and summary. When `roster_deadline.closed` is true, add no roster move of your own. Keep an
   action marked `early_tomorrow` too.
   "Check X before tip: Out, but due back today." (marked `due_back`, since 2026-12-31) names a player the plan does
   not count on. Keep it, and put his latest status in its `why` if the news check finds one.
   Exception (since 2026-12-25): "Keep X on IR today. Make no adds." (marked `hold`) means X has no game left today
   and bringing him back would cost players who fill slots tonight. Keep it as written: add nobody, activate nobody.
   The "Plan ahead" line names his return day. If ESPN lists him out again, the hold no longer matters.
   Never put an add ahead of an activation, and never write an add that needs a roster spot while a healthy player sits on IR.
   Before writing actions, check that each player in `lineup.ir` is still out (news or ESPN status). If one is
   healthy and the brief has no activation for him (the data run predates the news), make the activation the first
   action, pick the drop the same way (a non-protected player; ask `tools/ask.py` in interactive sessions), and
   cancel any add that the drop would need. If the activation says "your call" (every drop is a keeper or top 10),
   leave the adds out until Mike chooses. "Plan ahead: <day>: X is expected back" actions name the drop for the
   day an IR player returns; an IR move marked "short stash" means the add into his spot is temporary. Both hold
   under every strategy (since 2026-11-27 also under fill_all, planned on the roster after today's adds); keep
   them, and the morning brief on that day decides the final drop.
   IR moves: an `ir` action is only valid while ESPN shows the player Out. Check his current status in the news
   check (rest-night designations often flip to day-to-day by morning). If he is day-to-day, remove the IR action
   and the open-spot add that depends on it, and fix `lineup` to match.
   The lineup card shows today's lineup AFTER the recommended moves (`lineup.after_moves` lists them). If you change
   or cancel a move, take the matching ready-made card from `lineup_options` and set it as `lineup`: the key is the
   alternative's player id (switch to that alternative) or `hold:<planned player id>` (skip the planned add). If no
   option fits, edit `lineup` by hand and say so in the notes.
3. Expert calls (about 3 searches): today's public fantasy basketball waiver, streaming and start/sit articles (for
   example ESPN, CBS, Yahoo, NBC Sports, FantasyPros, Hashtag Basketball, RotoBaller, Basketball Monster).
   Collect up to 15 specific calls: `{date, source, url, player, call, horizon_days, note}` where call is one of
   add, stream, start, sit, drop, buy, sell, hold; horizon 1 for tonight-only calls, 7 for weekly adds, 14 for
   buy/sell. Save them to the brief page database: ArtifactData set `calls/<date>` = `{"date": ..., "calls": [...]}`.
   Put up to 6 calls that matter to today's decisions in the brief's `experts` (`source, url, player, call, note`).
4. Judgment fields in `out/brief.json`:
   - `headline`: one sentence on what matters most today (mention any game that tips before 6 PM Central).
   - `summary`: two or three sentences on the matchup state and the plan, including any light day ahead (a day with 4+
     empty slots) and the next planned add.
   - Any day with an `offer_received` in `trades.offers`: one summary sentence with the offer and the verdict
     (for example "<partner> offered X for Y: decline, it costs you about 0.8 categories a week"). It is Mike's call.
   - Mondays and the first day of a matchup: if `trades.ideas` is not empty, mention the best idea in one summary
     sentence (partner, who goes, who comes). The Trades card has the details. Trades are Mike's call; never imply
     they are urgent.
   - `news`: `[{player, text, source, url}]`, only items that affect a decision.
   - `notes`: keep any line that starts with "Data warning" (the data run behind the brief is old); say so in the summary too.
   - The `yesterday` card's notes can include "Bench cost: about N PTS, ..." (brief starters who sat on Mike's bench
     and played). Keep it; mention it in the summary when it is there.
4b. Strategy lab: `out/brief.json` already has `lab` from the data job, and `strategy` says which strategy the actions
   follow (`relay/strategy.json`, Mike approves every switch). If `lab.ready` is set, brief.py already put the "Ready
   to switch" action at the top; mention it in the summary. If `lab.switch_back` is set, the "Switch back?" action is
   at the top; mention that too. Never switch strategies on your own. Row statuses: `proven` = the strategy in use
   passes the proof rule against the previous plan; `trails_active` = it beats the previous plan but not the plan
   in use by 0.5, so it is not a switch candidate (never call it ready). Mondays: add one line to the weekly review with
   each strategy's edge and status. When the active strategy is not `current`, the actions come from that strategy
   and the Week ahead card shows no streaming plan; if news changes one of its moves, edit `actions` and `lineup`
   together as in step 2.
4c. Nightly audit (since 2026-12-25): `audit` explains the latest night with games, in expected categories: who
   played, how they played, the lineup and the opponent. Never edit it. Put one sentence from `audit.headline` in the
   summary (its date matters when last night had no games). If `audit.mistakes` is not empty, say what to do
   differently today; if `audit.repeats` is not empty, say it has happened more than once in two weeks. If
   `audit.status` is `provisional`, say ESPN had not finished the night and draw no conclusion. One night is never a
   reason to suggest a strategy change: performance and the opponent are mostly luck.
5. Mondays (or the first day of a new matchup): weekly review. Skip it, and leave `weekly` null, until a matchup
   has finished (the brief's `matchup_period` is 2 or later and `ledger/summary.json` exists).
   - Decisions: read `ledger/summary.json` (graded by the data job): `add_win_rate`, `adds_graded`, `add_edge`,
     `misses`. They cover the strategy in use (from `adds_since`). Since 2026-12-25 each add is graded against the
     average of its own backups that night, so the rate is lower than in older reviews (75 to 78%, graded against zero).
     Never compare the two, and never call the drop a decline. 50% means no better than the backups.
   - Expert calls: export the page database collection `calls` (ArtifactData list with `out_dir` ~/calls). Grade
     each call whose horizon has finished by looking it up in `prebuilt/call_values.csv` (player by name or id,
     `start` = the call's date, `horizon_days` = its horizon) and applying the rule in
     `prebuilt/call_values_meta.json`; then build `sources` per source: `n`, `hits`, `shrunk_rate`, `trust`.
     A small script you write yourself for this is fine; do not run `tools/grade.py` in a scheduled run.
   - Lineup misses: `ledger/summary.json` `lineup_misses.last_week.text` (brief starters who sat on Mike's ESPN
     bench and played, and what it cost). Copy it as `weekly.lineup_misses`, word for word. If
     `lineup_misses.season.days` is 2 or more, one lesson names it as a repeat.
   - Audit: on the first day of a matchup `audit.week` covers the whole matchup that just ended. One lesson may use it
     (for example "most of the loss was the opponent's Sunday, plus one lineup mistake"). The season is in
     `ledger/audit/summary.json`.
   - Fill `weekly`: `result` (last matchup's category score), `add_win_rate`, `adds_graded`, `misses`, `sources`,
     `lineup_misses`, and 1 to 3 `lessons` (patterns only, never one-off outcomes). Append one line summarizing the week to the
     project doc `claude/log/decisions.md`.
6. Publish: ArtifactData batch on the brief page: set `brief/latest` and set `briefs/<date>-morning` from
   `~/out/morning.json` (read `brief/latest` first to get its version for `if_version`). The extra keys
   `prebuilt`, `move_ids` and `lineup_options` can stay; the page ignores them.
7. End with a two-line summary.
