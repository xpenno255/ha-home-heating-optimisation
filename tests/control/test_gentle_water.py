"""Hot water runs: when one is on and over, which radiators make way, and how hard to fire."""

from dataclasses import replace
from datetime import timedelta

import pytest

from custom_components.home_heating_optimisation.control.boiler.core.gentle import (
    HOT_WATER,
    REST,
    GentleReading,
)
from custom_components.home_heating_optimisation.control.gentle_house import (
    HouseConfig,
    house_step,
    initial_house,
)
from custom_components.home_heating_optimisation.control.gentle_rooms import (
    GentleRoom,
    GentleRoomsState,
    radiators_shut,
    rooms_step,
)
from custom_components.home_heating_optimisation.control.gentle_water import (
    WaterConfig,
    WaterReading,
    WaterRun,
    expected_minutes,
    lesson,
    radiators_off,
    restore,
    store,
    taken_as_on,
    unheard_since,
    usable_lessons,
    water_power,
    water_step,
)
from custom_components.home_heating_optimisation.dhw.policy import planned_target
from tests.control.gentle_house import DAY


def at(minutes):
    return DAY + timedelta(minutes=minutes)


class Cylinder:
    """Looks every 10 s at whatever it is told, and notes what happens."""

    def __init__(self, goal=50.0, tank=20.0, run=None):
        self.m, self.run, self.events = 0.0, run, []
        self.r = WaterReading(True, True, True, tank, at(-30), goal)

    def go(self, minutes, **reading):
        if "tank" in reading:
            reading.setdefault("tank_at", at(self.m))
        self.r = replace(self.r, **reading)
        end = self.m + minutes
        while self.m < end - 1e-6:
            self.run, what = water_step(self.run, self.r, at(self.m))
            if what:
                self.events.append((round(self.m), what))
            self.m += 1 / 6
        return self

    @property
    def names(self):
        return [what for _, what in self.events]


def heated(goal=50.0, tank=50.4):
    """A run that has just reached its target, the valve still heard as on."""
    return Cylinder(goal).go(30).go(2, tank=tank).go(1.5, call=False, flame=False)


def test_a_run_is_probably_over_once_the_boiler_stops_with_the_cylinder_hot():
    water = heated()
    assert water.events == [(0, "started"), (33, "probably_over")] and not water.run.going
    water.go(15).go(1, valve=False)
    assert water.run is None and len(water.events) == 2


@pytest.mark.parametrize(
    "reading",
    [
        {"tank": 48.4},  # not hot yet: the boiler resting between burns
        {"tank": 50.4, "tank_at": at(-30)},  # read before this run
        {"tank": None, "tank_at": None},
        {"tank": 50.4, "call": None},
        {"tank": 50.4, "flame": None},
        {"tank": 50.4, "call": True},  # radiators are calling too
    ],
)
def test_nothing_missing_or_doubtful_ends_a_run(reading):
    off = {"call": False, "flame": False} | reading
    water = Cylinder().go(30).go(15, **off)
    assert water.names == ["started"] and water.run.going


@pytest.mark.parametrize("tank,done", [(49.4, False), (50.0, True), (50.4, True)])
def test_the_rooms_wait_three_minutes_less_when_the_cylinder_was_read_at_its_target(tank, done):
    water = heated(tank=tank)
    assert water.run.over_at and water.run.done is done
    state = initial_house(DAY)
    state = night(replace(water.run, over_at=None), 30, state, allowed=True).state
    assert state.boiler.phase == HOT_WATER
    # As gentle_watch reads it: not on once the run is over, though the valve is.
    resting = GentleReading(False, False, False, True, False, 60.0, 60.0, 58.0, 0.0)
    plan = house_step(state, resting, [room()], at(34), HouseConfig(), water=water.run)
    assert (plan.state.boiler.phase != HOT_WATER) is done
    if done:
        # Water is used and the boiler called for the cylinder again: the wait is back too.
        water.go(1, call=True, flame=True, heating=False)
        assert water.names[-1] == "resumed" and water.run.going and not water.run.done


