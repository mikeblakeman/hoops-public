"""Season overview: standings, category history, volume, player contributions and a season simulation.

build(snap) returns one JSON-able dict (published by tools/prebuild.py as prebuilt/season.json and read by the
Season Overview page). It reads only snapshot files, relay/strategy.json, the Strategy lab summary and the
existing engine. No network and no wall clock: "today" is the date of the data run.
Spec: claude/engine/season-overview-spec.md. Teams appear by id only.

History numbers (record, all-play, luck, category ranks) come from ESPN's final weekly totals
(history/final). Player-games and player contributions are rebuilt from the saved daily lineups and season
totals, and checked against those finals (`validation`).

Projection: a seeded Monte Carlo. The week in progress starts from the live score and the engine's category
odds for the rest of it. Later weeks use each roster's engine means (the trade search's machinery), with the
weekly spread measured on the finished weeks. If the engine path fails, finished weeks are resampled instead
and `model` says so.
"""
import json
import math
import random
from datetime import date, timedelta
from pathlib import Path

from . import history as H
from . import matchup as MU
from . import moves as MV
from . import weekplan as WP

CATS = ["PTS", "FGM", "FTM", "3PM", "REB", "AST", "STL", "BLK", "DD", "FG%", "FT%", "3PT%"]
PCT = {"FG%": ("FGM", "FGA"), "FT%": ("FTM", "FTA"), "3PT%": ("3PM", "3PA")}
COUNT = [c for c in CATS if c not in PCT]
SID = {c: str(MU.STAT_ID[c]) for c in CATS + ["FGA", "FTA", "3PA"]}
# The counting stats compared in the validation (every one ESPN's finals carry).
VALID_STATS = ["PTS", "REB", "AST", "STL", "BLK", "3PM", "3PA", "FGM", "FGA", "FTM", "FTA", "DD"]
VALID_PTS_LIMIT = 0.05
# Mike's category groups, copied from claude/strategy/season-strategy.md (team identity table, Nov 2026).
# The data job cannot read project docs: update this when that table changes.
GROUPS = {"PTS": "Locked", "FGM": "Locked", "FTM": "Locked", "BLK": "Locked", "FG%": "Locked",
          "AST": "Usually win", "3PT%": "Usually win",
          "3PM": "Coin flip", "DD": "Coin flip", "FT%": "Coin flip",
          "STL": "Weak", "REB": "Weak"}
GROUPS_AS_OF = "2026-11-17"
SWING_GROUPS = ("Coin flip", "Weak")
OFF_SLOTS = ("BE", "IR")
DAILY_ADD_DAYS = 7          # a player added and held fewer days than this counts as a "Daily add"
SEED = 2027
SEASON_SIMS = 20000
FIXTURE_SAMPLES = 4000      # simulated results per scheduled matchup (and per possible playoff pairing)
JITTER = 0.25               # smoothing added to the resampled weekly spread, as a share of its standard deviation
PLAYOFF_TEAMS = 6
MIN_WEEKS = 2               # finished weeks needed before there is anything to show
MIN_LIVE_WEEKS = 3          # fewer weeks since a strategy switch: "too early to call"
CHIP_TOUGH, CHIP_EVEN = 7.0, 4.5   # opponent all-play over the last 3 weeks (canvas cut-offs)
RIVALS = 4
ASSUMPTIONS = [
    "Fixed bracket, no reseeding: 3 v 6 and 4 v 5, then 1 v the 4/5 winner and 2 v the 3/6 winner.",
    "A tied playoff round: the higher seed advances.",
    "Standings count ties as half. Seeding ties break on head-to-head record, then category wins.",
]


def _r(x, n=3):
    return None if x is None else round(x, n)


def _mean(xs):
    xs = [x for x in xs if x is not None]
    return sum(xs) / len(xs) if xs else None


def _median(xs):
    s = sorted(x for x in xs if x is not None)
    if not s:
        return None
    m = len(s) // 2
    return s[m] if len(s) % 2 else (s[m - 1] + s[m]) / 2


def team_name(tid, me):
    """Anonymized name: the scheduled task's restore step puts the real one back."""
    return "My team" if str(tid) == str(me) else f"Team {tid}"


class NotReady(ValueError):
    """Too early in the season (or the snapshot) for an overview. Not an error."""


# ------------------------------------------------------------------ results and categories
def week_values(final_team):
    """{category: value} from one team's ESPN final totals ({stat id: score})."""
    return {c: final_team.get(SID[c]) for c in CATS}


def compare(a, b):
    """(wins, losses, ties) of week values `a` against `b` over the 12 categories (more is better in all)."""
    w = l = t = 0
    for c in CATS:
        x, y = a.get(c), b.get(c)
        x, y = (0.0 if x is None else x), (0.0 if y is None else y)
        if abs(x - y) < 1e-9:
            t += 1
        elif x > y:
            w += 1
        else:
            l += 1
    return w, l, t


def all_play(week):
    """{team: categories won against each other team that week, ties half, averaged}. week: {team: values}."""
    out = {}
    for t, v in week.items():
        res = [compare(v, o) for u, o in week.items() if u != t]
        out[t] = sum(w + 0.5 * ti for w, _l, ti in res) / len(res) if res else 0.0
    return out


def category_ranks(week):
    """{team: {category: rank}}, 1 = most. Equal values share the better rank."""
    out = {t: {} for t in week}
    for c in CATS:
        vals = {t: (v.get(c) or 0.0) for t, v in week.items()}
        for t, x in vals.items():
            out[t][c] = 1 + sum(1 for y in vals.values() if y > x + 1e-9)
    return out


def win_pct(w, l, t):
    n = w + l + t
    return (w + 0.5 * t) / n if n else 0.0


def order_teams(records, h2h, rng=None):
    """Team ids from seed 1 down. records: {team: (w, l, t)}; h2h: {(a, b): [w, l, t] of a against b}.
    Win percentage (ties half), then head-to-head record among the tied teams, then category wins, then a
    coin flip (`rng`) or the team id."""
    pct = {t: win_pct(*records[t]) for t in records}
    groups = {}
    for t in records:
        groups.setdefault(round(pct[t], 9), []).append(t)
    out = []
    for key in sorted(groups, reverse=True):
        tied = groups[key]
        if len(tied) == 1:
            out += tied
            continue

        def tiebreak(t):
            w = l = ti = 0
            for u in tied:
                if u != t:
                    r = h2h.get((t, u))
                    if r:
                        w, l, ti = w + r[0], l + r[1], ti + r[2]
            h = win_pct(w, l, ti) if w + l + ti else 0.5
            return (h, records[t][0], rng.random() if rng else -int(t) if str(t).isdigit() else 0)
        out += sorted(tied, key=tiebreak, reverse=True)
    return out


