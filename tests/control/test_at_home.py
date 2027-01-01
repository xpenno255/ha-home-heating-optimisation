"""At-home mode: Saturday's schedule on a weekday, and its end at midnight."""

from datetime import date, datetime, timedelta

import pytest
from homeassistant.util import dt as dt_util

from custom_components.home_heating_optimisation.control.at_home import (
    SETTING,
    first_and_last,
    saturday_week,
)
from custom_components.home_heating_optimisation.control.comfort.const import ENTITY_AT_HOME_MODE
from custom_components.home_heating_optimisation.optimum.coordinator import Optimum
from custom_components.home_heating_optimisation.optimum.model import (
    last_switchpoint,
    next_switchpoints,
    setpoint_at,
)
from tests.control.test_room_faults import ZONE, active, commands
from tests.control.test_runtime import controlled as controlled  # noqa: F401 - fixture


def points(*pairs):
    return [{"time_of_day": t, "heat_setpoint": v} for t, v in pairs]


WEEKDAY = points(("07:00", 19.5), ("16:00", 20.5), ("22:30", 18.5))
WEEKEND = points(("07:30", 20.0), ("16:00", 21.0), ("22:30", 18.5))
WEEK = [{"day_of_week": d, "switchpoints": WEEKEND if d > 4 else WEEKDAY} for d in range(7)]
MONDAY = date(2027, 1, 4)


def local(day, hour, minute=0):
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=dt_util.DEFAULT_TIME_ZONE)


def test_an_evening_switch_on_covers_the_next_day_too():
    tuesday = MONDAY + timedelta(days=1)
    assert first_and_last(local(MONDAY, 0, 5)) == (MONDAY, MONDAY)
    assert first_and_last(local(MONDAY, 17, 59)) == (MONDAY, MONDAY)
    assert first_and_last(local(MONDAY, 18)) == (MONDAY, tuesday)


def test_only_the_covered_weekdays_take_saturday():
    week = saturday_week(WEEK, [MONDAY])
    assert setpoint_at(week, local(MONDAY, 8)) == 20.0
    assert setpoint_at(week, local(MONDAY, 6)) == 18.5  # Sunday night's
    assert setpoint_at(week, local(MONDAY + timedelta(days=1), 8)) == 19.5
    assert next_switchpoints(week, local(MONDAY, 23), 1)[0] == (
        local(MONDAY + timedelta(days=1), 7),
        19.5,
    )
    assert last_switchpoint(week, local(MONDAY, 8)) == (local(MONDAY, 7, 30), 20.0)
    assert WEEK[0]["switchpoints"] is WEEKDAY  # the controller's own is left as it was


@pytest.mark.parametrize(
    "schedule, days",
    [
        (WEEK, [MONDAY - timedelta(days=1)]),  # Sunday keeps its own
        (WEEK, []),
        (WEEK[:5], [MONDAY]),
        ([*WEEK[:5], {"day_of_week": 5, "switchpoints": []}], [MONDAY]),
        (None, [MONDAY]),
    ],
)
def test_nothing_to_change(schedule, days):
    assert saturday_week(schedule, days) is None


# -- a real room --------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def house_sources(sources):
    """Every room here has its outdoor and flow readings, so that it is really controlled."""


def house(hass, now, target=None):
    """Evohome on its weekday schedule at ``now``, as the cloud and the radio both tell it."""
    here = dt_util.as_local(now)
    upcoming = next_switchpoints(WEEK, here, 1)[0]
    value = setpoint_at(WEEK, here)
    hass.states.async_set(
        "climate.cloud",
        "auto",
        {
            "status": {
                "setpoints": {
                    "this_sp_temp": value,
                    "next_sp_temp": upcoming[1],
                    "next_sp_from": upcoming[0].isoformat(),
                }
            }
        },
    )
    hass.states.async_set(
        ZONE,
        "auto",
        {"current_temperature": 19.0, "temperature": target or value, "schedule": WEEK},
        force_update=True,
    )


