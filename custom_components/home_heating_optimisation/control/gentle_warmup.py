"""Gentle heating's warm-ups: how long before a rise a room must start, learnt from the last ones.

A room's *pace* is the minutes it takes for each kelvin once its radiator is warm. It is kept
apart for a start from cold (after the night) and one by day, when the water is already warm and
the burns are mostly pauses. It is learnt from what happened.

Two things lengthen a warm-up that a pace alone does not show. In cold weather the room loses
more while it warms, and its radiator has that to make up first: from cold, the Living room took
15-21 minutes a kelvin at 6-10 C outside and 55-62 at 1-3 C (Dec 2026). And the more radiators
are open, the thinner the boiler's power is spread. Both are a bounded factor on the pace. Its
size differs from room to room, so a past warm-up counts for more the nearer its weather was to
today's: a late one on a cold morning makes the next cold morning start earlier, not a mild one.
In weather clearly colder, or with clearly more radiators open, than a room has warmed up in
twice before, the start is never later than the cautious rule used before anything was learnt.

    lead = delay + pace x climb x factor + margin

From cold a warm-up waits for a hot water charge that would fall inside it, so the radiators are
not heated only to cool again. By day, with the water warm already, the charge's time is added.

What is learnt is a plain dict, so that it can be stored:
``{room_id: {"cold" | "warm": {"pace", "events": [...]}}}``. Pure functions.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta

from ..optimum.model import weighted_median


@dataclass(frozen=True)
class WarmupConfig:
    delay: tuple = (12.0, 5.0)  # minutes before a room answers: from cold, by day
    margin: float = 20.0
    shortest: float = 20.0
    longest: float = 240.0
    # The rule before anything is learnt: minutes, and minutes per kelvin.
    cautious_cold: tuple = (30.0, 60.0)
    cautious_warm: tuple = (40.0, 140.0)
    # For each degree under 8 C, from cold and by day. The first is that of the main rooms on a
    # simulated house fitted to twelve nights; the second, and 1 % for each kW open over 12, are
    # assumed.
    outdoor_ref: float = 8.0
    per_degree: tuple = (0.05, 0.02)
    kw_ref: float = 12.0
    per_kw: float = 0.01
    factor: tuple = ((0.7, 2.2), (0.85, 1.4))
    alike_degrees: float = 3.0  # a warm-up in weather this different counts for 0.6 of one alike...
    alike_least: float = 0.1  # ...and never for less than this
    late_degrees: float = 4.0  # a late one is made up for in weather this near to its own
    outdoor_unknown: float = 0.0  # plan for cold weather when there is no reading
    # Until a room has its own: the pace of its conventional warm-ups, which end 0.3 K short
    # of the target, so a quarter more to reach it. By day the 23-24 Dec 2026 trial took 100+.
    prior: tuple = (30.0, 100.0)
    prior_range: tuple = (10.0, 90.0)
    prior_to_target: float = 1.25
    prior_votes: int = 1  # so two warm-ups that agree outweigh it, and one odd one does not
    half_life_days: float = 7.0
    late_step: float = 0.5  # after a late one, the most the next start is lengthened by it
    # Quicker than this much of the pace: another heat source. From cold, by day. The first is
    # low, because paces learnt before the hotter warm-up of 27 Dec 2026 are more than twice as slow.
    too_fast: tuple = (0.2, 0.5)
    keep: int = 40
    seen: int = 2  # warm-ups in weather and load like this before the pace is trusted alone
    seen_degrees: float = 3.0
    seen_kw: float = 4.0
    min_climb: float = 0.3  # less teaches nothing: the sensors report in tenths
    reached_k: float = 0.05
    lost_k: float = 0.15
    hold: timedelta = timedelta(minutes=5)
    give_up: timedelta = timedelta(minutes=40)  # after the rise, still short: count it as late
    gap_most: timedelta = timedelta(minutes=5)
    goal_moves: float = 0.25  # the comfort model moves a target by tenths


CFG = WarmupConfig()
SAME_RISE = timedelta(minutes=10)  # the schedule read again may move one a little
TOGETHER = timedelta(minutes=60)  # rises this close share the boiler


@dataclass(frozen=True)
class Warmth:
    """What a warm-up depends on besides the room."""

    lessons: dict = field(default_factory=dict)
    outdoor: float | None = None
    hot_water: tuple | None = None  # (from, to) of the charge under way or next
    holding: dict = field(default_factory=dict)  # room_id -> see ``gentle_heat``


@dataclass(frozen=True)
class WarmupPlan:
    """One room's coming warm-up. Fixed once it has begun."""

    rise_at: datetime
    start_at: datetime
    minutes: float  # expected, without the margin
    lead: float
    climb: float
    cold: bool
    outdoor: float | None
    open_kw: float
    pace: float
    factor: float
    cautious: bool  # the rule for the unknown had the last word
    waits: bool = False  # for hot water: it starts later than it would have


