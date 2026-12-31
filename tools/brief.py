"""Turn the engine's brief_data.json into the brief document the page renders,
and log today's recommendations plus the alternatives to the decision ledger.

Usage:
  python tools/brief.py snapshots out/brief.json [--kind morning|prelock] [--no-log]

Claude then edits only the judgment fields (headline, summary, news, experts,
notes) before writing the document to the page's database as brief/latest.
"""
import argparse
import csv
import json
import shutil
import sys
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

CT = ZoneInfo("America/Chicago")
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from relay.moves import IDLE_GAIN, activation_moves, defer_idle_swap, load_final_week, load_strategy, select_moves  # noqa: E402,F401  (shared with the lab)

LEDGER = ROOT / "ledger"
DEC_FIELDS = ["date", "kind", "matchup_period", "rec", "player_id", "name", "team",
              "related_id", "related_name", "gain", "note"]
# When a day's log stops changing: the 7:23 AM brief and the pre-lock check (starts 5:13 PM, on the page by 5:20
# since 2026-12-31) are what Mike acts on. A later run
# sees his adds already made, so it would log a day with no adds (55 of 98 adds were lost that way, Nov 24 to Dec 24).
LOG_FREEZE = {"morning": (7, 23), "prelock": (17, 20)}
# the brief page renders every pickup as "Add X ... Drop Y"; a fill drops no one
OPEN_SPOT = {"id": "", "name": "no one (open spot)", "team": "", "pos": "", "inj": "", "line": {}, "helps": []}


def as_move(f):
    return dict(f, drop=OPEN_SPOT)


def plan_move(d, add=None):
    """A week-plan step (or one of its alternatives) as the page's move card."""
    a = add or d
    drop = ({"id": d.get("drop_id") or "", "name": d["drop"], "team": "", "pos": "", "inj": "", "line": {}, "helps": []}
            if d.get("drop") else OPEN_SPOT)
    return {"add": {"id": a["id"], "name": a.get("occupant") or a.get("name"), "team": a["team"], "pos": a["pos"],
                    "inj": "", "rank": a.get("rank"), "line": a.get("line", {}), "helps": a.get("helps", [])},
            "gain": a.get("day_gain", a.get("gain")), "games_left": a.get("games_left", 0),
            "plays_today": True, "helps": a.get("helps", []), "drop": drop}


def rows(p):
    p = Path(p)
    if not p.exists() or p.stat().st_size == 0:
        return []
    with p.open() as f:
        return list(csv.DictReader(f))


def sentence(t):
    return t if t.endswith(".") else t + "."


def pct(x):
    return f"{x:.3f}".lstrip("0") if isinstance(x, (int, float)) else "–"


def _dow(d):
    return datetime.strptime(d, "%Y-%m-%d").strftime("%a %-m/%-d")


def yesterday_doc(snap):
    """Last finished day: actual vs projected. Never breaks the brief."""
    try:
        import sys
        sys.path.insert(0, str(ROOT))
        from relay import review
        return review.yesterday(snap, ledger=LEDGER)
    except Exception:  # noqa: BLE001
        return None


def audit_doc(day):
    """The latest night's audit (relay/audit.py, written by the data job). Never breaks the brief."""
    try:
        from relay import audit
        return audit.for_brief(LEDGER, day)
    except Exception:  # noqa: BLE001
        return None


def model_check(snap):
    """How far the model has been off, and whether any correction is applied yet."""
    try:
        d = json.loads((Path(snap) / "calibration.json").read_text())
    except (OSError, ValueError):
        return None
    return {k: d.get(k) for k in ("through", "days", "player_games", "min_games_needed", "active", "raw_ratio", "factors")}


PLANS = ("daily", "low_effort")


def week_doc(wp, teams=None, plan="daily"):
    """The brief's 'week ahead' block: coverage by day, streaming plan, trade ideas.
    `plan_used` names the stream plan the actions follow; the page's week card draws that same plan."""
    teams = teams or {}
    return {
        "coverage": [{k: d[k] for k in ("date", "nba_games", "my_starters", "my_open_slots", "my_no_slot",
                                         "opp_starters", "opp_open_slots")} for d in wp.get("days", [])],
        "light_days": wp.get("light_days", []),
        "expected_cats": wp.get("expected_cats_now"),
        "banked_past_days_at_projection": wp.get("banked_past_days_at_projection"),
        "plan_used": plan,
        "stream_plan": wp["stream_plan"],
    }


def trades_doc(wp, teams=None):
    """The brief's Trades card (relay/weekplan.py trade_search): deals that clearly help Mike and the partner.
    `ideas` passed both bars; `near` are the closest deals that missed one, shown only when there are no ideas."""
    teams = teams or {}
    tr = wp.get("trades") or {}
    if not isinstance(tr, dict) or tr.get("error"):
        return {"error": (tr or {}).get("error") if isinstance(tr, dict) else "no trade search", "ideas": [], "near": []}
    name = lambda pid: (teams.get(str(pid)) or {}).get("name") or f"Team {pid}"  # noqa: E731
    named = lambda xs: [dict(t, partner=name(t["partner_team_id"])) for t in xs]  # noqa: E731
    now = datetime.now(CT)

    def live(o):   # an offer that lapsed since the data run is gone
        try:
            return not o.get("expires_ct") or datetime.fromisoformat(o["expires_ct"]) > now
        except ValueError:
            return True
    offers = [dict(o, counter=(named([o["counter"]])[0] if o.get("counter") else None))
              for o in named(tr.get("offers") or []) if live(o)]
    return {"offers": offers, "ideas": named(tr.get("top") or []), "near": named(tr.get("near") or []),
            "bar": tr.get("bar"), "horizon": tr.get("horizon"), "n_checked": tr.get("n_checked"),
            "n_candidates": tr.get("n_candidates"), "protected_keepers": tr.get("protected_keepers") or [],
            "my_returns": tr.get("my_returns"), "model": tr.get("model")}


VERDICT_TEXT = {"accept": "Accept", "close call": "Close call, your call", "decline": "Decline"}


def offer_actions(tdoc, drop_ids=()):
    """One action per open trade offer (relay/pending.py, scored in relay/weekplan.py trade_search). An offer
    another team sent comes first in the actions: it is a decision with a deadline. An offer Mike sent goes last
    (nothing to do but wait). Neither changes the lineup or the week plan: nothing moves unless it is accepted."""
    first, last = [], []
    for o in (tdoc or {}).get("offers") or []:
        give = " + ".join(p["name"] for p in o.get("give") or []) or "nothing"
        gets = " + ".join(p["name"] for p in o.get("gets") or []) or "nothing"
        mine, theirs = o.get("my_cats_per_week") or 0.0, o.get("their_cats_per_week") or 0.0
        cats = o.get("my_categories") or []
        up = [c["cat"] for c in cats if c["delta"] > 0][:3]
        down = [c["cat"] for c in sorted(cats, key=lambda c: c["delta"]) if c["delta"] < 0][:3]
        why = [f"Scored mostly on the title weeks: {mine:+.2f} categories won a week for you. Rest of season: "
               + (f"{o['my_season_cats_per_week']:+.2f} for you, " if o.get("my_season_cats_per_week") is not None else "")
               + f"{theirs:+.2f} for them."]
        if down:
            why.append("Hurts " + ", ".join(down) + ("; helps " + ", ".join(up) if up else "") + ".")
        elif up:
            why.append("Helps " + ", ".join(up) + ".")
        k = o.get("keeper") or {}
        if k.get("my_four_out"):
            why.append(f"{', '.join(k['my_four_out'])} would leave your projected 2028 keeper four"
                       + (f" ({', '.join(k['my_four_in'])} would enter)" if k.get("my_four_in") else "") + ".")
        exp = o.get("expires_ct")
        if o.get("kind") == "offer_sent":
            last.append({"kind": "watch", "text": f"Your trade offer to {o.get('partner')} is waiting: {give} for "
                                                  f"{gets}. The model now says {VERDICT_TEXT.get(o.get('verdict'), '')}.".rstrip(" ."),
                         "why": " ".join(why) + (f" It lapses {_when(exp)} CT." if exp else "") +
                                " The brief plans on your current roster until they accept.",
                         "gain": round(mine, 2)})
            continue
        c = o.get("counter")
        if c and o.get("verdict") != "accept":
            why.append(f"If you want a deal with them, the trade search's best is "
                       f"{' + '.join(p['name'] for p in c.get('give') or [])} for "
                       f"{' + '.join(p['name'] for p in c.get('gets') or [])} "
                       f"({c.get('my_cats_per_week', 0):+.2f} for you, {c.get('their_cats_per_week', 0):+.2f} for them).")
            gone = [p["name"] for p in c.get("give") or [] if str(p.get("id")) in {str(i) for i in drop_ids}]
            if gone:
                why.append(f"Today's adds drop {' and '.join(gone)}; skip that drop if you want to offer it.")
        why.append((f"The offer lapses {_when(exp)} CT. " if exp else "") +
                   "Nothing changes on your roster unless you accept it in ESPN.")
        first.append({"kind": "trade_offer",
                      "text": f"Trade offer from {o.get('partner')}: {gets} for your {give}. "
                              f"{VERDICT_TEXT.get(o.get('verdict'), 'Your call')}.",
                      "why": " ".join(why), "gain": round(mine, 2), "verdict": o.get("verdict"),
                      "offer_id": o.get("id")})
    return first, last


