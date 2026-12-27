"""The gentle heating shadow: it follows the real readings, and it never sends anything."""

from datetime import datetime, timedelta

import pytest
from homeassistant.util import dt as dt_util

from custom_components.home_heating_optimisation.const import effective_config
from custom_components.home_heating_optimisation.control.boiler.core.cycles import Reading
from custom_components.home_heating_optimisation.control.gentle_policy import (
    DEFAULTS,
    gentle_config,
    house_config,
    is_night,
    validation_error,
)
from tests.control.test_runtime import controlled as controlled  # noqa: F401
from tests.control.test_runtime import start
from tests.test_integration import setup

SENSOR = "sensor.home_heating_optimisation_gentle_heating"
C = {"unit_of_measurement": "°C"}


@pytest.fixture
def gentle(controlled, freezer):  # noqa: F811
    freezer.move_to("2026-12-23 20:00:00+00:00")  # midday in the tests' time zone
    controlled["gentle"] = {
        "mode": "on",
        "main_rooms": ["study"],
        "pump_entity": "binary_sensor.pump",
        "cap_entity": "number.cap",
    }
    controlled["control"]["boiler"]["config"] |= {
        "current_flow_entity": "sensor.flow",
        "return_temp_entity": "sensor.return",
        "burner_power_entity": "sensor.power",
    }
    return controlled


async def running(hass, config):
    boiler(hass)
    entry, controls, calls = await start(hass, config)
    await controls.refresh()
    # The tests look for themselves; a timer going off in between would see other relays.
    controls.gentle._timer()
    controls.gentle._timer = lambda: None
    calls.clear()
    room = controls.rooms["study"].data
    room.installed_output_dt50_w, room.zone_temp = 7000.0, 18.0
    return entry, controls, calls


def boiler(hass, flow=33.0, ret=31.0, power=0.0, pump="on"):
    hass.states.async_set("sensor.flow", flow, C, force_update=True)
    hass.states.async_set("sensor.return", ret, C, force_update=True)
    hass.states.async_set("sensor.power", power, {"unit_of_measurement": "%"}, force_update=True)
    hass.states.async_set("binary_sensor.pump", pump)


def tick(controls, freezer, seconds=10, flame=False, water=False, heating=True):
    """One look, with the relays as given (their discovery has tests of its own)."""
    freezer.tick(seconds)
    now = dt_util.utcnow()
    for c in controls.rooms.values():
        c.data.last_run = now
    controls.cycle_watch.reading = Reading(True, heating, water, flame, 33.0, 55.0)
    controls.gentle._tick(now)
    return controls.gentle


async def test_off_by_default_and_then_there_is_no_sensor(hass, controlled, sources):  # noqa: F811
    _, controls, _ = await start(hass, controlled)
    assert hass.states.get(SENSOR) is None and controls.gentle._timer is None
    assert controls.report()["gentle"] == {"mode": "off", "status": "off", "sends_commands": False}


async def test_it_plans_burns_and_pauses_and_sends_nothing(hass, gentle, sources, freezer):
    _, controls, calls = await running(hass, gentle)
    watch = tick(controls, freezer)
    assert watch.status == "burn"
    report = watch.report()
    assert report["flow_target"] == 50.0 and report["power_limit"] == 31.0
    assert report["missing"] == [] and report["led_by"] == "Living room"
    assert report["rooms"]["Living room"]["valve"] == "open"
    assert report["observed"]["flame"] is False and report["observed"]["flow_target"] == 55.0
    # The real flame is off throughout: the shadow imagines its own and raises no fault.
    for _ in range(30):
        boiler(hass)
        tick(controls, freezer)
    assert watch.status == "burn"
    boiler(hass, flow=48.0, ret=36.0)
    assert tick(controls, freezer).status == "pause"
    assert watch.report()["flow_target"] == 25.0
    await hass.async_block_till_done()
    assert hass.states.get(SENSOR).state == "pause"
    # A real flame during the planned pause is the conventional strategy's, not a fault.
    for _ in range(20):
        boiler(hass, flow=48.0, ret=36.0, power=60.0)
        tick(controls, freezer, flame=True)
    assert watch.status == "pause"
    assert calls == []


