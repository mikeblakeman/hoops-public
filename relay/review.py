"""Prior-day review: how did yesterday go compared with the projection?

Actual: ESPN's official matchup scoreboard, day D = scoreboard(D+1) - scoreboard(D)
(the first day of a matchup starts from zero). Projected: the category totals the
model expects from each team's best lineup out of its roster that day, using the
pre-game projection. Your own players are listed line by line from the daily
stat lines.
"""
from datetime import date, timedelta
from pathlib import Path

from . import history as H
from . import matchup as MU

CATS = ["PTS", "FGM", "FTM", "3PM", "REB", "AST", "STL", "BLK", "DD", "FG%", "FT%", "3PT%"]
SHOW = ["PTS", "REB", "AST", "3PM", "STL", "BLK"]
SID = {"PTS": "0", "BLK": "1", "STL": "2", "AST": "3", "REB": "6", "FGM": "13", "FGA": "14",
       "FTM": "15", "FTA": "16", "3PM": "17", "3PA": "18", "DD": "37"}
OFF = {"BE", "IR"}


def _totals(t):
    """Category totals from component sums."""
    out = {c: t.get(c, 0.0) for c in ("PTS", "FGM", "FTM", "3PM", "REB", "AST", "STL", "BLK", "DD")}
    for c, (m, a) in {"FG%": ("FGM", "FGA"), "FT%": ("FTM", "FTA"), "3PT%": ("3PM", "3PA")}.items():
        out[c] = t[m] / t[a] if t.get(a) else None
    return out


def _sum(lines):
    keys = ("PTS", "REB", "AST", "STL", "BLK", "3PM", "3PA", "FGM", "FGA", "FTM", "FTA", "DD")
    return {k: sum(x.get(k, 0.0) for x in lines) for k in keys}


def _from_board(b):
    return {k: H.num((b or {}).get(sid)) for k, sid in SID.items()}


def _winner(a, b):
    if a is None or b is None or abs(a - b) < 1e-9:
        return "tie"
    return "me" if a > b else "opp"


def _r(x, c):
    return None if x is None else (round(x, 3) if "%" in c else round(x, 1))


def _best_lineup(D, rows, proj, sp, day, ids=None):
    """Expected component sums from the best lineup the roster could field that day. ids: a list that receives
    the starters' player ids."""
    players = []
    for r in rows:
        if r.get("slot") == "IR":
            continue
        p = MU.make_player(D, r["player_id"])
        if not p or (sp, p["team"]) not in D.games:
            continue
        p["avail"] = MU.availability(r.get("injury_status"))
        if p["avail"] <= 0:
            continue
        if r["player_id"] in proj:
            p["line"] = {k: proj[r["player_id"]].get(k, 0.0) for k in H.PROJ_KEYS}
        players.append(p)
    st, _, _ = MU.assign(players, D.slots, lambda p: p["value"])
    if ids is not None:
        ids.extend(str(p["id"]) for p, _ in st)
    comp = [{k: p["line"][k] * p["avail"] for k in p["line"]} for p, _ in st]
    return _sum(comp), len(st)


COST = ["PTS", "REB", "AST", "3PM", "STL", "BLK"]
COST_ALL = COST + ["FGM", "FTM", "DD"]


def brief_starters(ledger, day):
    """The brief's starters for `day` from the decision ledger (ledger/decisions.csv rec `start`): the pre-lock
    build if it was logged, else the morning one. (None, None) when the ledger has neither."""
    if not ledger:
        return None, None
    recs = [r for r in H.rows(Path(ledger) / "decisions.csv") if r.get("date") == day and r.get("rec") == "start"]
    for kind in ("prelock", "morning"):
        ids = [r["player_id"] for r in recs if r.get("kind") == kind]
        if ids:
            return ids, kind
    return None, None


def cost_text(cost):
    """'Bench cost: about 50 PTS, 20 REB, 20 AST' from a category dict (only counts of 1 or more)."""
    parts = [f"{round(cost[k])} {k}" for k in COST if round(cost.get(k, 0)) >= 1]
    return ("Bench cost: about " + ", ".join(parts)) if parts else ""


MATCH = ["PTS", "REB", "AST", "STL", "BLK", "3PM", "FGM", "FGA", "FTM", "FTA"]


