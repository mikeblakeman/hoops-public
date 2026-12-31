"""Matchup engine: this week's category outlook, today's lineup, streaming moves.

Reads the tidy snapshot files (so it can run inside the relay or offline) and
returns one JSON-able dict (written as snapshots/brief_data.json).

Model
- Each player has an expected per-game line (blend of projection, season and
  last 15) from valuations.csv, scaled by availability (injury status).
- Each remaining day of the matchup, each team starts its best eligible players
  into its lineup slots. Mike's lineup is ordered by matchup value; the
  opponent's by generic value.
- Category win odds: normal approximation on (current score + remaining
  projection), with per-game variance for counting stats, Bernoulli variance
  for double-doubles and binomial variance (inflated) for shooting makes.
- Matchup weights: marginal win probability per unit of each category. A
  player's matchup value is his stat line priced by those weights, so close
  categories matter and settled ones don't.
- Moves: "fills" add a free agent into an open roster spot (empty now, or
  opened by moving an out player to IR), picked greedily by expected
  categories gained. "moves" swap a free agent for a droppable player
  (ranked worse than 100).
"""
import csv
import json
import math
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

CT = ZoneInfo("America/Chicago")
STAT_ID = {"PTS": 0, "BLK": 1, "STL": 2, "AST": 3, "REB": 6, "TO": 11, "FGM": 13, "FGA": 14,
           "FTM": 15, "FTA": 16, "3PM": 17, "3PA": 18, "FG%": 19, "FT%": 20, "3PT%": 21, "DD": 37}
NAME_BY_ID = {v: k for k, v in STAT_ID.items()}
RATIO = {"FG%": ("FGM", "FGA"), "FT%": ("FTM", "FTA"), "3PT%": ("3PM", "3PA")}
COMPONENTS = ["PTS", "REB", "AST", "STL", "BLK", "3PM", "3PA", "FGM", "FGA", "FTM", "FTA", "DD", "TO"]
# per player-game coefficient of variation for counting stats
GAME_CV = {"PTS": 0.45, "REB": 0.45, "AST": 0.55, "STL": 0.9, "BLK": 1.0, "3PM": 0.75,
           "FGM": 0.45, "FTM": 0.7, "TO": 0.6}
SHOT_INFLATE = 1.3
# DAY_TO_DAY was 0.75 until 2026-12-31. Measured on ESPN's first tag of the day, Oct 20 to Dec 30 2026: 57% of top-150
# players tagged day-to-day played that day (134 of 234; 49% of all players), and 6% of players tagged out.
AVAIL = {"OUT": 0.0, "SUSPENSION": 0.0, "INJURY_RESERVE": 0.0, "DAY_TO_DAY": 0.57,
         "QUESTIONABLE": 0.6, "DOUBTFUL": 0.25, "PROBABLE": 0.9}
SLOT_ELIG = {"PG": {"PG"}, "SG": {"SG"}, "SF": {"SF"}, "PF": {"PF"}, "C": {"C"},
             "G": {"PG", "SG"}, "F": {"SF", "PF"}, "UT": {"PG", "SG", "SF", "PF", "C"}}
SLOT_ORDER = ["PG", "SG", "SF", "PF", "C", "G", "F", "UT"]


def _rows(p):
    p = Path(p)
    if not p.exists() or p.stat().st_size == 0:
        return []
    with p.open() as f:
        return list(csv.DictReader(f))


def _num(x, d=0.0):
    try:
        return float(x)
    except (TypeError, ValueError):
        return d


def phi(x):
    return math.exp(-x * x / 2) / math.sqrt(2 * math.pi)


def Phi(x):
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


# ---------------------------------------------------------------- inputs
FREE = ("FREEAGENT", "WAIVERS")

# ---------------------------------------------------------------- roster rules and playing time
# ESPN caps how many players a roster may hold by DEFAULT position (this league: at most 5 whose default position is
# C; eligibility does not count, so Draymond Green, a PF with C eligibility, is not one). ESPN keys positionLimits
# by default position id (1=PG ... 5=C). Before Dec 2 2026 relay/normalize.py read those keys as lineup slots and
# wrote {"SG": -1, "SF": -1, "PF": -1, "C": -1, "G": 5}, and nothing enforced the cap, so fill_all recommended a
# sixth C (Aday Mara for Draymond Green) and ESPN refused the add. Old snapshots are read through LEGACY_LIMIT_KEYS.
DEFAULT_POSITIONS = ("PG", "SG", "SF", "PF", "C")
LEGACY_LIMIT_KEYS = {"SG": "PG", "SF": "SG", "PF": "SF", "C": "PF", "G": "C"}

# Playing time. A per-game line only counts games a player played, so a big who sits healthy half the time looked
# like a sure full game (Dec 1 2026: Clint Capela, healthy and out of Houston's rotation for 8 straight games in
# November, and Mo Bamba both started for Mike and logged no game). `play` = the share of his team's games he
# played while listed healthy that morning (history/injury), over the last PLAY_WINDOW_DAYS, shrunk toward 1 by
# PLAY_PRIOR games. It scales availability everywhere (lineups, adds, forecasts, both teams). A free agent with no
# game this season after his team has played UNPROVEN_TEAM_GAMES gets 0: his line is only a projection.
PLAY_WINDOW_DAYS = 30
PLAY_PRIOR = 2.0
UNPROVEN_TEAM_GAMES = 5
_PLAY_CACHE = {}


def pos_caps(settings):
    """{default position: most allowed on a roster} for every capped position (none when the league has no cap)."""
    lim = (settings or {}).get("position_limits") or {}
    if (settings or {}).get("position_limits_by") != "default_position":
        lim = {LEGACY_LIMIT_KEYS.get(k, k): v for k, v in lim.items()}
    return {k: int(v) for k, v in lim.items()
            if k in DEFAULT_POSITIONS and isinstance(v, (int, float)) and v > 0}


def cap_problems(D, before_ids, after_ids):
    """Default positions where roster `after_ids` breaks ESPN's limit AND holds more of them than `before_ids` (a
    roster already over a limit is never blamed on a move that does not add to it). [] means ESPN allows it."""
    caps = getattr(D, "pos_caps", None) or {}
    if not caps:
        return []
    dpos = getattr(D, "dpos", {}) or {}

    def count(ids):
        out = {}
        for i in ids:
            k = dpos.get(str(i), "")
            out[k] = out.get(k, 0) + 1
        return out
    b, a = count(before_ids), count(after_ids)
    return sorted(k for k, n in caps.items() if a.get(k, 0) > n and a.get(k, 0) > b.get(k, 0))


def my_roster_ids(D):
    return [r["player_id"] for r in D.roster if r["team_id"] == D.my_tid]


def play_rates(snap, vals, sched):
    """({player id: play rate} for players below 1, {team: games played so far}). Empty without history/injury."""
    hist = Path(snap) / "history"
    tot_files = sorted((hist / "totals").glob("*.csv"))
    inj_files = {fp.stem: fp for fp in (hist / "injury").glob("*.csv")} if (hist / "injury").exists() else {}
    if not tot_files:
        return {}, {}
    last = tot_files[-1].stem
    team_gp = {}
    for g in sched:
        if g["date_ct"] < last:
            team_gp[g["team"]] = team_gp.get(g["team"], 0) + 1
    if not inj_files:
        return {}, team_gp
    start = (date.fromisoformat(last) - timedelta(days=PLAY_WINDOW_DAYS + 1)).isoformat()
    tot_files = [fp for fp in tot_files if fp.stem >= start]
    key = tuple(str(fp.resolve()) for fp in tot_files) + tuple(sorted(str(fp.resolve()) for fp in inj_files.values()))
    if key in _PLAY_CACHE:
        return _PLAY_CACHE[key], team_gp
    gp = {fp.stem: {r["player_id"]: _num(r.get("GP")) for r in _rows(fp)} for fp in tot_files}
    days = sorted(gp)
    games = {(g["date_ct"], g["team"]) for g in sched}
    k, n, traded = {}, {}, set()
    for a, b in zip(days, days[1:]):
        if date.fromisoformat(b) - date.fromisoformat(a) != timedelta(days=1) or a not in inj_files:
            continue
        status = {r["player_id"]: (r.get("injury_status") or "").upper() for r in _rows(inj_files[a])}
        # a game missed while listed healthy that morning but hurt the next morning was a late injury scratch, not
        # a coach's decision: it does not count against his playing time
        after = {r["player_id"]: (r.get("injury_status") or "").upper() for r in _rows(inj_files[b])} \
            if b in inj_files else {}
        for pid, v in vals.items():
            played = gp[b].get(pid, 0.0) - gp[a].get(pid, 0.0) >= 1
            on_team = (a, v.get("pro_team")) in games
            if played and not on_team:
                traded.add(pid)          # played for another team in the window: no fair count
                continue
            if not on_team or status.get(pid) != "ACTIVE":
                continue                 # no game, injured or resting by report, or unknown
            if not played and gp[a].get(pid, 0.0) <= 0:
                continue                 # has not debuted yet this season
            if not played and after.get(pid, "ACTIVE") != "ACTIVE":
                continue                 # late injury scratch
            n[pid] = n.get(pid, 0) + 1
            k[pid] = k.get(pid, 0) + (1 if played else 0)
    rates = {}
    for pid, m in n.items():
        if pid in traded:
            continue
        r = (k.get(pid, 0) + PLAY_PRIOR) / (m + PLAY_PRIOR)
        if r < 0.999:
            rates[pid] = round(r, 3)
    _PLAY_CACHE.clear()
    _PLAY_CACHE[key] = rates
    return rates, team_gp


