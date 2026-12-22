"""Lineup check: Mike's saved ESPN lineup vs the brief's recommended lineup (claude/engine/lineup-check-spec.md).

Why (Week 9, lost 4-8): on Wed Dec 16, a 13-game night, the morning brief and the pre-lock check both said "No
moves today". Their lineup card started Anthony Davis, Zion Williamson, Jalen Brunson, Trae Young, Zach LaVine and
Darius Garland, but Tuesday's fill-every-slot adds had pushed all six to the bench in ESPN, and ESPN keeps a
lineup from day to day. The 4:21 PM data had the saved lineup and nobody compared it. The team scored 131 points
that night; the brief's lineup would have scored about 181, plus about 20 rebounds and 20 assists.

`snapshots/rosters.csv` `slot` is Mike's saved ESPN lineup at the data run (PG ... UT, BE, IR) and
`lineup_locked` says whether that player's game had started. `history/lineups/<date>.csv` keeps each day's last
saved lineup (all teams), so a past day can be replayed with `saved_rows(path=...)`.
"""
import csv
import json
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

CT = ZoneInfo("America/Chicago")
OFF = {"BE", "IR"}
LIGHT_MAX_GAMES = 6      # a day with this many NBA games or fewer is a light day (fill_all adds streamers)
HEAVY_MIN_GAMES = 9      # a day with this many games or more is a heavy day (the stars play)
NEXT_DAY_MIN_ADDS = 3    # adds on a light day that put streamers into the active slots
NEXT_DAY_MIN_BENCHED = 3 # or: this many players idle today, off the active slots in ESPN, who play tomorrow


def _rows(p):
    p = Path(p)
    if not p.exists() or p.stat().st_size == 0:
        return []
    with p.open() as f:
        return list(csv.DictReader(f))


def _true(x):
    return str(x).strip().lower() in ("true", "1", "yes")


def tip_label(tip):
    """'19:30' -> '7:30 PM'."""
    if not tip:
        return "time TBD"
    try:
        h, m = (int(x) for x in str(tip).split(":")[:2])
    except ValueError:
        return str(tip)
    return f"{(h - 1) % 12 + 1}:{m:02d} {'AM' if h < 12 else 'PM'}"


def tipped(day, tip, now):
    """Has a game on ISO `day` at `tip` ('HH:MM' CT) started by `now`? Unknown tip: only past days."""
    if now is None:
        return False
    today = now.astimezone(CT).date().isoformat()
    if day != today or not tip:
        return day < today
    try:
        h, m = (int(x) for x in str(tip).split(":")[:2])
    except ValueError:
        return False
    return now.astimezone(CT) >= datetime.fromisoformat(day).replace(hour=h, minute=m, tzinfo=CT)


def saved_rows(snap, my_tid=None, path=None):
    """Mike's saved ESPN lineup: his rows of rosters.csv (or of `path`, e.g. history/lineups/2026-12-16.csv)."""
    snap = Path(snap)
    if my_tid is None:
        my_tid = str(json.loads((snap / "status.json").read_text()).get("my_team_id"))
    return [r for r in _rows(path or (snap / "rosters.csv")) if str(r.get("team_id")) == str(my_tid)]