def add_h2h(h2h, a, b, w, l, t):
    for key, r in (((a, b), (w, l, t)), ((b, a), (l, w, t))):
        cur = h2h.setdefault(key, [0, 0, 0])
        for i in range(3):
            cur[i] += r[i]


# ------------------------------------------------------------------ bracket
def play_bracket(seeds, result):
    """The fixed bracket. seeds: team ids from seed 1; result(round, a, b) -> (a's category wins, b's), where
    `a` is the higher seed. A tie goes to the higher seed. Returns {rounds: {1: [(a, b, winner)], ...},
    champion, finalists}. No reseeding: seed 1 waits for the 4/5 winner and seed 2 for the 3/6 winner."""
    rank = {t: i for i, t in enumerate(seeds)}
    rounds = {1: [], 2: [], 3: []}

    def play(r, a, b):
        if rank[b] < rank[a]:
            a, b = b, a
        wa, wb = result(r, a, b)
        win = a if wa >= wb else b
        rounds[r].append((a, b, win))
        return win
    w36 = play(1, seeds[2], seeds[5])
    w45 = play(1, seeds[3], seeds[4])
    s1 = play(2, seeds[0], w45)
    s2 = play(2, seeds[1], w36)
    champ = play(3, s1, s2)
    return {"rounds": rounds, "champion": champ, "finalists": [s1, s2]}


# ------------------------------------------------------------------ player-days (volume and contributions)
def lineup_history(snap):
    """{day: rows} of every saved lineup file."""
    return {fp.stem: H.rows(fp) for fp in sorted((Path(snap) / "history" / "lineups").glob("*.csv"))}


def player_days(lineups, lines, days):
    """One row per active-slot player-game on `days`: the player held an active slot (not BE or IR) in that day's
    saved lineup and his games played went up. {day, team, player, name, line}."""
    out = []
    for d in days:
        day = lines.get(d) or {}
        for r in lineups.get(d) or []:
            if r.get("slot") in OFF_SLOTS:
                continue
            ln = day.get(r["player_id"])
            if ln:
                out.append({"day": d, "team": r["team_id"], "player": r["player_id"], "name": r.get("name", ""),
                            "line": ln})
    return out


def daily_adds(lineups, tid):
    """{(day, player)} for days a player of team `tid` was a short-term pickup: acquired by an add and on the
    saved roster fewer than DAILY_ADD_DAYS days in a row (a stint still running counts its days so far)."""
    days = sorted(lineups)
    open_, out = {}, set()

    def close(pid):
        stint = open_.pop(pid)
        if stint["add"] and len(stint["days"]) < DAILY_ADD_DAYS:
            out.update((d, pid) for d in stint["days"])
    for d in days:
        here = {r["player_id"]: r for r in lineups[d] if r["team_id"] == str(tid)}
        for pid in [p for p in open_ if p not in here]:
            close(pid)
        for pid, r in here.items():
            s = open_.setdefault(pid, {"days": [], "add": r.get("acquisition_type") == "ADD"})
            s["days"].append(d)
    for pid in list(open_):
        close(pid)
    return out


def adds_by_week(lineups, tid, weeks):
    """{week: players newly on team `tid`'s saved roster by an add}. A player added and dropped between two data
    runs is never seen, so this can run under ESPN's own count."""
    days = sorted(lineups)
    prev, out = None, {w: 0 for w in weeks}
    for d in days:
        here = {r["player_id"]: r.get("acquisition_type") for r in lineups[d] if r["team_id"] == str(tid)}
        if prev is not None:
            wk = next((w for w, ds in weeks.items() if d in ds), None)
            if wk is not None:
                out[wk] += sum(1 for p, kind in here.items() if p not in prev and kind == "ADD")
        prev = here
    return out


def rebuild_week(pdays, tid):
    """Component totals for one team from its player-days."""
    tot = {k: 0.0 for k in VALID_STATS}
    for r in pdays:
        if r["team"] == tid:
            for k in VALID_STATS:
                tot[k] += r["line"].get(k, 0.0)
    return tot


def validate(pdays_by_week, finals):
    """Rebuilt weekly counting stats against ESPN's finals. A team-week whose points are off by more than 5% is
    flagged."""
    rows, exact, n_stats, got, want = [], 0, 0, 0.0, 0.0
    for wk in sorted(pdays_by_week):
        for tid in sorted(finals[wk]):
            mine, fin = rebuild_week(pdays_by_week[wk], tid), finals[wk][tid]
            for k in VALID_STATS:
                target = fin.get(str(MU.STAT_ID[k]))
                if target is None:
                    continue
                n_stats += 1
                exact += 1 if abs(mine[k] - target) < 0.5 else 0
            pts = fin.get(SID["PTS"]) or 0.0
            err = (mine["PTS"] - pts) / pts if pts else 0.0
            got += mine["PTS"]
            want += pts
            rows.append({"week": wk, "team_id": tid, "pts_rebuilt": _r(mine["PTS"], 0), "pts_final": _r(pts, 0),
                         "pts_error": _r(err), "flagged": abs(err) > VALID_PTS_LIMIT})
    flagged = [x for x in rows if x["flagged"]]
    return {"team_weeks": len(rows), "within_5pct": len(rows) - len(flagged),
            "match_rate": _r((len(rows) - len(flagged)) / len(rows)) if rows else None,
            "stats_compared": n_stats, "stats_exact": exact,
            "stat_exact_rate": _r(exact / n_stats) if n_stats else None,
            "points_captured": _r(got / want) if want else None,
            "flagged": flagged, "teams": rows}


