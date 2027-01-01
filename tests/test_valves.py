"""The radiator valves' own position is used, whatever ramses_cc makes of the zone's demand."""

import logging
import math
from copy import deepcopy

import pytest
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.home_heating_optimisation.control.overview import _demand
from custom_components.home_heating_optimisation.telemetry import Telemetry
from tests.control.test_gentle_watch import gentle as gentle  # noqa: F401 - fixture
from tests.control.test_gentle_watch import running, tick
from tests.control.test_runtime import controlled as controlled  # noqa: F401 - fixture
from tests.test_integration import setup

CTL = "01:144444"
PERCENT = {"unit_of_measurement": "%"}
ROOM = {"current_temperature": 18, "temperature": 20}


def converted(position):
    """What ramses_rf 0.61.8 and later make of a valve position (its ``_transform``)."""
    p = position * 100
    if p <= 30:
        return 0.0
    t0, t1, t2 = (0, 30, 70) if p <= 70 else (30, 70, 100)
    return math.floor((p - t1) * t1 / (t2 - t1) + t0 + 0.5) / 100


class House:
    """A RAMSES controller as ramses_cc registers it: one zone, its valves, their sensors."""

    def __init__(self, hass, valves=("04:068203", "04:068211")):
        self.hass, self.valves = hass, valves
        self.entry = MockConfigEntry(domain="ramses_cc")
        self.entry.add_to_hass(hass)
        self.entities = er.async_get(hass)
        self.device = dr.async_get(hass).async_get_or_create(
            config_entry_id=self.entry.entry_id, identifiers={("ramses_cc", CTL)}
        )
        self.add("climate", f"{CTL}_01", "study")
        self.add("sensor", f"{CTL}_01-heat_demand", "study_demand")
        self.add("binary_sensor", f"{CTL}-status", "status", device_id=self.device.id)
        for valve in valves:
            self.add("sensor", f"{valve}-heat_demand", self.name(valve))
        self.publish(valves)

    def add(self, domain, unique_id, name, **more):
        self.hass.states.async_remove(f"{domain}.{name}")  # else it is registered as name_2
        return self.entities.async_get_or_create(
            domain,
            "ramses_cc",
            unique_id,
            config_entry=self.entry,
            suggested_object_id=name,
            **more,
        )

    @staticmethod
    def name(valve):
        return f"{valve.replace(':', '_')}_heat_demand"

    def publish(self, valves):
        zones = {"01": {"class": "radiator_valve", "actuators": list(valves)}}
        self.hass.states.async_set(
            "binary_sensor.status", "off", {"id": CTL, "working_schema": {"zones": zones}}
        )

    def zone(self, demand):
        attributes = {**ROOM, "id": f"{CTL}_01", "heating_type": "radiator_valve"}
        self.hass.states.async_set("climate.study", "heat", attributes | {"heat_demand": demand})
        self.hass.states.async_set(
            "sensor.study_demand",
            "unknown" if demand is None else demand * 100,
            {**PERCENT, "id": f"{CTL}_01"},
        )

    def open(self, *positions, convert=True):
        """Set the valves and what the zone is said to ask for."""
        for valve, position in zip(self.valves, positions, strict=True):
            self.hass.states.async_set(
                f"sensor.{self.name(valve)}",
                "unknown" if position is None else position * 100,
                {**PERCENT, "id": valve},
            )
        known = [p for p in positions if p is not None]
        most = max(known, default=None)
        self.zone(converted(most) if convert and known else most)


def read(hass):
    get = Telemetry(hass, []).get
    return get("climate.study").attributes["heat_demand"], get("sensor.study_demand").state


@pytest.mark.parametrize(
    ("positions", "fraction"),
    [((0.0, 0.0), 0.0), ((0.1, 0.25), 0.25), ((0.54, 0.0), 0.54), ((1.0, 0.8), 1.0)],
)
async def test_the_most_open_valve_is_read_whatever_the_zone_says(hass, positions, fraction):
    house = House(hass)
    for convert in (True, False):
        house.open(*positions, convert=convert)
        demand, sensor = read(hass)
        assert demand == pytest.approx(fraction)
        assert float(sensor) == pytest.approx(fraction * 100)


async def test_nothing_else_in_the_thermostat_changes(hass):
    House(hass).open(0.2, 0.1)
    source = hass.states.get("climate.study")
    state = Telemetry(hass, []).get("climate.study")
    assert source.attributes["heat_demand"] == 0.0  # Home Assistant's own state is left alone
    assert state.state == "heat" and state.attributes == {**source.attributes, "heat_demand": 0.2}
    assert state.last_reported == source.last_reported and state.last_updated == source.last_updated


async def test_a_zone_that_already_gives_the_position_is_passed_on_untouched(hass):
    House(hass).open(0.14, 0.1, convert=False)
    get = Telemetry(hass, []).get
    for entity in ("climate.study", "sensor.study_demand"):
        assert get(entity) is hass.states.get(entity)