def _counted(played, official, saved_active):
    """Which of Mike's players ESPN counted that day: the set of players who played whose lines add up to his
    official daily totals, closest to the saved lineup. Mike can change his lineup after the last data run (Dec 16:
    he moved Brunson, Zion and LaVine in after the 5:30 PM run), so the saved lineup alone overstates a miss.
    None when no set matches (or there are too many players to search)."""
    ids = sorted(played)
    if len(ids) > 16:
        return None
    best = None
    for mask in range(1 << len(ids)):
        tot = dict.fromkeys(MATCH, 0.0)
        pick = [ids[i] for i in range(len(ids)) if mask >> i & 1]
        for pid in pick:
            for k in MATCH:
                tot[k] += played[pid].get(k, 0.0)
        if all(abs(tot[k] - official.get(k, 0.0)) < 0.5 for k in MATCH):
            moved = len(set(pick) ^ (saved_active & set(ids)))
            if best is None or moved < best[0]:
                best = (moved, set(pick))
    return best[1] if best else None


def bench_misses(day_lines, my_rows, starters, n_slots, official=None):
    """Brief starters who sat on Mike's ESPN bench and played (claude/engine/lineup-check-spec.md item 6).

    day_lines: {player_id: actual line} for the day. my_rows: Mike's last saved lineup that day
    (history/lineups/<day>.csv). starters: the brief's starter ids. official: Mike's official ESPN totals for the
    day (components); with them the cost is exact: what the brief's starters scored minus what ESPN counted, and
    the missed players are found from the totals, not from the saved lineup (which can be older than the tips).
    Without them: the missed players are the brief starters on the saved bench who played, minus the lowest-scoring
    active players they would have replaced (empty slots and players with no stat line cost nothing to fill).
    Returns None when no brief starter sat and played, else {players, displaced, cost, text, exact}."""
    st = {str(i) for i in starters or ()}
    rows = [r for r in my_rows if r.get("slot") != "IR"]
    name = {str(r["player_id"]): r.get("name", "") for r in rows}
    played = {str(r["player_id"]): day_lines[str(r["player_id"])] for r in rows if day_lines.get(str(r["player_id"]))}
    saved_active = {str(r["player_id"]) for r in rows if r.get("slot") not in OFF}
    if official and played and not any(official.get(k) for k in MATCH):
        official = None   # a scoreboard saved before ESPN processed the day (Dec 15 2026 read 0): not usable
    counted = _counted(played, official, saved_active) if official else None
    if counted is not None:
        misses = [pid for pid in played if pid in st and pid not in counted]
        if not misses:
            return None
        brief = [pid for pid in played if pid in st]
        cost = {k: sum(played[p].get(k, 0.0) for p in brief) - official.get(k, 0.0) for k in COST_ALL}
        displaced = [pid for pid in counted if pid not in st]
    else:
        misses = [str(r["player_id"]) for r in rows if r.get("slot") == "BE" and str(r["player_id"]) in st
                  and str(r["player_id"]) in played]
        if not misses:
            return None
        active = [r for r in rows if r.get("slot") not in OFF]
        free = max(0, n_slots - len(active)) + sum(1 for r in active if str(r["player_id"]) not in played)
        sit = sorted([str(r["player_id"]) for r in active if str(r["player_id"]) in played
                      and str(r["player_id"]) not in st], key=lambda p: played[p]["PTS"])
        displaced = sit[:max(0, len(misses) - free)]
        cost = {k: sum(played[p].get(k, 0.0) for p in misses) - sum(played[p].get(k, 0.0) for p in displaced)
                for k in COST_ALL}
    cost = {k: round(v, 1) for k, v in cost.items()}
    return {"players": [{"name": name[p], "act": {k: round(played[p][k]) for k in SHOW}} for p in misses],
            "displaced": [name[p] for p in displaced], "cost": cost, "text": cost_text(cost),
            "exact": counted is not None}


def official_day(D, snap, day, me=None):
    """Mike's official ESPN component totals for `day` (scoreboard after minus before), or None."""
    me = me or D.my_tid
    d0 = date.fromisoformat(day)
    mp, _, row = MU.current_period(D, d0)
    if not row or row["end"] == day:
        return None if not row else _official_last_day(D, snap, day, row, me)
    after = H.load_scores(snap, (d0 + timedelta(days=1)).isoformat())
    before = H.load_scores(snap, day)
    first = row["start"] == day
    if after is None or (before is None and not first):
        return None
    return {k: _from_board(after.get(me)).get(k, 0) - (0 if first else _from_board((before or {}).get(me))[k])
            for k in SID}


def _official_last_day(D, snap, day, row, me):
    """The last day of a matchup: ESPN's final for the period minus the scoreboard entering the day."""
    try:
        fin = H.load_final(snap, row["matchup_period"])
    except Exception:  # noqa: BLE001
        return None
    before = H.load_scores(snap, day)
    if not fin or before is None:
        return None
    end = fin.get(str(me))
    if not isinstance(end, dict):
        return None
    return {k: _from_board(end).get(k, 0) - _from_board(before.get(me))[k] for k in SID}