def _kind(cold):
    return "cold" if cold else "warm"


def factor(outdoor, open_kw, cold=True, cfg=CFG) -> float:
    """How much longer than usual in this weather and with this much radiator open."""
    outdoor = cfg.outdoor_unknown if outdoor is None else outdoor
    kind = 0 if cold else 1
    more = math.exp(cfg.per_degree[kind] * (cfg.outdoor_ref - outdoor))
    more += cfg.per_kw * max(0.0, open_kw - cfg.kw_ref)
    low, high = cfg.factor[kind]
    return round(min(high, max(low, more)), 3)


def pace_in(known, outdoor, now=None, cfg=CFG) -> float:
    """The pace for this weather: the middle one of its warm-ups, the recent ones and those in
    weather like it counting for most. ``now`` is a timestamp; None: that of the last of them."""
    prior, events = known.get("prior", known["pace"]), known["events"]
    if not events:
        return known["pace"]
    now = max(e["at"] for e in events) if now is None else now
    values, votes = [prior] * cfg.prior_votes, [1.0] * cfg.prior_votes
    for e in events:
        days = max(0.0, now - e["at"]) / 86400
        alike = math.exp(-(((e["outdoor"] - outdoor) / cfg.alike_degrees) ** 2) / 2)
        values.append(e["pace"])
        votes.append(0.5 ** (days / cfg.half_life_days) * max(cfg.alike_least, alike))
    middle = weighted_median(values, votes)
    if len(events) < 2:
        middle = max(middle, prior)  # one quick warm-up does not shorten the next
    return middle


def seed(lessons, conventional, cfg=CFG) -> dict:
    """Rooms without a pace get one from ``conventional`` ({room_id: minutes per kelvin})."""
    out = dict(lessons)
    for room_id, pace in conventional.items():
        low, high = cfg.prior_range
        cold = round(min(high, max(low, pace * cfg.prior_to_target)), 1)
        by_day = max(cfg.prior[1], cold)
        out[room_id] = {
            "cold": {"pace": cold, "prior": cold, "events": []},
            "warm": {"pace": by_day, "prior": by_day, "events": []},
            **out.get(room_id, {}),
        }
    return out


def _learnt(lessons, room_id, cold, cfg):
    default = {"pace": cfg.prior[0 if cold else 1], "events": []}
    return (lessons.get(room_id) or {}).get(_kind(cold)) or default


def _start(rise_at, heating, hot_water, cold):
    """The latest start with ``heating`` minutes before the rise that hot water does not take;
    from cold never before a charge that ends in time to leave some."""
    start = rise_at - timedelta(minutes=heating)
    if hot_water:
        begins, ends = hot_water
        if begins < rise_at and start < ends:
            after = max(timedelta(), rise_at - ends)
            if cold and after:
                return ends
            start = min(start, begins - (timedelta(minutes=heating) - after))
    return start


