"""Gentle heating: long low burns, pauses with the pump on, and knowing when to give up."""

from dataclasses import replace
from datetime import timedelta

import pytest

from custom_components.home_heating_optimisation.control.boiler.core import gentle
from custom_components.home_heating_optimisation.control.boiler.core.gentle import (
    BURN,
    HOT_WATER,
    IDLE,
    PAUSE,
    REST,
    GentleConfig,
    GentleDemand,
    GentleReading,
    fire_target,
    gentle_step,
    initial_state,
)
from custom_components.home_heating_optimisation.control.boiler.core.warm_start import (
    WarmStartConfig,
)
from custom_components.home_heating_optimisation.control.gentle_house import (
    HouseConfig,
    HouseState,
    house_step,
)
from custom_components.home_heating_optimisation.control.gentle_rooms import (
    GentleRoom,
    GentleRoomsState,
    flowing,
    join_burn,
    rooms_step,
)
from tests.control.gentle_house import DAY, ROOMS, House

HOUR = timedelta(hours=1)

SHORT = {"living": 0.3, "kitchen": 0.2, "study": 0.1, "utility": 0.4}
EVENING = {
    "short": {"living": -0.2, "kitchen": -0.2, "utility": 0.3},
    "outdoor": 7.0,
    "hour": 13.0,
    "evening": True,
    "hot_water": (17100, 20000),
}
LIT = GentleReading(True, True, True, True, False, 44.0, 42.0, 34.0, 31.0)
RESTING = replace(LIT, flame=False, power=0.0, flow=33.0, supply=33.0, ret=32.0)
LIT_COLD = replace(LIT, flow=34.0, supply=33.0, ret=26.0)
WANTED = GentleDemand(True, "living", 0.3)


def everyone(short):
    return dict.fromkeys(ROOMS, short)


# --- the whole house -------------------------------------------------------------------


def test_a_mild_morning_is_long_burns_and_circulating_pauses():
    house = House(short=SHORT).run(5)
    assert house.fault is None
    assert house.boiler.cycle >= 2 and house.boiler.circulation_proven
    assert house.boiler.boiler_stops == house.boiler.lost_calls == 0
    paused = [row for row in house.trace if row[1] == PAUSE]
    assert all(pump for _, _, _, pump, _, _ in paused)
    assert max(flow for *_, flow, _ in house.trace) < 58
    caps = [cap for *_, cap in house.trace]
    assert max(caps) <= 35.0 and caps.count(31.0) > 0.9 * len(caps)


def test_a_warm_house_is_left_alone_but_keeps_circulating():
    house = House(short={**everyone(-0.7), "utility": -0.2}, outdoor=12.0).run(1.4)
    assert house.fault is None
    assert all(pump for t, _, _, pump, _, _ in house.trace if t > 600)
    assert house.air["utility"] < ROOMS["utility"][1] + 1.2


def test_neither_the_circulation_room_nor_one_small_room_starts_a_burn():
    house = House(short={**everyone(-0.6), "utility": 1.0}, outdoor=16.0)
    house.cfg = replace(house.cfg, rooms=replace(house.cfg.rooms, topup_max_k=-9.0))
    assert not house.run(2, until=lambda h: h.boiler.phase == BURN).saw("rooms_need_heat")
    house = House(short={**everyone(-0.7), "study": 0.1}, outdoor=14.0).run(0.7)
    assert house.saw("study opened") and not house.saw("rooms_need_heat")


def test_rooms_close_to_their_level_share_a_burn():
    short = {**everyone(0.05), "study": 0.1, "living": -0.7}
    house = House(short=short, outdoor=9.0).run(1)
    assert len(house.rooms.opened) >= 3


def test_a_main_room_is_held_close_to_its_level():
    house = House(short={"living": -0.3, "kitchen": -0.5, "study": -0.3}, outdoor=6.0)
    over = []
    house.run(1)
    for _ in range(48):
        house.run(1 / 12)
        over.append(house.air["kitchen"] - ROOMS["kitchen"][1])
    assert house.fault is None
    assert min(over) >= -0.2 and max(over) <= 0.6


def test_the_evening_warm_up_hot_water_and_night_drop():
    house = House(**EVENING).run(3)
    assert house.saw("living warmup_started")
    assert house.air["living"] - ROOMS["living"][1] - 1 >= -0.35
    house.run(6.75)
    assert house.fault is None
    assert house.saw("hot_water_wanted") and house.saw("hot_water_finished")
    caps = [cap for *_, cap in house.trace if cap is not None]
    assert max(caps) <= 41.0 and caps.count(31.0) > 0.8 * len(caps)
    assert None in [cap for *_, cap in house.trace]  # hot water is not gentle heating's
    late = [row for row in house.trace if row[0] / 3600 + 13 >= 22.2]
    assert not any(flame for _, _, flame, *_ in late)
    assert not house.rooms.opened and not house.told


def test_radiators_give_way_to_hot_water_unless_their_room_is_short():
    house = House(**EVENING).run(9, until=lambda h: h.boiler.phase == HOT_WATER)
    assert house.target is None and house.cap is None  # the conventional strategy decides
    house.air["living"] = ROOMS["living"][1] + 1 - 1.1
    house.run(0.1)
    assert "living" not in house.told and not house.rooms.opened
    assert len(house.rooms.low) >= 6
    assert all(house.told[k] < house.air[k] for k in house.rooms.low)
    house.run(1, until=lambda h: h.boiler.phase != HOT_WATER)
    house.run(0.05)
    assert not house.rooms.low


def test_a_cold_house_gets_a_small_bump_and_no_more():
    house = House(short=everyone(1.4), outdoor=-3.0).run(5)
    caps = {cap for *_, cap in house.trace}
    assert house.fault is None and max(caps) == 41.0


def test_a_cold_morning_begins_hot_and_arrives_on_gentle_water():
    short = {"living": 1.2, "kitchen": 1.2, "hall": 1.0, "study": 0.5}
    house = House(short=short, outdoor=6.0, hour=4.5, morning=True)
    house.water = house.flow = house.ret = 24.0
    house.run(2.5)
    assert house.fault is None and house.saw("boiler burn_from_cold")
    assert house.saw("boiler night_over")  # until then the conventional strategy has it
    lit = [(ret, cap, target) for _, flame, ret, cap, target in house.returns if flame and cap]
    assert max(cap for _, cap, _ in lit) == 60 and max(target for *_, target in lit) == 67
    assert max(ret for ret, *_ in lit) <= 55
    assert house.boiler.boiler_stops == 0
    assert house.water <= 46 and not house.boiler.warm.on
    assert house.air["living"] >= ROOMS["living"][1] - 0.3


@pytest.mark.parametrize("outdoor,short", [(-3.0, 2.6), (4.0, 2.0), (11.0, 1.0)])
def test_a_warm_up_at_full_power_never_stops_and_has_cooled_down_by_the_rise(outdoor, short):
    cfg = replace(HouseConfig().boiler, warm=WarmStartConfig(power=100.0))
    cfg = replace(HouseConfig(), boiler=cfg)
    shorts = everyone(short) | {"living": short * 1.5}
    house = House(short=shorts, outdoor=outdoor, hour=5.0, morning=True, cfg=cfg)
    house.water = house.flow = house.ret = 24.0
    house.run(1.95)
    assert house.fault is None and house.boiler.boiler_stops == 0
    assert max(cap for *_, cap, _ in house.returns if cap) == 100
    assert max(ret for _, flame, ret, *_ in house.returns if flame) <= 55
    assert house.water <= 46


def test_a_fault_ends_the_plan_for_the_boiler_and_the_rooms_together():
    house = House(short=SHORT, down=(2000, 2900)).run(5)
    assert house.fault and house.target is None and house.cap is None and not house.told


@pytest.mark.parametrize(
    "faults,expected",
    [
        ({"stuck": True}, gentle.FLAME_STUCK),
        ({"no_light": True}, gentle.NO_LIGHT),
        ({"cap_ignored": True}, gentle.CAP_IGNORED),
        ({"valve_shut": (400, 1e9)}, gentle.SHORT_BURNS),
        ({"pump_needs": 40}, gentle.PUMP_STOPS),
        ({"down": (2000, 2900)}, gentle.NO_READINGS),
        ({"trip": (0, 1e9)}, gentle.SHORT_BURNS),
        ({"lost_call": (100, 1e9)}, gentle.NO_CALL),
    ],
)
def test_it_gives_up_when_the_boiler_does_not_behave(faults, expected):
    assert House(short=SHORT, **faults).run(5).fault == expected


@pytest.mark.parametrize("down", [(9000, 9900), (18000, 18900)])
def test_it_gives_up_without_readings_in_a_warm_up_or_hot_water(down):
    house = House(**{**EVENING, "down": down}).run(9.75)
    assert house.fault == gentle.NO_READINGS
    assert down[0] + 120 <= house.t <= down[0] + 150


