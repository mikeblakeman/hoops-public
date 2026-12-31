"""Nightly audit: what went right and wrong last night, and who could have done something about it.

Spec: claude/engine/nightly-audit-spec.md. Run by the data job after grading:
    python -m relay.audit snapshots [--ledger ledger] [--from YYYY-MM-DD]

One unit throughout: expected categories this week. It starts from the pre-game forecast of the brief Mike acted on
(the pre-lock build, or the morning one when games tipped before it) and swaps in what really happened, one step at a
time, always in this order:
    availability  planned starters who did not play, against the sit-out chance the forecast already held
    performance   how those who played did against their projection (minutes, then output per minute)
    execution     the plan's starters against the players ESPN counted
    opponent      the other team against its projection
What is left between this forecast and the next morning's is `unexplained` (injuries, roster moves, odds settling).

A night is `verified` when some set of Mike's players adds up to ESPN's daily totals. Otherwise it is `provisional`:
it is tried again for RETRY_DAYS and never counts in a week, season or pattern. An audit explains one night. It is
never a reason to change strategy, and nothing here changes a setting.

Writes ledger/audit/<date>.json, nights.csv and summary.json. Teams appear by id only.
"""
import argparse
import csv
import json
import shutil
import sys
from datetime import date, timedelta
from pathlib import Path
from statistics import NormalDist

from . import history as H
from . import matchup as MU
from . import review as RV

N = NormalDist()
ROOT = Path(__file__).resolve().parents[1]
STEPS = ("availability", "performance", "execution", "opponent")
LABEL = {"availability": "Who played", "performance": "How they played", "execution": "Your lineup",
         "opponent": "Opponent"}
KEYS = ["PTS", "REB", "AST", "STL", "BLK", "3PM", "3PA", "FGM", "FGA", "FTM", "FTA", "DD"]
OFF = RV.OFF
RETRY_DAYS = 3         # a provisional night is tried again this long
MISTAKE_MIN = 0.1     # expected categories a lineup gap must have cost before the games to count as a mistake
MISTAKE_DAYS = 14      # window for repeated mistakes
DROP_DAYS = 7          # a dropped player is judged on his next week
FIRST_DAY = "2026-11-07"   # the first day with a saved finished brief
NIGHT_FIELDS = ["date", "matchup_period", "status", "plan", "starters", *STEPS, "total", "forecast", "next_forecast",
                "unexplained", "adds", "adds_won", "adds_made", "mistakes"]


def zero():
    return dict.fromkeys(KEYS, 0.0)


def plus(a, b, k=1.0):
    return {c: a[c] + k * b.get(c, 0.0) for c in KEYS}


def total(lines):
    out = zero()
    for x in lines:
        out = plus(out, x)
    return out


# ------------------------------------------------------------------ odds
class Odds:
    """The forecast behind one brief (ledger/context): how the expected categories move when totals move."""

    def __init__(self, ctx):
        self.cats = []
        for c, v in ctx["projected"].items():
            p = v["p"]
            z = N.inv_cdf(min(max(p, 0.001), 0.999))
            margin, w = v["mine"] - v["theirs"], (ctx.get("weights") or {}).get(c) or 0.0
            # the forecast's spread: from margin and odds, or near a coin flip from the weight (its slope)
            sd = margin / z if abs(z) > 0.3 and margin / z > 0 else (N.pdf(z) / w if w > 0 else None)
            self.cats.append((c, p, z, sd, v["mine"], v["theirs"], (ctx.get("attempts") or {}).get(c)))
        self.base = sum(x[1] for x in self.cats)

    def by_cat(self, mine, theirs):
        """{category: expected categories} after the week totals move by these component amounts."""
        out = {}
        for c, p, z, sd, m, t, att in self.cats:
            if c in MU.RATIO:
                k, a = MU.RATIO[c]
                att = att or 0.0
                pct = lambda q, d: (q * att + d[k]) / (att + d[a]) if att + d[a] > 0 else q  # noqa: E731
                d = (pct(m, mine) - m) - (pct(t, theirs) - t)
            else:
                d = mine[c] - theirs[c]
            out[c] = p + (N.cdf(z + d / sd) - N.cdf(z) if sd else 0.0)
        return out

    def exp(self, mine, theirs=None):
        return sum(self.by_cat(mine, theirs or zero()).values())