def lineup_diff(snap, doc_lineup, day, saved=None, D=None, now=None, skip_ids=(), data_day=None):
    """Compare the saved ESPN lineup with the brief's lineup for ISO date `day`.

    doc_lineup: the brief's lineup card (`doc["lineup"]`: starters with id, name, team, tip, slot).
    saved: Mike's saved rows (default: rosters.csv). skip_ids: players today's moves drop or move to IR (their
    own actions cover them). data_day: ISO date of the data run behind `saved`; ESPN's `lineup_locked` only counts
    on that day (a morning brief built in the evening for tomorrow ignores today's locks). now: Central time used
    to tell whether a game has tipped (None: only `lineup_locked`).

    Returns {day, bench_should_start, start_should_sit, empty_active, too_late, adds_to_start, needed}. Each player
    is {id, name, team, slot (ESPN), tip, opp, locked, game, out}. A player whose game has tipped goes in
    `too_late`, never in the other lists. `needed` is True when Mike has something to change in ESPN: a brief
    starter on his bench, or an active player with a game the brief does not start. A player with no game (or
    out) left in an active slot is listed in `start_should_sit` but alone is harmless, so it does not set it.
    """
    from . import matchup as MU
    D = D or MU.Data(snap)
    saved = saved_rows(snap, D.my_tid) if saved is None else saved
    skip = {str(i) for i in skip_ids or ()}
    sp = next((s for s, d in D.sp_dates.items() if d == day), None)
    starters = {str(p["id"]): p for p in (doc_lineup or {}).get("starters") or []}
    on_roster = {str(r["player_id"]) for r in saved}
    use_locks = data_day is None or data_day == day
    out = {"day": day, "bench_should_start": [], "start_should_sit": [], "empty_active": [], "too_late": [],
           "adds_to_start": [], "needed": False}

    def info(r):
        pid = str(r["player_id"])
        v = D.vals.get(pid) or {}
        team = v.get("pro_team") or r.get("pro_team") or ""
        g = D.games.get((sp, team)) if sp else None
        tip = (g or {}).get("tip_ct") or ""
        inj = (v.get("injury_status") or "").upper()
        locked = (use_locks and _true(r.get("lineup_locked"))) or (bool(g) and tipped(day, tip, now))
        return {"id": pid, "name": v.get("name") or r.get("name") or pid, "team": team, "slot": r.get("slot") or "BE",
                "tip": tip, "opp": (g or {}).get("opp", ""), "locked": bool(locked), "game": bool(g),
                "out": MU.availability(inj) == 0, "brief_slot": (starters.get(pid) or {}).get("slot")}

    used = []
    for r in saved:
        pid, slot = str(r["player_id"]), r.get("slot") or "BE"
        if slot == "IR" or pid in skip:
            continue
        if slot not in OFF:
            used.append(slot)
        p = info(r)
        if slot == "BE" and pid in starters:
            (out["too_late"] if p["locked"] else out["bench_should_start"]).append(p)
        elif slot not in OFF and pid not in starters:
            (out["too_late"] if p["locked"] and p["game"] else out["start_should_sit"]).append(p)
    out["adds_to_start"] = [{"id": pid, "name": p["name"], "team": p.get("team", ""), "tip": p.get("tip", "")}
                            for pid, p in starters.items() if pid not in on_roster]
    harmful = [p for p in out["start_should_sit"] if p["game"] and not p["out"]]
    if out["bench_should_start"]:
        free = list(D.slots)
        for s in used:
            if s in free:
                free.remove(s)
        out["empty_active"] = [{"slot": s, "holder": None, "why": "empty"} for s in free] + [
            {"slot": p["slot"], "holder": p["name"], "why": "out" if p["out"] and p["game"] else "no game"}
            for p in out["start_should_sit"] if not p["game"] or p["out"]]
    out["needed"] = bool(out["bench_should_start"] or harmful)
    for k in ("bench_should_start", "start_should_sit", "too_late"):
        out[k].sort(key=lambda p: (p["tip"] or "99", p["name"]))
    return out


def _names(ps, tips=False):
    return ", ".join(p["name"] + (f" ({tip_label(p['tip'])})" if tips and p.get("tip") else "") for p in ps)