def scores_by_stat(comp):
    """Component totals ({PTS, REB, ..., FGA, FTA, 3PA}) as ESPN's scoreByStat dict ({stat_id: score})."""
    out = {str(STAT_ID[k]): float(comp.get(k, 0.0)) for k in COMPONENTS if k in STAT_ID and k != "TO"}
    for r, (m, att) in RATIO.items():
        out[str(STAT_ID[r])] = (comp.get(m, 0.0) / comp[att]) if comp.get(att) else None
    return out


class Data:
    """Snapshot inputs. Strategy-lab hook (relay/lab.py): `my_roster` replaces my team's roster rows with a paper
    roster (list of {player_id, slot, ...}), `my_scores` replaces my team's matchup totals so far (component dict),
    and `free_ids` returns players the paper team dropped to its own free-agent pool. The engine itself is unchanged:
    a paper team runs through exactly the code the brief uses."""

    def __init__(self, snap, my_roster=None, my_scores=None, free_ids=()):
        snap = Path(snap)
        self.snap = snap
        # Mike's own future adds count in his forecast when he follows a fill strategy (relay/strategy.json). A
        # paper team's D starts False; relay.strategies.decide sets it for the strategy being decided.
        if my_roster is None:
            from . import moves as MV
            self.self_fill = MV.load_strategy()["active"] in MV.FILL_STRATEGIES
        else:
            self.self_fill = False
        self.settings = json.loads((snap / "league_settings.json").read_text())
        self.status = json.loads((snap / "status.json").read_text())
        # the day the injury tags describe (avail_on): the data run's day, or the day being planned (set_day)
        self.asof = str(self.status.get("run_ct") or "")[:10]
        self.vals = {r["player_id"]: r for r in _rows(snap / "valuations.csv")}
        self.roster = _rows(snap / "rosters.csv")
        # ESPN's player pool can still say free agent after a team has added him; the rosters are right (Dec 25 2026:
        # the brief said to add Neemias Queta, on another team since Dec 22, and two of his backups were taken too)
        for r in self.roster:
            v = self.vals.get(r["player_id"])
            if v and v.get("status") in FREE:
                self.vals[r["player_id"]] = dict(v, status="ONTEAM", on_team_id=r["team_id"])
        self.teams = {r["team_id"]: r for r in _rows(snap / "teams.csv")}
        self.sched = _rows(snap / "schedule.csv")
        self.cal = _rows(snap / "matchup_calendar.csv")
        self.sp_dates = {int(r["scoring_period"]): r["date_ct"] for r in _rows(snap / "scoring_period_dates.csv")}
        self.matchups = _rows(snap / "matchups.csv")
        inj = snap / "injuries.csv"
        self.ret = {r["player_id"]: r.get("return_date", "") for r in _rows(inj)} if inj.exists() else {}
        cs = snap / "current_scores.json"
        self.scores = json.loads(cs.read_text()) if cs.exists() else {}
        self.cats = [i["stat"] for i in self.settings["scoring_items"]]
        # default positions (ESPN's roster cap counts these, not eligibility) and playing-time rates
        self.pos_caps = pos_caps(self.settings)
        self.dpos = {r["player_id"]: r.get("pos", "") for r in _rows(snap / "players.csv") if r.get("pos")}
        for r in self.roster:
            if r.get("pos") and r["player_id"] not in self.dpos:
                self.dpos[r["player_id"]] = r["pos"]
        try:
            self.play, self.team_gp = play_rates(snap, self.vals, self.sched)
        except Exception:  # noqa: BLE001  a playing-time problem must never stop the brief
            self.play, self.team_gp = {}, {}
        self.slots = []
        for s in SLOT_ORDER:
            self.slots += [s] * int(self.settings["lineup_slots"].get(s, 0))
        self.games = {}  # (sp, team) -> {opp, tip, home_away}
        for g in self.sched:
            self.games[(int(g["scoring_period"]), g["team"])] = g
        self.my_tid = str(self.status.get("my_team_id"))
        try:
            from . import calibrate
            self.calib = calibrate.load(snap)  # league-wide actual/projected correction, {} until earned
        except Exception:  # noqa: BLE001
            self.calib = {}
        if my_roster is not None:
            self._override_roster(my_roster, free_ids)
        if my_scores is not None:
            self.scores = dict(self.scores)
            self.scores[self.my_tid] = scores_by_stat(my_scores)

    def set_day(self, today):
        """The day being planned. Never call it with a later day of the matchup: return dates apply after it."""
        self.asof = today.isoformat() if hasattr(today, "isoformat") else str(today)
        return self

    def _override_roster(self, rows, free_ids=()):
        me = self.my_tid
        others = {r["player_id"] for r in self.roster if r["team_id"] != me}
        new = []
        for r in rows:
            pid = str(r["player_id"])
            v = self.vals.get(pid) or {}
            new.append({"team_id": me, "player_id": pid, "name": r.get("name") or v.get("name", ""),
                        "slot": r.get("slot") or "BE", "acquisition_type": r.get("acquisition_type") or "ADD",
                        "acquired_ct": r.get("acquired_ct") or "", "injury_status": v.get("injury_status", "")})
        self.roster = [r for r in self.roster if r["team_id"] != me] + new
        paper = {r["player_id"] for r in new}
        # a player the paper team dropped is back in ITS pool unless a real rival has rostered him since
        free = {str(i) for i in free_ids} - others - paper
        vals = {}
        for pid, v in self.vals.items():
            st = "ONTEAM" if pid in paper else "FREEAGENT" if pid in free else v.get("status")
            vals[pid] = v if st == v.get("status") else dict(v, status=st)
        self.vals = vals

    def with_my_roster(self, rows):
        """A copy of this Data with my team's roster replaced by `rows` (same shape as rosters.csv rows). Paper
        overrides already applied (scores, players the paper team dropped) carry over. Used to build the brief on
        the roster after an IR activation; a removed player keeps his snapshot status, so the engine never offers
        him straight back."""
        import copy
        D2 = copy.copy(self)
        D2._override_roster(rows)
        return D2


def player_line(v):
    """Expected per-game components from a valuations row."""
    fga, fta, tpa = _num(v.get("pg_FGA")), _num(v.get("pg_FTA")), _num(v.get("pg_3PA"))
    return {
        "PTS": _num(v.get("pg_PTS")), "REB": _num(v.get("pg_REB")), "AST": _num(v.get("pg_AST")),
        "STL": _num(v.get("pg_STL")), "BLK": _num(v.get("pg_BLK")), "3PM": _num(v.get("pg_3PM")),
        "TO": _num(v.get("pg_TO")), "FGA": fga, "FTA": fta, "3PA": tpa,
        "FGM": _num(v.get("pg_FGM")) or _num(v.get("pg_FG%")) * fga,
        "FTM": _num(v.get("pg_FTM")) or _num(v.get("pg_FT%")) * fta,
        "DD": _num(v.get("pg_DD")),
    }


def calibrated(D, line):
    f = getattr(D, "calib", None) or {}
    return {k: (x * f.get(k, 1.0)) for k, x in line.items()}


def availability(status):
    return AVAIL.get((status or "").upper(), 1.0)


HARD_OUT = {"OUT", "SUSPENSION", "INJURY_RESERVE"}
# Chance that a player tagged Out plays, by days since the injury report's listed return date (first day of the step,
# chance). It was a flat 85% until 2026-12-31. Measured Oct 20 to Dec 30 2026 on the first data pull of each day: 29% on
# the date (418 of 1,443) and 44% in the days after it (850 of 1,927, looking 1 to 6 days ahead), then 58% in the second
# week, 64% in weeks 3 and 4 and 68% later. The later steps matter only to the trade search and the season page.
RETURN_AVAIL = ((15, 0.66), (8, 0.58), (1, 0.44), (0, 0.29))


def return_avail(ret, d):
    """RETURN_AVAIL on ISO date d for a player tagged out with listed return date `ret` (0 before it or without one)."""
    try:
        days = (date.fromisoformat(d) - date.fromisoformat(ret)).days
    except (TypeError, ValueError):
        return 0.0
    return next((a for n, a in RETURN_AVAIL if days >= n), 0.0)


