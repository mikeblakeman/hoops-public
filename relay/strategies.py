"""Roster strategies for the strategy lab (claude/engine/strategy-lab-spec.md, section 2).

Each strategy is one function decide(ctx, roster, protected, day) that returns today's moves for its paper team:
    {"ir": [ids], "adds": [ids], "drops": [ids], "bench": [ids], "notes": [...]}
(two_spots also returns "spot_b", schedule_stack "stacked").

`ctx` (Ctx below) gives the engine's view of the paper team: relay.matchup.Data with the paper roster swapped in
(the engine is not forked), the matchup context and, for `current`, the full brief_data the brief itself reads.
A decision reads only the snapshot directory it is given; relay/lab.py hands it a view of the snapshot that hides
every history file dated on or after the decision date.

Protected players (keepers plus the top 10 by season value in the Monday snapshot) are never dropped: decide()
filters them out here, and relay/lab.py refuses them again when it applies the moves.
"""
from pathlib import Path

from . import matchup as MU
from . import moves as MV
from . import weekplan as WP

ORDER = ["current", "fill_all", "smart_fill", "two_spots", "schedule_stack", "hold"]
CONTROL = "current"
REFERENCE = {"hold"}
INFO = {
    # the id stays "current" (strategy.json, lab state files); the label no longer says Current, because since the
    # Nov 23 switch to fill_all it is the previous plan, not what the brief recommends
    "current": ("One streaming spot", "Week planner streams one spot almost daily (the brief's plan until Nov 23)",
                "About 1 add a day"),
    "fill_all": ("Fill every slot", "Fill every open lineup slot daily with the best free agent who plays",
                 "2 to 5 adds a day"),
    "smart_fill": ("Smart fill", "Fill open slots only when an add gains 0.02+ expected categories; protect close "
                                 "percentages late in the week", "1 to 3 adds a day"),
    "two_spots": ("Two streaming spots", "One streaming spot plus a second spot planned the same way",
                  "About 2 adds a day"),
    "schedule_stack": ("Monday schedule stack", "Monday: swap holds for free agents with the most games, then hold",
                       "1 to 3 adds a week"),
    "hold": ("Hold (reference)", "IR moves and open-spot fills only, no swaps", "Under 1 add a week"),
}
SMART_MIN_GAIN = 0.02
BACKUPS = 3        # next-best free agents kept with every fill add (the brief shows them as backups)
STACK_EDGE = 0.15
VOLUME = {"FG%": 10.0, "FT%": 4.0, "3PT%": 5.0}   # attempts per game that make a "volume shooter"
B_STAMP = "0000-00-00T00:00"                     # spot B adds never look like the newest pickup (spot A)


class Ctx:
    """The paper team's view of one decision day. `roster`: list of {player_id, slot, acquisition_type,
    acquired_ct}; `free_ids`: players it dropped (back in its own pool); `scores`: its matchup totals so far
    (component dict) or None to use the snapshot's; `state`: the strategy's lab state (read only)."""

    def __init__(self, snap, day, roster, free_ids=(), scores=None, state=None):
        self.snap, self.day = Path(snap), day
        self.roster, self.free_ids, self.scores = roster, tuple(free_ids), scores
        self.state = state or {}
        self._D = self._bd = self._c = None

    def data(self):
        if self._D is None:
            self._D = MU.Data(self.snap, my_roster=self.roster, my_scores=self.scores,
                              free_ids=self.free_ids).set_day(self.day)
        return self._D

    def build(self):
        """brief_data for the paper team, built exactly as the data run builds it (no trade search)."""
        if self._bd is None:
            self._bd = MU.build(self.snap, self.day, D=self.data(), with_trades=False)
        return self._bd

    def context(self):
        if self._c is None:
            self._c = MU._context(self.data(), self.day)
        return self._c


def _ids(xs):
    out = []
    for x in xs:
        i = str(x["id"] if isinstance(x, dict) else x)
        if i and i not in out:
            out.append(i)
    return out


def _id(x):
    return None if x is None else str(x["id"] if isinstance(x, dict) else x)