def test_a_run_to_a_high_target_needs_all_of_it():
    water = heated(60.0, 59.6).go(20)  # near enough only at the usual target
    assert water.names == ["started"] and water.run.ends_by == at(120)
    assert water.go(1, valve=False).names == ["started", "ended"]
    water = heated(60.0, 60.4)
    assert water.names == ["started", "probably_over"] and not water.run.going
    # The boiler going on for the cylinder: Evohome missed the sensor's report.
    assert Cylinder(60.0).go(90).go(20, tank=62.6).names == ["started"]


def test_the_radiators_stay_off_until_a_silent_sensor_speaks():
    """26 Dec 2026: 52.45 C at 04:55, then nothing for an hour. They came back after 75 minutes."""
    water = Cylinder(60.0, 25.0).go(43).go(60, tank=52.45)
    assert water.run.going and radiators_off(water.run, at(water.m))
    water.go(2, tank=62.6, call=False, flame=False)
    assert water.names == ["started", "probably_over"]


def test_the_valve_not_heard_to_open():
    """26 Dec 2026: the boiler called at 04:00:12, the valve heard on at 04:12:43."""
    shut = WaterReading(False, True, True, 15.2, at(-17), 60.0, heating=False)

    def seen(reading, allowed=True, minutes=5.0, since=None, begin=0.0):
        m, taken = begin, []
        while m < begin + minutes:
            since = unheard_since(since, reading, allowed, at(m))
            taken.append(taken_as_on(since, at(m)))
            m += 1 / 6
        return taken

    taken = seen(shut)
    assert taken[:6] == [False] * 6 and all(taken[6:])  # its own message is waited for
    assert seen(shut, minutes=40)[-1] is False  # Evohome has long repeated it by then
    for doubt in (
        {"valve": True},
        {"valve": None},
        {"call": False},
        {"call": None},
        {"heating": True},  # the boiler may be called for the radiators
        {"heating": None},
        {"tank": 55.0},  # Evohome leaves it to cool
        {"tank": None},
        {"goal": None},
        {"tank_at": at(-90)},
    ):
        assert not any(seen(replace(shut, **doubt))), doubt
    assert not any(seen(shut, allowed=False)) and not any(seen(shut, allowed=None))
    # Once begun it goes on past the reheat point, up to the target.
    warm = replace(shut, tank=57.0, tank_at=at(9))
    assert all(seen(warm, since=at(0), begin=10)) and not any(seen(warm, begin=10))
    assert not any(seen(replace(warm, tank=59.5), since=at(0), begin=10))


def test_a_boost_that_goes_on_after_its_run_changes_nothing():
    water = Cylinder()
    water.go(30, boost=True).go(2, tank=50.4).go(20, call=False, flame=False)
    assert not water.run.going
    # Evohome's valve is heard off, and the boost ends later still.
    water.go(5, valve=False).go(5, boost=False)
    assert water.run is None and water.names == ["started", "probably_over"]


@pytest.mark.parametrize("heard_off", [True, False])
def test_water_used_during_the_boost_that_is_left_starts_a_new_run(heard_off):
    water = Cylinder().go(30, boost=True).go(2, tank=50.4).go(5, call=False, flame=False)
    if heard_off:
        water.go(5, valve=False)
    began = water.m
    water.go(1, tank=44.0, valve=True, call=True, flame=True)
    assert water.names == ["started", "probably_over", "started"]
    assert water.run.since == at(began) and water.run.going
    assert abs(water.run.ends_by - at(began + 75)) < timedelta(seconds=1)
    # Too small a climb to say how long a run takes.
    water.go(8).go(2, tank=50.2).go(2, call=False, flame=False)
    assert water.names[-1] == "probably_over"
    assert lesson(water.run, 50.2, at(water.m)) is None


