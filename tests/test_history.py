"""History correctness, storage failures, source changes and real HA lifecycle."""

import asyncio
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.core import State
from homeassistant.exceptions import ServiceValidationError
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.home_heating_optimisation.analytics.backfill import reconstruct
from custom_components.home_heating_optimisation.analytics.observations import snapshot
from custom_components.home_heating_optimisation.analytics.store import (
    HistoryStore,
    pack_history,
    source_signature,
    split_context,
    validate_point,
)
from custom_components.home_heating_optimisation.const import DOMAIN
from tests.test_integration import entity_id, setup

BASE = datetime(2026, 9, 12, tzinfo=timezone.utc)


def state(entity, value, minute=0, **attrs):
    at = BASE + timedelta(minutes=minute)
    return State(entity, str(value), attrs, last_updated=at, last_reported=at)


def test_selected_demand_and_its_own_expiry(config):
    states = {
        "climate.study": state(
            "climate.study", "auto", current_temperature=18, temperature=20, hvac_action="idle"
        ),
        "sensor.study_demand": state("sensor.study_demand", 80, minute=20, unit_of_measurement="%"),
    }
    point = snapshot(states, BASE + timedelta(minutes=31), config, "°C")
    zone = point["zones"]["study"]
    assert zone["temperature"] is None
    assert zone["target"] == 20
    assert zone["active"] is True  # hvac_action idle does not override selected demand.
    assert zone["demand_valid_until"] == (BASE + timedelta(minutes=50)).timestamp()
    assert (
        snapshot(states, BASE + timedelta(minutes=51), config, "°C")["zones"]["study"]["active"]
        is None
    )


def test_history_ignores_unrecorded_heartbeats_and_context_expires(config):
    climate = state("climate.study", "auto", current_temperature=18, temperature=20)
    climate.last_reported = BASE + timedelta(minutes=40)
    point = snapshot(
        {"climate.study": climate, "binary_sensor.heating": state("binary_sensor.heating", "on")},
        BASE + timedelta(minutes=40),
        config,
        "°C",
    )
    assert point["zones"]["study"]["temperature"] is None
    assert point["context"]["heating_active"] is None


def test_replay_matches_live_at_every_event_including_unknown_and_target_edges(config):
    end = BASE + timedelta(hours=2)
    history = {
        "climate.study": [
            state("climate.study", "auto", current_temperature=18, temperature=20),
            state("climate.study", "auto", minute=11, current_temperature=19, temperature=16),
            state("climate.study", "unavailable", minute=22),
        ],
        "sensor.study_demand": [
            state("sensor.study_demand", 80, unit_of_measurement="%"),
            state("sensor.study_demand", "unavailable", minute=7),
            state("sensor.study_demand", 0, minute=13, unit_of_measurement="%"),
        ],
    }
    points, truncated = reconstruct(history, BASE, end, config, "°C")
    assert not truncated
    for point in points:
        at = datetime.fromtimestamp(point["time"], timezone.utc)
        states = {
            e: max(eligible, key=lambda s: s.last_updated)
            for e, rows in history.items()
            if (eligible := [s for s in rows if s.last_updated <= at])
        }
        expected = snapshot(states, at, config, "°C")
        assert {k: v for k, v in point.items() if k != "intent"} == {
            k: v for k, v in expected.items() if k != "intent"
        }
    assert points[-1]["zones"]["study"]["active"] is None
    assert any(p["time"] == (BASE + timedelta(minutes=11)).timestamp() for p in points)


def test_decision_context_is_allowlisted_and_does_not_change_measurements(config):
    states = {
        "climate.study": state("climate.study", "auto", current_temperature=18, temperature=20)
    }
    before = snapshot(states, BASE, config, "°C")
    config["rooms"][0]["decision_sensor"] = "sensor.ot"
    states["sensor.ot"] = state(
        "sensor.ot", "holding", reason="comfort satisfied", api_key="private", prompt="private"
    )
    after = snapshot(states, BASE, config, "°C")
    assert before["zones"] == after["zones"]
    assert after["intent"]["rooms"]["study"]["decision_sensor"]["attributes"] == {
        "reason": "comfort satisfied"
    }