def result(ir=(), adds=(), drops=(), bench=(), notes=(), pairs=None, **extra):
    """pairs: [(add, drop or None)] in the order the moves are made, so the brief can say "Add X, drop Y".
    When pairs is given, adds and drops come from it."""
    if pairs is not None:
        pairs = [[_id(a), _id(d)] for a, d in pairs]
        adds, drops = [a for a, _ in pairs], [d for _, d in pairs if d]
    return dict({"ir": _ids(ir), "adds": _ids(adds), "drops": _ids(drops), "bench": _ids(bench),
                 "notes": list(notes), "pairs": pairs if pairs is not None else [[a, None] for a in _ids(adds)]},
                **extra)


def caps(D):
    ls = D.settings.get("lineup_slots") or {}
    return sum(int(v) for k, v in ls.items() if k != "IR"), int(ls.get("IR", 0))


def ir_candidates(D, players):
    """Active players ESPN shows OUT (or suspended), in the engine's order. IR is legal only for them."""
    return [p for p in players if p["slot"] != "IR" and (p.get("inj") or "").upper() in MU.HARD_OUT]


def churnable(players, protected):
    return [p for p in players if p["slot"] != "IR" and str(p["id"]) not in protected]


def games_left(D, p, sps):
    return sum(1 for sp in sps if MU.plays(D, p, sp) and MU.avail_on(p, D.sp_dates.get(sp, "")) > 0)


def free_agents(D):
    return [p for pid, v in D.vals.items() if v.get("status") in MU.FREE for p in [MU.make_player(D, pid)] if p]


# ------------------------------------------------------------------ strategies
def current(ctx, roster, protected, day):
    """Exactly what the brief recommends: the brief's own move selection (relay.moves.select_moves) on the engine
    output for this paper roster."""
    bd = ctx.build()
    if bd.get("error"):
        return result(notes=[f"engine: {bd['error']}"])
    sel = MV.select_moves(bd, bd.get("week_plan") or {}, "daily")
    pairs = [(f["add"]["id"], None) for f in sel["fills"]] + [(m["add"]["id"], m["drop"]["id"]) for m in sel["top"]]
    if sel["step"] and sel["step"].get("id"):
        pairs.append((sel["step"]["id"], sel["step"].get("drop_id")))
    return result(sel["ir_ids"], notes=sel["text"], pairs=pairs)


def hold(ctx, roster, protected, day):
    """IR moves and open-spot fills only (reference: does streaming help at all?)."""
    bd = ctx.build()
    if bd.get("error"):
        return result(notes=[f"engine: {bd['error']}"])
    fills = bd.get("fills") or []
    return result([p["id"] for p in bd.get("ir_moves", [])], pairs=[(f["add"]["id"], None) for f in fills],
                  notes=[f"{p['name']} to IR" for p in bd.get("ir_moves", [])] +
                        [f"add {f['add']['name']}" for f in fills])