def test_it_goes_on_after_all():
    assert heated().go(1, goal=55.0).names[-1] == "resumed"
    # A boost begun afterwards counts only with the cylinder short of its target.
    assert heated().go(1, boost=True).names[-1] == "probably_over"
    assert heated().go(1, tank=47.0).go(1, boost=True).names[-1] == "resumed"
    # A flame while the radiators' valve is shut can only be for the cylinder.
    assert heated().go(1, call=True, flame=True, heating=True).names[-1] == "probably_over"
    water = heated().go(1, call=True, flame=True, heating=False)
    assert water.names[-1] == "resumed" and water.run.ends_by == at(75)
    # And the valve's word wins in the end.
    water = heated().go(31)
    assert water.names[-1] == "resumed" and water.run.ends_by == at(75)


def test_a_new_call_with_every_radiator_shut_is_for_the_cylinder():
    """The radiators' zone valve can be heard as open for 20 minutes after it shut, and gentle
    heating may be holding the flame out."""
    stale = {"heating": True, "flame": False, "call": True}
    water = heated().go(5).go(1, **stale, rooms=False)
    assert water.names[-1] == "resumed" and water.run.ends_by == at(75)
    for rooms in (True, None):  # a radiator calls, or one may
        assert heated().go(5).go(5, **stale, rooms=rooms).names[-1] == "probably_over"
    # A radiator that is not known for a moment only delays it.
    water = heated().go(5).go(1, **stale, rooms=None).go(1, rooms=False)
    assert water.names[-1] == "resumed"
    # A call that was only unheard for a while is not a new one, nor is one after a restart.
    water = heated().go(5, **stale, rooms=True).go(1, call=None).go(5, call=True, rooms=False)
    assert water.names[-1] == "probably_over"
    water = Cylinder(run=restore(store(heated().run), at(34)))
    water.m, water.r = 34.0, heated().r
    assert water.go(5, **stale, rooms=False).names == []
    # A call for the radiators that outlasts them is not a new one.
    water = heated().go(5, **stale, rooms=True).go(5, rooms=False)
    assert water.names[-1] == "probably_over"


def test_a_valve_falsely_heard_off_does_not_start_the_clock_again():
    """24 Dec 2026, 18:23: heard off for nine minutes with the cylinder at 31 C."""
    water = Cylinder().go(18, tank=20.0).go(9, valve=False, tank=31.0).go(10, valve=True)
    assert water.names == ["started", "ended", "resumed"] and water.run.ends_by == at(75)
    water.go(12, valve=False)
    assert water.run is None


def test_a_high_session_stays_one_when_its_target_is_lost_or_lowered():
    for goal in (None, 50.0):
        water = Cylinder(60.0).go(30).go(2, tank=51.0, goal=goal)
        water.go(20, call=False, flame=False)
        assert water.names == ["started"] and water.run.going
    # And a target not yet known at the start counts from when it is.
    assert Cylinder(None).go(5).go(1, goal=60.0).run.ends_by == at(120)


def test_a_target_raised_at_the_last_moment_keeps_the_run_going():
    water = Cylinder().go(30).go(2, tank=50.0).go(5 / 6, call=False, flame=False)
    assert water.names == ["started"]
    assert water.go(5, goal=53.0).names == ["started"]


@pytest.mark.parametrize("heard_off", [True, False])
def test_a_reheat_teaches_nothing_however_large(heard_off):
    water = heated()
    if heard_off:
        water.go(2, valve=False)
        assert water.run is None
    water.go(1, tank=35.0, valve=True, call=True, flame=True)
    assert water.names[-1] == "started"
    if not heard_off:  # else the watch, which knows when the last run ended, sees to it
        assert not water.run.whole


def test_a_session_raised_after_it_began_gets_the_longer_time():
    water = Cylinder().go(5).go(1, goal=60.0)
    assert water.run.ends_by == at(120) and water.run.high