async def test_hot_water_a_dead_sensor_and_standing_down(hass, gentle, sources, freezer):
    _, controls, calls = await running(hass, gentle)
    assert tick(controls, freezer, water=True).status == "hot_water"
    assert controls.gentle.report()["flow_target"] is None
    seen = set()
    for _ in range(8):
        boiler(hass)
        hass.states.async_set("sensor.return", "unavailable", C)
        seen.add(tick(controls, freezer, 60).status)
    assert controls.gentle.status == "no_readings" and seen == {"hot_water", "no_readings"}
    assert controls.gentle.report()["missing"] == ["ret"]
    boiler(hass)
    assert tick(controls, freezer).status == "no_readings"  # not until they have lasted
    freezer.tick(110)
    boiler(hass)
    assert tick(controls, freezer).status == "burn"
    controls.boiler.data.passive_reason = "Evohome is away"
    assert tick(controls, freezer).status == "stood_down"
    assert calls == []


async def test_only_real_radiator_burns_count_as_heat(hass, gentle, sources, freezer):
    _, controls, _ = await running(hass, gentle)
    watch = tick(controls, freezer)
    assert watch.status == "burn" and watch.last_burn_at is None
    tick(controls, freezer, flame=True, water=True, heating=False)
    assert watch.last_burn_at is None
    tick(controls, freezer, flame=True)
    assert watch.last_burn_at == dt_util.utcnow()


async def test_a_failure_in_the_shadow_stays_in_the_shadow(hass, gentle, sources, freezer):
    _, controls, _ = await running(hass, gentle)
    controls.gentle._rooms = lambda *_: 1 / 0
    watch = tick(controls, freezer)
    assert (watch.status, watch.report()["error"]) == ("error", "ZeroDivisionError")
    del controls.gentle._rooms
    assert tick(controls, freezer).status == "burn"


async def test_a_room_under_manual_control_is_left_out(hass, gentle, sources, freezer):
    _, controls, _ = await running(hass, gentle)
    controls.rooms["study"].data.state = "manual"
    watch = tick(controls, freezer)
    assert watch.status == "idle"
    assert watch.report()["rooms"]["Living room"]["valve"] == "leave"


async def test_a_burn_for_a_room_set_by_hand_is_no_fault_in_shadow(hass, gentle, sources, freezer):
    _, controls, _ = await running(hass, gentle)
    room = controls.rooms["study"].data
    room.state, room.zone_setpoint = "manual", 22.0
    hass.states.async_set("climate.study", "heat", {"heat_demand": 1.0})
    for _ in range(12):
        boiler(hass)
        assert tick(controls, freezer).status == "burn"
    assert controls.gentle.fault is None


async def test_the_options_are_validated_and_saved(hass, config, sources):
    entry = await setup(hass, config)

    async def submit(values):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"next_step_id": "gentle"}
        )
        assert result["step_id"] == "gentle"
        return await hass.config_entries.options.async_configure(result["flow_id"], values)

    result = await submit({"mode": "on"})
    assert result["errors"] == {"base": "gentle_needs_main_room"}
    result = await submit({"mode": "off", "power_min": 35, "pump_entity": "binary_sensor.pump"})
    assert result["type"] == "create_entry"
    await hass.async_block_till_done()
    saved = effective_config(entry)["gentle"]
    assert saved["power_min"] == 35.0 and saved["pump_entity"] == "binary_sensor.pump"


@pytest.mark.parametrize(
    "change,error",
    [
        ({}, None),
        ({"comfort_rooms": ["a"]}, "gentle_rooms_overlap"),
        ({"circulation_room": "a"}, "gentle_rooms_overlap"),
        ({"night_from": "25:00"}, "gentle_invalid"),
        ({"cold_power": 30.0}, "gentle_invalid"),
        ({"mode": "shadow"}, "gentle_invalid"),
    ],
)
def test_validation(change, error):
    values = {**DEFAULTS, "mode": "on", "main_rooms": ["a"], **change}
    assert validation_error(values) == error


def test_unusable_settings_fall_back():
    cfg = gentle_config({"gentle": {"mode": "active", "night_from": "x", "power_min": "hot"}})
    assert cfg == DEFAULTS
    assert house_config(gentle_config({"gentle": {"power_min": 35.0}})).boiler.power_max == 45.0


@pytest.mark.parametrize("hour,night", [(21, False), (22, True), (3, True), (7, False)])
def test_night_runs_past_midnight(hour, night):
    assert is_night(DEFAULTS, datetime(2026, 12, 23, hour)) is night
    assert is_night(DEFAULTS, datetime(2026, 12, 23, hour) + timedelta(minutes=30)) is night