def _fill(ctx, protected, smart):
    D, c = ctx.data(), ctx.context()
    if not c or not c["sps"]:
        return result(notes=["no matchup day"])
    sps, key, sp0 = c["sps"], c["key"], c["sps"][0]
    cap_active, cap_ir = caps(D)
    mine = [dict(p) for p in c["mine"]]
    n_ir = sum(1 for p in mine if p["slot"] == "IR")
    # a player the activation rule just brought off IR (relay.matchup.ir_returns: return date today) stays active,
    # even while ESPN still lists him out; otherwise the brief says "off IR" and "to IR" for the same player
    keep = {str(i) for i in ctx.state.get("keep_active", ())}
    ir = [p for p in ir_candidates(D, mine) if str(p["id"]) not in keep][:max(0, cap_ir - n_ir)]
    for p in ir:
        p["slot"] = "IR"
    roster = list(mine)
    pool = sorted([p for p in free_agents(D) if p["avail"] > 0 and MU.plays(D, p, sp0)], key=key, reverse=True)
    adds, pairs, notes = [], [], [f"{p['name']} to IR" for p in ir]
    backups = {}   # add id -> next-best free agents for the same open slot (another manager can take the add first)

    def playing(r):
        return [p for p in r if p["slot"] != "IR" and p["avail"] > 0 and MU.plays(D, p, sp0)]

    def exp(r):
        O2, _, _ = MU.outlook(D, r, c["opp_sim"], sps, key, c["cur_m"], c["cur_o"], True)
        return sum(o["p"] for o in O2.values())

    base = exp(roster) if smart else 0.0
    for _ in range(10):
        st, _, free = MU.assign(playing(roster), D.slots, key, True)
        if not free:
            break
        need_drop = sum(1 for p in roster if p["slot"] != "IR") >= cap_active
        idle = [p for p in churnable(roster, protected) if not (p["avail"] > 0 and MU.plays(D, p, sp0))]
        idle.sort(key=lambda p: (games_left(D, p, sps), p["value"]))
        ids = [_id(p) for p in roster]

        def drop_for(x):
            """(legal, drop): the usual idle drop, but ESPN's default-position cap must hold after the move, so a
            sixth C needs an idle C going out (Dec 2 2026: Aday Mara for Draymond Green was refused)."""
            if not need_drop and not MU.cap_problems(D, ids, ids + [_id(x)]):
                return True, None
            for d in idle:
                if not MU.cap_problems(D, ids, [i for i in ids if i != _id(d)] + [_id(x)]):
                    return True, d
            return False, None

        # free agents who would actually take an open slot today and that ESPN would accept, best first
        fits = []
        for x in pool:
            if x in adds:
                continue
            st2, _, _ = MU.assign(playing(roster) + [x], D.slots, key, True)
            if len(st2) > len(st):
                ok, d = drop_for(x)
                if ok:
                    fits.append((x, d))
                    if len(fits) >= (8 if smart else 1 + 4 * BACKUPS):   # spares: later adds and other adds' backups
                        break
        if not fits:
            break

        def legal_with(y, d):
            after = [i for i in ids if d is None or i != _id(d)] + [_id(y)]
            return not MU.cap_problems(D, ids, after)

        if smart:
            scored = sorted(((exp([p for p in roster if p is not d] + [x]) - base, x, d) for x, d in fits),
                            key=lambda t: -t[0])
            gain, x, drop = scored[0]
            if gain < SMART_MIN_GAIN:
                notes.append(f"no add gains {SMART_MIN_GAIN:.2f}+ (best {x['name']} {gain:+.3f})")
                break
            base += gain
            alts = [y for _g, y, _d in scored[1:] if legal_with(y, drop)]
        else:
            x, drop = fits[0]
            alts = [y for y, _d in fits[1:] if legal_with(y, drop)]   # a backup goes in with the same drop
        r0 = [p for p in roster if p is not drop]
        backups[_id(x)] = [_id(y) for y in alts]
        roster = r0 + [x]
        adds.append(x)
        pairs.append((x, drop))
        notes.append(f"add {x['name']}" + (f" for {drop['name']}" if drop is not None else ""))

    bench = []
    if smart and len(sps) <= 2:
        bench, why = protect_percentages(D, c["O"], [p for p, _ in MU.assign(playing(roster), D.slots, key, True)[0]])
        notes += why
    # each add gets its own backups (best first, never another add or another add's backup), so every backup has
    # exactly one lineup card to swap in
    used = {_id(x) for x in adds}
    for a in [_id(x) for x in adds]:
        backups[a] = [b for b in backups.get(a, []) if b not in used][:BACKUPS]
        used |= set(backups[a])
    return result(ir, bench=bench, notes=notes, pairs=pairs, backups=backups)


def protect_percentages(D, O, starters):
    """Last 2 days: when every counting category is settled (85%+ or 15%-) and a percentage category is close
    (40 to 60%), bench volume shooters who would lower it."""
    counting = [c for c in O if c not in MU.RATIO]
    if not counting or any(0.15 < O[c]["p"] < 0.85 for c in counting):
        return [], []
    close = [c for c in O if c in MU.RATIO and 0.4 <= O[c]["p"] <= 0.6]
    bench, why = [], []
    for c in close:
        m, att = MU.RATIO[c]
        for p in starters:
            line = p["line"]
            if line[att] >= VOLUME[c] and line[m] < O[c]["mine"] * line[att] and p not in bench:
                bench.append(p)
                why.append(f"bench {p['name']} to protect {c}")
    return bench, why


def fill_all(ctx, roster, protected, day):
    return _fill(ctx, protected, smart=False)


