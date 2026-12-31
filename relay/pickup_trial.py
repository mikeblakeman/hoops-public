"""Pickup trial: a shadow test, logged and never shown as advice (Mike approved 2026-12-31).

Question: do free agent picks get better when the ranking also counts
- recent minutes: a player's last few games against his usual minutes, and
- newly injured teammates: minutes his team is missing today beyond its usual?

Every morning before the brief's 7:23 AM log freeze this writes ledger/pickup_trial/<date>.json with the brief's own
adds and top free agents next to the trial's. Finished days are graded with that morning's matchup weights into
ledger/pickup_trial/summary.json. The brief, the lineup and the strategy lab never read any of it.

Decided before the test started: the measure is the average value of each ranking's top TOP_N free agents on the same
night, in expected categories. After TRIAL_NIGHTS graded nights the new ranking passes with PASS_GAIN or more per pick
AND more nights better than worse. A pass is only a recommendation: Mike decides.

Usage: python -m relay.pickup_trial snapshots [--ledger ledger]
"""
import argparse
import json
from datetime import datetime
from pathlib import Path

from . import history as H
from . import matchup as MU
from . import moves as MV
from . import strategies as S

TOP_N = 4
TRIAL_NIGHTS = 14
PASS_GAIN = 0.005
FREEZE = (7, 23)          # the morning brief's log freeze (tools/brief.py LOG_FREEZE)
MIN_WEIGHT = 0.7          # how much of the recent-minutes change counts
OUT_WEIGHT = 0.1          # +10% for each full game (48 minutes) of newly missing teammate minutes
HALFLIFE = 3              # games; recent minutes are an average that halves in weight every 3 games
RATIO_LIMITS = (0.5, 1.6)
OUT_LIMIT = 1.5
USUAL_GAMES = 7           # the team's last games that set its usual missing minutes
MIN_GAMES = 5
LINE = ("PTS", "REB", "AST", "STL", "BLK", "3PM", "3PA", "TO", "FGA", "FTA", "FGM", "FTM", "DD")


def recent_minutes(lines, day):
    """{player id: recent minutes a game} from games before `day`. lines: relay.history.daily_lines."""
    decay, num, den = 0.5 ** (1 / HALFLIFE), {}, {}
    for d in sorted(x for x in lines if x < day):
        for pid, ln in lines[d].items():
            num[pid] = num.get(pid, 0.0) * decay + ln["MIN"] / ln["GP"]
            den[pid] = den.get(pid, 0.0) * decay + 1.0
    return {pid: num[pid] / den[pid] for pid in num}


def missing_minutes(vals, status):
    """{team: usual minutes of its players who are out}. status: {player id: injury status}."""
    out = {}
    for pid, v in vals.items():
        if (status.get(pid) or "").upper() in MU.HARD_OUT:
            out[v.get("pro_team")] = out.get(v.get("pro_team"), 0.0) + MU._num(v.get("min"))
    return out


def factors(snap, vals, sched, day, lines=None):
    """{free agent id: what his per-game line is multiplied by}. Uses only what was known on the morning of `day`."""
    day = str(day)
    recent = recent_minutes(lines if lines is not None else H.daily_lines(snap), day)
    today = missing_minutes(vals, {pid: v.get("injury_status") for pid, v in vals.items()})
    played = {}
    for g in sched:
        if g["date_ct"] < day:
            played.setdefault(g["team"], set()).add(g["date_ct"])
    past, usual = {}, {}
    for team, ds in played.items():
        xs = []
        for d in sorted(ds)[-USUAL_GAMES:]:
            if d not in past:
                rows = MU._rows(Path(snap) / "history" / "injury" / f"{d}.csv")
                past[d] = missing_minutes(vals, {r["player_id"]: r["injury_status"] for r in rows}) if rows else None
            if past[d] is not None:
                xs.append(past[d].get(team, 0.0))
        if xs:
            usual[team] = sum(xs) / len(xs)
    out = {}
    for pid, v in vals.items():
        if v.get("status") not in MU.FREE or MU._num(v.get("season_gp")) < MIN_GAMES:
            continue
        team, f = v.get("pro_team"), 1.0
        if pid in recent:
            r = recent[pid] / max(MU._num(v.get("min")), 10.0)
            f += MIN_WEIGHT * (min(RATIO_LIMITS[1], max(RATIO_LIMITS[0], r)) - 1)
        if team in usual:
            new = (today.get(team, 0.0) - usual[team]) / 48
            f += OUT_WEIGHT * min(OUT_LIMIT, max(-OUT_LIMIT, new))
        out[pid] = f
    return out


def scaled(v, f):
    """A valuations row with every per-game amount times f (shooting percentages stay)."""
    out = dict(v)
    for c in LINE:
        if v.get(f"pg_{c}") not in (None, ""):
            out[f"pg_{c}"] = MU._num(v[f"pg_{c}"]) * f
    return out


def rescale(D, fac):
    D.vals = {pid: scaled(v, fac[pid]) if pid in fac else v for pid, v in D.vals.items()}