@pytest.mark.parametrize(
    "faults", [{"down": (2000, 2040)}, {"lost_call": (1500, 1860)}, {"pump_needs": 28}]
)
def test_it_rides_out_a_brief_problem(faults):
    house = House(short=SHORT, **faults).run(5)
    assert house.fault is None
    assert house.boiler.cycle >= 1
    assert house.boiler.pause_index == (1 if "pump_needs" in faults else 0)


def test_a_room_set_by_hand_is_left_alone():
    house = House(short=SHORT)
    house.by_hand["living"] = 21.0
    house.run(3)
    assert "living" not in house.told and not house.saw("living")
    house.by_hand.clear()
    house.air["living"] = 19.5
    house.run(0.05)
    assert house.saw("living opened")
    house.by_hand["living"] = 21.0
    house.run(0.05)
    assert "living" not in house.rooms.opened


# --- one plan --------------------------------------------------------------------------


def looking_at(rooms, now, state=None, **kw):
    boiler = replace(initial_state(DAY), last_burn_at=DAY - timedelta(hours=7))
    return house_step(state or HouseState(boiler), LIT_COLD, rooms, now, **kw)


@pytest.mark.parametrize(
    "change,allowed",
    [({"window": True}, True), ({"controllable": False}, True), ({"air": None}, True), ({}, False)],
)
def test_a_change_that_ends_the_heating_reaches_both_sides_at_once(change, allowed):
    first = looking_at([living(air=19.0)], DAY)
    assert first.told and first.state.boiler.phase == BURN
    seconds = DAY + timedelta(seconds=10)
    room = living(**{"air": 19.0, **change})
    after = looking_at([room], seconds, first.state, heating_allowed=allowed)
    assert not after.told and after.state.boiler.phase == PAUSE
    assert (after.target, after.cap) == (25.0, 31.0)


def test_a_room_with_its_window_open_does_not_lead_the_water():
    state = rooms_step(GentleRoomsState(), [living(air=19.0)], IDLE, DAY).state
    other = GentleRoom("hall", 18.0, 18.0, 19.0, 2.0)
    airing = living(air=17.0, window=True)
    demand = rooms_step(state, [airing, other], BURN, minutes(1)).demand
    assert demand.lead is None and not demand.recovering


def office(**changes):
    return replace(GentleRoom("bedroom_2", 18.5, 18.5, 18.5, 2.0, comfort=True), **changes)


def test_a_short_comfort_room_shortens_the_pause_but_leaves_the_water_alone():
    rooms = [living(air=20.0), office(air=18.2)]
    demand = rooms_step(GentleRoomsState(), rooms, PAUSE, DAY).demand
    assert demand.wanted and demand.recovering
    assert (demand.lead, demand.lead_short, demand.behind) == ("living", 0.0, None)
    paused = replace(initial_state(DAY), phase=PAUSE, circulation_proven=True)
    step = gentle_step(paused, RESTING, demand, minutes(7))  # 32.5: under the aim, over 30
    assert (step.state.phase, step.state.aim, step.cap) == (BURN, 35.0, 31.0)
    plain = rooms_step(GentleRoomsState(), [rooms[0], office(air=18.2, comfort=False)], PAUSE, DAY)
    assert plain.demand.wanted and not plain.demand.recovering


def test_a_comfort_room_is_topped_up_until_its_office_day_ends():
    state = rooms_step(GentleRoomsState(), [office(air=18.2)], IDLE, DAY).state
    state = rooms_step(state, [office(air=18.9)], BURN, minutes(5), warm_water=True).state
    state = rooms_step(state, [office(air=18.6)], IDLE, minutes(30)).state
    assert state.levels["bedroom_2"] == 18.8
    evening = office(air=18.6, target=18.0)
    assert rooms_step(state, [evening], IDLE, minutes(31)).state.levels["bedroom_2"] == 18.0


def test_only_a_main_rooms_warm_up_raises_power_and_water_from_cold():
    rise = {"scheduled": 18.0, "next_scheduled": 18.5, "next_at": minutes(50), "target": 18.0}
    small = office(air=17.8, **rise)
    plan = looking_at([living(air=20.0), small], DAY)
    assert "bedroom_2" in plan.state.rooms.warmups and plan.state.demand.warming == 0
    assert (plan.target, plan.cap) == (50.0, 31.0)


def test_at_night_only_rooms_warming_for_a_rise_are_heated():
    rise = {"scheduled": 18.0, "next_scheduled": 19.2, "next_at": DAY + timedelta(hours=1)}
    rooms = [
        living(air=18.0, target=18.0, **rise),
        GentleRoom("hall", 17.0, 17.0, 18.0, 2.0),
        GentleRoom("utility", 15.0, 15.0, 16.0, 1.7, circulation=True),
    ]
    plan = looking_at(rooms, DAY, heating_allowed=False)
    assert plan.state.boiler.phase == BURN and set(plan.told) == {"living", "utility"}
    assert not looking_at(rooms[1:], DAY, heating_allowed=False).told


def test_the_first_flame_does_not_bring_later_rises_forward():
    rises = {"scheduled": 18.0, "next_scheduled": 18.5, "next_at": DAY + timedelta(hours=1.6)}
    later = GentleRoom("bedroom_2", 18.0, 18.0, 18.0, 2.0, **rises)
    plan = looking_at([living(air=19.0), later], DAY)
    plan = looking_at([living(air=19.0), later], minutes(2), plan.state)
    assert plan.state.boiler.last_burn_at == minutes(2)
    plan = looking_at([living(air=19.0), later], minutes(4), plan.state)
    assert "bedroom_2" not in plan.state.rooms.warmups


# --- the boiler alone ------------------------------------------------------------------


def burning(minutes, **changes):
    start = replace(initial_state(DAY), phase=BURN, lit_at=DAY, **changes)
    return start, DAY + timedelta(minutes=minutes)


def test_the_flow_target_follows_the_aim_up_to_its_limit():
    cfg = GentleConfig()
    assert fire_target(35, cfg) == 50
    assert fire_target(44, cfg) == 58


def test_a_burn_ends_at_the_top_of_the_band():
    state, now = burning(30)
    assert gentle_step(state, LIT, WANTED, now).state.phase == BURN
    step = gentle_step(state, replace(LIT, supply=46.0), WANTED, now)
    assert (step.state.phase, step.target, step.cap) == (PAUSE, 25.0, 31.0)
    assert step.event == "water_reached_band_top" and step.state.pauses == 1


@pytest.mark.parametrize(
    "call,event,stops,lost", [(True, "boiler_stopped_itself", 1, 0), (False, "call_lost", 0, 1)]
)
def test_our_pauses_the_boilers_stops_and_lost_calls_are_counted_apart(call, event, stops, lost):
    state, now = burning(10)
    step = gentle_step(state, replace(LIT, flame=False, call=call), WANTED, now)
    assert step.event == event
    counts = step.state.pauses, step.state.boiler_stops, step.state.lost_calls
    assert counts == (0, stops, lost)


@pytest.mark.parametrize(
    "change,seconds,fault",
    [
        ({"valve": False, "flow": 48.0}, 20, gentle.VALVE_SHUT),
        ({"flow": 60.0}, 30, gentle.FLOW_TOO_HOT),
        ({"power": 40.0}, 120, gentle.CAP_IGNORED),
    ],
)
def test_a_dangerous_reading_must_last_before_it_counts(change, seconds, fault):
    state, now = burning(10)
    reading = replace(LIT, **change)
    state = gentle_step(state, reading, WANTED, now).state
    step = gentle_step(state, reading, WANTED, now + timedelta(seconds=seconds - 1))
    assert step.fault is None
    late = now + timedelta(seconds=seconds)
    assert gentle_step(step.state, reading, WANTED, late).fault == fault
    recovered = gentle_step(step.state, LIT, WANTED, late).state
    assert gentle_step(recovered, reading, WANTED, late).fault is None