def test_the_end_it_had_is_kept_over_a_restart_and_the_run_teaches_nothing():
    before = Cylinder().go(20).run
    after = restore(store(before), at(25))
    assert after.ends_by == at(75) and after.since == DAY and not after.whole
    assert lesson(after, 50.4, at(35)) is None
    assert restore(store(before), at(361)) is None
    # A valve stuck on, long past the time limit: no fresh 75 minutes without radiators.
    stuck = Cylinder(run=restore(store(before), at(200)))
    stuck.m = 200.0
    assert not radiators_off(stuck.go(5).run, at(205)) and stuck.names == []
    for bad in (None, 5, {}, {"since": "x"}, {**store(before), "goal": "hot"}):
        assert restore(bad, at(25)) is None
    ended = heated().run
    assert not restore(store(ended), at(34)).going


# -- power ------------------------------------------------------------------------------

MORE = WaterConfig(power=100.0)
RUN = WaterRun(DAY, at(75), 50.0, 20.0)


def test_power_eases_off_as_the_return_warms():
    caps, run = [], RUN
    for ret in range(20, 70):
        run, cap = water_power(run, 70.0, float(ret), True, DAY, MORE)
        caps.append(cap)
    assert caps[0] == caps[30] == 100.0 and caps[-1] == 31.0  # full to 50 C, least from 62
    assert caps == sorted(caps, reverse=True) and 40 <= caps[40] <= 50
    # A return that wavers does not send the limit to and fro.
    seen = set()
    for n in range(20):
        run, cap = water_power(run, 70.0, 56.0 + 0.4 * (n % 2), True, DAY, MORE)
        seen.add(cap)
    assert len(seen) == 1


def test_less_power_asked_for_during_a_run_counts_at_once():
    run, cap = water_power(RUN, 40.0, 30.0, True, DAY, MORE)
    assert cap == 100.0
    assert water_power(run, 40.0, 30.0, True, DAY, WaterConfig(power=98.0))[1] == 98.0


def run_through(cfg, *returns, sealed=lambda n: True, run=None):
    """(run, limits) after 10 s at each return."""
    run, caps = run or RUN, []
    for n, ret in enumerate(returns):
        run, cap = water_power(run, 65.0, ret, sealed(n), at(n / 6), cfg)
        caps.append(cap)
    return run, caps


def test_once_eased_off_the_rest_of_a_run_may_have_a_warmer_return():
    """Condense while the water is cool, then finish: 27 minutes for 20 to 50 C, not 35."""
    cfg = replace(MORE, return_limit=55.0, finish_limit=70.0)
    warming = [30.0] * 36 + [54.0] * 3
    run, caps = run_through(cfg, *warming, 54.0)
    assert run.finishing and caps[0] == 100 and caps[38] == 50 and caps[39] == 100
    # To the end of the run: with a cooler return, after a radiator opened, over a restart.
    kept = restore(store(run), at(10))
    assert kept.finishing and kept.powered_at is None and kept.eased_since is None
    assert water_power(kept, 65.0, 54.0, True, at(10), cfg)[1] == 100
    assert water_power(kept, 65.0, 71.0, True, at(10), cfg)[1] == 35
    # Not in the first minutes (warm water left in the pipes), for one odd reading or if not asked.
    assert not run_through(cfg, *[54.0] * 30)[0].finishing
    broken = run_through(cfg, *warming, *[54.0] * 9, sealed=lambda n: n != 34)[0]
    assert not broken.finishing and broken.powered_at == at(35 / 6)
    assert not run_through(cfg, *[30.0] * 40, 54.0, *[45.0] * 5)[0].finishing
    run, caps = run_through(replace(cfg, finish_limit=55.0), *warming, *[54.0] * 9)
    assert caps[-1] == 50
    run, caps = run_through(replace(cfg, finish_limit=50.0), *warming, *[54.0] * 9)
    assert caps[-1] == 50


