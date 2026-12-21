"""Stopping Home Assistant ends every part once, without errors in its log."""

from unittest.mock import patch

from homeassistant.const import EVENT_HOMEASSISTANT_FINAL_WRITE, EVENT_HOMEASSISTANT_STOP
from homeassistant.core import CoreState

from custom_components.home_heating_optimisation.stopping import async_listen_stop
from tests.control.test_runtime import controlled as controlled
from tests.control.test_runtime import start
from tests.test_energy import metered


async def test_stopping_and_then_unloading_logs_no_error(hass, controlled, sources, caplog):
    config = metered(controlled)
    config["analytics_enabled"] = True
    with patch(
        "custom_components.home_heating_optimisation.analytics.coordinator.async_backfill",
        return_value=([], False, "complete"),
    ):
        entry, controls, _ = await start(hass, config)
    data = entry.runtime_data
    parts = (data.analytics, data.energy, data.advisor, data.journal)
    assert not any(part.closed for part in parts)
    with patch.object(controls.hub, "async_save", wraps=controls.hub.async_save) as saved:
        hass.set_state(CoreState.stopping)
        hass.bus.async_fire_internal(EVENT_HOMEASSISTANT_STOP)
        await hass.async_block_till_done()
        assert all(part.closed for part in parts)
        assert not saved.called
        hass.bus.async_fire_internal(EVENT_HOMEASSISTANT_FINAL_WRITE)
        await hass.async_block_till_done()
        assert saved.called
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert "Unable to remove unknown job listener" not in caplog.text


async def test_nothing_is_heard_once_unsubscribed(hass):
    heard = []

    async def listener(event):
        heard.append(event)

    unsubscribe = async_listen_stop(hass, listener)
    unsubscribe()
    unsubscribe()
    hass.bus.async_fire_internal(EVENT_HOMEASSISTANT_STOP)
    await hass.async_block_till_done()
    assert heard == []
