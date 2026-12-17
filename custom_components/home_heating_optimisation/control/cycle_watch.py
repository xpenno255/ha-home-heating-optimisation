"""Passive Evohome relay and boiler observation, independent of actuator ownership."""

import logging
import math
from collections.abc import Mapping
from datetime import datetime, timedelta

from homeassistant.core import callback
from homeassistant.helpers.event import async_track_state_change_event, async_track_time_interval
from homeassistant.util import dt as dt_util

from .boiler.core.cycles import CallHistory, Circulation, Reading

_LOGGER = logging.getLogger(__name__)


def discover(hass):
    """Use only an unambiguous RAMSES controller schema and its BDR active states."""
    schemas = [
        s.attributes["working_schema"]
        for s in hass.states.async_all("sensor")
        if isinstance(s.attributes.get("working_schema"), Mapping)
        and isinstance(s.attributes["working_schema"].get("system"), Mapping)
        and s.attributes["working_schema"].get("system", {}).get("appliance_control")
        and s.state not in ("unavailable", "unknown")
    ]
    if len(schemas) != 1:
        return {}
    schema = schemas[0]
    valves = schema.get("stored_hotwater")
    if not isinstance(valves, Mapping):
        return {}
    roles = {
        "call": schema["system"]["appliance_control"],
        "heating": valves.get("heating_valve"),
        "water": valves.get("hotwater_valve"),
    }
    binary = hass.states.async_all("binary_sensor")
    active = [s for s in binary if s.entity_id.endswith("_active")]
    ids = {}
    for role, device in roles.items():
        if not isinstance(device, str) or not device or list(roles.values()).count(device) != 1:
            continue
        matches = [s.entity_id for s in active if s.attributes.get("id") == device]
        if len(matches) == 1:
            ids[role] = matches[0]
            status = [
                s.entity_id
                for s in binary
                if s.attributes.get("id") == device and s.entity_id.endswith("_status")
            ]
            if len(status) == 1:
                ids[role + "_status"] = status[0]
    return ids


class CycleWatch:
    def __init__(self, hass, journal):
        self.hass = hass
        self.journal = journal
        self.calls = CallHistory()
        self.circulation = Circulation()
        self.sources = {}
        self.reading = None
        self._unsub = None
        self._timer = None
        self._discover_at = None
        self._sampled = None

    def start(self, config):
        self.config = config
        self._timer = async_track_time_interval(self.hass, self._tick, timedelta(seconds=10))
        self._tick(dt_util.utcnow())

    @callback
    def stop(self):
        for unsub in (self._timer, self._unsub):
            if unsub:
                unsub()
        self._timer = self._unsub = None

    def _bind(self):
        sources = discover(self.hass)
        for role, key in (
            ("power", "burner_power_entity"),
            ("flow", "current_flow_entity"),
            ("target", "flow_setpoint_entity"),
            ("call", "boiler_relay_entity"),
        ):
            if self.config.get(key) and role not in sources:
                sources[role] = self.config[key]
        if sources == self.sources:
            return
        if self._unsub:
            self._unsub()
        self.sources = sources
        self.calls = CallHistory()
        self.circulation.reset()
        self._unsub = (
            async_track_state_change_event(self.hass, list(sources.values()), self._changed)
            if sources
            else None
        )

    @callback
    def _changed(self, event):
        self._tick(dt_util.utcnow())

    def _state(self, key, now):
        entity = self.sources.get(key)
        state = self.hass.states.get(entity) if entity else None
        if not state or state.attributes.get("restored"):
            return None
        # RAMSES can leave a valve off for hours with no change to its state.
        # Prefer the device heartbeat when one is provided.
        reported = state.last_reported
        if status_id := self.sources.get(key + "_status"):
            status = self.hass.states.get(status_id)
            if not status or status.state != "on" or status.attributes.get("is_stale"):
                return None
            seen = status.attributes.get("last_seen")
            if isinstance(seen, str):
                try:
                    last = datetime.fromisoformat(seen)
                    if last.tzinfo:
                        reported = max(last, reported)
                except ValueError:
                    pass
        limit = timedelta(minutes=3 if key == "flow" else 120)
        if not timedelta() <= now - reported <= limit:
            return None
        if key in ("call", "heating", "water"):
            return {"on": True, "off": False}.get(state.state)
        try:
            value = float(state.state)
        except TypeError, ValueError:
            return None
        if not math.isfinite(value):
            return None
        if key == "power":
            return value > 0 if 0 <= value <= 100 else None
        return value if state.attributes.get("unit_of_measurement") == "°C" else None

    @callback
    def _tick(self, now):
        if self._timer is None:
            return
        try:
            if self._discover_at is None or now >= self._discover_at:
                self._discover_at = now + timedelta(minutes=5)
                self._bind()
            if self._sampled and not timedelta() <= now - self._sampled <= timedelta(seconds=30):
                self.calls = CallHistory()
                self.circulation.reset()
            r = Reading(
                *(
                    self._state(k, now)
                    for k in ("call", "heating", "water", "power", "flow", "target")
                )
            )
            self._sampled = now
            self.reading = r
            self.calls.observe(now, r.call, r.water)
            event = self.circulation.observe(now, r)
            if event:
                self.journal("circulation", "boiler", event)
        except Exception:
            self.reading = self._sampled = None
            self.calls = CallHistory()
            self.circulation.reset()
            _LOGGER.debug("Shadow cycle observation unavailable", exc_info=True)

    def estimate(self, now):
        if self._sampled and timedelta() <= now - self._sampled <= timedelta(seconds=30):
            return self.calls.estimate(now)
        return None

    def report(self):
        r = self.reading
        return {
            **self.circulation.report(),
            "sources": self.sources.copy(),
            "sampled_at": self._sampled.isoformat() if self._sampled else None,
            "relay_ready": bool(r and r.call is not None and r.water is not None),
            "circulation_ready": bool(r and None not in (r.heating, r.water, r.flame)),
            "flow_available": bool(r and r.flow is not None),
        }
