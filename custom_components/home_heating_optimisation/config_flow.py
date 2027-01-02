"""One system with explicit room and measured-system mappings."""

from copy import deepcopy
from pathlib import Path
from uuid import uuid4

import voluptuous as vol
from homeassistant.config_entries import ConfigFlow, OptionsFlow
from homeassistant.core import callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import selector

from .analytics.observations import ROOM_INTENT
from .const import DOMAIN, NAME, SYSTEM_SOURCES, effective_config
from .control.away import DEFAULTS as AWAY_DEFAULTS
from .control.away import INTEGERS as AWAY_INTEGERS
from .control.away import LIMITS as AWAY_LIMITS
from .control.away import SECTION as AWAY_SECTION
from .control.away import away_config
from .control.away import validation_error as away_validation_error
from .control.boiler.core.efficiency import (
    CONF_EFFICIENCY_PROFILE,
    PROFILE_BG430I_NATURAL_GAS,
    PROFILE_DISABLED,
)
from .control.boiler.dhw_policy import DEFAULTS as DHW_BOILER_DEFAULTS
from .control.boiler.dhw_policy import LIMITS as DHW_BOILER_LIMITS
from .control.boiler.dhw_policy import SECTION as DHW_BOILER_SECTION
from .control.boiler.dhw_policy import SUGGESTED_ENTITY as DHW_BOILER_SUGGESTED
from .control.boiler.dhw_policy import dhw_boiler_config
from .control.boiler.dhw_policy import validation_error as dhw_boiler_validation_error
from .control.boiler.warmup_policy import DEFAULTS as WARMUP_DEFAULTS
from .control.boiler.warmup_policy import LIMITS as WARMUP_LIMITS
from .control.boiler.warmup_policy import OVERDRIVE_LIMITS, OVERDRIVE_SETTINGS, warmup_config
from .control.boiler.warmup_policy import SECTION as WARMUP_SECTION
from .control.boiler.warmup_policy import validation_error as warmup_validation_error
from .control.configuration import (
    BOILER_DEFAULTS,
    HUB_DEFAULTS,
    ROOM_DEFAULTS,
    ControlConfigError,
    actuator_changed,
    add_observation_rooms,
    boiler_values,
    editable_control,
    hub_values,
    room_values,
    update_boiler,
    update_hub,
    update_room,
    validate_control_rooms,
)
from .control.gentle_policy import DEFAULTS as GENTLE_DEFAULTS
from .control.gentle_policy import ENTITY_FIELDS as GENTLE_FIELDS
from .control.gentle_policy import LIMITS as GENTLE_LIMITS
from .control.gentle_policy import ROOM_LISTS as GENTLE_ROOM_LISTS
from .control.gentle_policy import SECTION as GENTLE_SECTION
from .control.gentle_policy import gentle_config
from .control.gentle_policy import validation_error as gentle_validation_error
from .control.realfeel import DEFAULTS as REALFEEL_DEFAULTS
from .control.realfeel import MAX_POINTS as REALFEEL_MAX_POINTS
from .control.realfeel import SECTION as REALFEEL_SECTION
from .control.realfeel import realfeel_config
from .control.sensor_watch import RANGES as SENSOR_WATCH_RANGES
from .control.sensor_watch import SECTION as SENSOR_WATCH_SECTION
from .control.sensor_watch import sensor_watch_config
from .control.store import ControlStore
from .dhw.cutoff_policy import DEFAULTS as CUTOFF_DEFAULTS
from .dhw.cutoff_policy import MAX_MARGIN as CUTOFF_MAX_MARGIN
from .dhw.cutoff_policy import MIN_MARGIN as CUTOFF_MIN_MARGIN
from .dhw.cutoff_policy import SECTION as CUTOFF_SECTION
from .dhw.cutoff_policy import cutoff_config
from .dhw.cutoff_policy import validation_error as cutoff_validation_error
from .dhw.policy import DEFAULTS as DHW_DEFAULTS
from .dhw.policy import MAX_TARGET as DHW_MAX_TARGET
from .dhw.policy import MIN_TARGET as DHW_MIN_TARGET
from .dhw.policy import SECTION as DHW_SECTION
from .dhw.policy import WEEKDAYS, dhw_config, read_params, validation_error
from .energy.const import (
    DEFAULT_CALORIFIC_MJ_M3,
    DEFAULT_VOLUME_CORRECTION,
    KINDS,
    MAX_METERS,
    UNITS,
)
from .gateway.monitor import (
    DEFAULT_OFFLINE_MINUTES,
    MAX_OFFLINE_MINUTES,
    MIN_OFFLINE_MINUTES,
    gateway_config,
)
from .optimum.policy import DEFAULTS as OPTIMUM_DEFAULTS
from .optimum.policy import INTEGERS as OPTIMUM_INTEGERS
from .optimum.policy import LIMITS as OPTIMUM_LIMITS
from .optimum.policy import SECTION as OPTIMUM_SECTION
from .optimum.policy import optimum_config
from .optimum.policy import validation_error as optimum_validation_error
from .optimum.preheat_policy import DEFAULTS as PREHEAT_DEFAULTS
from .optimum.preheat_policy import INTEGERS as PREHEAT_INTEGERS
from .optimum.preheat_policy import LIMITS as PREHEAT_LIMITS
from .optimum.preheat_policy import SECTION as PREHEAT_SECTION
from .optimum.preheat_policy import preheat_config
from .optimum.preheat_policy import validation_error as preheat_validation_error
from .survey import async_load_survey, suggest_mappings

ANALYTICS_DEFAULTS = {
    "analytics_enabled": False,
    "journal_enabled": True,
    "journal_level": "standard",
    "history_state_policy": "recorded_state",
    "analysis_window_days": 7,
    "update_interval_minutes": 15,
    "comfort_tolerance": 0.3,
    "recovery_minutes": 120,
}
ANALYTICS_VALIDATORS = {
    "analytics_enabled": bool,
    "journal_enabled": bool,
    "journal_level": selector.SelectSelector(
        selector.SelectSelectorConfig(
            options=[
                {"value": "standard", "label": "Standard"},
                {"value": "debug", "label": "Debug (every event)"},
            ]
        )
    ),
    "history_state_policy": selector.SelectSelector(
        selector.SelectSelectorConfig(
            options=[
                {"value": "recorded_state", "label": "Recorded state availability"},
                {"value": "recent_change", "label": "Require recent state changes"},
            ]
        )
    ),
    "analysis_window_days": vol.All(vol.Coerce(int), vol.Range(min=3, max=14)),
    "update_interval_minutes": vol.All(vol.Coerce(int), vol.Range(min=5, max=60)),
    "comfort_tolerance": vol.All(vol.Coerce(float), vol.Range(min=0.1, max=2)),
    "recovery_minutes": vol.All(vol.Coerce(int), vol.Range(min=15, max=360)),
}


def entity_selector(domains, multiple=False):
    return selector.EntitySelector(
        selector.EntitySelectorConfig(domain=list(domains), multiple=multiple)
    )


def optional(key, current):
    return (
        vol.Optional(key, description={"suggested_value": current[key]})
        if current.get(key)
        else vol.Optional(key)
    )


