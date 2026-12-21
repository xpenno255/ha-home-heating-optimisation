"""MQTT that comes up late must not stop heating control, and is picked up when it does."""

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

from homeassistant.config_entries import ConfigEntryState
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.home_heating_optimisation.control.migration import handover
from tests.control.test_runtime import controlled as controlled
from tests.control.test_runtime import start

SUBSCRIBE = "homeassistant.components.mqtt.async_subscribe"
BOUND = [
    {"entity_id": "sensor.flow", "topic": "boiler", "field": "flow", "kind": "number"},
    {"entity_id": "binary_sensor.heating", "topic": "other", "field": "on", "kind": "binary"},
]


class Broker:
    def __init__(self, fail_after=None):
        self.topics, self.fail_after = {}, fail_after

    async def subscribe(self, _hass, topic, handler):
        if self.fail_after is not None and len(self.topics) >= self.fail_after:
            raise HomeAssistantError("not set up")
        self.topics[topic] = handler
        return lambda: self.topics.pop(topic)


async def later(hass, freezer, seconds=11):
    freezer.tick(timedelta(seconds=seconds))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()


async def test_control_starts_without_mqtt_then_connects(hass, controlled, sources, freezer):
    controlled["mqtt_sources"] = BOUND
    mqtt = MockConfigEntry(domain="mqtt", state=ConfigEntryState.SETUP_RETRY)
    mqtt.add_to_hass(hass)
    broker = Broker()
    with patch(SUBSCRIBE, broker.subscribe):
        entry, c, calls = await start(hass, controlled)
        assert entry.state is ConfigEntryState.LOADED
        telemetry = entry.runtime_data.telemetry
        # Not the entity's own value: nothing live has been heard yet.
        assert hass.states.get("sensor.flow").state == "50"
        assert telemetry.get("sensor.flow").state == "unavailable"
        assert entry.runtime_data.data.system["flow_temperature"].quality == "unavailable"

        # Both controllers work on what they do have.
        await handover(c)
        await c.set_mode("boiler", "auto")
        await c.set_mode("study", "active")
        assert {kind for kind, _ in calls} == {"number", "ramses"}

        await later(hass, freezer)
        assert broker.topics == {}
        mqtt.mock_state(hass, ConfigEntryState.LOADED)
        await later(hass, freezer)
        assert set(broker.topics) == {"boiler", "other"}
        broker.topics["boiler"](
            SimpleNamespace(topic="boiler", payload='{"flow": 47}', retain=False)
        )
        assert telemetry.get("sensor.flow").state == "47.0"

        assert await hass.config_entries.async_unload(entry.entry_id)
        assert broker.topics == {}


async def test_unload_while_still_waiting_stops_the_retries(hass, controlled, sources, freezer):
    controlled["mqtt_sources"] = BOUND
    broker = Broker()
    with patch(SUBSCRIBE, broker.subscribe):
        entry, _, _ = await start(hass, controlled)
        assert await hass.config_entries.async_unload(entry.entry_id)
        mqtt = MockConfigEntry(domain="mqtt", state=ConfigEntryState.LOADED)
        mqtt.add_to_hass(hass)
        await later(hass, freezer)
        assert broker.topics == {}


async def test_a_half_made_subscription_is_undone_and_retried(hass, controlled, sources, freezer):
    controlled["mqtt_sources"] = BOUND
    MockConfigEntry(domain="mqtt", state=ConfigEntryState.LOADED).add_to_hass(hass)
    broker = Broker(fail_after=1)
    with patch(SUBSCRIBE, broker.subscribe):
        entry, _, _ = await start(hass, controlled)
        assert broker.topics == {}
        broker.fail_after = None
        await later(hass, freezer)
        assert set(broker.topics) == {"boiler", "other"}
        assert await hass.config_entries.async_unload(entry.entry_id)
