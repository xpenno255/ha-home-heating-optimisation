"""Control diagnostics and independent modes, owned by the consolidated entry."""

from dataclasses import asdict, fields
from datetime import datetime

from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.components.select import SelectEntity
from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from ..analytics.observations import INTENT_ATTRIBUTES
from ..const import DOMAIN, NAME, VERSION
from .boiler.coordinator import BFCCoordinatorData
from .boiler.core.efficiency import (
    GROSS_CONVERSION_FACTOR,
    MODEL_VERSION,
    RETURN_MAX_C,
    RETURN_MIN_C,
    STARTUP_MINUTES,
)
from .runtime import BOILER_SENSORS, ROOM_SENSORS

# The decision sensors carry the whole decision as live attributes. The Recorder keeps the
# readings, targets and reasons people look back at, but not what changes on every cycle
# without saying anything (each such change stores the whole set again), nor what has its
# own sensor or journal event.
ROOM_UNRECORDED = frozenset(
    {
        "last_run",
        "air_heard_at",
        "air_reported_at",
        "air_evidence_at",
        "readback_hint",
        "schedule_next_retry_at",
        "geometry_warnings",
        "glazed_area_m2",
        "total_area_m2",
    }
)
BOILER_UNRECORDED = frozenset(
    {
        "last_run",
        "circulation",
        "cycling",
        "efficiency_rolling",
        "estimated_efficiency_24h",
        "estimated_efficiency_7d",
        "estimated_efficiency_adjusted_24h",
        "estimated_efficiency_adjusted_7d",
        "burner_starts_24h",
        "mean_burn_minutes_24h",
    }
)
# The boiler mode sensor already records the decision; its flow setpoint twin only needs
# what the analytics history reads back (see analytics.observations.intent).
FLOW_SETPOINT_UNRECORDED = frozenset(
    {f.name for f in fields(BFCCoordinatorData)} | {"activation_block"}
) - set(INTENT_ATTRIBUTES)


def _state_attributes(data):
    """Make command timing available to Recorder as stable, scalar provenance."""
    attrs = asdict(data)
    for key, value in attrs.items():
        if isinstance(value, datetime):
            attrs[key] = value.isoformat()
    return attrs


class ControlEntity(CoordinatorEntity):
    _attr_has_entity_name = True

    def __init__(self, controls, scope, key):
        c = controls.boiler if scope == "boiler" else controls.rooms[scope]
        super().__init__(c)
        self.controls, self.scope, self.key = controls, scope, key
        self._attr_unique_id = f"{controls.entry.entry_id}:control:{scope}:{key}"
        room = "Boiler" if scope == "boiler" else c.room_name
        self._attr_name = f"{room} control {key.replace('_', ' ')}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, controls.entry.entry_id)},
            name=NAME,
            sw_version=VERSION,
            manufacturer=NAME,
            model="Heating control and analytics",
        )


class ControlSensor(ControlEntity, SensorEntity):
    def __init__(self, controls, scope, key, unit):
        super().__init__(controls, scope, key)
        self.entity_id = controls.registry_id(scope, key)
        self._attr_native_unit_of_measurement = unit
        if unit == "°C":
            self._attr_device_class = SensorDeviceClass.TEMPERATURE

    @property
    def native_value(self):
        return getattr(self.coordinator.data, self.key, None) if self.coordinator.data else None

    @property
    def extra_state_attributes(self):
        data = self.coordinator.data
        if not data:
            return {}
        if self.key in ("state", "mode", "flow_setpoint"):
            attrs = _state_attributes(data)
            attrs["activation_block"] = self.controls.guard_reason(self.scope)
            if self.scope != "boiler":
                attrs["write_status"] = self.coordinator.write_status
            elif self.key == "mode":
                attrs["circulation"] = self.controls.cycle_watch.report()
            return attrs
        if self.key == "air_temp":
            return {
                "source_entity": data.air_temp_source,
                "meaning": "room air selected for comfort control",
            }
        if self.key == "target_ot":
            return {
                "schedule_setpoint": data.schedule_setpoint,
                "schedule_source": data.schedule_source,
                "occupancy_offset": data.occupancy_offset,
            }
        return {}


