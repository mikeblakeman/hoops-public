"""Grade logged decisions and expert calls against what actually happened.

Usage: python tools/grade.py snapshots [--since YYYY-MM-DD]

Daily stat lines come from consecutive season-total files in
snapshots/history/totals/ (file D = totals entering day D, so games on day D =
file(D+1) - file(D)).

Decisions: each "add" is compared with its own backups from the same brief (or
that day's "pass" alternatives), priced with that brief's matchup weights. Misses are alternatives that clearly beat
what was recommended; each is tagged with how highly the engine rated him, so
noise (rated low, one big game) is separated from model blind spots.

Expert calls: realized per-game value (league z-scores) over the call's
horizon, versus the waiver-wire replacement level. Sources get a hit rate
shrunk toward 50% until the sample is large.
"""
import argparse
import csv
import json
import sys
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LEDGER = ROOT / "ledger"
COUNT = ["PTS", "REB", "AST", "STL", "BLK", "3PM", "FGM", "FTM", "DD", "TO"]
RATIO = {"FG%": ("FGM", "FGA"), "FT%": ("FTM", "FTA"), "3PT%": ("3PM", "3PA")}
FIELDS = ["PTS", "REB", "AST", "STL", "BLK", "3PM", "3PA", "FGM", "FGA", "FTM", "FTA", "DD", "TO", "MIN", "GP"]


def rows(p):
    p = Path(p)
    if not p.exists() or p.stat().st_size == 0:
        return []
    with p.open() as f:
        return list(csv.DictReader(f))


def f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return 0.0


def daily_lines(snap):
    files = sorted((Path(snap) / "history" / "totals").glob("*.csv"))
    tot = {fp.stem: {r["player_id"]: {k: f(r.get(k)) for k in FIELDS} for r in rows(fp)} for fp in files}
    days = sorted(tot)
    lines = {}
    for a, b in zip(days, days[1:]):
        if date.fromisoformat(b) - date.fromisoformat(a) != timedelta(days=1):
            continue
        day = {}
        for pid, t1 in tot[b].items():
            t0 = tot[a].get(pid, {k: 0.0 for k in FIELDS})
            d = {k: t1[k] - t0[k] for k in FIELDS}
            if d["GP"] >= 1:
                day[pid] = d
        lines[a] = day
    return lines, (days[-1] if days else None)


def matchup_value(line, ctx):
    w = ctx["weights"]
    v = 0.0
    for c, wc in w.items():
        if c in RATIO:
            m, att = RATIO[c]
            team_pct = ctx["projected"].get(c, {}).get("mine") or 0
            team_att = (ctx.get("attempts") or {}).get(c) or 0
            if team_att:
                v += wc * (line.get(m, 0) - team_pct * line.get(att, 0)) / team_att
        else:
            v += wc * line.get(c, 0)
    return v


def generic_value(line, gp, params):
    if gp <= 0:
        return None
    v = 0.0
    for c, p in params.items():
        if p["kind"] == "ratio":
            m, att = RATIO[c]
            x = (line.get(m, 0) - p["rate"] * line.get(att, 0)) / gp
        else:
            x = line.get(c, 0) / gp
        z = (x - p["mu"]) / (p["sd"] or 1)
        v += -z if p.get("reverse") else z
    return v


def teams_playing(snap):
    """{day: teams with a game} from the schedule, or {} when there is none."""
    out = {}
    for r in rows(Path(snap) / "schedule.csv"):
        out.setdefault(r.get("date_ct"), set()).add(r.get("team"))
    return out


def rostered(snap, day):
    """Mike's roster at that day's last saved lineup and the next morning (an add made after the afternoon run shows
    only in the second), or None when neither was saved."""
    status = Path(snap) / "status.json"
    tid = str(json.loads(status.read_text()).get("my_team_id")) if status.exists() else ""
    nxt = (date.fromisoformat(day) + timedelta(days=1)).isoformat()
    ids, seen = set(), False
    for d in (day, nxt):
        rs = rows(Path(snap) / "history" / "lineups" / f"{d}.csv")
        seen = seen or bool(rs)
        ids |= {r["player_id"] for r in rs if r.get("team_id") == tid}
    return ids if seen else None