# ------------------------------------------------------------------ one night
class Night:
    """Everything known about one day, from the snapshot and the ledger."""

    def __init__(self, snap, ledger, day, D, lines):
        self.snap, self.ledger, self.day, self.D = Path(snap), Path(ledger), day, D
        self.next = (date.fromisoformat(day) + timedelta(days=1)).isoformat()
        self.lines = lines.get(day) or {}
        self.sp = next((s for s, d in D.sp_dates.items() if d == day), None)
        self.mp, _, self.row = MU.current_period(D, date.fromisoformat(day))
        self.opp = MU.opponent(D, self.mp) if self.mp else None
        self.proj, self.exact = H.proj_for(self.snap, day)
        self.status = {r["player_id"]: (r.get("injury_status") or "").upper()
                       for r in H.rows(self.snap / "history" / "injury" / f"{day}.csv")}
        self.rows = H.rows(self.snap / "history" / "lineups" / f"{day}.csv")
        self.rows_next = H.rows(self.snap / "history" / "lineups" / f"{self.next}.csv")
        self.season = {r["player_id"]: r for r in H.rows(self.snap / "history" / "totals" / f"{day}.csv")}
        self.dec = [r for r in H.rows(self.ledger / "decisions.csv") if r["date"] == day]
        self.play = self._play()

    def _play(self):
        """Playing-time rates as they stood that morning (no hindsight)."""
        from . import lab
        view = lab.make_view(self.snap, self.day)
        try:
            return MU.play_rates(view, self.D.vals, self.D.sched)[0]
        except Exception:  # noqa: BLE001
            return {}
        finally:
            shutil.rmtree(view, ignore_errors=True)

    def team_rows(self, tid, nxt=False):
        return [r for r in (self.rows_next if nxt else self.rows) if r["team_id"] == str(tid)]

    def line(self, pid):
        p, f = self.proj.get(pid) or {}, self.D.calib or {}
        return {k: p.get(k, 0.0) * f.get(k, 1.0) for k in KEYS}

    def avail(self, pid, tag=None):
        """Chance he plays, as the forecast had it. tag: the injury status the brief saw for its own starter
        (decisions.csv `note`); without one, that morning's report. A starter listed out was due back that day, which
        the engine counted as 85% (until 2026-12-31). Day-to-day was 75% in the forecasts through that day."""
        tag_ = self.status.get(pid) if tag is None else tag
        a = MU.availability(tag_)
        if (tag_ or "").upper() == "DAY_TO_DAY" and self.day <= "2026-12-31":
            a = 0.75
        return (0.85 if tag is not None and a == 0 else a) * self.play.get(pid, 1.0)

    def has_game(self, pid, row=None):
        team = (row or {}).get("pro_team") or (self.D.vals.get(pid) or {}).get("pro_team") or ""
        return pid in self.lines or (self.sp, team) in self.D.games

    def plan(self):
        """(kind, starter rows, forecast): the brief Mike acted on that night."""
        ctx = _ctx(self.ledger, self.day)
        for kind in RV.plan_order(self.D, self.sp):
            st = [r for r in self.dec if r["kind"] == kind and r["rec"] == "start"]
            c = (ctx.get("by_kind") or {}).get(kind) or (ctx if ctx.get("projected") else None)
            if st and c:
                return kind, st, c
        return None, [], None

    def slot(self, pid):
        """His slot in Mike's last saved lineup, or None when he was not on the roster then."""
        return next((r["slot"] for r in self.team_rows(self.D.my_tid) if r["player_id"] == pid), None)

    def rival(self, pid):
        """The other team that had him that day or the next morning, or None."""
        return next((r["team_id"] for r in self.rows + self.rows_next
                     if r["player_id"] == pid and r["team_id"] != self.D.my_tid), None)

    def opponent_expected(self):
        """The other team's best lineup that night plus its usual streaming, as the forecast counts it."""
        ps = []
        for r in self.team_rows(self.opp):
            pid = r["player_id"]
            p = MU.make_player(self.D, pid)
            a = self.avail(pid)
            if r["slot"] == "IR" or not p or a <= 0 or not self.has_game(pid, r):
                continue
            ps.append(dict(p, line=self.line(pid), avail=a))
        st, _, _ = MU.assign(ps, self.D.slots, lambda p: p["value"])
        out = zero()
        for p, _s in MU.with_stream(self.D, st, MU.streaming(self.D, self.opp, [self.sp])):
            out = plus(out, p["line"], p["avail"] * p.get("share", 1.0))
        return out