def _keep_trades(wp, old):
    """Trade ideas score the next matchups, not today, so a same-snapshot rebuild reuses the data job's search
    (it takes several seconds) instead of running it again."""
    if wp is not None and (old or {}).get("trades") is not None:
        wp["trades"] = old["trades"]
    return wp


def fresh_week_plan(snap, bd):
    """The data run can be a day old (a morning run that did not land). Its week plan then starts on a day that is
    already played, so rebuild the plan from the same snapshots for today. Falls back to the stored plan.
    The rebuild uses the roster after today's IR activations, like matchup.build."""
    today = datetime.now(CT).date().isoformat()
    if not bd.get("date") or bd["date"] >= today:
        return bd.get("week_plan") or {}, None
    try:
        import sys
        sys.path.insert(0, str(ROOT))
        from datetime import date as _date
        from relay import matchup, weekplan
        D = matchup.Data(snap)
        _acts, D, _ctx = matchup.plan_activations(D, snap, _date.fromisoformat(today))
        wp = _keep_trades(weekplan.plan(snap, today, D, with_trades=False), bd.get("week_plan"))
        if wp.get("stream_plan") and not wp.get("error"):
            return wp, today
    except Exception:  # noqa: BLE001
        pass
    return bd.get("week_plan") or {}, None


def lineup_after(snap, day, add_ids, drop_ids, ir_ids, bench_ids=(), activate_ids=(), activate_drop_ids=()):
    """Today's lineup with the recommended moves applied (relay.matchup.lineup_after); None if it fails."""
    try:
        import sys
        sys.path.insert(0, str(ROOT))
        from datetime import date as _date
        from relay import matchup
        return matchup.lineup_after(snap, _date.fromisoformat(day), add_ids, drop_ids, ir_ids, bench_ids,
                                    activate_ids, activate_drop_ids)
    except Exception:  # noqa: BLE001
        return None


def coverage_after(snap, day, add_ids, drop_ids, ir_ids, current_streamer, streamer_by_date,
                   activate_ids=(), activate_drop_ids=(), returns=()):
    """relay.matchup.coverage_after for the brief's date; None if it fails (the planner's rows stay)."""
    try:
        from datetime import date as _date
        from relay import matchup
        return matchup.coverage_after(snap, _date.fromisoformat(day), add_ids, drop_ids, ir_ids,
                                      current_streamer, streamer_by_date, activate_ids, activate_drop_ids, returns)
    except Exception:  # noqa: BLE001
        return None


def returns_after(snap, day, dec):
    """IR returns later this matchup on the roster after an active strategy's moves today
    (relay.matchup.returns_after); [] if it fails, so the rest of the brief stands."""
    try:
        from datetime import date as _date
        from relay import matchup
        return matchup.returns_after(snap, _date.fromisoformat(day), dec.get("adds", []), dec.get("drops", []),
                                     dec.get("ir", []), dec.get("activate_ids", []), dec.get("activate_drop_ids", []))
    except Exception:  # noqa: BLE001
        return []


def lineup_check(snap, lu, day, kind, skip_ids, status, n_adds=0):
    """Mike's saved ESPN lineup vs the lineup card (relay/lineupcheck.py, claude/engine/lineup-check-spec.md).
    Returns (doc block, lineup action or None, next-day warning action or None). Never breaks the brief: on an error
    the block carries `error` and no action is added."""
    try:
        from relay import lineupcheck as LC
        from relay import matchup
        D = matchup.Data(snap)
        run = status.get("run_ct") or ""
        try:
            rt = datetime.fromisoformat(run).astimezone(CT)
            data_day, when = rt.date().isoformat(), rt.strftime("%-I:%M %p")
        except ValueError:
            data_day, when = None, None
        diff = LC.lineup_diff(snap, lu, day, D=D, now=datetime.now(CT), skip_ids=skip_ids, data_day=data_day)
        act = LC.action(diff, "morning" if kind == "morning" else "prelock", when)
        warn = LC.next_day_warning(D, day, n_adds, lu)
        block = dict(diff, phase=kind, data_run_ct=run or None, source="rosters.csv",
                     action=act["text"] if act else None, tomorrow=warn["text"] if warn else None)
        return block, act, warn
    except Exception as e:  # noqa: BLE001
        return {"error": f"{type(e).__name__}: {e}", "needed": False}, None, None


def _first_name(name):
    return (name or "").split(" ")[0] or name


BACKUPS = 3   # backup players shown with every add: another manager can take a free agent at any time


def backups_of(alts, exclude=()):
    """Up to BACKUPS alternatives for an add, best first: [{id, name, team, gain}]. Accepts plan alternatives
    ({id, name, team, gain}) and engine moves ({add: {...}, gain}). Skips players in `exclude` (ids already
    planned today), so a backup never repeats another action."""
    out, skip = [], {str(x) for x in exclude}
    for a in alts or []:
        p = a.get("add", a)
        pid = str(p.get("id"))
        if not pid or pid in skip or any(o["id"] == pid for o in out):
            continue
        g = a.get("gain")
        out.append({"id": pid, "name": p.get("name"), "team": p.get("team"),
                    "gain": round(float(g), 3) if g is not None else None})
        if len(out) == BACKUPS:
            break
    return out


def backup_text(bk, who="he"):
    """' If he is taken: A (TEAM), B (TEAM).' or ''."""
    if not bk:
        return ""
    return f" If {who} is taken: " + ", ".join(f"{b['name']} ({b['team']})" for b in bk) + "."


def activation_actions(acts):
    """The first actions of the day: move healthy players off IR (ESPN blocks every add until then). Players with no
    game left today are held on IR when bringing them back would not fill more slots (matchup.plan_activations)."""
    out = []
    held = [a["player"]["name"] for a in acts or [] if a.get("hold")]
    if held:
        who = " and ".join([", ".join(held[:-1]), held[-1]] if len(held) > 1 else held)
        out.append({"kind": "watch", "hold": True, "text": f"Keep {who} on IR today. Make no adds.",
                    "why": f"ESPN no longer lists {'them' if len(held) > 1 else 'him'} as out, so every add is blocked "
                           f"until {'they leave' if len(held) > 1 else 'he leaves'} IR. But there is no game left for "
                           f"{'them' if len(held) > 1 else 'him'} today, and making room would cost you players who "
                           "fill slots tonight. Wait for the next morning's brief."})
    for a in acts or []:
        if a.get("hold"):
            continue
        p = a["player"]
        who = f"{p['name']} ({p['team']})"
        if a.get("blocked"):
            opts = a.get("options") or []
            names = " or ".join(o["name"] for o in opts) or "someone"
            text = f"Move {who} off IR: drop {names}, your call."
            gains = "; ".join(f"dropping {o['name']} is {o['gain']:+.2f} expected categories" for o in opts)
            why = (f"Every possible drop is a keeper or a top-10 player, so the brief will not pick one. "
                   f"{gains + '. ' if gains else ''}ESPN blocks every add until he leaves IR, so no adds today "
                   "until you choose.")
            out.append({"kind": "ir", "text": text, "why": why, "activate": True, "blocked": True})
            continue
        text = (f"Drop {a['drop']['name']}, then move {who} off IR." if a.get("drop")
                else f"Move {who} off IR into your open roster spot; no drop needed.")
        why = "ESPN blocks every add until a healthy player leaves IR."
        if a.get("plays_today") and a.get("game"):
            why += f" {_first_name(p['name'])} plays tonight {a['game']}."
        else:
            why += f" {_first_name(p['name'])} has no game today."
        if a.get("gain") is not None:
            why += f" About {a['gain']:+.2f} expected categories this week."
        out.append({"kind": "ir", "text": text, "why": why, "activate": True})
    return out


