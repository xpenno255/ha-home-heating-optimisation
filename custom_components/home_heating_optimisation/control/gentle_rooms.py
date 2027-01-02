"""Gentle heating, room side: which radiators are open, and what the boiler is told of it.

Evohome opens a valve in proportion to how far its room is under target, so rooms near target
sit half shut and the boiler has nowhere to put a long, low burn. Under gentle heating a room
is either *open* (told a target well above its temperature), *low* (told one well below, while
the cylinder is heated) or left as it is. This stands in for overdrive, maintenance and heat
spreading; the room's comfort target stays what it was.

During a hot water run every radiator that would call is turned down and stays so, a warm-up
included, unless its room is really cold. A room that is not calling is told nothing.

A room opens a little short of its *level* and closes a little over it. The level is the
comfort target, with two additions:

- *warm-up*: before a scheduled rise the coming target applies early, because low water takes
  long to lift a room. How early is learnt: see ``gentle_warmup``;
- *top-up*: a main or comfort room is held near its recent peak for two hours, a few tenths over its
  target at most, because a room that is slipping feels cooler than its temperature says.
  Only a peak its own radiator made counts, not sun or cooking, and it then fades away.

The *circulation* room stays open well past its level: with every valve shut Evohome drops
its call and the pump stops. It never starts a burn or keeps one going.

Rooms differ in how much they steer. *Main* rooms set how warm the water is and may ask for
more power. *Comfort* rooms (an office with a small radiator) are topped up and shorten the
pauses, but never make the whole house's water hotter. The rest are heated to their target.

A room HHO is not controlling (its thermostat was turned by hand, say) is let go at once. Its
valve is not steered, but it still gets heat: a burn is started for it.

Pure functions, like ``spread``.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta

from .boiler.core.gentle import BURN, HOT_WATER, GentleDemand
from .gentle_heat import holding_water
from .gentle_warmup import TOGETHER, Warmth, WarmupPlan, plan_warmup

OPEN, LOW = "open", "low"
SHUT = 0.05  # a radiator valve reading this or less
WELL_OPEN = 0.5  # or more; one that is told to shut can rest at a quarter


@dataclass(frozen=True)
class GentleRoomConfig:
    """How rooms are opened. The defaults are the 23 Dec 2026 trial's."""

    open_short_k: float = 0.05
    close_over_k: float = 0.2  # after min_open
    close_now_over_k: float = 0.4  # at once
    circulation_over_k: float = 1.0  # the circulation room closes here...
    circulation_open_k: float = 0.8  # ...and opens again once it is under this
    min_open: timedelta = timedelta(minutes=10)
    min_shut: timedelta = timedelta(minutes=10)
    start_kw: float = 6.0  # rated radiator open that is worth a burn
    start_short_k: float = 0.3  # or one room this short
    join_kw: float = 10.0  # a starting burn is shared until this much is open
    join_over_k: float = 0.1  # by rooms no further than this over their level
    warmup_base: timedelta = timedelta(minutes=40)
    warmup_per_k: timedelta = timedelta(minutes=140)
    warmup_max: timedelta = timedelta(hours=4)
    cold_base: timedelta = timedelta(minutes=30)  # the same from cold, with a front-loaded burn
    cold_per_k: timedelta = timedelta(minutes=60)
    warmup_after: timedelta = timedelta(minutes=45)  # still recovering after the rise
    # A main room goes on until it is this near its target, or for this long after the rise.
    warmup_late: timedelta = timedelta(hours=2)
    warmup_there_k: float = 0.2
    warmup_grace: timedelta = timedelta(minutes=5)  # the target may follow its rise a little late
    topup_max_k: float = 0.4
    topup_under_peak_k: float = 0.1
    topup_memory: timedelta = timedelta(hours=2)
    topup_fade: timedelta = timedelta(hours=2)  # and then lets go over this long
    topup_heated: timedelta = timedelta(minutes=30)  # a radiator still warms its room this long
    topup_valve: float = 0.3
    # During hot water a room keeps its radiator when it is this far under the target it has now,
    # or under it and this cold, until it has come back to the second figure.
    spare_short_k: tuple = (1.0, 0.7)
    spare_under_c: tuple = (15.0, 15.5)
    calls_from_k: float = 0.5  # Evohome opens a valve this far over its target
    comfort_offset: float = 0.0  # added to every level but the circulation room's