def lineup_misses(snap, ledger, start, end, lines=None, D=None):
    """Every day in [start, end] where a brief starter sat on Mike's bench and played (the Monday review's
    "lineup misses" line). Uses the ledger's logged starters; days without them are skipped.
    Returns {start, end, days: [{date, names, cost, text}], count, cost, text}."""
    snap = Path(snap)
    lines = H.daily_lines(snap) if lines is None else lines
    D = D or MU.Data(snap)
    days, total, maybe = [], {k: 0.0 for k in COST_ALL}, []
    for day in sorted(d for d in lines if start <= d <= end):
        ids, _kind = brief_starters(ledger, day)
        if not ids:
            continue
        my_rows = [r for r in H.rows(snap / "history" / "lineups" / f"{day}.csv") if r["team_id"] == D.my_tid]
        if not my_rows:
            continue
        try:
            off = official_day(D, snap, day)
        except Exception:  # noqa: BLE001
            off = None
        m = bench_misses(lines[day], my_rows, ids, len(D.slots), off)
        if not m:
            continue
        row = {"date": day, "names": [p["name"] for p in m["players"]], "cost": m["cost"], "text": m["text"],
               "exact": m["exact"]}
        if not m["exact"]:
            maybe.append(row)   # only the last saved lineup says so; Mike may have fixed it before the tips
            continue
        for k in COST_ALL:
            total[k] += m["cost"][k]
        days.append(row)
    total = {k: round(v, 1) for k, v in total.items()}
    dow = lambda d: date.fromisoformat(d).strftime("%a %-m/%-d")  # noqa: E731
    if days:
        text = (f"Lineup misses: {len(days)} day{'s' if len(days) != 1 else ''} "
                f"({', '.join(dow(d['date']) for d in days)}) with brief starters on your bench who played. "
                f"{cost_text(total).replace('Bench cost', 'Cost')}.")
    else:
        text = "Lineup misses: none found. Every brief starter who played counted in ESPN."
    if maybe:
        text += (f" Not checkable from ESPN's daily totals: {', '.join(dow(d['date']) for d in maybe)} (the last saved "
                 "lineup had brief starters on the bench).")
    return {"start": start, "end": end, "days": days, "unchecked": maybe, "count": len(days), "cost": total,
            "text": text}


def board_unfinished(official, day_lines, saved, later):
    """True when a team's official totals for a day cannot be right: the scoreboard was saved before ESPN finished
    the night (all zeros while saved starters played), or it carries an earlier night too (more points than everyone
    on the roster scored). saved / later: the team's lineup rows that day and the next morning (late adds)."""
    pts = lambda ids: sum(day_lines[i].get("PTS", 0.0) for i in ids if i in day_lines)  # noqa: E731
    active = {str(r["player_id"]) for r in saved if r.get("slot") not in OFF}
    if not active:
        return False   # no saved lineup to check against
    everyone = {str(r["player_id"]) for r in list(saved) + list(later)}
    if not any(official.get(k) for k in MATCH):
        return pts(active) > 0
    # 50: a player added after the afternoon run and dropped by morning is in neither lineup (12 to 19 PTS on four
    # nights this season); a night counted twice was off by 130 or more
    return official.get("PTS", 0.0) > pts(everyone) + 50