def test_a_valve_not_heard_to_open_is_judged_by_the_water():
    """26 Dec 2026, 13:29: the call was heard, the valve was not, and the radiators warmed."""
    state, now = replace(initial_state(DAY), phase=BURN), DAY + timedelta(minutes=2)
    unheard = replace(LIT, valve=False, ret=24.0)
    for second in range(0, 180, 10):
        flow = min(36.0, 20.0 + second / 4)
        reading = replace(unheard, flow=flow, supply=flow)
        step = gentle_step(state, reading, WANTED, now + timedelta(seconds=second))
        assert step.fault is None and not step.state.valve_taken
        state = step.state
    now += timedelta(minutes=3)
    state = gentle_step(state, unheard, WANTED, now).state
    assert state.valve_taken
    # The burn ends as any other, and the pause counts the water as moving.
    now += timedelta(minutes=20)
    state = gentle_step(state, replace(unheard, supply=47.0, ret=38.0), WANTED, now).state
    assert state.phase == PAUSE and state.valve_taken
    resting = replace(RESTING, valve=False)
    later = gentle_step(state, resting, WANTED, now + timedelta(minutes=11)).state
    assert later.phase == PAUSE and later.circulation_proven
    # It goes by the valve again once that is heard, or the call has ended.
    for change in ({"valve": True}, {"call": False}):
        ended = gentle_step(state, replace(resting, **change), WANTED, now).state
        assert not ended.valve_taken
    # Not when hot water starts: a valve open without being heard was not heard to shut.
    wet = gentle_step(state, replace(resting, hot_water=True), WANTED, now).state
    assert wet.phase == HOT_WATER and wet.valve_taken
    # The next burn proves it afresh, and a valve that shut meanwhile is found.
    relit = gentle_step(later, replace(resting, supply=26.0, ret=25.0), WANTED, now + HOUR).state
    assert relit.phase == BURN and not relit.valve_taken
    hot = replace(unheard, flow=49.0)
    for second in (20, 140, 160):
        when = now + HOUR + timedelta(seconds=second)
        step = gentle_step(relit, hot, WANTED, when)
        relit = step.state
    assert step.fault == gentle.VALVE_SHUT


def test_neither_the_call_nor_the_valve_heard():
    """26 Dec 2026, 15:58: a flame, and no word of either relay."""
    state, now = replace(initial_state(DAY), phase=BURN), DAY + timedelta(minutes=2)
    silent = replace(LIT, call=False, valve=False, ret=24.0)
    for second in range(0, 1200, 10):
        when = now + timedelta(seconds=second)
        step = gentle_step(state, silent, WANTED, when)
        assert step.fault is None and step.state.phase == BURN
        state = step.state
    assert state.valve_taken and not state.call_heard
    state = gentle_step(state, replace(silent, supply=47.0, ret=38.0), WANTED, when).state
    assert state.phase == PAUSE and state.valve_taken
    # The pump going on without a flame shows that the call does; it stopping, that it ended.
    resting = replace(RESTING, call=False, valve=False)
    assert gentle_step(state, resting, WANTED, when + timedelta(minutes=5)).state.valve_taken
    ended = gentle_step(state, replace(resting, pump=False), WANTED, when + timedelta(minutes=5))
    assert ended.fault is None and not ended.state.valve_taken
    # Once the call is heard, its end counts.
    heard = gentle_step(state, replace(resting, call=True), WANTED, when).state
    assert heard.valve_taken and heard.call_heard
    assert not gentle_step(heard, resting, WANTED, when).state.valve_taken


@pytest.mark.parametrize("valve_heard", [0, 200])
def test_only_the_call_unheard(valve_heard):
    state, now = replace(initial_state(DAY), phase=BURN), DAY + timedelta(minutes=2)
    for second in range(0, 2000, 10):
        reading = replace(LIT, call=False, valve=second >= valve_heard, flow=40.0)
        when = now + timedelta(seconds=second)
        step = gentle_step(state, reading, WANTED, when)
        assert step.fault is None and step.state.phase == BURN
        state = step.state
    full = replace(LIT, call=False, supply=46.0)
    assert gentle_step(state, full, WANTED, when).event == "water_reached_band_top"


def test_only_an_unbroken_burn_proves_that_the_valve_is_open():
    state, now = replace(initial_state(DAY), phase=BURN), DAY + timedelta(minutes=2)
    unheard = replace(LIT, valve=False, ret=24.0)
    for second, change in ((0, {}), (90, {"flame": False, "ret": None}), (180, {}), (350, {})):
        reading = replace(unheard, **change)
        state = gentle_step(state, reading, WANTED, now + timedelta(seconds=second)).state
        assert not state.valve_taken
    assert gentle_step(state, unheard, WANTED, now + timedelta(seconds=360)).state.valve_taken


def test_hot_water_left_by_conventional_control_is_no_shut_valve():
    state = replace(initial_state(DAY), phase=BURN)
    for second in range(0, 110, 10):
        reading = replace(LIT, valve=False, flow=54.0 - second / 10)
        step = gentle_step(state, reading, WANTED, DAY + timedelta(seconds=second))
        assert step.fault is None
        state = step.state


@pytest.mark.parametrize(
    "silent,apart", [((0, 1500), 0.2), ((3000, 6000), 0.25), ((0, 1e9), 0.5)]
)  # never heard at all: other burns, and so another point of the swing at the end
def test_the_house_is_heated_as_usual_with_the_valve_unheard(silent, apart):
    usual, house = House(short=SHORT).run(5), House(short=SHORT, valve_unheard=silent).run(5)
    assert house.fault is None
    deaf = House(short=SHORT, valve_unheard=silent, call_unheard=silent).run(5)
    assert deaf.fault is None
    assert all(abs(deaf.air[key] - usual.air[key]) <= 0.5 for key in ROOMS)
    assert abs(house.starts - usual.starts) <= 1
    assert all(abs(house.air[key] - usual.air[key]) <= apart for key in ROOMS)


def beginning(reading, flowing, cold=False):
    """A burn that rooms have just been opened for."""
    demand = replace(WANTED, flowing=flowing)
    if cold:
        warming = {"warming": 1.5, "warming_lead": 1.5, "warming_worst": 1.5, "open_kw": 14.0}
        demand = replace(demand, warming_for=DAY + 2 * HOUR, **warming)
    step = gentle_step(replace(initial_state(DAY), from_rest=cold), reading, demand, DAY)
    assert step.state.phase == BURN
    return step, demand


def test_the_flame_waits_for_a_radiator_to_open():
    """30 Dec 2026, 06:17: lit 14 s after the rooms were told and two minutes before a valve
    opened, the boiler was at its target in 40 s and then kept itself off for ten minutes."""
    step, shut = beginning(RESTING, False)
    assert step.target == 25.0 and step.cap == 31.0
    step = gentle_step(step.state, RESTING, shut, DAY + timedelta(minutes=2))
    assert step.target == 25.0
    lit = gentle_step(step.state, RESTING, replace(shut, flowing=True), DAY + timedelta(minutes=2))
    assert lit.target == 50.0
    # One that shuts again does not put the flame out.
    later = DAY + timedelta(minutes=3)
    assert gentle_step(lit.state, RESTING, shut, later).target == 50.0
    # With one open already there is nothing to wait for.
    assert beginning(RESTING, True)[0].target == 50.0


def test_the_flame_does_not_wait_for_ever_nor_for_what_is_not_known():
    step, shut = beginning(RESTING, False)
    for minutes_on, target in ((4.9, 25.0), (5, 50.0)):
        now = DAY + timedelta(minutes=minutes_on)
        assert gentle_step(step.state, RESTING, shut, now).target == target
    assert beginning(RESTING, None)[0].target == 50.0


@pytest.mark.parametrize("cold,target", [(False, 50.0), (True, 67.0)])
def test_a_flame_is_not_put_out_but_does_not_end_the_wait(cold, target):
    """An old reading of the flame may be all that is left of the hot water run before."""
    step, shut = beginning(replace(LIT_COLD, power=31.0), False, cold)
    assert step.target == target and not step.state.ready
    now = DAY + timedelta(seconds=20)
    assert gentle_step(step.state, RESTING, shut, now).target == 25.0


@pytest.mark.parametrize("cold,target", [(False, 50.0), (True, 67.0)])
def test_the_flame_waits_until_hot_water_left_standing_has_gone(cold, target):
    """29 Dec 2026, 04:57 and 14:59: water of 65 C from the cylinder run, and flames of 30 and 20 s."""
    hot = replace(RESTING, flow=65.0, supply=65.0, ret=63.0, pump=False)
    step, opened = beginning(hot, True, cold)
    assert step.state.warm.on == cold and step.target == 25.0
    now = DAY + timedelta(minutes=1)
    cooler = replace(RESTING, flow=target - 5.0)
    assert gentle_step(step.state, cooler, opened, now).target == 25.0
    assert gentle_step(step.state, replace(cooler, flow=target - 6.0), opened, now).target > 48


@pytest.mark.parametrize("cold,flow_after", [(False, 51.0), (False, 40.0), (True, 64.0)])
def test_short_flames_are_counted_with_neither_relay_heard(cold, flow_after):
    """Behind a valve that is shut they would go on for ever. The water may have cooled a little
    by the time that the flame is seen to be out."""
    demand = beginning(RESTING, None, cold)[1]
    state = replace(initial_state(DAY), from_rest=cold)
    lit, target = replace(LIT, call=False, valve=False), 50.0
    out = replace(RESTING, call=False, valve=False)
    for second in range(0, 2400, 10):
        since = second % 300 - 260
        reading = replace(out, flow=flow_after if since < -250 else 35.0)
        if since >= 0:
            reading = replace(lit, flow=target + 1.2)
        step = gentle_step(state, reading, demand, DAY + timedelta(seconds=second))
        state, target = step.state, step.target
        if step.fault:
            break
    # A warm-up gives way to ordinary burns first, and those are counted afresh.
    assert step.fault == gentle.SHORT_BURNS and second <= (1800 if cold else 900)


