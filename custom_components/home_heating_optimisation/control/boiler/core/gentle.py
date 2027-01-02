"""Gentle heating, boiler side: long low burns, and pauses that stop only the flame.

The conventional strategy lets Evohome's call start and stop the boiler, so the radiators
swing between hot and cold. Gentle heating keeps the call and the pump on and steers the
flame with the flow target instead. In a *burn* the target sits well above the water, at the
boiler's lowest power, until the water has warmed through a band round its *aim*. In a *pause*
the target is far below the water: the flame goes out within seconds, the pump carries on, and
the radiators even out. *Idle* is a pause in which no room needs heat. In *hot water* this
module asks for nothing: the conventional strategy has the boiler (``gentle_water`` may raise its
power). It has it at *rest* too, the night, until rooms must begin to warm for the morning.

A *cold start* (a scheduled rise after hours without a burn) is one long, hot burn that eases off
before the rooms are due: see ``warm_start``. When that is over the burn is an ordinary one.

In cold weather one ordinary burn can last all day. So the aim, and with it the power within narrow
limits, follows the main rooms' shortfall inside a burn too: see ``_hold``.

Tried (all but the cold start) on the real house on 23 Dec 2026 with a script: burns of 23-51 minutes, water under
50 C, 31 % power throughout.

Pure functions. ``gentle_step`` returns the next state and what to ask of the boiler, and the
caller writes it (again every 45-60 s: both the target and the power cap lapse on their own).
A ``fault`` means gentle heating must not go on; the caller hands back and confirms it.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta

from .warm_start import WarmNeed, WarmStart, WarmStartConfig, stepped, warm_step

IDLE, BURN, PAUSE, HOT_WATER, REST = "idle", "burn", "pause", "hot_water", "rest"

# Faults: how long each must last is in gentle_step.
NO_READINGS = "no_readings"
VALVE_SHUT = "firing_with_radiator_valve_shut"
FLOW_TOO_HOT = "flow_far_above_target"
CAP_IGNORED = "power_above_cap"
SHORT_BURNS = "repeated_short_burns"
NO_LIGHT = "boiler_did_not_light"
NO_CALL = "no_call_with_rooms_open"
FLAME_STUCK = "flame_did_not_stop"
FLAME_RELIT = "flame_relit_in_pause"
PUMP_STOPS = "pump_stops_in_pause"


@dataclass(frozen=True)
class GentleConfig:
    """The settings of one house and boiler. The defaults are the 23 Dec 2026 trial's."""

    band_k: float = 5.0  # a burn ends this far above the aim, a pause this far below it
    aim_start: float = 35.0  # mean of flow and return, C
    aim_min: float = 31.0
    aim_max: float = 44.0
    aim_step: float = 1.0  # the most the aim moves per cycle
    fire_over_k: float = 15.0  # flow target in a burn: this far above the aim
    fire_max: float = 58.0
    # Flow targets that put the flame out; the next is tried if the pump stops at one.
    pause_targets: tuple[float, ...] = (25.0, 30.0, 33.0)
    power_min: float = 31.0
    power_step: float = 5.0
    power_max: float = 41.0
    # Within a burn the water follows the main rooms, or in a burn that never ends it could not.
    # Their shortfall is averaged over some minutes; from ``hold_from_k`` the aim goes up, to
    # ``hold_aim_per_k`` for each kelvin over ``hold_power_k``. It comes down once they are
    # ``hold_over_target_k`` over: sooner, and the evening's rise finds the water too cool.
    hold_average: timedelta = timedelta(minutes=5)
    hold_jump_k: float = 0.3  # less short by this at once is another room, or another target
    hold_every: timedelta = timedelta(minutes=5)  # a step of the aim, at the most
    hold_from_k: float = 0.25
    hold_base_k: float = 0.1  # less will do up to the water that holds the rooms in this weather
    hold_over_target_k: float = 0.1
    hold_aim_per_k: float = 20.0
    hold_power_k: float = 0.2  # less short than this, the least power will do
    hold_power_after: timedelta = timedelta(minutes=10)  # of flame at the least power
    hold_over_k: float = 4.0  # the power is what brings the water this far over the aim...
    hold_power_per_k: float = 5.0  # ...and this much for each degree that it is under it
    # Deep cold, if the user allows it: a main room this short of its target may have warmer water
    # and more power than the usual highest. They go back as it recovers.
    deep_cold: bool = False
    deep_from_k: float = 0.5
    deep_aim: float = 47.0
    deep_power: float = 50.0
    min_burn: timedelta = timedelta(minutes=4)  # of flame
    # The flame waits for the radiators: they open a minute or two after they are told to, and hot
    # water may be standing in the boiler and pipes until they do. Lit before that, the boiler is
    # at its target within a minute, stops, and keeps itself off for minutes. So the target stays
    # low until a radiator reads open and the water is this far under the burn's target; but no
    # longer than this, for a report can be lost. One small radiator is enough: of the 22 burns of
    # 24-30 Dec 2026 lit with under 3 kW open 21 were long, as the others opened in time. Asking
    # for more would have held up a third of all burns for a minute or more.
    ready_under_k: float = 6.0
    ready_wait: timedelta = timedelta(minutes=5)
    boiler_relights_k: float = 10.0  # the boiler's own rule: not until its water is this far under
    min_pause: timedelta = timedelta(minutes=6)
    first_pause: timedelta = timedelta(minutes=10)  # until circulation has been seen to last
    max_pause: timedelta = timedelta(minutes=45)
    after_hot_water: timedelta = timedelta(minutes=3)
    cold_after: timedelta = timedelta(hours=3)  # without a burn
    cold_for: timedelta = timedelta(hours=3)  # from its first burn, at the longest
    warm: WarmStartConfig = WarmStartConfig()
    # The water, and the flame, take this long to follow a target or limit that came down.
    settle: timedelta = timedelta(minutes=4)
    # The radiator valve's "on" is sometimes heard minutes late, or not at all. Behind a shut
    # valve the water is at its target within a minute or two, so a flame that has burnt this
    # long with the flow still this far under it is heating radiators.
    valve_proof: timedelta = timedelta(minutes=3)
    valve_under_k: float = 2.0


