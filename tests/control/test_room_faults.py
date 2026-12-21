"""Faults a room must ride out: dead sensors, lost commands, bad configuration, dead cycles."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from homeassistant.const import EVENT_HOMEASSISTANT_FINAL_WRITE
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util

from custom_components.home_heating_optimisation.const import DOMAIN
from custom_components.home_heating_optimisation.control.away import (
    AwayState,
    AwayTracker,
    away_config,
    dump_state,
)
from custom_components.home_heating_optimisation.control.comfort.core.maintenance import (
    CoolingTrend,
)
from custom_components.home_heating_optimisation.control.migration import handover
from custom_components.home_heating_optimisation.control.overview import ENTITY_ID
from custom_components.home_heating_optimisation.control.spread import (
    SpreadInputs,
    SpreadRoom,
    SpreadState,
    spread_step,
)
from tests.control.test_runtime import controlled as controlled  # noqa: F401 - fixture
from tests.control.test_runtime import start

AIR, ZONE = "sensor.air", "climate.study"
C = {"unit_of_measurement": "°C"}
OVERDRIVE = {"catchup_overdrive_k": 1.0, "overdrive_strength": 1.0, "room_write_step": 0.3}


def zone(hass, temp, target=20.0):
    hass.states.async_set(
        ZONE, "auto", {"current_temperature": temp, "temperature": target}, force_update=True
    )


async def active(hass, controlled, temp=18.0):  # noqa: F811
    zone(hass, temp)
    entry, c, calls = await start(hass, controlled)
    await handover(c)
    room = c.rooms["study"]
    room._overdrive_settings = lambda: OVERDRIVE
    hass.states.async_set(AIR, temp, C)
    room._store.set("sensor_gap", 0.0)
    room._store.set("sensor_gap_sure", 0.0)
    await c.set_mode("study", "active")
    return entry, c, room, calls


def commands(calls):
    return [data for kind, data in calls if kind == "ramses"]


# -- the room sensor stops --------------------------------------------------------------


@pytest.mark.parametrize("first,last", [(17.0, 21.0), (21.0, 18.0)])
async def test_a_dead_sensor_does_not_teach_the_gap_while_the_room_moves(  # noqa: F811
    hass, controlled, sources, freezer, first, last
):
    """Its last value against a warming or cooling room is not the two sensors' difference."""
    entry, c, room, calls = await active(hass, controlled, first)
    room.sensor_match_enabled = True
    await room.async_refresh()
    assert room.data.sensor_gap_k == pytest.approx(0.0, abs=0.05)
    for minute in range(1, 200):
        freezer.tick(timedelta(minutes=1))
        now = round(first + (last - first) * min(1, minute / 150), 2)
        zone(hass, now)
        await room.async_refresh()
        if minute < 180:
            assert room.data.air_temp == first and not room.data.air_standin
    assert room.data.air_standin and room.data.air_temp == pytest.approx(last, abs=0.05)
    assert room.data.sensor_gap_k == pytest.approx(0.0, abs=0.05)
    assert room.data.sensor_offset_k == 0.0
    # Back again: learning resumes from where it stood, not in one jump.
    hass.states.async_set(AIR, last + 1, C)
    await room.async_refresh()
    assert not room.data.air_standin and 0 < room.data.sensor_gap_k < 0.3


async def test_a_quiet_sensor_blocks_neither_a_release_nor_the_window_setback(  # noqa: F811
    hass, controlled, sources, freezer
):
    entry, c, room, calls = await active(hass, controlled)
    journal = entry.runtime_data.journal
    freezer.tick(timedelta(minutes=46))
    zone(hass, 19.5, room.data.sent_target)  # a dead reading: the room has moved on
    sent = len(commands(calls))
    await room.async_refresh()
    assert len(commands(calls)) == sent and "not sent: room temperature stale" in room.data.reason
    blocked = journal.events(kinds=["command_result"], room_id="study")[-1]["data"]
    assert (blocked["outcome"], blocked["block_reason"]) == ("blocked", "room temperature stale")
    room._any_on = lambda _ids: True
    await room.async_refresh()
    freezer.tick(timedelta(minutes=6))
    zone(hass, 19.5, room.data.last_written_setpoint)
    await room.async_refresh()
    assert room.data.state == "window_open" and commands(calls)[-1]["setpoint"] == 10
    zone(hass, 19.5, 10)
    room.enabled = False
    await room.async_refresh()
    assert commands(calls)[-1]["mode"] == "follow_schedule"
    # The stand-down of everything else is untouched.
    c.settings.set("ownership", "unclaimed")
    assert c.guard_reason("study", safe=True) == "complete legacy handover first"