def _ctx(ledger, day):
    try:
        return json.loads((Path(ledger) / "context" / f"{day}.json").read_text())
    except (OSError, ValueError):
        return {}


def _load(path):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None


def names(xs, most=3):
    xs = list(xs)
    if len(xs) > most:
        return ", ".join(xs[:most]) + f" and {len(xs) - most} more"
    return " and ".join([", ".join(xs[:-1]), xs[-1]] if len(xs) > 1 else xs)


def sgn(x, d=1):
    return f"{'+' if round(x, d) > 0 else '-' if round(x, d) < 0 else ''}{abs(x):.{d}f}"


def dow(d):
    return date.fromisoformat(d).strftime("%a %b %-d")


def stat_gap(odds, act, exp_line, effect):
    """The one stat behind a player's effect on the week, in plain numbers: '+3 BLK vs projection' or '3-for-14 FG'."""
    by = odds.by_cat(plus(act, exp_line, -1.0), zero())
    sign = 1 if effect > 0 else -1
    c = max(((v - x[1]) * sign, x[0]) for x, v in zip(odds.cats, by.values()))[1]
    if c in MU.RATIO:
        m, a = MU.RATIO[c]
        return f"{act[m]:.0f}-for-{act[a]:.0f} {c.rstrip('%') if c != '3PT%' else '3PT'}"
    return f"{act[c]:.0f} {c}, {sgn(act[c] - exp_line[c])}"


def next_forecast(n):
    """Expected categories the next morning, or the categories won when the matchup ended that night."""
    if n.row and n.row["end"] == n.day:
        fin = H.load_final(n.snap, n.row["matchup_period"]) or {}
        a, b = fin.get(n.D.my_tid), fin.get(str(n.opp))
        if not a or not b:
            return None
        ids = [str(MU.STAT_ID[c]) for c in RV.CATS]
        return sum(1.0 if H.num(a.get(i)) > H.num(b.get(i)) else 0.5 if H.num(a.get(i)) == H.num(b.get(i)) else 0.0
                   for i in ids)
    c = (_ctx(n.ledger, n.next).get("by_kind") or {}).get("morning")
    return sum(v["p"] for v in c["projected"].values()) if c else None


def add_grades(ledger, day):
    """That night's adds against their backups (tools/grade.py), or None when they are not graded yet."""
    g = [r for r in H.rows(Path(ledger) / "graded_decisions.csv") if r["date"] == day and r["rec"] == "add"]
    if not g:
        return None
    cmp_ = [r for r in g if r.get("baseline") not in ("", None)]
    return {"n": len(g), "compared": len(cmp_), "won": sum(r["win"] == "True" for r in cmp_),
            "made": sum(r.get("made") == "True" for r in g),
            "rows": [{"name": r["name"], "edge": H.num(r["edge"]), "won": r["win"] == "True",
                      "made": r.get("made") == "True"} for r in cmp_]}


