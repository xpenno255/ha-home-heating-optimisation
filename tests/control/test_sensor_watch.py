"""The sensor watch: a silent room sensor hands over to the thermostat, and the user is told."""

from datetime import timedelta
from types import SimpleNamespace

import pytest
from homeassistant.components import persistent_notification as pn
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.entity import EntityCategory
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.home_heating_optimisation.const import DOMAIN, effective_config
from custom_components.home_heating_optimisation.control.migration import handover
from custom_components.home_heating_optimisation.control.overview import ENTITY_ID
from custom_components.home_heating_optimisation.control.sensor_watch import (
    DEFAULTS,
    SETTLE,
    sensor_watch_config,
    stale_limit,
)
from tests.control.test_runtime import controlled as controlled  # noqa: F401 - fixture
from tests.control.test_runtime import start
from tests.test_integration import setup

AIR, ZONE = "sensor.air", "climate.study"
SILENT, BATTERY = "room_sensor_silent_study", "room_sensor_battery_study"
NOTE = f"{DOMAIN}_room_sensor_study"


def test_options_are_normalised_and_off_means_no_limit():
    assert sensor_watch_config({}) == DEFAULTS
    assert stale_limit({}) == timedelta(minutes=180)
    raw = {
        "sensor_watch_enabled": 1,
        "sensor_stale_minutes": 5,
        "sensor_alert_minutes": "nonsense",
        "sensor_battery_percent": 90,
    }
    options = sensor_watch_config({"sensor_watch": raw})
    assert options["sensor_stale_minutes"] == 30 and options["sensor_alert_minutes"] == 30
    assert options["sensor_battery_percent"] == 50 and options["sensor_watch_enabled"] is True
    assert stale_limit({"sensor_watch": {"sensor_watch_enabled": False}}) is None


def device_with_battery(hass):
    """Put the room sensor, its humidity and its battery level on one device."""
    registry, devices = er.async_get(hass), dr.async_get(hass)
    owner = MockConfigEntry(domain="test")
    owner.add_to_hass(hass)
    device = devices.async_get_or_create(config_entry_id=owner.entry_id, identifiers={("t", "air")})
    for unique, name in (("air_t", "air"), ("air_h", "air_humidity")):
        registry.async_get_or_create(
            "sensor", "test", unique, suggested_object_id=name, device_id=device.id
        )
    registry.async_get_or_create(
        "sensor",
        "test",
        "air_b",
        suggested_object_id="air_battery",
        device_id=device.id,
        entity_category=EntityCategory.DIAGNOSTIC,
        original_device_class="battery",
    )


async def running(hass, controlled, zone=17.5):  # noqa: F811
    """An active room whose own sensor reads 18.0 and whose thermostat reads ``zone``."""
    hass.states.async_set(ZONE, "auto", {"current_temperature": zone, "temperature": 20})
    entry, c, calls = await start(hass, controlled)
    await handover(c)
    await c.set_mode("study", "active")
    return entry, c, c.rooms["study"], entry.runtime_data.sensor_watch


async def later(hass, freezer, c, watch, minutes):
    freezer.tick(timedelta(minutes=minutes))
    await c.refresh()
    watch.evaluate()
    await hass.async_block_till_done()


def issue(hass, issue_id):
    return ir.async_get(hass).async_get_issue(DOMAIN, issue_id)


def notifications(hass):
    return pn._async_get_or_create_notifications(hass)


async def test_a_sensor_silent_past_the_limit_hands_over_to_the_thermostat(
    hass,
    controlled,  # noqa: F811
    sources,
    freezer,
):
    entry, c, room, watch = await running(hass, controlled)
    assert room.data.air_sensor == AIR and not room.data.air_standin
    assert room.data.sensor_gap_k == pytest.approx(0.5)
    written = room.data.zone_setpoint
    # Its last value stays in the state machine, as a dead battery leaves it.
    await later(hass, freezer, c, watch, 179)
    assert room.data.air_temp_source == AIR and not room.data.air_standin
    await later(hass, freezer, c, watch, 2)
    # The thermostat's reading stands in, corrected by the two sensors' usual difference,
    # and that difference is kept as it was: the room is held where it was held before.
    assert room.data.air_standin and room.data.air_standin_reason == "not heard from for 181 min"
    assert room.data.air_temp_source == f"{ZONE}.current_temperature"
    assert room.data.air_temp == pytest.approx(18.0) and room.data.sensor_gap_k == pytest.approx(
        0.5
    )
    assert any("not heard from for 181 min" in note for note in room.data.fallbacks)
    assert any("usual sensor gap (+0.5 K)" in note for note in room.data.fallbacks)
    assert room.data.zone_setpoint == written
    # The thermostat moves and the room follows it, still in the room sensor's terms.
    hass.states.async_set(ZONE, "auto", {"current_temperature": 18.1, "temperature": 20})
    await later(hass, freezer, c, watch, 1)
    assert room.data.air_temp == pytest.approx(18.6)
    # A new reading from the sensor itself and it is the room's sensor again, at once.
    hass.states.async_set(AIR, 18.4, {"unit_of_measurement": "°C"})
    await later(hass, freezer, c, watch, 1)
    assert room.data.air_temp_source == AIR and not room.data.air_standin
    assert room.data.air_temp == 18.4 and room.data.air_standin_reason == ""