def roster_deadline(snap, day):
    """relay.matchup.deadline_info for the brief's day; {} if it fails, so the brief stands."""
    try:
        from relay import matchup
        return matchup.deadline_info(matchup.Data(snap), day)
    except Exception:  # noqa: BLE001
        return {}


def deadline_action(rd, has_moves):
    """The first action when ESPN's roster deadline (the day's first tip) has passed, or comes early in the day and
    there are moves to make. None on a normal evening: the block `roster_deadline` still names the time."""
    if not rd.get("tip"):
        return None
    at = _clock(rd["tip"])
    if rd["closed"]:
        return {"kind": "watch", "deadline": True,
                "text": f"No roster moves today: ESPN closed adds, drops and IR moves at {at} CT, the day's first tip.",
                "why": "Anything you do now counts from tomorrow, so wait for tomorrow morning's brief. You can still "
                       "change the lineup slots of players whose games have not started."}
    if rd["early"] and has_moves:
        return {"kind": "watch", "deadline": True,
                "text": f"Early deadline: make every add, drop and IR move before {at} CT, the day's first tip.",
                "why": "ESPN closes all roster moves then, even for players whose games are later. Lineup slots lock "
                       "player by player."}
    return None


def early_tomorrow_action(rd):
    t = rd.get("tomorrow") or {}
    if not t.get("early"):
        return None
    return {"kind": "watch", "early_tomorrow": True,
            "text": f"Early games tomorrow: {_dow(t['date'])} starts at {_clock(t['tip'])} CT. Make your moves and set your "
                    "lineup before then.",
            "why": "ESPN closes adds, drops and IR moves for the whole day at the first tip. The morning brief is ready by "
                   "8:00 AM."}


def _clock(tip):
    h, m = (int(x) for x in tip.split(":")[:2])
    return f"{(h - 1) % 12 + 1}:{m:02d} {'AM' if h < 12 else 'PM'}"


def ir_drop_actions(cuts):
    """IR players the strategy lets go today (relay.strategies.cut_from_ir): dropped straight from IR, before any add."""
    return [{"kind": "ir", "activate": True, "text": f"Drop {x['player']['name']} ({x['player']['team']}) from IR.",
             "why": "ESPN no longer lists him as out, so every add is blocked until he leaves IR, and today's plan does "
                    "not keep him. This opens no active spot, so the add below still drops "
                    f"{x['spot']['name']}."} for x in cuts or []]


def return_actions(bd):
    """'Plan ahead' actions for IR players expected back later this matchup (and short IR stashes made today)."""
    rets = list(bd.get("ir_returns_later") or []) + [
        {"player": m, "date": m["return"]["date"], "drop": m["return"].get("drop"),
         "blocked": m["return"].get("blocked")} for m in bd.get("ir_moves") or [] if m.get("return")]
    out = []
    for r in sorted(rets, key=lambda r: r["date"]):
        name = r["player"]["name"]
        if r.get("drop"):
            step = f"Drop {r['drop']['name']}, then move him off IR."
        elif r.get("blocked"):
            step = "Choose a drop (every option is protected), then move him off IR."
        else:
            step = "Move him off IR into your open roster spot."
        out.append({"kind": "watch", "text": f"Plan ahead: {_dow(r['date'])}: {name} is expected back. {step}",
                    "why": "ESPN blocks every add while a healthy player sits on IR. Check his status that morning; "
                           "if he is still out, leave him on IR.", "returns": r["date"]})
    return out


def returns_for_coverage(bd):
    rets = list(bd.get("ir_returns_later") or []) + [
        {"player": m, "date": m["return"]["date"], "drop": m["return"].get("drop")}
        for m in bd.get("ir_moves") or [] if m.get("return")]
    return [{"id": r["player"]["id"], "date": r["date"], "drop_id": (r.get("drop") or {}).get("id")}
            for r in rets if not r.get("blocked")]


def apply_coverage(wp, cov):
    """Overwrite my side of the week plan's coverage rows with `cov` (matched by date)."""
    by = {c["date"]: c for c in cov or []}
    for d in wp.get("days", []):
        c = by.get(d.get("date"))
        if c:
            d.update(my_starters=c["my_starters"], my_open_slots=c["my_open_slots"],
                     my_no_slot=c["my_no_slot"], starters=c["starters"], plan_roster=True)
    wp["light_days"] = [d["date"] for d in wp.get("days", []) if len(d.get("my_open_slots", [])) >= 4]


def _drop_past_days(wp, today):
    wp = dict(wp, days=[d for d in wp.get("days", []) if d.get("date", "") >= today])
    sp = dict(wp["stream_plan"])
    sp["plans"] = {k: dict(p, days=[d for d in p.get("days", []) if d.get("date", "") >= today])
                   for k, p in sp.get("plans", {}).items()}
    wp["stream_plan"] = sp
    return wp


def fresh_brief_data(snap, bd):
    """The newest data run can be from an earlier day (GitHub starts scheduled jobs hours late). Every section of
    the brief must describe the same day, so rebuild the whole matchup output (lineup, odds, moves, week plan)
    for today from the same snapshots. Returns (brief_data, date it was originally built for or None)."""
    today = datetime.now(CT).date()
    if not bd.get("date") or bd["date"] >= today.isoformat():
        return bd, None
    try:
        import sys
        sys.path.insert(0, str(ROOT))
        from relay import matchup
        nb = matchup.build(snap, today, with_trades=False)
        if nb.get("lineup") and not nb.get("error"):
            old = bd.get("week_plan") or {}
            if isinstance(nb.get("week_plan"), dict) and not nb["week_plan"].get("error"):
                _keep_trades(nb["week_plan"], old)
            if (nb.get("week_plan") or {}).get("error") and old.get("stream_plan") and not old.get("error"):
                # planner failed on the rebuild: keep the stored plan, minus the days already played
                nb["week_plan"], nb["week_plan_date"] = _drop_past_days(old, today.isoformat()), bd["date"]
            return nb, bd["date"]
    except Exception:  # noqa: BLE001
        pass
    return bd, None


def ir_text(p):
    """'Move X to IR', plus the return day for a short stash (relay.matchup SHORT_STASH_DAYS)."""
    r = p.get("return")
    return sentence(f"Move {p['name']} to IR" + (f" (short stash: back {_dow(r['date'])})" if r else ""))


def ir_why(p, row=None):
    """IR moves depend on ESPN's live designation, which can change after the data run (Kyrie, Oct 25 2026: listed
    Out after a rest night, day-to-day by morning). Say so, and flag short rest designations that usually clear.
    A short stash (back within 2 days) also says the add into his spot is temporary and names the planned drop,
    so the stash cannot quietly block adds on the day he is healthy again."""
    why = ("He is listed out; this frees a roster spot for a streamer. ESPN allows IR only while he shows Out. "
           "If ESPN shows him day-to-day, skip this and the add that depends on it.")
    ret = p.get("return") if isinstance(p, dict) else None
    if ret:
        drop = (ret.get("drop") or {}).get("name")
        plan = (f"drop {drop}, then move {p['name']} off IR" if drop else f"move {p['name']} off IR")
        why = (f"Temporary: he is expected back {_dow(ret['date'])}, so the add into his spot is short-term. "
               f"That morning, {plan}; a healthy player left on IR blocks every add. ") + why
    row = row or {}
    back = row.get("return_date") or ""
    tomorrow = (datetime.now(CT).date() + timedelta(days=1)).isoformat()
    if "rest" in (row.get("comment") or "").lower() or (back and back <= tomorrow):
        why = (f"Short-term designation{f' (back about {back})' if back else ''}; these often switch to day-to-day "
               f"before lock, so check ESPN first. ") + why
    return why