def audit_night(snap, ledger, day, D=None, lines=None):
    """The audit of one finished day, or None when there is nothing to audit (no plan logged, no games for either
    team, or the day's stats are not in yet)."""
    lines = H.daily_lines(snap) if lines is None else lines
    if day not in lines:
        return None
    D = D or MU.Data(snap)
    n = Night(snap, ledger, day, D, lines)
    if n.sp is None or not n.opp or not n.lines:
        return None
    kind, starts, ctx = n.plan()
    if not ctx:
        return None
    odds = Odds(ctx)
    name = {r["player_id"]: r["name"] for r in n.rows + n.rows_next}
    name.update({r["player_id"]: r["name"] for r in n.dec})
    ids = [r["player_id"] for r in starts]
    act = {p: {k: n.lines[p].get(k, 0.0) for k in KEYS} for p in ids if p in n.lines}

    # what ESPN counted
    me, off, opp_off = D.my_tid, RV.official_day(D, snap, day), RV.official_day(D, snap, day, n.opp)
    saved, later = n.team_rows(me), n.team_rows(me, True)
    slot = {r["player_id"]: r["slot"] for r in saved}
    active = {p for p, s in slot.items() if s not in OFF}
    mine = None
    if off and not RV.board_unfinished(off, n.lines, saved, later):
        pool = {r["player_id"] for r in RV.night_rows(snap, ledger, day, me) if r["slot"] != "IR"} | set(ids)
        mine = RV.counted({p: n.lines[p] for p in pool if p in n.lines}, off, active)
    ok_opp = opp_off and not RV.board_unfinished(opp_off, n.lines, n.team_rows(n.opp), n.team_rows(n.opp, True))
    verified = mine is not None and bool(ok_opp)
    if mine is None:
        mine = {p for p in active if p in n.lines}
    if not starts and not mine and not (opp_off and any(opp_off.values())):
        return None

    # the steps, in order
    exp_line = {p: n.line(p) for p in ids}
    tag = {r["player_id"]: (r.get("note") or "").upper() for r in starts}
    av = {p: n.avail(p, tag[p]) for p in ids}
    d_av, d_min, d_out = zero(), zero(), zero()
    share, mins = {}, {}
    for p in ids:
        d_av = plus(d_av, exp_line[p], (1.0 if p in act else 0.0) - av[p])
        if p in act:
            s = n.season.get(p) or {}
            gp, usual = H.num(s.get("GP")), 0.0
            if gp >= 3:
                usual = H.num(s.get("MIN")) / gp
            f = n.lines[p].get("MIN", 0.0) / usual if usual else 1.0
            mins[p] = (n.lines[p].get("MIN", 0.0), usual)
            d_min = plus(d_min, exp_line[p], f - 1.0)
            d_out = plus(plus(d_out, act[p]), exp_line[p], -f)
            share[p] = odds.exp(plus(act[p], exp_line[p], -1.0)) - odds.base
    ideal, real = total(act.values()), total(n.lines[p] for p in mine)
    d_ex = plus(real, ideal, -1.0)
    d_op = plus(opp_off, n.opponent_expected(), -1.0) if ok_opp else zero()
    e, cum, val = odds.base, zero(), {}
    for key, d in (("availability", d_av), ("minutes", d_min), ("output", d_out), ("execution", d_ex)):
        cum = plus(cum, d)
        val[key] = odds.exp(cum) - e
        e += val[key]
    val["opponent"] = odds.exp(cum, d_op) - e
    val["performance"] = val["minutes"] + val["output"]
    tot = sum(val[k] for k in STEPS)

    # words
    dnp = [p for p in ids if p not in act]
    missed = [p for p in ids if p in act and p not in mine]
    extra = [p for p in mine if p not in ids]
    text = {}
    if dnp:
        tagged = [p for p in dnp if tag[p]]
        late = [p for p in dnp if p not in tagged]
        bits = ([f"{names(name[p] for p in late)} did not play (healthy in the brief)"] if late else []) + \
               ([f"{names(name[p] for p in tagged)} did not play (the brief had an injury tag on {'them' if len(tagged) > 1 else 'him'})"] if tagged else [])
        text["availability"] = "; ".join(bits) + "."
    elif ids:
        text["availability"] = f"All {len(ids)} planned starters played." if len(ids) > 1 else "Your one starter played."
    else:
        text["availability"] = "You had no one playing."
    if share:
        rank = sorted(share, key=share.get)
        up = [p for p in reversed(rank) if share[p] > 0.03][:2]
        down = [p for p in rank if share[p] < -0.03][:2]
        gap = lambda p: f"{name[p]} ({stat_gap(odds, act[p], exp_line[p], share[p])})"  # noqa: E731
        bits = ([f"Best: {names(gap(p) for p in up)}"] if up else []) + \
               ([f"worst: {names(gap(p) for p in down)}"] if down else [])
        t = "; ".join(bits) or "Close to projection"
        t = t[0].upper() + t[1:] + "."
        if abs(val["minutes"]) >= 0.1 and abs(val["minutes"]) > abs(val["output"]):
            t += f" Mostly {'fewer' if val['minutes'] < 0 else 'more'} minutes than usual."
        text["performance"] = t
    else:
        text["performance"] = "No one to judge."
    ex = []
    for p in missed:
        s, riv = n.slot(p), n.rival(p)
        ex.append({"name": name[p], "why": "on your ESPN bench" if s == "BE" else "still in an IR slot" if s == "IR" else
                   f"on Team {riv}" if riv else "not added" if s is None else "taken out of your lineup",
                   "pts": round(act[p]["PTS"])})
    text["execution"] = ("; ".join(f"{x['name']} {'was ' if x['why'] != 'not added' else ''}{x['why']} ({x['pts']} PTS)"
                                   .replace("not added", "was not added") for x in ex[:4])
                         + (f"; {len(ex) - 4} more" if len(ex) > 4 else "") + ".") if ex else \
        ("ESPN counted everyone the brief started." if ids else "Nothing to set.")
    if extra:
        text["execution"] += " Also counted: " + names(f"{name.get(p, p)} ({n.lines[p]['PTS']:.0f} PTS)" for p in extra) + "."
    if ok_opp:
        text["opponent"] = f"They scored {opp_off['PTS']:.0f} PTS, {abs(d_op['PTS']):.0f} " \
                           f"{'more' if d_op['PTS'] > 0 else 'fewer'} than expected."
    else:
        text["opponent"] = "ESPN's totals for them are not final."

    # mistakes: only what was knowable before the tips. A bad night from a sound plan is luck, not a mistake.
    mistakes = []
    bench = [p for p in missed if n.slot(p) in ("BE", "IR")]
    if bench and verified:
        lost = zero()
        for p in bench:
            lost = plus(lost, exp_line[p], av[p])
        for p in sorted(extra, key=lambda q: -n.line(q)["PTS"])[:len(bench)]:
            lost = plus(lost, n.line(p), -1.0)
        cost = odds.base - odds.exp({k: -v for k, v in lost.items()})
        if cost >= MISTAKE_MIN:
            mistakes.append({"cause": "lineup not set", "expected_cost": round(cost, 2), "cost": round(-val["execution"], 2),
                             "names": [name[p] for p in bench],
                             "text": f"Lineup not set: {names(name[p] for p in bench)} sat on your bench and played."})
    nxt = next_forecast(n)
    r = lambda x: None if x is None else round(x, 3)  # noqa: E731
    out = {"date": day, "matchup_period": int(n.mp), "opponent_team_id": str(n.opp),
           "status": "verified" if verified else "provisional", "plan": kind, "starters": len(ids),
           "forecast": r(odds.base), "total": r(tot), "next_forecast": r(nxt),
           "unexplained": r(None if nxt is None else nxt - odds.base - tot),
           "steps": [{"key": k, "label": LABEL[k], "value": r(val[k]), "text": text[k]} for k in STEPS],
           "sitouts": [{"tag": tag[p] or "healthy", "expected": r(1.0 - av[p]), "sat": p not in act} for p in ids],
           "minutes": r(val["minutes"]), "output": r(val["output"]), "not_counted": ex,
           "adds": add_grades(ledger, day), "mistakes": mistakes,
           "note": None if verified else ("ESPN's scoring for the night is not final yet." if not ok_opp or not off
                                          or RV.board_unfinished(off, n.lines, saved, later) else
                                          "ESPN's totals do not match your saved lineup, so the lineup step is a guess.")}
    out["headline"] = headline(out)
    return out