def test_short_calls_of_evohomes_own_are_not_the_boilers_doing():
    """Three cycles of 20 minutes, each with a flame that ends with the call near the target."""
    state = replace(initial_state(DAY), phase=BURN)
    for second in range(0, 4800, 10):
        into = second % 1200
        call, flame = into < 480, 300 <= into < 480
        reading = replace(LIT if flame else RESTING, call=call, valve=call)
        reading = replace(reading, flow=min(49.0, 30.0 + (into - 300) / 9) if flame else 48.9)
        step = gentle_step(state, reading, WANTED, DAY + timedelta(seconds=second))
        state = step.state
        assert step.fault is None
    assert state.lost_calls >= 3 and state.short_burns == 0


def test_a_long_flame_ends_the_count_of_short_ones_however_it_ends():
    """Short flames with the call unheard, each followed by a long one with it heard."""
    state, counts = replace(initial_state(DAY), phase=BURN), set()
    for second in range(0, 4 * 2400, 10):
        into, healthy = second % 1200, second % 2400 >= 1200
        flame = 300 <= into < (900 if healthy else 480)
        call = healthy and into < 900
        reading = replace(LIT if flame else RESTING, call=call, valve=flame or call)
        step = gentle_step(state, reading, WANTED, DAY + timedelta(seconds=second))
        state = step.state
        assert step.fault is None
        counts.add((healthy and into >= 900, state.short_burns))
    assert counts == {(False, 0), (False, 1), (True, 0)}


def test_the_least_length_of_a_burn_counts_from_its_flame():
    state = replace(initial_state(DAY), phase=BURN, ready=True)
    full = replace(LIT, supply=46.0)
    for minutes_on, phase in ((3.5, BURN), (7, BURN), (7.5, PAUSE)):
        state = gentle_step(state, full, WANTED, DAY + timedelta(minutes=minutes_on)).state
        assert state.phase == phase


def test_one_radiator_told_to_open_will_do_and_one_not_heard_is_not_waited_for():
    def room(key, valve):
        return GentleRoom(key, 19.0, 19.0, 20.0, 6.0, valve=valve)

    told = GentleRoomsState(opened={"a": DAY, "b": DAY})
    assert flowing(told, [room("a", 0.2), room("b", 0.0), room("c", None)]) is False
    assert flowing(told, [room("a", 0.2), room("b", 1.0)]) is True
    assert flowing(told, [room("a", 0.2), room("b", 0.0), room("c", 1.0)]) is False
    assert flowing(told, [room("a", 0.2), room("b", None)]) is None
    assert flowing(GentleRoomsState(), [room("a", 0.0)]) is None


def test_a_pause_relights_sooner_while_a_main_room_is_recovering():
    paused = replace(initial_state(DAY), phase=PAUSE, circulation_proven=True)
    now = DAY + timedelta(minutes=7)
    assert gentle_step(paused, RESTING, WANTED, now).state.phase == PAUSE  # 32.5, not yet 30
    recovering = replace(WANTED, recovering=True)
    assert gentle_step(paused, RESTING, recovering, now).state.phase == BURN
    early = DAY + timedelta(minutes=5)
    assert gentle_step(paused, RESTING, recovering, early).state.phase == PAUSE


@pytest.mark.parametrize("short,aim", [(0.3, 36), (0.0, 35), (-0.1, 34)])
def test_the_aim_moves_one_step_a_cycle(short, aim):
    paused = replace(initial_state(DAY), phase=PAUSE, circulation_proven=True)
    demand = GentleDemand(True, "living", short, True)
    cold = replace(RESTING, supply=30.0, ret=29.0)
    step = gentle_step(paused, cold, demand, DAY + timedelta(minutes=7))
    assert step.state.phase == BURN and step.state.aim == aim


def holding(
    behind, looks, state=None, every=30, reading=LIT, start=0, cfg=GentleConfig(), hold=None
):
    """One long burn, with a main room this far under its target (or a function of the minute)."""
    state = state or burning(0)[0]
    steps = []
    for look in range(looks):
        minute = start + look * every / 60
        short = behind(minute) if callable(behind) else behind
        demand = replace(WANTED, behind=short, lead_short=short or 0.0, hold=hold)
        steps.append(gentle_step(state, reading, demand, DAY + timedelta(minutes=minute), cfg))
        state = steps[-1].state
    assert not any(s.fault for s in steps)
    return steps


def test_in_a_burn_that_does_not_end_the_water_and_power_follow_the_shortfall():
    steps = holding(1.0, 140)
    aims = [s.state.aim for s in steps]
    assert aims[0] == 35.0 and aims[-1] == 44.0  # its highest, a degree every five minutes
    assert all(0 <= b - a <= 1 for a, b in zip(aims, aims[1:], strict=False))
    assert (aims.index(36.0), aims.index(37.0)) == (10, 20)
    caps = [s.cap for s in steps]
    assert set(caps[:20]) == {31.0} and caps[20] > 31.0  # ten minutes at the least power first
    assert max(caps) == 41.0
    assert [s.event for s in steps if s.event] == ["power_raised"]


def test_the_water_is_no_warmer_than_a_small_shortfall_asks_for():
    steps = holding(0.3, 140, reading=replace(LIT, supply=42.6, ret=37.0))  # 39.8 on average
    assert steps[-1].state.aim == 37.0 and steps[-1].cap == 35.0


def test_a_shortfall_at_the_threshold_counts_and_one_under_it_does_not():
    assert holding(0.25, 20)[-1].state.aim == 36.0
    assert holding(0.24, 140)[-1].state.aim == 35.0


def test_one_odd_reading_moves_nothing():
    steps = holding(lambda minute: 0.3 if minute == 6 else 0.1, 60)
    assert {s.state.aim for s in steps} == {35.0} and {s.cap for s in steps} == {31.0}


def test_the_power_goes_back_at_once_and_the_water_step_by_step_once_the_rooms_are_warm():
    warm = holding(1.0, 100)[-1].state
    steps = holding(0.0, 40, warm, start=50)
    assert steps[0].cap == 31.0 and steps[0].event == "power_lowered"
    assert steps[-1].state.aim == warm.aim  # on target: the water that holds it is right
    over = holding(-0.2, 140, steps[-1].state, start=70)
    assert over[9].state.aim > 35.0 and over[-1].state.aim == 35.0  # and no lower in a burn


@pytest.mark.parametrize("behind", [None, 0.1])
def test_without_a_main_room_in_need_the_least_power_is_enough(behind):
    warm = holding(1.0, 100)[-1].state
    after = holding(behind, 30, warm, start=50)
    assert after[-1].cap == 31.0 and after[-1].state.aim == warm.aim


def test_water_that_is_warm_enough_needs_no_more_power():
    hot = replace(LIT, supply=45.0, ret=38.0)  # 41.5 on average
    assert {s.cap for s in holding(0.3, 60, burning(0, aim=37.0)[0], reading=hot)} == {31.0}


DEEP = GentleConfig(aim_start=38.0, deep_cold=True)


def test_in_deep_cold_the_water_may_go_over_its_usual_highest_if_allowed():
    usual = holding(1.0, 200, cfg=replace(DEEP, deep_cold=False))
    assert (max(s.state.aim for s in usual), max(s.cap for s in usual)) == (44.0, 41.0)
    assert max(s.target for s in usual) == 58.0
    steps = holding(1.0, 200, cfg=DEEP)
    assert (steps[-1].state.aim, steps[-1].cap, steps[-1].target) == (47.0, 50.0, 61.0)
    # The extra power comes only with the extra water, and the usual limits are passed first.
    assert all(s.cap <= 41.0 for s in steps if s.state.aim <= 44.0)


def test_a_smaller_shortfall_gets_nothing_extra_in_deep_cold():
    start = burning(0, aim=44.0)[0]
    steps = holding(0.45, 200, start, cfg=replace(DEEP, aim_start=44.0))
    assert steps[-1].state.aim == 44.0 and max(s.cap for s in steps) <= 41.0


def test_the_extra_warmth_eases_off_as_the_room_recovers():
    warm = holding(1.0, 200, cfg=DEEP)[-1].state
    steps = holding(0.3, 80, warm, start=100, cfg=DEEP)
    aims = [s.state.aim for s in steps]
    assert aims[0] == 46.0 and aims[-1] == 44.0  # a degree every five minutes
    assert aims.index(45.0) == 10
    assert all(0 <= a - b <= 1 for a, b in zip(aims, aims[1:], strict=False))
    assert steps[-1].cap <= 41.0
    # Nor does a new burn begin with it, unless the room is still that short.
    paused = replace(warm, phase=PAUSE, circulation_proven=True)
    cold = replace(RESTING, supply=30.0, ret=29.0)
    for behind, aim in ((0.3, 44.0), (1.0, 47.0), (None, 44.0)):
        demand = replace(WANTED, behind=behind, recovering=True)
        step = gentle_step(paused, cold, demand, minutes(110), DEEP)
        assert step.state.phase == BURN and step.state.aim == aim