def smart_fill(ctx, roster, protected, day):
    return _fill(ctx, protected, smart=True)


def two_spots(ctx, roster, protected, day):
    """`current` for spot A, plus spot B: the lowest-value churnable hold at the Monday reset, planned day by day
    by the same planner after spot A's plan is fixed (spot A's players are not candidates)."""
    a = current(ctx, roster, protected, day)
    bd = ctx.build()
    wp = bd.get("week_plan") or {}
    if bd.get("error") or wp.get("error") or not wp.get("stream_plan"):
        return dict(a, spot_b=ctx.state.get("spot_b"))
    D = ctx.data()
    X = WP.Extra(ctx.snap)
    S = WP.setup(D, X, day)
    if S is None:
        return dict(a, spot_b=ctx.state.get("spot_b"))
    sps, key_fn, active = S["sps"], S["key_fn"], S["active"]
    occ_a = WP.occupant_of(D, active)
    path_a = [d.get("id") for d in wp["stream_plan"]["plans"]["daily"]["days"]]
    occ_b = ctx.state.get("spot_b")
    b_player = next((p for p in active if p["id"] == occ_b), None)
    if b_player is None:
        occ_b = None
    held = {occ_a["id"] if occ_a else None, occ_b}
    if len(path_a) != len(sps):
        return dict(a, spot_b=occ_b)
    fa_pool = [p for p in (WP.mk(D, X, pid) for pid, v in D.vals.items() if v.get("status") in MU.FREE)
               if p and p["id"] not in set(path_a) and str(p["id"]) not in set(a["adds"])
               and any(WP.WP_avail(p, D, sp) for sp in sps)]
    names = {p["id"]: p for p in fa_pool + active}
    base = [p for p in active if p["id"] not in held and p["id"] not in set(a["drops"])]
    extras = {sp: [names[path_a[i]]] for i, sp in enumerate(sps) if path_a[i] in names}
    gain, _obj, top = WP.candidate_gains(D, sps, base, extras, key_fn, fa_pool + ([b_player] if b_player else []))
    path_b = WP.dp_path(sps, gain, top, occ_b, WP.SWAP_COST)
    days, prev = [], occ_b
    for i, sp in enumerate(sps):
        p = names.get(path_b[i])
        days.append({"date": D.sp_dates[sp], "id": path_b[i], "occupant": p["name"] if p else None,
                     "swap": path_b[i] != prev, "drop_id": prev, "drop": names[prev]["name"] if prev in names else None,
                     "day_gain": gain.get((path_b[i], sp), 0.0)})
        prev = path_b[i]
    d0 = MV.defer_idle_swap(days)[0]
    if not d0["swap"] or not d0.get("id"):
        return dict(a, spot_b=occ_b, notes=a["notes"] + ([f"spot B: wait, add {days[1]['occupant']} tomorrow"]
                                                         if d0.get("deferred_to") else []))
    drops = a["drops"] + ([d0["drop_id"]] if d0.get("drop_id") else [])
    return dict(a, adds=a["adds"] + [str(d0["id"])], drops=_ids(drops), spot_b=str(d0["id"]),
                pairs=a["pairs"] + [[str(d0["id"]), _id(d0.get("drop_id"))]],
                notes=a["notes"] + [f"spot B: add {d0['occupant']}" + (f" for {d0['drop']}" if d0.get("drop") else "")])