def trial_ctx(fac):
    """A strategies.Ctx (fill strategies only) that prices free agents with the trial's factors. Odds and weights are worked out first, on
    the brief's own numbers, so the two rankings differ only in how free agents are rated."""
    class TrialCtx(S.Ctx):
        def context(self):
            first, c = self._c is None, super().context()
            if first:
                rescale(self.data(), fac)
            return c
    return TrialCtx


def top_free_agents(D, sp, O):
    pool = [p for p in S.free_agents(D) if p["avail"] > 0 and MU.plays(D, p, sp)]
    return [{"id": p["id"], "name": p["name"]} for p in
            sorted(pool, key=lambda p: MU.matchup_value(p, O), reverse=True)[:TOP_N]]


def decide(snap, day):
    """Today's trial record: both rankings' adds and top free agents, and the weights to grade them with."""
    sid = MV.load_strategy()["active"]
    if sid not in MV.FILL_STRATEGIES:
        return None
    D = MU.Data(snap).set_day(day)
    D.self_fill = True        # as strategies.decide does for a fill strategy, so the weights match the brief's
    c = MU._context(D, day)
    if not c or not c["sps"] or D.sp_dates.get(c["sps"][0]) != day.isoformat() or not MU.game_day(D, c["sps"][0]):
        return None
    fac, sp, O = factors(snap, D.vals, D.sched, day), c["sps"][0], c["O"]
    rec = {"date": day.isoformat(), "data_run_ct": D.status.get("run_ct"), "strategy": sid,
           "weights": {k: {"w": o["w"], "pct": o["mine"], "att": o["att_m"]} for k, o in O.items()}, "rankings": {}}
    for name, cls in (("brief", None), ("trial", trial_ctx(fac))):
        dec = S.real_decision(snap, day, sid, ctx_cls=cls)
        if name == "trial":
            rescale(D, fac)
        rec["rankings"][name] = {"top": top_free_agents(D, sp, O),
                                 "adds": [{"id": m["add"]["id"], "name": m["add"]["name"]} for m in dec["moves"]]}
    seen = {p["id"] for r in rec["rankings"].values() for p in r["top"] + r["adds"]}
    rec["factors"] = {i: round(fac.get(i, 1.0), 3) for i in sorted(seen)}
    return rec


def worth(line, weights):
    """Expected categories a stat line was worth with that morning's weights (0 when he did not play)."""
    if not line:
        return 0.0
    v = 0.0
    for c, o in weights.items():
        if c in MU.RATIO:
            m, att = MU.RATIO[c]
            if o["att"]:
                v += o["w"] * (line[m] - o["pct"] * line[att]) / o["att"]
        else:
            v += o["w"] * line.get(c, 0.0)
    return v


def summarize(records, lines):
    nights = []
    for r in sorted(records, key=lambda r: r["date"]):
        if r["date"] not in lines:
            continue
        L, n = lines[r["date"]], {"date": r["date"]}
        for kind in ("top", "adds"):
            avg = {}
            for name in ("brief", "trial"):
                ps = r["rankings"][name][kind]
                avg[name] = sum(worth(L.get(p["id"]), r["weights"]) for p in ps) / len(ps) if ps else None
            n[kind] = {**{k: None if v is None else round(v, 4) for k, v in avg.items()},
                       "gain": None if None in avg.values() else round(avg["trial"] - avg["brief"], 4)}
        nights.append(n)
    g = [n["top"]["gain"] for n in nights if n["top"]["gain"] is not None]
    better, worse = sum(x > 0 for x in g), sum(x < 0 for x in g)
    avg = sum(g) / len(g) if g else None
    done = len(g) >= TRIAL_NIGHTS
    return {"nights_graded": len(g), "nights_needed": TRIAL_NIGHTS, "gain_per_pick": None if avg is None else round(avg, 4),
            "nights_better": better, "nights_worse": worse, "nights_same": len(g) - better - worse,
            "result": "running" if not done else "pass" if avg >= PASS_GAIN and better > worse else "fail",
            "rule": f"After {TRIAL_NIGHTS} graded nights: at least +{PASS_GAIN} expected categories per pick and more "
                    "nights better than worse.", "nights": nights}


def run(snap, ledger, now=None):
    now = now or datetime.now(MU.CT)
    out = Path(ledger) / "pickup_trial"
    out.mkdir(parents=True, exist_ok=True)
    dest = out / f"{now.date().isoformat()}.json"
    if (now.hour, now.minute) < FREEZE:      # the last run before the brief wins, like the brief's own log
        status = json.loads((Path(snap) / "status.json").read_text())
        if str(status.get("run_ct") or "")[:10] == now.date().isoformat():     # never decide on a stale snapshot
            rec = decide(snap, now.date())
            if rec:
                dest.write_text(json.dumps(rec, indent=1))
    records = [json.loads(fp.read_text()) for fp in sorted(out.glob("20*.json"))]
    s = summarize(records, H.daily_lines(snap))
    (out / "summary.json").write_text(json.dumps(s, indent=1))
    return s


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("snap")
    ap.add_argument("--ledger", default=str(Path(__file__).resolve().parents[1] / "ledger"))
    a = ap.parse_args()
    s = run(a.snap, a.ledger)
    print({k: v for k, v in s.items() if k != "nights"})