@dataclass(frozen=True)
class GentleRoom:
    room_id: str
    air: float | None
    zone: float | None  # what Evohome's own sensor reads
    target: float | None  # HHO's comfort target (at night the one it would have by day)
    rated_kw: float
    valve: float | None = None  # how far its valve is open, 0-1
    controllable: bool = True  # HHO is running it: not set by hand, away or failed
    zone_target: float | None = None  # what Evohome is aiming at now
    window: bool = False
    early: bool = False  # outside its operating window: only to warm up for a rise
    # What it is held at in the night: the scheduled temperature as it is, since nobody sits there
    # to feel a cold wall. ``target`` is still what a coming rise goes by.
    night: float | None = None
    scheduled: float | None = None
    next_scheduled: float | None = None
    next_at: datetime | None = None
    main: bool = False  # topped up, and leads the water temperature and the power
    comfort: bool = False  # topped up, but leads neither
    circulation: bool = False
    close_at_level: bool = False  # overshoots: closes on reaching its level
    starts_alone: bool = False  # cools fast: any shortfall is worth a burn

    @property
    def goal(self) -> float | None:
        """Its target now."""
        return self.target if self.night is None else self.night

    @property
    def over(self) -> bool:
        """Kept open well past its level. Not in the night: its heat would be wasted."""
        return self.circulation and self.night is None


@dataclass(frozen=True)
class GentleRoomsState:
    opened: dict = field(default_factory=dict)  # room_id -> when it was opened
    low: frozenset = frozenset()
    spared: frozenset = frozenset()  # too cold to be turned down for hot water
    shut_at: dict = field(default_factory=dict)
    heated_at: dict = field(default_factory=dict)  # when warm water last ran through it
    levels: dict = field(default_factory=dict)
    targets: dict = field(default_factory=dict)  # the level before any top-up
    warmups: dict = field(default_factory=dict)  # room_id -> the rise being prepared for
    # room_id -> a rise that its room has been warm for since, or whose target came down after it
    caught: dict = field(default_factory=dict)
    plans: dict = field(default_factory=dict)  # room_id -> its next ``WarmupPlan``
    # (when, {room_id: air}, rooms their radiators were warming), at most one a minute
    history: tuple = ()

    def told(self, room: GentleRoom) -> float | None:
        """The target to give Evohome for a room; None: whatever HHO would tell it anyway."""
        if room.zone is None or not room.controllable:
            return None
        if room.room_id in self.opened:
            level = self.levels[room.room_id]
            return round(min(24.0, max(room.zone + 2.5, level + 1.0)), 1)
        if room.room_id in self.low:
            return round(max(8.0, room.zone - 2.0), 1)
        return None


@dataclass(frozen=True)
class GentleRoomsStep:
    state: GentleRoomsState
    demand: GentleDemand
    events: tuple = ()  # (room_id, what)


def _coming(room) -> float | None:
    """The target after the room's next rise; None when its next change is not a rise."""
    if room.circulation or None in (room.next_at, room.next_scheduled, room.scheduled):
        return None
    step = room.next_scheduled - room.scheduled
    # 19.0 to 19.2 is a rise, and in floating point falls just short of 0.2.
    return room.target + step if step > 0.15 else None


def _plan(room, rooms, now, cfg, cold, warmth, heating_allowed) -> WarmupPlan | None:
    """When the room must begin to warm for its next rise."""
    coming = _coming(room)
    if coming is None or room.next_at <= now:
        return None
    if warmth is None:
        short = max(0.0, coming + cfg.comfort_offset - room.air)
        base, per_k = (
            (cfg.cold_base, cfg.cold_per_k) if cold else (cfg.warmup_base, cfg.warmup_per_k)
        )
        lead = min(cfg.warmup_max, base + short * per_k)
        minutes = lead.total_seconds() / 60
        start = room.next_at - lead
        return WarmupPlan(room.next_at, start, minutes, minutes, short, cold, None, 0, 0, 1, True)

    def open_then(r):
        """Whether its radiator will share the boiler with this warm-up."""
        if r.circulation:
            return True
        goal = _coming(r)
        if goal is not None and abs(r.next_at - room.next_at) <= TOGETHER:
            return goal - r.air > 0.1
        return heating_allowed and not r.early and r.goal - r.air > 0.1

    able = [r for r in rooms if r.target is not None and not r.window]
    open_kw = sum(r.rated_kw for r in able if r is room or open_then(r))
    climb = coming + cfg.comfort_offset - room.air
    return plan_warmup(room.room_id, room.next_at, climb, open_kw, cold, warmth)