def test_decision_context_keeps_command_and_model_provenance(config):
    config["rooms"][0]["decision_sensor"] = "sensor.ot"
    states = {
        "sensor.ot": state(
            "sensor.ot",
            "active",
            reason="comfort satisfied",
            action="write",
            schedule_source="ramses",
            model_version="steady_state_ot_v2",
            requested_target=20.5,
            sent_target=20.5,
            pending_target=20.5,
            write_status="pending_readback",
            requested_at="2026-09-12T00:00:00+00:00",
            secret="must not be retained",
        )
    }
    context = snapshot(states, BASE, config, "°C")["intent"]["rooms"]["study"]["decision_sensor"]
    assert context["attributes"] == {
        "reason": "comfort satisfied",
        "action": "write",
        "requested_target": 20.5,
        "sent_target": 20.5,
        "pending_target": 20.5,
        "write_status": "pending_readback",
        "requested_at": "2026-09-12T00:00:00+00:00",
        "schedule_source": "ramses",
        "model_version": "steady_state_ot_v2",
    }


async def test_storage_roundtrip_mapping_eras_and_live_precedence(hass, config):
    signature = source_signature(config, "°C")
    store = HistoryStore(hass, "test")
    await store.load(signature)
    point = snapshot({}, BASE, config, "°C")
    store.append(point)
    store.adjustments.append({"time": BASE.timestamp(), "note": "Valve checked"})
    await store.merge([{**point, "zones": {}}])
    assert store.observations == [{k: v for k, v in point.items() if k != "intent"}]
    await store.save()
    restored = HistoryStore(hass, "test")
    await restored.load(signature)
    assert restored.observations == store.observations
    renamed = deepcopy(config)
    renamed["rooms"][0]["name"] = "New name"
    assert source_signature(renamed, "°C") == signature
    renamed["rooms"][0]["air_sensor"] = "sensor.new"
    await restored.load(source_signature(renamed, "°C"))
    assert restored.observations == []
    await restored.save()
    [era] = [f for f in restored.segments.directory.glob("obs-*")]
    assert era.name.startswith(restored._series("obs", signature))
    assert restored.segments.read(restored._series("obs", signature), validate_point) == (
        store.observations,
        0,
    )
    assert restored.adjustments == store.adjustments


async def test_unsupported_storage_is_preserved(hass, config):
    store = HistoryStore(hass, "test")
    with (
        patch.object(store.backend, "async_load", AsyncMock(return_value={"schema": 999})),
        patch.object(store.backend, "async_save", AsyncMock()) as save,
        patch.object(store.segments, "append") as append,
    ):
        await store.load(source_signature(config, "°C"))
        store.append(snapshot({}, BASE, config, "°C"))
        await store.save()
    assert store.status == "storage_read_only"
    save.assert_not_called()
    append.assert_not_called()


async def test_save_retry_and_mutation_during_save(hass, config):
    store = HistoryStore(hass, "test")
    await store.load(source_signature(config, "°C"))
    store.append({**snapshot({}, BASE, config, "°C"), "time": BASE.timestamp() - 60})
    with patch.object(store.segments, "append", side_effect=OSError("disk full")):
        await store.save()
    assert store.status == "save_failed"
    saved = []
    write = store.segments.append

    def saving(series, records):
        write(series, records)
        saved.append(len(records))
        store.append(snapshot({}, BASE, config, "°C"))

    with patch.object(store.segments, "append", saving):
        await store.save()
    assert set(saved) == {1} and store.status == "ready"
    assert len(store.observations) == 2 and store.pending[store._series("obs")]
    await store.save()
    restored = HistoryStore(hass, "test")
    await restored.load(source_signature(config, "°C"))
    assert restored.observations == store.observations


async def test_enabled_analytics_report_journal_coverage_and_unload(hass, config, sources):
    config["analytics_enabled"] = True
    entry = await setup(hass, config)
    history = entry.runtime_data.analytics
    await history.task
    assert history.backfill_status == "recorder_unavailable"
    assert history.data["analysis"]["zone_stats"]["study"]["coverage"] < 80
    assert history.report()["analysis"]["zone_stats"]["study"]["within_band"] is None
    await hass.services.async_call(
        DOMAIN,
        "record_adjustment",
        {"note": "Checked radiator", "kind": "lockshield", "room_id": "study"},
        blocking=True,
    )
    report = await hass.services.async_call(
        DOMAIN, "get_report", {}, blocking=True, return_response=True
    )
    assert report["adjustments"][0]["note"] == "Checked radiator"
    assert report["rooms"] == [{"id": "study", "name": "Study"}]
    assert report["analysis"]["window_end"] == report["comparison"]["current_end"]
    assert "Checked radiator" not in str(hass.states.async_all())
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(DOMAIN, "record_adjustment", {"note": "   "}, blocking=True)
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert history.closed
    assert history.store.observations[-1]["zones"] == {}
    count = len(history.store.observations)
    hass.states.async_set("sensor.flow", 99)
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=20))
    await hass.async_block_till_done()
    assert len(history.store.observations) == count
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN, "get_report", {}, blocking=True, return_response=True
        )