def grade_decisions(lines, since, snap=None):
    """(graded rows, misses). Each recommended add is compared with the free agents the same brief listed instead:
    his own backups, or (one-streaming-spot plan, before Nov 24 2026) that day's passed-over options. Only options
    whose team played count. An add with nothing to compare is kept with an empty `baseline` and left out of the win
    rate; until Dec 25 2026 it was compared with zero, so nearly every add "won"."""
    dec = [r for r in rows(LEDGER / "decisions.csv") if r["date"] >= since and r["date"] in lines]
    games = teams_playing(snap) if snap else {}
    out, misses = [], []
    by_day = {}
    for r in dec:
        by_day.setdefault(r["date"], []).append(r)
    for day, rs in sorted(by_day.items()):
        cpath = LEDGER / "context" / f"{day}.json"
        if not cpath.exists():
            continue
        ctx = json.loads(cpath.read_text())
        L = lines[day]
        mine = rostered(snap, day) if snap else None
        done = set()   # the pre-lock log repeats morning calls not made yet: grade each call once
        for kind in ("morning", "prelock"):
            ks = [r for r in rs if r["kind"] == kind]
            kctx = (ctx.get("by_kind") or {}).get(kind) or ctx

            def val(pid):
                return matchup_value(L[pid], kctx) if pid in L else 0.0

            def played(r):
                return r["player_id"] in L or day not in games or r.get("team") in games[day]
            adds = [r for r in ks if r["rec"] == "add" and ("add", r["player_id"]) not in done]
            passes = [r for r in ks if r["rec"] == "pass"]
            for r in adds:
                done.add(("add", r["player_id"]))
                v = val(r["player_id"])
                own = [x for x in ks if x["rec"] == "backup" and x["related_id"] == r["player_id"]]
                alts = [x for x in (own or passes) if played(x)]
                base = sum(val(x["player_id"]) for x in alts) / len(alts) if alts else None
                out.append({"date": day, "kind": kind, "rec": "add", "name": r["name"], "value": round(v, 4),
                            "baseline": "" if base is None else round(base, 4), "compared_with": len(alts),
                            "edge": "" if base is None else round(v - base, 4),
                            "win": "" if base is None else v > base,
                            "made": "" if mine is None else r["player_id"] in mine})
                for rank, x in enumerate(own, 1):
                    miss(misses, day, x, val(x["player_id"]), v, rank)
            # IR activations (claude/engine/ir-activation-spec.md): the player moved off IR vs the player dropped
            for r in ks:
                if r["rec"] == "ir_activate" and r.get("related_id") and ("ir", r["player_id"]) not in done:
                    done.add(("ir", r["player_id"]))
                    v, vd = val(r["player_id"]), val(r["related_id"])
                    out.append({"date": day, "kind": kind, "rec": "ir_activate", "name": r["name"],
                                "value": round(v, 4), "baseline": round(vd, 4), "compared_with": 1,
                                "edge": round(v - vd, 4), "win": v >= vd, "made": ""})
            best_add = max((val(r["player_id"]) for r in ks if r["rec"] == "add"), default=0.0)
            for rank, r in enumerate(passes, 1):
                if ("miss", r["player_id"]) in done:
                    continue
                done.add(("miss", r["player_id"]))
                miss(misses, day, r, val(r["player_id"]), best_add, rank)
    return out, misses


def miss(misses, day, r, v, ours, rank):
    """Record an option that clearly beat what was recommended."""
    if v > ours + 0.05:
        misses.append({"date": day, "name": r["name"], "value": round(v, 4), "best_add": round(ours, 4),
                       "engine_rank_among_alternatives": rank,
                       "kind": "near miss" if rank <= 2 else "likely noise or blind spot"})