@dataclass(frozen=True)
class GentleReading:
    """The boiler now; None for anything not known or not fresh."""

    flame: bool | None
    call: bool | None  # Evohome's call for heat
    valve: bool | None  # the radiator zone valve
    pump: bool | None
    hot_water: bool | None
    flow: float | None
    supply: float | None  # flow measured away from the heat exchanger
    ret: float | None
    power: float | None

    @property
    def complete(self) -> bool:
        return all(getattr(self, name) is not None for name in self.__dataclass_fields__)

    @property
    def circulating(self) -> bool:
        return bool(self.pump and self.valve and self.call)

    @property
    def mean(self) -> float:
        return round((self.supply + self.ret) / 2, 2)


@dataclass(frozen=True)
class GentleDemand:
    """What the rooms need, from ``gentle_rooms``."""

    wanted: bool = False  # enough open radiator in need to start, or go on with, a burn
    lead: str | None = None  # the main room furthest under its level
    lead_short: float = 0.0
    recovering: bool = False  # a main, comfort or warming-up room is short: relight sooner
    # How far the main room furthest under its target is under it; None with no radiator open
    # in any of them. A top-up counts in a level, but not here.
    behind: float | None = None
    resting: bool = False  # night, and nothing to prepare for: leave the boiler alone
    # How far under their coming targets the main rooms in a warm-up are: by radiator size, the
    # one with the biggest radiator, and the one furthest under (None: none is warming up).
    warming: float = 0.0
    warming_lead: float = 0.0
    warming_worst: float | None = None
    warming_for: datetime | None = None  # the first of the rises of those that are short
    open_kw: float = 0.0  # rated, of every radiator open
    flowing: bool | None = None  # a radiator's valve reads open; None: not known
    hold: float | None = None  # mean water that holds the main rooms in this weather
    night: bool = False  # the night, with the rooms held through it: see ``gentle_step``