class RoomStateSensor(ControlSensor):
    _unrecorded_attributes = ROOM_UNRECORDED


class BoilerModeSensor(ControlSensor):
    _unrecorded_attributes = BOILER_UNRECORDED


class BoilerFlowSetpointSensor(ControlSensor):
    _unrecorded_attributes = FLOW_SETPOINT_UNRECORDED


# Home Assistant reads the unrecorded attributes from the class, not from the entity.
CONTROL_SENSORS = {
    "state": RoomStateSensor,
    "mode": BoilerModeSensor,
    "flow_setpoint": BoilerFlowSetpointSensor,
}


class BoilerEfficiencySensor(ControlSensor):
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_suggested_display_precision = 0

    def __init__(self, controls):
        super().__init__(controls, "boiler", "estimated_running_efficiency", "%")
        self._attr_name = "Estimated boiler efficiency"

    @property
    def extra_state_attributes(self):
        data = self.coordinator.data
        if not data:
            return {}
        return {
            "status": data.efficiency_status,
            "profile": data.efficiency_profile,
            "model_version": MODEL_VERSION,
            "method": "manufacturer_full_load_reference_not_load_adjusted",
            "energy_basis": "gross",
            "net_to_gross_factor": GROSS_CONVERSION_FACTOR,
            "return_temperature": data.efficiency_return_temperature,
            "minimum_return_temperature": RETURN_MIN_C,
            "maximum_return_temperature": RETURN_MAX_C,
            "startup_exclusion_minutes": STARTUP_MINUTES,
            "last_burn_efficiency": data.last_burn_efficiency,
            "last_burn_ended_at": data.last_burn_ended_at.isoformat()
            if data.last_burn_ended_at
            else None,
        }


class BoilerRollingEfficiencySensor(ControlSensor):
    """Heat-weighted mean of the realtime estimate over a rolling window."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_suggested_display_precision = 1

    def __init__(self, controls, window, title):
        super().__init__(controls, "boiler", f"estimated_efficiency_{window}", "%")
        self.window = window
        self._attr_name = f"Estimated boiler efficiency ({title})"

    @property
    def extra_state_attributes(self):
        data = self.coordinator.data
        rolling = (data.efficiency_rolling or {}).get(self.window) if data else None
        if not rolling:
            return {}
        return {
            "heating_efficiency": rolling["heating_percent"],
            "dhw_efficiency": rolling["dhw_percent"],
            "firing_minutes": rolling["firing_minutes"],
            "weighting": "burner modulation x time, a stand-in for gas burnt",
            "coverage": "estimate from return temperature; manufacturer full-load reference, "
            "not metered",
        }


class BoilerCyclingSensor(ControlSensor):
    """Burner cycling and the cycling-adjusted estimate; attributes are per window."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_suggested_display_precision = 1

    def __init__(self, controls, key, unit, title, window="24h"):
        super().__init__(controls, "boiler", key, unit)
        self.window = window
        self._attr_name = title

    @property
    def extra_state_attributes(self):
        data = self.coordinator.data
        cycling = (data.cycling or {}) if data else {}
        figures = cycling.get(self.window)
        if not figures:
            return {}
        if self.key.startswith("estimated_efficiency_adjusted"):
            return {
                "firing_efficiency": figures["firing_efficiency"],
                "fuel_fire_kwh": figures["fuel_fire_kwh"],
                "start_loss_kwh_assumed": figures["start_loss_kwh_assumed"],
                "starts": figures["starts"],
                "method": "firing estimate reduced by an assumed per-start loss; not metered",
            }
        if self.key != "burner_starts_24h":
            return {}
        week = cycling.get("7d") or {}
        return {
            **figures,
            "starts_7d": week.get("starts"),
            "starts_7d_per_day": week.get("starts_per_day"),
            "mean_burn_minutes_7d": week.get("mean_burn_minutes"),
            "median_burn_minutes_7d": week.get("median_burn_minutes"),
            "short_burn_share_7d": week.get("short_burn_share"),
            "short_burn": "share of firing time in burns under 5 minutes",
        }