async def test_capture_reads_the_goal_from_the_deficit_sensor_without_a_new_era(
    hass, config, sources
):
    config["analytics_enabled"] = True
    entry = await setup(hass, config)
    history = entry.runtime_data.analytics
    await history.task
    deficit = entity_id(hass, entry, "room:study:deficit")
    assert deficit in history.sources
    goal = {"air_goal": 20.4, "schedule_setpoint": 20.0, "preheating": False}
    hass.states.async_set(deficit, 2.4, goal)
    await hass.async_block_till_done()
    zone = history.store.observations[-1]["zones"]["study"]
    assert (zone["goal"], zone["schedule"], zone["preheat"]) == (20.4, 20.0, False)
    # The era is named by the configuration alone, so taking the goal in did not start one.
    assert history.store.signature == source_signature(history.config, "°C")
    assert "air_goal_sensor" not in str(history.store.signature)


async def test_a_renamed_goal_sensor_is_still_followed(hass, config, sources):
    from homeassistant.helpers import entity_registry as er

    config["analytics_enabled"] = True
    entry = await setup(hass, config)
    history = entry.runtime_data.analytics
    await history.task
    old = entity_id(hass, entry, "room:study:deficit")
    er.async_get(hass).async_update_entity(old, new_entity_id="sensor.study_short")
    await hass.async_block_till_done()
    assert "sensor.study_short" in history.sources and old not in history.sources
    goal = {"air_goal": 20.4, "schedule_setpoint": 20.0, "preheating": False}
    hass.states.async_set("sensor.study_short", 2.4, goal)
    await hass.async_block_till_done()
    assert history.store.observations[-1]["zones"]["study"]["goal"] == 20.4
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert history.unwatch is None


async def test_note_text_in_the_report_is_for_administrators(
    hass, config, sources, hass_read_only_user, hass_admin_user
):
    from homeassistant.core import Context

    config["analytics_enabled"] = True
    entry = await setup(hass, config)
    await entry.runtime_data.analytics.task
    note = {"note": "Checked radiator", "kind": "lockshield"}
    await hass.services.async_call(DOMAIN, "record_adjustment", note, blocking=True)
    seen = []
    for user in (hass_read_only_user, hass_admin_user, None):
        report = await hass.services.async_call(
            DOMAIN,
            "get_report",
            {},
            blocking=True,
            return_response=True,
            context=Context(user_id=user.id) if user else Context(),
        )
        assert report["adjustments"][0]["kind"] == "lockshield"
        seen.append(report["adjustments"][0].get("note"))
    assert seen == [None, "Checked radiator", "Checked radiator"]


async def test_the_retired_room_sensors_leave_the_registry_and_nothing_else_does(
    hass, config, sources
):
    from homeassistant.helpers import entity_registry as er

    from custom_components.home_heating_optimisation.analytics.sensor import RETIRED_ROOM_KEYS

    config["analytics_enabled"] = True
    entry = await setup(hass, config)
    registry = er.async_get(hass)
    kept = {e.unique_id for e in er.async_entries_for_config_entry(registry, entry.entry_id)}
    assert f"{entry.entry_id}:system:analytics_status" in kept
    assert not any(":analytics_" in u and ":room:" in u for u in kept)
    for key in (*RETIRED_ROOM_KEYS, "someone_elses"):
        unique_id = f"{entry.entry_id}:room:study:analytics_{key}"
        registry.async_get_or_create("sensor", DOMAIN, unique_id, config_entry=entry)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    left = {e.unique_id for e in er.async_entries_for_config_entry(registry, entry.entry_id)}
    assert left == kept | {f"{entry.entry_id}:room:study:analytics_someone_elses"}


async def test_backfill_does_not_block_observer_and_is_cancelled_on_unload(hass, config, sources):
    config["analytics_enabled"] = True
    waiting = asyncio.Event()

    async def backfill(*args):
        await waiting.wait()

    with patch(
        "custom_components.home_heating_optimisation.analytics.coordinator.async_backfill", backfill
    ):
        entry = await setup(hass, config)
        history = entry.runtime_data.analytics
        assert not history.task.done()
        assert hass.states.get(entity_id(hass, entry, "room:study:air")).state == "18.0"
        assert await hass.config_entries.async_unload(entry.entry_id)
    assert history.task.cancelled()


