"""The AI advisor is gone; an installation that used it upgrades, and can go back."""

from copy import deepcopy
from unittest.mock import patch

from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.home_heating_optimisation.analytics.store import source_signature
from custom_components.home_heating_optimisation.const import DOMAIN
from custom_components.home_heating_optimisation.control.migration import handover
from tests.control.test_runtime import controlled as controlled
from tests.control.test_runtime import start
from tests.test_integration import setup

# As v0.41.0 saved the options section.
SECTION = {
    "enabled": True,
    "daily_summary": "ai_task.heating",
    "followup": "ai_task.heating",
    "schedule_daily_summary": True,
    "schedule_hour": 9,
    "notify_enabled": True,
    "notify_targets": ["notify.phone"],
}
SENSORS = ("advisor", "advisor_latest_report", "recommendations")
BACKFILL = "custom_components.home_heating_optimisation.analytics.coordinator.async_backfill"


def journal_event(kind, origin, n):
    return {
        "schema": 1,
        "id": f"event-{n}",
        "time": dt_util.utcnow().timestamp() - 60 + n,
        "kind": kind,
        "room_id": "study" if kind == "recommendation" else None,
        "scope": "system",
        "origin": origin,
        "data": {"outcome": "proposed", "report_id": "r1"},
        "provenance": {},
    }


async def test_an_entry_with_an_advisor_section_starts_and_controls(hass, controlled, sources):
    controlled["advisor"] = deepcopy(SECTION)
    entry, controls, calls = await start(hass, controlled)
    assert entry.version == 1 and entry.data["advisor"] == SECTION  # as v0.41.0 needs it
    await handover(controls)
    await controls.set_mode("boiler", "auto")
    await controls.set_mode("study", "active")
    assert {kind for kind, _ in calls} == {"number", "ramses"}
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_the_history_era_is_the_same_with_and_without_the_section(hass, config, sources):
    config["analytics_enabled"] = True
    with patch(BACKFILL, return_value=([], False, "complete")):
        entry = await setup(hass, {**config, "advisor": deepcopy(SECTION)})
        store = entry.runtime_data.analytics.store
        before = deepcopy(store.signature)
        first = store.observations[0]["time"]
        await store.save()
        # Saving the room mapping again leaves the section out.
        hass.config_entries.async_update_entry(entry, data=config)
        await hass.async_block_till_done()
    store = entry.runtime_data.analytics.store
    assert "advisor" not in entry.runtime_data.config
    assert store.signature == before == source_signature(entry.runtime_data.config, "°C")
    assert store.previous_signature is None and store.observations[0]["time"] == first


async def test_only_the_three_sensors_leave_the_registry(hass, config, sources):
    entry = await setup(hass, config)
    registry = er.async_get(hass)
    kept = {e.unique_id for e in er.async_entries_for_config_entry(registry, entry.entry_id)}
    assert not kept & {f"{entry.entry_id}:system:{key}" for key in SENSORS}
    for key in (*SENSORS, "advisor_other"):
        unique_id = f"{entry.entry_id}:system:{key}"
        registry.async_get_or_create("sensor", DOMAIN, unique_id, config_entry=entry)
    other = registry.async_get_or_create("sensor", "other", f"{entry.entry_id}:system:advisor")
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    left = {e.unique_id for e in er.async_entries_for_config_entry(registry, entry.entry_id)}
    assert left == kept | {f"{entry.entry_id}:system:advisor_other"}
    assert registry.async_get(other.entity_id)


async def test_its_files_stay_and_its_journal_events_are_readable(
    hass, config, sources, hass_storage
):
    entry = MockConfigEntry(domain=DOMAIN, unique_id=DOMAIN, data=config)
    entry.add_to_hass(hass)
    files = {
        f"{DOMAIN}.{entry.entry_id}.{name}": {"version": 1, "data": {"schema": 1, name: ["kept"]}}
        for name in ("advisor", "recommendations")
    }
    hass_storage.update(deepcopy(files))
    old = [
        journal_event("advisor_report", "advisor", 1),
        journal_event("advisor_followup", "service", 2),
        journal_event("recommendation", "advisor", 3),
    ]
    hass_storage[f"{DOMAIN}.{entry.entry_id}.journal"] = {
        "version": 1,
        "data": {"schema": 1, "events": old, "truncated": False},
    }
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    async def read(**data):
        result = await hass.services.async_call(
            DOMAIN, "get_journal", data, blocking=True, return_response=True
        )
        assert result["status"] == "ready"
        return [e for e in result["events"] if e["id"].startswith("event-")]

    assert await read() == old
    assert await read(kinds=["recommendation"]) == old[2:]
    # From the daily files too, where v0.41.0 and later keep them.
    await entry.runtime_data.journal.flush()
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    del hass_storage[f"{DOMAIN}.{entry.entry_id}.journal"]
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert await read() == old
    assert entry.runtime_data.journal.record("recommendation") is None
    assert {key: hass_storage[key] for key in files} == files
