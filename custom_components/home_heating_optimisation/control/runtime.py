"""Own both engines and gate every actuator write against live ownership."""

import asyncio
import logging
from dataclasses import asdict
from datetime import timedelta

from homeassistant.components import persistent_notification as pn
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import EVENT_HOMEASSISTANT_FINAL_WRITE
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util

from ..const import DOMAIN
from ..dhw.policy import dhw_config, usable
from ..optimum.learning import DEFAULT_COAST_UP_K
from ..optimum.preheat import PreheatRoom
from ..optimum.preheat_policy import preheat_config
from ..stopping import async_listen_stop
from .at_home import AtHome
from .away import AwayTracker, away_config
from .boiler.coordinator import BFCCoordinator
from .boiler.core.warmup import overdrive_k
from .boiler.dhw_policy import dhw_boiler_config
from .boiler.hub import BoilerFlowHub
from .boiler.warmup_policy import warmup_config
from .comfort.const import CONF_RUN_INTERVAL
from .comfort.coordinator import AIR_QUIET, OTCoordinator
from .comfort.hub import OTHubData
from .cycle_watch import CycleWatch
from .gentle_watch import GentleWatch
from .realfeel import RealFeelTracker, realfeel_config
from .sensor_watch import stale_limit
from .spread import CALLING_DEMAND, Spread, SpreadInputs, SpreadRoom
from .store import ControlStore
from .system_mode import SystemModeGate

_LOGGER = logging.getLogger(__name__)
STORED_LIMIT = "gentle_stored_limit"  # in the settings, and the repair about it

# How long a user-facing service waits for a coordinator refresh before returning.
# The refresh itself keeps running; only the wait is bounded.
REFRESH_WAIT_TIMEOUT = 30.0

LEGACY = ("ot_thermostat_control", "boiler_flow_control")
ROOM_SENSORS = {
    "state": None,
    "target_ot": "°C",
    "air_setpoint": "°C",
    "air_temp": "°C",
    "operative_temp": "°C",
    "would_write": "°C",
    "schedule_setpoint": "°C",
    "offset_final": "K",
    "flow_temp_used": "°C",
}
# Every supported service that can change the DHW target. Mode, boost and on/off
# changes leave the target alone; an active manual override is checked separately.
DHW_SERVICES = {
    "ramses_cc.set_dhw_params",
    "ramses_cc.reset_dhw_params",
    "water_heater.set_temperature",
}
BOILER_SENSORS = {
    "mode": None,
    "flow_setpoint": "°C",
    "dhw_status": None,
    "cycling_status": None,
    "cycles_10min": None,
    "return_temperature_used": "°C",
    "burner_power": "%",
}


def _service_data(value):
    """A service call's data and target as one dict, or None when they cannot be read.

    Either may be a template for the whole mapping, which says nothing about its contents.
    """
    parts = [value.get("data") or {}, value.get("target") or {}]
    if not all(isinstance(part, dict) for part in parts):
        return None
    return {**parts[0], **parts[1]}