def _recovered(room, state, rise_at, now, cfg, heating_allowed) -> bool:
    """Whether a warm-up whose rise has come is over. Once it is, it stays so."""
    if now < rise_at + cfg.warmup_after:
        return False
    if not room.main or room.early or not heating_allowed or now >= rise_at + cfg.warmup_late:
        return True
    return state.caught.get(room.room_id) == rise_at or _caught_up(room, state, cfg)


def _caught_up(room, state, cfg) -> bool:
    """There, or with a target that came down: nothing more to catch up with."""
    target = round(room.goal + cfg.comfort_offset, 2)
    fell = target <= state.targets.get(room.room_id, target) - 0.3
    return fell or round(target - room.air, 2) <= cfg.warmup_there_k


def _level(room, state, plan, history, now, cfg, heating_allowed=True):
    """(level, target without top-up, rise being prepared for, target came down)."""
    offset = 0.0 if room.circulation else cfg.comfort_offset
    target = room.goal
    rise_at = state.warmups.get(room.room_id)
    if rise_at and _recovered(room, state, rise_at, now, cfg, heating_allowed):
        rise_at = None
    coming = _coming(room) if plan else None
    # A room is looked at once a minute, so for some seconds after its rise it still has the
    # target from before it. Taken for a target that came down, that would shut its radiator.
    behind = coming is not None and rise_at == room.next_at and now < rise_at + cfg.warmup_grace
    if coming is not None and (room.next_at > now or behind):
        begun = rise_at is not None and abs(rise_at - room.next_at) < timedelta(minutes=10)
        if begun or now >= plan.start_at:
            target, rise_at = coming, room.next_at
    target = level = round(target + offset, 2)
    # A target that came down is meant: forget the peak and let the room fall.
    fell = target <= state.targets.get(room.room_id, target) - 0.3
    if (room.main or room.comfort) and not fell and room.night is None:
        for when, air, heated in history:
            if room.room_id in heated:
                over = min(air[room.room_id] - cfg.topup_under_peak_k - target, cfg.topup_max_k)
                fade = min(1.0, 1 - (now - when - cfg.topup_memory) / cfg.topup_fade)
                level = max(level, round(target + over * fade, 2))
    return level, target, rise_at, fell


