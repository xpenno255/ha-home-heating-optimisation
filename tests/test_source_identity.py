"""Entity registry rename continuity stays within declared source fields."""

from copy import deepcopy

from homeassistant.config_entries import ConfigEntryDisabler
from homeassistant.core import Event
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.selector import EntitySelector
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.home_heating_optimisation.config_flow import (
    KEPT_SECTIONS,
    HeatingOptionsFlow,
)
from custom_components.home_heating_optimisation.const import DOMAIN, SYSTEM_SOURCES
from custom_components.home_heating_optimisation.source_identity import (
    BOILER_FIELDS,
    HUB_FIELDS,
    OBSERVATION_FIELDS,
    OBSERVATION_ROOM_FIELDS,
    ROOM_CONTROL_FIELDS,
    SECTION_FIELDS,
    async_handle_entity_registry_updated,
    async_register_source_identity,
    update_source_references,
)
from tests.control.test_runtime import controlled as controlled
from tests.control.test_runtime import start
from tests.test_energy import advance, freeze, metered, set_meter
from tests.test_integration import setup


def config_with_sources():
    old = "sensor.old_input"
    return {
        "outdoor_temperature": old,
        "boiler_decision_sensor": old,
        "rooms": [
            {
                "id": "stable-room-id",
                "name": "Old input is harmless text",
                "climate": "climate.old_zone",
                "air_sensor": old,
                "demand_sensor": old,
                "comfort_target_sensor": old,
            }
        ],
        "description": f"Keep {old} in free text",
        "template": "{{ states('sensor.old_input') }}",
        "control": {
            "hub": {"outdoor_temp_sensor": old, "notes": old},
            "rooms": {
                "stable-room-id": {
                    "air_source": old,
                    "config": {
                        "primary_climate": "climate.old_zone",
                        "backup_climate": "climate.old_backup",
                        "air_temp_sensor": old,
                        "window_sensors": ["binary_sensor.window", old],
                        "name": old,
                    },
                    "seed": {"history": old},
                }
            },
            "boiler": {
                "config": {
                    "flow_setpoint_entity": "number.flow",
                    "outdoor_temp_entity": old,
                    "zone_demand_entities": [old, "sensor.other"],
                    "notes": old,
                }
            },
            "observer_before": {
                "outdoor_temperature": old,
                "rooms": [{"id": "stable-room-id", "air_sensor": old}],
            },
        },
        "mqtt_sources": [{"entity_id": old, "topic": "ems/state", "field": "flow"}],
    }


def test_update_source_references_is_exact_and_preserves_identity():
    config = config_with_sources()
    updated = update_source_references(config, "sensor.old_input", "sensor.new_input")

    assert updated["outdoor_temperature"] == "sensor.new_input"
    assert updated["boiler_decision_sensor"] == "sensor.new_input"
    room = updated["rooms"][0]
    assert room["id"] == "stable-room-id"
    assert room["air_sensor"] == "sensor.new_input"
    assert room["demand_sensor"] == "sensor.new_input"
    assert room["comfort_target_sensor"] == "sensor.new_input"
    assert room["climate"] == "climate.old_zone"

    control = updated["control"]
    assert control["hub"]["outdoor_temp_sensor"] == "sensor.new_input"
    control_room = control["rooms"]["stable-room-id"]
    assert control_room["air_source"] == "sensor.new_input"
    assert control_room["config"]["air_temp_sensor"] == "sensor.new_input"
    assert control_room["config"]["window_sensors"] == ["binary_sensor.window", "sensor.new_input"]
    assert control["boiler"]["config"]["outdoor_temp_entity"] == "sensor.new_input"
    assert control["boiler"]["config"]["zone_demand_entities"] == [
        "sensor.new_input",
        "sensor.other",
    ]
    assert updated["mqtt_sources"][0]["entity_id"] == "sensor.new_input"

    # Text, templates, persistence seeds, and the rollback copy are untouched.
    assert updated["description"] == config["description"]
    assert updated["template"] == config["template"]
    assert updated["control"]["hub"]["notes"] == "sensor.old_input"
    assert updated["control"]["rooms"]["stable-room-id"]["config"]["name"] == "sensor.old_input"
    assert updated["control"]["rooms"]["stable-room-id"]["seed"] == {"history": "sensor.old_input"}
    assert updated["control"]["observer_before"] == config["control"]["observer_before"]
    assert config["control"]["observer_before"]["outdoor_temperature"] == "sensor.old_input"