def avail_on(p, d):
    """Availability on ISO date d, times his playing-time rate (`play`, 1 when unknown). Up to today (`asof`) ESPN's
    tag decides alone: an Out player is out and a day-to-day one is a coin flip, whatever return date is listed
    (Dec 31 2026: Darius Garland, tagged Out, counted as 85% because his listed return date had arrived). The injury
    report's return date only decides later days."""
    return _avail_status(p, d) * p.get("play", 1.0)


def _avail_status(p, d):
    st = (p.get("inj") or "").upper()
    if not st:
        return 1.0
    rd = p.get("ret") or ""
    if d <= (p.get("asof") or ""):
        return AVAIL.get(st, 1.0)
    if st in HARD_OUT:
        return return_avail(rd, d)
    if rd and d > rd:
        return 1.0
    return AVAIL.get(st, 1.0)


def play_rate(D, pid, v):
    """Playing-time rate for a valuations row: 0 for an unproven free agent, else the measured rate (1 unknown)."""
    if v.get("status") in FREE and _num(v.get("season_gp")) <= 0 \
            and (getattr(D, "team_gp", {}) or {}).get(v.get("pro_team"), 0) >= UNPROVEN_TEAM_GAMES:
        return 0.0
    return (getattr(D, "play", {}) or {}).get(str(pid), 1.0)


def make_player(D, pid, slot=None):
    v = D.vals.get(str(pid))
    if not v:
        return unvalued_player(D, pid, slot)
    inj = v.get("injury_status") or ""
    play = play_rate(D, pid, v)
    return {"id": str(pid), "name": v["name"], "team": v["pro_team"],
            "pos": set((v.get("eligible") or "").split("/")) - {""},
            "eligible": v.get("eligible") or "", "dpos": (getattr(D, "dpos", {}) or {}).get(str(pid), ""),
            "line": calibrated(D, player_line(v)), "play": play,
            "avail": availability(inj) * play, "inj": inj if inj not in ("ACTIVE", "NORMAL") else "",
            "value": _num(v.get("value"), -99), "rank": int(_num(v.get("rank"), 999)),
            "slot": slot, "status": v.get("status"), "ret": getattr(D, "ret", {}).get(str(pid), ""),
            "asof": getattr(D, "asof", "")}


def unvalued_player(D, pid, slot=None):
    """A rostered player with no valuations row (ESPN's player pool leaves out players with no NBA team, e.g. one
    waived after Mike added him). He still takes a roster spot, so he must count: zero line, never available, the
    lowest value, so he is never started and is the first idle drop. Nov 27 2026: Hunter Dickinson (waived) was
    skipped, the roster looked like 13 of 14, and fill_all said "no drop needed" for an add ESPN refused.
    Returns None for a player on no fantasy roster."""
    r = next((x for x in D.roster if x["player_id"] == str(pid)), None)
    if r is None:
        return None
    elig = (r.get("eligible") or r.get("pos") or "").replace(",", "/")
    return {"id": str(pid), "name": r.get("name") or str(pid), "team": r.get("pro_team") or "FA",
            "pos": set(elig.split("/")) - {""}, "eligible": elig, "dpos": r.get("pos") or "",
            "line": player_line({}), "avail": 0.0, "inj": "",
            "value": -99.0, "rank": 999, "slot": slot if slot is not None else r.get("slot"), "status": "ONTEAM",
            "ret": "", "unvalued": True}


def team_players(D, tid):
    out = []
    for r in D.roster:
        if r["team_id"] == str(tid):
            p = make_player(D, r["player_id"], r.get("slot"))
            if p:
                out.append(p)
    return out


# ---------------------------------------------------------------- calendar
def today_ct():
    return datetime.now(CT).date()


def current_period(D, today):
    """(matchup_period, list of remaining scoring periods incl. today, period row)."""
    t = today.isoformat()
    rows = sorted(D.cal, key=lambda r: int(r["matchup_period"]))
    for r in rows:
        if r["start"] <= t <= r["end"] or t < r["start"]:
            sps = [sp for sp in range(int(r["first_sp"]), int(r["last_sp"]) + 1)
                   if D.sp_dates.get(sp, "") >= t]
            return int(r["matchup_period"]), sps, r
    return None, [], None


def opponent(D, mp):
    for m in D.matchups:
        if int(_num(m["matchup_period"])) != mp:
            continue
        h, a = str(m["home_team_id"]), str(m["away_team_id"])
        if h == D.my_tid:
            return a
        if a == D.my_tid:
            return h
    return None


# ---------------------------------------------------------------- lineups
def assign(players, slots, key, bench_negative=False):
    """Best lineup: players are taken in priority order, and each is kept only if the
    whole group can still be seated (bipartite matching with re-seating), so a
    multi-position player never blocks someone else from a slot.
    bench_negative: sit players whose matchup value is negative (they hurt)."""
    slots = list(slots)
    seat = {}  # slot index -> player index
    cand = []
    bench = []
    for p in sorted(players, key=key, reverse=True):
        if bench_negative and key(p) < 0:
            bench.append((p, "negative"))
        else:
            cand.append(p)

    def fits(pi, i):
        return bool(cand[pi]["pos"] & SLOT_ELIG.get(slots[i], set()))

    def place(pi, seen):
        for i in range(len(slots)):
            if i in seen or not fits(pi, i):
                continue
            seen.add(i)
            if i not in seat or place(seat[i], seen):
                seat[i] = pi
                return True
        return False

    kept = set()
    for pi in range(len(cand)):
        if place(pi, set()):
            kept.add(pi)
    for pi in range(len(cand)):
        if pi not in kept:
            bench.append((cand[pi], "no_slot"))
    starters = [(cand[pi], slots[i]) for i, pi in sorted(seat.items(), key=lambda kv: key(cand[kv[1]]), reverse=True)]
    free = [slots[i] for i in range(len(slots)) if i not in seat]
    return starters, bench, free


def plays(D, p, sp):
    return (sp, p["team"]) in D.games


# Other managers stream too. A team's forecast adds a same-day free agent into a share of the lineup slots its
# roster leaves empty. The share is measured, not guessed (2026-11-23): over the last weeks of saved lineups, the
# extra starts a team got from roster changes during each week, over the empty slots its Monday roster would have
# left. Add counts mislead: the league's busiest adder (70 adds by Nov 23) filled only 12% of its empty slots, while
# three teams with about 45 adds each filled 23 to 29%.
STREAM_FILL_CAP = 0.9     # the most of its empty slots a team is assumed to fill (late scratches, adds taken first)
STREAM_FA_DEPTH = 8       # a stream add's line: the average of the best this many healthy free agents
STREAM_WEEKS = 3          # completed matchup weeks of lineup history to measure on
STREAM_MIN_DAYS = 7       # fewer measured days than this: no streaming assumed


def stream_add(D):
    """The typical same-day add: the average per-game line of the best STREAM_FA_DEPTH healthy free agents,
    eligible at every slot (cached on D)."""
    if "_stream_add" in D.__dict__:
        return D._stream_add
    fas = [p for pid, v in D.vals.items() if v.get("status") in ("FREEAGENT", "WAIVERS")
           for p in [make_player(D, pid)] if p and not p["inj"]]
    top = sorted(fas, key=lambda p: -p["value"])[:STREAM_FA_DEPTH]
    D._stream_add = None if not top else {
        "id": "stream", "name": "Stream add", "team": "*", "pos": set().union(*SLOT_ELIG.values()), "eligible": "",
        "line": {c: sum(p["line"].get(c, 0.0) for p in top) / len(top) for c in top[0]["line"]},
        "avail": 1.0, "inj": "", "ret": "", "slot": "BE", "rank": 999, "status": "FREEAGENT",
        "value": sum(p["value"] for p in top) / len(top)}
    return D._stream_add


def measured_shares(D, before=None):
    """{team id: share of empty lineup slots filled by in-week roster changes} over the last STREAM_WEEKS completed
    matchup weeks that end before `before` (ISO date; default the data run's date), from
    snapshots/history/lineups/<date>.csv (all teams, saved before each day's games). Teams with too few measured
    days are left out (cached on D)."""
    cache = D.__dict__.setdefault("_measured", {})
    run = str((D.status or {}).get("run_ct") or "")[:10] or today_ct().isoformat()
    before = min(before or run, run)      # only weeks the saved lineups can cover (the trade horizon is later)
    if before in cache:
        return cache[before]
    hist = Path(getattr(D, "snap", "")) / "history" / "lineups"
    weeks = sorted((r for r in D.cal if r.get("end") and r["end"] < before), key=lambda r: r["start"])[-STREAM_WEEKS:]
    players, rosters = {}, {}

    def roster(day):
        if day not in rosters:
            rows = _rows(hist / f"{day}.csv")
            out = {}
            for r in rows:
                if r.get("slot") != "IR":
                    out.setdefault(r["team_id"], []).append(r["player_id"])
            rosters[day] = out if rows else None
        return rosters[day]

    def starts(ids, sp):
        ps = []
        for i in ids:
            if i not in players:
                players[i] = make_player(D, i)
            if players[i] and plays(D, players[i], sp):
                ps.append(players[i])
        return len(assign(ps, D.slots, lambda p: p["value"])[0])

    tot = {}
    for w in weeks:
        base = roster(w["start"])
        if not base:
            continue
        for sp in range(int(w["first_sp"]), int(w["last_sp"]) + 1):
            cur = roster(D.sp_dates.get(sp, ""))
            if not cur:
                continue
            for t, ids in base.items():
                b = starts(ids, sp)
                g = tot.setdefault(t, [0, 0, 0])
                g[0] += starts(cur.get(t, []), sp) - b
                g[1] += len(D.slots) - b
                g[2] += 1
    cache[before] = {t: max(0.0, min(STREAM_FILL_CAP, g / e)) if e else 0.0
                     for t, (g, e, n) in tot.items() if n >= STREAM_MIN_DAYS}
    return cache[before]