def contributions(pdays, tid, adds, top=5):
    """Per category, who produced team `tid`'s totals. Counting stats: share of the total. FG%, FT% and 3PT%:
    impact = makes minus (team percentage x attempts). Daily adds are grouped."""
    people, tot = {}, {k: 0.0 for k in VALID_STATS}
    for r in pdays:
        if r["team"] != tid:
            continue
        key = "adds" if (r["day"], r["player"]) in adds else r["player"]
        p = people.setdefault(key, {"name": "Daily adds" if key == "adds" else r["name"], "games": 0,
                                    "line": {k: 0.0 for k in VALID_STATS}})
        p["games"] += 1
        for k in VALID_STATS:
            p["line"][k] += r["line"].get(k, 0.0)
            tot[k] += r["line"].get(k, 0.0)
    out = {}
    for c in CATS:
        if c in PCT:
            m, a = PCT[c]
            pct = tot[m] / tot[a] if tot[a] else 0.0
            rows = [{"name": p["name"], "games": p["games"], "impact": _r(p["line"][m] - pct * p["line"][a], 1),
                     "adds": k == "adds"} for k, p in people.items() if p["line"][a]]
            rows.sort(key=lambda x: -x["impact"])
            ends = rows if len(rows) <= 6 else rows[:3] + rows[-3:]
            adds_row = next((x for x in rows if x["adds"]), None)
            if adds_row and adds_row not in ends:
                ends = ends + [adds_row]
            out[c] = {"kind": "impact", "team_pct": _r(pct), "rows": ends}
        else:
            ranked = sorted(((k, p) for k, p in people.items() if k != "adds" and p["line"][c] > 0),
                            key=lambda kp: -kp[1]["line"][c])
            share = lambda v: _r(v / tot[c]) if tot[c] else 0.0  # noqa: E731
            rows = [{"name": p["name"], "total": _r(p["line"][c], 0), "share": share(p["line"][c]), "adds": False}
                    for _k, p in ranked[:top]]
            if people.get("adds") and people["adds"]["line"][c] > 0:
                v = people["adds"]["line"][c]
                rows.append({"name": "Daily adds", "total": _r(v, 0), "share": share(v), "adds": True})
            rest = sum(p["line"][c] for _k, p in ranked[top:])
            if rest > 0:
                rows.append({"name": "Everyone else", "total": _r(rest, 0), "share": share(rest), "adds": False,
                             "rest": True})
            out[c] = {"kind": "share", "total": _r(tot[c], 0), "rows": rows}
    return out


# ------------------------------------------------------------------ projection inputs
def spread(finals):
    """Weekly spread measured on the finished weeks: one residual vector per team-week, so categories that move
    together stay together. The league-wide swing of each week (short weeks, light schedules) is taken out first.
    Counting stats scale with the square root of the mean; percentages are plain differences."""
    weeks = sorted(finals)
    teams = sorted({t for w in weeks for t in finals[w]})
    adj = {}
    for c in CATS:
        grand = _mean([finals[w][t].get(SID[c]) for w in weeks for t in finals[w]]) or 0.0
        for w in weeks:
            lw = _mean([finals[w][t].get(SID[c]) for t in finals[w]]) or 0.0
            for t in finals[w]:
                v = finals[w][t].get(SID[c]) or 0.0
                adj[(w, t, c)] = (v - lw + grand) if c in PCT else (v * grand / lw if lw else 0.0)
    res = []
    for t in teams:
        mine = [w for w in weeks if t in finals[w]]
        n = len(mine)
        if n < 2:
            continue
        fix = math.sqrt(n / (n - 1))
        means = {c: _mean([adj[(w, t, c)] for w in mine]) for c in CATS}
        for w in mine:
            e = {}
            for c in CATS:
                d = adj[(w, t, c)] - means[c]
                e[c] = d * fix if c in PCT else (d / math.sqrt(means[c]) * fix if means[c] > 0 else 0.0)
            res.append(e)
    sd = {c: math.sqrt(_mean([e[c] ** 2 for e in res]) or 0.0) for c in CATS}
    return {"residuals": res, "sd": sd}


def draw_week(mean, spr, ref_att, rng):
    """One simulated week of category values around a team's mean."""
    e = rng.choice(spr["residuals"])
    norm = math.sqrt(1 + JITTER ** 2)
    out = {}
    for c in CATS:
        x = (e[c] + rng.gauss(0, JITTER * spr["sd"][c])) / norm
        if c in PCT:
            att = mean.get(PCT[c][1]) or 0.0
            scale = math.sqrt(ref_att[c] / att) if att and ref_att.get(c) else 1.0
            out[c] = mean[c] + x * scale
        else:
            out[c] = max(0.0, float(round(mean[c] + x * math.sqrt(max(mean[c], 0.0)))))
    return out


def _as_values(comp):
    out = {c: comp.get(c, 0.0) for c in COUNT}
    for c, (m, a) in PCT.items():
        out[c] = comp[m] / comp[a] if comp.get(a) else 0.0
        out[a] = comp.get(a, 0.0)
    return out


def period_sps(D, row):
    return [sp for sp in range(int(row["first_sp"]), int(row["last_sp"]) + 1) if sp in D.sp_dates]


def engine_means(D, X, teams, periods):
    """{(team, week): mean category values} for later weeks, the way the trade search scores a season: held
    players' lines x games x availability and play rates, IR players back on their return dates, every other team
    streaming at its measured share, and Mike's unprotected spots as daily fills under a fill strategy."""
    if not periods:
        return {}, {"fill": False, "shares": {}}
    until = periods[-1][1].get("end") or ""
    cap = WP.active_cap(D)
    rosters = {t: WP.post_return(WP.team_players(D, X, t), until, cap, X.keepers)[0] for t in teams}
    me = str(D.my_tid)
    fill = MV.load_strategy()["active"] in MV.FILL_STRATEGIES
    first = period_sps(D, periods[0][1])
    streams = {t: MU.streaming(D, t, first) for t in teams if t != me}
    gen = lambda p, d: p["value"]  # noqa: E731
    game_sps = {sp for sp, _t in D.games}
    held, fills = rosters[me], []
    if fill:
        held, k = WP.fill_split(D, rosters[me], X.keepers, cap)
        fas = [p for pid, v in D.vals.items() if v.get("status") in MU.FREE
               for p in [WP.mk(D, X, pid)] if p and not p["inj"]]
        one = WP.stream_player(fas, k)
        fills = [dict(one, id=f"fill{i}") for i in range(k)] if one else []
    out = {}
    for wk, row in periods:
        sps = period_sps(D, row)
        for t in teams:
            if fill and t == me:
                mean, var = WP.blank()
                for sp in sps:
                    d = D.sp_dates[sp]
                    avail = WP.day_players(D, held, sp) + (fills if sp in game_sps else [])
                    st, _, _ = MU.assign(avail, D.slots, lambda p: gen(p, d))
                    WP.add_day(mean, var, st, d)
            else:
                mean, var, _g = WP.simulate_days(D, lambda sp: rosters[t], sps, gen, stream=streams.get(t))
            if not mean["FGA"]:
                raise ValueError(f"no projected games for team {t} in week {wk}")
            out[(t, wk)] = _as_values(mean)
    return out, {"fill": fill, "shares": {t: round(v[1], 2) if v else 0.0 for t, v in streams.items()}}