def test_the_extra_warmth_ends_with_no_main_room_to_warm():
    warm = holding(1.0, 200, cfg=DEEP)[-1].state
    step = holding(None, 1, warm, start=100, cfg=DEEP)[0]
    assert (step.state.aim, step.target, step.cap) == (44.0, 58.0, 31.0)


@pytest.mark.parametrize("between", [IDLE, HOT_WATER])
def test_a_burn_after_idling_or_hot_water_does_not_inherit_the_extra_warmth(between):
    state = holding(1.0, 200, cfg=DEEP)[-1].state
    nobody = replace(WANTED, wanted=False)
    if between == IDLE:
        state = gentle_step(state, LIT, nobody, minutes(101), DEEP).state
        assert state.phase == PAUSE
        state = gentle_step(state, RESTING, nobody, minutes(112), DEEP).state
    else:
        state = gentle_step(state, replace(LIT, hot_water=True), WANTED, minutes(101), DEEP).state
        state = gentle_step(state, RESTING, WANTED, minutes(125), DEEP, water_done=True).state
    assert state.phase == IDLE
    step = gentle_step(state, RESTING, WANTED, minutes(126), DEEP)
    assert (step.state.phase, step.state.aim, step.target) == (BURN, 44.0, 58.0)


def test_switched_off_the_extra_warmth_ends_at_once():
    warm = holding(1.0, 200, cfg=DEEP)[-1].state
    steps = holding(1.0, 40, warm, start=100, cfg=replace(DEEP, deep_cold=False))
    assert {(s.state.aim, s.target) for s in steps} == {(44.0, 58.0)}
    assert max(s.cap for s in steps) <= 41.0


def test_a_new_burn_forgets_the_average_of_the_last():
    state = holding(1.0, 40)[-1].state
    state = gentle_step(state, LIT, replace(WANTED, wanted=False), minutes(20)).state
    assert state.phase == PAUSE and (state.behind, state.aimed_at) == (None, None)
    assert state.power == 31.0


def test_a_warm_up_starts_from_the_least_power_whatever_the_burn_before_it_had():
    state = replace(holding(1.0, 60)[-1].state, cold_at=DAY)
    assert state.power == 41.0
    late = replace(LIT, supply=62.0, ret=53.0)
    step = gentle_step(state, late, warming(1.0), minutes(31))
    assert step.state.warm.on and step.cap < 41.0


def test_readings_lost_in_a_warm_up_do_not_bring_back_the_power_of_the_burn_before_it():
    state = replace(holding(1.0, 60)[-1].state, cold_at=DAY)
    late = replace(LIT, supply=62.0, ret=53.0)
    step = gentle_step(state, late, warming(1.0), minutes(31))
    assert state.power == 41.0 and step.state.warm.on and step.cap == 31.0
    step = gentle_step(step.state, replace(late, ret=None), WANTED, minutes(31.2))
    assert not step.state.warm.on and step.cap == 31.0


def test_another_rooms_small_shortfall_does_not_inherit_the_large_one():
    """The room that was a kelvin short was aired, or set by hand, or its target came down."""
    warm = holding(1.0, 60)[-1].state
    steps = holding(0.1, 20, warm, start=30)
    assert {s.cap for s in steps} == {31.0} and {s.state.aim for s in steps} == {warm.aim}


def test_only_a_main_room_that_is_being_heated_counts_and_by_its_target():
    def behind(room, state=None):
        return rooms_step(state or GentleRoomsState(), [room], BURN, DAY).demand.behind

    assert behind(living(air=19.4)) == 0.6
    assert behind(living(air=19.4, window=True)) is None
    assert behind(living(air=19.4, controllable=False)) is None
    assert behind(office(air=18.0)) is None
    # A top-up keeps it open over its target, and asks for no warmer water.
    state = rooms_step(GentleRoomsState(), [living(air=19.4)], IDLE, DAY).state
    state = rooms_step(state, [living(air=20.4)], BURN, minutes(5), warm_water=True).state
    step = rooms_step(state, [living(air=20.1)], IDLE, minutes(30))
    assert step.state.levels["living"] > 20.1 and step.demand.behind < 0


def warming(short, **changes):
    """The main rooms this far short in the morning, their rise two hours after DAY."""
    kw = {"warming": short, "warming_lead": short, "warming_worst": short, "open_kw": 20.0}
    return replace(WANTED, **kw | {"warming_for": DAY + 2 * HOUR} | changes)


def test_hot_water_left_by_a_warm_up_that_ended_is_no_fault():
    """It is called off with the water at its hottest."""
    (state, _), hot = burning(30, cold_at=DAY), replace(LIT, flow=62.0, supply=40.0, ret=36.0)
    for seconds in range(0, 400, 10):
        now = DAY + timedelta(minutes=5, seconds=seconds)
        step = gentle_step(state, hot, warming(3.0 if seconds < 60 else 0.0), now)
        state = step.state
        if seconds in (50, 60):
            assert step.target == (67.0 if seconds == 50 else 50.0)
        if step.fault:
            break
    # With the boiler going on regardless it is one, once the water has had its time.
    assert (step.fault, 240 < seconds <= 340) == (gentle.FLOW_TOO_HOT, True)


def test_a_flame_slow_to_follow_its_limit_down_is_no_fault():
    state = burning(30, cold_at=DAY)[0]
    for seconds in range(0, 600, 10):
        now = DAY + timedelta(minutes=5, seconds=seconds)
        step = gentle_step(state, replace(LIT, power=58.0), warming(3.0 if not seconds else 0), now)
        state = step.state
        if step.fault:
            break
    assert (step.fault, 240 < seconds <= 380) == (gentle.CAP_IGNORED, True)


def test_a_target_that_came_down_does_not_prove_the_valve_open():
    state = burning(10, cold_at=DAY)[0]
    shut = replace(LIT, valve=False, flow=59.0, supply=38.0, ret=34.0)
    for seconds in range(0, 300, 10):
        now = DAY + timedelta(minutes=10, seconds=seconds)
        step = gentle_step(state, shut, warming(3.0 if seconds < 30 else 0.0), now)
        state = step.state
        assert not state.valve_taken
        if step.fault:
            break
    assert step.fault == gentle.VALVE_SHUT and seconds >= 240


def test_a_long_flame_at_the_highest_target_proves_an_unheard_valve_open():
    """Behind a shut one the boiler would have stopped itself within a minute or two."""
    state = burning(10, cold_at=DAY)[0]
    near = replace(LIT, valve=False, flow=66.5, supply=60.0, ret=50.0)
    for seconds in range(0, 600, 10):
        now = DAY + timedelta(minutes=10, seconds=seconds)
        step = gentle_step(state, near, warming(3.0), now)
        state = step.state
        assert step.fault is None and state.valve_taken is (seconds >= 180)


def test_a_boiler_that_stops_in_a_warm_up_must_prove_its_valve_again():
    state = burning(10, cold_at=DAY, valve_taken=True, call_heard=True)[0]
    unheard = replace(LIT_COLD, valve=False)
    now = DAY + timedelta(minutes=10)
    state = gentle_step(state, unheard, warming(3.0), now).state
    assert state.valve_taken and state.warm.on
    now += timedelta(seconds=10)
    state = gentle_step(state, replace(unheard, flame=False), warming(3.0), now).state
    assert (state.phase, state.valve_taken, state.call_heard) == (BURN, False, False)
    now += timedelta(seconds=10)
    assert not gentle_step(state, unheard, warming(3.0), now).state.valve_taken


@pytest.mark.parametrize("least", [31.0, 100.0])
@pytest.mark.parametrize("shuts", [0, 15])
def test_a_shut_valve_in_a_warm_up_is_found_out(shuts, least):
    """The water goes round through the bypass alone: some 15 l, that lose next to nothing."""
    state = replace(initial_state(DAY), last_burn_at=DAY - 8 * HOUR)
    cfg = GentleConfig(warm=WarmStartConfig(power=least))
    flow, flame, target, cap = 26.0, False, 25.0, 31.0
    for second in range(0, 3600, 10):
        now, minutes = DAY + timedelta(seconds=second), second / 60
        shut = minutes >= shuts
        flame = flow < target - 10 if not flame else flow < target + 1.5
        heat = (cap if flame else 0) * 0.3
        flow += 10 * heat / (4.18 * 15) - 0.02 if shut else (30 + heat - flow) / 30
        kw = {"flame": flame, "power": cap if flame else 0.0, "valve": False, "flow": flow}
        water = replace(LIT, **kw, supply=flow - 2, ret=flow - (4 if shut else 10))
        step = gentle_step(state, water, warming(3.0, warming_for=DAY + 3 * HOUR), now, cfg)
        state, target, cap = step.state, step.target, step.cap
        if step.fault:
            break
    # What it does not lose keeps the flame from lighting again.
    assert step.fault in (gentle.VALVE_SHUT, gentle.SHORT_BURNS, gentle.NO_LIGHT)
    assert minutes - shuts < 25