def schedule_stack(ctx, roster, protected, day):
    """Monday (first decision of the matchup): swap each churnable hold for the free agent with the most games this
    week when games x value beats the hold by 15%+, then hold all week. IR moves and open-spot fills every day."""
    bd = ctx.build()
    if bd.get("error"):
        return result(notes=[f"engine: {bd['error']}"])
    ir = [p["id"] for p in bd.get("ir_moves", [])]
    fills = [f["add"] for f in bd.get("fills") or []]
    notes = [f"{p['name']} to IR" for p in bd.get("ir_moves", [])] + [f"add {f['name']}" for f in fills]
    mp = bd.get("matchup_period")
    if ctx.state.get("stacked") == mp:
        return result(ir, notes=notes, stacked=mp, pairs=[(f, None) for f in fills])
    D, c = ctx.data(), ctx.context()
    sps, key = c["sps"], c["key"]
    # games x value, with value = the engine's matchup value per game (what a game is worth this week)
    def worth(p):
        return games_left(D, p, sps) * key(p)

    taken = {str(f["id"]) for f in fills}
    pool = [p for p in free_agents(D) if str(p["id"]) not in taken and games_left(D, p, sps) > 0]
    score = {p["id"]: worth(p) for p in pool}
    pool.sort(key=lambda p: -score[p["id"]])
    holds = [p for p in churnable(c["mine"], protected) if p["id"] not in set(ir)]
    holds.sort(key=worth)
    pairs, used = [(f, None) for f in fills], set()
    for h in holds:
        hs = worth(h)
        best = next((x for x in pool if x["id"] not in used), None)
        if best is None:
            break
        bs = score[best["id"]]
        if bs > 0 and bs >= hs + STACK_EDGE * abs(hs) and bs > hs:
            used.add(best["id"])
            pairs.append((best, h))
            notes.append(f"add {best['name']} for {h['name']} ({games_left(D, best, sps)} games vs "
                         f"{games_left(D, h, sps)})")
    return result(ir, notes=notes, stacked=mp, pairs=pairs)


DECIDE = {"current": current, "fill_all": fill_all, "smart_fill": smart_fill, "two_spots": two_spots,
          "schedule_stack": schedule_stack, "hold": hold}


def decide(sid, ctx, roster, protected, day):
    """Run one strategy and enforce the protected rule on its output (a refused drop also cancels its add, which
    would have no roster room)."""
    # a fill strategy's forecast counts its own future adds (relay.matchup.self_fill); every other strategy's does not
    if isinstance(ctx, Ctx) and ctx._c is None and ctx._bd is None:
        ctx.data().self_fill = sid in MV.FILL_STRATEGIES
    out = DECIDE[sid](ctx, roster, protected, day)
    bad = [i for i in out["drops"] if i in protected]
    if bad:
        out["drops"] = [i for i in out["drops"] if i not in protected]
        cancelled = [a for a, d in out.get("pairs", []) if d in bad]
        out["pairs"] = [[a, d] for a, d in out.get("pairs", []) if d not in bad]
        out["adds"] = [a for a in out["adds"] if a not in cancelled]
        out["notes"] = out["notes"] + [f"refused: would drop protected player {i}" for i in bad]
        out["refused"] = bad
    return out


# ------------------------------------------------------------------ the real team (Phase 3)
def protected_set(snap, D, rows, day=None):
    """Keepers (draft_picks.csv keeper flags, my team) plus the 10 highest vorp_season players on the roster.
    day: passed for Mike's real team only. In the championship week, once he approved the rule
    (relay/final_week.json), it is that file's `protect` list, or keepers plus the top 4 when the list is empty.
    Paper teams never pass it, so the lab is unchanged."""
    keepers = {r["player_id"] for r in MU._rows(Path(snap) / "draft_picks.csv")
               if r.get("keeper") == "True" and str(r.get("team_id")) == D.my_tid}
    ids = [str(r["player_id"]) for r in rows]
    n = MV.FILL_PROTECT_TOP
    if day is not None and MV.final_week_on(day):
        listed = set(MV.load_final_week()["protect"]) & set(ids)
        if listed:
            return sorted(listed)
        n = MV.FINAL_PROTECT_TOP
    top = sorted(ids, key=lambda i: -MU._num((D.vals.get(i) or {}).get("vorp_season"), -999))[:n]
    return sorted((keepers & set(ids)) | set(top))