def carry_note(step, carry):
    """Why a streaming add also looks at next week. Only for adds the carry check put into the plan."""
    if not step.get("carry") or not carry.get("changed"):
        return ""
    return (f" Also sets up next week: +{carry['next_week_gain']:.2f} next week for "
            f"{carry['this_week_cost']:.2f} this week (limit {carry['max_cost']:.2f}).")


def next_opp_doc(wp, teams=None, plan="daily"):
    """The next-opponent card: shown only in the last days of a matchup (the planner decides the window).
    Its streaming note comes from the same plan the actions follow, so the two can never disagree."""
    n = wp.get("next_opponent")
    if not n or n.get("error"):
        return None
    teams = teams or {}
    tid = str(n.get("opponent_team_id"))
    t = teams.get(tid) or {}
    rec = ((n.get("form") or {}).get("this_week") or {}).get("record")
    if rec:
        rec = dict(rec, vs=(teams.get(str(rec.get("vs_team_id"))) or {}).get("name") or f"Team {rec.get('vs_team_id')}")
        n = dict(n, form=dict(n["form"], this_week=dict(n["form"]["this_week"], record=rec)))
    carry = (wp["stream_plan"]["plans"].get(plan) or {}).get("carry")
    return dict(n, name=t.get("name") or f"Team {tid}", owners=t.get("owners"), carry=carry, plan_used=plan)


def lab_doc(day, teams=None, ledger=None):
    """The Strategy lab card (ledger/lab/summary.json, written by relay/lab.py in the data job). Team names are
    restored from --teams; paper moves show only when they were decided for this brief's day. None if missing."""
    try:
        lab = json.loads(((ledger or LEDGER) / "lab" / "summary.json").read_text())
    except (OSError, ValueError):
        return None
    if not lab.get("strategies"):
        return None
    wk = dict(lab.get("week") or {})
    t = (teams or {}).get(str(wk.get("opponent_team_id")))
    if t:
        wk["opponent"] = t.get("name")
    lab["week"] = wk
    if lab.get("decided") != day:
        lab["strategies"] = [dict(s, today=[]) for s in lab["strategies"]]
    return lab


def active_decision(snap, day, sid):
    """Today's moves for the real roster under the active strategy (relay.strategies.real_decision), or None if it
    fails; the brief then falls back to the current plan and says so."""
    try:
        from datetime import date as _date
        from relay import strategies as S
        if sid not in S.DECIDE:
            return None
        return S.real_decision(snap, _date.fromisoformat(day), sid)
    except Exception:  # noqa: BLE001
        return None


def strategy_name(sid):
    try:
        from relay import strategies as S
        return S.INFO[sid][0]
    except Exception:  # noqa: BLE001
        return sid


def strategy_actions(dec, inj, cfg):
    """Actions for the moves an active (non-current) strategy makes today."""
    who = f"{strategy_name(dec['strategy'])} strategy" + (f" (approved {cfg['since']})" if cfg.get("since") else "")
    acts = [{"kind": "ir", "text": sentence(f"Move {p['name']} to IR"), "why": ir_why(p, inj.get(p["id"]))}
            for p in dec.get("ir_players", []) if p]
    planned = [m["add"]["id"] for m in dec.get("moves", [])]
    for m in dec.get("moves", []):
        a, d = m["add"], m.get("drop")
        text = (f"Add {a['name']} ({a['team']}), drop {d['name']}" if d
                else f"Add {a['name']} ({a['team']}) to your open roster spot; no drop needed")
        bk = backups_of(m.get("backups"), planned)
        acts.append({"kind": "add", "text": sentence(text), "why": (f"Championship week rule: a better game tonight than {d['name']}'s spot."
                                                     if m.get("upgrade") and d else
                                                     f"{who}: fills an empty lineup slot today.")
                     + backup_text(bk), "player_id": str(a["id"]), "backups": bk})
    return acts


def strategy_move_cards(dec):
    """The page's Pickups cards (and prebuild's lineup options) for an active strategy's adds: each add, then its
    backups as alternatives with the same drop. `for_add` ties an alternative to the add it replaces."""
    planned = [m["add"]["id"] for m in dec.get("moves", [])]
    moves, alts = [], []

    def card(p, drop, for_add=None):
        c = {"add": {"id": p["id"], "name": p["name"], "team": p.get("team", ""), "pos": p.get("pos", ""), "inj": "",
                     "line": {}, "helps": []},
             "gain": None, "games_left": 0, "plays_today": True, "helps": [],
             "drop": ({"id": drop["id"], "name": drop["name"], "team": drop.get("team", ""), "pos": drop.get("pos", ""),
                       "inj": "", "line": {}, "helps": []} if drop else OPEN_SPOT)}
        return dict(c, for_add=str(for_add)) if for_add else c
    for m in dec.get("moves", []):
        moves.append(card(m["add"], m.get("drop")))
        for b in backups_of(m.get("backups"), planned):
            alts.append(card(b, m.get("drop"), m["add"]["id"]))
    return moves, alts


def final_week_doc(day, strat):
    """(note lines, reminder action or None) for the championship week rule (relay/final_week.json). On: one note
    naming who is never dropped. Off: a reminder on Mondays from `remind_from`, so Mike decides in time."""
    fw = (strat or {}).get("final_week")
    if fw:
        return [f"Championship week rule is on: only {', '.join(p['name'] for p in fw['protected'])} are never "
                "dropped, and weak starters are swapped for better free agents."], None
    f = load_final_week()
    if f["enabled"] or not strat or not f["remind_from"] or not f["remind_from"] <= day <= f["start"] \
            or datetime.fromisoformat(day).weekday() != 0:
        return [], None
    return [], {"kind": "watch", "text": "Decide on the championship week rule.",
                "why": f"It is built but off. From {f['start']} to {f['end']} it would protect only the players you name "
                       "(your 2028 keepers), fill every slot and upgrade weak starters: about +0.6 to +0.85 expected "
                       "categories in replays, about 6 adds a day. Use it only if you are in the final. Reply "
                       "'turn on championship week' with your 2028 keepers. Nothing changes until you do."}


def strategy_text(dec):
    return (activation_moves({"ir_activations": dec.get("activations")})["text"] +
            [f"drop {x['player']['name']} from IR" for x in dec.get("ir_drops") or []] +
            [f"{p['name']} to IR" for p in dec.get("ir_players", []) if p] +
            [f"add {m['add']['name']}" + (f" for {m['drop']['name']}" if m.get("drop") else "")
             for m in dec.get("moves", [])])


def switch_actions(lab, active=None):
    """Top actions from the Strategy lab: a strategy is Ready, or the active one should be switched back.
    Nothing changes until Mike replies in chat (claude/engine/strategy-lab-spec.md section 6). A Ready flag for the
    strategy already in use (a lab summary written before the switch) is dropped."""
    out = []
    sb = (lab or {}).get("switch_back")
    if sb:
        out.append({"kind": "watch", "text": f"Switch back to {strategy_name(sb['id'])}?",
                    "why": f"{sb['summary']} Reply 'switch to {sb['id']}' to approve. Nothing changes until you do."})
    r = (lab or {}).get("ready")
    if r and r.get("edge") is not None and r.get("id") != active:
        out.append({"kind": "watch",
                    "text": f"Ready to switch to {r.get('name') or strategy_name(r['id'])}: {r['edge']:+.1f} more "
                            f"categories a week over {r['weeks']} weeks ({r['live_weeks']} live), "
                            f"{round((r.get('confidence') or 0) * 100)}% sure.",
                    "why": f"Reply 'switch to {r['id']}' to approve. Nothing changes until you do."})
    return out


