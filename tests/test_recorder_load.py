"""What the Recorder is spared, and what it must keep for the analytics backfill."""

from datetime import timedelta

import pytest
from homeassistant.core import callback
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_recorder_block_till_done,
)

from custom_components.home_heating_optimisation.analytics.backfill import async_backfill
from custom_components.home_heating_optimisation.analytics.observations import INTENT_ATTRIBUTES
from tests.control.test_runtime import controlled as controlled
from tests.control.test_runtime import start
from tests.test_integration import entity_id


@pytest.fixture
def mock_recorder_before_hass(request):
    if "recorder_mock" in request.fixturenames:
        request.getfixturevalue("recorder_db_url")
    yield


def unrecorded(state):
    return state.state_info["unrecorded_attributes"]


async def test_volatile_attributes_stay_live_but_are_not_recorded(hass, controlled, sources):
    _, c, _ = await start(hass, controlled)
    await c.refresh()
    room = hass.states.get(c.entities[("study", "state")])
    mode = hass.states.get(c.entities[("boiler", "mode")])
    flow = hass.states.get(c.entities[("boiler", "flow_setpoint")])
    for state in (room, mode, flow):
        assert state.attributes["last_run"]
        assert "last_run" in unrecorded(state)
    assert "circulation" in mode.attributes and "circulation" in unrecorded(mode)
    # The history look-ups: readings, targets and reasons.
    for key in ("reason", "air_temp", "air_setpoint", "zone_temp", "overdrive_k", "write_status"):
        assert key in room.attributes and key not in unrecorded(room)
    for key in ("reason", "curve", "demand_filtered", "warmup_boost", "disabled_features"):
        assert key in mode.attributes and key not in unrecorded(mode)
    # The flow setpoint sensor records only what the analytics history reads back from it.
    assert set(flow.attributes) & set(INTENT_ATTRIBUTES)
    for state in (room, flow):
        assert not unrecorded(state) & set(INTENT_ATTRIBUTES)
    assert "curve" in flow.attributes and "curve" in unrecorded(flow)


@pytest.mark.freeze_time("2026-09-15T21:05:00+00:00")
async def test_backfill_reads_the_same_decision_as_live_collection(
    hass, recorder_mock, controlled, sources, freezer
):
    entry, c, _ = await start(hass, controlled)
    await c.refresh()
    await hass.async_block_till_done()
    await async_recorder_block_till_done(hass)
    freezer.tick(timedelta(minutes=10))
    end = dt_util.utcnow()
    config = entry.runtime_data.config
    points, _, status = await async_backfill(hass, config, end - timedelta(minutes=11), end)
    assert status == "complete"
    intents = [p["intent"] for p in points if p.get("intent")]
    intent = next(i for i in reversed(intents) if i["boiler"])
    for reading, sensor in (
        (intent["boiler"], hass.states.get(c.entities[("boiler", "flow_setpoint")])),
        (
            intent["rooms"]["study"]["decision_sensor"],
            hass.states.get(c.entities[("study", "state")]),
        ),
    ):
        live = {k: v for k in INTENT_ATTRIBUTES if (v := sensor.attributes.get(k)) is not None}
        assert reading["state"] == sensor.state
        assert reading["attributes"] == live and "reason" in live


async def test_an_unchanged_reading_is_published_every_five_minutes(
    hass, controlled, sources, freezer
):
    entry, _, _ = await start(hass, controlled)
    sensor = entity_id(hass, entry, "system:outdoor_temperature")
    seen = []
    hass.bus.async_listen(
        "state_changed",
        callback(lambda e: seen.append(e) if e.data["entity_id"] == sensor else None),
    )

    async def report(value):
        freezer.tick(timedelta(seconds=30))
        hass.states.async_set("sensor.outdoor", value, {"unit_of_measurement": "°C"})
        async_fire_time_changed(hass, dt_util.utcnow())
        await hass.async_block_till_done()

    for _ in range(40):
        await report(5)
    assert 3 <= len(seen) <= 5  # twenty minutes; it was one for every report
    seen.clear()
    await report(5.5)
    assert len(seen) == 1 and hass.states.get(sensor).state == "5.5"
    freezer.tick(timedelta(hours=3))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    assert hass.states.get(sensor).attributes["quality"] == "stale"
    assert hass.states.get(sensor).state == "unknown"
