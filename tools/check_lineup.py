"""Check my lineup: is the ESPN lineup set right now? One read-only answer, on demand.

Why: the lineup check in the brief (relay/lineupcheck.py) reads the last data run, so right after Mike makes his
moves it is out of date, and a missed reset costs games (Dec 16 and Dec 23 2026). This pulls only the rosters and the
injury report from ESPN (two calls), takes player values from the last data run, and says what to change, slot by slot.

  python tools/check_lineup.py snapshots --live         rosters from ESPN now (needs the ESPN_* env vars; GitHub only)
  python tools/check_lineup.py snapshots                rosters from the last data run
  options: --json FILE, --md FILE (GitHub run summary), --now 2026-12-26T10:05 (Central, tests and replays)

Order of the answer: players to bring off IR (ESPN blocks adds until then), lineup changes, slots still empty with the
brief's adds for them, then players to check before tip. Lineup changes keep everyone who can stay in his slot there,
so the list is as short as possible. A player whose game has started is never moved. It works on a temp copy: nothing
is written to snapshots/ or the ledger, and nothing can change ESPN.
"""
import argparse
import csv
import json
import os
import shutil
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from relay import lineupcheck as LC  # noqa: E402
from relay import matchup as MU  # noqa: E402
from relay import moves as MV  # noqa: E402

CT = ZoneInfo("America/Chicago")
WATCH = {"DAY_TO_DAY", "QUESTIONABLE", "DOUBTFUL"}


def _read(p):
    with Path(p).open(newline="") as f:
        return list(csv.DictReader(f))


def _write(p, rows, fields=None):
    with Path(p).open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields or list(rows[0]), extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)


def clock(dt):
    return dt.astimezone(CT).strftime("%-I:%M %p")


# ------------------------------------------------------------------ fresh rosters
def refresh(snap, client, now):
    """Rosters and injuries from ESPN into `snap` (a temp copy). Returns notes. Raises if the rosters are unusable:
    a wrong "all set" is worse than no answer."""
    from relay import normalize as N
    notes = []
    league = client.league(["mTeam", "mRoster"])
    rows = N.rosters(league)
    me = str(json.loads((snap / "status.json").read_text()).get("my_team_id"))
    if not any(str(r["team_id"]) == me for r in rows):
        raise RuntimeError("ESPN sent no roster for my team")
    _write(snap / "rosters.csv", rows)
    # injury tags: ESPN's roster entry always says NORMAL, but the player inside it carries the real tag
    tags = {}
    for t in league.get("teams") or []:
        for en in (t.get("roster") or {}).get("entries") or []:
            p = (en.get("playerPoolEntry") or {}).get("player") or {}
            if p.get("injuryStatus"):
                tags[str(en.get("playerId") or p.get("id"))] = p["injuryStatus"]
    vals = _read(snap / "valuations.csv")
    for v in vals:
        if v["player_id"] in tags:
            v["injury_status"] = tags[v["player_id"]]
    _write(snap / "valuations.csv", vals)
    if not tags:
        notes.append("ESPN sent no injury tags, so injuries are from the last data run.")
    try:
        inj = N.injuries(client.injuries())
        if inj:
            _write(snap / "injuries.csv", inj)
    except Exception as e:  # noqa: BLE001  return dates are a detail; the rosters are what matters
        notes.append(f"Injury return dates are from the last data run ({type(e).__name__}).")
    return notes


def hide_started(snap, day, now):
    """Free agents whose game has started cannot help today, so the fill must not offer them."""
    D = MU.Data(snap)
    sp = next((s for s, d in D.sp_dates.items() if d == day), None)
    vals = _read(snap / "valuations.csv")
    for v in vals:
        g = D.games.get((sp, v.get("pro_team")))
        if v.get("status") in MU.FREE and g and LC.tipped(day, g.get("tip_ct"), now):
            v["status"] = "STARTED"
    _write(snap / "valuations.csv", vals)


