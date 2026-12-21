"""What the heating history holds and how two days compare; rooms are in ``get_report``."""

from homeassistant.components.sensor import SensorEntity
from homeassistant.const import EntityCategory
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from ..const import DOMAIN, NAME, VERSION

# Up to 0.40 each room also had these as sensors. ``get_report`` and the advisor still carry
# every figure; only the entities are gone, by exactly these IDs.
RETIRED_ROOM_KEYS = (
    "coverage",
    "demand_coverage",
    "within_band",
    "duty_cycle",
    "deficit_degree_hours",
    "overshoot_degree_hours",
    "heating_rate_avg",
    "time_to_setpoint_avg",
    "setpoint_achievement",
    "completed_recoveries",
    "response_ratio",
)


def create_sensors(coordinator, entry):
    registry = er.async_get(coordinator.hass)
    for room in coordinator.config["rooms"]:
        for key in RETIRED_ROOM_KEYS:
            unique_id = f"{entry.entry_id}:room:{room['id']}:analytics_{key}"
            if entity_id := registry.async_get_entity_id("sensor", DOMAIN, unique_id):
                registry.async_remove(entity_id)
    return [
        AnalyticsSensor(coordinator, entry, key) for key in ("status", "adjustments", "comparison")
    ]


class AnalyticsSensor(CoordinatorEntity, SensorEntity):
    _attr_has_entity_name = True

    def __init__(self, coordinator, entry, key):
        super().__init__(coordinator)
        self.key = key
        self._attr_unique_id = f"{entry.entry_id}:system:analytics_{key}"
        self._attr_translation_key = f"analytics_{key}"
        self._attr_entity_category = EntityCategory.DIAGNOSTIC
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name=NAME,
            manufacturer=NAME,
            model="Heating observations and analytics",
            sw_version=VERSION,
        )

    @property
    def native_value(self):
        if self.key == "adjustments":
            return len(self.coordinator.store.adjustments)
        if self.key == "comparison":
            return self.coordinator.data["comparison"]["summary"]
        return self.coordinator.data["analysis"]["system"]["status"]

    @property
    def extra_state_attributes(self):
        result = self.coordinator.data["analysis"]
        return {
            "window_start": result["window_start"],
            "window_end": result["window_end"],
            "freshness_basis": self.coordinator.config.get(
                "history_state_policy", "recorded_state"
            ),
            **self.coordinator.quality(),
        }