def stale_note(status, hours=10, rebuilt_from=None, lineup_date=None):
    """A visible warning when the data run behind the brief is old, saying exactly what that means for this brief."""
    try:
        run = datetime.fromisoformat(status["run_ct"])
    except (KeyError, TypeError, ValueError):
        return []
    age = (datetime.now(CT) - run).total_seconds() / 3600
    today = datetime.now(CT).date().isoformat()
    if age < hours and not rebuilt_from and (not lineup_date or lineup_date >= today):
        return []
    when = f"{run.strftime('%a %-I:%M %p')} CT"
    if rebuilt_from:
        return [f"Data warning: the newest data is from {when} ({age:.0f} hours old). Every section was rebuilt for "
                "today from it, but games and roster moves since then (including any you made last night) are not "
                "counted yet. Check ESPN before acting."]
    if lineup_date and lineup_date < today:
        return [f"Data warning: the newest data is from {when} and could not be rebuilt for today, so the lineup "
                f"below is for {_dow(lineup_date)}. Check ESPN before acting."]
    return [f"Data warning: the last data run was {age:.0f} hours ago ({when}), so rosters, scores and injuries may "
            "be behind."]


def _when(iso):
    try:
        return datetime.fromisoformat(iso).astimezone(CT).strftime("%a %-I:%M %p")
    except (TypeError, ValueError):
        return "after the review period"


def pending_build(snap, kind, teams, plan, pending_file):
    """A trade Mike accepted that ESPN still holds for review (relay/pending.py). Returns (doc, bd), or None when
    there is no active pending trade. If the trade lands before the next game day's first tip, the whole brief is
    built on the post-trade roster; if it lands later, today stays on the current roster and the Week ahead rows
    and a 'once it processes' action come from the post-trade roster for that day."""
    from relay import pending as PEND
    from relay import matchup
    status = json.loads((snap / "status.json").read_text())
    settings = json.loads((snap / "league_settings.json").read_text())
    my_tid = str(status.get("my_team_id"))
    hours = (settings.get("trade") or {}).get("review_hours") or 48
    trades, notes = PEND.active(snap, PEND.load(snap, pending_file), my_tid, hours)
    if not trades:
        if not notes:
            return None
        doc, bd = build(snap, kind, teams, plan, _nested=True)
        doc["notes"] = notes + doc["notes"]
        return doc, bd
    eff, mode = PEND.effect_day(snap, trades)
    desc = "; ".join(PEND.describe(t) for t in trades)
    proc = max((t.get("process_ct") or "" for t in trades), default="")
    tmp = PEND.materialize(snap, trades, my_tid)
    try:
        head = {"kind": "watch", "text": f"Trade pending: {desc}. ESPN should process it about {_when(proc)} CT.",
                "why": f"The league holds accepted trades for {hours} hours; 3 veto votes cancel one, and your league "
                       "manager can push it through early."}
        if mode == "now" or not eff:
            nb = matchup.build(tmp, datetime.now(CT).date())
            (tmp / "brief_data.json").write_text(json.dumps(nb))
            doc, bd = build(tmp, kind, teams, plan, _nested=True)
            for a in doc["actions"]:
                if a["kind"] == "add" and "open roster spot" in a["text"]:
                    a["text"] = "Once the trade shows in ESPN, " + a["text"][0].lower() + a["text"][1:]
            head["why"] += " This brief already assumes it has gone through."
            fallback = {"kind": "watch",
                        "text": (f"If it has not processed before the first tip: keep {' and '.join(trades[0]['names_out'])} "
                                 "in your lineup if they play, and skip any add that needs the spot the trade opens."),
                        "why": "Your roster stays full until ESPN moves the players."}
            doc["actions"] = [head, fallback] + doc["actions"]
            doc["notes"] = [f"Built as if your trade ({desc}) has processed; ESPN holds it until about {_when(proc)} CT."] \
                + notes + doc["notes"]
        else:
            doc, bd = build(snap, kind, teams, plan, _nested=True)
            nb = matchup.build(tmp, datetime.fromisoformat(eff).date())
            (tmp / "brief_data.json").write_text(json.dumps(nb))
            pdoc, _ = build(tmp, kind, teams, plan, _nested=True)
            if doc.get("week") and pdoc.get("week"):
                post = {c["date"]: c for c in pdoc["week"]["coverage"]}
                doc["week"]["coverage"] = [post.get(c["date"], c) if c["date"] >= eff else c
                                           for c in doc["week"]["coverage"]]
                doc["week"]["light_days"] = [c["date"] for c in doc["week"]["coverage"]
                                             if len(c.get("my_open_slots", [])) >= 4]
            then = [a["text"].rstrip(".") for a in pdoc["actions"] if a["kind"] in ("add", "ir")]
            starters = [p["name"] for p in pdoc["lineup"].get("starters", [])]
            head["why"] += " Until then, use your current roster as below."
            doc["actions"] = [head] + doc["actions"] + [{
                "kind": "watch",
                "text": f"{_dow(eff)}, once the trade has processed: " + ("; ".join(then) + "." if then else
                                                                       "no roster move needed."),
                "why": "Start: " + ", ".join(starters) + "." if starters else "No games for your players that day."}]
            doc["notes"] = [f"Week ahead rows from {_dow(eff)} on assume your trade ({desc}) has processed."] \
                + notes + doc["notes"]
        doc["pending_trades"] = [{k: t.get(k) for k in ("id", "names_out", "names_in", "accepted_ct", "process_ct",
                                                        "source")} | {"mode": mode, "effective": eff} for t in trades]
        return doc, bd
    finally:
        shutil.rmtree(tmp.parent, ignore_errors=True)