def headline(a):
    v = {s["key"]: s["value"] for s in a["steps"]}
    big = max(STEPS, key=lambda k: abs(v[k]))
    t = f"{dow(a['date'])}: {sgn(a['total'])} categories"
    bad = max(a["mistakes"], key=lambda m: m["cost"], default=None)
    if bad and bad["cost"] >= 0.3 * abs(a["total"]):
        return f"{t}. {bad['text']}"
    end = f"One small mistake: {bad['text'][0].lower()}{bad['text'][1:]}" if bad else "No mistakes."
    if abs(a["total"]) < 0.25:
        return f"{t}. Close to expected. {end}"
    why = {"availability": "who sat out" if v[big] < 0 else "everyone playing",
           "performance": "a cold night" if v[big] < 0 else "a hot night",
           "execution": "adds that were not made" if v[big] < 0 else "extra players you started", "opponent": "a big night for your opponent" if v[big] < 0
           else "a quiet night for your opponent"}[big]
    return f"{t}, mostly {why}. {end}"


# ------------------------------------------------------------------ dropped players
def drops(snap, ledger, D, lines, since, through):
    """Players who left Mike's roster since `since` and what they did over the next DROP_DAYS: games, value per game
    against a free agent's, and whether another team picked them up. Players sent away in a trade are left out."""
    hist = Path(snap) / "history" / "lineups"
    meta = _load(Path(snap) / "valuation_meta.json") or {}
    params, repl = meta.get("params") or {}, meta.get("replacement_value") or 0.0
    files = {fp.stem: fp for fp in hist.glob("*.csv")}
    days = [d for d in sorted(files) if since <= d <= through]
    owner = {d: {r["player_id"]: (r["team_id"], r["name"]) for r in H.rows(files[d])} for d in days}
    out = []
    for a, b in zip(days, days[1:]):
        for pid, (tid, nm) in owner[a].items():
            now = owner[b].get(pid)
            if tid != D.my_tid or (now and now[0] == D.my_tid):
                continue
            end = (date.fromisoformat(b) + timedelta(days=DROP_DAYS)).isoformat()
            if end > max(lines, default=""):
                continue            # his week is not over
            span = [d for d in days if b <= d < end]
            if any(owner[d].get(pid, ("",))[0] == D.my_tid for d in span):
                continue            # back with Mike within the week
            rival = next((owner[d][pid][0] for d in span if pid in owner[d]), None)
            got = [lines[d][pid] for d in lines if b <= d < end and pid in lines[d]]
            v = _value(got, params)
            out.append({"date": b, "name": nm, "player_id": pid, "games": len(got), "value": None if v is None else round(v, 2),
                        "above_free_agent": None if v is None else round(v - repl, 2), "taken_by": rival})
    return out