def required(key, current, validator):
    marker = (
        vol.Required(key, default=current[key])
        if current.get(key) not in (None, "")
        else vol.Required(key)
    )
    return marker, validator


def number_field(key, current, default, low, high):
    return (
        vol.Required(key, default=current.get(key, default)),
        vol.All(vol.Coerce(float), vol.Range(min=low, max=high)),
    )


# Sections owned by other options steps. The mapping steps rebuild everything else, so
# these must be carried over or saving the mapping silently drops them (live 16 Oct: the
# DHW schedule, DHW cutoff, optimum predictor and warm-up boost were all lost).
KEPT_SECTIONS = (
    "control",
    "mqtt_sources",
    "gateways",
    SENSOR_WATCH_SECTION,
    "energy",
    "scorecard",
    AWAY_SECTION,
    REALFEEL_SECTION,
    DHW_SECTION,
    CUTOFF_SECTION,
    OPTIMUM_SECTION,
    WARMUP_SECTION,
    PREHEAT_SECTION,
    DHW_BOILER_SECTION,
    GENTLE_SECTION,
)


class MappingFlow:
    """Shared setup/options steps; submitting options replaces all mappings."""

    async def choose_rooms(self, step_id, user_input):
        errors = {}
        if user_input is not None:
            zones = user_input.get("zones", [])
            if not zones:
                errors["base"] = "no_rooms"
            elif self.current.get("control") and not {
                spec["config"]["primary_climate"]
                for spec in self.current["control"].get("rooms", {}).values()
            }.issubset(zones):
                errors["base"] = "controlled_rooms_locked"
            elif len(zones) != len(set(zones)) or any(not z.startswith("climate.") for z in zones):
                errors["base"] = "invalid_source"
            else:
                self.pending = {
                    "rooms": [],
                    **{k: self.current[k] for k in KEPT_SECTIONS if k in self.current},
                }
                self.zones = list(zones)
                self.room_index = 0
                return await self.async_step_room()
        return self.async_show_form(
            step_id=step_id,
            data_schema=vol.Schema(
                {
                    vol.Required(
                        "zones", default=[r["climate"] for r in self.current.get("rooms", [])]
                    ): entity_selector(("climate",), multiple=True),
                }
            ),
            errors=errors,
        )

    def invalid_sources(self, values):
        registry = er.async_get(self.hass)
        # Never allow our outputs to feed their own observer.
        return any(
            e and (registered := registry.async_get(e)) and registered.platform == DOMAIN
            for e in values
        )

    def rename_controller(self, old, name):
        """A room renamed here is renamed on its controller, the card and the reports too."""
        control = self.pending.get("control") or {}
        if name != old.get("name") and old.get("id") in control.get("rooms", {}):
            control = deepcopy(dict(control))
            control["rooms"][old["id"]]["config"]["name"] = name
            self.pending["control"] = control

    async def async_step_room(self, user_input=None):
        zone = self.zones[self.room_index]
        old = next((r for r in self.current.get("rooms", []) if r["climate"] == zone), {})
        state = self.hass.states.get(zone)
        name = old.get("name") or (state.name if state else zone)
        controlled = next(
            (
                spec.get("config", {})
                for spec in self.current.get("control", {}).get("rooms", {}).values()
                if spec.get("config", {}).get("primary_climate") == zone
            ),
            None,
        )
        control_source = "No comfort controller is configured for this thermostat."
        if controlled is not None:
            control_source = controlled.get("air_temp_sensor") or (
                "survey preferred air source, then thermostat fallbacks"
            )
        errors = {}
        if user_input is not None:
            if not user_input.get("name", "").strip():
                errors["base"] = "invalid_name"
            elif self.invalid_sources(
                user_input.get(k) for k in ("air_sensor", "demand_sensor", *ROOM_INTENT)
            ):
                errors["base"] = "invalid_source"
            else:
                self.pending["rooms"].append(
                    {
                        "id": old.get("id", uuid4().hex),
                        "climate": zone,
                        "name": user_input["name"].strip(),
                        "air_sensor": user_input.get("air_sensor") or None,
                        "demand_sensor": user_input.get("demand_sensor") or None,
                        **{k: user_input.get(k) or None for k in ROOM_INTENT},
                    }
                )
                self.rename_controller(old, self.pending["rooms"][-1]["name"])
                self.room_index += 1
                if self.room_index < len(self.zones):
                    return await self.async_step_room()
                return await self.async_step_system()
        return self.async_show_form(
            step_id="room",
            description_placeholders={"room": name, "control_source": control_source},
            errors=errors,
            data_schema=vol.Schema(
                {
                    vol.Required("name", default=name): str,
                    optional("air_sensor", old): entity_selector(("sensor",)),
                    optional("demand_sensor", old): entity_selector(("sensor",)),
                    **{optional(k, old): entity_selector(("sensor",)) for k in ROOM_INTENT},
                }
            ),
        )

    async def async_step_system(self, user_input=None):
        errors = {}
        if user_input is not None:
            if self.invalid_sources(
                user_input.get(k) for k in (*SYSTEM_SOURCES, "boiler_decision_sensor")
            ):
                errors["base"] = "invalid_source"
            else:
                self.pending.update({k: user_input.get(k) or None for k in SYSTEM_SOURCES})
                self.pending["boiler_decision_sensor"] = (
                    user_input.get("boiler_decision_sensor") or None
                )
                self.pending.update(
                    {k: user_input.get(k, default) for k, default in ANALYTICS_DEFAULTS.items()}
                )
                self.pending["survey_directory"] = user_input.get("survey_directory", "").strip()
                control_dir = self.current.get("control", {}).get("hub", {}).get("house_dir")
                if control_dir and self.pending["survey_directory"] != control_dir:
                    errors["base"] = "controlled_survey_locked"
                    return self.async_show_form(
                        step_id="system",
                        errors=errors,
                        data_schema=self.system_schema(),
                    )
                if self.pending["survey_directory"]:
                    self.survey = await async_load_survey(self.hass, self.pending)
                    if self.survey["status"] == "error":
                        errors["base"] = "invalid_survey"
                    else:
                        self.survey_index = 0
                        self.pending["survey_rooms"] = {}
                        return await self.async_step_survey_rooms()
                else:
                    self.pending["survey_rooms"] = {}
                    return self.async_create_entry(title=NAME, data=self.pending)
        return self.async_show_form(
            step_id="system", errors=errors, data_schema=self.system_schema()
        )

    def system_schema(self):
        return vol.Schema(
            {
                **{
                    optional(key, self.current): entity_selector(spec.domains)
                    for key, spec in SYSTEM_SOURCES.items()
                },
                optional("boiler_decision_sensor", self.current): entity_selector(("sensor",)),
                optional("survey_directory", self.current): str,
                **{
                    vol.Optional(k, default=self.current.get(k, default)): ANALYTICS_VALIDATORS[k]
                    for k, default in ANALYTICS_DEFAULTS.items()
                },
            }
        )

    async def async_step_survey_rooms(self, user_input=None):
        room = self.pending["rooms"][self.survey_index]
        errors = {}
        if user_input is not None:
            chosen = user_input.get("survey_room", "")
            if chosen and (
                chosen not in self.survey["rooms"]
                or chosen in self.pending["survey_rooms"].values()
            ):
                errors["base"] = "invalid_survey_mapping"
            else:
                if chosen:
                    self.pending["survey_rooms"][room["id"]] = chosen
                self.survey_index += 1
                if self.survey_index < len(self.pending["rooms"]):
                    return await self.async_step_survey_rooms()
                return self.async_create_entry(title=NAME, data=self.pending)
        suggestions = suggest_mappings(self.survey, self.pending)
        existing = self.current.get("survey_rooms", {})
        current = existing.get(room["id"], suggestions.get(room["id"], ""))
        choices = [{"value": "", "label": "Not mapped"}] + [
            {"value": rid, "label": f"{r['name']} ({rid})"}
            for rid, r in self.survey["rooms"].items()
        ]
        return self.async_show_form(
            step_id="survey_rooms",
            errors=errors,
            data_schema=vol.Schema(
                {
                    vol.Optional(
                        "survey_room", default=current if current in self.survey["rooms"] else ""
                    ): selector.SelectSelector(selector.SelectSelectorConfig(options=choices))
                }
            ),
            description_placeholders={
                "room": room["name"],
                "thermostat": room["climate"],
                "warnings": str(len(self.survey["warnings"])),
            },
        )