def plan_warmup(room_id, rise_at, climb, open_kw, cold, warmth: Warmth, cfg=CFG) -> WarmupPlan:
    known = _learnt(warmth.lessons, room_id, cold, cfg)
    outdoor = cfg.outdoor_unknown if warmth.outdoor is None else warmth.outdoor
    events, pace = known["events"], pace_in(known, outdoor, None, cfg)
    near = [e for e in events if abs(e["outdoor"] - outdoor) <= cfg.late_degrees]
    last = near[-1] if near else None
    if last and last["late"]:
        # It was late last time in such weather: at once as slow as it proved then, whatever the
        # median says.
        pace = max(pace, min(last["pace"], pace * (1 + cfg.late_step)))
    times = factor(warmth.outdoor, open_kw, cold, cfg)
    climb = max(0.0, climb)
    minutes = cfg.delay[0 if cold else 1] + pace * climb * times if climb else 0.0
    lead = max(cfg.shortest, minutes + cfg.margin)
    alike = [
        e
        for e in events
        if e["outdoor"] is not None
        and e["outdoor"] <= outdoor + cfg.seen_degrees
        and e["open_kw"] >= open_kw - cfg.seen_kw
    ]
    cautious = False
    if len(alike) < cfg.seen:
        base, per_k = cfg.cautious_cold if cold else cfg.cautious_warm
        careful = (base + per_k * climb) * min(1.4, max(1.0, times))
        cautious, lead = careful > lead, max(lead, careful)
    lead = min(cfg.longest, lead)
    start = _start(rise_at, lead, warmth.hot_water, cold)
    start = max(start, rise_at - timedelta(minutes=cfg.longest))
    return WarmupPlan(
        rise_at,
        start,
        round(minutes, 1),
        round(lead, 1),
        round(climb, 2),
        cold,
        warmth.outdoor,
        round(open_kw, 1),
        round(pace, 1),
        times,
        cautious,
        start > rise_at - timedelta(minutes=lead),
    )


# -- learning -------------------------------------------------------------


@dataclass(frozen=True)
class Climb:
    """A warm-up under way, followed until its room is warm and its rise has come."""

    plan: WarmupPlan
    began: datetime
    air: float
    goal: float  # its target then
    seen_at: datetime
    crossed: datetime | None = None
    hot_water: timedelta = timedelta()
    spoilt: str | None = None
    learnt: bool = False
    scored: bool = False


@dataclass(frozen=True)
class RoomNow:
    """What following a warm-up needs of a room."""

    air: float | None
    goal: float | None  # its target, without any top-up
    open: bool  # its radiator was opened by gentle heating
    ours: bool = True
    window: bool = False


def follow(climbs, plans, rooms, now, since, hot_water, cfg=CFG):
    """Follow every warm-up one look further.

    ``plans`` are the warm-ups under way, ``rooms`` a ``RoomNow`` for each room. One that
    should have started before ``since``, when gentle heating last took up the house, is not
    followed: its room was already warming. Returns
    (climbs, done, scored): ``done`` lists (room_id, climb, minutes, late) for those that
    finished, and ``scored`` (room_id, climb, kelvin short) for those whose rise has come.
    """
    out, done, scored = {}, [], []
    for room_id, climb in climbs.items():
        room, rise_at = rooms.get(room_id), climb.plan.rise_at
        plan = plans.get(room_id)
        # Two rises close together: the room is already being warmed for the second.
        overtaken = plan is not None and abs(plan.rise_at - rise_at) > SAME_RISE
        passed, spoilt = now - climb.seen_at, climb.spoilt
        if hot_water:
            if room and room.air is not None and room.air <= climb.air + 0.1 and not climb.learnt:
                continue  # hardly begun: timed afresh once the boiler is back
            climb = replace(climb, hot_water=climb.hot_water + passed)
            if climb.crossed is None:
                spoilt = spoilt or "hot_water"  # its radiator was turned down for it
        if passed > cfg.gap_most:
            spoilt = spoilt or "readings_lost"
        if room is None or not room.ours:
            spoilt = spoilt or "not_ours"
        elif room.window:
            spoilt = spoilt or "window"
        short = None
        if room and None not in (room.air, room.goal):
            short = round(room.goal - room.air, 2)
            left = round(climb.goal - room.air, 2)
            if not overtaken and abs(room.goal - climb.goal) > cfg.goal_moves:
                spoilt = spoilt or "target_changed"
            climb = replace(climb, seen_at=now)
            if left <= cfg.reached_k:
                climb = replace(climb, crossed=climb.crossed or now)
            elif left > cfg.lost_k and not climb.learnt:
                climb = replace(climb, crossed=None)
            if overtaken:
                short = left
        if not climb.learnt:
            took = None
            if climb.crossed and (overtaken or now - climb.crossed >= cfg.hold):
                took = climb.crossed - climb.began - climb.hot_water
            elif overtaken or (now >= rise_at + cfg.give_up and climb.crossed is None):
                took = now - climb.began - climb.hot_water
                if overtaken:
                    spoilt = spoilt or "next_rise"
            if took is not None:
                climb = replace(climb, learnt=True, spoilt=spoilt)
                late = climb.crossed is None or climb.crossed > rise_at
                done.append((room_id, climb, round(max(0.0, took.total_seconds() / 60), 1), late))
            else:
                climb = replace(climb, spoilt=spoilt)
        if (now >= rise_at or overtaken) and not climb.scored:
            climb = replace(climb, scored=True)
            scored.append((room_id, climb, short))
        over = climb.learnt or now >= rise_at + cfg.give_up + cfg.hold
        if not overtaken and not (over and now >= rise_at):
            out[room_id] = climb
    for room_id, plan in plans.items():
        room = rooms.get(room_id)
        if room_id in out or not since <= plan.start_at or now >= plan.rise_at:
            continue
        if room and room.open and room.ours and not room.window and not hot_water:
            if None not in (room.air, room.goal):
                out[room_id] = Climb(plan, now, room.air, room.goal, now)
    return out, done, scored