async def test_a_quiet_sensor_does_not_keep_the_window_setback(  # noqa: F811
    hass, controlled, sources, freezer
):
    """It goes out whatever the sensor says, so it must end so too."""
    entry, c, room, calls = await active(hass, controlled)
    opened = False
    room._any_on = lambda _ids: opened

    async def minutes(count, temp):
        for _ in range(count):
            freezer.tick(timedelta(minutes=1))
            last = commands(calls)[-1]
            zone(hass, temp, last.get("setpoint", 20.0))
            await room.async_refresh()

    await minutes(35, 18)  # the sensor has said nothing since the start
    opened = True
    await minutes(15, 16.5)
    assert room.data.state == "window_open" and commands(calls)[-1]["setpoint"] == 10
    opened = False
    sent = len(commands(calls))
    await minutes(30, 16.5)
    assert [x["mode"] for x in commands(calls)[sent:]] == ["follow_schedule"]
    assert room.data.state != "manual"
    # Once the sensor is back the room is controlled as before.
    hass.states.async_set(AIR, 16.5, C, force_update=True)
    await minutes(2, 16.5)
    assert commands(calls)[-1]["setpoint"] > 18


# -- commands that get lost -------------------------------------------------------------


@pytest.mark.parametrize("error", [TimeoutError, RuntimeError])
async def test_a_command_that_arrives_after_its_timeout_is_not_a_hand(  # noqa: F811
    hass, controlled, sources, freezer, error
):
    entry, c, room, calls = await active(hass, controlled)
    freezer.tick(timedelta(minutes=5))
    before = room.data.sent_target
    zone(hass, 18, before)
    room._any_on = lambda _ids: True
    await room.async_refresh()

    async def lost(call):
        zone(hass, 18, call.data["setpoint"])  # it went out, and the zone took it
        raise error

    async def works(call):
        calls.append(("ramses", dict(call.data)))

    hass.services.async_register("ramses_cc", "set_zone_mode", lost)
    freezer.tick(timedelta(minutes=5))
    await room.async_refresh()
    assert room.data.state == "window_open" and "service call failed" in room.data.reason
    assert room._memory().last_written_setpoint == before
    # The window closes before the setback ever "succeeded" and the service is back.
    room._store.set("window_override_engaged", False)
    room._any_on = lambda _ids: False
    hass.services.async_register("ramses_cc", "set_zone_mode", works)
    freezer.tick(timedelta(minutes=1))
    zone(hass, 18, 10)
    sent = len(commands(calls))
    await room.async_refresh()
    assert room.data.state == "active" and room._memory().manual_detected_at is None
    assert commands(calls)[sent:] and commands(calls)[-1]["setpoint"] == before
    # Once a command gets through there is nothing left to repeat.
    zone(hass, 18, before)
    freezer.tick(timedelta(minutes=1))
    sent = len(commands(calls))
    await room.async_refresh()
    assert len(commands(calls)) == sent


async def test_a_setback_that_arrived_after_its_timeout_is_released(  # noqa: F811
    hass, controlled, sources, freezer
):
    entry, c, room, calls = await active(hass, controlled)
    room._attempted = (10.0, dt_util.utcnow())
    zone(hass, 18, 10)
    room.enabled = False
    await room.async_refresh()
    assert commands(calls)[-1]["mode"] == "follow_schedule"
    # A value somebody then sets by hand is theirs.
    room.enabled = True
    zone(hass, 18, 23)
    await room.async_refresh()
    assert room.data.state == "manual"


async def test_a_command_never_seen_to_arrive_is_repeated_once(  # noqa: F811
    hass, controlled, sources, freezer
):
    entry, c, room, calls = await active(hass, controlled)
    target = room.data.sent_target
    sent = len(commands(calls))
    for _ in range(12):
        freezer.tick(timedelta(minutes=1))
        zone(hass, 18, 20)  # still exactly what it reported before the command
        await room.async_refresh()
    assert [x["setpoint"] for x in commands(calls)[sent:]] == [target]


# -- configuration and house state ------------------------------------------------------