class HeatingConfigFlow(MappingFlow, ConfigFlow, domain=DOMAIN):
    VERSION = 1

    async def async_step_user(self, user_input=None):
        await self.async_set_unique_id(DOMAIN)
        self._abort_if_unique_id_configured()
        self.current = {}
        return await self.choose_rooms("user", user_input)

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        return HeatingOptionsFlow()


class HeatingOptionsFlow(MappingFlow, OptionsFlow):
    async def async_step_init(self, user_input=None):
        self.current = effective_config(self.config_entry)
        return self.async_show_menu(
            step_id="init",
            menu_options=[
                "mapping",
                "control",
                "gateways",
                "sensor_watch",
                "energy",
                "scorecard",
                "dhw_schedule",
                "dhw_cutoff",
                "optimum",
                "warmup_boost",
                "preheat",
                "away",
                "realfeel",
                "dhw_boiler",
                "gentle",
            ],
        )

    async def async_step_mapping(self, user_input=None):
        self.current = effective_config(self.config_entry)
        return await self.choose_rooms("mapping", user_input)

    def control_active(self):
        runtime = getattr(self.config_entry, "runtime_data", None)
        controls = getattr(runtime, "controls", None)
        if controls is None:
            return False
        if controls.boiler and controls.boiler.override == "auto":
            return True
        if any(room.mode == "active" for room in controls.rooms.values()):
            return True
        modes = controls.settings.get("modes", {}) if controls.settings.ready else {}
        return any(mode in ("active", "auto") for mode in modes.values())

    def hydrate_control_state(self):
        """Preserve live switches that are outside the section being edited."""
        runtime = getattr(self.config_entry, "runtime_data", None)
        controls = getattr(runtime, "controls", None)
        if controls is None:
            return
        edited = self.control_edited_sections
        hub = getattr(controls, "hub", None)
        boiler = getattr(controls, "boiler", None)
        if "hub" not in edited and hub is not None:
            self.control_pending["global_enabled"] = hub.global_enabled
            self.control_pending["hub"]["global_enabled"] = hub.global_enabled
        if "boiler" not in edited and boiler is not None:
            self.control_pending["boiler"]["enabled"] = boiler.enabled
        for room_id, controller in getattr(controls, "rooms", {}).items():
            if room_id in self.control_pending["rooms"] and f"room:{room_id}" not in edited:
                self.control_pending["rooms"][room_id]["enabled"] = controller.enabled
                self.control_pending["rooms"][room_id]["occupancy_enabled"] = (
                    controller.occupancy_enabled
                )

    def begin_control_edit(self, *, full=False):
        self.current = effective_config(self.config_entry)
        self.control_pending = editable_control(self.current)
        self.control_full_setup = full
        self.control_edited_sections = set()
        self.hydrate_control_state()

    async def load_control_survey(self):
        directory = self.control_pending.get("hub", {}).get("house_dir", "")
        base = Path(self.hass.config.path()).resolve()
        path = Path(directory)
        resolved = (path if path.is_absolute() else base / path).resolve()
        if not resolved.is_relative_to(base):
            return {"status": "error", "error": "outside_config"}
        return await async_load_survey(self.hass, {"survey_directory": directory})

    async def async_step_control(self, user_input=None):
        self.current = effective_config(self.config_entry)
        if self.control_active():
            return self.async_abort(reason="control_active")
        if not self.current.get("control"):
            self.begin_control_edit(full=True)
            return await self.async_step_control_hub()
        return self.async_show_menu(
            step_id="control",
            menu_options=["control_hub", "control_boiler", "control_rooms"],
        )

    async def async_step_control_hub(self, user_input=None):
        if not hasattr(self, "control_pending"):
            self.begin_control_edit()
        current = hub_values(self.control_pending)
        errors = {}
        if user_input is not None:
            if self.control_active():
                errors["base"] = "control_active"
            elif self.invalid_sources(
                user_input.get(key)
                for key in ("outdoor_temp_sensor", "flow_temp_entity", "irradiance_sensor")
            ):
                errors["base"] = "invalid_source"
            else:
                try:
                    update_hub(self.control_pending, user_input)
                except ControlConfigError as err:
                    errors["base"] = err.code
                else:
                    self.control_survey = await self.load_control_survey()
                    if self.control_survey["status"] == "error":
                        errors["base"] = "control_invalid_survey"
                    else:
                        self.control_edited_sections.add("hub")
                        if self.control_full_setup:
                            return await self.async_step_control_boiler()
                        return await self.finish_control_edit()
        hub_schema = dict(
            [
                required(
                    "house_dir",
                    current,
                    selector.TextSelector(selector.TextSelectorConfig()),
                ),
                (
                    vol.Required("global_enabled", default=current.get("global_enabled", True)),
                    bool,
                ),
                required("outdoor_temp_sensor", current, entity_selector(("sensor",))),
                required("flow_temp_entity", current, entity_selector(("sensor",))),
                (optional("weather_entity", current), entity_selector(("weather",))),
                (optional("irradiance_sensor", current), entity_selector(("sensor",))),
                number_field("manual_flow_temp", current, HUB_DEFAULTS["manual_flow_temp"], 20, 90),
                number_field("ground_temp", current, HUB_DEFAULTS["ground_temp"], -10, 30),
            ]
        )
        return self.async_show_form(
            step_id="control_hub", errors=errors, data_schema=vol.Schema(hub_schema)
        )

    async def async_step_control_boiler(self, user_input=None):
        if not hasattr(self, "control_pending"):
            self.begin_control_edit()
        current = boiler_values(self.control_pending)
        errors = {}
        if user_input is not None:
            entity_keys = (
                "flow_setpoint_entity",
                "outdoor_temp_entity",
                "current_flow_entity",
                "return_temp_entity",
                "heating_active_entity",
                "burner_power_entity",
                "heat_demand_entity",
                "hw_relay_demand_entity",
                "cylinder_temp_entity",
                "cylinder_target_entity",
                "max_flow_entity",
                "boiler_relay_entity",
            )
            selected_entities = [user_input.get(key) for key in entity_keys]
            selected_entities.extend(user_input.get("zone_demand_entities") or [])
            selected_entities.extend(user_input.get("room_climate_entities") or [])
            if self.control_active():
                errors["base"] = "control_active"
            elif self.invalid_sources(selected_entities):
                errors["base"] = "invalid_source"
            else:
                try:
                    update_boiler(self.control_pending, user_input)
                except ControlConfigError as err:
                    errors["base"] = err.code
                else:
                    self.control_edited_sections.add("boiler")
                    if self.control_full_setup:
                        if not self.current.get("rooms"):
                            errors["base"] = "control_no_rooms"
                        else:
                            return await self.async_step_control_rooms()
                    else:
                        return await self.finish_control_edit()
        fields = {
            vol.Required("enabled", default=current.get("enabled", True)): bool,
            **dict(
                [
                    required("flow_setpoint_entity", current, entity_selector(("number",))),
                    required("outdoor_temp_entity", current, entity_selector(("sensor",))),
                ]
            ),
        }
        for key, domains in {
            "current_flow_entity": ("sensor",),
            "return_temp_entity": ("sensor",),
            "heating_active_entity": ("binary_sensor",),
            "burner_power_entity": ("sensor",),
            "heat_demand_entity": ("sensor",),
            "hw_relay_demand_entity": ("sensor",),
            "cylinder_temp_entity": ("sensor",),
            "cylinder_target_entity": ("number", "sensor", "climate", "water_heater"),
            "max_flow_entity": ("number", "sensor"),
            "boiler_relay_entity": ("switch", "binary_sensor"),
        }.items():
            fields[optional(key, current)] = entity_selector(domains)
        fields[
            vol.Optional(
                "zone_demand_entities",
                default=current.get("zone_demand_entities", []),
            )
        ] = entity_selector(("sensor",), multiple=True)
        fields[
            vol.Optional(
                "room_climate_entities",
                default=current.get("room_climate_entities", []),
            )
        ] = entity_selector(("climate",), multiple=True)
        for key, default, low, high in (
            ("flow_min", BOILER_DEFAULTS["flow_min"], 20, 80),
            ("flow_max", BOILER_DEFAULTS["flow_max"], 25, 90),
            ("dhw_flow_min", BOILER_DEFAULTS["dhw_flow_min"], 30, 90),
            ("dhw_flow_max", BOILER_DEFAULTS["dhw_flow_max"], 35, 90),
            ("min_hold_minutes", BOILER_DEFAULTS["min_hold_minutes"], 0, 120),
            ("manual_hold_minutes", BOILER_DEFAULTS["manual_hold_minutes"], 0, 1440),
            ("dhw_target", BOILER_DEFAULTS["dhw_target"], 35, 80),
            ("dhw_progress_minutes", BOILER_DEFAULTS["dhw_progress_minutes"], 5, 180),
            ("dhw_timeout_minutes", BOILER_DEFAULTS["dhw_timeout_minutes"], 15, 360),
            (
                "input_freshness_minutes",
                BOILER_DEFAULTS["input_freshness_minutes"],
                1,
                120,
            ),
            (
                "outdoor_freshness_minutes",
                BOILER_DEFAULTS["outdoor_freshness_minutes"],
                5,
                360,
            ),
            ("dhw_fallback_flow", BOILER_DEFAULTS["dhw_fallback_flow"], 35, 90),
        ):
            marker, validator = number_field(key, current, default, low, high)
            fields[marker] = validator
        fields[
            vol.Optional(
                CONF_EFFICIENCY_PROFILE,
                default=current.get(CONF_EFFICIENCY_PROFILE, PROFILE_DISABLED),
            )
        ] = selector.SelectSelector(
            selector.SelectSelectorConfig(
                options=[
                    {"value": PROFILE_DISABLED, "label": "Disabled"},
                    {
                        "value": PROFILE_BG430I_NATURAL_GAS,
                        "label": "British Gas 430/i - natural gas (estimated)",
                    },
                ]
            )
        )
        return self.async_show_form(
            step_id="control_boiler", errors=errors, data_schema=vol.Schema(fields)
        )

    async def async_step_control_rooms(self, user_input=None):
        if not hasattr(self, "control_pending"):
            self.begin_control_edit()
        if not hasattr(self, "control_room_index"):
            add_observation_rooms(self.control_pending, self.current)
            self.control_room_index = 0
        if not self.current.get("rooms"):
            return self.async_abort(reason="control_no_rooms")
        if not hasattr(self, "control_survey"):
            self.control_survey = await self.load_control_survey()
        room = self.current["rooms"][self.control_room_index]
        current = room_values(self.control_pending, room)
        errors = {}
        if user_input is not None:
            if self.control_active():
                errors["base"] = "control_active"
            elif self.invalid_sources(
                user_input.get(key)
                for key in (
                    "primary_climate",
                    "backup_climate",
                    "air_temp_sensor",
                    "occupancy_sensor",
                )
            ):
                errors["base"] = "invalid_source"
            else:
                try:
                    update_room(self.control_pending, room, user_input)
                    if self.control_survey["status"] == "error":
                        raise ControlConfigError("control_invalid_survey")
                    if (
                        self.control_pending["rooms"][room["id"]]["config"]["room_id"]
                        not in self.control_survey["rooms"]
                    ):
                        raise ControlConfigError("control_required_survey_room")
                    validate_control_rooms(self.control_pending)
                except ControlConfigError as err:
                    errors["base"] = err.code
                else:
                    self.control_edited_sections.add(f"room:{room['id']}")
                    self.control_room_index += 1
                    if self.control_room_index < len(self.current["rooms"]):
                        return await self.async_step_control_rooms()
                    return await self.finish_control_edit()
        fields = {
            vol.Required("enabled", default=current.get("enabled", True)): bool,
            vol.Required("occupancy_enabled", default=current.get("occupancy_enabled", True)): bool,
            **dict(
                [
                    required("primary_climate", current, entity_selector(("climate",))),
                    required(
                        "room_id",
                        current,
                        selector.TextSelector(selector.TextSelectorConfig()),
                    ),
                ]
            ),
            optional("backup_climate", current): entity_selector(("climate",)),
            optional("air_temp_sensor", current): entity_selector(("sensor",)),
            optional("occupancy_sensor", current): entity_selector(
                ("binary_sensor", "input_boolean")
            ),
            vol.Required(
                "asymmetry_mode", default=current.get("asymmetry_mode", "survey_default")
            ): selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=[
                        {"value": "survey_default", "label": "Use survey default"},
                        {"value": "enabled", "label": "Enabled"},
                        {"value": "disabled", "label": "Disabled"},
                    ]
                )
            ),
            vol.Required(
                "time_window_enabled", default=current.get("time_window_enabled", False)
            ): bool,
            vol.Required(
                "time_window_start", default=current.get("time_window_start", "06:30:00")
            ): str,
            vol.Required(
                "time_window_end", default=current.get("time_window_end", "22:30:00")
            ): str,
        }
        for key, default, low, high in (
            ("zone_setpoint_min", ROOM_DEFAULTS["zone_setpoint_min"], 5, 34.9),
            ("zone_setpoint_max", ROOM_DEFAULTS["zone_setpoint_max"], 5.1, 35),
            ("manual_hold_minutes", ROOM_DEFAULTS["manual_hold_minutes"], 0, 1440),
            (
                "preheat_release_minutes",
                ROOM_DEFAULTS["preheat_release_minutes"],
                0,
                360,
            ),
            ("override_duration", ROOM_DEFAULTS["override_duration"], 0, 1440),
            ("window_open_delay", ROOM_DEFAULTS["window_open_delay"], 0, 120),
            ("window_delay", ROOM_DEFAULTS["window_delay"], 0, 240),
            ("window_setpoint", ROOM_DEFAULTS["window_setpoint"], 5, 25),
            ("unoccupied_duration", ROOM_DEFAULTS["unoccupied_duration"], 0, 1440),
            (
                "weekday_morning_offset",
                ROOM_DEFAULTS["weekday_morning_offset"],
                -5,
                5,
            ),
            (
                "weekday_afternoon_offset",
                ROOM_DEFAULTS["weekday_afternoon_offset"],
                -5,
                5,
            ),
            (
                "weekday_evening_offset",
                ROOM_DEFAULTS["weekday_evening_offset"],
                -5,
                5,
            ),
            (
                "weekend_morning_offset",
                ROOM_DEFAULTS["weekend_morning_offset"],
                -5,
                5,
            ),
            (
                "weekend_afternoon_offset",
                ROOM_DEFAULTS["weekend_afternoon_offset"],
                -5,
                5,
            ),
            (
                "weekend_evening_offset",
                ROOM_DEFAULTS["weekend_evening_offset"],
                -5,
                5,
            ),
        ):
            marker, validator = number_field(key, current, default, low, high)
            fields[marker] = validator
        return self.async_show_form(
            step_id="control_rooms",
            description_placeholders={
                "room": room["name"],
                "observer_source": room.get("air_sensor")
                or f"{room['climate']} current_temperature attribute",
            },
            errors=errors,
            data_schema=vol.Schema(fields),
        )

    async def finish_control_edit(self):
        old = self.current.get("control")
        runtime = getattr(self.config_entry, "runtime_data", None)
        controls = getattr(runtime, "controls", None)
        lock = controls.lock if controls is not None else None

        async def save():
            self.hydrate_control_state()
            if self.control_active():
                return self.async_abort(reason="control_active")
            settings = (
                controls.settings
                if controls is not None
                else ControlStore(self.hass, self.config_entry.entry_id + ".settings")
            )
            try:
                if not settings.ready:
                    await settings.async_load()
                persisted = settings.get("modes", {})
                if any(mode in ("active", "auto") for mode in persisted.values()):
                    return self.async_abort(reason="control_active")
                settings.set("modes", {})
                settings.set("global_enabled", self.control_pending.get("global_enabled", True))
                flags = dict(settings.get("flags", {}))
                flags["boiler:enabled"] = self.control_pending["boiler"].get("enabled", True)
                for room_id, spec in self.control_pending["rooms"].items():
                    flags[f"{room_id}:enabled"] = spec.get("enabled", True)
                    flags[f"{room_id}:occupancy_enabled"] = spec.get("occupancy_enabled", True)
                settings.set("flags", flags)
                if actuator_changed(old, self.control_pending):
                    settings.set("ownership", "unclaimed")
                await settings.async_save()
            except Exception:
                return self.async_abort(reason="control_state_save_failed")
            return self.async_create_entry(
                title=NAME, data={**self.current, "control": self.control_pending}
            )

        if lock is None:
            return await save()
        async with lock:
            return await save()

    async def async_step_gateways(self, user_input=None):
        """Optional gateway online entities; an empty selection disables monitoring."""
        self.current = effective_config(self.config_entry)
        old = gateway_config(self.current)
        errors = {}
        if user_input is not None:
            entities = list(user_input.get("gateway_entities") or [])
            if len(entities) != len(set(entities)) or self.invalid_sources(entities):
                errors["base"] = "invalid_source"
            else:
                gateways = gateway_config(
                    {"gateways": {**user_input, "gateway_entities": entities}}
                )
                return self.async_create_entry(
                    title=NAME, data={**self.current, "gateways": gateways}
                )
        schema = {
            # A suggested value, not a default: an omitted or empty list disables monitoring.
            vol.Optional(
                "gateway_entities", description={"suggested_value": old["gateway_entities"]}
            ): entity_selector(("binary_sensor",), multiple=True),
            vol.Optional(
                "gateway_offline_minutes",
                default=old.get("gateway_offline_minutes", DEFAULT_OFFLINE_MINUTES),
            ): vol.All(
                vol.Coerce(int), vol.Range(min=MIN_OFFLINE_MINUTES, max=MAX_OFFLINE_MINUTES)
            ),
            vol.Optional("gateway_notify", default=old["gateway_notify"]): bool,
            vol.Optional("gateway_events", default=old["gateway_events"]): bool,
        }
        return self.async_show_form(
            step_id="gateways", errors=errors, data_schema=vol.Schema(schema)
        )

    async def async_step_sensor_watch(self, user_input=None):
        """When a room's own sensor counts as silent, and what the user is told."""
        self.current = effective_config(self.config_entry)
        old = sensor_watch_config(self.current)
        if user_input is not None:
            options = sensor_watch_config({SENSOR_WATCH_SECTION: user_input})
            return self.async_create_entry(
                title=NAME, data={**self.current, SENSOR_WATCH_SECTION: options}
            )
        schema = {vol.Optional("sensor_watch_enabled", default=old["sensor_watch_enabled"]): bool}
        for key, (low, high) in SENSOR_WATCH_RANGES.items():
            schema[vol.Optional(key, default=old[key])] = vol.All(
                vol.Coerce(int), vol.Range(min=low, max=high)
            )
        schema[vol.Optional("sensor_notify", default=old["sensor_notify"])] = bool
        schema[vol.Optional("sensor_events", default=old["sensor_events"])] = bool
        return self.async_show_form(step_id="sensor_watch", data_schema=vol.Schema(schema))

    async def async_step_dhw_schedule(self, user_input=None):
        """Optional weekly higher cylinder target; Evohome keeps the DHW schedule."""
        self.current = effective_config(self.config_entry)
        old = dhw_config(self.current)
        errors = {}
        if user_input is not None:
            values = {**DHW_DEFAULTS, **user_input}
            values["weekdays"] = list(user_input.get("weekdays") or [])
            entities = [values.get(k) for k in ("water_heater_entity", "demand_entity")]
            entities.append(values.get("cylinder_temp_entity"))
            error = validation_error(values)
            if error is None and self.invalid_sources(entities):
                error = "invalid_source"
            if (
                error is None
                and values["enabled"]
                and read_params(self.hass.states.get(values["water_heater_entity"])) is None
            ):
                error = "dhw_params_unavailable"
            if error:
                errors["base"] = error
            else:
                section = dhw_config({DHW_SECTION: values})
                # Only an explicit enable or a new normal target permits one normal-target
                # write and re-arms a paused schedule; other saves keep the revision.
                rearm = section["enabled"] and (
                    not old["enabled"] or section["normal_target"] != old["normal_target"]
                )
                section["revision"] = uuid4().hex if rearm else old["revision"]
                return self.async_create_entry(
                    title=NAME, data={**self.current, DHW_SECTION: section}
                )
        boiler = ((self.current.get("control") or {}).get("boiler") or {}).get("config") or {}
        target = boiler.get("cylinder_target_entity") or ""
        suggested = {
            "water_heater_entity": old["water_heater_entity"]
            or (target if target.startswith("water_heater.") else None),
            "demand_entity": old["demand_entity"] or boiler.get("hw_relay_demand_entity"),
            "cylinder_temp_entity": old["cylinder_temp_entity"]
            or boiler.get("cylinder_temp_entity"),
        }
        temperature = vol.All(vol.Coerce(float), vol.Range(min=DHW_MIN_TARGET, max=DHW_MAX_TARGET))
        schema = {
            vol.Optional("enabled", default=old["enabled"]): bool,
            optional("water_heater_entity", suggested): entity_selector(("water_heater",)),
            optional("demand_entity", suggested): entity_selector(("binary_sensor", "sensor")),
            optional("cylinder_temp_entity", suggested): entity_selector(("sensor",)),
            vol.Required("normal_target", default=old["normal_target"]): temperature,
            vol.Required("high_target", default=old["high_target"]): temperature,
            vol.Optional("weekdays", default=old["weekdays"]): selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=list(WEEKDAYS), multiple=True, translation_key="dhw_weekdays"
                )
            ),
            vol.Required("window_start", default=old["window_start"]): selector.TimeSelector(),
            vol.Required("window_end", default=old["window_end"]): selector.TimeSelector(),
        }
        return self.async_show_form(
            step_id="dhw_schedule", errors=errors, data_schema=vol.Schema(schema)
        )

    async def async_step_dhw_cutoff(self, user_input=None):
        """Optional stop of a DHW charge from HA's own cylinder reading."""
        self.current = effective_config(self.config_entry)
        old = cutoff_config(self.current)
        errors = {}
        if user_input is not None:
            values = {**CUTOFF_DEFAULTS, **user_input}
            entities = [values.get(k) for k in ("water_heater_entity", "demand_entity")]
            entities.append(values.get("cylinder_temp_entity"))
            if values.get("cloud_entity"):
                entities.append(values["cloud_entity"])
            error = cutoff_validation_error(values)
            if error is None and self.invalid_sources(entities):
                error = "invalid_source"
            if (
                error is None
                and values["enabled"]
                and read_params(self.hass.states.get(values["water_heater_entity"])) is None
            ):
                error = "dhw_params_unavailable"
            if error:
                errors["base"] = error
            else:
                return self.async_create_entry(
                    title=NAME,
                    data={**self.current, CUTOFF_SECTION: cutoff_config({CUTOFF_SECTION: values})},
                )
        schedule = dhw_config(self.current)
        boiler = ((self.current.get("control") or {}).get("boiler") or {}).get("config") or {}
        suggested = {
            "water_heater_entity": old["water_heater_entity"] or schedule["water_heater_entity"],
            "demand_entity": old["demand_entity"]
            or schedule["demand_entity"]
            or boiler.get("hw_relay_demand_entity"),
            "cylinder_temp_entity": old["cylinder_temp_entity"]
            or schedule["cylinder_temp_entity"]
            or boiler.get("cylinder_temp_entity"),
            "cloud_entity": old["cloud_entity"] or self.cloud_water_heater(),
        }
        schema = {
            vol.Optional("enabled", default=old["enabled"]): bool,
            optional("water_heater_entity", suggested): entity_selector(("water_heater",)),
            optional("demand_entity", suggested): entity_selector(("binary_sensor", "sensor")),
            optional("cylinder_temp_entity", suggested): entity_selector(("sensor",)),
            optional("cloud_entity", suggested): entity_selector(("water_heater",)),
            vol.Required("margin", default=old["margin"]): vol.All(
                vol.Coerce(float), vol.Range(min=CUTOFF_MIN_MARGIN, max=CUTOFF_MAX_MARGIN)
            ),
        }
        return self.async_show_form(
            step_id="dhw_cutoff", errors=errors, data_schema=vol.Schema(schema)
        )

    async def async_step_warmup_boost(self, user_input=None):
        """Warm-up flow boost from whole-house demand; saved apart from the control config."""
        self.current = effective_config(self.config_entry)
        old = warmup_config(self.current)
        errors = {}
        if user_input is not None:
            values = {**WARMUP_DEFAULTS, **user_input}
            error = warmup_validation_error(values)
            if error:
                errors["base"] = error
            else:
                return self.async_create_entry(
                    title=NAME,
                    data={**self.current, WARMUP_SECTION: warmup_config({WARMUP_SECTION: values})},
                )
        schema = {
            vol.Required("mode", default=old["mode"]): selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=["off", "shadow", "active"],
                    translation_key="warmup_boost_mode",
                    mode=selector.SelectSelectorMode.DROPDOWN,
                )
            ),
            vol.Required("catchup_mode", default=old["catchup_mode"]): selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=["off", "shadow", "active"],
                    translation_key="warmup_boost_mode",
                    mode=selector.SelectSelectorMode.DROPDOWN,
                )
            ),
            optional(
                "catchup_overdrive_k", {"catchup_overdrive_k": old["catchup_overdrive_k"]}
            ): vol.All(
                vol.Coerce(float), vol.Range(min=OVERDRIVE_LIMITS[0], max=OVERDRIVE_LIMITS[1])
            ),
            vol.Required("overdrive_strength", default=old["overdrive_strength"]): vol.All(
                vol.Coerce(float), vol.Range(*OVERDRIVE_SETTINGS["overdrive_strength"])
            ),
            vol.Required("overdrive_period_min", default=old["overdrive_period_min"]): vol.All(
                vol.Coerce(int), vol.Range(*OVERDRIVE_SETTINGS["overdrive_period_min"])
            ),
            vol.Required("room_check_minutes", default=old["room_check_minutes"]): vol.All(
                vol.Coerce(int), vol.Range(*OVERDRIVE_SETTINGS["room_check_minutes"])
            ),
            vol.Required("room_write_step", default=old["room_write_step"]): vol.All(
                vol.Coerce(float), vol.Range(*OVERDRIVE_SETTINGS["room_write_step"])
            ),
        }
        for key, (low, high) in WARMUP_LIMITS.items():
            schema[vol.Required(key, default=old[key])] = vol.All(
                vol.Coerce(float), vol.Range(min=low, max=high)
            )
        rooms = {
            room_id: (spec.get("config") or {}).get("name") or room_id
            for room_id, spec in ((self.current.get("control") or {}).get("rooms") or {}).items()
        }
        schema[vol.Required("spread_mode", default=old["spread_mode"])] = selector.SelectSelector(
            selector.SelectSelectorConfig(
                options=["off", "shadow", "active"],
                translation_key="warmup_boost_mode",
                mode=selector.SelectSelectorMode.DROPDOWN,
            )
        )
        for key in (
            "spread_capacity_kw",
            "spread_max_k",
            "spread_floor_pct",
            "spread_flow_c",
            "spread_valve_pct",
            "spread_steer_max_k",
            "flow_say_full_kw",
        ):
            schema[vol.Required(key, default=old[key])] = vol.All(
                vol.Coerce(float), vol.Range(*OVERDRIVE_SETTINGS[key])
            )
        schema[
            vol.Optional("spread_exclude", default=[r for r in old["spread_exclude"] if r in rooms])
        ] = selector.SelectSelector(
            selector.SelectSelectorConfig(
                options=[{"value": k, "label": v} for k, v in rooms.items()],
                multiple=True,
                mode=selector.SelectSelectorMode.DROPDOWN,
            )
        )
        return self.async_show_form(
            step_id="warmup_boost", errors=errors, data_schema=vol.Schema(schema)
        )

    async def async_step_dhw_boiler(self, user_input=None):
        """Boiler aids during a hot water charge; saved apart from the control config."""
        self.current = effective_config(self.config_entry)
        old = dhw_boiler_config(self.current)
        errors = {}
        if user_input is not None:
            values = {**DHW_BOILER_DEFAULTS, **user_input}
            error = dhw_boiler_validation_error(values)
            if error is None and self.invalid_sources([values.get("anticycle_entity")]):
                error = "invalid_source"
            if error:
                errors["base"] = error
            else:
                return self.async_create_entry(
                    title=NAME,
                    data={
                        **self.current,
                        DHW_BOILER_SECTION: dhw_boiler_config({DHW_BOILER_SECTION: values}),
                    },
                )
        suggested = {
            "anticycle_entity": old["anticycle_entity"]
            or (DHW_BOILER_SUGGESTED if self.hass.states.get(DHW_BOILER_SUGGESTED) else None),
            "hot_flow": old["hot_flow"],
            "catchup_minutes": old["catchup_minutes"],
        }
        low, high = DHW_BOILER_LIMITS["anticycle_minutes"]
        flow_low, flow_high = DHW_BOILER_LIMITS["hot_flow"]
        threshold_low, threshold_high = DHW_BOILER_LIMITS["hot_threshold"]
        schema = {
            vol.Optional("anticycle_enabled", default=old["anticycle_enabled"]): bool,
            optional("anticycle_entity", suggested): entity_selector(("number",)),
            vol.Required("anticycle_minutes", default=old["anticycle_minutes"]): vol.All(
                vol.Coerce(int), vol.Range(min=low, max=high)
            ),
            optional("catchup_minutes", suggested): vol.All(
                vol.Coerce(int), vol.Range(min=low, max=high)
            ),
            optional("hot_flow", suggested): vol.All(
                vol.Coerce(float), vol.Range(min=flow_low, max=flow_high)
            ),
            vol.Required("hot_threshold", default=old["hot_threshold"]): vol.All(
                vol.Coerce(float), vol.Range(min=threshold_low, max=threshold_high)
            ),
        }
        return self.async_show_form(
            step_id="dhw_boiler", errors=errors, data_schema=vol.Schema(schema)
        )

    async def async_step_away(self, user_input=None):
        """Away setback: lower room targets a little while everyone is out."""
        self.current = effective_config(self.config_entry)
        old = away_config(self.current)
        errors = {}
        if user_input is not None:
            values = {**AWAY_DEFAULTS, **user_input}
            error = away_validation_error(values)
            if error:
                errors["base"] = error
            else:
                return self.async_create_entry(
                    title=NAME,
                    data={**self.current, AWAY_SECTION: away_config({AWAY_SECTION: values})},
                )
        schema = {
            vol.Required("enabled", default=old["enabled"]): bool,
            vol.Optional("people", default=old["people"]): entity_selector(
                ("person",), multiple=True
            ),
            vol.Optional("work_zones", default=old["work_zones"]): entity_selector(
                ("zone",), multiple=True
            ),
        }
        for key, (low, high) in AWAY_LIMITS.items():
            coerce = int if key in AWAY_INTEGERS else float
            schema[vol.Required(key, default=old[key])] = vol.All(
                vol.Coerce(coerce), vol.Range(min=low, max=high)
            )
        return self.async_show_form(step_id="away", errors=errors, data_schema=vol.Schema(schema))

    async def async_step_realfeel(self, user_input=None):
        """RealFeel boost: more of the comfort correction on raw, windy days."""
        self.current = effective_config(self.config_entry)
        old = realfeel_config(self.current)
        if user_input is not None:
            # A cleared sensor is left out of the form's answer: the boost is off.
            values = {**REALFEEL_DEFAULTS, **user_input}
            return self.async_create_entry(
                title=NAME,
                data={
                    **self.current,
                    REALFEEL_SECTION: realfeel_config({REALFEEL_SECTION: values}),
                },
            )
        low, high = REALFEEL_MAX_POINTS
        schema = {
            optional("sensor", old): entity_selector(("sensor",)),
            vol.Required("max_points", default=old["max_points"]): vol.All(
                vol.Coerce(int), vol.Range(min=low, max=high)
            ),
        }
        return self.async_show_form(step_id="realfeel", data_schema=vol.Schema(schema))

    async def async_step_gentle(self, user_input=None):
        """Gentle heating: which rooms lead it, and whether to watch what it would do."""
        self.current = effective_config(self.config_entry)
        old = gentle_config(self.current)
        errors = {}
        if user_input is not None:
            values = {**GENTLE_DEFAULTS, **user_input}
            error = gentle_validation_error(values)
            if error is None and self.invalid_sources(values.get(k) for k in GENTLE_FIELDS):
                error = "invalid_source"
            if error:
                errors["base"] = error
            else:
                return self.async_create_entry(
                    title=NAME,
                    data={
                        **self.current,
                        GENTLE_SECTION: gentle_config({GENTLE_SECTION: values}),
                    },
                )
            old = {**old, **values}
        rooms = {
            room_id: (spec.get("config") or {}).get("name") or room_id
            for room_id, spec in ((self.current.get("control") or {}).get("rooms") or {}).items()
        }

        def room_selector(multiple):
            return selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=[{"value": k, "label": v} for k, v in rooms.items()],
                    multiple=multiple,
                    mode=selector.SelectSelectorMode.DROPDOWN,
                )
            )

        schema = {
            vol.Required("mode", default=old["mode"]): selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=["off", "on"],
                    translation_key="gentle_mode",
                    mode=selector.SelectSelectorMode.DROPDOWN,
                )
            ),
            optional("pump_entity", old): entity_selector(("binary_sensor",)),
            optional("supply_entity", old): entity_selector(("sensor",)),
            optional("cap_entity", old): entity_selector(("number",)),
            optional("stored_cap_entity", old): entity_selector(("number",)),
        }
        for key in GENTLE_ROOM_LISTS:
            chosen = [r for r in old[key] if r in rooms]
            schema[vol.Optional(key, default=chosen)] = room_selector(True)
        schema[optional("circulation_room", old)] = room_selector(False)
        for key in ("night_from", "night_to"):
            schema[vol.Required(key, default=old[key])] = selector.TimeSelector()
        for key, (low, high) in GENTLE_LIMITS.items():
            schema[vol.Required(key, default=old[key])] = vol.All(
                vol.Coerce(float), vol.Range(min=low, max=high)
            )
        return self.async_show_form(step_id="gentle", errors=errors, data_schema=vol.Schema(schema))

    async def async_step_preheat(self, user_input=None):
        """Planned morning pre-heat from the optimum predictor; saved apart from control."""
        self.current = effective_config(self.config_entry)
        old = preheat_config(self.current)
        errors = {}
        if user_input is not None:
            values = {**PREHEAT_DEFAULTS, **user_input}
            error = preheat_validation_error(values, optimum_config(self.current)["enabled"])
            if error:
                errors["base"] = error
            else:
                return self.async_create_entry(
                    title=NAME,
                    data={
                        **self.current,
                        PREHEAT_SECTION: preheat_config({PREHEAT_SECTION: values}),
                    },
                )
        schema = {
            vol.Required("mode", default=old["mode"]): selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=["off", "shadow", "active"],
                    translation_key="preheat_mode",
                    mode=selector.SelectSelectorMode.DROPDOWN,
                )
            )
        }
        for key, (low, high) in PREHEAT_LIMITS.items():
            coerce = int if key in PREHEAT_INTEGERS else float
            schema[vol.Required(key, default=old[key])] = vol.All(
                vol.Coerce(coerce), vol.Range(min=low, max=high)
            )
        return self.async_show_form(
            step_id="preheat", errors=errors, data_schema=vol.Schema(schema)
        )

    async def async_step_optimum(self, user_input=None):
        """Shadow optimum start / stop predictor: predicts and scores, never acts."""
        self.current = effective_config(self.config_entry)
        old = optimum_config(self.current)
        errors = {}
        if user_input is not None:
            values = {**OPTIMUM_DEFAULTS, **user_input}
            error = optimum_validation_error(values)
            if error is None and self.invalid_sources([values.get("forecast_entity")]):
                error = "invalid_source"
            if error:
                errors["base"] = error
            else:
                return self.async_create_entry(
                    title=NAME,
                    data={
                        **self.current,
                        OPTIMUM_SECTION: optimum_config({OPTIMUM_SECTION: values}),
                    },
                )
        schema = {vol.Optional("enabled", default=old["enabled"]): bool}
        for key, (low, high) in OPTIMUM_LIMITS.items():
            coerce = int if key in OPTIMUM_INTEGERS else float
            schema[vol.Required(key, default=old[key])] = vol.All(
                vol.Coerce(coerce), vol.Range(min=low, max=high)
            )
        schema[optional("forecast_entity", old)] = entity_selector(("weather",))
        return self.async_show_form(
            step_id="optimum", errors=errors, data_schema=vol.Schema(schema)
        )

    def cloud_water_heater(self):
        """The Evohome cloud water heater, when exactly one is loaded."""
        found = [
            st.entity_id
            for st in self.hass.states.async_all("water_heater")
            if isinstance(st.attributes.get("status"), dict)
            and "state_status" in st.attributes["status"]
        ]
        return found[0] if len(found) == 1 else None

    async def async_step_scorecard(self, user_input=None):
        """Optional black globe thermometer for the daily scorecard; evidence only."""
        self.current = effective_config(self.config_entry)
        old = self.current.get("scorecard") or {}
        rooms = {
            room_id: (spec.get("config") or {}).get("name") or room_id
            for room_id, spec in ((self.current.get("control") or {}).get("rooms") or {}).items()
        }
        errors = {}
        if user_input is not None:
            globe = user_input.get("globe_entity") or None
            room = user_input.get("globe_room") or None
            state = self.hass.states.get(globe) if globe else None
            if globe and (
                not globe.startswith("sensor.")
                or state is None
                or state.attributes.get("device_class") != "temperature"
                or self.invalid_sources([globe])
                or room not in rooms
            ):
                errors["base"] = "invalid_globe"
            else:
                card = {"globe_entity": globe, "globe_room": room} if globe else {}
                return self.async_create_entry(title=NAME, data={**self.current, "scorecard": card})
        schema = {
            optional("globe_entity", {"globe_entity": old.get("globe_entity")}): (
                selector.EntitySelector(
                    selector.EntitySelectorConfig(domain=["sensor"], device_class=["temperature"])
                )
            ),
            optional("globe_room", {"globe_room": old.get("globe_room")}): (
                selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=[{"value": k, "label": v} for k, v in rooms.items()],
                        mode=selector.SelectSelectorMode.DROPDOWN,
                    )
                )
            ),
        }
        return self.async_show_form(
            step_id="scorecard", errors=errors, data_schema=vol.Schema(schema)
        )

    async def async_step_energy(self, user_input=None):
        """Explicit meter selection; an empty form disables energy evidence."""
        self.current = effective_config(self.config_entry)
        old = self.current.get("energy") or {}
        meters = old.get("meters") or []
        errors = {}
        if user_input is not None:
            selected = []
            for index in range(1, MAX_METERS + 1):
                entity = user_input.get(f"meter_{index}_entity")
                if not entity:
                    continue
                state = self.hass.states.get(entity)
                if (
                    not entity.startswith("sensor.")
                    or state is None
                    or state.attributes.get("device_class") not in ("energy", "gas")
                ):
                    errors["base"] = "invalid_energy_meter"
                    break
                selected.append(
                    {
                        "entity": entity,
                        "kind": user_input.get(f"meter_{index}_kind", "fuel_input"),
                        "unit": user_input.get(f"meter_{index}_unit") or None,
                        "calorific_value_mj_m3": user_input["calorific_value_mj_m3"],
                        "volume_correction": user_input["volume_correction"],
                    }
                )
            if not errors and len({m["entity"] for m in selected}) != len(selected):
                errors["base"] = "duplicate_energy_meter"
            billing = user_input.get("billing_meter") or None
            if billing and not errors:
                state = self.hass.states.get(billing)
                if (
                    not billing.startswith("sensor.")
                    or state is None
                    or state.attributes.get("device_class") not in ("energy", "gas")
                    or billing in {m["entity"] for m in selected}
                ):
                    errors["base"] = "invalid_energy_meter"
            if not errors:
                energy = {"meters": selected} if selected else {}
                if billing:
                    energy["billing_meter"] = billing
                return self.async_create_entry(title=NAME, data={**self.current, "energy": energy})
        schema = {}
        for index in range(1, MAX_METERS + 1):
            meter = meters[index - 1] if index <= len(meters) else {}
            key = f"meter_{index}_entity"
            schema[optional(key, {key: meter.get("entity")})] = selector.EntitySelector(
                selector.EntitySelectorConfig(domain=["sensor"], device_class=["energy", "gas"])
            )
            schema[vol.Optional(f"meter_{index}_kind", default=meter.get("kind", "fuel_input"))] = (
                selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=list(KINDS), translation_key="energy_meter_kind"
                    )
                )
            )
            unit_key = f"meter_{index}_unit"
            schema[optional(unit_key, {unit_key: meter.get("unit")})] = selector.SelectSelector(
                selector.SelectSelectorConfig(options=list(UNITS))
            )
        schema[optional("billing_meter", {"billing_meter": old.get("billing_meter")})] = (
            selector.EntitySelector(
                selector.EntitySelectorConfig(domain=["sensor"], device_class=["energy", "gas"])
            )
        )
        first = meters[0] if meters else {}
        schema.update(
            dict(
                (
                    number_field(
                        "calorific_value_mj_m3", first, DEFAULT_CALORIFIC_MJ_M3, 30.0, 50.0
                    ),
                    number_field("volume_correction", first, DEFAULT_VOLUME_CORRECTION, 0.9, 1.1),
                )
            )
        )
        return self.async_show_form(step_id="energy", errors=errors, data_schema=vol.Schema(schema))