def test_a_boiler_seen_to_stop_while_a_reading_is_missing_must_prove_its_valve_again():
    state, now = burning(10, cold_at=DAY, valve_taken=True, call_heard=True)
    unheard = replace(LIT_COLD, valve=False)
    state = gentle_step(state, unheard, warming(3.0), now).state
    for flame, taken in ((True, True), (False, False)):
        now += timedelta(seconds=10)
        lost = replace(unheard, ret=None, flame=flame)
        state = gentle_step(state, lost, warming(3.0), now).state
        assert state.valve_taken is taken
    now += timedelta(seconds=10)
    assert not gentle_step(state, unheard, warming(3.0), now).state.valve_taken


def test_a_warm_up_without_its_readings_asks_for_the_least_power():
    state, now = burning(5, cold_at=DAY)
    cfg = GentleConfig(warm=WarmStartConfig(power=100.0))
    step = gentle_step(state, LIT_COLD, warming(3.0), now, cfg)
    assert (step.target, step.cap) == (step.state.warm.target, 100.0)
    asked, lost, second = step.target, replace(LIT_COLD, ret=None), timedelta(seconds=10)
    blind = gentle_step(step.state, lost, warming(3.0), now + second, cfg)
    assert (blind.target, blind.cap, blind.fault) == (asked, 31.0, None)
    # It has it back with its readings, and is no longer after it once nobody needs it.
    assert gentle_step(blind.state, LIT_COLD, warming(3.0), now + 2 * second, cfg).cap == 100.0
    there = warming(0.0, wanted=False, open_kw=1.5)  # only the circulation room is open
    for nobody in (WANTED, warming(3.0, open_kw=0.0), there):
        step = gentle_step(blind.state, lost, nobody, now + 2 * second, cfg)
        assert (step.target, step.cap, step.state.warm.on) == (50.0, 31.0, False)


@pytest.mark.parametrize(
    "rise,hours,cold",
    [
        (None, 2.9, True),
        (None, 3.1, False),
        (2.0, 3.9, True),  # its rise has come, and it is still short
        (3.2, 3.5, False),  # a later rise is no part of the cold start
        (3.6, 3.5, False),
    ],
)
def test_a_cold_start_outlasts_its_three_hours_only_for_a_rise_within_them(rise, hours, cold):
    state = replace(initial_state(DAY), phase=BURN, cold_at=DAY)
    at = None if rise is None else DAY + timedelta(hours=rise)
    demand = warming(1.0, warming_for=at)
    now = DAY + timedelta(hours=hours)
    assert gentle.cold_starting(state, demand, now, GentleConfig()) is cold


def test_a_warm_up_goes_on_in_one_burn_however_warm_the_water():
    state, now = burning(30, cold_at=DAY)
    hot = replace(LIT, flow=60.0, supply=60.0, ret=48.0)
    step = gentle_step(state, hot, warming(2.0), now)
    assert step.state.phase == BURN and step.state.warm.on and step.target == 67.0
    step = gentle_step(step.state, hot, warming(0.1), now + timedelta(seconds=10))
    assert (step.state.phase, step.event) == (PAUSE, "water_reached_band_top")
    assert step.state.warm.there and not step.state.warm.on


def test_a_boiler_that_stops_in_a_warm_up_may_light_again_at_once():
    state, now = burning(10, cold_at=DAY)
    out = replace(LIT, flame=False, power=0.0, flow=55.0, supply=54.0, ret=46.0)
    step = gentle_step(state, out, warming(2.0), now)
    assert (step.state.phase, step.event) == (BURN, "boiler_stopped_itself")
    assert step.target == 67.0 and step.state.boiler_stops == 1
    # Three short burns: the radiators cannot take it. Ordinary heating, and no fault.
    state = step.state
    for n in range(3):
        lit = now + timedelta(minutes=5 * n + 4)
        state = gentle_step(state, LIT, warming(2.0), lit).state
        step = gentle_step(state, out, warming(2.0), lit + timedelta(minutes=1))
        state = step.state
        assert step.fault is None
    assert state.phase == PAUSE and state.warm.over and state.short_burns == 0


def test_the_aim_does_not_climb_during_a_warm_up_and_a_pause_in_it_is_short():
    state = replace(initial_state(DAY), phase=PAUSE, circulation_proven=True, cold_at=DAY)
    warm = replace(RESTING, supply=48.0, ret=46.0)
    step = gentle_step(state, warm, warming(0.6), DAY + timedelta(minutes=7))
    assert step.state.phase == BURN and step.state.aim == 35.0 and step.cap == 60.0
    cold = replace(RESTING, supply=30.0, ret=29.0)
    demand = replace(warming(0.0), recovering=True)
    step = gentle_step(state, cold, demand, DAY + timedelta(minutes=7))
    assert step.state.phase == BURN and step.state.aim == 36.0 and step.cap == 31.0


def test_an_unknown_past_is_not_taken_for_a_cold_start():
    step = gentle_step(initial_state(DAY), RESTING, warming(1.0), DAY)
    assert (step.cap, step.event) == (31.0, "rooms_need_heat")


def test_a_rise_from_warm_water_stays_gentle():
    state = replace(initial_state(DAY), last_burn_at=DAY - timedelta(hours=1))
    demand = warming(1.0)
    step = gentle_step(state, RESTING, demand, DAY)
    assert (step.state.phase, step.cap, step.event) == (BURN, 31.0, "rooms_need_heat")


def test_hot_water_wins_even_with_other_readings_missing():
    state, now = burning(10)
    step = gentle_step(state, GentleReading(*[None] * 4, True, *[None] * 4), WANTED, now)
    assert (step.state.phase, step.target, step.cap) == (HOT_WATER, None, None)


def test_hot_water_must_stay_off_before_gentle_heating_returns():
    state = replace(initial_state(DAY), phase=HOT_WATER)

    def at(seconds, hot_water):
        nonlocal state
        reading = replace(RESTING, hot_water=hot_water)
        state = gentle_step(state, reading, WANTED, DAY + timedelta(seconds=seconds)).state
        return state.phase

    assert at(0, False) == at(170, True) == at(180, False) == at(350, False) == HOT_WATER
    assert at(360, False) == IDLE


def test_a_run_known_to_be_over_need_not_be_waited_for():
    state = replace(initial_state(DAY), phase=HOT_WATER)
    wet = replace(RESTING, hot_water=True)
    assert gentle_step(state, wet, WANTED, DAY, water_done=True).state.phase == HOT_WATER
    step = gentle_step(state, RESTING, WANTED, DAY, water_done=True)
    assert (step.state.phase, step.event) == (IDLE, "hot_water_finished")
    # The cylinder calling again has the boiler back at once.
    assert gentle_step(step.state, wet, WANTED, DAY).state.phase == HOT_WATER


# --- the rooms alone -------------------------------------------------------------------


def living(**changes):
    return replace(GentleRoom("living", 20.0, 20.0, 20.0, 7.47, main=True), **changes)


def minutes(n):
    return DAY + timedelta(minutes=n)


def test_the_warm_up_starts_earlier_the_further_the_room_has_to_go():
    rise = {"scheduled": 20.0, "next_scheduled": 21.0, "next_at": DAY + timedelta(hours=3)}
    # 1 K short: 40 + 140 minutes ahead, which is now
    assert "living" in rooms_step(GentleRoomsState(), [living(**rise)], IDLE, DAY).state.warmups
    from_cold = rooms_step(GentleRoomsState(), [living(**rise)], IDLE, DAY, cold=True)
    assert not from_cold.state.warmups  # a front-loaded start needs half the time
    near = living(air=20.9, **rise)
    assert not rooms_step(GentleRoomsState(), [near], IDLE, DAY).state.warmups


def test_a_rise_of_two_tenths_after_a_shallow_night_still_gets_a_warm_up():
    rise = {"scheduled": 19.0, "next_scheduled": 19.2, "next_at": minutes(30)}
    night = living(air=19.0, target=19.0, **rise)
    step = rooms_step(GentleRoomsState(), [night], IDLE, DAY, heating_allowed=False, cold=True)
    assert "living" in step.state.warmups and "living" in step.state.opened