async def test_a_valve_not_yet_heard(hass):
    house = House(hass)
    house.open(None, 0.25)
    assert read(hass) == (0.25, "25.0")
    # None heard: not known. What the zone says is not taken for a position.
    house.open(None, None)
    house.zone(0.4)
    assert read(hass) == (None, "unknown")


async def test_a_zone_without_all_its_valve_sensors_keeps_its_own_figure(hass, freezer, caplog):
    house = House(hass)
    house.open(0.54, 0.1)
    sensor = f"sensor.{house.name(house.valves[0])}"
    house.entities.async_update_entity(sensor, disabled_by=er.RegistryEntryDisabler.USER)
    telemetry = Telemetry(hass, [])
    with caplog.at_level(logging.WARNING):
        assert telemetry.get("climate.study").attributes["heat_demand"] == 0.18
        assert telemetry.valves.sources("climate.study") == []
        assert "were not found" not in caplog.text  # it may only just have started
        for _ in range(3):
            freezer.tick(601)
            telemetry.get("climate.study")
    assert caplog.text.count("were not found") == 1


async def test_valves_are_found_again_after_a_rename_and_kept_while_unpublished(hass):
    house = House(hass)
    house.open(0.2, 0.1)
    telemetry = Telemetry(hass, [])
    assert telemetry.get("climate.study").attributes["heat_demand"] == 0.2
    hass.states.async_set("binary_sensor.status", "unavailable")
    old = f"sensor.{house.name(house.valves[0])}"
    house.entities.async_update_entity(old, new_entity_id="sensor.window_radiator")
    hass.states.async_remove(old)
    hass.states.async_set("sensor.window_radiator", 28, PERCENT)
    assert telemetry.get("climate.study").attributes["heat_demand"] == 0.28
    assert "sensor.window_radiator" in telemetry.valves.sources("climate.study")


async def test_other_entities_are_left_alone(hass):
    house = House(hass)
    house.open(0.2, 0.1)
    house.add("sensor", f"{CTL}_01-temperature", "study_temperature")
    hass.states.async_set("sensor.study_temperature", 18, {"id": f"{CTL}_01"})
    hass.states.async_set("climate.other", "heat", {"id": f"{CTL}_01", "heat_demand": 0.0})
    hass.states.async_set("sensor.controller", 18, {**PERCENT, "id": CTL})
    get = Telemetry(hass, []).get
    for entity in ("sensor.study_temperature", "climate.other", "sensor.controller"):
        assert get(entity) is hass.states.get(entity)
    assert get("climate.missing") is None


@pytest.mark.parametrize("schema", [None, {}, {"zones": None}, {"zones": {"01": {}}}])
async def test_an_unexpected_schema_is_no_error(hass, schema):
    House(hass).open(0.54, 0.1)
    hass.states.async_set("binary_sensor.status", "off", {"working_schema": schema})
    assert read(hass)[0] == 0.18


async def test_every_user_of_the_valves_sees_the_same_before_and_after_the_update(
    hass,
    gentle,  # noqa: F811
    sources,
    freezer,
):
    """ramses_cc 0.61.7 gives the position, 0.62.0 converts it: HHO must not notice."""
    config = deepcopy(gentle)
    config["control"]["boiler"]["config"]["zone_demand_entities"] = ["sensor.study_demand"]
    house = House(hass)
    house.open(0.3, 0.1, convert=False)
    entry, controls, _ = await running(hass, config)
    seen = []
    for convert in (False, True):
        house.open(0.3, 0.1, convert=convert)
        assert hass.states.get("climate.study").attributes["heat_demand"] == (
            0.0 if convert else 0.3
        )
        tick(controls, freezer)
        await controls.boiler.async_refresh()
        [spread] = controls._spread_rooms(set())
        [room] = entry.runtime_data.snapshot().rooms
        boiler = controls.boiler.data
        seen.append(
            (
                controls.gentle.rooms[0].valve,
                spread.valve,
                _demand(controls, controls.rooms["study"]),
                room.demand.value,
                boiler.zone_max_demand,
                boiler.weighted_demand,
            )
        )
    assert seen[0] == seen[1] == (0.3, 0.3, 30, 0.3, 30.0, pytest.approx(30.0))
    assert len(controls.report()["rooms"]["study"]["valve_sensors"]) == 2


async def test_the_published_heat_demand_is_the_valves_position(hass, config, sources):
    house = House(hass)
    house.open(0.2, 0.05)
    for demand_sensor in (None, "sensor.study_demand"):
        config["rooms"][0]["demand_sensor"] = demand_sensor
        entry = await setup(hass, config)
        assert hass.states.get("sensor.home_heating_optimisation_study_heat_demand").state == "20.0"
        await hass.config_entries.async_remove(entry.entry_id)
