"""Trials are gone; what an earlier release left behind is put right or left readable."""

import pytest
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir

from custom_components.home_heating_optimisation.const import DOMAIN
from tests.control.test_runtime import controlled as controlled
from tests.control.test_runtime import start


def trial(**changes):
    """An entry as v0.40.1 stored it."""
    at = "2026-12-01T10:00:00+00:00"
    return {
        "id": "abc123",
        "scope": "study",
        "parameter": "trust_k",
        "baseline_value": 0.8,
        "target_value": 0.6,
        "rollback_value": 0.8,
        "bounds": {},
        "duration_hours": 2,
        "stop_criteria": {},
        "success_criteria": {},
        "state": "running",
        "created_at": at,
        "updated_at": at,
        "history": [{"state": "running", "at": at, "by": "owner"}],
        **changes,
    }


async def restarted(hass, controlled, hass_storage, *trials):
    """Reload with these trials stored and the trial value still in use."""
    entry, controls, _ = await start(hass, controlled)
    controls.rooms["study"].set_tunable("trust_k", 0.6)
    await controls.rooms["study"]._store.async_save()
    assert await hass.config_entries.async_unload(entry.entry_id)
    key = f"{DOMAIN}.{entry.entry_id}.trials"
    hass_storage[key] = {"version": 1, "data": {"schema": 1, "trials": list(trials)}}
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry, entry.runtime_data.controls, hass_storage[key]["data"]["trials"]


def issue(hass):
    return ir.async_get(hass).async_get_issue(DOMAIN, "trial_rollback_failed_abc123")


@pytest.mark.parametrize("state", ["starting", "running", "rollback_failed"])
async def test_a_trial_still_running_gives_its_value_back_once(
    hass, controlled, sources, hass_storage, state
):
    entry, controls, [stored] = await restarted(hass, controlled, hass_storage, trial(state=state))
    assert controls.rooms["study"].get_tunable("trust_k") == 0.8
    assert controls.rooms["study"]._store.get("trust_k") == 0.8
    assert stored["state"] == "stopped" and stored["history"][-1]["state"] == "stopped"
    assert issue(hass) is None
    # The owner's own later choice is not undone by the next restart.
    controls.rooms["study"].set_tunable("trust_k", 0.5)
    await controls.rooms["study"]._store.async_save()
    assert await hass.config_entries.async_reload(entry.entry_id)
    assert entry.runtime_data.controls.rooms["study"].get_tunable("trust_k") == 0.5


@pytest.mark.parametrize(
    "changes",
    [{"parameter": "overdrive_limit"}, {"rollback_value": 9.0}, {"scope": "attic"}],
)
async def test_a_value_that_cannot_be_restored_is_reported(
    hass, controlled, sources, hass_storage, changes
):
    _, controls, [stored] = await restarted(hass, controlled, hass_storage, trial(**changes))
    assert controls.rooms["study"].get_tunable("trust_k") == 0.6
    assert stored["state"] == "running"
    assert issue(hass).translation_placeholders["parameter"] == stored["parameter"]


async def test_finished_or_unreadable_trials_are_left_alone(
    hass, controlled, sources, hass_storage
):
    finished = trial(state="expired")
    entry, controls, trials = await restarted(hass, controlled, hass_storage, finished)
    assert trials == [finished] and controls.rooms["study"].get_tunable("trust_k") == 0.6
    assert await hass.config_entries.async_unload(entry.entry_id)
    key = f"{DOMAIN}.{entry.entry_id}.trials"
    hass_storage[key] = {"version": 1, "data": ["unexpected"]}
    assert await hass.config_entries.async_setup(entry.entry_id)
    assert hass_storage[key]["data"] == ["unexpected"]


async def test_the_sensor_goes_and_the_journal_events_stay(hass, controlled, sources, hass_storage):
    entry, _, _ = await start(hass, controlled)
    registry = er.async_get(hass)
    left = registry.async_get_or_create(
        "sensor", DOMAIN, f"{entry.entry_id}:system:trials", config_entry=entry
    )
    entry.runtime_data.journal.record(
        "trial", room_id="study", data={"from": "running", "to": "expired"}
    )
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert registry.async_get(left.entity_id) is None
    result = await hass.services.async_call(
        DOMAIN, "get_journal", {"kinds": ["trial"]}, blocking=True, return_response=True
    )
    assert [e["data"]["to"] for e in result["events"]] == ["expired"]