# ------------------------------------------------------------------ seating
def seat(players, slots, saved):
    """Seat every player (all are known to fit together) with as few changes as possible.
    players: [{id, pos}], slots: slot labels, saved: {id: ESPN slot now}. Returns {id: slot}."""
    best = {0: (0, ())}     # used-slots mask -> (players who stay put, slot index per player so far)
    for p in players:
        nxt = {}
        for mask, (stay, seats) in best.items():
            for i, s in enumerate(slots):
                if mask >> i & 1 or not p["pos"] & MU.SLOT_ELIG.get(s, set()):
                    continue
                # staying put first; then prefer moving nobody who is already active
                score = stay + (100 if saved.get(p["id"]) == s else 0)
                m = mask | 1 << i
                if m not in nxt or score > nxt[m][0]:
                    nxt[m] = (score, seats + (i,))
        best = nxt
    if not best:
        return {}
    _score, seats = max(best.values(), key=lambda v: v[0])
    return {p["id"]: slots[i] for p, i in zip(players, seats)}


def check(snap, now):
    """The answer as a dict (see text() for how it reads)."""
    snap = Path(snap)
    today = now.astimezone(CT).date()
    day = today.isoformat()
    D0 = MU.Data(snap).set_day(today)
    out = {"checked_ct": now.astimezone(CT).isoformat(timespec="seconds"), "day": day, "games": 0, "ok": True,
           "ir": [], "ir_hold": [], "ir_cut": [], "lineup": [], "too_late": [], "empty": [], "adds": [], "to_ir": [],
           "watch": [], "slots": [], "roster": [], "notes": [], "deadline": None}
    sp = next((s for s, d in D0.sp_dates.items() if d == day), None)
    rd = MU.deadline_info(D0, day, now.astimezone(CT))
    out["roster_deadline"], out["roster_closed"] = rd["tip"], rd["closed"]
    out["games"] = sum(1 for (s, _t) in D0.games if s == sp) // 2
    if not out["games"]:
        return out

    # the brief's own rules decide the moves: healthy players off IR, then a free agent into every empty slot
    from relay import strategies as S
    sid = MV.load_strategy()["active"]
    dec = {"activations": [], "moves": [], "ir_players": [], "bench": [], "activate_ids": [], "activate_drop_ids": [],
           "ir_drops": []}
    try:
        dec = S.real_decision(snap, today, sid)
    except Exception as e:  # noqa: BLE001  the lineup answer still stands without the add list
        out["notes"].append(f"Could not work out IR moves and adds ({type(e).__name__}). The lineup part still holds.")

    cuts = [x[k]["id"] for x in dec["ir_drops"] for k in ("player", "spot")]
    D = MU.post_activation(D0, dec["activate_ids"], dec["activate_drop_ids"] + cuts)
    ctx = MU._context(D, today)
    if ctx is None:
        raise RuntimeError(f"no matchup covers {day}")
    key, mine = ctx["key"], ctx["mine"]
    saved = {str(r["player_id"]): r.get("slot") or "BE" for r in D.roster if str(r["team_id"]) == D.my_tid}
    espn_lock = {str(r["player_id"]) for r in D0.roster if str(r["team_id"]) == D.my_tid
                 and LC._true(r.get("lineup_locked"))}
    act = {str(i) for i in dec["activate_ids"]}
    sit = {str(i) for i in dec["bench"]}

    def info(p):
        g = D.games.get((sp, p["team"])) or {}
        return {"id": p["id"], "name": p["name"], "team": p["team"], "tip": g.get("tip_ct") or "",
                "opp": g.get("opp", ""), "inj": p["inj"]}

    active = [p for p in mine if saved.get(p["id"]) != "IR"]
    has_game = [p for p in active if MU.plays(D, p, sp)]
    locked = {p["id"] for p in active if p["id"] in espn_lock
              or (MU.plays(D, p, sp) and LC.tipped(day, D.games[(sp, p["team"])].get("tip_ct"), now))}
    # seats held by players whose game has started cannot be used again
    free = list(D.slots)
    fixed = {}
    for p in active:
        s = saved[p["id"]]
        if p["id"] in locked and s not in LC.OFF:
            fixed[p["id"]] = s
            if s in free:
                free.remove(s)
    can = [p for p in has_game if p["id"] not in locked and p["avail"] > 0 and p["id"] not in sit]
    starters = [p for p, _s in MU.assign(can, free, key, True)[0]]
    seats = seat(starters, free, saved)

    # changes: starters who are not where they should be, then players who must give up a slot
    for p in starters:
        if saved[p["id"]] != seats[p["id"]]:
            out["lineup"].append(dict(info(p), frm=saved[p["id"]], to=seats[p["id"]], off_ir=p["id"] in act))
    room = list(free)
    for s in seats.values():
        room.remove(s)
    ids = {p["id"] for p in starters}
    for p in active:
        s = saved[p["id"]]
        if p["id"] in ids or p["id"] in fixed or s in LC.OFF:
            continue
        g = MU.plays(D, p, sp) and p["avail"] > 0
        if s in room and not g:
            room.remove(s)      # no game and nobody needs the slot: harmless, leave him
            continue
        into = next((m for m in out["lineup"] if m["to"] == s and "replaces" not in m), None)
        if into:                # ESPN swaps him out when the starter moves in: one move, not two
            into["replaces"] = p["name"]
            continue
        why = "hurts close categories today" if g and p["id"] not in locked and (key(p) < 0 or p["id"] in sit) else \
            "others rate higher" if g else "out" if MU.plays(D, p, sp) else "no game"
        out["lineup"].append(dict(info(p), frm=s, to="BE", why=why))
    order = {"BE": 1}
    out["lineup"].sort(key=lambda m: (order.get(m["to"], 0), m["tip"] or "99", m["name"]))

    # benched, playing, and already started: nothing to do, but say so
    out["too_late"] = [info(p) for p in has_game if p["id"] in locked and saved[p["id"]] == "BE" and p["avail"] > 0
                       and key(p) > 0 and any(p["pos"] & MU.SLOT_ELIG[s] for s in D.slots)]

    taken = list(fixed.values()) + list(seats.values())
    empty = list(D.slots)
    for s in taken:
        empty.remove(s)
    later = any(g.get("tip_ct") and not LC.tipped(day, g["tip_ct"], now) for (s, _t), g in D.games.items() if s == sp)
    out["empty"] = empty if later else []
    for a in dec["activations"]:
        row = {"name": a["player"]["name"], "tip": a.get("tip") or "", "drop": (a.get("drop") or {}).get("name"),
               "blocked": bool(a.get("blocked")), "options": [o["name"] for o in a.get("options") or []]}
        out["ir_hold" if a.get("hold") else "ir"].append(row)
    if rd["closed"]:        # adds, drops and IR moves count from tomorrow now
        dec = dict(dec, moves=[], ir_players=[], ir_drops=[], activations=[])
        out["ir"] = []
        out["notes"].append(f"No roster moves today: ESPN closed adds, drops and IR moves at {LC.tip_label(rd['tip'])}, "
                            "the day's first tip. Anything you do now counts from tomorrow.")
    out["ir_cut"] = [x["player"]["name"] for x in dec["ir_drops"]]
    if out["empty"]:
        games = {t: g for (s, t), g in D.games.items() if s == sp}
        for m in dec["moves"]:
            tip = (games.get(m["add"]["team"]) or {}).get("tip_ct") or ""
            if m["add"]["team"] in games and not LC.tipped(day, tip, now):
                out["adds"].append({"name": m["add"]["name"], "team": m["add"]["team"], "tip": tip,
                                    "drop": (m.get("drop") or {}).get("name"),
                                    "backups": [b["name"] for b in m.get("backups") or []]})
    out["watch"] = [info(p) for p in starters if (p["inj"] or "").upper() in WATCH] + [
        dict(info(p), due=True) for p in MU.due_back(D, mine, sp) if p["id"] not in locked
        and not (rd["closed"] and saved.get(p["id"]) == "IR")]

    by_slot = [(s, p) for p in mine for s in [fixed.get(p["id"]) or seats.get(p["id"])] if s]
    rank = {s: i for i, s in enumerate(MU.SLOT_ORDER)}
    out["slots"] = [dict(info(p), slot=s, started=p["id"] in fixed, change=p["id"] not in fixed and saved[p["id"]] != s)
                    for s, p in sorted(by_slot, key=lambda t: (rank[t[0]], info(t[1])["tip"]))]
    # who is on the roster now, so the brief page can tick off adds and drops already made
    out["roster"] = [{"id": str(x["player_id"]), "name": x.get("name"), "slot": x.get("slot")} for x in D0.roster
                     if str(x["team_id"]) == D0.my_tid]
    out["to_ir"] = [p["name"] for p in dec["ir_players"]]
    due = [m["tip"] for m in out["ir"] + out["lineup"] if m["tip"]]
    if out["ir"] and rd["tip"]:
        due.append(rd["tip"])
    out["deadline"] = min(due) if due else None
    out["ok"] = not (out["ir"] or out["lineup"])
    return out