def live_odds(D, a, b, sps, mp, brief):
    """{category: chance team a wins it} for a matchup of the week in progress: the engine's odds on the live
    score plus the rest of the week. Mike's own matchup uses the data run's brief_data.json categories."""
    me = str(D.my_tid)
    if me in (a, b) and brief and brief.get("matchup_period") == mp:
        p = {x["cat"]: x["p"] for x in brief.get("categories") or []}
        if all(c in p for c in CATS):
            return p if a == me else {c: 1 - v for c, v in p.items()}
    if a != me and b == me:
        return {c: 1 - v for c, v in live_odds(D, b, a, sps, mp, brief).items()}
    sim = {}
    for t in (a, b):
        if t == me:
            sim[t] = MU.simulate(D, MU.team_players(D, t), sps, lambda p: p["value"], own=MU.self_fill(D, sps))
        else:
            sim[t] = MU.simulate(D, MU.team_players(D, t), sps, lambda p: p["value"], stream=MU.streaming(D, t, sps))
    O = MU.odds(D.cats, MU.current_totals(D, a), MU.current_totals(D, b),
                sim[a][0], sim[a][1], sim[b][0], sim[b][1])
    return {c: O[c]["p"] for c in CATS}


def sample_odds(p, rng):
    """One result (a wins, b wins) from per-category odds. Exactly 0.5 with nothing left to play is a tie."""
    w = l = 0
    for c in CATS:
        x = p[c]
        if x == 0.5:
            continue
        if rng.random() < x:
            w += 1
        else:
            l += 1
    return w, l


# ------------------------------------------------------------------ simulation
def simulate_season(teams, records, h2h, fixtures, playoff_results, me, sims=SEASON_SIMS, seed=SEED):
    """teams: ids. records: {team: (w, l, t)} banked. h2h: banked head-to-head. fixtures: [(week, a, b, results)]
    with results a list of (a wins, b wins) samples; weeks in order. playoff_results(round, a, b, rng) -> one
    (a wins, b wins). Returns the projection numbers for every team and Mike's playoff path."""
    rng = random.Random(seed)
    n = len(teams)
    seed_n = {t: [0] * n for t in teams}
    finals = {t: 0 for t in teams}
    titles = {t: 0 for t in teams}
    fin_rec = {t: [0.0, 0.0, 0.0] for t in teams}
    weeks = sorted({f[0] for f in fixtures})
    cum = {t: {w: 0.0 for w in weeks} for t in teams}
    vs_me = {}          # week -> Mike's summed categories (ties half)
    path = {r: {"played": 0, "won": 0, "opp": {}} for r in (1, 2, 3)}
    bye = out = 0
    by_week = [(w, [f for f in fixtures if f[0] == w]) for w in weeks]
    for _ in range(sims):
        rec = {t: list(records[t]) for t in teams}
        hh = {k: list(v) for k, v in h2h.items()}
        for w, games in by_week:
            for _w, a, b, results in games:
                wa, wb = results[int(rng.random() * len(results))]
                ti = len(CATS) - wa - wb
                rec[a][0] += wa
                rec[a][1] += wb
                rec[a][2] += ti
                rec[b][0] += wb
                rec[b][1] += wa
                rec[b][2] += ti
                add_h2h(hh, a, b, wa, wb, ti)
                if me in (a, b):
                    vs_me[w] = vs_me.get(w, 0.0) + (wa if a == me else wb) + 0.5 * ti
            for t in teams:
                cum[t][w] += rec[t][0]
        order = order_teams(rec, hh, rng)
        for i, t in enumerate(order):
            seed_n[t][i] += 1
        for t in teams:
            for i in range(3):
                fin_rec[t][i] += rec[t][i]
        if len(order) < PLAYOFF_TEAMS or playoff_results is None:
            continue
        br = play_bracket(order, lambda r, a, b: playoff_results(r, a, b, rng))
        titles[br["champion"]] += 1
        for t in br["finalists"]:
            finals[t] += 1
        pos = order.index(me)
        bye += 1 if pos < 2 else 0
        out += 1 if pos >= PLAYOFF_TEAMS else 0
        for r, games in br["rounds"].items():
            for a, b, win in games:
                if me in (a, b):
                    p = path[r]
                    p["played"] += 1
                    p["won"] += 1 if win == me else 0
                    o = b if a == me else a
                    p["opp"][o] = p["opp"].get(o, 0) + 1
    res = {}
    for t in teams:
        dist = [x / sims for x in seed_n[t]]
        res[t] = {"seeds": [_r(x, 4) for x in dist], "playoffs": _r(sum(dist[:PLAYOFF_TEAMS]), 4),
                  "bye": _r(sum(dist[:2]), 4), "finals": _r(finals[t] / sims, 4), "title": _r(titles[t] / sims, 4),
                  "proj_seed": dist.index(max(dist)) + 1, "proj_seed_pct": _r(max(dist), 4),
                  "mean_seed": _r(sum((i + 1) * x for i, x in enumerate(dist)), 2),
                  "final_record": [_r(x / sims, 1) for x in fin_rec[t]],
                  "cum_wins": {str(w): _r(cum[t][w] / sims, 1) for w in weeks}}
    rounds = []
    for r in (1, 2, 3):
        p = path[r]
        rounds.append({"round": r, "reach": _r(p["played"] / sims, 4),
                       "win": _r(p["won"] / p["played"], 4) if p["played"] else None,
                       "opponents": [{"team_id": t, "name": team_name(t, me), "p": _r(c / p["played"], 4)}
                                     for t, c in sorted(p["opp"].items(), key=lambda kv: -kv[1])]})
    return {"teams": res, "vs_me": {w: v / sims for w, v in vs_me.items()},
            "path": {"bye": _r(bye / sims, 4), "miss": _r(out / sims, 4), "rounds": rounds}}