def test_the_usual_power_unless_everything_is_right():
    assert water_power(RUN, 40.0, 30.0, True, DAY)[1] is None  # not asked for
    assert water_power(RUN, 40.0, 30.0, False, DAY, MORE)[1] is None  # a radiator is open
    assert water_power(RUN, None, 30.0, True, DAY, MORE)[1] is None
    assert water_power(replace(RUN, over_at=at(30)), 40.0, 30.0, True, MORE)[1] is None
    # Too hot, or a boiler that keeps stopping: not again in this run.
    for run, flow in ((RUN, 81.5), (replace(RUN, stops=3), 60.0)):
        run, cap = water_power(run, flow, 50.0, True, DAY, MORE)
        assert cap is None and run.tamed
        assert water_power(run, 60.0, 40.0, True, DAY, MORE)[1] is None


# -- radiators --------------------------------------------------------------------------


def room(name="living", air=18.4, target=18.5, zone_target=18.5, valve=0.3, **more):
    kw = {"main": True, "rated_kw": 7.0, "zone": air} | more
    return GentleRoom(name, air=air, target=target, zone_target=zone_target, valve=valve, **kw)


def low(state, *rooms, minutes=0, **kw):
    kw = {"heating_allowed": False} | kw
    return rooms_step(state, list(rooms), HOT_WATER, at(minutes), **kw).state


def test_radiators_that_call_are_turned_down_and_stay_so():
    calling, warm = room(), room("hall", air=20.0, zone_target=16.0, valve=0.0)
    state = low(GentleRoomsState(), calling, warm)
    assert state.low == {"living"} and state.told(calling) == 16.4 and state.told(warm) is None
    obeying = room(zone_target=16.4, valve=0.0)
    state = low(state, obeying, warm, minutes=5)
    assert state.low == {"living"}
    late = room("hall", air=18.9, zone_target=18.5, valve=0.0)
    assert low(state, obeying, late, minutes=6).low == {"living", "hall"}


def test_a_really_cold_room_keeps_its_radiator_until_it_has_recovered():
    state = low(GentleRoomsState(), room(air=17.6))
    assert state.low == {"living"}
    state = low(state, room(air=17.5), minutes=1)
    assert not state.low and state.spared == {"living"}
    assert low(state, room(air=17.7), minutes=2).spared
    assert low(state, room(air=17.9), minutes=3).low == {"living"}
    assert low(GentleRoomsState(), room(air=14.9, target=15.5)).spared
    assert not low(GentleRoomsState(), room(air=14.9, target=14.0)).spared
    # A rise that is coming does not count: the warm-up waits for the cylinder.
    rising = room(scheduled=18.5, next_scheduled=20.5, next_at=at(60), early=True)
    state = low(GentleRoomsState(), rising)
    assert state.warmups and state.low == {"living"}


def test_no_room_is_spared_when_the_run_is_to_have_the_boiler_to_itself():
    cold = room(air=14.0)
    state = low(GentleRoomsState(), cold)
    assert state.spared == {"living"} and not radiators_shut(state, [room(valve=0.0)], False)
    state = low(state, cold, minutes=1, spare=False)
    assert not state.spared and state.low == {"living"}
    assert radiators_shut(state, [room(valve=0.0)], False)
    assert not low(state, cold, minutes=2, spare=False, may_turn_down=False).low


def test_a_cold_house_does_not_hold_back_any_run():
    reading = GentleReading(True, True, False, True, True, 45.0, 45.0, 33.0, 60.0)
    cfg, rooms = replace(HouseConfig(), water=MORE), [room(air=17.0, valve=0.0)]
    run = WaterRun(DAY, at(120), 60.0, 20.0, high=True)
    for high in (True, False):
        step = replace(run, high=high)
        state = initial_house(DAY)
        for minute in range(3):
            plan = house_step(state, reading, rooms, at(minute), cfg, water=step)
            state = plan.state
        assert plan.cap == 100.0 and not state.rooms.spared