# ------------------------------------------------------------------ words
WORD = {"BE": "bench", "IR": "IR"}


def _slot(s):
    return WORD.get(s, s)


def lines(r):
    """[(kind, text)]: kind is head, sub, item, plain."""
    out = []
    n = len(r["ir"]) + len(r["lineup"])
    if not r["games"]:
        return [("head", "NO GAMES TODAY. Nothing to set.")]
    if r["ok"]:
        out.append(("head", "ALL SET. Your ESPN lineup is right." if not r["adds"] else
                    f"LINEUP IS RIGHT, but {len(r['empty'])} slot{'s are' if len(r['empty']) != 1 else ' is'} still empty."))
    else:
        by = f" First tip that matters: {LC.tip_label(r['deadline'])}." if r["deadline"] else ""
        out.append(("head", f"FIX {n} THING{'S' if n != 1 else ''}.{by}"))
    if r["ir"]:
        out.append(("sub", "Bring off IR first (ESPN blocks adds until you do)"))
        for a in r["ir"]:
            tip = f", plays {LC.tip_label(a['tip'])}" if a["tip"] else ", no game left today"
            if a["blocked"]:
                out.append(("item", f"{a['name']}{tip}: your call on the drop ({' or '.join(a['options'])})"))
            else:
                out.append(("item", (f"Drop {a['drop']}, then activate {a['name']}" if a["drop"] else
                                     f"Activate {a['name']}, no drop needed") + tip))
    start = [m for m in r["lineup"] if m["to"] != "BE"]
    bench = [m for m in r["lineup"] if m["to"] == "BE"]
    if r["lineup"]:
        out.append(("sub", "Set in ESPN"))
        for m in start:
            out.append(("item", f"{m['name']}: {_slot(m['frm'])} to {m['to']}"
                        + (f", in for {m['replaces']}" if m.get("replaces") else "") + f" (tips {LC.tip_label(m['tip'])})"))
        for m in bench:
            out.append(("item", f"{m['name']}: {m['frm']} to bench ({m['why']})"))
    if r["adds"]:
        by = f" (make them before {LC.tip_label(r['roster_deadline'])}, the day's first tip)" if r["roster_deadline"] else ""
        out.append(("sub", f"Still empty after that: {', '.join(r['empty'])}. The brief's adds{by}"))
        for x in r["ir_cut"]:
            out.append(("item", f"Drop {x} from IR first (ESPN blocks adds until he leaves it)"))
        for x in r["to_ir"]:
            out.append(("item", f"Move {x} to IR first, if ESPN still shows him Out"))
        for a in r["adds"]:
            bk = f" Backups: {', '.join(a['backups'])}." if a["backups"] else ""
            out.append(("item", f"Add {a['name']} ({a['team']}, {LC.tip_label(a['tip'])}), "
                        + (f"drop {a['drop']}." if a["drop"] else "no drop needed.") + bk))
        out.append(("plain", "Run this check again after your adds: each one lands on your bench."))
    elif r["empty"]:
        out.append(("plain", f"Still empty: {', '.join(r['empty'])}. No adds to suggest now."))
    if r["ir_hold"]:
        out.append(("plain", "Leave on IR for now (no game left today): " + ", ".join(a["name"] for a in r["ir_hold"])
                    + ". ESPN blocks adds while they are there."))
    if r["watch"]:
        out.append(("plain", "Check before tip: " + ", ".join(
            f"{p['name']} ({p['inj'].replace('_', ' ').lower()}{' but due back today' if p.get('due') else ''}, {LC.tip_label(p['tip'])})" for p in r["watch"]) + "."))
    if r["too_late"]:
        out.append(("plain", "Too late, already started on your bench: " + ", ".join(p["name"] for p in r["too_late"]) + "."))
    for t in r["notes"]:
        out.append(("plain", "Note: " + t))
    return out