def after_rise(looks, room=None, **kw):
    """The rooms' state after a rise at DAY + 1 h, looked at (minutes after it, changes) in turn."""
    room, rise = room or living(), DAY + timedelta(hours=1)
    coming = {"scheduled": 18.5, "next_scheduled": 20.0, "next_at": rise}
    before = replace(room, air=18.0, target=18.5, **coming)
    step = rooms_step(GentleRoomsState(), [before], IDLE, DAY, cold=True)
    assert step.state.warmups
    for after, changes in looks:
        kw_now = kw | {k: changes.pop(k) for k in ("heating_allowed",) if k in changes}
        now = rise + timedelta(minutes=after)
        step = rooms_step(step.state, [replace(room, **changes)], BURN, now, **kw_now)
    return step


@pytest.mark.parametrize(
    "looks,warming",
    [
        ([(44, {"air": 19.9})], 0.1),
        ([(46, {"air": 19.0})], 1.0),  # still short: it goes on...
        ([(119, {"air": 19.0})], 1.0),
        ([(120, {"air": 19.0})], None),  # ...for two hours at the most
        ([(46, {"air": 19.8})], None),  # near enough
        ([(46, {"air": 19.8}), (50, {"air": 19.0})], None),  # and once over, it stays over
        ([(50, {"air": 19.0}), (51, {"air": 18.0, "target": 19.6})], None),  # it came down
        ([(50, {"air": 19.0}), (51, {"air": 19.0, "target": 19.8})], 0.8),  # a small move
        ([(20, {"air": 19.9}), (46, {"air": 19.0})], None),  # all this counts from the rise on
        ([(20, {"air": 18.8, "target": 19.5}), (46, {"air": 18.8, "target": 19.5})], None),
        ([(1, {"air": 18.5, "target": 18.5}), (46, {"air": 19.0})], 1.0),  # the schedule was late
        ([(20, {"window": True}), (46, {"air": 18.0})], 2.0),  # aired: still to catch up
        ([(20, {"window": True}), (120, {"air": 18.0})], None),
        ([(50, {"air": 18.0, "target": None}), (60, {"air": 18.0})], 2.0),
        ([(50, {"air": 19.0, "early": True})], None),  # its heating hours are over
        ([(50, {"air": 19.0, "heating_allowed": False})], None),
    ],
)
def test_a_main_room_still_short_goes_on_warming_after_its_rise(looks, warming):
    step = after_rise([(after, dict(changes)) for after, changes in looks])
    assert bool(step.state.warmups) is (warming is not None)
    assert step.demand.warming == (warming or 0.0)
    assert (step.demand.warming_for is None) is (warming is None)


def test_a_room_without_a_target_asks_for_no_extra_power():
    step = after_rise([(50, {"air": 18.0, "target": None})])
    assert step.state.warmups and (step.demand.warming, step.demand.warming_for) == (0.0, None)


def test_other_rooms_stop_warming_three_quarters_of_an_hour_after_their_rise():
    room = office(target=20.0)
    assert after_rise([(44, {"air": 19.0})], room).state.warmups
    assert not after_rise([(46, {"air": 19.0})], room).state.warmups


def test_a_second_rise_has_a_time_limit_of_its_own():
    second = DAY + timedelta(hours=2)
    coming = {"scheduled": 20.0, "next_scheduled": 20.5, "next_at": second}
    step = after_rise([(50, {"air": 19.0, **coming})])
    assert step.state.warmups == {"living": second} and step.state.targets["living"] == 20.5
    for minutes_after, going in ((119, True), (120, False)):
        now = second + timedelta(minutes=minutes_after)
        got = rooms_step(step.state, [living(air=19.0, target=20.5)], BURN, now)
        assert bool(got.state.warmups) is going


def test_a_later_rise_does_not_ride_on_an_earlier_ones_cold_start():
    rises = {"living": DAY + timedelta(hours=2), "kitchen": DAY + timedelta(hours=3.4)}
    state = GentleRoomsState(warmups=dict(rises), targets={"living": 20.0}, levels={"living": 20.0})
    coming = {"scheduled": 17.0, "next_scheduled": 20.0, "next_at": rises["kitchen"]}
    kitchen = living(room_id="kitchen", air=17.0, target=17.0, **coming)
    rooms, now = [living(air=19.6), kitchen], DAY + timedelta(hours=3.1)
    both = rooms_step(state, rooms, BURN, now).demand
    assert both.warming == 1.7
    alone = rooms_step(state, rooms, BURN, now, cold_ends=DAY + timedelta(hours=3)).demand
    assert (alone.warming, alone.warming_for) == (0.4, rises["living"])
    # The house says when that was.
    boiler = replace(initial_state(DAY), phase=BURN, cold_at=DAY, last_burn_at=now, lit_at=DAY)
    plan = house_step(HouseState(boiler, state), LIT_COLD, rooms, now)
    assert plan.state.demand.warming_worst == 0.4


def test_a_top_up_is_no_reason_for_more_power():
    step = after_rise([(10, {"air": 19.7})])
    topped = replace(step.state, levels={"living": 20.4})
    kept = replace(topped, history=((topped.history[-1][0], {"living": 20.6}, {"living"}),))
    now = DAY + timedelta(hours=1, minutes=12)
    got = rooms_step(kept, [living(air=19.7)], BURN, now)
    assert got.state.levels["living"] == 20.4 and got.demand.warming == 0.3


def heated_to(air):
    """The Living room, brought to ``air`` by its own radiator and since closed."""
    state = rooms_step(GentleRoomsState(), [living(air=19.5)], IDLE, DAY).state
    return rooms_step(state, [living(air=air)], BURN, minutes(1), warm_water=True).state


def test_the_top_up_holds_a_radiators_peak_and_fades():
    state = heated_to(20.6)
    level = {
        n: rooms_step(state, [living(air=20.3)], IDLE, minutes(n)).state.levels["living"]
        for n in (2, 120, 181, 241)
    }
    assert level[2] == level[120] == 20.4
    assert level[181] == pytest.approx(20.2, abs=0.01)
    assert level[241] == 20.0


def test_warmth_from_sun_or_cooking_is_not_held():
    state = rooms_step(GentleRoomsState(), [living(air=20.9)], IDLE, DAY).state
    state = rooms_step(state, [living(air=20.3)], IDLE, minutes(5)).state
    assert state.levels["living"] == 20.0


def test_a_peak_left_by_the_conventional_warm_up_is_held_too():
    warm = living(air=20.9, valve=0.8)
    state = rooms_step(GentleRoomsState(), [warm], IDLE, DAY, warm_water=True).state
    state = rooms_step(state, [living(air=20.3, valve=0.1)], IDLE, minutes(60)).state
    assert state.levels["living"] == 20.4


def test_an_open_valve_without_warm_water_has_not_heated_the_room():
    state = rooms_step(GentleRoomsState(), [living(air=19.5)], IDLE, DAY).state
    state = rooms_step(state, [living(air=20.9)], IDLE, minutes(5)).state
    assert rooms_step(state, [living(air=20.3)], IDLE, minutes(9)).state.levels["living"] == 20.0


def test_a_drop_forgets_the_warmth_still_in_the_room():
    state = rooms_step(GentleRoomsState(), [living(air=19.5)], IDLE, DAY).state
    state = rooms_step(state, [living(air=20.0)], BURN, minutes(1), warm_water=True).state
    for n, air in ((2, 20.0), (3, 19.2)):
        room = living(air=air, target=19.0)
        state = rooms_step(state, [room], PAUSE, minutes(n), warm_water=True).state
    assert state.levels["living"] == 19.0


def test_a_target_a_few_seconds_behind_its_rise_is_not_one_that_came_down():
    """30 Dec 2026, 07:00:07: every room was shut for ten minutes, just as a burn began."""
    rise = {"scheduled": 18.5, "next_scheduled": 19.2, "next_at": minutes(60)}
    before = living(air=19.6, target=19.0, **rise)
    state = rooms_step(GentleRoomsState(), [before], IDLE, minutes(59)).state
    assert state.targets["living"] == 19.7 and "living" in state.opened
    warm = replace(before, air=19.7)
    state = rooms_step(state, [warm], BURN, minutes(60.1)).state
    assert state.targets["living"] == 19.7 and "living" in state.opened
    # Once the room has been looked at, its own target counts; so it does if that never happens.
    seen = living(air=19.7, target=19.7, scheduled=19.2)
    assert "living" in rooms_step(state, [seen], BURN, minutes(61)).state.opened
    late = rooms_step(state, [warm], BURN, minutes(65)).state
    assert late.targets["living"] == 19.0 and "living" not in late.opened


def test_a_target_that_comes_down_is_not_topped_up():
    state = heated_to(20.6)
    state = rooms_step(state, [living(air=20.3, target=18.5)], IDLE, minutes(6)).state
    state = rooms_step(state, [living(air=20.2, target=18.5)], IDLE, minutes(7)).state
    assert state.targets["living"] == 18.5
    assert not rooms_step(state, [living(air=20.0, target=18.5)], IDLE, minutes(8)).state.opened


