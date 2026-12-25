"""Which roster moves the brief recommends today, from the engine output (brief_data.json) and the week plan.

Shared by tools/brief.py (the morning brief's actions) and relay/strategies.py (the strategy lab's `current`
paper team), so the lab's control makes exactly the moves Mike is told to make. Pure functions, stdlib only:
the brief must never fail because of the lab.
"""

import json
from pathlib import Path

IDLE_GAIN = 0.02
# Fill strategies refill every empty lineup slot each morning; only keepers plus the FILL_PROTECT_TOP highest season
# value are held. Shared by relay.strategies (protected_set), relay.weekplan (trade search) and relay.matchup (Mike's
# own future fills in the forecast).
FILL_STRATEGIES = {"fill_all"}
FILL_PROTECT_TOP = 10
STRATEGY_FILE = Path(__file__).with_name("strategy.json")
DEFAULT_STRATEGY = "current"
# Championship week rule (claude/engine/strategy-replay-2026-12-22.md): in the season's last week a dropped player has
# no future cost, so protect only a few and upgrade weak starters. Off until Mike approves it (final_week.json).
FINAL_WEEK_FILE = Path(__file__).with_name("final_week.json")
FINAL_PROTECT_TOP = 4     # with an empty `protect` list: draft keepers plus this many by season value (as replayed)


def load_strategy(path=None):
    """relay/strategy.json: which strategy the brief's actions follow (Mike approves every switch; see
    claude/engine/strategy-lab-spec.md section 6). Returns {active, since, approved_by, previous, control}.
    `control` is what the lab measures against: the previous strategy after a switch, else the active one.
    A missing or broken file means `current`, the week planner's one streaming spot."""
    try:
        d = json.loads(Path(path or STRATEGY_FILE).read_text())
    except (OSError, ValueError):
        d = {}
    active = d.get("active") or DEFAULT_STRATEGY
    prev = d.get("previous") or None
    return {"active": active, "since": d.get("since"), "approved_by": d.get("approved_by"), "previous": prev,
            "control": prev if prev and prev != active else active}


def load_final_week(path=None):
    """relay/final_week.json: {enabled, approved_by, start, end, remind_from, protect}. `protect`: player ids never
    dropped that week (Mike's 2028 keepers, plus anyone ESPN lists as undroppable). It counts as on only with
    enabled true, approved_by set and valid dates; a missing or broken file means off."""
    try:
        d = json.loads(Path(path or FINAL_WEEK_FILE).read_text())
        out = {"start": str(d["start"]), "end": str(d["end"]), "remind_from": d.get("remind_from"),
               "approved_by": d.get("approved_by"), "protect": [str(i) for i in d.get("protect") or []]}
        out["enabled"] = d.get("enabled") is True and bool(out["approved_by"])
        return out
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {"enabled": False, "approved_by": None, "start": "", "end": "", "remind_from": None, "protect": []}


def final_week_on(day, active=None):
    """Is the championship week rule in force on `day` (date or ISO)? Only under a fill strategy."""
    f = load_final_week()
    iso = day if isinstance(day, str) else day.isoformat()
    return bool(f["enabled"] and f["start"] <= iso <= f["end"]
                and (active or load_strategy()["active"]) in FILL_STRATEGIES)


def defer_idle_swap(days):
    """The planner may schedule a swap on a day the new player adds nothing (no open slot or no game) just so he
    is rostered for the next day. Tell Mike to make that add on the day it starts paying off instead: same
    result, and the current player stays in case news changes the plan. Returns a new list of day dicts."""
    days = [dict(d) for d in days]
    if (len(days) > 1 and days[0].get("swap") and (days[0].get("day_gain") or 0) < IDLE_GAIN
            and not days[1].get("swap") and days[1].get("occupant") == days[0].get("occupant")):
        days[1].update(swap=True, drop=days[0].get("drop"), drop_id=days[0].get("drop_id"))
        days[0].update(swap=False, occupant=days[0].get("drop"), id=days[0].get("drop_id"), team=None,
                       drop=None, drop_id=None, day_gain=0.0, deferred_to=days[1]["date"])
    return days