def project(D, X, teams, finals, through, live, regular, records, h2h, schedule, calrows, brief,
            sims=SEASON_SIMS, seed=SEED, samples=FIXTURE_SAMPLES):
    """Build the fixtures (engine path, else resampled finished weeks) and run the season. Returns
    (simulation result, model block)."""
    me = str(D.my_tid)
    rng = random.Random(seed + 1)
    later = [(w, calrows[w]) for w in sorted(calrows) if through < w and w != live]
    playoff_weeks = [w for w, r in later if str(r.get("playoffs")) == "True"]
    notes, info, error = [], {}, None
    try:
        means, info = engine_means(D, X, teams, later)
        spr = spread(finals)
        if not spr["residuals"]:
            raise ValueError("fewer than two finished weeks to measure the weekly spread")
        ref = {c: _median([m[PCT[c][1]] for (t, w), m in means.items() if w not in playoff_weeks])
               for c in PCT}

        def week(t, w, r):
            return draw_week(means[(t, w)], spr, ref, r)
        used = "engine"
    except Exception as e:  # noqa: BLE001  the page must still get a projection
        error = f"{type(e).__name__}: {e}"
        hist = {t: [week_values(finals[w][t]) for w in sorted(finals) if t in finals[w]] for t in teams}

        def week(t, w, r):
            return r.choice(hist[t])
        used = "resample"

    def results(w, a, b, k):
        out = []
        for _ in range(k):
            wa, wb, _t = compare(week(a, w, rng), week(b, w, rng))
            out.append((wa, wb))
        return out

    fixtures = []
    if live is not None and live <= regular:
        sps = [sp for sp in period_sps(D, calrows[live])
               if D.sp_dates[sp] >= str(D.status.get("run_ct") or "")[:10]]
        for a, b in schedule.get(live, []):
            try:
                if used != "engine":
                    raise ValueError("engine unavailable")
                p = live_odds(D, a, b, sps, live, brief)
                fixtures.append((live, a, b, [sample_odds(p, rng) for _ in range(samples)]))
            except Exception as e:  # noqa: BLE001
                if used == "engine":
                    notes.append(f"Week {live}, a matchup in progress was resampled ({type(e).__name__}).")
                fixtures.append((live, a, b, results(live, a, b, samples)))
    for w, _row in later:
        if w <= regular:
            for a, b in schedule.get(w, []):
                fixtures.append((w, a, b, results(w, a, b, samples)))
    fixtures.sort(key=lambda f: f[0])

    playoff = None
    order = sorted(w for w, r in calrows.items() if str(r.get("playoffs")) == "True" and w > through)
    if order:
        cache = {}
        rweek = {r: order[max(0, len(order) - 4 + r)] for r in (1, 2, 3)}
        if live in order:      # a playoff week in progress is drawn from the nearest later week's means
            later_po = [w for w in order if w != live]
            rweek = {r: (w if w != live else later_po[0]) for r, w in rweek.items()} if later_po else {}

        if rweek:
            def playoff(r, a, b, g):
                key = (r, a, b)
                if key not in cache:
                    cache[key] = results(rweek[r], a, b, max(1, samples // 2))
                return cache[key][int(g.random() * len(cache[key]))]
    sim = simulate_season(teams, records, h2h, fixtures, playoff, me, sims, seed)
    if used == "engine":
        label = "Engine rosters"
        text = ("Each roster's expected weekly totals from the matchup engine (injury return dates, playing time, "
                "other teams' measured streaming" +
                (", and your daily fills" if info.get("fill") else "") +
                "), with the weekly swing measured on the finished weeks. It does not guess future trades, new "
                "injuries or roster changes beyond that.")
    else:
        label = "Resampled finished weeks (fallback)"
        text = ("The engine projection failed, so each team's finished weeks are replayed at random. It does not "
                "know about trades, injuries, schedules or adds.")
    thin = [w for w, r in later if _thin(calrows, r)]
    if used == "engine" and thin:
        notes.append("Week " + ", ".join(str(w) for w in thin) + " has games the NBA has not scheduled yet, so "
                     "every team projects low volume there.")
    return sim, {"type": used, "label": label, "text": text, "sims": sims, "seed": seed,
                 "assumptions": ASSUMPTIONS, "notes": notes, "error": error,
                 "stream_shares": info.get("shares") or {}}


def _thin(calrows, row):
    games = sorted(int(MU._num(r.get("nba_games"))) for r in calrows.values() if MU._num(r.get("nba_games")) > 0)
    typical = games[len(games) // 2] if games else 0
    return bool(typical) and MU._num(row.get("nba_games")) < WP.TRADE_THIN_WEEK * typical


# ------------------------------------------------------------------ rules for the written lines
def _ordinal(n):
    return f"{n}{'th' if 10 <= n % 100 <= 20 else {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th')}"


def trend(ranks):
    """(label, change): average rank over the last 3 weeks against the first 3; positive change = better."""
    if len(ranks) < 4:
        return "Too early", 0.0
    d = _mean(ranks[:3]) - _mean(ranks[-3:])
    return ("Improving" if d >= 0.5 else "Slipping" if d <= -0.5 else "Steady"), _r(d, 2)


def group_flag(group, ranks):
    """True when both of the last two weekly ranks disagree with the strategy group."""
    if len(ranks) < 2:
        return False
    last = ranks[-2:]
    if group == "Weak":
        return max(last) <= 3
    if group == "Coin flip":
        return max(last) <= 2 or min(last) >= 7
    return min(last) >= 5


def _weeks_words(weeks):
    return f"Week {weeks[0]}" if len(weeks) == 1 else f"Weeks {weeks[0]} to {weeks[-1]}"


def callouts(heat, weeks):
    """Three lines chosen by rule from the rank trends: new strength (longest current run of top-2 ranks among
    categories that were not top 3 early), biggest riser (best change, last two weeks against the two before),
    biggest hole (worst average rank)."""
    if len(weeks) < 4:
        return []
    used, out = set(), []

    def streak(r):
        n = 0
        for x in reversed(r):
            if x > 2:
                break
            n += 1
        return n
    strong = [h for h in heat if streak(h["ranks"]) >= 2 and _mean(h["ranks"][:3]) > 3]
    new = max(strong, key=lambda h: (streak(h["ranks"]), _mean(h["ranks"][:3])), default=None)
    if new:
        used.add(new["cat"])
    move = lambda h: _mean(h["ranks"][-4:-2]) - _mean(h["ranks"][-2:])  # noqa: E731
    risers = [h for h in heat if h["cat"] not in used and move(h) >= 1]
    riser = max(risers, key=move, default=None)
    if riser:
        used.add(riser["cat"])
        r = riser["ranks"]
        out.append({"kind": "riser", "label": "Biggest riser", "cat": riser["cat"],
                    "title": f"{riser['cat']}: {_ordinal(r[-4])} and {_ordinal(r[-3])}, then {_ordinal(r[-2])} "
                             f"and {_ordinal(r[-1])}",
                    "text": f"Your strategy still lists it as {riser['group']}. That label may be out of date."
                    if riser["flag"] else f"Biggest jump over the last four weeks. Strategy group: {riser['group']}."})
    hole = max((h for h in heat if h["cat"] not in used), key=lambda h: h["avg"])
    below = sum(1 for x in hole["ranks"] if x > 4)
    out.append({"kind": "hole", "label": "Biggest hole", "cat": hole["cat"],
                "title": f"{hole['cat']}: average rank {hole['avg']:.1f}",
                "text": f"In the bottom half of the league in {below} of {len(weeks)} weeks."})
    if new:
        n = streak(new["ranks"])
        top = max(new["ranks"][-n:])
        out.append({"kind": "strength", "label": "New strength", "cat": new["cat"],
                    "title": f"{new['cat']}: {'1st' if top == 1 else 'top 2'} {n} weeks running",
                    "text": f"Average rank in {_weeks_words(weeks[:3])} was {_mean(new['ranks'][:3]):.1f}."})
    return out


def watch_line(t, league):
    """One line about a rival, by the first rule that applies."""
    if t["luck"] >= 3:
        return f"Luck +{t['luck']:.1f}: the record runs ahead of how it plays."
    if t["luck"] <= -2.5:
        return f"Luck {t['luck']:.1f}: has lost categories it usually wins."
    m = t["momentum"]
    if m["change"] is not None and m["change"] >= 1.5:
        return f"All-play climbed from {m['earlier']:.1f} to {m['recent']:.1f} over the last three weeks."
    if m["change"] is not None and m["change"] <= -1.5:
        return f"All-play fell from {m['earlier']:.1f} to {m['recent']:.1f} over the last three weeks."
    if t["adds"] == max(x["adds"] for x in league):
        return f"Most adds in the league ({t['adds']})."
    if t["adds"] == min(x["adds"] for x in league):
        return f"Fewest adds in the league ({t['adds']}): its roster is close to fixed."
    return f"Steady: all-play {m['recent']:.1f} lately."


def _window(t, weeks, ap_by_week, results):
    """Record, win %, all-play and luck for one team over `weeks`."""
    got = [results[w][t] for w in weeks if t in results.get(w, {})]
    w_ = sum(x["w"] for x in got)
    l = sum(x["l"] for x in got)
    ti = sum(x["t"] for x in got)
    ap = [ap_by_week[w][t] for w in weeks]
    return {"record": [w_, l, ti], "pct": _r(win_pct(w_, l, ti)), "allplay": _r(_mean(ap), 2),
            "luck": _r(w_ + 0.5 * ti - sum(ap), 1)}


def strategy_impact(weeks, calrows, ap_by_week, results, me, adds_week, cfg, lab):
    """All-play and record before and after each strategy switch in relay/strategy.json."""
    history = cfg.get("history") or ([{"since": cfg.get("since"), "from": cfg.get("previous"),
                                       "to": cfg.get("active")}] if cfg.get("previous") and cfg.get("since") else [])
    names = {s["id"]: s["name"] for s in (lab or {}).get("strategies") or []}
    out = []
    for h in history:
        since = h.get("since") or ""
        before = [w for w in weeks if (calrows[w].get("start") or "") < since]
        after = [w for w in weeks if (calrows[w].get("start") or "") >= since]

        def side(ws):
            if not ws:
                return None
            x = _window(me, ws, ap_by_week, results)
            return {"weeks": ws, "allplay": x["allplay"], "record": x["record"], "pct": x["pct"],
                    "adds_per_week": _r(_mean([adds_week.get(w, 0) for w in ws]), 1)}
        out.append({"since": since, "from": h.get("from"), "to": h.get("to"),
                    "name": names.get(h.get("to"), h.get("to")), "before": side(before), "after": side(after),
                    "live_weeks": len(after), "too_early": len(after) < MIN_LIVE_WEEKS})
    row = next((s for s in (lab or {}).get("strategies") or [] if s["id"] == cfg.get("active")), None)
    return {"switches": out, "adds_by_week": [{"week": w, "adds": adds_week.get(w, 0)} for w in sorted(adds_week)],
            "lab": row and {"name": row.get("name"), "status": row.get("status"),
                            "edge": (row.get("season") or {}).get("edge"),
                            "confidence": (row.get("season") or {}).get("confidence"),
                            "weeks": (row.get("season") or {}).get("weeks"),
                            "live_weeks": (row.get("season") or {}).get("live_weeks")}}


# ------------------------------------------------------------------ build
def _load(path, default=None):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return default


def build(snap, lab_summary=None, sims=None, seed=SEED, samples=None):
    """The season overview. lab_summary: path of ledger/lab/summary.json (optional)."""
    snap = Path(snap)
    sims, samples = sims or SEASON_SIMS, samples or FIXTURE_SAMPLES
    D, X = MU.Data(snap), WP.Extra(snap)
    me = str(D.my_tid)
    teams = sorted(D.teams, key=int)
    calrows = {int(r["matchup_period"]): r for r in D.cal}
    regular = int((D.settings.get("schedule") or {}).get("regular_season_matchups") or
                  sum(1 for r in D.cal if str(r.get("playoffs")) != "True"))
    finals = {}
    for w in sorted(calrows):
        f = H.load_final(snap, w)
        if f and w <= regular:
            finals[w] = {str(t): v for t, v in f.items()}
    weeks = sorted(finals)
    if len(weeks) < MIN_WEEKS:
        raise NotReady(f"needs {MIN_WEEKS} finished matchup weeks, has {len(weeks)}")
    through = max(weeks)
    cur = int((D.settings.get("status") or {}).get("current_matchup_period") or
              D.status.get("current_matchup_period") or 0)
    live = cur if cur > through and cur in calrows else None

    schedule, results, h2h = {}, {}, {}
    for m in D.matchups:
        w = int(MU._num(m["matchup_period"]))
        a, b = str(m["home_team_id"]), str(m["away_team_id"])
        if w > regular or a not in D.teams or b not in D.teams:
            continue
        schedule.setdefault(w, []).append((a, b))
        if w in finals:
            wa, wl, wt = int(MU._num(m["home_cat_w"])), int(MU._num(m["home_cat_l"])), int(MU._num(m["home_cat_t"]))
            if not wa + wl + wt:
                wa, wl, wt = compare(week_values(finals[w][a]), week_values(finals[w][b]))
            results.setdefault(w, {})[a] = {"opp": b, "w": wa, "l": wl, "t": wt}
            results[w][b] = {"opp": a, "w": wl, "l": wa, "t": wt}
            add_h2h(h2h, a, b, wa, wl, wt)

    values = {w: {t: week_values(finals[w][t]) for t in finals[w]} for w in weeks}
    ap = {w: all_play(values[w]) for w in weeks}
    ranks = {w: category_ranks(values[w]) for w in weeks}

    # records: ESPN's team table holds finished weeks; fall back to summing the matchup results
    records = {}
    for t in teams:
        r = D.teams[t]
        rec = (int(MU._num(r.get("wins"))), int(MU._num(r.get("losses"))), int(MU._num(r.get("ties"))))
        if sum(rec) != len(CATS) * len(weeks):
            x = _window(t, weeks, ap, results)["record"]
            rec = tuple(x)
        records[t] = rec
    order = order_teams(records, h2h)

    # player-days
    lineups = lineup_history(snap)
    lines = H.daily_lines(snap)
    week_days = {}
    for w in weeks + ([live] if live else []):
        d, end = date.fromisoformat(calrows[w]["start"]), date.fromisoformat(calrows[w]["end"])
        week_days[w] = []
        while d <= end:
            week_days[w].append(d.isoformat())
            d += timedelta(days=1)
    pdays = {w: player_days(lineups, lines, week_days[w]) for w in weeks}
    validation = validate(pdays, finals)
    flagged = {(x["week"], x["team_id"]) for x in validation["flagged"]}
    slots = len(D.slots)
    pg = {w: {t: sum(1 for r in pdays[w] if r["team"] == t) for t in teams} for w in weeks}
    adds_set = daily_adds(lineups, me)
    adds_week = adds_by_week(lineups, me, {w: set(week_days[w]) for w in week_days})

    recent = weeks[-3:]
    earlier = weeks[:-3]
    team_rows = {}
    for t in teams:
        row = D.teams[t]
        cum, total = [], 0
        for w in weeks:
            total += (results.get(w, {}).get(t) or {}).get("w", 0)
            cum.append(total)
        mrec = _mean([ap[w][t] for w in recent])
        mold = _mean([ap[w][t] for w in earlier]) if earlier else None
        avg_rank = {c: _r(_mean([ranks[w][t][c] for w in weeks]), 2) for c in CATS}
        season, last3 = _window(t, weeks, ap, results), _window(t, recent, ap, results)
        season["record"] = list(records[t])
        season["pct"] = _r(win_pct(*records[t]))
        season["luck"] = _r(records[t][0] + 0.5 * records[t][2] - sum(ap[w][t] for w in weeks), 1)
        for win, ws in ((season, weeks), (last3, recent)):
            n_days = sum(len(week_days[w]) for w in ws)
            total_pg = sum(pg[w][t] for w in ws)
            win["player_games_per_week"] = _r(total_pg / len(ws), 1)
            win["utilization"] = _r(total_pg / (slots * n_days)) if n_days else None
            win["games_flagged_weeks"] = [w for w in ws if (w, t) in flagged]
        team_rows[t] = {
            "team_id": t, "name": team_name(t, me), "me": t == me, "seed": order.index(t) + 1,
            "season": season, "last3": last3,
            "form": [dict(results[w][t], week=w) for w in recent if t in results.get(w, {})],
            "cum_wins": cum, "allplay_by_week": [_r(ap[w][t], 2) for w in weeks],
            "ranks_by_week": {c: [ranks[w][t][c] for w in weeks] for c in CATS},
            "avg_rank": avg_rank,
            "momentum": {"recent": _r(mrec, 2), "earlier": _r(mold, 2),
                         "change": _r(mrec - mold, 2) if mold is not None else None},
            "luck": season["luck"], "adds": int(MU._num(row.get("acquisitions"))),
            "adds_this_matchup": int(MU._num(row.get("acq_this_matchup"))),
        }
    for key in ("season", "last3"):
        recs = {t: tuple(team_rows[t][key]["record"]) for t in teams}
        by = order_teams(recs, h2h)
        for t in teams:
            team_rows[t][key]["rank"] = by.index(t) + 1

    # Mike: heatmap, swing categories, volume, contributions
    heat = []
    for c in CATS:
        r = [ranks[w][me][c] for w in weeks]
        label, change = trend(r)
        heat.append({"cat": c, "ranks": r, "avg": _r(_mean(r), 2), "trend": label, "change": change,
                     "group": GROUPS[c], "flag": group_flag(GROUPS[c], r)})
    swing = []
    for c in CATS:
        if GROUPS[c] not in SWING_GROUPS:
            continue
        mine = [values[w][me][c] for w in weeks]
        med = [_median([values[w][t][c] for t in values[w]]) for w in weeks]
        above = sum(1 for a, b in zip(mine, med) if a > b)
        below = sum(1 for a, b in zip(mine, med) if a < b)
        swing.append({"cat": c, "group": GROUPS[c], "mine": [_r(x) for x in mine], "median": [_r(x) for x in med],
                      "above": above, "below": below,
                      "note": f"above {above} of {len(weeks)}" if above >= below else f"below {below} of {len(weeks)}"})
    volume = []
    for w in weeks:
        opp = (results.get(w, {}).get(me) or {}).get("opp")
        mine = [r for r in pdays[w] if r["team"] == me]
        from_adds = sum(1 for r in mine if (r["day"], r["player"]) in adds_set)
        volume.append({"week": w, "days": len(week_days[w]), "mine": pg[w][me],
                       "median": _median([pg[w][t] for t in teams]),
                       "opp_team_id": opp, "opp_name": opp and team_name(opp, me),
                       "opp": opp and pg[w][opp], "utilization": _r(pg[w][me] / (slots * len(week_days[w]))),
                       "held": len(mine) - from_adds, "from_adds": from_adds,
                       "flagged": (w, me) in flagged, "opp_flagged": (w, opp) in flagged})
    contrib = {"season": {"weeks": weeks, "cats": contributions([r for w in weeks for r in pdays[w]], me, adds_set)},
               "last3": {"weeks": recent,
                         "cats": contributions([r for w in recent for r in pdays[w]], me, adds_set)}}
    cfg = MV.load_strategy()
    raw_cfg = _load(MV.STRATEGY_FILE, {}) or {}
    cfg["history"] = raw_cfg.get("history")
    lab = _load(lab_summary) if lab_summary else None
    impact = strategy_impact(weeks, calrows, ap, results, me, adds_week, cfg, lab)

    # projection
    brief = _load(snap / "brief_data.json")
    sim, model = project(D, X, teams, finals, through, live, regular, records, h2h, schedule, calrows, brief,
                         sims=sims, seed=seed, samples=samples)
    for t in teams:
        team_rows[t]["projection"] = sim["teams"][t]

    strength = {t: team_rows[t]["last3"]["allplay"] for t in teams}
    road = []
    for w in range(through + 1, regular + 1):
        pair = next((p for p in schedule.get(w, []) if me in p), None)
        if not pair or w == live:
            continue
        o = pair[0] if pair[1] == me else pair[1]
        s = strength[o]
        road.append({"week": w, "start": calrows[w]["start"], "end": calrows[w]["end"],
                     "days": len(period_sps(D, calrows[w])), "opp_team_id": o, "opp_name": team_name(o, me),
                     "strength": s, "projected": _r(sim["vs_me"].get(w), 1),
                     "chip": "Tough" if s >= CHIP_TOUGH else "Even" if s >= CHIP_EVEN else "Easy"})
    stretch = None
    if len(road) >= 4:
        i = max(range(len(road) - 3), key=lambda k: sum(x["strength"] for x in road[k:k + 4]))
        stretch = {"from": road[i]["week"], "to": road[i + 3]["week"],
                   "opponents": [x["opp_team_id"] for x in road[i:i + 4]],
                   "names": [x["opp_name"] for x in road[i:i + 4]]}

    live_block = None
    if live:
        pair = next((p for p in schedule.get(live, []) if me in p), None)
        row = next((m for m in D.matchups if int(MU._num(m["matchup_period"])) == live
                    and me in (str(m["home_team_id"]), str(m["away_team_id"]))), None)
        if pair and row:
            home = str(row["home_team_id"]) == me
            o = str(row["away_team_id"] if home else row["home_team_id"])
            side = "home" if home else "away"
            live_block = {"week": live, "start": calrows[live]["start"], "end": calrows[live]["end"],
                          "opp_team_id": o, "opp_name": team_name(o, me),
                          "w": int(MU._num(row[f"{side}_cat_w"])), "l": int(MU._num(row[f"{side}_cat_l"])),
                          "t": int(MU._num(row[f"{side}_cat_t"])), "projected": _r(sim["vs_me"].get(live), 1),
                          "playoffs": live > regular}

    # rivals: the biggest title threats, plus the current opponent
    others = [t for t in teams if t != me]
    threats = sorted(others, key=lambda t: (-team_rows[t]["projection"]["title"],
                                            -team_rows[t]["projection"]["playoffs"], team_rows[t]["seed"]))
    picks = threats[:RIVALS]
    now_opp = live_block and live_block["opp_team_id"]
    if now_opp and now_opp not in picks:
        picks.append(now_opp)
    main = min(others, key=lambda t: team_rows[t]["seed"])
    luckiest = max(others, key=lambda t: team_rows[t]["luck"])
    unlucky = min(others, key=lambda t: team_rows[t]["luck"])
    hottest = max(others, key=lambda t: team_rows[t]["momentum"]["recent"])
    semi = {x["team_id"]: x["p"] for x in sim["path"]["rounds"][1]["opponents"]}
    cards = []
    for i, t in enumerate(picks):
        x = team_rows[t]
        by = sorted(CATS, key=lambda c: x["avg_rank"][c])
        tags = []
        if t == main:
            tags.append(f"Main rival, {_ordinal(x['seed'])}")
        if t == hottest:
            tags.append("Hottest team")
        if t == unlucky and x["luck"] <= -2:
            tags.append("Better than its record")
        if t == luckiest and x["luck"] >= 2:
            tags.append("Luckiest team")
        if t == now_opp:
            tags.append("Playing now")
        if not tags:
            tags.append(f"Threat {i + 1}")
        meet = [{"week": w, "start": calrows[w]["start"]} for w in sorted(schedule)
                if w > through and w != live and any({a, b} == {me, t} for a, b in schedule[w])]
        past = [{"week": w, "w": results[w][me]["w"], "l": results[w][me]["l"], "t": results[w][me]["t"]}
                for w in weeks if (results.get(w, {}).get(me) or {}).get("opp") == t]
        cards.append({"team_id": t, "name": x["name"], "tag": ", ".join(tags[:2]), "main": t == main,
                      "current": t == now_opp, "seed": x["seed"], "record": x["season"]["record"],
                      "playoffs": x["projection"]["playoffs"], "bye": x["projection"]["bye"],
                      "title": x["projection"]["title"], "semi_opponent": semi.get(t),
                      "strong": by[:3], "weak": by[::-1][:3], "h2h": past,
                      "live": live_block if t == now_opp else None, "next": meet[:2], "luck": x["luck"],
                      "momentum": x["momentum"], "adds": x["adds"],
                      "player_games_per_week": x["season"]["player_games_per_week"],
                      "watch": watch_line(x, list(team_rows.values()))})

    return {
        "data_run_ct": D.status.get("run_ct"),
        "season_weeks": regular, "through_week": through, "live_week": live,
        "weeks": [{"week": w, "start": calrows[w]["start"], "end": calrows[w]["end"],
                   "days": len(week_days[w])} for w in weeks],
        "calendar": [{"week": w, "start": calrows[w]["start"], "end": calrows[w]["end"],
                      "playoffs": str(calrows[w].get("playoffs")) == "True"} for w in sorted(calrows)],
        "me": me, "categories": CATS, "slots": slots,
        "strategy": {"active": cfg.get("active"), "since": cfg.get("since"), "previous": cfg.get("previous")},
        "live": live_block,
        "teams": [team_rows[t] for t in sorted(teams, key=lambda t: team_rows[t]["seed"])],
        "road": road, "toughest_stretch": stretch,
        "path": sim["path"],
        "mine": {"heatmap": heat, "groups_as_of": GROUPS_AS_OF, "callouts": callouts(heat, weeks),
                 "swing": swing, "volume": volume, "contributions": contrib, "strategy_impact": impact},
        "rivals": cards,
        "model": model,
        "validation": validation,
    }


if __name__ == "__main__":
    import sys
    print(json.dumps(build(sys.argv[1] if len(sys.argv) > 1 else "snapshots"), indent=1))