def learn(lessons, room_id, climb: Climb, minutes, late, now, cfg=CFG):
    """(lessons with this warm-up in them, why it was left out or None)."""
    plan = climb.plan
    risen = round(climb.goal - climb.air, 2)  # not as planned: it may have opened later
    if climb.spoilt:
        return lessons, climb.spoilt
    if risen < cfg.min_climb:
        return lessons, "too_small"
    if plan.outdoor is None:
        return lessons, "outdoor_unknown"
    known = _learnt(lessons, room_id, plan.cold, cfg)
    pace = pace_in(known, plan.outdoor, None, cfg)
    delay = cfg.delay[0 if plan.cold else 1]
    proved = max(0.0, minutes - delay) / risen / plan.factor
    if climb.crossed is None:
        proved = max(proved, pace)  # still not there: at least this slow
    elif proved < cfg.too_fast[0 if plan.cold else 1] * pace:
        return lessons, "too_fast"
    event = {
        "at": now.timestamp(),
        "climb": risen,
        "minutes": minutes,
        "expected": plan.minutes,
        "outdoor": plan.outdoor,
        "open_kw": plan.open_kw,
        "pace": round(proved, 1),
        "factor": plan.factor,
        "late": late,
    }
    events = [*known["events"], event][-cfg.keep :]
    prior = known.get("prior", cfg.prior[0 if plan.cold else 1])
    new = {"pace": pace, "events": events, "prior": prior}
    new["pace"] = round(pace_in(new, plan.outdoor, now.timestamp(), cfg), 1)
    return {**lessons, room_id: {**lessons.get(room_id, {}), _kind(plan.cold): new}}, None


def _as_now(e, cold, cfg=CFG) -> dict:
    """An event from before 0.47.0, when the weather was taken to matter far less."""
    if "factor" in e:
        return e
    then = 1 + 0.02 * (8.0 - e["outdoor"]) + 0.01 * max(0.0, e["open_kw"] - 12.0)
    now = factor(e["outdoor"], e["open_kw"], cold, cfg)
    return {**e, "pace": round(e["pace"] * min(1.4, max(0.85, then)) / now, 1), "factor": now}


def usable(stored) -> dict:
    """What was stored, without anything that cannot be used."""

    def number(value, low=-1e12):
        real = isinstance(value, (int, float)) and not isinstance(value, bool)
        return real and math.isfinite(value) and value > low

    def event(e):
        return (
            isinstance(e, dict)
            and all(number(e.get(k)) for k in ("at", "climb", "minutes", "open_kw", "outdoor"))
            and number(e.get("pace"), -1e-9)
            and isinstance(e.get("late"), bool)
        )

    out = {}
    for room_id, kinds in (stored if isinstance(stored, dict) else {}).items():
        good = {}
        for kind, known in (kinds if isinstance(kinds, dict) else {}).items():
            if kind not in ("cold", "warm") or not isinstance(known, dict):
                continue
            pace, prior, events = (known.get(k) for k in ("pace", "prior", "events"))
            events = [e for e in events if event(e)] if isinstance(events, list) else []
            if number(pace, 0):
                good[kind] = {
                    "pace": pace,
                    "prior": prior if number(prior, 0) else pace,
                    "events": [_as_now(e, kind == "cold") for e in events],
                }
        if good:
            out[room_id] = good
    return out