def activation_moves(bd):
    """Today's IR activations from the engine output (brief_data `ir_activations`): a healthy player in an IR slot
    makes ESPN refuse every add, so he comes off IR before anything else (claude/engine/ir-activation-spec.md).
    Returns {activations, activate_ids, drop_ids, held, blocked, text}. `held`: players with no game today who wait on
    IR (Dec 25 2026). `blocked`: no add can be made today, because someone is held or because an activation needs Mike
    to choose the drop (every option is protected)."""
    acts = list(bd.get("ir_activations") or [])
    held = [a for a in acts if a.get("hold")]
    done = [a for a in acts if not a.get("blocked") and not a.get("hold")]
    text = []
    for a in acts:
        if a.get("hold"):
            continue            # nothing to do in ESPN today
        if a.get("blocked"):
            text.append(f"choose a drop to move {a['player']['name']} off IR")
        else:
            text.append(f"{a['player']['name']} off IR" + (f" for {a['drop']['name']}" if a.get("drop") else ""))
    return {"activations": acts, "activate_ids": [str(a["player"]["id"]) for a in done],
            "drop_ids": [str(a["drop"]["id"]) for a in done if a.get("drop")],
            "held": [str(a["player"]["id"]) for a in held],
            "blocked": any(a.get("blocked") or a.get("hold") for a in acts), "text": text}


def select_moves(bd, wp, plan="daily"):
    """Today's moves, in the order the brief lists them (ESPN's order):
    - activate: healthy players to move off IR, each with the drop that makes room (engine `ir_activations`).
      ESPN blocks every add until this is done; if a drop needs Mike's choice, no add is made today.
    - ir: players to move to IR (engine `ir_moves`, ESPN shows them out)
    - fills: free agents for open roster spots, no drop (engine `fills`)
    - step: today's streaming swap from the week plan (unless a fill already adds the same player)
    - top: engine add/drop swaps, used only when the week plan failed
    Applies defer_idle_swap to every stream plan in `wp` IN PLACE (the week card and ledger read the same days)."""
    wp = wp or {}
    if wp.get("stream_plan") and not wp.get("error"):
        for p in wp["stream_plan"].get("plans", {}).values():
            p["days"] = defer_idle_swap(p.get("days", []))
    wp_ok = bool(wp.get("stream_plan")) and not wp.get("error")
    plan_days = wp["stream_plan"]["plans"][plan]["days"] if wp_ok else []
    carry = (wp["stream_plan"]["plans"][plan].get("carry") or {}) if wp_ok else {}
    fills = list(bd.get("fills") or [])
    # the week plan owns the streaming spot (it sees every remaining day); engine swap moves only
    # show when there is no plan. Open-spot fills stay, they cost no drop. The plan's swap for today stands next
    # to any open-spot fill (the fill uses the spot an IR move opens, the swap uses the streaming spot), unless
    # the fill already brings in the same player.
    fill_ids = {f["add"]["id"] for f in fills}
    step = (plan_days[0] if plan_days and plan_days[0]["swap"] and plan_days[0].get("id") not in fill_ids
            else None)
    top = [] if wp_ok else [m for m in bd.get("moves", []) if m["gain"] >= 0.05][:2]
    ir = list(bd.get("ir_moves") or [])
    act = activation_moves(bd)
    if act["blocked"] or bd.get("adds_blocked"):
        fills, step, top = [], None, []
    # the stream step can never drop a player the activation already dropped
    if step and step.get("drop_id") and str(step["drop_id"]) in act["drop_ids"]:
        step = None

    ir_ids = [p["id"] for p in ir]
    add_ids = [f["add"]["id"] for f in fills] + [m["add"]["id"] for m in top]
    drop_ids = list(act["drop_ids"]) + [m["drop"]["id"] for m in top]
    text = act["text"] + [f"{p['name']} to IR" for p in ir] + [f"add {f['add']['name']}" for f in fills] + \
        [f"add {m['add']['name']} for {m['drop']['name']}" for m in top]
    if step and step.get("id"):
        add_ids.append(step["id"])
        if step.get("drop_id"):
            drop_ids.append(step["drop_id"])
        text.append(f"add {step['occupant']}" + (f" for {step['drop']}" if step.get("drop") else ""))
    return {"wp_ok": wp_ok, "plan_days": plan_days, "carry": carry, "ir": ir, "fills": fills, "step": step,
            "top": top, "ir_ids": ir_ids, "add_ids": add_ids, "drop_ids": drop_ids, "text": text,
            "activations": act["activations"], "activate_ids": act["activate_ids"],
            "activate_drop_ids": act["drop_ids"], "adds_blocked": act["blocked"]}
