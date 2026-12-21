"""Stable identities and common observation attributes."""

from datetime import timedelta

from homeassistant.core import callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN, NAME, VERSION
from .observations import Reading

# A source that repeats the same value only moves ``source_reported_at``. Publishing every
# one of those would store a Recorder row each time, so an unchanged reading is published
# again at most this often. `quality` still changes at once when a source goes silent.
REPEAT_PUBLISH = timedelta(minutes=5)


class HeatingEntity(CoordinatorEntity):
    _attr_has_entity_name = True
    _published = None

    def __init__(self, coordinator, entry, key, room=None):
        super().__init__(coordinator)
        self.key = key
        self.room_id = room["id"] if room else None
        suffix = f"room:{self.room_id}:{key}" if room else f"system:{key}"
        self._attr_unique_id = f"{entry.entry_id}:{suffix}"
        self._attr_translation_key = key
        self._attr_translation_placeholders = {"room": room["name"]} if room else {}
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name=NAME,
            manufacturer="Home Heating Optimisation",
            model="Heating observations and analytics",
            sw_version=VERSION,
        )

    @property
    def room(self):
        return next(r for r in self.coordinator.data.rooms if r.id == self.room_id)

    @property
    def reading(self):
        if self.room_id:
            return getattr(self.room, self.key) if self.key != "deficit" else None
        return self.coordinator.data.system.get(self.key)

    @callback
    def _handle_coordinator_update(self):
        reading = self.reading
        available, last = self._published or (None, None)
        if (
            isinstance(reading, Reading)
            and isinstance(last, Reading)
            and available == self.available
            and (reading.value, reading.quality, reading.source)
            == (last.value, last.quality, last.source)
            and reading.reported_at is not None
            and last.reported_at is not None
            and reading.reported_at - last.reported_at < REPEAT_PUBLISH
        ):
            return
        self._published = (self.available, reading)
        super()._handle_coordinator_update()

    @property
    def extra_state_attributes(self):
        reading = self.reading
        if reading is not None:
            return {
                "quality": reading.quality,
                "source_entity": reading.source,
                "source_reported_at": reading.reported_at.isoformat()
                if reading.reported_at
                else None,
            }
        if self.key == "deficit":
            # The goal is kept in Recorder with these, which is where the heating history
            # and the warm-up learning read it from.
            return {
                "definition": "how far measured air is below the room's air goal (the zone "
                "setpoint where HHO is not controlling the room), when enabled",
                **(self.room.goal or {}),
                "air_quality": self.room.air.quality,
                "target_quality": self.room.target.quality,
                "room_enabled": self.room.enabled,
            }
        if self.key == "operating_state":
            return {
                k: self.coordinator.data.system[k].quality for k in ("heating_active", "dhw_active")
            }
        return {"definition": "currently valid inputs / configured inputs; not time coverage"}