async def test_backfill_failure_keeps_observations_and_never_calls_devices(hass, config, sources):
    config["analytics_enabled"] = True
    with (
        patch(
            "custom_components.home_heating_optimisation.analytics.coordinator.async_backfill",
            AsyncMock(side_effect=RuntimeError("Recorder failed")),
        ),
        patch("homeassistant.core.ServiceRegistry.async_call") as calls,
    ):
        entry = await setup(hass, config)
        history = entry.runtime_data.analytics
        await history.task
        assert history.backfill_status == "failed"
        assert history.store.observations
        calls.assert_not_called()


def test_chunked_replay_carries_real_timestamps_across_boundary(config):
    carry = {}
    history = {
        "climate.study": [
            state("climate.study", "auto", minute=1430, current_temperature=18, temperature=20)
        ]
    }
    split = BASE + timedelta(days=1)
    reconstruct(history, BASE, split, config, "°C", carry)
    points, _ = reconstruct({}, split, split + timedelta(hours=1), config, "°C", carry)
    assert points[0]["zones"]["study"]["temperature"] == 18
    assert points[-1]["zones"]["study"]["temperature"] is None
    assert points[-1]["zones"]["study"]["target"] == 20


@pytest.mark.parametrize(
    "key,value",
    [
        ("time", float("nan")),
        ("zones", {"study": {"temperature": "broken"}}),
        ("context_valid_until", {"supply": "broken"}),
    ],
)
async def test_corrupt_payload_preserved(hass, config, key, value):
    store = HistoryStore(hass, "test")
    point = snapshot({}, BASE, config, "°C")
    point[key] = value
    data = {"schema": 1, "observations": [point], "adjustments": []}
    with (
        patch.object(store.backend, "async_load", AsyncMock(return_value=data)),
        patch.object(store.backend, "async_save", AsyncMock()) as save,
        patch.object(store.segments, "append") as append,
    ):
        await store.load(source_signature(config, "°C"))
        await store.save()
    assert store.status == "storage_read_only"
    save.assert_not_called()
    append.assert_not_called()


def test_retention_keeps_one_boundary_point_and_reports_count_cap(hass, config):
    store = HistoryStore(hass, "test")
    store.observations = [{"time": day * 86400} for day in range(20)]
    store.prune(20 * 86400)
    assert store.observations[0]["time"] == 4 * 86400
    with patch("custom_components.home_heating_optimisation.analytics.store.MAX_POINTS", 2):
        store.limit()
    assert len(store.observations) == 2
    assert store.truncated


async def test_options_enable_history_with_context_and_keep_observation_id(hass, config, sources):
    entry = await setup(hass, config)
    old_id = entity_id(hass, entry, "room:study:air")
    flow = await hass.config_entries.options.async_init(entry.entry_id)
    flow = await hass.config_entries.options.async_configure(
        flow["flow_id"], {"next_step_id": "mapping"}
    )
    flow = await hass.config_entries.options.async_configure(
        flow["flow_id"], {"zones": ["climate.study"]}
    )
    flow = await hass.config_entries.options.async_configure(
        flow["flow_id"], {"name": "Study", "decision_sensor": "sensor.ot"}
    )
    flow = await hass.config_entries.options.async_configure(
        flow["flow_id"],
        {
            "analytics_enabled": True,
            "analysis_window_days": 3,
            "boiler_decision_sensor": "sensor.boiler",
        },
    )
    assert flow["type"] == "create_entry"
    await hass.async_block_till_done()
    await entry.runtime_data.analytics.task
    assert entry.runtime_data.analytics.data["analysis"]["analysis_window_days"] == 3
    assert "sensor.ot" in entry.runtime_data.analytics.sources
    assert "sensor.boiler" in entry.runtime_data.analytics.sources
    assert entity_id(hass, entry, "room:study:air") == old_id
    report = entry.runtime_data.analytics.report()
    stats = report["analysis"]["zone_stats"]["study"]
    assert stats["within_band"] is None
    assert "within_band" in stats["suppressed_metrics"]


# -- daily files --------------------------------------------------------------------------


def points(config, minutes):
    return [
        {**snapshot({}, BASE + timedelta(minutes=m), config, "°C"), "intent": {"boiler": None}}
        for m in minutes
    ]