async def test_registry_rename_updates_disabled_data_and_options(hass):
    old = "sensor.old_input"
    new = "sensor.new_input"
    data = config_with_sources()
    options = deepcopy(data)
    entry = MockConfigEntry(
        domain=DOMAIN,
        data=data,
        options=options,
        disabled_by=ConfigEntryDisabler.USER,
    )
    entry.add_to_hass(hass)
    unsubscribe = async_register_source_identity(hass)

    registry = er.async_get(hass)
    registry.async_get_or_create(
        "sensor", "test_platform", "old_input", suggested_object_id="old_input"
    )
    registry.async_update_entity(old, new_entity_id=new)
    await hass.async_block_till_done()

    assert entry.disabled_by is ConfigEntryDisabler.USER
    assert entry.data["outdoor_temperature"] == new
    assert entry.options["outdoor_temperature"] == new
    assert entry.data["control"]["observer_before"]["outdoor_temperature"] == old
    assert entry.options["control"]["observer_before"]["outdoor_temperature"] == old
    unsubscribe()


async def test_unrelated_rename_and_deletion_are_ignored(hass):
    config = config_with_sources()
    entry = MockConfigEntry(domain=DOMAIN, data=config)
    entry.add_to_hass(hass)
    original = deepcopy(dict(entry.data))

    unrelated = Event(
        er.EVENT_ENTITY_REGISTRY_UPDATED,
        {
            "action": "update",
            "old_entity_id": "sensor.unrelated",
            "entity_id": "sensor.renamed",
        },
    )
    removed = Event(
        er.EVENT_ENTITY_REGISTRY_UPDATED,
        {"action": "remove", "entity_id": "sensor.old_input"},
    )
    assert await async_handle_entity_registry_updated(hass, unrelated) == 0
    assert await async_handle_entity_registry_updated(hass, removed) == 0
    assert dict(entry.data) == original


async def test_every_entity_field_in_the_options_follows_a_rename(hass, controlled, sources):
    """A new section, or a new entity field in one, must be added to the rename table."""
    # control and mqtt_sources have a shape of their own and are handled by name.
    assert set(SECTION_FIELDS) == set(KEPT_SECTIONS) - {"control", "mqtt_sources"}

    entry, _, _ = await start(hass, controlled)
    flow = HeatingOptionsFlow()
    flow.hass = hass
    flow.handler = entry.entry_id
    menu = (await flow.async_step_init())["menu_options"]
    # The mapping and control menus lead on to these forms.
    known = {
        "control_hub": HUB_FIELDS,
        "control_boiler": BOILER_FIELDS,
        "control_rooms": ROOM_CONTROL_FIELDS,
        "system": (*OBSERVATION_FIELDS, *SYSTEM_SOURCES),
        "room": OBSERVATION_ROOM_FIELDS,
    }
    for step in menu:
        if step not in ("mapping", "control"):
            known[step] = SECTION_FIELDS[step]
    await flow.async_step_mapping()
    flow.zones, flow.room_index, flow.pending = ["climate.study"], 0, {"rooms": []}
    checked = 0
    for step, fields in known.items():
        form = await getattr(flow, f"async_step_{step}")()
        assert form["type"] == "form", step
        for key, field in form["data_schema"].schema.items():
            if not isinstance(field, EntitySelector):
                continue
            name = str(key)
            if step == "energy" and name.startswith("meter_"):
                name = "meters"  # stored as a list, covered by the test below
                assert update_source_references(
                    {"energy": {"meters": [{"entity": "sensor.old"}]}}, "sensor.old", "sensor.new"
                ) == {"energy": {"meters": [{"entity": "sensor.new"}]}}
            else:
                assert name in fields, f"{step}.{name} does not follow an entity rename"
            checked += 1
    assert checked > 40


def test_every_section_field_is_rewritten():
    old, new = "sensor.old", "sensor.new"
    config = {
        section: {field: [old] if field in LISTS else old for field in fields} | {"note": old}
        for section, fields in SECTION_FIELDS.items()
    }
    updated = update_source_references(config, old, new)
    for section, fields in SECTION_FIELDS.items():
        for field in fields:
            assert updated[section][field] == ([new] if field in LISTS else new), section
        assert updated[section]["note"] == old


LISTS = ("people", "work_zones", "gateway_entities")


async def test_renaming_the_meter_keeps_its_history(hass, config, sources, freezer):
    registry = er.async_get(hass)
    registry.async_get_or_create("sensor", "test", "gas", suggested_object_id="gas")
    freeze(hass, freezer)
    set_meter(hass, 1000.0)
    entry = await setup(hass, metered(config))
    await advance(hass, freezer, 5)
    set_meter(hass, 1000.5)
    await advance(hass, freezer, 5)
    before = [b["time"] for b in entry.runtime_data.energy.store.buckets]
    assert len(before) >= 2

    registry.async_update_entity("sensor.gas", new_entity_id="sensor.gas_total")
    set_meter(hass, 1000.5, entity="sensor.gas_total")
    await hass.async_block_till_done()
    energy = entry.runtime_data.energy
    assert energy.specs[0]["entity"] == "sensor.gas_total"
    assert [b["time"] for b in energy.store.buckets][: len(before)] == before
    assert energy.store.last_readings["fuel_input"]["entity"] == "sensor.gas_total"