def test_windows_hands_and_the_time_limit_give_a_radiator_back():
    state = low(GentleRoomsState(), room())
    assert not low(state, room(window=True)).low
    assert not low(state, room(controllable=False)).low
    assert not low(state, room(), may_turn_down=False).low


def test_a_warm_up_does_not_wait_for_a_run_past_its_time_limit():
    cold = {"scheduled": 18.5, "next_scheduled": 20.5, "next_at": at(60), "early": True}
    state = low(GentleRoomsState(), room(**cold))
    assert state.low == {"living"} and not state.opened
    state = low(state, room(**cold, zone_target=16.4, valve=0.0), minutes=1, may_turn_down=False)
    assert set(state.opened) == {"living"} and not state.low
    assert state.told(room()) > 20.5
    # Nor is a room by day left waiting; one that is warm enough at night is.
    state = low(GentleRoomsState(), room(), may_turn_down=False, heating_allowed=True)
    assert set(state.opened) == {"living"}
    assert not low(GentleRoomsState(), room(), may_turn_down=False).opened


def test_whether_any_radiator_takes_hot_water():
    state = low(GentleRoomsState(), room())
    assert not radiators_shut(state, [room()], True) and radiators_shut(state, [room()], False)
    # The zone valve's "off" is heard late: the radiators' own word will do.
    assert radiators_shut(state, [room(valve=0.0)], True)
    assert not radiators_shut(state, [room(valve=0.0), room("x", valve=None)], None)
    assert not radiators_shut(replace(state, spared=frozenset({"x"})), [room(valve=0.0)], False)
    # Its "on" can be missed: not with a radiator well open. Told to shut, one can rest at 25 %.
    assert not radiators_shut(state, [room(valve=0.0), room("x", valve=0.9)], False)
    assert radiators_shut(state, [room(valve=0.25)], False)


# -- the house --------------------------------------------------------------------------


def night(run, minutes, state, hot=True, valve=0.0, allowed=False, more=100.0):
    reading = GentleReading(hot, hot, False, hot, hot, 45.0, 45.0, 33.0, 60.0)
    cfg = replace(HouseConfig(), water=WaterConfig(power=more))
    return house_step(
        state, reading, [room(valve=valve)], at(minutes), cfg, heating_allowed=allowed, water=run
    )


def test_a_run_at_night_turns_radiators_down_and_gives_the_night_back():
    state = initial_house(DAY)
    for minute in (0, 1):
        state = night(None, minute, state, hot=False).state
    assert state.boiler.phase == REST
    run = WaterRun(at(2), at(77), 50.0, 20.0)
    plan = night(run, 2, state, valve=0.3)
    assert plan.state.boiler.phase == HOT_WATER and plan.told == {"living": 16.4}
    assert (plan.target, plan.cap, plan.water_flow) == (None, 100.0, 75.0)
    assert plan.water.cap == 100.0
    # Unless more power was asked for, the boiler is left as it always was.
    usual = night(run, 2, state, more=60.0)
    assert (usual.cap, usual.water_flow) == (None, None) and usual.told
    # So it is when the hot water valve or anything else is no longer known, or a hand is on it.
    reading = GentleReading(True, True, False, True, True, 45.0, 45.0, 33.0, 60.0)
    cfg = replace(HouseConfig(), water=MORE)
    for lost in ("hot_water", "power", "valve"):
        gone = replace(reading, **{lost: None})
        got = house_step(plan.state, gone, [room(valve=0.0)], at(3), cfg, water=run)
        assert got.state.boiler.phase == HOT_WATER and (got.cap, got.water_flow) == (None, None)
    hand = house_step(
        plan.state, reading, [room(valve=0.0)], at(3), cfg, water=run, more_power=False
    )
    assert (hand.cap, hand.water_flow) == (None, None)
    # So it is after a radiator burn whose valve was not heard, until every radiator is shut.
    boiler = replace(plan.state.boiler, valve_taken=True)
    doubt = replace(plan.state, boiler=boiler)
    for valve, cap in ((0.25, None), (0.0, 100.0)):
        got = house_step(doubt, reading, [room(valve=valve)], at(3), cfg, water=run)
        assert got.state.boiler.valve_taken and got.cap == cap
    # The time limit gives the radiator back with the cylinder still heating, at usual power.
    late = night(run, 78, plan.state)
    assert late.cap is None and late.water_flow is None
    assert late.state.boiler.phase == HOT_WATER and late.told == {}
    # Over: three minutes later it is night again, and the next burn is one from cold.
    state = plan.state
    for minute in range(30, 36):
        plan = night(replace(run, over_at=at(29)), minute, state, hot=False)
        state = plan.state
        assert plan.cap is None
    assert state.boiler.phase == REST and state.boiler.from_rest and not plan.told