def stream_share(D, tid, sps=None):
    """Share of the lineup slots team `tid` leaves empty that it fills with same-day adds (measured_shares). Mike
    is not measured here: his own adds are planned explicitly, or follow self_fill under a fill strategy."""
    tid = str(tid or "")
    if not tid or tid == str(D.my_tid):
        return 0.0
    first = D.sp_dates.get(sps[0]) if sps else None
    return measured_shares(D, first).get(tid, 0.0)


def streaming(D, tid, sps):
    """(stream add, share) for team `tid` in `sps`, or None when it does not stream (or is Mike)."""
    share = stream_share(D, tid, sps)
    add = stream_add(D) if share > 0 else None
    return (add, share) if add else None


def self_fill(D, sps, include_first=False):
    """Mike's own future adds under a fill strategy (D.self_fill): his empty lineup slots get same-day adds at
    STREAM_FILL_CAP, at most fill_spots(D) a day (his unprotected active spots; keepers and the top
    FILL_PROTECT_TOP are never dropped). This week, today's adds are explicit moves, so the fills start on the
    second remaining day; a later week (the Next opponent forecast) passes include_first=True.
    Returns (stream, from_sp, max_per_day) or None."""
    if not getattr(D, "self_fill", False) or not sps or (len(sps) < 2 and not include_first):
        return None
    add = stream_add(D)
    n = fill_spots(D, D.sp_dates.get(sps[0]))
    return ((add, STREAM_FILL_CAP), sps[0] if include_first else sps[1], n) if add and n > 0 else None


def fill_spots(D, day=None):
    """Mike's active roster spots outside his protected players (relay.strategies.protected_set: keepers plus the
    FILL_PROTECT_TOP by season value, fewer in an approved championship week)."""
    from . import strategies as S   # lazy: strategies imports this module
    rows = [r for r in D.roster if r["team_id"] == D.my_tid]
    keep = set(S.protected_set(getattr(D, "snap", ""), D, rows, day))
    cap = sum(int(v) for k, v in (D.settings.get("lineup_slots") or {}).items() if k != "IR")
    return max(0, cap - sum(1 for r in rows if r["player_id"] in keep and r.get("slot") != "IR"))


def game_day(D, sp):
    """True when any NBA game is on scoring period sp."""
    days = D.__dict__.get("_game_days")
    if days is None:
        days = D._game_days = {s for s, _t in D.games}
    return sp in days


def with_stream(D, starters, stream, most=None):
    """Fill the slots `starters` leave empty (at most `most`) with the team's stream add at its share."""
    if not stream:
        return starters
    empty = len(D.slots) - len(starters)
    if most is not None:
        empty = min(empty, most)
    return list(starters) + [(dict(stream[0], share=stream[1]), "UT")] * max(0, empty)


def simulate(D, players, sps, key, bench_negative=False, stream=None, own=None):
    """Expected remaining totals and variances for one team. stream: (stream add, share) from streaming(), for an
    opponent; own: (stream, from_sp, most a day) from self_fill(), for Mike under a fill strategy."""
    mean = {c: 0.0 for c in COMPONENTS}
    var = {c: 0.0 for c in COMPONENTS}
    games = 0.0
    for sp in sps:
        d = D.sp_dates.get(sp, "")
        today = [p for p in players if p["slot"] != "IR" and avail_on(p, d) > 0 and plays(D, p, sp)]
        starters, _, _ = assign(today, D.slots, key, bench_negative)
        if stream and game_day(D, sp):
            starters = with_stream(D, starters, stream)
        if own and sp >= own[1] and game_day(D, sp):
            starters = with_stream(D, starters, own[0], own[2])
        for p, _slot in starters:
            a = avail_on(p, d) * p.get("share", 1.0)
            games += a
            for c in COMPONENTS:
                mean[c] += a * p["line"][c]
            for c, cv in GAME_CV.items():
                var[c] += a * (cv * p["line"][c]) ** 2
            dd = p["line"]["DD"]
            var["DD"] += a * dd * (1 - dd)
            for r, (m, att) in RATIO.items():
                pct = p["line"][m] / p["line"][att] if p["line"][att] else 0
                var[m + "|shot"] = var.get(m + "|shot", 0.0) + a * (SHOT_INFLATE ** 2) * p["line"][att] * pct * (1 - pct)
    return mean, var, games


def current_totals(D, tid):
    sc = D.scores.get(str(tid)) or {}
    cur = {c: 0.0 for c in COMPONENTS}
    for sid, val in sc.items():
        name = NAME_BY_ID.get(int(sid))
        if name and name in cur and val is not None:
            cur[name] = float(val)
    for r, (m, att) in RATIO.items():
        pct = sc.get(str(STAT_ID[r]))
        if pct and cur[m]:
            cur[att] = cur[m] / float(pct)
    return cur


def odds(cats, cur_m, cur_o, rm, vm, ro, vo):
    out = {}
    for c in cats:
        if c in RATIO:
            m, att = RATIO[c]
            Mm, Am = cur_m[m] + rm[m], cur_m[att] + rm[att]
            Mo, Ao = cur_o[m] + ro[m], cur_o[att] + ro[att]
            pm = Mm / Am if Am else 0.0
            po = Mo / Ao if Ao else 0.0
            sd = math.sqrt((vm.get(m + "|shot", 0) / Am ** 2 if Am else 0) + (vo.get(m + "|shot", 0) / Ao ** 2 if Ao else 0))
            diff = pm - po
            mine, theirs = pm, po
        else:
            mine, theirs = cur_m[c] + rm[c], cur_o[c] + ro[c]
            diff = mine - theirs
            sd = math.sqrt(vm.get(c, 0) + vo.get(c, 0))
        if sd < 1e-9:
            p = 1.0 if diff > 0 else (0.5 if diff == 0 else 0.0)
            w = 0.0
        else:
            p = Phi(diff / sd)
            w = phi(diff / sd) / sd
        out[c] = {"mine": mine, "theirs": theirs, "p": p, "w": w,
                  "att_m": (cur_m[RATIO[c][1]] + rm[RATIO[c][1]]) if c in RATIO else None}
    return out


def label(p):
    """Category status shown on the page. Cutoffs (Mike, 2026-10-24): only 85%+ is safe and only 15% or
    less is a likely loss, so a category like DD at 20% with days left stays in play."""
    return "safe" if p >= 0.85 else "favored" if p >= 0.6 else "toss-up" if p > 0.4 else "underdog" if p > 0.15 else "likely loss"


def matchup_value(p, O):
    """Expected category wins added per game by this player, given current odds O."""
    v = 0.0
    for c, o in O.items():
        if c in RATIO:
            m, att = RATIO[c]
            if o["att_m"]:
                v += o["w"] * (p["line"][m] - o["mine"] * p["line"][att]) / o["att_m"]
        else:
            v += o["w"] * p["line"].get(c, 0.0)
    return v * p["avail"]


def helps(p, O, top=3):
    parts = []
    for c, o in O.items():
        if c in RATIO:
            m, att = RATIO[c]
            x = o["w"] * (p["line"][m] - o["mine"] * p["line"][att]) / o["att_m"] if o["att_m"] else 0
        else:
            x = o["w"] * p["line"].get(c, 0.0)
        parts.append((x, c))
    parts.sort(reverse=True)
    return [c for x, c in parts[:top] if x > 0.002]


def roster_room(D, ir_moves):
    """(empty active roster spots now, ir_moves that fit in open IR slots).
    Active capacity is every non-IR lineup slot, bench included."""
    ls = D.settings.get("lineup_slots") or {}
    cap_active = sum(int(v) for k, v in ls.items() if k != "IR")
    cap_ir = int(ls.get("IR", 0))
    rows = [r for r in D.roster if r["team_id"] == D.my_tid]
    n_ir = sum(1 for r in rows if r.get("slot") == "IR")
    empty = max(0, cap_active - (len(rows) - n_ir))
    return empty, ir_moves[:max(0, cap_ir - n_ir)]