@pytest.mark.parametrize("part", [{"target": "{{ t }}"}, {"data": "{{ d }}"}])
async def test_an_automation_that_cannot_be_read_is_a_conflict_not_an_error(  # noqa: F811
    hass, controlled, sources, part
):
    entry, c, room, calls = await active(hass, controlled)
    reads = []

    class Automation:
        is_on, entity_id = True, "automation.x"
        raw_config = {"actions": [{"action": "climate.set_temperature", **part}]}

        def __getattribute__(self, name):
            if name == "is_on":
                reads.append(name)
            return object.__getattribute__(self, name)

    automation = Automation()
    hass.data["automation"] = SimpleNamespace(entities=[automation])
    reason = "an enabled automation or running script may write this actuator"
    assert c.guard_reason("study") == reason and c.guard_reason("boiler") != reason
    await room.async_refresh()
    assert room.data.state == "active"
    # Changed or switched off, it is judged afresh.
    automation.raw_config = {"actions": [{"action": "climate.set_temperature", "data": None}]}
    assert c.guard_reason("study") == reason  # every thermostat
    automation.raw_config = {
        "actions": [{"action": "climate.set_temperature", "target": {"entity_id": "climate.b"}}]
    }
    assert c.guard_reason("study") is None
    assert c.dhw_automation_conflicts("water_heater.x") == []
    automation.raw_config = {"actions": [{"action": "water_heater.set_temperature", **part}]}
    assert c.dhw_automation_conflicts("water_heater.x") == ["automation.x"]


async def test_a_room_that_never_had_a_good_check_is_reported_too(hass, controlled, sources):  # noqa: F811
    entry, c, room, calls = await active(hass, controlled)

    async def broken():
        raise ValueError("no")

    room._cycle, room.data = broken, None
    issue = f"room_control_failed_{room.journal_room_id}"
    for expected in (False, False, True):
        await room.async_refresh()
        assert (ir.async_get(hass).async_get_issue(DOMAIN, issue) is not None) is expected


async def test_asking_why_a_room_is_blocked_writes_nothing(hass, controlled, sources):  # noqa: F811
    entry, c, room, calls = await active(hass, controlled)
    before = dict(room._store._data)
    hass.states.async_set("climate.cloud", "auto", {"status": {"setpoints": {"this_sp_temp": 17}}})
    hass.states.async_set(ZONE, "auto", {"temperature": 20, "schedule": [{"day_of_week": 0}]})
    assert c.guard_reason("study") is None
    assert room._store._data == before


async def test_a_stuck_cloud_schedule_gives_way_to_the_controllers_own(  # noqa: F811
    hass, controlled, sources, freezer
):
    entry, c, room, calls = await active(hass, controlled)
    now = dt_util.utcnow()
    points = {
        "this_sp_temp": 18,
        "next_sp_temp": 21,
        "next_sp_from": (now - timedelta(minutes=50)).isoformat(),
    }
    hass.states.async_set("climate.cloud", "auto", {"status": {"setpoints": points}})
    radio = [
        {"day_of_week": d, "switchpoints": [{"time_of_day": "00:00", "heat_setpoint": 16}]}
        for d in range(7)
    ]
    room._store.set("ramses_schedule", radio)
    room._store.set("ramses_schedule_saved_at", now.isoformat())
    assert room._schedule(now).schedule_setpoint == 21  # merely lagging
    later = now + timedelta(minutes=20)
    stuck = room._schedule(later)
    assert stuck.schedule_setpoint == 16
    # Its next switchpoint comes from there too, or a pre-heat would never be taken up.
    assert stuck.next_switchpoint_at > later and stuck.next_switchpoint_setpoint == 16
    room._store.set("ramses_schedule", None)
    assert room._schedule(later).schedule_setpoint == 21  # nothing better to go by


async def test_a_preheat_before_the_window_opens_takes_the_away_setback(  # noqa: F811
    hass, controlled, sources, freezer
):
    entry, c, room, calls = await active(hass, controlled)
    ahead = {
        "this_sp_temp": 18,
        "next_sp_temp": 21,
        "next_sp_from": (dt_util.utcnow() + timedelta(minutes=40)).isoformat(),
    }
    hass.states.async_set("climate.cloud", "auto", {"status": {"setpoints": ahead}})
    room._within_time_window = lambda _now: False
    await room.async_refresh()
    full, outside = room.data.preheat_setpoint, room.data.target_ot
    room._away_setback = lambda _now: (1.0, "deep")
    await room.async_refresh()
    assert room.data.preheat_setpoint == pytest.approx(full - 1.0, abs=0.15)
    # Only the pre-heat: outside its window the room itself still follows the schedule.
    assert room.data.away_setback_k == 0.0 and room.data.target_ot == outside