def rooms_step(
    state: GentleRoomsState,
    rooms: list[GentleRoom],
    phase: str,
    now: datetime,
    cfg: GentleRoomConfig = GentleRoomConfig(),
    *,
    heating_allowed: bool = True,
    cold: bool = False,
    warm_water: bool = False,
    warmth: Warmth | None = None,
    may_turn_down: bool = True,
    spare: bool = True,
    cold_ends: datetime | None = None,
) -> GentleRoomsStep:
    """Open and close radiators for the boiler's ``phase``.

    ``heating_allowed`` is false at night: every room is closed and no burn is asked for,
    except to warm rooms (and keep the water moving) for a rise that is coming. ``cold`` says the
    radiators have been off for hours, so a warm-up will be front-loaded and can start later.
    ``warm_water`` says warm water is going round now: an open valve alone has not heated a room.
    ``warmth`` is what the start of a warm-up is worked out from; without it a fixed rule is used.
    ``may_turn_down`` is false once hot water has kept the radiators off for long enough: then
    they open and close as ever, and share the boiler with the cylinder. ``spare`` is false in a
    run that no room is kept warm through, however cold it is. ``cold_ends``, if given, is when a
    start from cold ended: later rises have no part in it.
    """
    known = {
        r.room_id: r for r in rooms if r.controllable and r.air is not None and r.zone is not None
    }
    history = tuple(h for h in state.history if now - h[0] <= cfg.topup_memory + cfg.topup_fade)
    levels, targets, warmups, plans, events = {}, {}, {}, {}, []
    caught = dict(state.caught)
    heated_at = {k: t for k, t in state.heated_at.items() if now - t <= cfg.topup_heated}
    if warm_water:
        for key, room in known.items():
            if key in state.opened or (room.valve or 0.0) >= cfg.topup_valve:
                heated_at[key] = now
    for key, room in known.items():
        if room.target is None or room.window:
            # Nothing to steer by, or a target that is only a window setback: keep the last.
            if key in state.levels:
                levels[key], targets[key] = state.levels[key], state.targets[key]
            # Aired after its rise: it still has that to catch up with, if there is time.
            rise_at = state.warmups.get(key)
            if rise_at and room.main and heating_allowed and not room.early:
                if rise_at <= now < rise_at + cfg.warmup_late:
                    warmups[key] = rise_at
            continue
        plan = state.plans.get(key)
        begun = plan and state.warmups.get(key) == plan.rise_at
        if not begun or (room.next_at and room.next_at > now and room.next_at != plan.rise_at):
            plan = _plan(room, known.values(), now, cfg, cold, warmth, heating_allowed)
        if plan:
            plans[key] = plan
        levels[key], targets[key], rise_at, fell = _level(
            room, state, plan, history, now, cfg, heating_allowed
        )
        if rise_at:
            warmups[key] = rise_at
            if now >= rise_at + cfg.warmup_grace and _caught_up(room, state, cfg):
                caught[key] = rise_at
            if state.warmups.get(key) != rise_at:
                events.append((key, "warmup_started"))
        if fell:
            # The warmth still in the room belongs to the old target.
            history = tuple((t, air, heated - {key}) for t, air, heated in history)
            heated_at.pop(key, None)
    known = {k: r for k, r in known.items() if k in levels}
    if not history or now - history[-1][0] >= timedelta(seconds=55):
        heated = frozenset(k for k in heated_at if k in known)
        history += ((now, {k: r.air for k, r in known.items()}, heated),)

    def short(key):
        return round(levels[key] - known[key].air, 2)

    def allowed(room):
        rising = bool(warmups) if room.circulation else room.room_id in warmups
        return not room.window and (rising or (heating_allowed and not room.early))

    opened = {k: t for k, t in state.opened.items() if k in known}
    low = {k for k in state.low if k in known}
    spared = {k for k in state.spared if k in known}
    shut_at = dict(state.shut_at)
    if phase == HOT_WATER and may_turn_down:
        # The hot flow is for the cylinder. A room once turned down stays so: that it no longer
        # calls is our doing.
        opened = {}
        for key, room in known.items():
            again = key in spared
            under = round(targets[key] if room.target is None else room.goal, 2) - room.air
            if spare and (
                round(under, 2) >= cfg.spare_short_k[again]
                or (under > 0 and room.air < cfg.spare_under_c[again])
            ):
                spared.add(key)
            else:
                spared.discard(key)
            if room.window or key in spared:
                low.discard(key)
            elif _would_call(room, cfg):
                low.add(key)
    else:
        low, spared = set(), set()
        for key, room in known.items():
            over = -short(key)
            if key in opened:
                rested = now - opened[key] >= cfg.min_open
                if room.over:
                    done = over >= cfg.circulation_over_k
                else:
                    limit = 0.0 if room.close_at_level else cfg.close_over_k
                    done = over >= cfg.close_now_over_k or (rested and over >= limit)
                if done or not allowed(room):
                    del opened[key]
                    shut_at[key] = now
                    events.append((key, "closed"))
            elif allowed(room):
                limit = cfg.circulation_open_k if room.over else -cfg.open_short_k
                waited = key not in shut_at or now - shut_at[key] >= cfg.min_shut
                if over <= limit and waited:
                    opened[key] = now
                    events.append((key, "opened"))
    new = GentleRoomsState(
        opened,
        frozenset(low),
        frozenset(spared),
        shut_at,
        heated_at,
        levels,
        targets,
        warmups,
        {k: at for k, at in caught.items() if warmups.get(k) == at},
        plans,
        history,
    )
    demand = _demand(new, known, phase, now, cfg, cold_ends, warmth)
    if not heating_allowed and not warmups:
        # The conventional strategy will see to a room set by hand, too.
        demand = replace(demand, resting=True, wanted=False)
    elif any(_calling(r) for r in rooms):
        demand = replace(demand, wanted=True, recovering=True)
    return GentleRoomsStep(new, demand, tuple(events))


def _would_call(room, cfg) -> bool:
    """Whether Evohome has this valve open, or soon may. Unknown counts as yes."""
    if room.zone_target is None or (room.valve or 0.0) > 0.0:
        return True
    return room.zone_target >= room.zone - cfg.calls_from_k


def radiators_shut(state: GentleRoomsState, rooms: list[GentleRoom], valve: bool | None) -> bool:
    """No radiator is taking hot water, as far as is known.

    The zone valve's "off" can be heard 20 minutes late, so an "on" is not believed when
    every radiator valve reads shut. Its "on" can be missed, so neither is an "off" with a
    radiator well open.
    """
    if state.spared or any(r.valve is not None and r.valve >= WELL_OPEN for r in rooms):
        return False
    return valve is False or (
        bool(rooms) and all(r.valve is not None and r.valve <= SHUT for r in rooms)
    )