async def at_home_room(hass, controlled, freezer, at, *, enabled=True):  # noqa: F811
    freezer.move_to(at)
    entry, c, room, calls = await active(hass, controlled, temp=19.0)
    turned_off = []

    async def turn_off(call):
        turned_off.append(call.data["entity_id"])
        hass.states.async_set(ENTITY_AT_HOME_MODE, "off")

    hass.services.async_register("input_boolean", "turn_off", turn_off)
    house(hass, at)
    room.at_home_enabled = enabled
    hass.states.async_set(ENTITY_AT_HOME_MODE, "on")
    await hass.async_block_till_done()
    await c.at_home.step(dt_util.utcnow())
    return c, room, calls, turned_off


async def test_the_room_follows_saturday_until_it_is_turned_off(hass, controlled, freezer):  # noqa: F811
    at = local(MONDAY, 10)
    c, room, calls, _ = await at_home_room(hass, controlled, freezer, at)
    zone = room._schedule(at)
    assert zone.schedule_setpoint == 20.0
    assert (zone.next_switchpoint_at, zone.next_switchpoint_setpoint) == (local(MONDAY, 16), 21.0)
    assert room._schedule_source.startswith("at home")
    own = zone.controller
    assert (own.schedule_setpoint, own.next_switchpoint_setpoint) == (19.5, 20.5)
    assert own.previous_schedule_setpoint == 18.5
    hass.states.async_set(ENTITY_AT_HOME_MODE, "off")
    await hass.async_block_till_done()
    zone = room._schedule(at)
    assert zone.schedule_setpoint == 19.5 and zone.controller is None
    assert c.settings.get(SETTING) is None


async def test_a_room_without_the_switch_keeps_its_weekday(hass, controlled, freezer):  # noqa: F811
    at = local(MONDAY, 10)
    c, room, calls, off = await at_home_room(hass, controlled, freezer, at, enabled=False)
    assert room._schedule(at).schedule_setpoint == 19.5
    # No room uses it, so somebody else's switch is not turned off for them either.
    freezer.move_to(at + timedelta(days=1))
    await c.at_home.step(dt_util.utcnow())
    assert off == [] and c.at_home.days is None


async def test_without_a_weekly_schedule_the_normal_one_stands(hass, controlled, freezer):  # noqa: F811
    at = local(MONDAY, 10)
    c, room, calls, _ = await at_home_room(hass, controlled, freezer, at)
    hass.states.async_set(ZONE, "auto", {"current_temperature": 19.0, "temperature": 19.5})
    room._store.set("ramses_schedule", None)
    zone = room._schedule(at)
    assert zone.schedule_setpoint == 19.5 and zone.controller is None
    assert room._schedule_source == "evohome"


@pytest.mark.parametrize("value", [19.5, 20.0])
async def test_a_zone_back_on_evohomes_own_value_is_not_a_hand(  # noqa: F811
    hass, controlled, freezer, value
):
    at = local(MONDAY, 10)
    c, room, calls, _ = await at_home_room(hass, controlled, freezer, at)
    await room.async_refresh()
    assert commands(calls)  # it has been heated to Saturday's target
    later = at + timedelta(hours=3)
    freezer.move_to(later)
    house(hass, later, target=value)
    calls.clear()
    await room.async_refresh()
    assert room.data.state == "active"
    assert commands(calls)


async def test_a_hand_on_the_dial_still_counts(hass, controlled, freezer):  # noqa: F811
    at = local(MONDAY, 10)
    c, room, calls, _ = await at_home_room(hass, controlled, freezer, at)
    later = at + timedelta(hours=3)
    freezer.move_to(later)
    house(hass, later, target=23.0)
    await room.async_refresh()
    assert room.data.state == "manual"