@dataclass(frozen=True)
class GentleState:
    phase: str
    since: datetime
    aim: float
    power: float
    pause_index: int = 0
    lit_at: datetime | None = None  # when the present burn's flame came on
    ready: bool = False  # something can take this burn's heat: it may light
    called: bool = False  # the call was heard on since this burn began, or its flame last stopped
    circulation_proven: bool = False
    short_burns: int = 0
    cycle: int = 0
    # Kept apart, because they mean different things: our pauses, the boiler's own stops
    # and Evohome dropping the call.
    pauses: int = 0
    boiler_stops: int = 0
    lost_calls: int = 0
    last_burn_at: datetime | None = None
    cold_at: datetime | None = None  # when the last burn from cold began
    from_rest: bool = False  # the next burn is the first after the night
    asked: float = 0.0  # the hottest flow target of late in this burn...
    asked_at: datetime | None = None  # ...and when it was last in force
    limit: float = 0.0  # the same for the power limit
    limit_at: datetime | None = None
    warm: WarmStart = WarmStart()  # the warm-up from cold
    # The radiator valve is taken as open, and the call as on, though not heard: until either is
    # heard to have changed, the pump stops with no call heard, or the next burn.
    valve_taken: bool = False
    call_heard: bool = False  # the call has been heard on meanwhile
    behind: float | None = None  # ``GentleDemand.behind``, averaged over this burn
    behind_at: datetime | None = None
    aimed_at: datetime | None = None  # when the aim last moved, or this burn began
    timers: dict = field(default_factory=dict)  # how long a condition has held; per phase


@dataclass(frozen=True)
class GentleStep:
    state: GentleState
    target: float | None  # flow target to hold; None: the conventional strategy decides
    cap: float | None  # power cap to hold, %; None: no gentle cap
    event: str | None = None  # why the phase or the power changed, for the journal
    fault: str | None = None


def initial_state(now: datetime, cfg: GentleConfig = GentleConfig()) -> GentleState:
    return GentleState(IDLE, now, cfg.aim_start, cfg.power_min)


def fire_target(aim: float, cfg: GentleConfig) -> float:
    """Only as hot as the band needs: its upper edge and the boiler's own margin."""
    highest = cfg.fire_max + max(0.0, aim - cfg.aim_max)
    return min(highest, float(round(aim + cfg.fire_over_k)))


def rested(state: GentleState, now: datetime, cfg: GentleConfig = GentleConfig()) -> bool:
    """No burn for hours: the radiators and pipes are cold. Unknown counts as not."""
    return state.last_burn_at is not None and now - state.last_burn_at >= cfg.cold_after


def cold_starting(
    state: GentleState, demand: GentleDemand, now: datetime, cfg: GentleConfig
) -> bool:
    """A warm-up is under way that began from cold radiators.

    One whose rise has come goes on until its rooms are there (``gentle_rooms`` says when to give
    up), but a later rise is not a cold start for that.
    """
    if demand.warming_worst is None or state.cold_at is None:
        return False
    ends, rise = state.cold_at + cfg.cold_for, demand.warming_for
    return now <= ends or (rise is not None and rise <= min(ends, now))


def _warming(
    state: GentleState,
    reading: GentleReading,
    demand: GentleDemand,
    now: datetime,
    cfg: GentleConfig,
) -> WarmStart:
    """The warm-up from cold, one look further."""
    need = None
    if cold_starting(state, demand, now, cfg):
        need = WarmNeed(
            demand.warming,
            demand.warming_lead,
            demand.warming_worst,
            demand.warming_for or now,
            demand.open_kw,
            demand.hold,
        )
    return warm_step(state.warm, reading, need, cfg.power_min, now, cfg.warm)


def _blind(state: GentleState, demand: GentleDemand, cfg: GentleConfig) -> WarmStart:
    """The warm-up while a reading is missing: no more than the least power, and nothing at all
    once no room is warming up. Its target stays, or the flame would go out for one lost message."""
    warm = state.warm
    needed = demand.wanted and demand.warming_worst is not None and demand.open_kw > 0
    if not warm.on or not needed:
        return warm.off()
    return replace(warm, power=cfg.power_min, much_since=None, much_at=None)


def _ready(
    reading: GentleReading,
    demand: GentleDemand,
    target: float,
    waited: timedelta,
    cfg: GentleConfig,
) -> bool:
    """Whether a burn may light: a radiator is open and the water is well under its target."""
    if waited >= cfg.ready_wait:
        return True
    return demand.flowing is not False and reading.flow <= target - cfg.ready_under_k