def _value(got, params):
    if not got:
        return None
    t = {k: sum(x.get(k, 0.0) for x in got) for k in KEYS + ["TO"]}
    v = 0.0
    for c, p in params.items():
        if p["kind"] == "ratio":
            m, a = MU.RATIO[c]
            x = (t[m] - p["rate"] * t[a]) / len(got)
        else:
            x = t.get(c, 0.0) / len(got)
        z = (x - p["mu"]) / (p["sd"] or 1)
        v += -z if p.get("reverse") else z
    return v


# ------------------------------------------------------------------ roll-ups
def rollup(nights):
    """Step totals over verified nights only."""
    ok = [a for a in nights if a["status"] == "verified"]
    val = lambda a, k: next(s["value"] for s in a["steps"] if s["key"] == k)  # noqa: E731
    g = [a["adds"] for a in ok if a.get("adds")]
    return {"nights": len(nights), "verified": len(ok), "total": round(sum(a["total"] for a in ok), 2),
            "steps": {k: round(sum(val(a, k) for a in ok), 2) for k in STEPS},
            "typical": {k: round(sum(abs(val(a, k)) for a in ok) / len(ok), 2) if ok else None for k in STEPS},
            "adds": sum(x["compared"] for x in g), "adds_won": sum(x["won"] for x in g),
            "mistakes": [{"date": a["date"], "cause": m["cause"], "cost": m["cost"], "names": m["names"]}
                         for a in ok for m in a["mistakes"]]}


def sitouts(nights):
    """Planned starters by the injury tag the brief saw: how many sat, against how many the forecast expected."""
    out = {}
    for a in nights:
        for x in a.get("sitouts") or []:
            t = out.setdefault(x["tag"], {"starts": 0, "expected": 0.0, "sat": 0})
            t["starts"] += 1
            t["expected"] = round(t["expected"] + x["expected"], 3)
            t["sat"] += int(x["sat"])
    return out