def outlook(D, mine, opp_sim, sps, key_m, cur_m, cur_o, bench_negative=False):
    rm, vm, gm = simulate(D, mine, sps, key_m, bench_negative, own=self_fill(D, sps))
    ro, vo, go = opp_sim
    return odds(D.cats, cur_m, cur_o, rm, vm, ro, vo), gm, go


# ---------------------------------------------------------------- IR activation
# ESPN (support.espn.com, read 2026-11-11): only players tagged Out, IR or IL may sit in an IR slot, and while a
# healthy player sits there ESPN refuses EVERY add. Activating him needs a free active roster spot.
# claude/engine/ir-activation-spec.md
IR_OK = {"OUT", "INJURY_RESERVE"}
SHORT_STASH_DAYS = 2   # an IR move whose return date is this close says the add into his spot is temporary


def ir_returns(D, day, sps=None):
    """My IR-slot players who must come off IR. {"now": [player], "returning": [(player, iso date)]}.
    now: ESPN no longer tags him OUT or INJURY_RESERVE, so he may not sit there. The tag alone decides: a return date
    that has arrived changes nothing while ESPN still says Out (Dec 31 2026: the brief said Darius Garland, tagged Out
    and due back that day, blocked every add). returning: still tagged out, with a return date up to the last day of
    this matchup (`sps`); the date is the first later day on or after it (tomorrow when it has already arrived).
    rosters.csv injury_status is NORMAL for every row, so it is never used; make_player reads valuations.csv."""
    d = day.isoformat() if hasattr(day, "isoformat") else str(day)
    later = sorted(D.sp_dates[sp] for sp in (sps or []) if D.sp_dates.get(sp, "") > d)
    now, returning = [], []
    for r in D.roster:
        if r["team_id"] != D.my_tid or r.get("slot") != "IR":
            continue
        p = make_player(D, r["player_id"], "IR")
        if not p:
            continue
        st = ((D.vals.get(p["id"]) or {}).get("injury_status") or "").upper()
        rd = p.get("ret") or ""
        if st not in IR_OK:
            now.append(p)
        elif rd and later and rd <= later[-1]:
            returning.append((p, next(x for x in later if x >= rd)))
    return {"now": now, "returning": returning}


def protected_ids(snap, D, day=None):
    """Keepers plus my top 10 by season value: never dropped (the strategy lab's helper, relay.strategies)."""
    from . import strategies as S   # lazy: strategies imports this module
    return set(S.protected_set(snap, D, S.real_rows(D), day))


def _act_rows(D, activate_ids=(), drop_ids=()):
    act, drops = {str(i) for i in activate_ids}, {str(i) for i in drop_ids}
    out = []
    for r in D.roster:
        if r["team_id"] != D.my_tid or r["player_id"] in drops:
            continue
        # keep acquisition_type and acquired_ct: a drafted player coming off IR is never the streaming spot
        out.append(dict(r, slot="BE") if r["player_id"] in act else dict(r))
    return out


def post_activation(D, activate_ids=(), drop_ids=()):
    """Data on the roster after moving `activate_ids` off IR (to the bench) and dropping `drop_ids`."""
    if not activate_ids and not drop_ids:
        return D
    return D.with_my_roster(_act_rows(D, activate_ids, drop_ids))


def _game_words(g):
    if not g:
        return None
    h, m = (int(x) for x in g["tip_ct"].split(":")[:2])
    tip = f"{(h - 1) % 12 + 1}:{m:02d} {'AM' if h < 12 else 'PM'}"
    return f"{'vs' if g.get('home_away') == 'home' else 'at'} {g['opp']} at {tip}"


def choose_drop(D, roster, player, ctx, protected, empty=0):
    """Best way to bring `player` (on IR in `roster`) back to the active roster over the days in ctx["sps"].
    Scores every active non-IR player outside `protected` by expected categories with `player` active and that
    player dropped (the same outlook as fills and moves) and picks the best. An empty active spot means no drop.
    Every candidate protected: blocked, with the best two options for Mike to choose from."""
    sps, key, opp_sim = ctx["sps"], ctx["key"], ctx["opp_sim"]
    cur_m, cur_o = ctx["cur_m"], ctx["cur_o"]

    def exp(r):
        O2, _, _ = outlook(D, r, opp_sim, sps, key, cur_m, cur_o, True)
        return sum(o["p"] for o in O2.values())

    base = exp(roster)
    d0 = D.sp_dates.get(sps[0], "") if sps else ""
    # a player due back is ranked by his availability on the return day (his flat status may still say OUT)
    on = [dict(p, slot="BE", avail=max(p["avail"], avail_on(p, d0))) if p["id"] == player["id"] else p
          for p in roster]
    if empty > 0:
        return {"drop": None, "gain": exp(on) - base, "blocked": False, "options": []}
    scored = sorted(((exp([q for q in on if q is not x]) - base, x) for x in on
                     if x["slot"] != "IR" and x["id"] != player["id"]), key=lambda t: -t[0])
    free = [(g, x) for g, x in scored if str(x["id"]) not in protected]
    if free:
        # ESPN will not drop a player whose game today has started
        can = [(g, x) for g, x in free if not started(D, x, sps[0])]
        if not can:
            return {"drop": None, "gain": None, "blocked": False, "locked": True, "options": []}
        return {"drop": can[0][1], "gain": can[0][0], "blocked": False, "options": []}
    return {"drop": None, "gain": None, "blocked": True, "options": scored[:2]}


def started(D, p, sp):
    """Has his game on scoring period `sp` tipped already? Only ever true on the real current day."""
    g = D.games.get((sp, p["team"]))
    now = datetime.now(CT)
    return bool(g and g.get("tip_ct") and D.sp_dates.get(sp) == now.date().isoformat()
                and g["tip_ct"][:5] <= now.strftime("%H:%M"))


# ESPN closes adds, drops and IR moves for the whole day when the day's FIRST game tips (roster_lock
# FIRSTGAME_SCORINGPERIOD); later ones count from tomorrow. Lineup slots still lock player by player. Dec 31 2026: the
# first tip was 12:00 PM CT, and the brief was still telling Mike at 12:40 to add players whose games were later.
EARLY_TIP = "17:30"     # a first tip before this comes ahead of (or on top of) the 5:13 PM pre-lock check


def roster_deadline(D, sp):
    """'HH:MM' CT when ESPN closes roster moves on scoring period `sp`; None without games or without that rule."""
    if (D.settings or {}).get("roster_lock") != "FIRSTGAME_SCORINGPERIOD":
        return None
    return min((g["tip_ct"][:5] for (s, _t), g in D.games.items() if s == sp and g.get("tip_ct")), default=None)


def roster_closed(D, sp, now=None):
    """Are roster moves closed for today? Only ever true on the real current day (see `started`)."""
    tip = roster_deadline(D, sp)
    now = now or datetime.now(CT)
    return bool(tip and D.sp_dates.get(sp) == now.date().isoformat() and tip <= now.strftime("%H:%M"))


def deadline_info(D, day, now=None):
    """{date, tip, closed, early, tomorrow: {date, tip, early} or None} for ISO `day`."""
    at = {d: sp for sp, d in D.sp_dates.items()}
    nxt = (date.fromisoformat(day) + timedelta(days=1)).isoformat()
    tip, tip2 = (roster_deadline(D, at.get(x)) for x in (day, nxt))
    return {"date": day, "tip": tip, "closed": roster_closed(D, at.get(day), now), "early": bool(tip and tip < EARLY_TIP),
            "tomorrow": {"date": nxt, "tip": tip2, "early": tip2 < EARLY_TIP} if tip2 else None}


def _starters(D, roster, sp, key):
    return assign([p for p in roster if p["slot"] != "IR" and p["avail"] > 0 and plays(D, p, sp)], D.slots, key, True)[0]


def _starters_with_adds(D, roster, sp, key, empty, protected, fill):
    """How many lineup slots today's adds could fill from this roster. Room for adds: the empty roster spots, plus
    the droppable players with no game today (a fill strategy) or one streaming spot (the one-spot plans)."""
    idle = [p for p in roster if p["slot"] != "IR" and str(p["id"]) not in protected
            and not (p["avail"] > 0 and plays(D, p, sp))]
    room = max(0, empty) + (len(idle) if fill else 1)
    pool = [p for pid, v in D.vals.items() if v.get("status") in FREE for p in [make_player(D, pid)] if p]
    pool = sorted((p for p in pool if p["avail"] > 0 and plays(D, p, sp) and not started(D, p, sp)), key=key, reverse=True)
    roster = list(roster)
    n = len(_starters(D, roster, sp, key))
    while room > 0 and n < len(D.slots):
        x = next((x for x in pool if len(_starters(D, roster + [x], sp, key)) > n), None)
        if x is None:
            break
        pool.remove(x)
        roster.append(x)
        n, room = n + 1, room - 1
    return n