async def test_the_away_clock_survives_losing_sight_of_someone_for_a_moment(hass):
    now = dt_util.utcnow()
    saved = {"state": dump_state(AwayState(now - timedelta(hours=5)))}

    class Store:
        get, set = staticmethod(saved.get), staticmethod(saved.__setitem__)

        async def async_save(self):
            pass

    config = away_config({"away": {"enabled": True, "people": ["person.a", "person.b"]}})
    hass.states.async_set("person.b", "not_home")
    tracker = AwayTracker(hass, Store(), lambda: config)

    def step(minutes):
        return tracker.step(now + timedelta(minutes=minutes)), tracker.status

    assert step(0) == (0.0, "home")  # not loaded yet after a restart: no setback on a guess
    hass.states.async_set("person.a", "not_home")
    assert step(1) == (1.0, "deep")
    hass.states.async_set("person.a", "unknown")
    assert step(2) == step(11) == (0.0, "home")
    assert step(13) == (0.0, "home")  # too long: whoever it is may have been home
    hass.states.async_set("person.a", "not_home")
    assert step(14) == (0.0, "waiting")
    # Someone who is known to be home ends it at once, whoever else is missing.
    assert step(60) == (0.5, "away")
    hass.states.async_set("person.a", "unknown")
    hass.states.async_set("person.b", "home")
    step(61)
    hass.states.async_set("person.a", "not_home")
    hass.states.async_set("person.b", "not_home")
    assert step(62) == (0.0, "waiting")
    await hass.async_block_till_done()


# -- forecasts and spreading ------------------------------------------------------------


def test_a_flickering_goal_keeps_the_history_and_is_judged_as_it_stands():
    trend, t0 = CoolingTrend(), datetime(2026, 1, 1, tzinfo=timezone.utc)
    for m in range(21):
        now = t0 + timedelta(minutes=m)
        trend.observe(now, "air", 21.0 if m % 3 else 21.1, round(20.5 + m * 0.03, 2))
    assert len(trend._samples) == 21
    # The same rise reaches a goal of 21.0 with 0.3 to spare, but not the one a tenth higher.
    trend.observe(now, "air", 21.0, 21.1)
    assert trend._forecast_cap(now, 1) == -0.3
    trend.observe(now, "air", 21.2, 21.1)
    assert trend._forecast_cap(now, 1) == 0.0 and len(trend._samples) == 21
    # Two tenths from where the history began is another goal, however it got there.
    trend.observe(now, "air", 21.3, 21.1)
    assert len(trend._samples) == 1 and trend._key == ("air", 21.3)


@pytest.mark.parametrize(
    "occupancy,away,interval,runs",
    [
        ({}, "home", 1, True),
        ({}, "waiting", 1, False),
        ({"occupancy_sensor": "binary_sensor.gone"}, "home", 1, False),
        ({}, "home", 7, False),
    ],
)
async def test_forecasts_go_by_the_house_without_a_sensor_and_say_when_they_cannot_run(
    hass,
    controlled,  # noqa: F811
    sources,
    freezer,
    occupancy,
    away,
    interval,
    runs,
):
    controlled["control"]["rooms"]["study"]["occupancy_enabled"] = True
    controlled["control"]["rooms"]["study"]["config"].update(occupancy)
    controlled["warmup_boost"] = {"room_check_minutes": interval}
    entry, c, room, calls = await active(hass, controlled)
    room._away_setback = lambda _now: (0.0, away)
    room.predictive_braking_enabled = True
    goal = room.data.air_setpoint
    for m in range(21):
        freezer.tick(timedelta(minutes=1))
        hass.states.async_set(AIR, round(goal - (20 - m) * 0.03, 2), C)
        zone(hass, 18)
        await room.async_refresh()
    assert (room.data.brake_cap_k is not None) is runs
    assert any("are paused" in note for note in room.data.fallbacks) is (interval > 5)