def build(snap, kind="morning", teams=None, plan="daily", pending=None, _nested=False):
    """teams: optional {team_id: {"name": ..., "owners": ...}} to restore names
    (the public data mirror carries team ids only). plan: which stream plan the actions and the week card
    follow ("low_effort" = few adds and hold, "daily" = chase every gain). pending: optional JSON file of trades
    still in ESPN's review period (relay/pending.py), on top of the data job's snapshots/pending_trades.json."""
    if plan not in PLANS:
        raise ValueError(f"plan must be one of {PLANS}")
    snap = Path(snap)
    if not _nested:
        res = pending_build(snap, kind, teams, plan, pending)
        if res:
            return res
    bd = json.loads((snap / "brief_data.json").read_text())
    bd, rebuilt_from = fresh_brief_data(snap, bd)
    rd = roster_deadline(snap, bd["date"])
    if rd.get("closed"):      # the stored build can predate the first tip
        bd = dict(bd, adds_blocked=True, fills=[], fill_alternatives=[], moves=[], alternatives=[], ir_moves=[],
                  ir_activations=[])
    if teams:
        for side in ("me", "opponent"):
            t = teams.get(str(bd.get(side, {}).get("team_id")))
            if t:
                bd[side]["name"] = t.get("name")
                if side == "opponent":
                    bd[side]["owners"] = t.get("owners")
    status = json.loads((snap / "status.json").read_text())
    inj = {r["player_id"]: r for r in rows(snap / "injuries.csv")}
    lu = bd["lineup"]

    wp, replanned = fresh_week_plan(snap, bd)
    # which moves to make today: shared with the strategy lab's control (relay/moves.py), so the lab's `current`
    # paper team makes exactly these moves. It also applies defer_idle_swap to every stream plan in wp.
    # ESPN order: IR activations first (a healthy player on IR blocks every add), then IR moves, fills, the stream step.
    sel = select_moves(bd, wp, plan)
    bd["week_plan"] = wp   # the ledger logs the same plan the actions follow
    wp_ok, plan_days, carry, step, top = sel["wp_ok"], sel["plan_days"], sel["carry"], sel["step"], sel["top"]
    act_first = activation_actions(sel["activations"])
    actions = []
    # players already planned for today: a backup never repeats one of them
    planned_ids = {str(f["add"]["id"]) for f in sel["fills"]} | {str(m["add"]["id"]) for m in sel["top"]} | (
        {str(sel["step"]["id"])} if sel.get("step") else set())
    stash = {p["name"]: p for p in sel["ir"] if p.get("return")}
    for p in sel["ir"]:
        actions.append({"kind": "ir", "text": ir_text(p), "why": ir_why(p, inj.get(p["id"]))})
    for f in sel["fills"]:
        a = f["add"]
        where = (f"Then add {a['name']} ({a['team']}) to the spot that opens, only if the IR move went through"
                 if f.get("after_ir_move") else f"Add {a['name']} ({a['team']}) to your open roster spot")
        today = "plays today, " if f["plays_today"] else ""
        helps = ", ".join(f["helps"]) or "several categories"
        why = (f"{today}{f['games_left']} games left this matchup; helps {helps}. "
               f"+{f['gain']:.2f} expected categories.")
        held = stash.get(f.get("after_ir_move"))
        if held:
            why += f" Temporary: {held['name']} is due back {_dow(held['return']['date'])}."
        bk = backups_of(bd.get("fill_alternatives"), planned_ids)
        actions.append({"kind": "add", "text": sentence(f"{where}; no drop needed"), "why": why + backup_text(bk),
                        "player_id": str(a["id"]), "backups": bk})
    # Phase 3: relay/strategy.json names the strategy Mike approved. `current` is the logic above; any other
    # strategy decides today's moves itself (relay.strategies.real_decision) and replaces the actions so far.
    cfg = load_strategy()
    strat, strat_note, strat_rets = None, None, []
    if cfg["active"] != "current":
        strat = active_decision(snap, bd["date"], cfg["active"])
        if strat is None:
            strat_note = (f"The active strategy ({strategy_name(cfg['active'])}) could not run today, so the actions "
                          "follow the current plan.")
        else:
            # IR players due back later this matchup, planned on the strategy's roster (spec items 5 and 6): a
            # "Plan ahead" action for each, the Week ahead rows count him from that day, and a short IR stash
            # made today says it is temporary
            strat_rets = returns_after(snap, bd["date"], strat)
            by_ret = {str(r["player"]["id"]): r for r in strat_rets if r.get("short")}
            for p in strat.get("ir_players") or []:
                r = by_ret.get(str((p or {}).get("id")))
                if r:
                    p["return"] = {"date": r["date"], "drop": r["drop"], "blocked": r["blocked"]}
            actions = strategy_actions(strat, inj, cfg)
            # a player the strategy activates into an open spot and then drops the same morning is simply dropped from
            # IR (Nov 24 build: "Move Aday Mara off IR", then "Add Jalen Suggs, drop Aday Mara"); the add's text already
            # says it. With a full roster the drop is its own first action (ir_drops)
            gone = set(strat.get("drops") or [])
            act_first = activation_actions([a for a in strat.get("activations") or []
                                            if a.get("drop") or a.get("blocked")
                                            or str((a.get("player") or {}).get("id")) not in gone])
            act_first += ir_drop_actions(strat.get("ir_drops"))
            for a in actions:
                if a["kind"] == "add" and any(f"drop {x['player']['name']}" in a["text"]
                                              for x in strat.get("activations") or []
                                              if str((x.get("player") or {}).get("id")) in gone):
                    a["text"] = a["text"][:-1] + " (straight from IR)."
            # ESPN blocks every add while a healthy player sits on IR, so the move that drops him goes first
            actions.sort(key=lambda a: 0 if a["text"].endswith("(straight from IR).") else 1)
            step, top, carry, plan_days = None, [], {}, []
            bd["strategy_moves"] = strat      # the ledger logs these moves
            if wp_ok:
                cov = coverage_after(snap, bd["date"], strat["adds"], strat["drops"], strat["ir"], None, None,
                                     strat.get("activate_ids", []), strat.get("activate_drop_ids", []),
                                     [{"id": r["player"]["id"], "date": r["date"],
                                       "drop_id": (r.get("drop") or {}).get("id")}
                                      for r in strat_rets if not r.get("blocked")])
                apply_coverage(wp, cov)
    if step:
        where = (f"Add {step['occupant']} ({step['team']}), drop {step['drop']}" if step.get("drop")
                 else f"Add {step['occupant']} ({step['team']}) to your open roster spot")
        helps = ", ".join(step["helps"]) or "several categories"
        bk = backups_of(step.get("alternatives"), planned_ids)
        actions.append({"kind": "add", "text": sentence(where),
                        "why": f"Week plan: tips {step['tip_ct']} CT vs {step['plays_vs']}; helps {helps}. "
                               f"+{step['day_gain']:.2f} expected categories today." + carry_note(step, carry)
                               + backup_text(bk),
                        "player_id": str(step["id"]), "backups": bk})
    if wp_ok and plan_days and not strat:
        # Week ahead coverage on the roster the brief recommends (today's IR moves and fills, the streaming
        # spot's planned player each day), so its "You start" column agrees with the lineup card and the plan.
        d0 = plan_days[0]
        cur_id = d0.get("drop_id") if d0.get("swap") else d0.get("id")
        by_date = {d["date"]: d.get("id") for d in plan_days}
        if d0.get("swap") and not step:          # today's plan swap is not one of today's actions
            by_date[d0["date"]] = cur_id
        cov = coverage_after(snap, bd["date"], [f["add"]["id"] for f in sel["fills"]], [],
                             [p["id"] for p in sel["ir"]], cur_id, by_date,
                             sel["activate_ids"], sel["activate_drop_ids"], returns_for_coverage(bd))
        apply_coverage(wp, cov)
    later = [d for d in plan_days[1:] if d["swap"]]
    light = [d for d in wp.get("days", [])[1:] if len(d["my_open_slots"]) >= 4] if wp_ok else []
    if later or light:
        parts = [f"{_dow(d['date'])}: add {d['occupant']} ({d['team']})" + (f" for {d['drop']}" if d.get("drop") else "")
                 + (" (also sets up next week)" if d.get("carry") else "") for d in later]
        thin = [f"{_dow(d['date'])} ({d['nba_games']} games, {len(d['my_open_slots'])} slots empty)" for d in light]
        plan_rows = [{"date": d["date"], "add": {"id": str(d["id"]), "name": d["occupant"], "team": d["team"]},
                 "drop": d.get("drop"), "backups": backups_of(d.get("alternatives"))} for d in later]
        actions.append({"kind": "watch",
                        "text": "Plan ahead: " + ("; ".join(parts) if parts else
                                                  f"{strategy_name(cfg['active'])} picks each day's adds that morning"
                                                  if strat else "no more streaming moves") + ".",
                        "why": ("Light days: " + ", ".join(thin) + ". " if thin else "") +
                               ("Expect adds into the empty slots on those days. " if strat and thin else "") +
                               "Make each add in the morning, before the day's first tip. Each day has backups "
                               "in case another manager takes the planned player first.",
                        "plan": plan_rows})
    if not strat:
        actions += return_actions(bd)
    else:
        actions += return_actions({"ir_returns_later": [r for r in strat_rets if not r.get("short")]})
    for m in top:
        a, d = m["add"], m["drop"]
        today = "plays today, " if m["plays_today"] else ""
        helps = ", ".join(m["helps"]) or "several categories"
        bk = backups_of([x for x in bd.get("alternatives", []) if x["drop"]["id"] == d["id"]], planned_ids)
        actions.append({"kind": "add", "text": sentence(f"Add {a['name']} ({a['team']}), drop {d['name']}"),
                        "why": f"{today}{m['games_left']} games left this matchup; helps {helps}. "
                               f"+{m['gain']:.2f} expected categories." + backup_text(bk),
                        "player_id": str(a["id"]), "backups": bk})
    # The lineup card shows today's lineup AFTER the moves above, so it names the same players as the actions.
    ir_ids, add_ids, drop_ids, moves_txt = sel["ir_ids"], sel["add_ids"], sel["drop_ids"], sel["text"]
    act_ids, act_drop_ids = sel["activate_ids"], sel["activate_drop_ids"]
    bench_ids = []
    if strat:
        ir_ids, add_ids, drop_ids = strat["ir"], strat["adds"], strat["drops"]
        moves_txt, bench_ids = strategy_text(strat), strat["bench"]
        act_ids, act_drop_ids = strat.get("activate_ids", []), strat.get("activate_drop_ids", [])
    if strat or add_ids or drop_ids or ir_ids or bench_ids or act_ids:   # a strategy with no moves still owns the card
        after = lineup_after(snap, bd["date"], add_ids, drop_ids, ir_ids, bench_ids, act_ids, act_drop_ids)
        if after:
            lu = dict(after, after_moves=moves_txt or None)
            bd["lineup"] = lu   # the ledger logs the lineup the brief shows
        else:
            lu = dict(lu, after_moves=None)

    first = []
    for p in lu["starters"]:
        if p.get("inj"):
            first.append({"kind": "watch", "text": f"Check {p['name']} before tip ({p['inj'].replace('_', ' ').lower()}).",
                          "why": "If he is ruled out, start your best bench player with a game instead."})
    for p in lu.get("due_back") or []:
        on_ir = any(q["id"] == p["id"] for q in lu["ir"])
        if on_ir and rd.get("closed"):
            continue                      # he cannot leave IR today, so his status changes nothing tonight
        first.append({"kind": "watch", "due_back": True, "player_id": str(p["id"]),
                      "text": f"Check {p['name']} before tip ({p['game']}): Out, but due back today.",
                      "why": "The plan does not count on him. Players listed this way played 45% of the time this season. "
                             + ("If ESPN changes his tag, he has to come off IR before you can make any add, so make "
                                "today's adds first." if on_ir else "If he is cleared, start him.")})
    for p in lu["bench"]:
        if p.get("why") == "negative":
            first.append({"kind": "bench", "text": sentence(f"Bench {p['name']} today"),
                          "why": "His expected line costs more in close categories than it adds."})
        elif p.get("why") == "no_slot":
            first.append({"kind": "bench", "text": f"{p['name']} has a game but no open slot.",
                          "why": "Your starters with games rate higher in this matchup."})
    lab = lab_doc(bd["date"], teams)
    # an IR activation is always the first action: ESPN refuses every add until it is done
    actions = act_first + switch_actions(lab, cfg["active"]) + first + actions
    if lu.get("open_slots"):
        n = lu["open_slots"]
        room = bd.get("roster_room") or {}
        room_left = int(room.get("empty") or 0) + len(room.get("via_ir") or []) - len(bd.get("fills") or [])
        if strat:
            # a player cut straight from IR opens no active spot
            room_left = int(room.get("empty") or 0) + len(strat["ir"]) - (
                len(strat["adds"]) - len(strat["drops"]) + len(strat.get("ir_drops") or []))
        if rd.get("closed"):
            why = "ESPN closed roster moves for today at the first tip, so leave them open."
        elif any(a.get("hold") for a in act_first):
            why = "ESPN blocks adds while a healthy player is on IR, and bringing him back today is not worth it."
        elif room_left > 0:
            why = "You have an open roster spot: fill it with a free agent who plays today."
        elif step or top or (strat and strat["adds"]):
            why = ("Your roster is full, so filling them means dropping someone. The add above is the only drop "
                   "worth it today; the lineup below already includes it.")
        else:
            why = "Your roster is full and no add is worth a drop today, so leave them open."
        actions.append({"kind": "watch", "text": f"{n} lineup spot{'s' if n != 1 else ''} empty today "
                                                 f"(only {len(lu.get('starters', []))} of your players have games).",
                        "why": why})
    mine_ids = {p["id"] for k in ("starters", "bench", "no_game", "ir") for p in lu.get(k, [])}
    # the Week ahead card shows the stream plan only when the brief follows it (`current`)
    wp_doc = dict(wp, stream_plan=dict(wp["stream_plan"], plans={}, second_spot=None)) if (strat and wp_ok) else wp

    doc = {
        "date": bd["date"],
        "kind": kind,
        "generated_ct": datetime.now(CT).isoformat(timespec="minutes"),
        "data_run_ct": status.get("run_ct"),
        "headline": "",
        "summary": "",
        "matchup": {k: bd[k] for k in ("matchup_period", "period", "in_progress", "me", "opponent",
                                       "expected_cats", "player_games_left", "categories")},
        "actions": actions,
        "lineup": lu,
        "moves": strategy_move_cards(strat)[0] if strat else [as_move(f) for f in bd.get("fills", [])] + (
            [plan_move(step)] if step else ([] if wp_ok else bd["moves"])),
        "alternatives": strategy_move_cards(strat)[1] if strat else [as_move(f) for f in bd.get("fill_alternatives", [])] + (
            [plan_move(step, a) for a in step["alternatives"]] if step else ([] if wp_ok else bd["alternatives"])),
        "roster_room": bd.get("roster_room"),
        "ir_activations": strat.get("activations", []) if strat else bd.get("ir_activations", []),
        "ir_returns_later": ([r for r in strat_rets if not r.get("short")] if strat
                             else bd.get("ir_returns_later", [])),
        "week": dict(week_doc(wp_doc, teams, plan), plan_date=replanned or bd.get("week_plan_date") or bd["date"],
                     strategy=cfg["active"]) if wp_ok else None,
        "next_opponent": next_opp_doc(wp_doc, teams, plan) if wp_ok else None,
        "trades": trades_doc(wp or {}, teams),
        "strategy": {"active": cfg["active"], "name": strategy_name(cfg["active"]), "since": cfg["since"],
                     "previous": cfg["previous"], "followed": cfg["active"] if (strat or cfg["active"] == "current")
                     else "current"},
        "yesterday": yesterday_doc(snap),
        "audit": audit_doc(bd["date"]),
        "model_check": model_check(snap),
        "opp_injuries": bd.get("opp_injuries", []),
        "injury_notes": [{"name": inj[i]["name"], "status": inj[i]["status"], "comment": inj[i]["comment"]}
                         for i in mine_ids if i in inj],
        "news": [],
        "experts": [],
        "prelock": None,
        "weekly": None,
        "notes": stale_note(status, rebuilt_from=rebuilt_from, lineup_date=lu.get("date")) +
                 ([strat_note] if strat_note else []) +
                 ([f"Moves follow the {strategy_name(cfg['active'])} strategy" +
                   (f", approved {cfg['since']}." if cfg.get("since") else ".")] if strat else []),
        "data_status": {"ok": status.get("ok"), "warnings": status.get("warnings", [])[:5]},
    }
    fw_notes, fw_act = final_week_doc(bd["date"], strat)
    doc["notes"] += fw_notes
    if fw_act:
        doc["actions"].append(fw_act)
    of_first, of_last = offer_actions(doc["trades"], drop_ids)
    if of_first or of_last:
        doc["actions"] = of_first + doc["actions"] + of_last
    # Lineup check (Dec 16 2026, Week 9): the saved ESPN lineup vs the lineup card. When they differ it is the first
    # action (after an IR activation, which ESPN needs before anything else; a trade offer follows it), and the
    # headline says so: the brief must never read "No moves today" while Mike's stars sit on his bench.
    lc, lc_act, lc_warn = lineup_check(snap, lu, bd["date"], kind,
                                       [*drop_ids, *ir_ids, *act_drop_ids], status, len(add_ids))
    doc["lineup_check"] = lc
    if lc_act:
        acts = [a for a in doc["actions"] if a.get("activate")]
        doc["actions"] = acts + [lc_act] + [a for a in doc["actions"] if not a.get("activate")]
        doc["headline"] = lc_act["text"]
    if lc_warn:
        doc["actions"].append(lc_warn)
    # ESPN's roster deadline goes above everything: past it, or on an early day, it decides what can still be done
    doc["roster_deadline"] = rd or None
    dl = deadline_action(rd, bool(add_ids or drop_ids or ir_ids or act_ids or act_drop_ids))
    if dl:
        doc["actions"].insert(0, dl)
        doc["headline"] = " ".join(t for t in (dl["text"], doc["headline"]) if t)
    tm = early_tomorrow_action(rd)
    if tm:
        doc["actions"].append(tm)
    doc["matchup"]["trend"] = trend_doc(bd)
    doc["lab"] = lab
    # ids behind the lineup card, so tools/prebuild.py can rebuild the card for an alternative add
    doc["move_ids"] = {"add": [str(i) for i in add_ids], "drop": [str(i) for i in drop_ids],
                       "ir": [str(i) for i in ir_ids], "bench": [str(i) for i in bench_ids],
                       "activate": [str(i) for i in act_ids], "activate_drop": [str(i) for i in act_drop_ids]}
    return doc, bd