async def test_another_measurement_on_the_device_shows_it_is_alive(
    hass,
    controlled,  # noqa: F811
    sources,
    freezer,
):
    device_with_battery(hass)
    entry, c, room, watch = await running(hass, controlled)
    # A steady room: the temperature holds for hours while the humidity still moves.
    for value in (51, 52, 53):
        await later(hass, freezer, c, watch, 100)
        hass.states.async_set("sensor.air_humidity", value, {"device_class": "humidity"})
    await later(hass, freezer, c, watch, 100)
    assert room.data.air_temp_source == AIR and not room.data.air_standin
    assert room.data.air_heard_at == hass.states.get("sensor.air_humidity").last_changed
    # Then nothing at all from the device.
    await later(hass, freezer, c, watch, 100)
    assert room.data.air_standin


async def test_with_the_watch_off_a_silent_sensor_is_still_believed(
    hass,
    controlled,  # noqa: F811
    sources,
    freezer,
):
    controlled["sensor_watch"] = {"sensor_watch_enabled": False}
    entry, c, room, watch = await running(hass, controlled)
    await later(hass, freezer, c, watch, 600)
    assert room.data.air_temp_source == AIR and not room.data.air_standin
    assert watch.report()["status"] == "off" and watch.note("study") is None
    # Unavailable still hands over, as it always did.
    hass.states.async_set(AIR, "unavailable")
    await later(hass, freezer, c, watch, 1)
    assert room.data.air_standin and room.data.air_standin_reason == "unavailable"
    assert issue(hass, SILENT) is None


async def test_the_user_is_told_once_per_outage_and_when_it_ends(
    hass,
    controlled,  # noqa: F811
    sources,
    freezer,
):
    entry, c, room, watch = await running(hass, controlled)
    events = []
    for name in ("silent", "recovered"):
        hass.bus.async_listen(f"{DOMAIN}_room_sensor_{name}", lambda e: events.append(e))
    hass.states.async_set(AIR, "unavailable")
    await later(hass, freezer, c, watch, 1)
    assert watch.report()["status"] == "stand_in" and issue(hass, SILENT) is None
    await later(hass, freezer, c, watch, 28)
    assert issue(hass, SILENT) is None
    await later(hass, freezer, c, watch, 2)
    found = issue(hass, SILENT)
    assert found is not None and found.translation_key == "room_sensor_silent"
    assert found.translation_placeholders["room"] == room.room_name
    assert found.translation_placeholders["entity"] == AIR
    assert found.translation_placeholders["reason"] == "unavailable"
    assert AIR in notifications(hass)[NOTE]["message"]
    assert [e.event_type for e in events] == [f"{DOMAIN}_room_sensor_silent"]
    assert events[0].data["room_id"] == "study" and events[0].data["reason"] == "unavailable"
    report = watch.report()["rooms"][room.room_name]
    assert report["status"] == "stand_in" and report["alerted"] and report["outage_count"] == 1
    assert watch.note("study") == "Room sensor unavailable · using the thermostat"
    # Hours more of the same: still the one alert.
    await later(hass, freezer, c, watch, 300)
    assert len(events) == 1 and watch.report()["rooms"][room.room_name]["outage_count"] == 1
    journal = entry.runtime_data.journal.events(kinds=["sensor_watch"])
    assert [e["data"]["state"] for e in journal] == ["silent"]
    assert journal[0]["room_id"] == "study" and journal[0]["data"]["entity_id"] == AIR
    # Back: said so only once it has stayed back for a couple of minutes.
    hass.states.async_set(AIR, 18.2, {"unit_of_measurement": "°C"})
    await later(hass, freezer, c, watch, 1)
    assert issue(hass, SILENT) is not None and not room.data.air_standin
    await later(hass, freezer, c, watch, SETTLE.total_seconds() / 60)
    assert issue(hass, SILENT) is None and NOTE not in notifications(hass)
    assert f"{NOTE}_recovered" in notifications(hass)
    assert [e.event_type for e in events][-1] == f"{DOMAIN}_room_sensor_recovered"
    assert watch.report()["status"] == "ok" and watch.note("study") is None