def plan_since(default):
    """The date the strategy in use started, or `default`."""
    try:
        sys.path.insert(0, str(ROOT))
        from relay.moves import load_strategy
        return max(load_strategy().get("since") or default, default)
    except Exception:  # noqa: BLE001
        return default


def add_summary(adds):
    """The add record for ledger/summary.json. The standard error treats each night as one sample: adds on the same
    night share its luck."""
    cmp_ = [d for d in adds if d["baseline"] != ""]
    known = [d for d in adds if d["made"] != ""]
    nights = {}
    for d in cmp_:
        nights.setdefault(d["date"], []).append(d["edge"])
    means = [sum(x) / len(x) for x in nights.values()]
    se = None
    if len(means) >= 2:
        m = sum(means) / len(means)
        se = round((sum((x - m) ** 2 for x in means) / (len(means) - 1) / len(means)) ** 0.5, 3)
    wins = sum(1 for d in cmp_ if d["win"])
    return {"adds_recommended": len(adds), "adds_made": sum(1 for d in known if d["made"]),
            "adds_graded": len(cmp_), "adds_beat_alternatives": wins,
            "add_win_rate": round(wins / len(cmp_), 3) if cmp_ else None,
            "add_edge": round(sum(d["edge"] for d in cmp_) / len(cmp_), 3) if cmp_ else None,
            "add_edge_se": se, "add_nights": len(nights),
            "add_baseline": "the average of the add's own backups that night (expected categories)"}


def grade_calls(lines, last_day, params, repl):
    calls = rows(LEDGER / "expert_calls.csv")
    graded = []
    for c in calls:
        if not c["player_id"]:
            continue
        h = int(f(c["horizon_days"]) or 7)
        start = date.fromisoformat(c["date"])
        end = start + timedelta(days=h)
        if not last_day or end.isoformat() > last_day:
            continue  # horizon not finished yet
        agg = {k: 0.0 for k in FIELDS}
        d = start
        while d < end:
            ln = lines.get(d.isoformat(), {}).get(c["player_id"])
            if ln:
                for k in FIELDS:
                    agg[k] += ln[k]
            d += timedelta(days=1)
        v = generic_value(agg, agg["GP"], params)
        positive = c["call"] in ("add", "stream", "start", "buy", "hold")
        if v is None:
            hit = not positive
        else:
            hit = (v >= repl) if positive else (v < repl)
        graded.append({"date": c["date"], "source": c["source"], "player": c["player"], "call": c["call"],
                       "games": agg["GP"], "value_pg": None if v is None else round(v, 2), "hit": hit})
    board = {}
    for g in graded:
        s = board.setdefault(g["source"], {"n": 0, "hits": 0})
        s["n"] += 1
        s["hits"] += int(g["hit"])
    for s in board.values():
        s["raw_rate"] = round(s["hits"] / s["n"], 3)
        s["shrunk_rate"] = round((s["hits"] + 2.5) / (s["n"] + 5), 3)
        s["trust"] = "enough data" if s["n"] >= 50 else "small sample"
    leaderboard = sorted(({"source": k, **v} for k, v in board.items()), key=lambda x: -x["shrunk_rate"])
    return graded, leaderboard


def calls_from_db(calls_dir, snap):
    """Convert exported page-database docs ({"date", "calls": [...]}) into ledger/expert_calls.csv."""
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import ledger as LG
    allc = []
    for fp in sorted(Path(calls_dir).rglob("*.json")):
        d = json.loads(fp.read_text())
        d = d.get("data", d)
        for c in d.get("calls", []):
            c.setdefault("date", d.get("date"))
            allc.append(c)
    tmp = Path(LEDGER) / "_calls_import.json"
    Path(LEDGER).mkdir(parents=True, exist_ok=True)
    tmp.write_text(json.dumps(allc))
    LG.PATH = Path(LEDGER) / "expert_calls.csv"
    if LG.PATH.exists():
        LG.PATH.unlink()
    LG.add_calls(tmp, snap)
    tmp.unlink()