def trend_doc(bd, ledger=None):
    """Win chance per category, one point per day of this matchup, for the page's trend lines.
    Past days come from ledger/context/<date>.json (the last data run of that day, written before
    the day's games); today comes from the fresh build. [] when there is nothing to draw."""
    ctx_dir = (ledger or LEDGER) / "context"
    mp, start, today = bd["matchup_period"], bd["period"]["start"], bd["date"]
    pts = []
    for fp in sorted(ctx_dir.glob("*.json")) if ctx_dir.exists() else []:
        day = fp.stem
        if day < start or day >= today:
            continue
        try:
            d = json.loads(fp.read_text())
        except (OSError, ValueError):
            continue
        if d.get("matchup_period") != mp:
            continue
        p = {c: v["p"] for c, v in (d.get("projected") or {}).items()}
        if p:
            exp = d.get("expected_cats")
            pts.append({"date": day, "expected_cats": round(exp if exp is not None else sum(p.values()), 2), "p": p})
    pts.append({"date": today, "expected_cats": bd["expected_cats"],
                "p": {c["cat"]: c["p"] for c in bd["categories"]}})
    return pts if len(pts) >= 2 else []


def context_of(categories):
    return {"weights": {c["cat"]: c["weight"] for c in categories},
            "projected": {c["cat"]: {"mine": c["mine"], "theirs": c["theirs"], "p": c["p"]} for c in categories},
            "attempts": {c["cat"]: c.get("att_mine") for c in categories if c.get("att_mine")}}