async def test_a_short_drop_out_passes_without_an_alert(
    hass,
    controlled,  # noqa: F811
    sources,
    freezer,
):
    entry, c, room, watch = await running(hass, controlled)
    hass.states.async_set(AIR, "unavailable")
    await later(hass, freezer, c, watch, 10)
    hass.states.async_set(AIR, 18.0, {"unit_of_measurement": "°C"})
    await later(hass, freezer, c, watch, 1)
    report = watch.report()["rooms"][room.room_name]
    assert report["status"] == "ok" and report["since"] is None and report["outage_count"] == 0
    # A second one starts its own count.
    hass.states.async_set(AIR, "unavailable")
    await later(hass, freezer, c, watch, 25)
    assert issue(hass, SILENT) is None


async def test_a_low_battery_is_reported_and_taken_back_after_a_change(
    hass,
    controlled,  # noqa: F811
    sources,
    freezer,
):
    device_with_battery(hass)
    hass.states.async_set("sensor.air_battery", 64, {"device_class": "battery"})
    entry, c, room, watch = await running(hass, controlled)
    events = []
    hass.bus.async_listen(f"{DOMAIN}_room_sensor_battery_low", lambda e: events.append(e))
    await later(hass, freezer, c, watch, 1)
    report = watch.report()["rooms"][room.room_name]
    assert report["battery"] == 64 and report["battery_entity"] == "sensor.air_battery"
    assert issue(hass, BATTERY) is None
    hass.states.async_set("sensor.air_battery", 20, {"device_class": "battery"})
    hass.states.async_set(AIR, 18.1, {"unit_of_measurement": "°C"})
    await later(hass, freezer, c, watch, 1)
    found = issue(hass, BATTERY)
    assert found is not None and found.translation_placeholders["level"] == "20"
    assert f"{NOTE}_battery" in notifications(hass) and len(events) == 1
    assert watch.report()["status"] == "battery_low"
    assert watch.note("study") == "Room sensor battery 20%"
    # Hovering just above the line does not take it back; unavailable says nothing.
    for value in (22, "unavailable", 19):
        hass.states.async_set("sensor.air_battery", value, {"device_class": "battery"})
        await later(hass, freezer, c, watch, 1)
        assert issue(hass, BATTERY) is not None and len(events) == 1
    hass.states.async_set("sensor.air_battery", 100, {"device_class": "battery"})
    await later(hass, freezer, c, watch, 1)
    assert issue(hass, BATTERY) is None and f"{NOTE}_battery" not in notifications(hass)
    assert watch.note("study") is None


async def test_a_room_on_its_thermostat_alone_is_not_watched(
    hass,
    controlled,  # noqa: F811
    sources,
    freezer,
):
    entry, c, room, watch = await running(hass, controlled)
    # A room with no sensor of its own: there is nothing to go silent.
    alone = SimpleNamespace(
        room_name="Max Room",
        data=SimpleNamespace(air_sensor="", air_standin=False, air_heard_at=None),
    )
    assert watch._evaluate_one("max_room", alone, dt_util.utcnow()) is True
    report = watch.report()["rooms"]["Max Room"]
    assert report["status"] == "unwatched" and report["sensor"] is None
    assert watch.note("max_room") is None
    # A sensor named for the room that Home Assistant does not have is a silent one.
    hass.states.async_remove(AIR)
    await later(hass, freezer, c, watch, 1)
    await later(hass, freezer, c, watch, 30)
    assert room.data.air_standin and room.data.air_standin_reason == "unavailable"
    assert issue(hass, SILENT) is not None


async def test_the_report_and_the_card_carry_the_watch(
    hass,
    controlled,  # noqa: F811
    sources,
    freezer,
):
    entry, c, room, watch = await running(hass, controlled)
    hass.states.async_set(AIR, "unavailable")
    await later(hass, freezer, c, watch, 1)
    # The card's line follows on the room's next check, within the minute.
    await c.refresh()
    await hass.async_block_till_done()
    sensors = c.report()["sensors"]
    assert sensors["status"] == "stand_in" and sensors["stale_minutes"] == 180
    assert sensors["rooms"][room.room_name]["sensor"] == AIR
    [card_room] = hass.states.get(ENTITY_ID).attributes["rooms"]
    assert card_room["sensor_note"] == "Room sensor unavailable · using the thermostat"


async def test_the_options_step_saves_the_section(hass, config, sources):
    entry = await setup(hass, config)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "sensor_watch"}
    )
    assert result["type"] == "form" and result["step_id"] == "sensor_watch"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"sensor_stale_minutes": 240, "sensor_battery_percent": 15, "sensor_notify": False},
    )
    assert result["type"] == "create_entry"
    await hass.async_block_till_done()
    saved = effective_config(entry)["sensor_watch"]
    assert saved == {
        **DEFAULTS,
        "sensor_stale_minutes": 240,
        "sensor_battery_percent": 15,
        "sensor_notify": False,
    }