def _next_aim(state: GentleState, demand: GentleDemand, cfg: GentleConfig) -> float:
    """Warmer water while a main room is short, cooler once it is over."""
    move = 0.0
    if demand.lead and demand.lead_short >= 0.15:
        move = cfg.aim_step
    elif demand.lead and demand.lead_short <= -0.1:
        move = -cfg.aim_step
    highest = max(cfg.aim_max, _warmest(demand.behind or 0.0, demand.hold, cfg))
    return max(cfg.aim_min, min(highest, state.aim + move))


def _base(hold: float | None, cfg: GentleConfig) -> float:
    """The aim whose water holds the main rooms; no less than where aims begin."""
    if hold is None:
        return cfg.aim_start
    return min(cfg.aim_max, max(cfg.aim_start, float(round(hold - cfg.hold_over_k))))


def _warmest(behind: float, hold: float | None, cfg: GentleConfig) -> float:
    """The aim that this shortfall asks for at the most, over the water that holds the rooms."""
    highest = cfg.deep_aim if cfg.deep_cold and behind >= cfg.deep_from_k else cfg.aim_max
    asked = _base(hold, cfg) + round(cfg.hold_aim_per_k * max(0.0, behind - cfg.hold_power_k))
    return min(highest, asked)


def _hold(
    state: GentleState,
    reading: GentleReading,
    demand: GentleDemand,
    now: datetime,
    cfg: GentleConfig,
    lit_at: datetime,
) -> GentleState:
    """An ordinary burn with the flame on, one look further: the water as warm as the main rooms'
    shortfall asks for, and no more power than brings it there."""
    if demand.behind is None:
        aim = min(state.aim, cfg.aim_max)  # what deep cold allowed was for a main room
        return replace(state, aim=aim, power=cfg.power_min, behind=None, behind_at=None)
    behind = demand.behind
    if state.behind is not None and behind > 0 and behind > state.behind - cfg.hold_jump_k:
        share = max(0.0, min(1.0, (now - state.behind_at) / cfg.hold_average))
        behind = state.behind + (behind - state.behind) * share
    aim, aimed_at = state.aim, state.aimed_at or now  # a new burn has just had its step
    if now - aimed_at >= cfg.hold_every:
        warmest, base = _warmest(behind, demand.hold, cfg), _base(demand.hold, cfg)
        cooler = demand.hold is not None and aim < base
        if aim > cfg.aim_max and warmest <= aim - cfg.aim_step:
            aim = max(cfg.aim_max, aim - cfg.aim_step)
        elif behind >= cfg.hold_from_k or (behind >= cfg.hold_base_k and cooler):
            aim = max(aim, min(warmest, aim + cfg.aim_step))
        elif behind < -cfg.hold_over_target_k:
            aim = min(aim, max(cfg.aim_start, aim - cfg.aim_step))
        if aim != state.aim:
            aimed_at = now
    power = cfg.power_min
    short = cfg.hold_power_k if demand.hold is None else cfg.hold_base_k
    if behind >= short and now - lit_at >= cfg.hold_power_after:
        exact = power + cfg.hold_power_per_k * (aim + cfg.hold_over_k - reading.mean)
        most = cfg.deep_power if aim > cfg.aim_max else cfg.power_max
        power = stepped(exact, state.power, cfg.power_step, power, most)
    return replace(state, aim=aim, power=power, behind=behind, behind_at=now, aimed_at=aimed_at)


def with_valve(state: GentleState, reading: GentleReading) -> GentleReading:
    """The reading, with a valve taken as open, and its call as on, though not heard."""
    if reading.flame and reading.call is False:
        reading = replace(reading, call=True)  # there is no flame without one
    if not state.valve_taken or reading.valve is not False:
        return reading
    return replace(reading, valve=True, call=None if reading.call is None else True)


def _still_taken(state: GentleState, reading: GentleReading) -> bool:
    if reading.valve or (state.call_heard and reading.call is False):
        return False
    # The pump runs on for three minutes after a call and no longer.
    return not (reading.call is False and reading.pump is False)