class Controls:
    def __init__(self, hass, entry, heating):
        self.hass, self.entry, self.heating = hass, entry, heating
        self.config = heating.config.get("control")
        self.rooms = {}
        self.hub = None
        self.boiler = None
        self.away = None
        self.realfeel = None
        self.spread = Spread()
        self.cycle_watch = CycleWatch(hass, self.journal_event)
        self.gentle = GentleWatch(hass, self)
        self.at_home = AtHome(self)
        self.closed = False
        self.ready = False
        self.lock = asyncio.Lock()
        self.stores = []
        self.settings = ControlStore(hass, entry.entry_id + ".settings")
        self.status = "not_imported"
        self.entities = {}
        self.system_mode = SystemModeGate(hass)
        # Per automation or script: its configuration and which targets it may write.
        self._scanned = {}

    def passive_reason(self, now=None):
        """Why the integration must stand down (the Evohome controller is away or off), or None.

        The one answer every part asks: the room policy, the boiler, the pre-heat planner,
        hot water and the scorecard. A change of status is journalled once, wherever it is
        first noticed.
        """
        reason = self.system_mode.check(now)
        changes = self.system_mode.take_changes()
        if changes and self.settings.ready:
            self.settings.set("system_mode", self.system_mode.snapshot())
            self.hass.async_create_task(self._save_settings(), "hho save system mode")
        for kind, mode, at in changes:
            self.journal_event(
                "mode_change",
                "system",
                {
                    "from": "normal" if kind == "passive" else "passive",
                    "to": "passive" if kind == "passive" else "normal",
                    "system_mode": mode,
                    "outcome": "applied",
                },
                origin="source",
            )
        return reason

    async def _save_settings(self):
        try:
            await self.settings.async_save()
        except Exception:  # noqa: BLE001 - the store fails closed; logged, never raised here
            _LOGGER.warning("Could not save the Evohome away/off status", exc_info=True)

    def registry_id(self, scope, key, domain="sensor"):
        registry = er.async_get(self.hass)
        entity = registry.async_get_or_create(
            domain,
            DOMAIN,
            f"{self.entry.entry_id}:control:{scope}:{key}",
            suggested_object_id=f"home_heating_optimisation_control_{scope}_{key}",
            config_entry=self.entry,
        )
        self.entities[(scope, key)] = entity.entity_id
        return entity.entity_id

    def wire_config(self):
        if not self.config:
            return
        cfg = self.heating.config
        cfg["dhw_active"] = self.registry_id("boiler", "dhw", "binary_sensor")
        cfg["boiler_decision_sensor"] = self.registry_id("boiler", "flow_setpoint")
        for room in cfg["rooms"]:
            scope = room["id"]
            if scope not in self.config["rooms"]:
                continue
            for key, field in (
                ("comfort_target_sensor", "target_ot"),
                ("corrected_air_target_sensor", "air_setpoint"),
                ("estimated_operative_sensor", "operative_temp"),
                ("decision_sensor", "state"),
            ):
                room[key] = self.registry_id(scope, field)
        self.config["hub"]["dhw_active_entity"] = cfg["dhw_active"]

    async def store(self, scope, seed=None):
        store = ControlStore(self.hass, self.entry.entry_id + "." + scope, seed)
        await store.async_load()
        self.stores.append(store)
        return store

    async def initialise(self):
        if not self.config:
            return
        if self.config.get("schema") != 1:
            raise ValueError("Unsupported control import")
        await self.settings.async_load()
        self.system_mode.restore(self.settings.get("system_mode"))
        hub_store = await self.store("hub", self.config.get("hub_seed"))
        self.hub = OTHubData(store=hub_store)
        self.hub.load()
        self.hub.global_enabled = self.settings.get(
            "global_enabled", self.config.get("global_enabled", True)
        )
        self.hass.data[DOMAIN] = {
            "hub": {"config": self.config["hub"], "data": self.hub},
            "rooms": {},
        }
        self.away = AwayTracker(
            self.hass,
            await self.store("away"),
            lambda: away_config(self.heating.config),
            visitor=self._visitor_live,
        )
        self._realfeel_store = await self.store("realfeel")
        self.realfeel = RealFeelTracker(
            self._realfeel_store,
            lambda: realfeel_config(self.heating.config),
            self.reading,
        )
        boiler_spec = self.config["boiler"]
        boiler_config = dict(boiler_spec["config"])
        dhw = dhw_config(self.heating.config)
        if usable(dhw):
            # The scheduled water heater reports the controller's current cylinder target.
            boiler_config["cylinder_target_entity"] = dhw["water_heater_entity"]
        boiler_seed = dict(boiler_spec.get("seed", {}))
        boiler_seed.setdefault("enabled", boiler_spec.get("enabled", True))
        store = await self.store("boiler", boiler_seed)
        hub = BoilerFlowHub(store=store)
        hub.load()
        self.boiler = BFCCoordinator(
            self.hass,
            self.entry,
            store,
            hub,
            config=boiler_config,
            state_reader=self.heating.telemetry.get,
            write_guard=lambda: self.can_write("boiler"),
            journal=getattr(self.heating, "journal", None),
            target_pending=lambda: bool(getattr(self.heating.dhw, "uncertain", False)),
            warmup_config=lambda: warmup_config(self.heating.config),
            warmup_rooms=self.warmup_rooms,
            dhw_boiler_config=lambda: dhw_boiler_config(self.heating.config),
            dhw_elevated=lambda: (
                getattr(getattr(self.heating, "dhw", None), "status", None) == "elevated"
            ),
            preheat_config=lambda: preheat_config(self.heating.config),
            preheat_rooms=self.preheat_rooms,
            flow_floor=self.spread_flow_floor,
            passive_hint=self.passive_reason,
            gentle_hint=self.gentle.boiler_target,
            dhw_flow_hint=self.gentle.water_flow,
            dhw_unheard=self.gentle.water_unheard,
        )
        # Do not act while configuration and all entities are still restoring.
        self.boiler.override = "shadow"
        await self.boiler.async_config_entry_first_refresh()
        room_check = warmup_config(self.heating.config)["room_check_minutes"]
        for room_id, spec in self.config["rooms"].items():
            store = await self.store("room." + room_id, spec.get("seed"))
            c = OTCoordinator(
                self.hass,
                self.entry,
                store,
                config={**spec["config"], CONF_RUN_INTERVAL: room_check},
                state_reader=self.heating.telemetry.get,
                write_guard=lambda safe, rid=room_id: self.guard_reason(
                    rid, passive=False, safe=safe
                ),
                journal=getattr(self.heating, "journal", None),
                preheat_hint=lambda now, zone, goal, rid=room_id: self.preheat_hint(
                    rid, now, zone, goal
                ),
                preheat_push_hint=lambda rid=room_id: self.preheat_push(rid),
                overdrive_settings=lambda: warmup_config(self.heating.config),
                away_setback=self.away_setback,
                realfeel_hint=self.realfeel_gap,
                spread_hint=lambda now, rid=room_id: self.spread_lift(rid, now),
                cycle_hint=self.cycle_watch.estimate,
                gentle_hint=lambda rid=room_id: self.gentle.room_target(rid),
                gentle_holds=lambda rid=room_id: self.gentle.room_held(rid),
                gentle_until=lambda rid=room_id: self.gentle.room_until(rid),
                passive_hint=self.passive_reason,
                at_home_hint=self.at_home.covered,
                stale_limit=lambda: stale_limit(self.heating.config),
            )
            c.mode = "shadow"
            c.journal_room_id = room_id
            c.enabled = spec.get("enabled", True)
            c.occupancy_enabled = spec.get("occupancy_enabled", True)
            await c.async_load_geometry()
            self.rooms[room_id] = c
            self.hass.data[DOMAIN]["rooms"][c.room_id] = c
        for c in self.rooms.values():
            await c.async_config_entry_first_refresh()
        self.status = "shadow"

    def _visitor_live(self, now):
        dhw = getattr(self.heating, "dhw", None)
        try:
            return bool(dhw._visitor_live(now)) if dhw is not None else False
        except Exception:  # noqa: BLE001 - visitor state must never break a room cycle
            return False

    def away_setback(self, now):
        """``(setback K, status)`` from the away tracker, for the rooms."""
        away = self.away
        if away is None:
            return 0.0, "off"
        return away.step(now), away.status

    def realfeel_gap(self, now, outdoor):
        """``(K that "feels like" is below outdoor, most points)``, for the rooms."""
        tracker = self.realfeel
        if tracker is None:
            return None, 0
        if tracker.step(now, outdoor):
            self.hass.async_create_task(self._save_realfeel(), "hho_realfeel_save")
        return tracker.gap, realfeel_config(self.heating.config)["max_points"]

    async def _save_realfeel(self):
        try:
            await self._realfeel_store.async_save()
        except Exception:  # noqa: BLE001 - the next sample tries again
            _LOGGER.debug("Could not save the RealFeel samples", exc_info=True)

    def reading(self, entity_id):
        """A source as every controller reads it (see ``Telemetry.get``), or None."""
        return self.heating.telemetry.get(entity_id) if entity_id else None

    def _spread_rooms(self, exclude):
        rooms = []
        for room_id, c in self.rooms.items():
            d = c.data
            state = self.reading(c._config.get("primary_climate"))
            valve = state.attributes.get("heat_demand") if state is not None else None
            valve = float(valve) if isinstance(valve, (int, float)) and 0 <= valve <= 1 else None
            rated = (d.installed_output_dt50_w or 0.0) / 1000 if d else 0.0
            error = None
            if d and None not in (d.air_temp, d.air_setpoint):
                error = d.air_temp - d.air_setpoint
            eligible = bool(
                d
                and c.enabled
                and c.mode == "active"
                and room_id not in exclude
                and d.time_window_active
                and d.state == "active"
                and not d.preheating
            )
            braking = d is not None and d.brake_cap_k is not None
            # How far below the target it is being driven to, for a room under control:
            # its pre-heat goal while it pre-heats, else its air target.
            short = None
            counts = bool(
                d
                and c.enabled
                and c.mode == "active"
                and room_id not in exclude
                and d.state in ("active", "preheat")
            )
            if counts and d.air_temp is not None:
                goal = d.preheat_setpoint if d.preheating else d.air_setpoint
                short = None if goal is None else goal - d.air_temp
            rooms.append(SpreadRoom(room_id, error, valve, rated, eligible, short, braking))
        return rooms

    def spread_lift(self, room_id, now):
        """``(lift K or None, mode)`` for one room from the house's heat spreading."""
        spread = self.spread
        if spread.due(now):
            cfg = warmup_config(self.heating.config)
            mode = cfg["spread_mode"]
            bd = self.boiler.data if self.boiler else None
            relay = bd.aggregate_heat_demand if bd is not None else None
            heating = bd is not None and bd.mode == "heating" and not bd.dhw_active
            inputs = SpreadInputs(
                calling=bool(heating and relay is not None and relay >= CALLING_DEMAND * 100),
                # No floor while the boiler is busy with hot water or not heating at all.
                relay_demand=relay if heating else None,
                outdoor=bd.outdoor_temp if bd is not None else None,
                capacity_kw=cfg["spread_capacity_kw"],
                max_k=cfg["spread_max_k"],
                floor_at_5c=cfg["spread_floor_pct"],
                valve_pct=cfg["spread_valve_pct"],
                steer_max_k=cfg["spread_steer_max_k"],
            )
            rooms = self._spread_rooms(set(cfg["spread_exclude"])) if mode != "off" else []
            if spread.step(now, mode, rooms, inputs):
                self._spread_journal()
        return spread.lift(room_id), spread.mode

    def spread_flow_floor(self):
        """The flow target to keep while heat is being spread into too few radiators.

        Only while less than the engage level of capacity is open: that is when a burn
        stops at a low flow target after a minute. Once the valves have opened, the
        weather curve is left to set the flow.
        """
        if not self.spread.engaged_active:
            return None
        cfg = warmup_config(self.heating.config)
        capacity = self.spread.info.get("open_capacity_kw")
        if capacity is None or capacity >= cfg["spread_capacity_kw"]:
            return None
        flow = cfg["spread_flow_c"]
        return flow if flow and flow > 0 else None

    def _spread_journal(self):
        journal = getattr(self.heating, "journal", None)
        if journal is None:
            return
        report = self.spread_report()
        journal.record(
            "warmup_boost",
            scope="system",
            data={
                "event": (
                    "spread_released"
                    if not report["engaged"]
                    else ("spread_yielding" if report["yielding"] else "spread")
                ),
                **{k: v for k, v in report.items() if k not in ("since",)},
                "outcome": report["mode"],
            },
        )

    def spread_report(self):
        return self.spread.report({rid: c.room_name for rid, c in self.rooms.items()})

    def conflicts(self):
        # A loaded legacy controller is a potential writer even if currently shadow.
        return [
            e.entry_id
            for domain in LEGACY
            for e in self.hass.config_entries.async_entries(domain)
            if e.disabled_by is None or e.state not in (ConfigEntryState.NOT_LOADED,)
        ]

    def guard_reason(self, scope, *, passive=True, safe=False):
        """Why this actuator may not be written (or a mode activated), or None.

        ``passive`` adds the Evohome away/off stand-down. The actuators' own write gate and a
        mode change leave it out: the room policy and the boiler handle it themselves, so
        that a held override can still be released and a held setting restored. ``safe`` is
        for a room's release and its open-window setback, which are right whatever the room
        reads: they need the thermostat, not the room sensor, the survey or the schedule.

        Asking changes nothing: this runs for every status attribute as well as every write.
        """
        if not self.ready or self.closed:
            return "control setup or shutdown in progress"
        if not self.settings.ready or any(not s.ready for s in self.stores):
            return "control storage unavailable"
        if self.settings.get("ownership") != "ready":
            return "complete legacy handover first"
        if self.conflicts():
            return "legacy controllers are still enabled"
        if self.automation_conflicts(scope):
            return "an enabled automation or running script may write this actuator"
        if passive and (reason := self.passive_reason()):
            return reason
        if scope != "boiler":
            c = self.rooms[scope]
            if c.geometry is None and not safe:
                return "room survey unavailable"
            now = dt_util.utcnow()
            st = c._state(c._config.get("primary_climate"))
            if (
                st is None
                or st.state in ("unavailable", "unknown")
                or not timedelta(0) <= now - st.last_reported <= AIR_QUIET
            ):
                return "thermostat missing or stale"
            if safe:
                return None
            air, air_source = c._air_temperature(c.geometry, [])
            if air is None:
                return "room temperature unavailable"
            air_entity = air_source.removesuffix(".current_temperature")
            # Past the sensor watch's limit the thermostat has already taken over. Before it,
            # a quiet sensor is still the room's while the thermostat bears its reading out.
            if not self.device_reported(c, air_entity, now) and not c.quiet_reading_holds(
                air, air_source
            ):
                return "room temperature stale"
            if c._schedule(record=False).schedule_setpoint is None:
                return "schedule unavailable"
        return None

    def automation_conflicts(self, scope):
        """Conservatively inspect loaded automation/script actions for competing writes."""
        target = (
            self.boiler._config.get("flow_setpoint_entity")
            if scope == "boiler"
            else self.rooms[scope]._config.get("primary_climate")
        )
        services = (
            {"number.set_value"}
            if scope == "boiler"
            else {"climate.set_temperature", "ramses_cc.set_zone_mode"}
        )

        def writes(value):
            if isinstance(value, list):
                return any(writes(v) for v in value)
            if not isinstance(value, dict):
                return False
            service = value.get("action", value.get("service"))
            if isinstance(service, str) and service in services:
                data = _service_data(value)
                if data is None:
                    return True  # it may well be ours: a conflict, not an error
                entities = data.get("entity_id")
                if (
                    entities is None
                    or target in (entities if isinstance(entities, list) else [entities])
                    or (isinstance(entities, str) and "{{" in entities)
                ):
                    return True
            return any(writes(v) for v in value.values() if isinstance(v, (dict, list)))

        found = []
        for domain in ("automation", "script"):
            component = self.hass.data.get(domain)
            for entity in getattr(component, "entities", []):
                if not entity.is_on:
                    continue
                # A configuration object is replaced, never edited, when it is reloaded, so
                # the answer for one stands as long as the object does.
                config = getattr(entity, "raw_config", None)
                known = self._scanned.get(entity.entity_id)
                if known is None or known[0] is not config:
                    known = self._scanned[entity.entity_id] = (config, {})
                if target not in known[1]:
                    known[1][target] = writes(config)
                if known[1][target]:
                    found.append(entity.entity_id)
        return found

    def dhw_guard_reason(self, entity, restore=False, release=False):
        """Separate DHW gate; never routed through the boiler-flow or room checks.

        Restoring an owned temporary target only needs the integration running. ``release``
        (handing an override of ours back to the schedule) is allowed while the Evohome
        controller is in away or off; raising or stopping anything is not.
        """
        if self.closed:
            return "control shutdown in progress"
        if restore:
            return None
        if not self.ready:
            return "control setup or shutdown in progress"
        if not self.settings.ready:
            return "control storage unavailable"
        if self.settings.get("ownership") != "ready":
            return "complete legacy handover first"
        if self.conflicts():
            return "legacy controllers are still enabled"
        if self.dhw_automation_conflicts(entity):
            return "an enabled automation or script may change the DHW target"
        # A raised target is put back (restore above); nothing new is raised meanwhile.
        return None if release else self.passive_reason()

    def dhw_automation_conflicts(self, entity):
        """Loaded automations/scripts whose actions may change the water heater's target."""
        registry = er.async_get(self.hass)
        registered = registry.async_get(entity)
        device = registered.device_id if registered else None

        def names(value):
            if isinstance(value, str):
                return [value]
            return [v for v in value if isinstance(v, str)] if isinstance(value, list) else []

        def targets(entities):
            return any(
                "{{" in e or er.async_resolve_entity_id(registry, e) == entity
                for e in names(entities)
            )

        def writes(value):
            if isinstance(value, list):
                return any(writes(v) for v in value)
            if not isinstance(value, dict):
                return False
            service = value.get("action", value.get("service"))
            if isinstance(service, str) and service in DHW_SERVICES:
                data = _service_data(value)
                if data is None:
                    return True
                if data.get("entity_id") is None and data.get("device_id") is None:
                    return True
                if targets(data.get("entity_id")) or (
                    device and device in names(data.get("device_id"))
                ):
                    return True
            kind = value.get("type")
            if (
                value.get("domain") in ("water_heater", "ramses_cc")
                and isinstance(kind, str)
                and ("temperature" in kind or "param" in kind)
            ):
                # Device actions name the entity by registry id.
                if targets(value.get("entity_id")) or (device and value.get("device_id") == device):
                    return True
            return any(writes(v) for v in value.values() if isinstance(v, (dict, list)))

        found = []
        for domain in ("automation", "script"):
            component = self.hass.data.get(domain)
            for item in getattr(component, "entities", []):
                if item.is_on and writes(getattr(item, "raw_config", {})):
                    found.append(item.entity_id)
        return found

    def device_reported(self, c, entity_id, now):
        """The entity, or another entity on its device, reported in the last 30 minutes.

        Battery sensors that only report on change stay silent while a room is steady;
        a recent humidity or battery report shows the device is still alive, so its
        unchanged temperature is current."""
        limit = AIR_QUIET

        def fresh(eid):
            st = c._state(eid)
            return (
                st is not None
                and st.state not in ("unavailable", "unknown")
                and timedelta(0) <= now - st.last_reported <= limit
            )

        if fresh(entity_id):
            return True
        if c._state(entity_id) is None:
            return False
        registry = er.async_get(self.hass)
        entry = registry.async_get(entity_id)
        if entry is None or entry.device_id is None:
            return False
        return any(
            fresh(sibling.entity_id)
            for sibling in er.async_entries_for_device(registry, entry.device_id)
            if sibling.entity_id != entity_id
        )

    def can_write(self, scope):
        return self.guard_reason(scope, passive=False) is None

    async def start(self):
        if not self.config:
            return
        self.hub.restore_complete = True
        self.entry.async_on_unload(
            async_listen_stop(self.hass, self._flush, EVENT_HOMEASSISTANT_FINAL_WRITE)
        )
        self.cycle_watch.start(self.config["boiler"]["config"])
        self.gentle.restore(self.settings.get("gentle_memory"))
        self.gentle.deep_cold = self.settings.get("gentle_deep_cold") is True
        self.gentle.nights = self.settings.get("gentle_nights") is True
        self.gentle.tell()  # its switch may be there already
        self.gentle.stored.restore(self.settings.get(STORED_LIMIT))
        self.gentle.start()
        for c in self.rooms.values():
            c.mark_restore_complete()
        for subscribe in (
            self.boiler.async_subscribe_heating_active,
            self.boiler.async_subscribe_burns,
            self.boiler.async_subscribe_dhw,
        ):
            unsub = subscribe()
            if unsub:
                self.entry.async_on_unload(unsub)
        for scope, c in [("boiler", self.boiler), *self.rooms.items()]:
            for key in (
                "enabled",
                "occupancy_enabled",
                "at_home_enabled",
                "sensor_match_enabled",
                "predictive_maintenance_enabled",
                "predictive_braking_enabled",
            ):
                value = self.settings.get("flags", {}).get(f"{scope}:{key}")
                if value is not None and hasattr(c, key):
                    setattr(c, key, value)
        self.at_home.start()
        await self.at_home.step(dt_util.utcnow())
        self.ready = True
        # Only persisted, completed ownership can restore active modes.
        if self.settings.get("ownership") == "ready" and not self.conflicts():
            for scope, mode in self.settings.get("modes", {}).items():
                if scope == "boiler":
                    self.boiler.override = mode
                elif scope == "gentle":
                    if self.gentle.cfg["mode"] != "off":
                        self.gentle.set_mode(mode)
                elif scope in self.rooms:
                    self.rooms[scope].mode = mode
        await self.refresh()

    async def refresh(self):
        if self.boiler:
            await self._bounded_refresh(self.boiler, "boiler")
        for scope, c in self.rooms.items():
            await self._bounded_refresh(c, scope)

    async def _bounded_refresh(self, coordinator, scope):
        """Refresh without letting a wedged cycle hang the caller.

        The refresh continues in the background (shielded) so a slow actuator is
        still bounded by the coordinator's own timeouts; the caller stops waiting.
        """
        task = self.hass.async_create_task(coordinator.async_refresh())
        try:
            await asyncio.wait_for(asyncio.shield(task), REFRESH_WAIT_TIMEOUT)
        except TimeoutError:
            _LOGGER.warning(
                "%s: refresh did not complete within %.0f s; continuing without waiting",
                scope,
                REFRESH_WAIT_TIMEOUT,
            )

    async def set_gentle_mode(self, mode):
        """Gentle heating's own mode. Active still waits while the boiler is not in auto."""
        async with self.lock:
            if mode not in ("shadow", "active"):
                raise ServiceValidationError("Unknown controller or mode")
            cfg = self.gentle.cfg
            if mode == "active":
                if cfg["mode"] == "off" or not cfg["cap_entity"] or not cfg["pump_entity"]:
                    raise ServiceValidationError(
                        "Set up gentle heating in the options first, with the boiler's pump and "
                        "power limit"
                    )
                if reason := self.guard_reason("boiler", passive=False):
                    raise ServiceValidationError(reason)
            previous = self.gentle.mode
            self.settings.set("modes", {**self.settings.get("modes", {}), "gentle": mode})
            await self.settings.async_save()
            self.gentle.set_mode(mode)
            self._clear_gentle_problem()
            self.journal_event(
                "mode_change",
                "boiler",
                {"what": "gentle", "from": previous, "to": mode, "outcome": "applied"},
                origin="user",
            )

    async def _keep_choice(self, key, allowed):
        """Save the choice; True only when the file reads back with it."""
        self.settings.set(key, allowed)
        try:
            return await self.settings.async_save(verify=(key,))
        except Exception:  # noqa: BLE001 - the caller tells the user
            return False

    async def set_gentle_deep_cold(self, allowed):
        """Whether gentle heating may go over its usual water and power in deep cold."""
        await self._set_gentle_choice("deep_cold", "Deep cold", allowed)

    async def set_gentle_nights(self, allowed):
        """Whether gentle heating holds the rooms through the night."""
        await self._set_gentle_choice("nights", "Gentle heating at night", allowed)

    async def _set_gentle_choice(self, name, label, allowed):
        async with self.lock:
            key, previous = f"gentle_{name}", getattr(self.gentle, name)
            kept = await self._keep_choice(key, allowed)
            if allowed and not kept:
                # The file may hold either answer now, so the old one is written back.
                undone = await self._keep_choice(key, previous)
                now = "on" if previous else "off"
                problem = f"{label} stays {now}: the change could not be saved"
                if not undone:
                    problem += f", and after a restart it may not be {now}"
                raise HomeAssistantError(problem)
            setattr(self.gentle, name, allowed)
            self.gentle.tell()
            self.journal_event(
                "mode_change",
                "boiler",
                {
                    "what": key,
                    "from": "on" if previous else "off",
                    "to": "on" if allowed else "off",
                    "outcome": "applied",
                },
                origin="user",
            )
            if not kept:
                raise HomeAssistantError(
                    f"{label} is off, but that could not be saved: a restart may turn it on again"
                )

    def _clear_gentle_problem(self):
        ir.async_delete_issue(self.hass, DOMAIN, "gentle_heating_stopped")
        pn.async_dismiss(self.hass, f"{DOMAIN}_gentle_heating")

    def gentle_failed(self, fault):
        """Gentle heating met a fault: conventional control goes on, and the user is told."""
        self.gentle.mode = "shadow"
        self.settings.set("modes", {**self.settings.get("modes", {}), "gentle": "shadow"})
        self.hass.async_create_task(self._save_settings(), "hho save gentle mode")
        why = fault.replace("_", " ")
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            "gentle_heating_stopped",
            is_fixable=False,
            is_persistent=True,
            severity=ir.IssueSeverity.WARNING,
            translation_key="gentle_heating_stopped",
            translation_placeholders={"reason": why},
        )
        pn.async_create(
            self.hass,
            f"Gentle heating stopped itself: {why}. Normal control has taken over and the "
            "house is still being heated. Choose Active for gentle heating to try it again.",
            title="Heating: back to normal control",
            notification_id=f"{DOMAIN}_gentle_heating",
        )

    def gentle_stored_limit(self, held):
        """The boiler's stored power limit cannot be put back, or (None) it is as it was."""
        if held is None:
            ir.async_delete_issue(self.hass, DOMAIN, STORED_LIMIT)
            return
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            STORED_LIMIT,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=STORED_LIMIT,
            translation_placeholders={
                "entity": held["entity"],
                "back": f"{held['back']:g}",
                "to": f"{held['to']:g}",
            },
        )

    async def gentle_save_limit(self, held) -> bool:
        """Note what must be put back; whether it is on disk, for only then may it be raised."""
        if not self.settings.ready:
            return False
        self.settings.set(STORED_LIMIT, held)
        try:
            return await self.settings.async_save(verify=(STORED_LIMIT,))
        except Exception:  # noqa: BLE001 - the caller does without
            _LOGGER.warning("Could not save the boiler's stored power limit", exc_info=True)
            return False

    def gentle_remember(self):
        """Keep what a restart needs, whenever the phase changes."""
        if not self.settings.ready:
            return
        at = self.gentle.last_burn_at
        memory = {
            "aim": self.gentle.aim,
            "last_burn_at": at.isoformat() if at else None,
            "cold_at": self.gentle.cold_at.isoformat() if self.gentle.cold_at else None,
            "warmups": self.gentle.lessons,
            "holding": self.gentle.holding,
            "water": self.gentle.water_memory(),
        }
        if memory != self.settings.get("gentle_memory"):
            self.settings.set("gentle_memory", memory)
            self.hass.async_create_task(self._save_settings(), "hho save gentle heating")

    async def set_mode(self, scope, mode):
        async with self.lock:
            allowed = ("shadow", "auto", "hold") if scope == "boiler" else ("shadow", "active")
            if scope != "boiler" and scope not in self.rooms or mode not in allowed:
                raise ServiceValidationError("Unknown controller or mode")
            if mode in ("active", "auto") and (reason := self.guard_reason(scope, passive=False)):
                raise ServiceValidationError(reason)
            modes = dict(self.settings.get("modes", {}))
            modes[scope] = mode
            self.settings.set("modes", modes)
            await self.settings.async_save()
            c = self.boiler if scope == "boiler" else self.rooms[scope]
            previous = c.override if scope == "boiler" else c.mode
            if scope == "boiler":
                c.override = mode
            else:
                c.mode = mode
            self.journal_event(
                "mode_change",
                scope,
                {"from": previous, "to": mode, "outcome": "applied"},
                origin="user",
            )
            await self._bounded_refresh(c, scope)

    def journal_event(self, kind, scope, data, origin="controller"):
        """Record a control-level event; failures are logged and never propagate."""
        journal = getattr(self.heating, "journal", None)
        if journal is None:
            return None
        try:
            return journal.record(
                kind,
                room_id=None if scope in ("boiler", "system") else scope,
                scope=scope,
                origin=origin,
                data=data,
            )
        except Exception:  # noqa: BLE001
            return None

    def report(self):
        return {
            "status": "active"
            if self.boiler
            and (
                self.boiler.override == "auto"
                or any(c.mode == "active" for c in self.rooms.values())
            )
            else self.status,
            "ownership": self.settings.get("ownership", "unclaimed"),
            "legacy_conflicts": self.conflicts(),
            "boiler": asdict(self.boiler.data) if self.boiler and self.boiler.data else None,
            "rooms": {
                rid: {
                    **asdict(c.data),
                    "write_status": c.write_status,
                    "activation_block": self.guard_reason(rid),
                    # Empty: the zone's own heat demand is used.
                    "valve_sensors": self.heating.telemetry.valves.sources(
                        c._config.get("primary_climate")
                    ),
                }
                for rid, c in self.rooms.items()
                if c.data
            },
            "gateways": self.gateway_report(),
            "sensors": self.sensor_watch_report(),
            "dhw_schedule": self.dhw_report(),
            "dhw_cutoff": self.dhw_cutoff_report(),
            "optimum": self.optimum_report(),
            "warmup_boost": self.warmup_boost_report(),
            "away": self.away.report() if self.away else None,
            "realfeel": self.realfeel.report() if self.realfeel else None,
            "system_mode": self.system_mode.report(),
            "spread": self.spread_report(),
            "circulation": self.cycle_watch.report(),
            "gentle": self.gentle_report(),
        }

    def gentle_report(self):
        try:
            return self.gentle.report()
        except Exception as err:  # noqa: BLE001 - reporting must not break the report
            return {"status": "error", "last_error": f"{type(err).__name__}: {err}"}

    def dhw_report(self):
        schedule = getattr(self.heating, "dhw", None)
        if schedule is None:
            return {"status": "unconfigured"}
        try:
            return schedule.report()
        except Exception as err:  # noqa: BLE001 - reporting must not break the report
            return {"status": "error", "last_error": f"{type(err).__name__}: {err}"}

    def dhw_cutoff_report(self):
        cutoff = getattr(self.heating, "dhw_cutoff", None)
        if cutoff is None:
            return {"status": "unconfigured"}
        try:
            return cutoff.report()
        except Exception as err:  # noqa: BLE001 - reporting must not break the report
            return {"status": "error", "last_error": f"{type(err).__name__}: {err}"}

    def preheat_push(self, room_id, now=None):
        """Kelvin to add to this room's pre-heat target while it is behind its plan, else 0.

        Its shortfall to the goal, capped by the overdrive limit, ending within 0.3 K (see
        ``overdrive_k``). Only for an active pre-heat that is not yet done.
        """
        c = self.rooms.get(room_id)
        if self.boiler is None or c is None:
            return 0.0
        limit = self.boiler.overdrive_limit()
        room_limit = c.get_tunable("overdrive_limit") if hasattr(c, "get_tunable") else 0.0
        if room_limit and room_limit > 0:
            limit = room_limit
        if not limit:
            return 0.0
        now = now or dt_util.utcnow()
        try:
            room = None
            if self.preheat_hint(room_id, now)[0] == "active":
                room = self._preheat_room(room_id, c, now)
        except Exception:  # noqa: BLE001 - the plan must never break the room cycle
            _LOGGER.debug("pre-heat push unavailable for %s", room_id, exc_info=True)
            return 0.0
        if room is None or room.done or room.air_temp is None or not (room.behind_k or 0) > 0:
            return 0.0
        return overdrive_k(limit, room.goal - room.air_temp)

    def preheat_hint(self, room_id, now=None, zone=None, goal=None):
        """``(mode, plan)`` for a room: the optimum planner's pre-heat, resolved lazily.

        The planner is created after the controls, so it is looked up on every call. Plan is
        None, and mode ``off``, when pre-heat is off or the predictor is not running.
        """
        optimum = getattr(self.heating, "optimum", None)
        mode = getattr(optimum, "preheat_mode", "off")
        if optimum is None or mode == "off":
            return "off", None
        if zone is not None:
            optimum.update_goal(
                room_id,
                now,
                zone.next_switchpoint_at,
                zone.next_switchpoint_setpoint,
                goal,
                zone.schedule_setpoint,
            )
            if goal is None:
                return mode, None
        return mode, optimum.preheat(room_id, now, room_cycle=zone is not None)

    def preheat_rooms(self, now=None):
        """``PreheatRoom`` for every room warming under a plan right now (empty when none).

        For the boiler side: ``goal`` is the planned target, ``expected_temp`` where the room
        should be by now and ``behind_k`` how far under that it is (positive: behind plan).
        """
        now = now or dt_util.utcnow()
        found = (self._preheat_room(room_id, c, now) for room_id, c in self.rooms.items())
        return [room for room in found if room is not None]

    def _preheat_room(self, room_id, c, now):
        """``PreheatRoom`` for one room warming under a plan right now, else None."""
        mode, plan = self.preheat_hint(room_id, now)
        if plan is None or not plan.started:
            return None
        optimum = getattr(self.heating, "optimum", None)
        current = c.air_observed or c.data
        air = current.air_temp if current else None
        expected = plan.expected_at(now)
        fit = getattr(optimum, "fits", {}).get(room_id)
        coast = fit.coast_up_k if fit else DEFAULT_COAST_UP_K
        tolerance = optimum._tolerance()
        if plan.recovering:
            # Once stored heat failed to hold the room, aim back inside the
            # band even if it is still ahead of the original trajectory.
            coast = 0.0
            expected = plan.goal
            tolerance = plan.recovery_threshold(tolerance)
        return PreheatRoom(
            room_id=room_id,
            name=c.room_name,
            goal=plan.goal,
            commanded=c.data.preheat_setpoint if c.data and c.data.preheating else None,
            air_temp=air,
            expected_temp=expected,
            behind_k=None if air is None else round(expected - air, 2),
            started_at=plan.begin,
            switch_at=plan.switch_at,
            planned_minutes=plan.planned_minutes,
            done=air is not None and round(plan.goal - air, 4) <= tolerance + coast + 1e-9,
            coast_up_k=coast,
            output_kw=(
                c.data.installed_output_dt50_w / 1000
                if c.data and c.data.installed_output_dt50_w
                else None
            ),
        )

    def warmup_rooms(self):
        """``[(climate, output W, enabled, name, air temp, air target, in window)]`` for the
        warm-up boost and catch-up."""
        return [
            (
                c._config.get("primary_climate"),
                c.data.installed_output_dt50_w if c.data else None,
                c.enabled,
                c.room_name,
                c.data.air_temp if c.data else None,
                (
                    c.data.preheat_setpoint
                    if c.data and c.data.preheating
                    else (c.data.air_setpoint if c.data else None)
                ),
                bool(c.data and c.data.time_window_active),
            )
            for c in self.rooms.values()
        ]

    def warmup_boost_report(self):
        boiler = self.boiler
        if boiler is None:
            return {"mode": "off"}
        try:
            return boiler.warmup_report()
        except Exception as err:  # noqa: BLE001 - reporting must not break the report
            return {"mode": "error", "last_error": f"{type(err).__name__}: {err}"}

    def optimum_report(self):
        optimum = getattr(self.heating, "optimum", None)
        if optimum is None:
            return {"status": "unconfigured"}
        try:
            return optimum.report()
        except Exception as err:  # noqa: BLE001 - reporting must not break the report
            return {"status": "error", "last_error": f"{type(err).__name__}: {err}"}

    def sensor_watch_report(self):
        watch = getattr(self.heating, "sensor_watch", None)
        if watch is None:
            return {"status": "unconfigured"}
        try:
            return watch.report()
        except Exception as err:  # noqa: BLE001 - monitoring must not break the report
            return {"status": "error", "last_error": f"{type(err).__name__}: {err}"}

    def gateway_report(self):
        monitor = getattr(self.heating, "gateways", None)
        if monitor is None:
            return {"status": "unconfigured"}
        try:
            return monitor.report()
        except Exception as err:  # noqa: BLE001 - monitoring must not break the report
            return {"status": "error", "last_error": f"{type(err).__name__}: {err}"}

    async def _flush(self, _event=None):
        """Write what the rooms and the house have learnt since their last save."""
        for save in [*(c.flush for c in self.rooms.values()), self.hub.async_save]:
            try:
                await save()
            except Exception:  # noqa: BLE001 - one store must not keep the others from saving
                _LOGGER.warning("Could not save room control data on stopping", exc_info=True)

    async def stop(self):
        first = not self.closed
        self.cycle_watch.stop()
        self.at_home.stop()
        if first:
            await self.gentle.hand_back()
        self.closed = True
        self.ready = False
        # Stop callbacks before cancelling in-flight updates; no later call may acquire ownership.
        for c in [self.boiler, *self.rooms.values()]:
            if c:
                await c.async_shutdown()
                async with c._cycle_lock:
                    pass
        # Once only: this also runs as an unload callback, when the entry may be starting anew.
        if first and self.config and self.hub is not None:
            await self._flush()
        if self.config:
            self.hass.data.pop(DOMAIN, None)