def summarize(nights, dropped, through):
    since = (date.fromisoformat(through) - timedelta(days=MISTAKE_DAYS - 1)).isoformat()
    weeks = {}
    for a in nights:
        weeks.setdefault(a["matchup_period"], []).append(a)
    recent = {}
    for a in nights:
        for m in a["mistakes"]:
            if a["status"] == "verified" and a["date"] >= since:
                recent.setdefault(m["cause"], []).append(a["date"])
    judged = [d for d in dropped if d["above_free_agent"] is not None]
    return {"through": through, "season": rollup(nights),
            "weeks": [dict(rollup(v), matchup_period=k) for k, v in sorted(weeks.items())],
            "repeats": [{"cause": c, "dates": ds} for c, ds in recent.items() if len(ds) >= 2],
            "sitouts": sitouts(nights),
            "drops": {"since": dropped[0]["date"] if dropped else None, "n": len(dropped),
                      "taken": sum(1 for d in dropped if d["taken_by"]),
                      "better_than_free_agent": sum(1 for d in judged if d["above_free_agent"] > 0),
                      "costliest": sorted((d for d in judged if d["taken_by"]), key=lambda d: -d["above_free_agent"])[:5]}}


def run(snap, ledger, first=None):
    """Audit every finished day that has no audit yet, and redo the last RETRY_DAYS (a late ESPN correction, a
    provisional night, the next morning's forecast). Returns the summary."""
    snap, ledger = Path(snap), Path(ledger)
    out = ledger / "audit"
    out.mkdir(parents=True, exist_ok=True)
    lines = H.daily_lines(snap)
    days = [d for d in sorted(lines) if d >= FIRST_DAY and lines[d]]
    D = MU.Data(snap)
    redo = {d for d in days if d >= first} if first else set(days[-RETRY_DAYS:])
    for d in days:
        fp = out / f"{d}.json"
        if fp.exists() and d not in redo:
            continue
        a = audit_night(snap, ledger, d, D, lines)
        if a:
            fp.write_text(json.dumps(a, indent=1))
        elif fp.exists():
            fp.unlink()
    nights = [a for a in (_load(fp) for fp in sorted(out.glob("20*.json"))) if a]
    if not nights:
        return None
    from . import moves as MV
    since = MV.load_strategy().get("since") or FIRST_DAY
    s = summarize(nights, drops(snap, ledger, D, lines, since, max(lines)), nights[-1]["date"])
    for a in nights:      # the night's own week so far, for the card
        a["week"] = rollup([b for b in nights if b["matchup_period"] == a["matchup_period"] and b["date"] <= a["date"]])
        a["repeats"] = s["repeats"] if a is nights[-1] else []
        if a["date"] in redo or not (out / f"{a['date']}.json").exists():
            (out / f"{a['date']}.json").write_text(json.dumps(a, indent=1))
    (out / "summary.json").write_text(json.dumps(s, indent=1))
    with (out / "nights.csv").open("w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=NIGHT_FIELDS, extrasaction="ignore")
        w.writeheader()
        for a in nights:
            g = a.get("adds") or {}
            w.writerow({**a, **{s_["key"]: s_["value"] for s_ in a["steps"]}, "adds": g.get("compared", ""),
                        "adds_won": g.get("won", ""), "adds_made": g.get("made", ""),
                        "mistakes": "; ".join(m["cause"] for m in a["mistakes"])})
    return s


def for_brief(ledger, day):
    """The audit the brief for `day` shows: the latest night with games, at most RETRY_DAYS back, or None."""
    for i in range(1, RETRY_DAYS + 1):
        a = _load(Path(ledger) / "audit" / f"{(date.fromisoformat(day) - timedelta(days=i)).isoformat()}.json")
        if a:
            return {k: v for k, v in a.items() if k != "sitouts"}
    return None


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("snap")
    ap.add_argument("--ledger", default=str(ROOT / "ledger"))
    ap.add_argument("--from", dest="first", help="redo every night from this date (after a change to this file)")
    a = ap.parse_args(argv)
    s = run(a.snap, a.ledger, a.first)
    print(json.dumps(s and {k: s[k] for k in ("through", "season", "repeats")}, indent=1))


if __name__ == "__main__":
    sys.exit(main())