def gentle_step(
    state: GentleState,
    reading: GentleReading,
    demand: GentleDemand,
    now: datetime,
    cfg: GentleConfig = GentleConfig(),
    *,
    water_done: bool = False,
) -> GentleStep:
    """One look at the boiler: the next state, and what to ask for until the next look.

    ``water_done``: the hot water run is known to be over, so nothing more need be waited for.
    """
    if state.valve_taken:
        taken = _still_taken(state, reading)
        heard = taken and (state.call_heard or bool(reading.call))
        state = replace(state, valve_taken=taken, call_heard=heard)
    call, open_heard = reading.call, reading.valve  # as heard
    reading = with_valve(state, reading)
    if state.aim > cfg.aim_max and not cfg.deep_cold:  # no longer allowed
        state = replace(state, aim=cfg.aim_max, power=min(state.power, cfg.power_max))
    timers = dict(state.timers)
    aim, power = state.aim, state.power

    def burns_at(new: GentleState) -> tuple[float, float]:
        if new.warm.on:
            return new.warm.target, new.warm.power
        return fire_target(new.aim, cfg), new.power

    def asks(new: GentleState) -> tuple[float | None, float | None]:
        if new.phase in (HOT_WATER, REST):
            return None, None
        if new.phase != BURN:
            return cfg.pause_targets[new.pause_index], new.power
        target, limit = burns_at(new)
        # A flame that is on is not put out, but it may be an old reading: it proves nothing.
        lit = new.ready or reading.flame
        return target if lit else cfg.pause_targets[new.pause_index], limit

    def held(name: str, condition: bool, seconds: float) -> bool:
        if not condition:
            timers.pop(name, None)
            return False
        return (now - timers.setdefault(name, now)).total_seconds() >= seconds

    def stay(event=None, fault=None, **changes) -> GentleStep:
        new = replace(state, timers=timers, **changes)
        return GentleStep(new, *asks(new), event, fault)

    def go(phase: str, event: str, **changes) -> GentleStep:
        fresh = {"phase": phase, "since": now, "timers": {}, "lit_at": None, "ready": False}
        fresh |= {"called": False}
        fresh |= {"asked_at": None, "limit_at": None}
        fresh |= {"behind": None, "behind_at": None, "aimed_at": None, "power": cfg.power_min}
        new = replace(state, **fresh | changes)
        if phase not in (BURN, PAUSE):  # the burn after a pause has ``_next_aim``
            new = replace(new, aim=min(new.aim, cfg.aim_max))
        if phase != BURN:
            new = replace(new, warm=new.warm.off())
        else:
            ready = _ready(reading, demand, burns_at(new)[0], timedelta(), cfg)
            new = replace(new, ready=ready)
        return GentleStep(new, *asks(new), event)

    if state.phase == REST:
        if reading.hot_water:
            # The radiators make way at night too. The burn after it is still one from cold.
            return go(HOT_WATER, "hot_water_wanted", from_rest=True)
        return stay() if demand.resting else go(IDLE, "night_over", from_rest=True)
    if state.phase == IDLE and demand.resting:
        return go(REST, "night")
    # Hot water comes first, whatever else is missing.
    if reading.hot_water and state.phase != HOT_WATER:
        return go(HOT_WATER, "hot_water_wanted")
    if held("missing", not reading.complete, 120):
        return stay(fault=NO_READINGS)
    if not reading.complete:
        for name in ("valve", "proof"):  # what was not seen proves nothing
            timers.pop(name, None)
        if state.warm.on and reading.flame is False:
            # The boiler stopping itself is seen all the same: the valve must be proven again.
            state = replace(state, valve_taken=False, call_heard=False)
        return stay(warm=_blind(state, demand, cfg))
    if state.phase == HOT_WATER:
        off = not reading.hot_water
        if held("off", off, cfg.after_hot_water.total_seconds()) or (off and water_done):
            return go(REST if demand.resting else IDLE, "hot_water_finished")
        return stay()

    if state.phase == BURN and reading.flame:
        state = replace(state, last_burn_at=now)
    rising = demand.warming_worst is not None
    if demand.night and rising and not (state.cold_at and now - state.cold_at <= cfg.cold_for):
        # Held through the night, the radiators are not cold, but the morning's climb is the same.
        state = replace(state, cold_at=now, warm=WarmStart())
    was_warm = state.warm.on
    state = replace(state, warm=_warming(state, reading, demand, now, cfg))
    warm = state.warm.on
    if was_warm and not warm:
        # On from here with the water that holds the rooms, not with what yesterday ended on.
        aim = max(aim, _base(demand.hold, cfg))
        state = replace(state, aim=aim)
    asked, power = fire_target(aim, cfg), state.power
    if warm:
        asked, power = state.warm.target, state.warm.power
        # What the burn had before it is not to come back when the warm-up ends.
        fresh = {"power": cfg.power_min, "behind": None, "behind_at": None, "aimed_at": None}
        state = replace(state, **fresh)
    target = asked
    if state.phase == BURN:
        # A target that comes down leaves hotter water behind it for a while, which is neither a
        # shut valve nor a boiler that does not listen. It proves nothing the other way either.
        lately = state.asked_at is not None and now - state.asked_at <= cfg.settle
        if not lately or target >= state.asked:
            state = replace(state, asked=target, asked_at=now)
        target = state.asked
        # The flame follows a limit that came down within the minute, but may be heard later.
        lately = state.limit_at is not None and now - state.limit_at <= cfg.settle
        if not lately or power >= state.limit:
            state = replace(state, limit=power, limit_at=now)
        power = state.limit
    age = now - state.since
    mean, flame, circulating = reading.mean, reading.flame, reading.circulating
    if state.phase == BURN and not state.ready:
        state = replace(state, ready=_ready(reading, demand, asked, age, cfg))
    if state.phase == BURN and not state.valve_taken:
        # The water tells whether the valve is shut; that it was not heard to open does not.
        # Conventional control may just have left hot water, which tells nothing yet.
        near = reading.flow >= target - cfg.valve_under_k
        firing = flame and not reading.valve
        # A warm-up keeps its target close to the water, valve or no valve, so there it proves
        # nothing. A shut valve shows as the boiler stopping itself, again and again: that ends
        # the warm-up, and the ordinary burn after it is judged here.
        lit_for = now - state.lit_at if state.lit_at else timedelta()
        if held("valve", firing and near and lit_for >= timedelta(minutes=2) and not warm, 20):
            return stay(fault=VALVE_SHUT)
        under = reading.flow < asked - cfg.valve_under_k
        # Nor can the target move away from the water at its highest: a flame that lasts there
        # is heating radiators too.
        top = warm and asked >= cfg.warm.flow_max
        if held("proof", firing and (under or top), cfg.valve_proof.total_seconds()):
            state = replace(state, valve_taken=True, call_heard=bool(call))
            reading = with_valve(state, reading)
    # Not at once: the conventional strategy may just have left hotter water and a flame.
    hot = reading.flow >= target + 10
    if held("hot", flame and hot and age > timedelta(minutes=2), 30):
        return stay(fault=FLOW_TOO_HOT)
    # Every ignition surges to about 55 % for some seconds, so the first minutes do not count.
    over = state.phase == BURN and age > timedelta(minutes=3) and reading.power > power + 6
    if held("power", flame and over, 120):
        return stay(fault=CAP_IGNORED)

    if state.phase == BURN:
        lit_at = state.lit_at or (now if flame else None)
        state = replace(state, called=state.called or bool(call))
        if lit_at and not flame:
            brief = now - lit_at < cfg.min_burn
            if state.called and not reading.call:
                # Evohome's own on-off cycle ended a call that began before the rooms were
                # opened. It comes back for them, and the burn goes on; NO_CALL if it does not.
                changes = {"lit_at": None, "lost_calls": state.lost_calls + 1, "called": False}
                # Not the boiler's doing, so not counted; but a long flame ends the count.
                return stay("call_lost", short_burns=state.short_burns if brief else 0, **changes)
            # A call that was never heard cannot be said to have ended: short flames count then
            # too, or the boiler could go on and off behind a shut valve without anyone knowing.
            short = state.short_burns + 1 if brief else 0
            if warm and short >= cfg.warm.stops_most:
                # The radiators take less than it gives: ordinary burns and pauses from here.
                ended = replace(state.warm.off(), over=True, over_kw=demand.open_kw)
                state, warm, short = replace(state, warm=ended), 0, 0
            if short >= 3:
                return stay(fault=SHORT_BURNS, short_burns=short)
            if not reading.call:
                lost = state.lost_calls + 1
                return stay("call_lost", lit_at=None, lost_calls=lost, short_burns=short)
            stops = state.boiler_stops + 1
            if warm:
                # It is to light again as soon as it can: a pause would only lose time.
                changes = {"lit_at": None, "short_burns": short, "boiler_stops": stops}
                # A valve that shut is one reason to stop, so it must be proven again.
                changes |= {"valve_taken": False, "call_heard": False}
                timers.pop("proof", None)
                return stay("boiler_stopped_itself", **changes)
            return go(
                PAUSE,
                "boiler_stopped_itself",
                short_burns=short,
                boiler_stops=stops,
                valve_taken=False,
            )
        if not demand.wanted:
            return go(PAUSE, "no_room_needs_heat", pauses=state.pauses + 1)
        full = mean >= aim + cfg.band_k
        if flame and circulating and full and now - lit_at >= cfg.min_burn and not warm:
            return go(PAUSE, "water_reached_band_top", short_burns=0, pauses=state.pauses + 1)
        # With hot water left by a warm-up, and little radiator open, it may not light for long:
        # no fault yet if that water is known to go through a radiator.
        unlit = state.ready and bool(reading.call) and not flame
        hot = reading.flow > target - cfg.boiler_relights_k and open_heard and demand.flowing
        if held("no_light", unlit and not hot, 900) or held("no_light_hot", unlit, 2700):
            return stay(fault=NO_LIGHT)
        if held("no_call", not reading.call, 900):
            return stay(fault=NO_CALL)
        if flame and not warm:
            before, state = state.power, _hold(state, reading, demand, now, cfg, lit_at)
            if before == cfg.power_min < state.power:
                return stay("power_raised", lit_at=lit_at)
            if before > cfg.power_min == state.power:
                return stay("power_lowered", lit_at=lit_at)
        return stay(lit_at=lit_at)

    if held("flame", flame, 90):
        return stay(fault=FLAME_STUCK if age < timedelta(seconds=200) else FLAME_RELIT)
    if state.phase == IDLE:
        # The warm-up itself may begin a little after the burn, so only the cold is noted here.
        # The night's short conventional burns do not count: the first burn after it is one too.
        from_cold = state.from_rest or rested(state, now, cfg)
        # One that only holds the rooms at night is not the start of the morning's warm-up.
        from_cold = from_cold and (rising or not demand.night)
        if demand.wanted and (from_cold or warm or not circulating or mean < aim):
            event = "burn_from_cold" if from_cold else "rooms_need_heat"
            if from_cold:
                state = replace(state, cold_at=now, warm=WarmStart())
                state = replace(state, warm=_warming(state, reading, demand, now, cfg))
            return go(BURN, event, from_rest=False, valve_taken=False)
        return stay()

    if held("pump", reading.call and reading.valve and not reading.pump, 60):
        if state.pause_index + 1 >= len(cfg.pause_targets):
            return stay(fault=PUMP_STOPS)
        timers.clear()
        return stay("pump_stopped_trying_next_target", pause_index=state.pause_index + 1)
    proven = state.circulation_proven or (circulating and age >= cfg.first_pause)
    if not demand.wanted:
        if age >= cfg.min_pause:
            return go(IDLE, "no_room_needs_heat", circulation_proven=proven)
        return stay(circulation_proven=proven)
    relight = aim if demand.recovering else aim - cfg.band_k
    if age >= (cfg.min_pause if proven else cfg.first_pause) and (
        not circulating or warm or mean <= relight or age >= cfg.max_pause
    ):
        return go(
            BURN,
            "water_cooled",
            aim=state.aim if warm else _next_aim(state, demand, cfg),
            cycle=state.cycle + 1,
            circulation_proven=proven,
            valve_taken=False,  # every burn proves it again
        )
    return stay(circulation_proven=proven)
