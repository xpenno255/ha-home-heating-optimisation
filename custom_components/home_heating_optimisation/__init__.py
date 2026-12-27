"""Consolidated comfort and boiler control, and observations."""

import logging
from copy import deepcopy

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import entity_registry as er

from .analytics.coordinator import AnalyticsCoordinator
from .card import async_register_card
from .const import DOMAIN, effective_config
from .control.gentle_policy import SECTION as GENTLE
from .control.gentle_policy import only_live_changed
from .control.runtime import Controls
from .control.sensor_watch import SensorWatch
from .coordinator import HeatingCoordinator
from .dhw.coordinator import DhwSchedule
from .dhw.cutoff import DhwCutoff
from .energy.coordinator import EnergyEvidence
from .energy.meter import meter_specs
from .gateway.monitor import GatewayMonitor
from .journal.coordinator import Journal
from .observations import watched_entities
from .optimum.coordinator import Optimum
from .retired_trials import async_restore as async_restore_trials
from .scorecard.coordinator import Scorecard
from .services import async_register_services
from .source_identity import async_register_source_identity

LOGGER = logging.getLogger(__name__)
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)
PLATFORMS = [
    Platform.SENSOR,
    Platform.BINARY_SENSOR,
    Platform.SELECT,
    Platform.NUMBER,
    Platform.SWITCH,
    Platform.DATETIME,
    Platform.BUTTON,
]
# Sensors of the trials (last in v0.40.1) and of the advisor (last in v0.41.0).
RETIRED_SYSTEM_KEYS = ("trials", "advisor", "advisor_latest_report", "recommendations")
type HeatingEntry = ConfigEntry[HeatingCoordinator]


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    async_register_services(hass)
    async_register_source_identity(hass)
    await async_register_card(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: HeatingEntry) -> bool:
    coordinator = HeatingCoordinator(hass, entry)
    entry.runtime_data = coordinator
    coordinator.controls = Controls(hass, entry, coordinator)
    coordinator.controls.wire_config()
    entry.async_on_unload(coordinator.controls.stop)
    coordinator.journal = Journal(hass, entry, coordinator)
    try:
        await coordinator.journal.initialise()
    except Exception:  # noqa: BLE001
        # The journal is optional evidence; a storage fault must not block heating control.
        coordinator.journal.store.status = "storage_read_only"
        LOGGER.exception("Heating journal unavailable; control continues without it")
    entry.async_on_unload(coordinator.journal.stop)
    coordinator.sources = watched_entities(coordinator.config)
    await coordinator.telemetry.start()
    entry.async_on_unload(coordinator.telemetry.stop)
    await coordinator.controls.initialise()
    # Trials are gone; one that an earlier release left running gives its value back here.
    await async_restore_trials(hass, entry, coordinator)
    # Always loaded, even when disabled, so a persisted DHW elevation is still restored.
    coordinator.dhw = DhwSchedule(hass, entry, coordinator)
    await coordinator.dhw.initialise()
    entry.async_on_unload(coordinator.dhw.close)
    coordinator.dhw_cutoff = DhwCutoff(hass, entry, coordinator)
    entry.async_on_unload(coordinator.dhw_cutoff.close)
    await coordinator.async_config_entry_first_refresh()
    await coordinator.load_house()
    if coordinator.config.get("analytics_enabled", False):
        coordinator.analytics = AnalyticsCoordinator(
            hass, entry, coordinator.config, coordinator.telemetry.get
        )
        await coordinator.analytics.initialise()
    coordinator.optimum = Optimum(hass, entry, coordinator)
    entry.async_on_unload(coordinator.optimum.close)
    await coordinator.optimum.initialise()
    coordinator.gateways = GatewayMonitor(hass, entry, coordinator)
    entry.async_on_unload(coordinator.gateways.stop)
    coordinator.sensor_watch = SensorWatch(hass, entry, coordinator)
    entry.async_on_unload(coordinator.sensor_watch.stop)
    if meter_specs(coordinator.config):
        try:
            coordinator.energy = EnergyEvidence(hass, entry, coordinator)
            await coordinator.energy.initialise()
        except Exception:
            # Metered energy is optional evidence; its failure never blocks heating.
            LOGGER.exception("Energy evidence could not start; continuing without it")
            coordinator.energy = None
    try:
        coordinator.scorecard = Scorecard(hass, entry, coordinator)
        await coordinator.scorecard.initialise()
        entry.async_on_unload(coordinator.scorecard.stop)
    except Exception:
        # The scorecard is optional evidence; its failure never blocks heating.
        LOGGER.exception("Daily scorecard could not start; continuing without it")
        coordinator.scorecard = None
    # Remove only our entities for explicitly removed rooms, retaining all others' IDs.
    registry = er.async_get(hass)
    valid_rooms = {room["id"] for room in coordinator.config["rooms"]}
    prefix = f"{entry.entry_id}:room:"
    energy_prefix = f"{entry.entry_id}:system:energy_"
    retired = {f"{entry.entry_id}:system:{key}" for key in RETIRED_SYSTEM_KEYS}
    energy_keys = set()
    if coordinator.energy:
        energy_keys = {"energy_status"} | {
            f"energy_{slug}_daily_kwh" for slug in coordinator.energy.slugs
        }
    for entity in er.async_entries_for_config_entry(registry, entry.entry_id):
        if entity.unique_id.startswith(prefix):
            room_id = entity.unique_id[len(prefix) :].split(":", 1)[0]
            if room_id not in valid_rooms:
                registry.async_remove(entity.entity_id)
        elif entity.unique_id in retired:
            registry.async_remove(entity.entity_id)
        elif entity.unique_id.startswith(energy_prefix):
            # Meters are explicit configuration; removed meters leave no orphan entity.
            if entity.unique_id[len(energy_prefix) - len("energy_") :] not in energy_keys:
                registry.async_remove(entity.entity_id)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    coordinator.start(entry)
    coordinator.telemetry.listeners.append(lambda: coordinator.changed(None))
    await coordinator.controls.start()
    coordinator.dhw.start()
    coordinator.dhw_cutoff.start()
    coordinator.optimum.start()
    if coordinator.analytics:
        coordinator.analytics.start()
    coordinator.gateways.start()
    coordinator.sensor_watch.start()
    if coordinator.energy:
        try:
            coordinator.energy.start()
        except Exception:
            LOGGER.exception("Energy evidence collection failed to start")
    if coordinator.scorecard:
        coordinator.scorecard.start()
    entry.async_on_unload(entry.add_update_listener(async_reload))
    return True


async def async_reload(hass: HomeAssistant, entry: HeatingEntry) -> None:
    """Apply changed options: by a reload, unless they are only read as they stand."""
    heating, new = getattr(entry, "runtime_data", None), effective_config(entry)
    if heating is not None and only_live_changed(heating.saved_config, new):
        # A reload in the middle of a hot water run would end a raised cylinder target.
        heating.saved_config, heating.config[GENTLE] = new, deepcopy(new[GENTLE])
        return
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: HeatingEntry) -> bool:
    if entry.runtime_data.dhw:
        await entry.runtime_data.dhw.stop()
    await entry.runtime_data.controls.stop()
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded and entry.runtime_data.analytics:
        await entry.runtime_data.analytics.stop()
    if unloaded and entry.runtime_data.energy:
        await entry.runtime_data.energy.stop()
    return unloaded