async def test_evohomes_own_switchpoint_is_not_a_hand(hass, controlled, freezer):  # noqa: F811
    """At 07:10 Evohome is on its 19.5; Saturday only starts at 07:30."""
    at = local(MONDAY, 7, 10)
    c, room, calls, _ = await at_home_room(hass, controlled, freezer, at)
    assert room._schedule(at).schedule_setpoint == 18.5
    await room.async_refresh()
    assert room.data.state == "preheat"  # Saturday's rise is 20 minutes away


async def test_it_ends_at_midnight_and_turns_the_switch_off_once(hass, controlled, freezer):  # noqa: F811
    at = local(MONDAY, 10)
    c, room, calls, off = await at_home_room(hass, controlled, freezer, at)
    freezer.move_to(local(MONDAY, 23, 59))
    await c.at_home.step(dt_util.utcnow())
    assert off == [] and c.at_home.covered(dt_util.utcnow()) == (MONDAY,)
    freezer.move_to(local(MONDAY + timedelta(days=1), 0, 0))
    assert c.at_home.covered(dt_util.utcnow()) == ()  # over before anything is turned off
    await c.at_home.step(dt_util.utcnow())
    await hass.async_block_till_done()
    await c.at_home.step(dt_util.utcnow())
    assert off == [ENTITY_AT_HOME_MODE]
    assert c.at_home.days is None and c.settings.get(SETTING) is None


async def test_a_failed_turn_off_is_tried_again_and_starts_no_new_day(hass, controlled, freezer):  # noqa: F811
    at = local(MONDAY, 10)
    c, room, calls, off = await at_home_room(hass, controlled, freezer, at)
    hass.services.async_remove("input_boolean", "turn_off")
    freezer.move_to(at + timedelta(days=1))
    for _ in range(2):
        await c.at_home.step(dt_util.utcnow())
        assert c.at_home.days == (MONDAY, MONDAY)
        assert c.at_home.covered(dt_util.utcnow()) == ()


async def test_an_evening_switch_on_warms_up_for_saturdays_morning(hass, controlled, freezer):  # noqa: F811
    at = local(MONDAY, 20)
    tuesday = MONDAY + timedelta(days=1)
    c, room, calls, off = await at_home_room(hass, controlled, freezer, at)
    assert c.at_home.days == (MONDAY, tuesday)
    zone = room._schedule(at)
    assert zone.schedule_setpoint == 21.0
    early = local(tuesday, 5)
    freezer.move_to(early)
    house(hass, early)
    await room.async_refresh()
    # What the warm-up is planned from: now, then, and the value it must reach.
    ahead = Optimum._next_switch(room, early)
    assert ahead == (18.5, local(tuesday, 7, 30), 20.0)
    week = room.weekly_schedule(early)
    assert next_switchpoints(week, early, 1)[0] == (local(tuesday, 7, 30), 20.0)
    freezer.move_to(local(tuesday, 23, 59))
    await c.at_home.step(dt_util.utcnow())
    assert off == []


async def test_the_days_survive_a_restart(hass, controlled, freezer):  # noqa: F811
    at = local(MONDAY, 20)
    c, room, calls, _ = await at_home_room(hass, controlled, freezer, at)
    days = c.at_home.days
    c.at_home.stop()
    c.at_home.days = None
    hass.states.async_remove(ENTITY_AT_HOME_MODE)  # not there yet while starting
    later = local(MONDAY + timedelta(days=1), 9)
    freezer.move_to(later)
    c.at_home.start()
    assert await c.at_home.step(later) is False
    assert c.at_home.days == days and len(c.at_home.covered(later)) == 2


async def test_asking_writes_nothing(hass, controlled, freezer):  # noqa: F811
    at = local(MONDAY, 10)
    c, room, calls, _ = await at_home_room(hass, controlled, freezer, at)
    room._schedule(at)
    before = dict(room._store._data)
    house(hass, at + timedelta(hours=7))
    room._schedule(at + timedelta(hours=7), record=False)
    assert room._store._data == before