def source_line(r):
    return f"Checked {r['source']}. Player values: {r['values_from']} data run."


def text(r):
    out = []
    for kind, t in lines(r):
        out.append({"head": t, "sub": f"\n{t}:", "item": f"  - {t}", "plain": f"\n{t}"}[kind])
    if r["slots"]:
        out.append("\nYour lineup should be:")
        for p in r["slots"]:
            mark = "started" if p["started"] else "CHANGE" if p["change"] else "ok"
            out.append(f"  {p['slot']:<3} {p['name']} ({p['team']}) {LC.tip_label(p['tip'])}  {mark}")
    return "\n".join(out + ["", source_line(r)])


def markdown(r):
    out = []
    for kind, t in lines(r):
        if kind == "head":
            out.append(f"# {'✅' if r['ok'] and not r['adds'] else '🟡' if r['ok'] else '🔴'} {t}")
        else:
            out.append({"sub": f"\n### {t}\n", "item": f"- {t}", "plain": f"\n{t}"}[kind])
    if r["slots"]:
        out += ["", "### Your lineup should be", "", "| Slot | Player | Tip | |", "|---|---|---|---|"]
        for p in r["slots"]:
            mark = "started" if p["started"] else "**change**" if p["change"] else "ok"
            out.append(f"| {p['slot']} | {p['name']} ({p['team']}) | {LC.tip_label(p['tip'])} | {mark} |")
    return "\n".join(out + ["", source_line(r), ""])