def action(diff, phase="prelock", data_when=None):
    """The brief action for a non-empty diff ({kind: 'lineup', text, why}), or None.

    phase 'morning': the data comes before Mike's moves, so it reads "after today's adds, make sure these start".
    phase 'prelock': "Set your lineup in ESPN: start ...; bench .... Your saved lineup has them reversed."
    data_when: '4:21 PM' style time of the data run, named in the why."""
    if not diff or not diff.get("needed"):
        return None
    start = diff["bench_should_start"]
    sit = [p for p in diff["start_should_sit"] if p["game"] and not p["out"]]
    idle = [p for p in diff["start_should_sit"] if not p["game"] or p["out"]]
    bench = sit + (idle if start else [])
    parts = []
    if start:
        parts.append("start " + _names(start, tips=True))
    if bench:
        parts.append("bench " + _names(bench))
    body = "; ".join(parts)
    if phase == "morning":
        text = f"After today's adds, make sure your ESPN lineup is set: {body}."
    else:
        text = f"Set your lineup in ESPN: {body}."
    if start and sit:
        text += " Your saved lineup has them reversed."
    elif start:
        text += " Your saved lineup has them on the bench."
    else:
        text += " The brief does not start them today."
    src = f"the {data_when} CT data" if data_when else "the last data run"
    why = [f"ESPN keeps your lineup from day to day, so it does not move anyone back in for you. In {src}, "
           + (f"{_names(start)} {'is' if len(start) == 1 else 'are'} on your bench with a game tonight" if start
              else f"{_names(sit)} {'is' if len(sit) == 1 else 'are'} active but not in the brief's lineup")
           + "."]
    empty = [e for e in diff.get("empty_active") or [] if e["why"] == "empty"]
    if empty:
        why.append(f"{len(empty)} active slot{'s are' if len(empty) != 1 else ' is'} empty.")
    if idle and start:
        why.append(f"{_names(idle)} {'has' if len(idle) == 1 else 'have'} no game (or {'is' if len(idle) == 1 else 'are'}"
                   f" out), so {'his slot' if len(idle) == 1 else 'their slots'} can go to a starter.")
    if phase == "morning":
        why.append("This data is from before your moves today. Check the lineup again after your adds.")
    if diff.get("too_late"):
        why.append(f"Already locked (game started): {_names(diff['too_late'])}.")
    why.append("Each player locks at his own tip.")
    return {"kind": "lineup", "text": text, "why": " ".join(why), "lineup_check": True}


def next_day_warning(D, day, n_adds, today_lineup=None, slate=None):
    """A watch action for tomorrow when today is light and the brief adds NEXT_DAY_MIN_ADDS or more streamers: the
    streamers sit in the active slots, ESPN keeps that lineup, and the stars start tomorrow on the bench.
    slate: {ISO date: NBA games} (default: daily_slate.csv). Returns None when it does not apply."""
    from datetime import date as _date, timedelta
    if slate is None:
        slate = {r["date_ct"]: int(r.get("games") or 0) for r in _rows(Path(D.snap) / "daily_slate.csv")}
    tom = (_date.fromisoformat(day) + timedelta(days=1)).isoformat()
    g0, g1 = slate.get(day), slate.get(tom)
    if g0 is None or g1 is None or g0 > LIGHT_MAX_GAMES or g1 < HEAVY_MIN_GAMES:
        return None
    sp1 = next((s for s, d in D.sp_dates.items() if d == tom), None)
    tips = sorted(g["tip_ct"] for (s, _t), g in D.games.items() if s == sp1 and g.get("tip_ct"))
    first = tip_label(tips[0]) if tips else None
    idle = [p for p in (today_lineup or {}).get("no_game") or [] if p.get("why") != "out"]
    stars = [p for p in sorted(idle, key=lambda p: p.get("rank") or 999) if sp1 and (sp1, p.get("team")) in D.games]
    # Dec 22 2026: 3 games, then 15. The 7:00 AM build warned (7 adds to make). Once Mike made them, later builds had
    # 0 adds left and dropped the warning with seven stars off the active slots. So count the benched players too.
    slot = {str(r["player_id"]): r.get("slot") or "BE" for r in D.roster if str(r["team_id"]) == str(D.my_tid)}
    benched = [p for p in stars if slot.get(str(p.get("id"))) in OFF]
    if n_adds < NEXT_DAY_MIN_ADDS and len(benched) < NEXT_DAY_MIN_BENCHED:
        return None
    named = (stars if n_adds >= NEXT_DAY_MIN_ADDS else benched)[:7]
    cause = "after today's adds" if n_adds >= NEXT_DAY_MIN_ADDS else "unless you move them"
    text = (f"Tomorrow ({g1} games): your stars will start on the bench {cause}. Reset the lineup before "
            f"the {first or 'first'} tip.")
    why = (f"Today has {g0} games, so free-agent adds fill your active slots, and ESPN keeps that lineup tomorrow. "
           + (f"Move {_names(named)} back into the lineup (no game today, a game tomorrow). " if named else "")
           + "Tomorrow's brief leads with the lineup check if they are still benched.")
    return {"kind": "watch", "text": text, "why": why, "lineup_warning": True, "for_date": tom}