def single_file(hass_storage, store, observations, signature, **extra):
    """The history as 0.40 and before left it."""
    data = {
        "schema": 2,
        "signature": signature,
        "observations": observations,
        "decision_context": [],
        "adjustments": [{"time": 1.0, "note": "Valve checked"}],
        "previous_era": None,
        "imported_eras": [],
        "truncated": False,
        **extra,
    }
    key = store.backend.key
    hass_storage[key] = {"version": 1, "key": key, "data": pack_history(data)}
    return deepcopy(hass_storage[key])


async def test_the_old_history_is_taken_in_once_and_left_as_it_was(
    hass, config, hass_storage, monkeypatch
):
    signature, other = source_signature(config, "°C"), source_signature(config, "°F")
    store = HistoryStore(hass, "test")
    old, _ = split_context(points(config, range(0, 60, 5)))
    earlier, _ = split_context(points(config, range(-60, 0, 5)))
    before = single_file(
        hass_storage,
        store,
        old,
        signature,
        previous_era={"signature": other, "observations": earlier},
        imported_eras=[{"signature": {"checksum": "abc"}, "observations": earlier}],
    )
    await store.load(signature)
    assert store.status == "ready" and store.observations == old
    await store.save()
    assert hass_storage[store.backend.key] == before
    again = HistoryStore(hass, "test")
    with patch.object(again.backend, "async_load") as load:
        await again.load(signature)
    load.assert_not_called()  # unchanged since, so not read again
    assert again.observations == old and again.adjustments == store.adjustments
    assert again.imported_eras == store.imported_eras and not any(again.pending.values())
    assert again.segments.read(again._series("obs", other), validate_point) == (earlier, 0)
    # Back on 0.40 for a while: what it recorded is taken in too.
    longer, _ = split_context(points(config, range(0, 90, 5)))
    single_file(hass_storage, store, longer, signature)
    module = "custom_components.home_heating_optimisation.analytics.store"
    monkeypatch.setattr(f"{module}.file_stamp", lambda path: [1, 2])
    back = HistoryStore(hass, "test")
    await back.load(signature)
    assert back.observations == longer and back.adjustments == store.adjustments
    assert len(back.pending[back._series("obs")]) == len(longer) - len(old)


async def test_a_save_adds_only_new_observations(hass, config):
    store = HistoryStore(hass, "test")
    await store.load(source_signature(config, "°C"))
    for point in points(config, range(0, 600, 5)):
        store.append(point)
    await store.save()
    file = store.segments.directory / f"{store._series('obs')}-{BASE.date()}.log"
    size = file.stat().st_size
    with patch.object(store.index_store, "async_save") as index:
        store.append(points(config, [601])[0])
        await store.save()
    index.assert_not_called()
    assert 0 < file.stat().st_size - size < 1000


async def test_a_damaged_day_costs_only_the_damaged_part(hass, config):
    signature = source_signature(config, "°C")
    store = HistoryStore(hass, "test")
    await store.load(signature)
    for m in (0, 5, 10):
        store.append(points(config, [m])[0])
        await store.save()
    [file] = store.segments.directory.glob("obs-*")
    lines = [line for line in file.read_bytes().split(b"\n") if line]
    file.write_bytes(b"\n".join([lines[0], lines[1][:30], lines[2]]))
    again = HistoryStore(hass, "test")
    await again.load(signature)
    assert again.status == "ready"
    assert [p["time"] - BASE.timestamp() for p in again.observations] == [0, 600]


async def test_days_past_retention_and_older_eras_are_deleted(hass, config):
    store = HistoryStore(hass, "test")
    await store.load({"era": 1})
    for day in (0, 1, 20):
        store.append(points(config, [day * 1440])[0])
    store.prune((BASE + timedelta(days=20)).timestamp())
    await store.save()
    # The last point before the fifteen days is kept with them, as their starting state.
    days = sorted(f.stem[-10:] for f in store.segments.directory.glob("obs-*"))
    assert days == ["2026-09-13", "2026-10-02"]
    for era in (2, 3):
        store = HistoryStore(hass, "test")
        await store.load({"era": era})
        assert store.observations == []
        store.append(points(config, [era])[0])
        await store.save()
    names = {f.name[: -len("-0000-00-00.log")] for f in store.segments.directory.iterdir()}
    assert names == {store._series("obs"), store._series("ctx"), store._series("obs", {"era": 2})}