def plan_activations(D, snap, today, ctx=None, protected=None, fill=None):
    """Healthy players stuck on IR today, each with the drop that frees his spot. Returns (activations, D after,
    ctx after). Activations are applied in order on the roster left by the ones before. A blocked one (every
    possible drop is protected) changes nothing and blocks adds until Mike chooses.

    A player with no game left today can wait (`hold`): the only reason to bring him back is that ESPN blocks adds
    until he leaves IR. So he is held, and no add is made, unless activating him and then adding fills more lineup
    slots today than leaving the roster alone. Dec 25 2026: the brief said to drop three players with games that night
    for Zion Williamson, Anthony Davis and Jamison Battle, who were all off. fill: today's adds can use every idle
    unprotected player (default: whether D follows a fill strategy)."""
    ctx = ctx or _context(D, today)
    if not ctx or not ctx["sps"]:
        return [], D, ctx
    need = ir_returns(D, today, ctx["sps"])["now"]
    if not need or roster_closed(D, ctx["sps"][0]):      # after the day's first tip nobody can leave IR today
        return [], D, ctx
    protected = {str(i) for i in (protected if protected is not None else protected_ids(snap, D))}
    fill = getattr(D, "self_fill", False) if fill is None else fill
    O, sp0, empty0 = ctx["O"], ctx["sps"][0], roster_room(D, [])[0]
    status = lambda p: ((D.vals.get(p["id"]) or {}).get("injury_status") or "").upper()  # noqa: E731

    def entry(p, **kw):
        g = D.games.get((sp0, p["team"]))
        a = {"player": _pinfo(p, O, game=g), "drop": None, "gain": None, "plays_today": bool(g),
             "tip": g["tip_ct"] if g else None, "game": _game_words(g), "blocked": False, "options": [],
             "status": status(p), "return_date": p.get("ret") or ""}
        a["reason"] = ("ESPN shows him " + (a["status"].replace("_", " ").lower() or "active") +
                       (f" (return date {a['return_date']})" if a["return_date"] else "") +
                       ", so he cannot stay on IR, and ESPN blocks every add until he leaves it.")
        return dict(a, **kw)

    def bring_back(players):
        """(entries, roster, empty spots, activated ids, dropped ids, players no drop is possible for today)"""
        roster, empty, acts, act_ids, drop_ids, stuck = list(ctx["mine"]), empty0, [], [], [], []
        for p in players:
            ch = choose_drop(D, roster, p, ctx, protected, empty)
            if ch.get("locked"):
                stuck.append(p)
                continue
            acts.append(entry(p, drop=_pinfo(ch["drop"], O) if ch["drop"] else None,
                              gain=None if ch["gain"] is None else round(ch["gain"], 3), blocked=ch["blocked"],
                              options=[dict(_pinfo(x, O), gain=round(gn, 3)) for gn, x in ch["options"]]))
            if ch["blocked"]:
                continue
            roster = [dict(q, slot="BE") if q["id"] == p["id"] else q for q in roster if q is not ch["drop"]]
            act_ids.append(p["id"])
            if ch["drop"]:
                drop_ids.append(ch["drop"]["id"])
            else:
                empty -= 1
        return acts, roster, empty, act_ids, drop_ids, stuck

    can_play = [p for p in need if plays(D, p, sp0) and not started(D, p, sp0)
                and max(p["avail"], avail_on(p, D.sp_dates.get(sp0, ""))) > 0]
    waiting = [p for p in need if p not in can_play]
    now_ = bring_back(can_play)
    best, held = now_, waiting + now_[5]
    if held and not now_[5] and not any(a["blocked"] for a in now_[0]):
        everyone = bring_back(can_play + waiting)
        blocked = any(a["blocked"] for a in everyone[0])      # someone would stay on IR: still no adds, so no gain
        if not everyone[5] and not blocked and \
                _starters_with_adds(D, everyone[1], sp0, ctx["key"], everyone[2], protected, fill) > \
                len(_starters(D, now_[1], sp0, ctx["key"])):
            best, held = everyone, []
    acts, _roster, _empty, act_ids, drop_ids, _stuck = best
    acts = acts + [entry(p, hold=True) for p in held]
    if not act_ids:
        return acts, D, ctx
    D2 = post_activation(D, act_ids, drop_ids)
    return acts, D2, _context(D2, today)


def returns_later(D, snap, today, sps, stream_days=None, protected=None, players=None, add_ids=()):
    """IR players due back on a later day of this matchup, each with the drop to make that morning, picked on that
    day's roster: today's open-spot adds (`add_ids`) kept, the players going to IR today on IR, and the streaming
    spot held by the plan's player that day. `players`: extra [(player, date)] for short IR stashes recommended
    today. Returns [{player, date, drop, gain, blocked, options}]."""
    irs = ir_returns(D, today, sps)
    # held on IR today (plan_activations): he comes back on the next day he plays, or the next day at the latest
    later = [(sp, D.sp_dates[sp]) for sp in sps if D.sp_dates.get(sp, "") > today.isoformat()]
    held = [(p, next((d for sp, d in later if plays(D, p, sp)), later[0][1])) for p in irs["now"]] if later else []
    held_ids = {p["id"] for p, _d in held}
    found = irs["returning"] + held + list(players or [])
    if not found:
        return []
    protected = {str(i) for i in (protected if protected is not None else protected_ids(snap, D))}
    occ = {d["date"]: d.get("id") for d in (stream_days or [])}
    occ_now = None
    if stream_days:
        d0 = stream_days[0]
        occ_now = d0.get("drop_id") if d0.get("swap") else d0.get("id")
    out, back, gone = [], {}, set()       # who is back and who was dropped for him by then: one drop is used once
    for p, when in sorted(found, key=lambda t: t[1]):
        c = _context(D, date.fromisoformat(when))
        if not c or not c["sps"]:
            continue
        stash = {str(q["id"]) for q, _w in (players or [])}
        roster = [dict(q, slot="IR") if str(q["id"]) in stash else q for q in c["mine"]]
        for pid in add_ids:
            x = make_player(D, pid)
            if x and not any(q["id"] == x["id"] for q in roster):
                roster.append(x)
        holder = occ.get(when)
        if occ_now and holder and holder != occ_now:
            roster = [q for q in roster if q["id"] != occ_now]
            x = make_player(D, holder)
            if x and not any(q["id"] == holder for q in roster):
                roster.append(x)
        roster = [dict(q, slot="BE", avail=max(q["avail"], avail_on(q, when))) if q["id"] in back else q
                  for q in roster if q["id"] not in gone]
        cap_active = sum(int(v) for k, v in (D.settings.get("lineup_slots") or {}).items() if k != "IR")
        empty = max(0, cap_active - sum(1 for q in roster if q["slot"] != "IR"))
        ch = choose_drop(D, roster, p, c, protected, empty)
        if ch["blocked"] and p["id"] in held_ids:
            continue                          # today's action already asks Mike to choose
        if not ch["blocked"]:
            back[p["id"]] = when
            if ch["drop"]:
                gone.add(ch["drop"]["id"])
        out.append({"player": _pinfo(p, c["O"]), "date": when, "drop": _pinfo(ch["drop"], c["O"]) if ch["drop"] else None,
                    "gain": None if ch["gain"] is None else round(ch["gain"], 3), "blocked": ch["blocked"],
                    "options": [dict(_pinfo(x, c["O"]), gain=round(g, 3)) for g, x in ch["options"]]})
    return out


def returns_after(snap, today, add_ids=(), drop_ids=(), ir_ids=(), activate_ids=(), activate_drop_ids=(),
                  protected=None):
    """IR returns later this matchup, planned on the roster after an active strategy's moves today (its IR
    activations, adds, drops and IR moves). Under fill_all build()'s `ir_returns_later` is planned on the `current`
    plan's roster, which the brief no longer follows, so the brief asks here instead (spec items 5 and 6).
    Returns [{player, date, drop, gain, blocked, options, short}]; `short` marks a player moved to IR today who is
    due back within SHORT_STASH_DAYS (the IR action says the stash is temporary)."""
    D = post_activation(Data(snap).set_day(today), activate_ids, activate_drop_ids)
    ctx = _context(D, today)
    if not ctx or not ctx["sps"]:
        return []
    drops, to_ir = {str(i) for i in drop_ids}, {str(i) for i in ir_ids}
    rows = [dict(r, slot="IR") if r["player_id"] in to_ir else dict(r) for r in D.roster
            if r["team_id"] == D.my_tid and r["player_id"] not in drops]
    D2 = D.with_my_roster(rows)
    soon = (today + timedelta(days=SHORT_STASH_DAYS)).isoformat()
    out = returns_later(D2, snap, today, ctx["sps"], None, protected, add_ids=[str(a) for a in add_ids])
    for r in out:
        r["short"] = str(r["player"]["id"]) in to_ir and r["date"] <= soon
    return out