def test_a_steer_waits_while_its_room_is_braking():
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    state = SpreadState(
        True, now - timedelta(hours=1), None, {"a": (0.3, now - timedelta(hours=1))}
    )
    inputs = SpreadInputs(True, 40.0, 5.0, 8.0, 0.5, 35.0)
    for minute in range(0, 60, 5):
        room = SpreadRoom("a", 0.1, 0.1, 3.0, braking=True)
        state, lifts, _ = spread_step(state, [room], inputs, now + timedelta(minutes=minute))
        assert lifts == {"a": 0.3}
    room = SpreadRoom("a", 0.1, 0.1, 3.0)
    assert spread_step(state, [room], inputs, now + timedelta(hours=1))[1] == {"a": 0.6}


# -- cycles that fail, and what is saved ------------------------------------------------


async def test_a_room_whose_control_keeps_failing_is_shown_and_left_out(  # noqa: F811
    hass, controlled, sources
):
    entry, c, room, calls = await active(hass, controlled)
    await c.boiler.async_refresh()
    works, issue = room._cycle, f"room_control_failed_{room.journal_room_id}"

    async def broken():
        raise ValueError("no")

    room._cycle = broken
    for _ in range(2):
        await room.async_refresh()
        assert room.data.state == "active" and "showing last good data" in room.data.fallbacks[-1]
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue) is None
    await room.async_refresh()
    assert room.data.state == "failed" and "3 times in a row" in room.data.reason
    assert room.data.air_temp is None and not room.data.time_window_active
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue)
    assert hass.states.get(c.entities[("study", "state")]).state == "failed"
    events = entry.runtime_data.journal.events(kinds=["decision"], room_id="study")
    assert events[-1]["data"]["state"] == "failed"
    [spread] = c._spread_rooms(set())
    assert not spread.eligible and spread.error is None and spread.short_k is None
    assert c.warmup_rooms()[0][4:6] == (None, None)
    [card] = hass.states.get(ENTITY_ID).attributes["rooms"]
    assert "cannot control this room" in card["sensor_note"]
    await c.boiler.async_refresh()  # and the boiler copes without it
    assert c.boiler.last_update_success
    room._cycle = works
    await room.async_refresh()
    assert room.data.state == "active" and room.data.air_temp is not None
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue) is None


async def test_learning_is_saved_now_and_then_and_commands_at_once(  # noqa: F811
    hass, controlled, sources, freezer
):
    entry, c, room, calls = await active(hass, controlled)
    saves = {"room": 0, "hub": 0}

    def count(name, store):
        real = store.async_save

        async def save():
            saves[name] += 1
            await real()

        store.async_save = save

    count("room", room._store)
    count("hub", c.hub.store)
    room._saved_at = c.hub._saved_at = dt_util.utcnow()
    written = room.data.last_written_setpoint
    for _ in range(4):
        freezer.tick(timedelta(minutes=1))
        zone(hass, 18, written)
        await room.async_refresh()
    assert saves == {"room": 0, "hub": 0}
    freezer.tick(timedelta(minutes=1))
    zone(hass, 18, written)
    await room.async_refresh()
    assert saves == {"room": 1, "hub": 1}
    # A hand on the dial is written down at once; so is anything pending when HA stops.
    zone(hass, 18, 23)
    await room.async_refresh()
    assert room.data.state == "manual" and saves["room"] == 2
    hass.bus.async_fire(EVENT_HOMEASSISTANT_FINAL_WRITE)
    await hass.async_block_till_done()
    assert saves == {"room": 3, "hub": 2}


async def test_unloading_saves_what_was_waiting_once(  # noqa: F811
    hass, controlled, sources, freezer, hass_storage
):
    entry, c, room, calls = await active(hass, controlled)
    freezer.tick(timedelta(minutes=1))
    zone(hass, 18, room.data.last_written_setpoint)
    await room.async_refresh()
    waiting = room._store.get("overdrive")["seen_at"]
    key = f"home_heating_optimisation.control.{entry.entry_id}.room.study"
    assert hass_storage[key]["data"]["overdrive"]["seen_at"] != waiting
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert hass_storage[key]["data"]["overdrive"]["seen_at"] == waiting
    # Stopping runs again as an unload callback: by then the files may be a new entry's.
    room._store.set("overdrive", None)
    await c.stop()
    assert hass_storage[key]["data"]["overdrive"]["seen_at"] == waiting