def yesterday(snap, day=None, ledger=None):
    """ledger: decision ledger directory. The bench-cost line compares the saved lineup with the brief's logged
    starters for the day; without a ledger it uses the best lineup the model could field."""
    snap = Path(snap)
    lines = H.daily_lines(snap)
    if not lines:
        return None
    day = day or max(lines)
    if day not in lines:
        return None
    D = MU.Data(snap)
    sp = next((s for s, d in D.sp_dates.items() if d == day), None)
    if sp is None:
        return None
    d0 = date.fromisoformat(day)
    mp, _, row = MU.current_period(D, d0)
    opp = MU.opponent(D, mp) if mp else None
    if not opp:
        return None
    if row and row["end"] == day:
        # Last day of a matchup: the next day's scoreboard already belongs to the new period (all zeros),
        # so "after minus before" would give negative stats. Skip the card rather than show wrong numbers.
        return None
    # official results for the day
    after = H.load_scores(snap, (d0 + timedelta(days=1)).isoformat())
    before = H.load_scores(snap, day)
    first_day = bool(row) and row["start"] == day
    if after is None or (before is None and not first_day):
        return None
    me_act = {k: _from_board(after.get(D.my_tid)).get(k, 0) - (0 if first_day else _from_board((before or {}).get(D.my_tid))[k])
              for k in SID}
    op_act = {k: _from_board(after.get(opp)).get(k, 0) - (0 if first_day else _from_board((before or {}).get(opp))[k])
              for k in SID}
    lrows = H.rows(snap / "history" / "lineups" / f"{day}.csv")
    nrows = H.rows(snap / "history" / "lineups" / f"{(d0 + timedelta(days=1)).isoformat()}.csv")
    for tid, act in ((D.my_tid, me_act), (opp, op_act)):
        if board_unfinished(act, lines[day], [r for r in lrows if r["team_id"] == tid],
                            [r for r in nrows if r["team_id"] == tid]):
            return None   # no recap is better than a wrong one (Dec 23 2026 showed 0 to 0 for Dec 22)
    # projection
    proj, exact = H.proj_for(snap, day)
    have = {r["team_id"] for r in lrows}
    approx_opp = opp not in have
    my_rows = [r for r in lrows if r["team_id"] == D.my_tid] or [r for r in D.roster if r["team_id"] == D.my_tid]
    op_rows = [r for r in lrows if r["team_id"] == opp] or [r for r in D.roster if r["team_id"] == opp]
    model_ids = []
    pe, n_me = _best_lineup(D, my_rows, proj, sp, day, model_ids)
    oe, n_op = _best_lineup(D, op_rows, proj, sp, day)
    pe, oe, pa, oa = _totals(pe), _totals(oe), _totals(me_act), _totals(op_act)
    cats, pw, aw = [], 0, 0
    for c in CATS:
        pwin, awin = _winner(pe[c], oe[c]), _winner(pa[c], oa[c])
        pw += pwin == "me"
        aw += awin == "me"
        cats.append({"cat": c, "proj_me": _r(pe[c], c), "proj_opp": _r(oe[c], c),
                     "act_me": _r(pa[c], c), "act_opp": _r(oa[c], c),
                     "proj_win": pwin, "act_win": awin, "matched": pwin == awin})
    # your players, line by line
    players = []
    for r in my_rows:
        if r.get("slot") == "IR":
            continue
        pid = r["player_id"]
        p = proj.get(pid)
        plays = (sp, r.get("pro_team") or "") in D.games
        a = lines[day].get(pid)
        if not (a or (plays and r.get("slot") not in OFF)):
            continue
        players.append({"name": r.get("name", ""), "slot": r.get("slot"), "played": bool(a),
                        "proj": {k: round(p[k], 1) for k in SHOW} if p else None,
                        "act": ({k: round(a[k]) for k in SHOW} | {"MIN": round(a["MIN"])}) if a else None})
    order = {"BE": 99}
    players.sort(key=lambda x: (order.get(x["slot"], 0), -(x["act"] or {}).get("PTS", 0)))
    notes = []
    dnp = [p["name"] for p in players if not p["played"]]
    if dnp:
        notes.append("Scheduled to play but no stat line: " + ", ".join(dnp) + ".")
    played = [p for p in players if p["played"] and p["proj"] and p["slot"] not in OFF]
    if played:
        gap = sorted(played, key=lambda p: p["act"]["PTS"] - p["proj"]["PTS"])
        notes.append(f"Biggest PTS gaps: {gap[-1]['name']} ({gap[-1]['act']['PTS'] - gap[-1]['proj']['PTS']:+.0f}), "
                     f"{gap[0]['name']} ({gap[0]['act']['PTS'] - gap[0]['proj']['PTS']:+.0f}).")
    bench = [p for p in players if p["slot"] in OFF and p["played"]]
    if bench:
        top = max(bench, key=lambda p: p["act"]["PTS"])
        notes.append(f"On your bench and played: {top['name']} ({top['act']['PTS']} PTS).")
    # bench cost: brief starters who sat on the ESPN bench and played (lineup-check-spec.md item 6)
    ids, src = brief_starters(ledger, day)
    if not ids and lrows:
        ids, src = model_ids, "model"
    bc = bench_misses(lines[day], [r for r in lrows if r["team_id"] == D.my_tid], ids, len(D.slots),
                      me_act) if ids else None
    if bc:
        who = "brief" if src != "model" else "best lineup"
        notes.append(f"{bc['text']} ({', '.join(p['name'] for p in bc['players'])} sat on your bench and played; "
                     f"the {who} started {'him' if len(bc['players']) == 1 else 'them'})"
                     + ("." if bc["exact"] else ". Estimate from the last saved lineup: ESPN's daily totals could not "
                        "confirm it, so a late lineup change may not show."))
        bc["source"] = src
    return {"date": day, "opponent_team_id": opp, "projection_exact": exact, "approx_opp_lineup": approx_opp,
            "starters_projected": [n_me, n_op], "cats": cats, "proj_cats_won": pw, "act_cats_won": aw,
            "matched": sum(1 for x in cats if x["matched"]), "players": players, "notes": notes,
            "bench_cost": bc}
