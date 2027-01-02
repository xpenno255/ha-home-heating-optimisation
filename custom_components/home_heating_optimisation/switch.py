"""Persistent module and room control switches."""

from homeassistant.components.switch import SwitchEntity
from homeassistant.helpers.device_registry import DeviceInfo

from .const import DOMAIN, NAME, VERSION
from .control.entities import ControlEntity

PARALLEL_UPDATES = 0


async def async_setup_entry(hass, entry, async_add_entities):
    if entry.runtime_data.dhw is not None:
        from .dhw.visitor import VisitorModeSwitch

        async_add_entities([VisitorModeSwitch(entry.runtime_data.dhw)])
    c = entry.runtime_data.controls
    if c.boiler:
        async_add_entities([GlobalComfortSwitch(c, "boiler", "comfort_enabled")])
        if c.gentle.cfg["mode"] != "off":
            async_add_entities([GentleDeepCold(c), GentleNights(c)])
        async_add_entities(
            [
                ControlSwitch(c, scope, key)
                for scope in ["boiler", *c.rooms]
                for key in (
                    ["enabled"]
                    if scope == "boiler"
                    else [
                        "enabled",
                        "occupancy_enabled",
                        "at_home_enabled",
                        "sensor_match_enabled",
                        "predictive_maintenance_enabled",
                        "predictive_braking_enabled",
                    ]
                )
            ]
        )


class ControlSwitch(ControlEntity, SwitchEntity):
    @property
    def is_on(self):
        return getattr(self.coordinator, self.key)

    async def change(self, value):
        async with self.controls.lock:
            flags = dict(self.controls.settings.get("flags", {}))
            flags[f"{self.scope}:{self.key}"] = value
            self.controls.settings.set("flags", flags)
            await self.controls.settings.async_save()
            setattr(self.coordinator, self.key, value)
            await self.coordinator.async_refresh()

    async def async_turn_on(self, **kwargs):
        await self.change(True)

    async def async_turn_off(self, **kwargs):
        await self.change(False)


class GlobalComfortSwitch(ControlEntity, SwitchEntity):
    @property
    def is_on(self):
        return self.controls.hub.global_enabled

    async def change(self, value):
        async with self.controls.lock:
            self.controls.settings.set("global_enabled", value)
            await self.controls.settings.async_save()
            self.controls.hub.global_enabled = value
            await self.controls.refresh()
            self.async_write_ha_state()

    async def async_turn_on(self, **kwargs):
        await self.change(True)

    async def async_turn_off(self, **kwargs):
        await self.change(False)


class GentleSwitch(SwitchEntity):
    """A choice within gentle heating that applies at once and is remembered."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    choice: str

    def __init__(self, controls):
        self.controls = controls
        self.entity_id = f"switch.{DOMAIN}_gentle_heating_{self.choice}"
        self._attr_unique_id = f"{controls.entry.entry_id}:control:gentle:{self.choice}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, controls.entry.entry_id)},
            name=NAME,
            sw_version=VERSION,
            manufacturer=NAME,
            model="Heating control and analytics",
        )

    async def async_added_to_hass(self):
        # What was saved may be read only after this is added.
        self.async_on_remove(self.controls.gentle.add_listener(self.async_write_ha_state))

    @property
    def is_on(self):
        return getattr(self.controls.gentle, self.choice)

    async def async_turn_on(self, **kwargs):
        await getattr(self.controls, f"set_gentle_{self.choice}")(True)

    async def async_turn_off(self, **kwargs):
        await getattr(self.controls, f"set_gentle_{self.choice}")(False)


class GentleDeepCold(GentleSwitch):
    """Let gentle heating go over its usual water and power while a main room stays short."""

    _attr_name = "Gentle heating deep cold"
    _attr_icon = "mdi:snowflake-thermometer"
    choice = "deep_cold"


class GentleNights(GentleSwitch):
    """Let gentle heating hold the rooms through the night, not only warm them for the morning."""

    _attr_name = "Gentle heating at night"
    _attr_icon = "mdi:weather-night"
    choice = "nights"