class GentleSensor(SensorEntity):
    """What gentle heating is doing, or in shadow would be doing. Only there once set up."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_name = "Gentle heating"
    _attr_icon = "mdi:radiator"
    _unrecorded_attributes = frozenset({"rooms", "observed"})

    def __init__(self, controls):
        self.controls = controls
        self.entity_id = f"sensor.{DOMAIN}_gentle_heating"
        self._attr_unique_id = f"{controls.entry.entry_id}:control:gentle"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, controls.entry.entry_id)},
            name=NAME,
            sw_version=VERSION,
            manufacturer=NAME,
            model="Heating control and analytics",
        )

    async def async_added_to_hass(self):
        self.async_on_remove(self.controls.gentle.add_listener(self.async_write_ha_state))

    @property
    def native_value(self):
        return self.controls.gentle.status

    @property
    def extra_state_attributes(self):
        return {k: v for k, v in self.controls.gentle_report().items() if k != "status"}


class ControlDHW(ControlEntity, BinarySensorEntity):
    def __init__(self, controls):
        super().__init__(controls, "boiler", "dhw")
        self.entity_id = controls.registry_id("boiler", "dhw", "binary_sensor")

    @property
    def is_on(self):
        return self.coordinator.data.dhw_active if self.coordinator.data else None

    @property
    def extra_state_attributes(self):
        return {"source": self.coordinator.data.dhw_source} if self.coordinator.data else {}


class ControlMode(ControlEntity, SelectEntity):
    def __init__(self, controls, scope):
        super().__init__(controls, scope, "mode_selection")
        self._attr_options = (
            ["shadow", "auto", "hold"] if scope == "boiler" else ["shadow", "active"]
        )

    @property
    def current_option(self):
        return self.coordinator.override if self.scope == "boiler" else self.coordinator.mode

    async def async_select_option(self, option):
        await self.controls.set_mode(self.scope, option)
        self.async_write_ha_state()


class GentleMode(SelectEntity):
    """Whether gentle heating runs the house, or only shows what it would do."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_name = "Gentle heating mode"
    _attr_icon = "mdi:radiator"
    _attr_options = ["shadow", "active"]

    def __init__(self, controls):
        self.controls = controls
        self.entity_id = f"select.{DOMAIN}_gentle_heating_mode"
        self._attr_unique_id = f"{controls.entry.entry_id}:control:gentle:mode"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, controls.entry.entry_id)},
            name=NAME,
            sw_version=VERSION,
            manufacturer=NAME,
            model="Heating control and analytics",
        )

    async def async_added_to_hass(self):
        self.async_on_remove(self.controls.gentle.add_listener(self.async_write_ha_state))

    @property
    def current_option(self):
        return self.controls.gentle.mode

    async def async_select_option(self, option):
        await self.controls.set_gentle_mode(option)
        self.async_write_ha_state()


def sensors(controls):
    if not controls.boiler:
        return []
    from .overview import RoomsOverviewSensor

    return (
        [
            RoomsOverviewSensor(controls),
            *([GentleSensor(controls)] if controls.gentle.cfg["mode"] != "off" else []),
            BoilerEfficiencySensor(controls),
            BoilerRollingEfficiencySensor(controls, "24h", "24 hours"),
            BoilerRollingEfficiencySensor(controls, "7d", "7 days"),
            BoilerCyclingSensor(controls, "burner_starts_24h", None, "Burner starts (24 hours)"),
            BoilerCyclingSensor(
                controls, "mean_burn_minutes_24h", "min", "Mean burn length (24 hours)"
            ),
            BoilerCyclingSensor(
                controls,
                "estimated_efficiency_adjusted_24h",
                "%",
                "Cycling-adjusted boiler efficiency (24 hours)",
            ),
            BoilerCyclingSensor(
                controls,
                "estimated_efficiency_adjusted_7d",
                "%",
                "Cycling-adjusted boiler efficiency (7 days)",
                "7d",
            ),
        ]
        + [
            CONTROL_SENSORS.get(key, ControlSensor)(controls, "boiler", key, unit)
            for key, unit in BOILER_SENSORS.items()
        ]
        + [
            CONTROL_SENSORS.get(key, ControlSensor)(controls, rid, key, unit)
            for rid in controls.rooms
            for key, unit in ROOM_SENSORS.items()
        ]
    )