def final_week_upgrades(ctx, protected, out, most=6):
    """Championship week, after the fills: swap an unprotected player for a free agent whenever tonight's lineup gets
    clearly better (5% of an average starter's matchup value). Never touches a player or a free agent whose game has
    tipped, and never breaks ESPN's position cap. Returns `out` with the extra pairs and `upgrades` (add ids)."""
    from .lineupcheck import CT, tipped
    D, c = ctx.data(), ctx.context()
    if not c or not c["sps"]:
        return out
    sp0, key, now, iso = c["sps"][0], c["key"], MU.datetime.now(CT), D.sp_dates.get(c["sps"][0], "")
    locked = {str(r["player_id"]) for r in MU._rows(Path(ctx.snap) / "rosters.csv")
              if str(r.get("team_id")) == str(D.my_tid) and str(r.get("lineup_locked")).lower() == "true"}

    def started(p):
        return tipped(iso, (D.games.get((sp0, p["team"])) or {}).get("tip_ct") or "", now)

    def playing(ps):
        return [p for p in ps if p["slot"] != "IR" and p["avail"] > 0 and MU.plays(D, p, sp0)]

    def worth(ps):
        return sum(key(p) for p, _ in MU.assign(playing(ps), D.slots, key, True)[0])

    ir, gone = set(out["ir"]), set(out["drops"])
    roster = [dict(p, slot="IR") if _id(p) in ir else p for p in c["mine"] if _id(p) not in gone]
    roster += [MU.make_player(D, i) for i in out["adds"]]
    start = {_id(p) for p in c["mine"]}       # never re-add a player dropped this morning
    pool = sorted([p for p in free_agents(D) if p["avail"] > 0 and MU.plays(D, p, sp0) and not started(p)
                   and _id(p) not in start], key=key, reverse=True)[:30]
    pairs, backups = [list(x) for x in out["pairs"]], dict(out.get("backups") or {})
    ups, notes, base = [], list(out["notes"]), worth(roster)
    for _ in range(most):
        ids = [_id(p) for p in roster]
        scored = []
        for d in churnable(roster, protected):
            if _id(d) in locked or (MU.plays(D, d, sp0) and started(d)):
                continue
            rest, after = [p for p in roster if p is not d], [i for i in ids if i != _id(d)]
            for x in pool:
                if _id(x) not in ids and not MU.cap_problems(D, ids, after + [_id(x)]):
                    scored.append((worth(rest + [x]) - base, x, d))
        scored.sort(key=lambda t: -t[0])
        if not scored or scored[0][0] <= max(0.05 * base / 10, 1e-6):
            break
        gain, x, d = scored[0]
        base += gain
        roster = [p for p in roster if p is not d] + [x]
        mine = next((p for p in pairs if p[0] == _id(d)), None)
        if mine:                              # better than an add made above: replace that add
            backups.pop(mine[0], None)
            ups = [u for u in ups if u != mine[0]]
            mine[0] = _id(x)
        else:
            pairs.append([_id(x), _id(d)])
        ups.append(_id(x))
        backups[_id(x)] = [_id(y) for g, y, e in scored[1:] if e is d and g > 0]
        notes.append(f"upgrade {d['name']} to {x['name']}")
    used = {a for a, _ in pairs}
    for a, _d in pairs:
        backups[a] = [b for b in backups.get(a, []) if b not in used][:BACKUPS]
        used |= set(backups[a])
    return dict(out, pairs=pairs, adds=[a for a, _ in pairs], drops=[d for _, d in pairs if d], backups=backups,
                upgrades=ups, notes=notes)


def real_rows(D):
    keep = ("player_id", "name", "slot", "acquisition_type", "acquired_ct")
    return [{k: r.get(k, "") for k in keep} for r in D.roster if r["team_id"] == D.my_tid]


def spot_b_of(D, protected):
    """Spot B for the real team: the lowest-value churnable active player who is not the current streamer."""
    players = [p for p in MU.team_players(D, D.my_tid) if p["slot"] != "IR"]
    occ_a = WP.occupant_of(D, players)
    cand = [p for p in players if str(p["id"]) not in protected and (not occ_a or p["id"] != occ_a["id"])]
    return min(cand, key=lambda p: p["value"])["id"] if cand else None