def run(snap, now, client=None):
    """Check on a temp copy of `snap`. client: an EspnClient for rosters as of now (None: the last data run's)."""
    snap = Path(snap)
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp) / "snapshots"
        shutil.copytree(snap, work, ignore=shutil.ignore_patterns("debug", "preseason"))
        st = json.loads((work / "status.json").read_text())
        run_at = datetime.fromisoformat(st["run_ct"]).astimezone(CT) if st.get("run_ct") else None
        notes = refresh(work, client, now) if client else []
        hide_started(work, now.astimezone(CT).date().isoformat(), now)
        r = check(work, now)
    r["live"] = client is not None
    r["values_from"] = f"{run_at.strftime('%a')} {clock(run_at)}" if run_at else "last"
    r["source"] = f"live in ESPN at {clock(now)} CT" if client else f"the saved rosters from {r['values_from']} CT, not live"
    if run_at and run_at.date() != now.astimezone(CT).date():
        notes.append("Today's data run has not landed, so player values are from an earlier day.")
    r["notes"] += notes
    return r


def main():
    ap = argparse.ArgumentParser(description="Is my ESPN lineup set right now?")
    ap.add_argument("snap")
    ap.add_argument("--live", action="store_true")
    ap.add_argument("--json")
    ap.add_argument("--md")
    ap.add_argument("--now")
    a = ap.parse_args()
    now = datetime.fromisoformat(a.now).replace(tzinfo=CT) if a.now else datetime.now(CT)
    client = None
    if a.live:
        from relay.espn_client import EspnClient
        client = EspnClient(os.environ["ESPN_LEAGUE_ID"], int(os.environ.get("SEASON", "2027")),
                            os.environ.get("ESPN_S2"), os.environ.get("ESPN_SWID"))
    try:
        r = run(a.snap, now, client)
    except Exception as e:  # noqa: BLE001
        msg = f"COULD NOT CHECK your lineup: {type(e).__name__}: {e}"
        print(msg)
        if a.md:
            with open(a.md, "a") as f:
                f.write(f"# ⚠️ {msg}\n")
        sys.exit(1)
    print("===== LINEUP CHECK =====\n" + text(r) + "\n===== END =====")
    # one line for the Daily Brief page's "Check my lineup" button (its task saves this as lineup/latest)
    r["head"] = lines(r)[0][1]
    print("LINEUP_JSON " + json.dumps(r, separators=(",", ":")))
    if a.json:
        Path(a.json).write_text(json.dumps(r, indent=1))
    if a.md:
        with open(a.md, "a") as f:
            f.write(markdown(r))


if __name__ == "__main__":
    main()
