"""Gentle heating as one system: a single plan for the boiler and every radiator.

The house is heated as a whole. Which radiators are open decides whether a burn is worth
starting, a burn that is starting recruits radiators, hot water turns them down, and the
rooms' shortfall sets how warm the water is. If the boiler and the rooms each worked that out
on their own timer they would act on different pictures, so ``house_step`` decides once and
returns a plan; the boiler and room coordinators only carry it out.

A fault ends the plan for both sides together: no boiler target, no cap, no steered room.

Pure functions.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta

from .boiler.core.gentle import (
    BURN,
    HOT_WATER,
    REST,
    GentleConfig,
    GentleDemand,
    GentleReading,
    GentleState,
    gentle_step,
    initial_state,
    rested,
    with_valve,
)
from .gentle_rooms import (
    GentleRoom,
    GentleRoomConfig,
    GentleRoomsState,
    flowing,
    join_burn,
    radiators_shut,
    rooms_step,
)
from .gentle_warmup import Warmth
from .gentle_water import WaterConfig, WaterRun, radiators_off, water_power

ROOMS_EVERY = timedelta(seconds=60)
WARM_WATER_C = 30.0  # mean of flow and return that warms a room


@dataclass(frozen=True)
class HouseConfig:
    boiler: GentleConfig = GentleConfig()
    rooms: GentleRoomConfig = GentleRoomConfig()
    water: WaterConfig = WaterConfig()


@dataclass(frozen=True)
class HouseState:
    boiler: GentleState
    rooms: GentleRoomsState = GentleRoomsState()
    demand: GentleDemand = GentleDemand()
    rooms_at: datetime | None = None  # when the rooms were last looked at
    may_heat: tuple = ()  # what was allowed then: a change is acted on at once
    water_ends: datetime | None = None  # radiators' time limit, also in the minutes after a run


@dataclass(frozen=True)
class HousePlan:
    state: HouseState
    target: float | None  # flow target; None: the conventional strategy decides
    cap: float | None
    told: dict = field(default_factory=dict)  # room_id -> target for Evohome; others untouched
    events: tuple = ()  # (room_id or "boiler", what)
    fault: str | None = None
    water: WaterRun | None = None
    water_flow: float | None = None  # hot water at more power: the flow target that goes with it


def initial_house(now: datetime, cfg: HouseConfig = HouseConfig()) -> HouseState:
    return HouseState(initial_state(now, cfg.boiler))


def house_step(
    state: HouseState,
    reading: GentleReading,
    rooms: list[GentleRoom],
    now: datetime,
    cfg: HouseConfig = HouseConfig(),
    *,
    heating_allowed: bool = True,
    warmth: Warmth | None = None,
    water: WaterRun | None = None,
    more_power: bool = True,
    night: bool = False,
) -> HousePlan:
    """One look at the whole house. Call it as often as the boiler is read.

    ``water`` is the hot water run as ``gentle_water.water_step`` has it; ``more_power`` is false
    while someone else has a say in the boiler. ``night`` says the rooms are being held through
    the night: the morning's warm-up is then as after a night without heating.
    """
    house, demand, looked = state.rooms, state.demand, state.rooms_at
    ends = state.water_ends if state.boiler.phase == HOT_WATER else None
    ends = water.ends_by if water is not None else ends
    may_turn_down = ends is None or now < ends
    # One warm radiator keeps the hotter water and the extra power from the whole run, so no room
    # is kept warm through a run that is being followed: it is short, and has a time limit.
    spare = water is None
    events: list = []

    # Rises that follow the first burn from cold are part of the same cold start.
    cold_at = state.boiler.cold_at
    cold = (
        night
        or state.boiler.phase == REST
        or state.boiler.from_rest
        or rested(state.boiler, now, cfg.boiler)
        or (cold_at is not None and now - cold_at <= cfg.boiler.cold_for)
    )
    warm_water = (
        reading.complete
        and with_valve(state.boiler, reading).circulating
        and state.boiler.phase != HOT_WATER
        and reading.mean >= WARM_WATER_C
    )
    may_heat = (
        heating_allowed,
        may_turn_down,
        spare,
        frozenset(
            r.room_id
            for r in rooms
            if r.controllable and not r.window and None not in (r.air, r.zone)
        ),
    )

    def look(phase: str) -> None:
        nonlocal house, demand, looked
        step = rooms_step(
            house,
            rooms,
            phase,
            now,
            cfg.rooms,
            heating_allowed=heating_allowed,
            cold=cold,
            warm_water=warm_water,
            warmth=warmth,
            may_turn_down=may_turn_down,
            spare=spare,
            cold_ends=None if cold or cold_at is None else cold_at + cfg.boiler.cold_for,
        )
        house, demand, looked = step.state, step.demand, now
        events.extend(step.events)

    if looked is None or now - looked >= ROOMS_EVERY or may_heat != state.may_heat:
        look(state.boiler.phase)
    done = water is not None and water.over_at is not None and water.done
    # The valves are looked at every time, not once a minute: a burn waits for them.
    demand = replace(demand, flowing=flowing(house, rooms), night=night)
    step = gentle_step(state.boiler, reading, demand, now, cfg.boiler, water_done=done)
    if step.event:
        events.append(("boiler", step.event))
    if step.state.phase != state.boiler.phase:
        # The rooms follow at once: they share a burn, make way for hot water, or come back.
        if step.state.phase == BURN:
            joined = join_burn(house, rooms, now, cfg.rooms, heating_allowed=heating_allowed)
            events.extend((k, "joined") for k in joined.opened if k not in house.opened)
            house = joined
        else:
            look(step.state.phase)
    new = HouseState(step.state, house, demand, looked, may_heat, ends)
    if step.fault:
        return HousePlan(new, None, None, {}, tuple(events), step.fault, water)
    told = {r.room_id: value for r in rooms if (value := house.told(r)) is not None}
    cap, flow = step.cap, None
    if water is not None:
        # Hotter water and more power need everything known now, whatever the phase may bridge,
        # and stop with the time limit: the radiators are about to open.
        sure = more_power and reading.complete and reading.hot_water
        # A valve that was open without being heard has not been heard to shut either.
        valve = None if step.state.valve_taken else reading.valve
        shut = step.state.phase == HOT_WATER and radiators_shut(house, rooms, valve)
        sealed = bool(sure and shut and radiators_off(water, now))
        water, more = water_power(water, reading.flow, reading.ret, sealed, now, cfg.water)
        if more is not None:
            cap, flow = more, cfg.water.flow
    return HousePlan(new, step.target, cap, told, tuple(events), None, water, flow)