# ---------------------------------------------------------------- main
def _context(D, today):
    """Everything the lineup and move search share: period, both rosters, scores, the opponent's simulated
    week and the matchup-weighted ordering key. None if no matchup period covers `today`."""
    mp, sps, prow = current_period(D, today)
    if mp is None:
        return None
    opp = opponent(D, mp)
    mine = team_players(D, D.my_tid)
    theirs = team_players(D, opp) if opp else []
    cur_m, cur_o = current_totals(D, D.my_tid), current_totals(D, opp)
    # opponent: starts its best players by generic value every day, and streams into empty slots at its measured share
    opp_sim = simulate(D, theirs, sps, lambda p: p["value"], stream=streaming(D, opp, sps))
    # pass 1: generic ordering -> odds -> weights; pass 2: matchup ordering
    O, gm, go = outlook(D, mine, opp_sim, sps, lambda p: p["value"], cur_m, cur_o)
    key = lambda p: matchup_value(p, O)  # noqa: E731
    O, gm, go = outlook(D, mine, opp_sim, sps, key, cur_m, cur_o, True)
    key = lambda p: matchup_value(p, O)  # noqa: E731
    return dict(mp=mp, sps=sps, prow=prow, opp=opp, mine=mine, theirs=theirs, cur_m=cur_m, cur_o=cur_o,
                opp_sim=opp_sim, O=O, gm=gm, go=go, key=key)


def due_back(D, roster, sp0):
    """Players ESPN still tags Out whose listed return date is today and whose game has not started. They are not
    counted on, but 45% of them played (114 of 253, Oct 20 to Dec 30 2026), so the brief says to check them."""
    return [p for p in roster if (p.get("inj") or "").upper() == "OUT" and p.get("ret") == D.sp_dates.get(sp0)
            and plays(D, p, sp0) and not started(D, p, sp0)]


def _lineup(D, roster, sp0, key, O, bench_ids=()):
    """Best lineup for one day from `roster` (IR players stay on IR). bench_ids: players a strategy sits today
    (shown on the bench as hurting close categories)."""
    lineup = {"scoring_period": sp0, "date": D.sp_dates.get(sp0) if sp0 else None,
              "starters": [], "bench": [], "no_game": [], "ir": [], "open_slots": 0}
    if not sp0:
        return lineup
    active = [p for p in roster if p["slot"] != "IR"]
    sit = {str(i) for i in bench_ids}
    playing = [p for p in active if plays(D, p, sp0) and p["avail"] > 0]
    st, be, free = assign([p for p in playing if str(p["id"]) not in sit], D.slots, key, True)
    be = be + [(p, "negative") for p in playing if str(p["id"]) in sit]
    lineup["open_slots"] = len(free)
    for p, slot in st:
        g = D.games[(sp0, p["team"])]
        lineup["starters"].append(_pinfo(p, O, slot=slot, game=g, mv=key(p)))
    for p, why in be:
        g = D.games[(sp0, p["team"])]
        lineup["bench"].append(_pinfo(p, O, game=g, mv=key(p), why=why))
    for p in active:
        if p not in playing:
            why = "out" if p["avail"] == 0 else "no game"
            lineup["no_game"].append(_pinfo(p, O, why=why))
    lineup["ir"] = [_pinfo(p, O) for p in roster if p["slot"] == "IR"]
    lineup["due_back"] = [dict(_pinfo(p, O, game=g), game=_game_words(g))
                          for p in due_back(D, roster, sp0) for g in [D.games[(sp0, p["team"])]]]
    return lineup


def _roster_after(D, mine, add_ids=(), drop_ids=(), ir_ids=()):
    drop_ids, ir_ids = {str(i) for i in drop_ids}, {str(i) for i in ir_ids}
    roster = []
    for p in mine:
        if str(p["id"]) in drop_ids:
            continue
        if str(p["id"]) in ir_ids:
            p = dict(p, slot="IR")
        roster.append(p)
    have = {str(p["id"]) for p in roster}
    for pid in add_ids:
        x = make_player(D, str(pid))
        if x and str(x["id"]) not in have:
            roster.append(x)
            have.add(str(x["id"]))
    return roster


def lineup_after(snap, today, add_ids=(), drop_ids=(), ir_ids=(), bench_ids=(), activate_ids=(),
                 activate_drop_ids=()):
    """Today's lineup after the moves the brief recommends (players moved off IR, added, dropped or moved to IR),
    so the page's lineup card shows the same players as its actions. None if it cannot be built.
    activate_ids / activate_drop_ids: today's IR activations and the drops that make room for them (applied first,
    the same post-activation roster build() uses)."""
    D = post_activation(Data(snap).set_day(today), activate_ids, activate_drop_ids)
    ctx = _context(D, today)
    if not ctx or not ctx["sps"]:
        return None
    roster = _roster_after(D, ctx["mine"], add_ids, drop_ids, ir_ids)
    return _lineup(D, roster, ctx["sps"][0], ctx["key"], ctx["O"], bench_ids)


def coverage_after(snap, today, add_ids=(), drop_ids=(), ir_ids=(), current_streamer=None, streamer_by_date=None,
                   activate_ids=(), activate_drop_ids=(), returns=()):
    """Day-by-day slot coverage for the rest of the matchup on the roster the brief recommends: today's IR
    activations, IR moves and open-spot adds kept all week, and the streaming spot held by the plan's player for
    each date (`streamer_by_date`: date -> player id or None, replacing `current_streamer`). `returns`: IR players
    due back later this matchup, [{id, date, drop_id}]; from that date he is active and drop_id is gone. Today's
    row uses the same availability rule as the lineup card, so the two always agree. Returns [{date, my_starters,
    my_open_slots, my_no_slot, starters}] or None."""
    D = post_activation(Data(snap).set_day(today), activate_ids, activate_drop_ids)
    ctx = _context(D, today)
    if not ctx or not ctx["sps"]:
        return None
    base = _roster_after(D, ctx["mine"], add_ids, drop_ids, ir_ids)
    cur = str(current_streamer) if current_streamer else None
    by_date = {k: (str(v) if v else None) for k, v in (streamer_by_date or {}).items()}
    key, out = ctx["key"], []
    for i, sp in enumerate(ctx["sps"]):
        d = D.sp_dates[sp]
        roster = base
        if d in by_date:
            occ = by_date[d]
            roster = [p for p in base if str(p["id"]) != cur]
            if occ and occ not in {str(p["id"]) for p in roster}:
                x = make_player(D, occ)
                if x:
                    roster.append(x)
        for r in returns or ():
            if d >= r["date"]:
                gone = str(r.get("drop_id") or "")
                roster = [dict(p, slot="BE", avail=max(p["avail"], avail_on(p, d))) if str(p["id"]) == str(r["id"])
                          else p for p in roster if str(p["id"]) != gone]
        active = [p for p in roster if p["slot"] != "IR"]
        if i == 0:
            playing = [p for p in active if plays(D, p, sp) and p["avail"] > 0]
        else:
            playing = [p for p in active if plays(D, p, sp) and avail_on(p, d) > 0]
        st, be, free = assign(playing, D.slots, key, True)
        out.append({"date": d, "my_starters": len(st), "my_open_slots": free,
                    "my_no_slot": [p["name"] for p, w in be if w == "no_slot"],
                    "starters": [{"name": p["name"], "slot": s} for p, s in st]})
    return out