def test_radiators_back_at_the_time_limit_stay_back_when_the_run_then_ends():
    state = initial_house(DAY)
    run = WaterRun(DAY, at(75), 50.0, 20.0)
    told = {}
    for tenth in range(740, 860):
        minute = tenth / 10
        hot = minute < 80
        plan = night(run if hot else None, minute, state, hot=hot, allowed=True)
        state, told[minute] = plan.state, plan.told["living"]
    assert told[74.0] < 18 and all(value > 18.5 for m, value in told.items() if m >= 75)
    assert state.boiler.phase != HOT_WATER and state.water_ends is None


def test_the_radiators_time():
    assert radiators_off(RUN, at(74)) and not radiators_off(RUN, at(75))
    assert not radiators_off(None, DAY)


# -- how long ---------------------------------------------------------------------------


def test_the_length_follows_how_cold_the_cylinder_is():
    assert expected_minutes(50, 20) == pytest.approx(36, abs=1)
    assert expected_minutes(50, 41) < 15 and expected_minutes(50, 49.9) == 5
    assert 70 <= expected_minutes(60, 20) <= 90
    assert expected_minutes(None, None) == expected_minutes(50, 20)
    quick = [{"pace": 0.8}] * 3
    assert expected_minutes(50, 20, quick) == pytest.approx(26, abs=1)
    assert expected_minutes(50, 20, [{"pace": 3.0}]) < 70  # one odd run is not everything


def test_what_a_run_teaches():
    run = heated().run
    assert lesson(run, 50.4, at(35))["pace"] == pytest.approx(1.1)
    assert lesson(run, 40.0, at(35)) is None and lesson(run, None, at(35)) is None
    assert lesson(replace(run, goal=60.0, high=True), 61.0, at(90)) is None
    good = {"at": "x", "pace": 1.0}
    assert usable_lessons([good, {"pace": "1"}, 5, {"pace": True}, {"pace": 99}]) == [good]
    assert usable_lessons(None) == []


def test_the_target_a_scheduled_run_will_have():
    cfg = {
        "enabled": True,
        "weekdays": ["wed"],
        "window_start": "04:00:00",
        "window_end": "07:00:00",
        "normal_target": 50.0,
        "high_target": 60.0,
    }
    four = DAY + timedelta(hours=4)  # a Wednesday
    assert planned_target(cfg, four, 48.0) == 60.0
    assert planned_target(cfg, four + timedelta(hours=3), 48.0) == 50.0
    assert planned_target(cfg, four + timedelta(days=1), 48.0) == 50.0
    assert planned_target({**cfg, "enabled": False}, four, 48.0) == 48.0
    overnight = {**cfg, "window_start": "23:00:00"}
    assert planned_target(overnight, four, 48.0) == 60.0
    assert planned_target(overnight, four - timedelta(hours=5), 48.0) == 60.0  # Tuesday, 23:00
    assert planned_target(overnight, four - timedelta(hours=6), 48.0) == 50.0
    assert planned_target(overnight, four + timedelta(hours=19), 48.0) == 50.0  # Wednesday