def lineup_miss_summary(snap, through, since):
    """Brief starters who sat on Mike's ESPN bench and played (relay/review.py lineup_misses), for the last finished
    matchup (the Monday review's "lineup misses" line), the one in progress and the season. Never raises."""
    try:
        sys.path.insert(0, str(ROOT))
        from relay import history as H
        from relay import matchup as MU
        from relay import review as RV
        D = MU.Data(snap)
        lines = H.daily_lines(snap)
        cal = sorted(D.cal, key=lambda r: int(r["matchup_period"]))
        out = {}
        done = [r for r in cal if r["end"] <= through]
        if done:
            r = done[-1]
            out["last_week"] = dict(RV.lineup_misses(snap, LEDGER, r["start"], r["end"], lines, D),
                                    matchup_period=int(r["matchup_period"]))
        cur = next((r for r in cal if r["start"] <= through < r["end"]), None)
        if cur:
            out["this_week"] = dict(RV.lineup_misses(snap, LEDGER, cur["start"], through, lines, D),
                                    matchup_period=int(cur["matchup_period"]))
        season = RV.lineup_misses(snap, LEDGER, since, through, lines, D)
        out["season"] = {"days": season["count"], "cost": season["cost"],
                         "dates": [d["date"] for d in season["days"]]}
        return out
    except Exception as e:  # noqa: BLE001
        return {"error": f"{type(e).__name__}: {e}"}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("snap")
    ap.add_argument("--since", default="2026-10-20")
    ap.add_argument("--ledger", help="ledger directory (default: repo ledger/)")
    ap.add_argument("--calls-dir", help="directory of expert-call JSON docs exported from the brief page database")
    a = ap.parse_args()
    global LEDGER
    if a.ledger:
        LEDGER = Path(a.ledger)
    if a.calls_dir:
        calls_from_db(a.calls_dir, a.snap)
    lines, last_day = daily_lines(a.snap)
    meta = json.loads((Path(a.snap) / "valuation_meta.json").read_text())
    graded, misses = grade_decisions(lines, a.since, a.snap)
    dec = [d for d in graded if d["rec"] == "add"]
    acts = [d for d in graded if d["rec"] == "ir_activate"]
    calls, board = grade_calls(lines, last_day, meta.get("params", {}), meta.get("replacement_value", 0))
    LEDGER.mkdir(exist_ok=True)
    since_plan = plan_since(a.since)
    summary = {
        "through": last_day, "since": a.since,
        # the strategy in use (relay/strategy.json); the whole season, older plans included, is in `adds_season`
        "adds_since": since_plan, **add_summary([d for d in dec if d["date"] >= since_plan]),
        "adds_season": add_summary(dec),
        "ir_activations_graded": len(acts),
        "ir_activation_win_rate": round(sum(1 for d in acts if d["win"]) / len(acts), 3) if acts else None,
        "misses": sorted(misses, key=lambda m: -(m["value"] - m["best_add"]))[:5],
        "expert_calls_graded": len(calls),
        "sources": board,
        "lineup_misses": lineup_miss_summary(a.snap, last_day, a.since) if last_day else None,
    }
    (LEDGER / "summary.json").write_text(json.dumps(summary, indent=1))
    for name, data in (("graded_decisions.csv", graded), ("graded_calls.csv", calls)):
        if data:
            with (LEDGER / name).open("w", newline="") as fh:
                w = csv.DictWriter(fh, fieldnames=list(data[0].keys()))
                w.writeheader()
                w.writerows(data)
    print(json.dumps(summary, indent=1))


if __name__ == "__main__":
    main()