def flowing(state: GentleRoomsState, rooms: list[GentleRoom]) -> bool | None:
    """Whether a radiator that was told to open reads open; None: not known, or none was told.

    One that is still open but about to shut does not count.
    """
    valves = [r.valve for r in rooms if r.room_id in state.opened]
    if any(v is not None and v >= WELL_OPEN for v in valves):
        return True
    return False if valves and None not in valves else None


def _calling(room) -> bool:
    """A room that is not HHO's is short of what its own thermostat asks for."""
    return (
        not room.controllable
        and not room.window
        and None not in (room.zone, room.zone_target)
        and room.zone_target - room.zone >= 0.2
        and (room.valve or 0.0) >= 0.3
    )


def _demand(state, known, phase, now, cfg, cold_ends=None, warmth=None) -> GentleDemand:
    def short(key):
        return round(state.levels[key] - known[key].air, 2)

    heated = [k for k in state.opened if not known[k].circulation]
    if phase == BURN:
        # Once lit, go on until every open room is satisfied or the water band is full.
        wanted = bool(heated)
    else:
        wanted = bool(heated) and (
            sum(known[k].rated_kw for k in heated) >= cfg.start_kw
            or any(short(k) >= cfg.start_short_k or known[k].starts_alone for k in heated)
        )
    main = [k for k, r in known.items() if r.main and not r.window]
    lead = max(main, key=short) if main else None
    comfort = [k for k, r in known.items() if r.comfort and not r.window]
    rising = [k for k in state.warmups if k in known and not known[k].window]
    # Only main rooms raise the power and the water, each by the size of its radiator.
    # One without a target now is kept in mind, but asks for nothing.
    warming = [k for k in rising if k in main and known[k].target is not None]
    if cold_ends is not None and now > cold_ends:
        warming = [k for k in warming if state.warmups[k] <= cold_ends]
    behind_by = [
        round(state.targets[k] - known[k].air, 2)
        for k in main
        if k in state.opened and known[k].target is not None
    ]
    size = sum(known[k].rated_kw for k in warming)
    # By the target itself: a top-up is no reason for more power.
    under = {k: max(0.0, round(state.targets[k] - known[k].air, 2)) for k in warming}
    behind = sum(known[k].rated_kw * under[k] for k in warming)
    biggest = max(warming, key=lambda k: known[k].rated_kw, default=None)
    steady = [k for k in warming or main if known[k].target is not None]
    largest = max(steady, key=lambda k: known[k].rated_kw, default=None)
    hold = None
    if largest and warmth:
        hold = holding_water(state.targets[largest], warmth.outdoor, warmth.holding.get(largest))
    return GentleDemand(
        wanted=wanted,
        lead=lead,
        lead_short=short(lead) if lead else 0.0,
        recovering=any(short(k) >= 0.15 for k in {*main, *comfort, *rising}),
        behind=max(behind_by, default=None),
        warming=round(behind / size, 2) if size else 0.0,
        warming_lead=under[biggest] if warming else 0.0,
        warming_worst=max(under.values(), default=None),
        warming_for=min((state.warmups[k] for k in warming if under[k]), default=None),
        open_kw=round(sum(known[k].rated_kw for k in state.opened), 2),
        hold=hold,
    )


def join_burn(
    state: GentleRoomsState,
    rooms: list[GentleRoom],
    now: datetime,
    cfg: GentleRoomConfig = GentleRoomConfig(),
    *,
    heating_allowed: bool = True,
) -> GentleRoomsState:
    """A burn is starting: rooms near their level join until enough radiator is open.

    The neediest join first, and of two alike the bigger radiator. Two small radiators took
    the water through its band in 8.5 minutes on 23 Dec 2026; with 9 kW or more open a burn
    lasted 14-51.
    """

    def short(room):
        return round(state.levels[room.room_id] - room.air, 2)

    opened = dict(state.opened)
    heated = [r for r in rooms if not r.circulation]
    capacity = sum(r.rated_kw for r in heated if r.room_id in opened)
    able = [
        r
        for r in heated
        if r.room_id not in opened
        and r.room_id in state.levels
        and r.controllable
        and not r.window
        and ((heating_allowed and not r.early) or r.room_id in state.warmups)
        and None not in (r.air, r.zone)
        and short(r) >= -cfg.join_over_k
    ]
    for room in sorted(able, key=lambda r: (-short(r), -r.rated_kw)):
        if capacity >= cfg.join_kw:
            break
        opened[room.room_id] = now
        capacity += room.rated_kw
    return replace(state, opened=opened)