def build(snap, today=None, n_fa=60, n_moves=5, max_fills=4, D=None, with_trades=True, protected=None):
    """D: a prebuilt Data (the strategy lab passes one with a paper roster). with_trades=False skips the
    league-wide trade search, which changes nothing in the lineup, moves or stream plan. protected: player ids an
    IR activation may never drop (default: keepers plus the top 10, relay.strategies.protected_set).

    A healthy player in an IR slot blocks every add in ESPN, so he comes off IR first (plan_activations) and
    everything below (lineup, fills, moves, week plan, next opponent, trades) is built on the roster after it."""
    today = today or today_ct()
    D = (D or Data(snap)).set_day(today)
    ctx = _context(D, today)
    if ctx is None:
        return {"error": "no matchup period found", "date": today.isoformat()}
    if protected is None and ir_returns(D, today, ctx["sps"])["now"]:
        protected = protected_ids(snap, D, today)
    acts, D, ctx = plan_activations(D, snap, today, ctx, protected)
    closed = bool(ctx["sps"]) and roster_closed(D, ctx["sps"][0])
    adds_blocked = closed or any(a["blocked"] or a.get("hold") for a in acts)
    mp, sps, prow, opp = ctx["mp"], ctx["sps"], ctx["prow"], ctx["opp"]
    mine, theirs, cur_m, cur_o = ctx["mine"], ctx["theirs"], ctx["cur_m"], ctx["cur_o"]
    opp_sim, O, gm, go, key = ctx["opp_sim"], ctx["O"], ctx["gm"], ctx["go"], ctx["key"]
    in_progress = any(cur_m.values()) or any(cur_o.values())
    base_exp = sum(o["p"] for o in O.values())

    # today's lineup (first remaining day)
    sp0 = sps[0] if sps else None
    lineup = _lineup(D, mine, sp0, key, O)

    # moves: add a free agent, drop a non-core player
    droppable = [p for p in mine if p["slot"] != "IR" and p["rank"] > 100]
    droppable.sort(key=lambda p: (p["value"]))
    drops = droppable[:3]
    ir_moves = [] if closed else [p for p in mine if p["slot"] != "IR" and p["avail"] == 0]
    fa = [make_player(D, pid) for pid, v in D.vals.items() if v.get("status") in ("FREEAGENT", "WAIVERS")]
    fa = [p for p in fa if p and p["avail"] > 0 and any(plays(D, p, sp) for sp in sps)]
    fa.sort(key=lambda p: -key(p) * sum(1 for sp in sps if plays(D, p, sp)))
    fa = fa[:n_fa]

    def games_left(x):
        return sum(1 for sp in sps if plays(D, x, sp))

    def move_info(x, gain, drop=None):
        m = {"add": _pinfo(x, O, mv=key(x)), "gain": round(gain, 3), "games_left": games_left(x),
             "plays_today": bool(sp0 and plays(D, x, sp0)), "helps": helps(x, O)}
        if drop is not None:
            m["drop"] = _pinfo(drop, O, mv=key(drop))
        return m

    # fills: open roster spots (empty now, then any opened by IR moves), one
    # greedy pick at a time so each add accounts for the ones before it
    empty, ir_room = roster_room(D, ir_moves)
    spots = ([None] * empty + list(ir_room))[:max_fills]
    fills, fill_alts = [], []
    roster_f, base_f, pool = list(mine), base_exp, list(fa)
    for via_ir in spots:
        scored = []
        ids_f = [p["id"] for p in roster_f]
        for x in pool:
            if cap_problems(D, ids_f, ids_f + [x["id"]]):
                continue                 # ESPN refuses it: one more than the league allows at his default position
            O2, _, _ = outlook(D, roster_f + [x], opp_sim, sps, key, cur_m, cur_o, True)
            scored.append((sum(o["p"] for o in O2.values()) - base_f, x))
        scored.sort(key=lambda t: -t[0])
        if not scored or scored[0][0] <= 0.005:
            break
        gain, x = scored[0]
        f = move_info(x, gain)
        f["after_ir_move"] = via_ir["name"] if via_ir else None
        fills.append(f)
        if not fill_alts:
            fill_alts = [move_info(y, g) for g, y in scored[1:1 + n_moves] if g > 0.005]
        roster_f.append(x)
        base_f += gain
        pool.remove(x)
    if adds_blocked:          # ESPN refuses every add until the healthy IR player is activated
        fills, fill_alts = [], []
    fill_ids = {f["add"]["id"] for f in fills}
    fa = [x for x in fa if x["id"] not in fill_ids]

    moves = []
    for x in fa:
        best = None
        for d in drops:
            roster2 = [p for p in mine if p is not d] + [x]
            if cap_problems(D, [p["id"] for p in mine], [p["id"] for p in roster2]):
                continue
            O2, _, _ = outlook(D, roster2, opp_sim, sps, key, cur_m, cur_o, True)
            gain = sum(o["p"] for o in O2.values()) - base_exp
            if best is None or gain > best[0]:
                best = (gain, d)
        if best and best[0] > 0.01:
            moves.append(move_info(x, best[0], drop=best[1]))
    moves.sort(key=lambda m: -m["gain"])
    # keep one move per drop candidate at the top, then the rest as alternatives
    chosen, used = [], set()
    for m in moves:
        if m["drop"]["id"] not in used:
            chosen.append(m)
            used.add(m["drop"]["id"])
        if len(chosen) >= len(drops):
            break
    alternatives = [m for m in moves if m not in chosen][:n_moves]
    if adds_blocked:
        chosen, alternatives = [], []

    cats = []
    for c in D.cats:
        o = O[c]
        cats.append({"cat": c, "mine": _r(o["mine"], c), "theirs": _r(o["theirs"], c),
                     "now_mine": _r(_now(cur_m, c), c), "now_theirs": _r(_now(cur_o, c), c),
                     "p": round(o["p"], 3), "label": label(o["p"]), "weight": round(o["w"], 5),
                     "att_mine": round(o["att_m"], 1) if o["att_m"] else None})

    result = {
        "generated_ct": datetime.now(CT).isoformat(timespec="minutes"),
        "data_run_ct": D.status.get("run_ct"),
        "date": today.isoformat(),
        "matchup_period": mp,
        "period": {"start": prow["start"], "end": prow["end"], "source": prow.get("source"),
                   "days_left": len(sps), "playoffs": prow.get("playoffs") in ("True", True)},
        "in_progress": in_progress,
        "me": {"team_id": D.my_tid, "name": D.teams.get(D.my_tid, {}).get("name")},
        "opponent": {"team_id": opp, "name": D.teams.get(str(opp), {}).get("name"),
                     "owners": D.teams.get(str(opp), {}).get("owners")},
        "expected_cats": round(base_exp, 2),
        "player_games_left": {"mine": round(gm, 1), "theirs": round(go, 1)},
        "categories": cats,
        "lineup": lineup,
        "roster_room": {"empty": empty, "via_ir": [p["name"] for p in ir_room]},
        "fills": fills,
        "fill_alternatives": fill_alts,
        "moves": chosen,
        "alternatives": alternatives,
        "ir_moves": [_pinfo(p, O) for p in ir_moves],
        "opp_injuries": [_pinfo(p, O) for p in theirs if p["inj"]],
        "ir_activations": acts,
        "adds_blocked": adds_blocked,
        "roster_deadline": deadline_info(D, today.isoformat()),
    }
    # day-by-day plan for the whole matchup (coverage, streaming spot, trades); advisory,
    # so a failure here must never cost the daily brief
    try:
        from . import weekplan
        result["week_plan"] = weekplan.plan(snap, today, D, with_trades=with_trades)
    except Exception as e:  # noqa: BLE001
        result["week_plan"] = {"error": f"{type(e).__name__}: {e}"}
    # IR players due back later this matchup (and short IR stashes made today): the drop to make that morning
    try:
        wp = result["week_plan"]
        days = ((wp.get("stream_plan") or {}).get("plans") or {}).get("daily", {}).get("days") \
            if not wp.get("error") else None
        short = []
        end = D.sp_dates.get(sps[-1], "") if sps else ""
        soon = (today + timedelta(days=SHORT_STASH_DAYS)).isoformat()
        moved = {p["id"] for p in ir_room}
        for p in ir_moves:
            rd = p.get("ret") or ""
            if p["id"] in moved and rd and rd <= soon and rd <= end:
                later = sorted(D.sp_dates[sp] for sp in sps if D.sp_dates[sp] >= max(rd, today.isoformat())
                               and D.sp_dates[sp] > today.isoformat())
                if later:
                    short.append((p, later[0]))
        rl = returns_later(D, snap, today, sps, days, protected, players=short,
                           add_ids=[f["add"]["id"] for f in fills])
        short_ids = {p["id"] for p, _w in short}
        result["ir_returns_later"] = [r for r in rl if r["player"]["id"] not in short_ids]
        by = {r["player"]["id"]: r for r in rl}
        for m in result["ir_moves"]:
            r = by.get(m["id"])
            if r and m["id"] in short_ids:
                m["return"] = {"date": r["date"], "drop": r["drop"], "blocked": r["blocked"]}
    except Exception as e:  # noqa: BLE001  advisory; never lose the daily brief
        result["ir_returns_later"] = []
        result["ir_returns_error"] = f"{type(e).__name__}: {e}"
    return result


def _now(cur, c):
    if c in RATIO:
        m, att = RATIO[c]
        return cur[m] / cur[att] if cur[att] else None
    return cur.get(c)


def _r(x, c):
    if x is None:
        return None
    return round(x, 3) if c in RATIO else round(x, 1)


def _pinfo(p, O, slot=None, game=None, mv=None, why=None):
    d = {"id": p["id"], "name": p["name"], "team": p["team"], "pos": p["eligible"], "inj": p["inj"],
         "rank": p["rank"]}
    if p.get("play", 1.0) < 0.999:
        d["play"] = round(p["play"], 2)   # share of healthy team games he played lately (relay.matchup.play_rates)
    if slot:
        d["slot"] = slot
    if game:
        d["opp"] = game["opp"]
        d["tip"] = game["tip_ct"]
        d["home_away"] = game["home_away"]
    if mv is not None:
        d["matchup_value"] = round(mv, 4)
    if why:
        d["why"] = why
    line = p["line"]
    d["line"] = {k: round(line[k], 2) for k in ("PTS", "REB", "AST", "STL", "BLK", "3PM", "DD")}
    d["helps"] = helps(p, O)
    return d


if __name__ == "__main__":
    import sys
    snap = sys.argv[1] if len(sys.argv) > 1 else "snapshots"
    day = date.fromisoformat(sys.argv[2]) if len(sys.argv) > 2 else None
    print(json.dumps(build(snap, day), indent=2))