@pytest.mark.parametrize("change", [{"window": True}, {"controllable": False}, {"air": None}])
def test_an_open_room_is_let_go_when_it_cannot_be_steered(change):
    state = rooms_step(GentleRoomsState(), [living(air=19.5)], IDLE, DAY).state
    assert "living" in state.opened
    step = rooms_step(state, [living(**{"air": 19.5, **change})], BURN, minutes(1))
    assert not step.state.opened and not step.demand.wanted


def test_the_neediest_rooms_join_a_burn_until_enough_radiator_is_open():
    rooms = [
        GentleRoom("too_warm", 20.2, 20.0, 20.0, 9.0),
        GentleRoom("warm", 20.1, 20.0, 20.0, 4.0),
        GentleRoom("small", 20.0, 20.0, 20.0, 2.0),
        GentleRoom("big", 20.0, 20.0, 20.0, 8.0),
        GentleRoom("by_hand", 19.0, 19.0, 20.0, 9.0, controllable=False),
    ]
    state = rooms_step(GentleRoomsState(), rooms, IDLE, DAY).state
    assert not state.opened
    assert list(join_burn(state, rooms, DAY).opened) == ["big", "small"]


def test_a_room_set_by_hand_still_gets_heat():
    by_hand = GentleRoom(
        "bedroom", 18.0, 18.0, 18.0, 2.6, 0.9, controllable=False, zone_target=21.0
    )
    step = rooms_step(GentleRoomsState(), [by_hand], gentle.IDLE, DAY)
    assert step.demand.wanted and not step.state.opened and step.state.told(by_hand) is None
    warm = replace(by_hand, zone=21.0)
    assert not rooms_step(GentleRoomsState(), [warm], gentle.IDLE, DAY).demand.wanted
    # At night that is the conventional strategy's work: it must not keep gentle heating up.
    demand = rooms_step(GentleRoomsState(), [by_hand], BURN, DAY, heating_allowed=False).demand
    assert demand.resting and not demand.wanted


def test_outside_its_operating_window_a_room_only_warms_up_for_a_rise():
    room = GentleRoom("study", 18.0, 18.0, 18.6, 2.5, early=True)
    assert not rooms_step(GentleRoomsState(), [room], gentle.IDLE, DAY).state.opened
    calling = replace(room, zone_target=18.6)
    assert rooms_step(GentleRoomsState(), [calling], HOT_WATER, DAY).state.low
    calm = replace(room, zone_target=16.0, valve=0.0)
    assert not rooms_step(GentleRoomsState(), [calm], HOT_WATER, DAY).state.low
    rising = replace(room, scheduled=18.0, next_scheduled=19.0, next_at=DAY + timedelta(minutes=50))
    assert rooms_step(GentleRoomsState(), [rising], gentle.IDLE, DAY).state.opened


def test_at_rest_nothing_is_asked_of_the_boiler_and_no_reading_is_a_fault():
    state = gentle.initial_state(DAY)
    night = gentle.GentleDemand(resting=True)
    nothing = gentle.GentleReading(*[None] * 9)
    step = gentle.gentle_step(state, nothing, night, DAY)
    assert step.state.phase == gentle.REST and step.target is None and step.cap is None
    for minutes in range(1, 60):
        step = gentle.gentle_step(step.state, nothing, night, DAY + timedelta(minutes=minutes))
        assert step.fault is None and step.state.phase == gentle.REST
    charging = replace(nothing, hot_water=True)
    morning = gentle.GentleDemand(wanted=True, warming=1.0)
    step = gentle.gentle_step(step.state, charging, morning, DAY + timedelta(hours=1))
    assert step.state.phase == gentle.HOT_WATER and step.state.from_rest


def test_a_call_that_ends_just_after_the_burn_began_does_not_end_the_burn():
    """23 Dec 2026, 19:52: Evohome's three-minute call ended 20 s into the burn."""
    lit = GentleReading(True, True, True, True, False, 31.0, 30.0, 29.0, 31.0)
    lost = replace(lit, flame=False, call=False, valve=False, power=0.0)
    demand = warming(1.0)
    start = replace(initial_state(DAY), from_rest=True)
    state = gentle_step(start, replace(lit, flame=False, power=0.0), demand, DAY).state
    assert state.phase == BURN and state.cold_at == state.since
    for seconds, reading in [(10, lit), (30, lost), (40, lost), (300, lost), (310, lit)]:
        step = gentle_step(state, reading, demand, DAY + timedelta(seconds=seconds))
        state = step.state
        assert state.phase == BURN and step.target >= 50 and step.fault is None
    # The full power of a start from cold is still there, and it was no short burn.
    assert step.cap == 60.0 and state.short_burns == 0 and state.lost_calls == 1
    for minutes in range(6, 25):
        step = gentle_step(state, lost, demand, DAY + timedelta(minutes=minutes))
        state = step.state
    assert step.fault == gentle.NO_CALL


# --- the water that holds the rooms, and the night ------------------------------------------


def test_near_its_target_a_room_gets_the_water_that_holds_it_in_this_weather():
    def last(hold, behind=0.15):
        steps = holding(lambda _: behind, 140, cfg=replace(DEEP, deep_cold=False), hold=hold)
        return steps[-1].state.aim

    assert last(None) == 35.0  # only the shortfall to go by: too small to ask for anything
    assert last(46.0) == 42.0  # a few degrees under it, as burns run over their aim
    assert last(60.0) == 44.0 and last(30.0) == 38.0  # within the usual limits
    assert last(46.0, behind=0.05) == 35.0  # there
    assert last(46.0, behind=0.3) == 44.0  # and a shortfall comes on top of it


def test_after_a_warm_up_the_burn_goes_on_with_the_water_that_holds_the_rooms():
    state, now = burning(5, cold_at=DAY)
    step = gentle_step(state, LIT_COLD, warming(2.0, hold=46.0), now)
    assert step.state.warm.on
    step = gentle_step(step.state, LIT_COLD, warming(0.0, hold=46.0), now + timedelta(seconds=10))
    assert not step.state.warm.on and step.state.aim == 42.0


def test_hot_water_standing_while_a_radiator_takes_it_is_no_failure_to_light():
    (state, _), hot = burning(0), replace(LIT, flame=False, power=0.0, flow=46.0)
    state = replace(state, ready=True, lit_at=None)

    def minutes(reading, flowing):
        now, looked = state, 0
        for look in range(60):
            looked = look
            demand = replace(WANTED, flowing=flowing)
            step = gentle_step(now, reading, demand, DAY + timedelta(minutes=look))
            if step.fault:
                assert step.fault == gentle.NO_LIGHT
                break
            now = step.state
        return looked

    assert minutes(hot, True) == 45
    assert minutes(hot, None) == minutes(replace(hot, valve=False), True) == 15
    assert minutes(replace(hot, flow=30.0), True) == 15


def test_held_through_the_night_the_morning_still_begins_with_the_hot_warm_up():
    now = DAY + 8 * HOUR
    lately = replace(burning(0)[0], last_burn_at=now, since=now, cold_at=DAY - 16 * HOUR)
    for night, on in ((True, True), (False, False)):
        step = gentle_step(lately, LIT_COLD, warming(2.0, night=night), now)
        assert step.state.warm.on is on
    # Hours without a burn, and then one only to hold the rooms: that is not the warm-up yet.
    quiet = replace(initial_state(DAY), last_burn_at=DAY - 4 * HOUR)
    step = gentle_step(quiet, RESTING, replace(WANTED, night=True), DAY)
    assert step.state.phase == BURN and step.state.cold_at is None
    later = DAY + 2 * HOUR
    step = gentle_step(step.state, LIT_COLD, warming(2.0, night=True), later)
    assert step.state.warm.on and step.state.cold_at == later


def at_night(**kw):
    """The pretend house from 01:00 to 08:00, its rooms due at 07:00."""
    house = House(outdoor=2.0, hour=1.0, morning=True, **kw)
    house.leak, house.mass = 0.28, 9.4
    house.lessons = {}
    return house


def test_the_rooms_are_held_at_their_night_temperature_and_no_higher():
    house = at_night()
    house.nights = True
    house.air = {k: house.comfort(k) for k in house.air}
    lowest, highest = dict(house.air), dict(house.air)
    while house.hour < 4 and not house.fault:
        house.run(0.1)
        for key, air in house.air.items():
            lowest[key], highest[key] = min(lowest[key], air), max(highest[key], air)
    assert house.fault is None and REST not in {phase for _, phase, *_ in house.trace}
    for key in ("living", "kitchen"):
        # Neither let go, nor given the correction it has by day or a top-up.
        assert house.comfort(key) - 0.3 < lowest[key]
        assert highest[key] < house.comfort(key) + 0.35
    house.run(4)
    assert house.fault is None and house.saw("living warmup_started")
    assert ROOMS["living"][1] - house.air["living"] < 0.3


def test_without_the_switch_the_night_is_left_to_normal_control():
    house = at_night().run(1)
    assert {phase for _, phase, *_ in house.trace[20:]} == {REST} and not house.told