def log_frozen(day, kind, now=None):
    """True once the brief Mike acts on for `day` has been published (LOG_FREEZE, Central time)."""
    now = now or datetime.now(CT)
    h, m = LOG_FREEZE.get(kind, (24, 0))
    return (now.date().isoformat(), now.hour * 60 + now.minute) >= (day, h * 60 + m)


def log_decisions(bd, kind, plan="daily"):
    """Log the day's plan and the options it passed over. Runs before LOG_FREEZE replace the day's earlier log of the
    same kind; after it, a logged day never changes (a day with no log yet is still written). Returns the row count."""
    LEDGER.mkdir(exist_ok=True)
    path = LEDGER / "decisions.csv"
    existing = rows(path)
    day = bd["date"]
    logged = sum(1 for r in existing if r["date"] == day and r["kind"] == kind)
    if logged and log_frozen(day, kind):
        return logged
    # one log per day and kind: replace earlier rows for the same day/kind
    keep = [r for r in existing if not (r["date"] == day and r["kind"] == kind)]
    mp = bd["matchup_period"]
    new = []
    for p in bd["lineup"]["starters"]:
        new.append({"rec": "start", "player_id": p["id"], "name": p["name"], "team": p["team"],
                    "note": p.get("inj") or ""})     # the injury tag the brief saw (relay/audit.py)
    for p in bd["lineup"]["bench"]:
        new.append({"rec": "bench", "player_id": p["id"], "name": p["name"], "team": p["team"], "note": p.get("why", "")})
    acts = (bd.get("strategy_moves") or {}).get("activations") if bd.get("strategy_moves") else bd.get("ir_activations")
    for a in acts or []:
        if a.get("hold"):
            continue                # nothing to do today, so nothing to grade
        d = a.get("drop") or {}
        new.append({"rec": "ir_activate", "player_id": a["player"]["id"], "name": a["player"]["name"],
                    "team": a["player"]["team"], "related_id": d.get("id", ""),
                    "related_name": d.get("name") or ("choice needed" if a.get("blocked") else "open spot"),
                    "gain": a.get("gain") if a.get("gain") is not None else "",
                    "note": "blocked: every drop protected" if a.get("blocked") else ""})
    fill_recs = () if bd.get("strategy_moves") else ((bd.get("fills", []), "add"), (bd.get("fill_alternatives", []), "pass"))
    for recs, rec in fill_recs:
        for f in recs:
            new.append({"rec": rec, "player_id": f["add"]["id"], "name": f["add"]["name"], "team": f["add"]["team"],
                        "related_id": "", "related_name": "open spot", "gain": f["gain"]})
    wp = bd.get("week_plan") or {}
    strat = bd.get("strategy_moves")
    for m in (strat or {}).get("moves", []):
        d = m.get("drop") or {}
        new.append({"rec": "add", "player_id": m["add"]["id"], "name": m["add"]["name"], "team": m["add"]["team"],
                    "related_id": d.get("id", ""), "related_name": d.get("name") or "open spot",
                    "note": f"strategy:{strat['strategy']}"})
        # his backups (best first): what the add is graded against. related_id = the add they would replace.
        for b in backups_of(m.get("backups"), [x["add"]["id"] for x in strat["moves"]]):
            new.append({"rec": "backup", "player_id": b["id"], "name": b["name"], "team": b.get("team", ""),
                        "related_id": m["add"]["id"], "related_name": m["add"]["name"],
                        "note": f"strategy:{strat['strategy']}"})
    if not strat and wp.get("stream_plan") and not wp.get("error") and wp["stream_plan"]["plans"][plan].get("days"):
        d0 = wp["stream_plan"]["plans"][plan]["days"][0]
        am = activation_moves(bd)
        if d0["swap"] and d0.get("id") not in {f["add"]["id"] for f in bd.get("fills", [])} \
                and not am["blocked"] and str(d0.get("drop_id") or "") not in am["drop_ids"]:   # same rule as select_moves
            new.append({"rec": "add", "player_id": d0["id"], "name": d0["occupant"], "team": d0["team"],
                        "related_id": d0.get("drop_id") or "", "related_name": d0.get("drop") or "open spot",
                        "gain": d0["day_gain"], "note": "week_plan"})
            for a in d0["alternatives"]:
                new.append({"rec": "pass", "player_id": a["id"], "name": a["name"], "team": a["team"],
                            "related_id": d0.get("drop_id") or "", "related_name": d0.get("drop") or "open spot",
                            "gain": a["gain"], "note": "week_plan"})
    moves_to_log = [] if strat or (wp.get("stream_plan") and not wp.get("error")) else bd["moves"]
    alts_to_log = [] if strat or (wp.get("stream_plan") and not wp.get("error")) else bd["alternatives"]
    for m in moves_to_log:
        new.append({"rec": "add", "player_id": m["add"]["id"], "name": m["add"]["name"], "team": m["add"]["team"],
                    "related_id": m["drop"]["id"], "related_name": m["drop"]["name"], "gain": m["gain"]})
    for m in alts_to_log:
        new.append({"rec": "pass", "player_id": m["add"]["id"], "name": m["add"]["name"], "team": m["add"]["team"],
                    "related_id": m["drop"]["id"], "related_name": m["drop"]["name"], "gain": m["gain"]})
    for r in new:
        r.update({"date": day, "kind": kind, "matchup_period": mp})
    with path.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=DEC_FIELDS, extrasaction="ignore")
        w.writeheader()
        w.writerows(keep + new)
    ctx = LEDGER / "context"
    ctx.mkdir(exist_ok=True)
    cpath = ctx / f"{day}.json"
    try:
        by_kind = json.loads(cpath.read_text()).get("by_kind") or {}
    except (OSError, ValueError):
        by_kind = {}
    c = context_of(bd["categories"])
    by_kind[kind] = c   # grading prices each add with the weights of the brief that made it
    cpath.write_text(json.dumps({"date": day, "matchup_period": mp, "expected_cats": bd["expected_cats"], **c,
                                 "by_kind": by_kind}, indent=1))
    return len(new)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("snap")
    ap.add_argument("out")
    ap.add_argument("--kind", default="morning")
    ap.add_argument("--no-log", action="store_true")
    ap.add_argument("--plan", choices=PLANS, default="daily",
                    help="stream plan the actions and the week card follow (one plan, never a mix)")
    ap.add_argument("--teams", help="JSON file {team_id: {name, owners}} to restore team names")
    ap.add_argument("--pending", help="JSON file of trades still in ESPN's review period (project doc "
                                      "claude/league/pending-trades.json); see relay/pending.py")
    a = ap.parse_args()
    teams = json.loads(Path(a.teams).read_text()) if a.teams else None
    doc, bd = build(a.snap, a.kind, teams, a.plan, pending=a.pending)
    Path(a.out).parent.mkdir(parents=True, exist_ok=True)
    Path(a.out).write_text(json.dumps(doc, indent=1))
    n = 0 if a.no_log else log_decisions(bd, a.kind, a.plan)
    print(json.dumps({"out": a.out, "actions": len(doc["actions"]), "logged": n,
                      "expected_cats": bd["expected_cats"], "opponent": bd["opponent"]["name"]}))


if __name__ == "__main__":
    main()