def cut_from_ir(out):
    """A player brought off IR only to be dropped by an add the same morning is cut straight from IR instead (Dec 31
    2026: "Drop Duncan Robinson, then move Fred VanVleet off IR", then "Add Mikel Brown Jr., drop Fred VanVleet").
    Cutting him from IR opens no active spot, so the add takes the spot of the player the activation would have
    dropped: "Drop VanVleet from IR", then "Add Brown, drop Robinson". Same roster at the end, one move fewer.
    An activation into an open spot (no drop) is left alone: there the add can drop him straight from IR.
    `ir_drops`: [(player cut from IR, the player whose active spot the add takes)]."""
    spot = {str(a["player"]["id"]): str(a["drop"]["id"]) for a in out.get("activations") or []
            if a.get("drop") and not a.get("blocked") and not a.get("hold")}
    pairs, cuts = [], []
    for a, d in out.get("pairs") or []:
        if d in spot:
            cuts.append((d, spot[d]))
            d = spot[d]
        pairs.append([a, d])
    if not cuts:
        return dict(out, ir_drops=[])
    gone, freed = {p for p, _z in cuts}, {z for _p, z in cuts}
    return dict(out, pairs=pairs, ir_drops=cuts,
                drops=[p for p, _z in cuts] + [z for z in freed if z not in out["drops"]]
                + [i for i in out["drops"] if i not in gone],
                activations=[a for a in out["activations"] if str(a["player"]["id"]) not in gone],
                activate_ids=[i for i in out["activate_ids"] if i not in gone],
                activate_drop_ids=[i for i in out["activate_drop_ids"] if i not in freed])


def real_decision(snap, day, sid, ctx_cls=None):
    """Today's moves for Mike's REAL roster under strategy `sid` (the brief uses this when relay/strategy.json makes
    `sid` active). The paper lab keeps state across a week; the real team uses stateless versions of it:
    two_spots' spot B is recomputed each day and schedule_stack stacks only on the matchup's first day.
    Returns the decision plus readable `moves` ({add, drop}), `ir_players` and `bench_players`."""
    D = MU.Data(snap).set_day(day)
    rows = real_rows(D)
    protected = set(protected_set(snap, D, rows, day))
    # healthy players on IR come off it first, by the brief's rule (relay.matchup.plan_activations)
    acts, D_act, _c = MU.plan_activations(D, snap, day, None, protected)
    am = MV.activation_moves({"ir_activations": acts})
    if am["activate_ids"]:
        D, rows = D_act, real_rows(D_act)
    mp, sps, prow = MU.current_period(D, day)
    state = {"keep_active": list(am["activate_ids"])}
    if sid == "two_spots":
        state["spot_b"] = spot_b_of(D, protected)
    if sid == "schedule_stack" and prow and day.isoformat() != prow["start"]:
        state["stacked"] = mp
    ctx = (ctx_cls or Ctx)(snap, day, rows, state=state)     # ctx_cls: relay.pickup_trial's what-if view
    out = decide(sid, ctx, rows, protected, day)
    final = MV.final_week_on(day, sid)
    if final:
        out = final_week_upgrades(ctx, protected, out)
    if am["blocked"]:     # ESPN refuses every add while a healthy player sits on IR
        out = dict(out, adds=[], drops=[], pairs=[], notes=out["notes"] + ["no adds: ESPN blocks them while a healthy player is on IR"])
    if sps and MU.roster_closed(D, sps[0]):     # past the day's first tip: only lineup slots can still change
        out = dict(out, ir=[], adds=[], drops=[], pairs=[], backups={}, upgrades=[],
                   notes=out["notes"] + ["no roster moves: ESPN closed them at the day's first tip"])
    out.update(activations=am["activations"], activate_ids=am["activate_ids"], activate_drop_ids=am["drop_ids"])
    out = cut_from_ir(out)
    Dx = ctx.data()

    def info(pid):
        if not pid:
            return None
        p = MU.make_player(Dx, pid)
        return {"id": str(pid), "name": p["name"], "team": p["team"], "pos": p["eligible"]} if p else \
            {"id": str(pid), "name": str(pid), "team": "", "pos": ""}

    bk = out.get("backups") or {}
    ups = set(out.get("upgrades") or [])
    out["moves"] = [{"add": info(a), "drop": info(d), "backups": [info(b) for b in bk.get(str(a), [])],
                     "upgrade": str(a) in ups} for a, d in out.get("pairs", [])]
    out["final_week"] = {"protected": [info(i) for i in sorted(protected)]} if final else None
    out["ir_drops"] = [{"player": info(p), "spot": info(z)} for p, z in out["ir_drops"]]
    out["ir_players"] = [info(i) for i in out["ir"]]
    out["bench_players"] = [info(i) for i in out["bench"]]
    out["strategy"] = sid
    return out
