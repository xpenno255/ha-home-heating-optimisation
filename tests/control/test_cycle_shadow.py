"""Cycle-aware forecasts and circulation diagnostics have no control authority."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from custom_components.home_heating_optimisation.control.boiler.core.cycles import (
    CallHistory,
    Circulation,
    Opportunity,
    Reading,
)
from custom_components.home_heating_optimisation.control.comfort.core.maintenance import (
    CoolingTrend,
)
from custom_components.home_heating_optimisation.control.cycle_watch import discover
from custom_components.home_heating_optimisation.control.migration import handover
from tests.control.test_runtime import controlled as controlled  # noqa: F401
from tests.control.test_runtime import start

T0 = datetime(2026, 12, 17, 18, tzinfo=UTC)
ON = Reading(True, True, False, True, 55.8, 59)
OFF = Reading(False, False, False, False, 40, 59)


@pytest.mark.parametrize("period,gap", [(10, 6), (20, 12)])
def test_timing_uses_observed_relay_phase_and_pauses(period, gap):
    calls = CallHistory()

    def at(m):
        return T0 + timedelta(minutes=m)

    calls.observe(at(-1), True, False)
    for t in [0, period, 2 * period]:
        calls.observe(at(t), False, False)
        assert calls.estimate(at(t + gap + 1)) is None
        calls.observe(at(t + gap), True, False)
        if t < 2 * period:
            assert calls.estimate(at(t + gap)) is None
    assert calls.estimate(at(3 * period - 3)) == Opportunity("heating", 3, gap + 3)
    calls.observe(at(3 * period), False, False)
    assert calls.estimate(at(3 * period + 1)) == Opportunity("between_calls", 0, gap - 1)
    calls.observe(at(3 * period + 2), True, True)
    assert calls.estimate(at(3 * period + 3)) is None
    calls.observe(at(4 * period), False, False)
    assert calls.estimate(at(4 * period + 1)) is None
    calls.observe(at(4 * period + 2), True, False)
    assert calls.estimate(at(5 * period - 3)).wait_min == gap + 3
    calls.observe(at(5 * period), None, False)
    assert calls.estimate(at(5 * period + 1)) is None


@pytest.mark.parametrize(
    "last,remaining,early", [(20.1, 4, True), (20.1, 9, False), (20.2, 4, False), (19.8, 4, False)]
)
def test_read_only_forecast(last, remaining, early):
    trend = CoolingTrend()
    for m, v in enumerate([20.3] * 10 + [20.2] * 10 + [last]):
        now = T0 + timedelta(minutes=m)
        actual = trend.push(now, "sensor.air", 20, v, 1, 600)
    before = list(trend._samples), trend._last_start, trend._active
    assert trend.cycle_forecast(now, None) is None
    f = trend.cycle_forecast(now, Opportunity("heating", remaining, 16))
    assert f["early"] == early
    assert (list(trend._samples), trend._last_start, trend._active) == before
    if early:
        assert actual == 0
        assert f["predicted_air_c"] == 19.9
    trend.clear()
    assert trend.cycle_forecast(now, Opportunity("between_calls", 0, 10)) is None


@pytest.mark.parametrize("seconds", [0, 5, 16, 19, 20, 58])
def test_relay_drop_and_post_burn_peak(seconds):
    c = Circulation()
    c.observe(T0, OFF)
    c.observe(T0 + timedelta(seconds=1), ON)
    drop = T0 + timedelta(seconds=100)
    c.observe(drop, replace(ON, heating=False))
    end = drop + timedelta(seconds=seconds)
    c.observe(end, OFF)
    c.observe(end + timedelta(seconds=30), replace(OFF, flow=76.3))
    event = c.observe(end + timedelta(seconds=90), OFF)
    if seconds < 20:
        assert event is None
    else:
        assert event["event"] == "heating_relay_dropped"
        assert event["overlap_seconds"] == seconds
        assert event["peak_c"] == 76.3
        assert event["target_at_peak_c"] == 59
        assert event["outcome"] == "shadow"
    assert c.observe(end + timedelta(seconds=100), OFF) is None


@pytest.mark.parametrize(
    "change", [{"water": True}, {"water": None}, {"flame": None}, {"heating": None}]
)
def test_hot_water_and_unknown_observations_do_not_create_incidents(change):
    c = Circulation()
    c.observe(T0, OFF)
    c.observe(T0 + timedelta(seconds=1), replace(ON, heating=False))
    c.observe(T0 + timedelta(seconds=10), replace(ON, **change))
    c.observe(T0 + timedelta(seconds=40), OFF)
    assert c.observe(T0 + timedelta(seconds=150), OFF) is None


def test_high_peak_even_when_relay_stays_on_and_new_burn_is_separate():
    c = Circulation()
    c.observe(T0, OFF)
    c.observe(T0 + timedelta(seconds=1), ON)
    c.observe(T0 + timedelta(seconds=61), OFF)
    c.observe(T0 + timedelta(seconds=91), replace(OFF, flow=86.5))
    event = c.observe(T0 + timedelta(seconds=111), ON)
    assert event["event"] == "high_flow_temperature"
    assert event["peak_c"] == 86.5 and event["overlap_seconds"] == 0
    assert c.report()["events_since_start"] == 1


def relays(hass):
    schema = {
        "system": {"appliance_control": "13:001"},
        "stored_hotwater": {"heating_valve": "13:002", "hotwater_valve": "13:003"},
    }
    hass.states.async_set("sensor.controller_info", "controller", {"working_schema": schema})
    for i, role in enumerate(("call", "heating", "water"), 1):
        hass.states.async_set("binary_sensor." + role + "_active", "off", {"id": f"13:00{i}"})
    return schema


async def test_ambiguous_controller_and_missing_relay(hass):
    schema = relays(hass)
    assert discover(hass)["heating"] == "binary_sensor.heating_active"
    hass.states.async_remove("binary_sensor.heating_active")
    assert "heating" not in discover(hass)
    hass.states.async_set("sensor.other", "other", {"working_schema": schema})
    assert discover(hass) == {}


async def test_event_driven_recording_with_no_calls(hass, controlled, sources, freezer):
    relays(hass)
    controlled["control"]["boiler"]["config"].update(
        burner_power_entity="sensor.power", current_flow_entity="sensor.flow"
    )
    hass.states.async_set("sensor.power", "0")
    hass.states.async_set("sensor.flow", "42", {"unit_of_measurement": "°C"})
    entry, c, calls = await start(hass, controlled)
    assert c.report()["circulation"]["circulation_ready"]
    for elapsed, entity, value in [
        (1, "binary_sensor.call_active", "on"),
        (5, "sensor.power", "32"),
        (40, "sensor.power", "0"),
        (30, "sensor.flow", "76.3"),
        (65, "sensor.flow", "61"),
    ]:
        while elapsed > 10:
            freezer.tick(timedelta(seconds=10))
            c.cycle_watch._tick(datetime.now(UTC))
            elapsed -= 10
        freezer.tick(timedelta(seconds=elapsed))
        hass.states.async_set(entity, value, hass.states.get(entity).attributes)
        await hass.async_block_till_done()
    events = entry.runtime_data.journal.events(kinds=["circulation"])
    assert len(events) == 1
    event = events[0]["data"]
    assert event["event"] == "started_with_valves_off"
    assert event["peak_c"] == 76.3
    assert event["overlap_seconds"] == 40
    await c.boiler.async_refresh()
    state = hass.states.get(c.entities["boiler", "mode"])
    assert state.attributes["circulation"]["last_event"] == event
    assert calls == []
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert c.cycle_watch._timer is c.cycle_watch._unsub is None


@pytest.mark.parametrize("blocked", ["none", "window", "disabled", "broken", "away"])
async def test_shadow_proposal_never_reaches_a_live_actuator(
    hass, controlled, sources, freezer, blocked
):
    hass.states.async_set("climate.study", "auto", {"current_temperature": 20, "temperature": 20})
    entry, c, calls = await start(hass, controlled)
    await handover(c)
    await c.set_mode("study", "active")
    room = c.rooms["study"]
    room._away_setback = lambda now: (0, "home")
    room.predictive_maintenance_enabled = blocked != "disabled"
    room._overdrive_settings = lambda: {"catchup_overdrive_k": 1}

    def hint(now):
        if blocked == "broken":
            raise ValueError("missing forecast")
        return Opportunity("heating", 3, 17)

    room._cycle_hint = hint
    goal = room.data.air_setpoint
    for m in range(21):
        freezer.tick(timedelta(minutes=1))
        if m == 20 and blocked == "window":
            room._any_on = lambda ids: True
        if m == 20 and blocked == "away":
            room._away_setback = lambda now: (0.5, "away")
        temp = goal + 0.1 + (20 - m) * 0.02
        hass.states.async_set("sensor.air", round(temp, 2), {"unit_of_measurement": "°C"})
        await room.async_refresh()
    proposals = entry.runtime_data.journal.events(kinds=["cycle_maintenance"])
    if blocked == "none":
        assert len(proposals) == 1
        assert proposals[0]["data"]["would_write"] == pytest.approx(goal + 0.3)
        assert room.data.cycle_shadow["push_k"] == 0.3
        assert room.data.cycle_shadow["comfort_goal_c"] == room.data.target_ot
        assert room.data.cycle_shadow["operative_c"] == room.data.operative_temp
        assert c.report()["rooms"]["study"]["cycle_shadow"]["early"]
    else:
        assert not proposals
    assert room.data.maintenance_push_k == 0
    assert all(d["setpoint"] < goal + 0.3 for kind, d in calls if kind == "ramses")
