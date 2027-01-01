"""How far a zone's radiator valves are really open.

ramses_cc publishes two different figures as a zone's ``heat_demand``. Up to 0.61.7 it is the
position of the zone's most open radiator valve. From 0.61.8 that position is converted to
what the Evohome screen shows: 30 % open or less reads 0, 54 % reads 18 %. HHO needs to know
whether a radiator takes water, and how much, so it reads the radiator valves themselves,
which ramses_cc reports as they are in every version, and takes the most open one.

Which valves belong to a zone is published by ramses_cc with its controller. A zone for which
that is not known, or that has no radiator valves, keeps its own figure.
"""

from __future__ import annotations

import logging
import math
import re
from datetime import timedelta

from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

LOGGER = logging.getLogger(__name__)
PLATFORM = "ramses_cc"
DEMAND = "heat_demand"
ZONE_ID = re.compile(r"(\d\d:\d{6})_([0-9A-F]{2})")
WARN_AFTER = timedelta(minutes=10)  # ramses_cc may take a while after a start


class RadiatorValves:
    """Puts the valves' own position in place of a RAMSES zone's heat demand."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self._valves = {}  # zone id -> its valves' device ids, as last published
        self._unfound = {}  # zone id -> since when its valves are not known
        self._warned = set()

    def corrected(self, state: State | None) -> State | None:
        """The state with the valves' position in it; the same object when nothing differs."""
        zone = self._zone(state)
        if zone is None:
            return state
        sensors = self._sensors(zone)
        self._note(zone, state, sensors)
        if not sensors:
            return state
        found = [s for s in map(self.hass.states.get, sensors) if s is not None]
        known = [value for s in found if (value := _fraction(s.state, s)) is not None]
        position = max(known, default=None)
        if state.domain == "climate":
            if _same(position, _fraction(state.attributes.get(DEMAND))):
                return state
            # Its other attributes are not the valves' affair, so it keeps its own times.
            return State(
                state.entity_id,
                state.state,
                {**state.attributes, DEMAND: position},
                last_changed=state.last_changed,
                last_reported=state.last_reported,
                last_updated=state.last_updated,
            )
        if _same(position, _fraction(state.state, state)):
            return state
        scale = 100 if state.attributes.get("unit_of_measurement") == "%" else 1
        times = [state, *found]
        return State(
            state.entity_id,
            STATE_UNKNOWN if position is None else str(round(position * scale, 4)),
            state.attributes,
            last_changed=max(s.last_changed for s in times),
            last_reported=max(s.last_reported for s in times),
            last_updated=max(s.last_updated for s in times),
        )

    def sources(self, entity_id: str | None) -> list[str]:
        """The valve sensors a zone is read from; empty when its own figure is used."""
        zone = self._zone(self.hass.states.get(entity_id or ""))
        return [] if zone is None else self._sensors(zone)

    def _zone(self, state):
        """The RAMSES zone whose demand this state carries, or None."""
        if (
            state is None
            or state.state == STATE_UNAVAILABLE
            or state.domain not in ("climate", "sensor")
        ):
            return None
        zone = state.attributes.get("id")
        if not isinstance(zone, str) or not ZONE_ID.fullmatch(zone):
            return None
        entry = er.async_get(self.hass).async_get(state.entity_id)
        if entry is None or entry.platform != PLATFORM:
            return None
        # A zone has other sensors too: its temperature, its window.
        if state.domain == "sensor" and entry.unique_id != f"{zone}-{DEMAND}":
            return None
        return zone

    def _sensors(self, zone):
        """The demand sensor of every valve in the zone; none unless all of them are there."""
        valves = self._published(zone) or self._valves.get(zone)
        if not valves:
            return []
        self._valves[zone] = valves
        registry = er.async_get(self.hass)
        sensors = []
        for valve in valves:
            entity_id = registry.async_get_entity_id("sensor", PLATFORM, f"{valve}-{DEMAND}")
            if entity_id is None or registry.async_get(entity_id).disabled:
                return []  # the most open valve could be the one that is missing
            sensors.append(entity_id)
        return sensors

    def _published(self, zone):
        controller, index = ZONE_ID.fullmatch(zone).groups()
        registry = er.async_get(self.hass)
        devices = dr.async_get(self.hass).async_get_devices(identifiers={(PLATFORM, controller)})
        for entry in (e for d in devices for e in er.async_entries_for_device(registry, d.id)):
            state = self.hass.states.get(entry.entity_id)
            schema = state.attributes.get("working_schema") if state else None
            try:
                valves = schema["zones"][index]["actuators"]
            except KeyError, TypeError:
                continue
            if isinstance(valves, (list, tuple)) and valves:
                return tuple(v for v in valves if isinstance(v, str))
        return None

    def _note(self, zone, state, sensors):
        """Say once that a radiator zone's own, perhaps converted, figure is used."""
        if sensors or state.attributes.get("heating_type") != "radiator_valve":
            self._unfound.pop(zone, None)
            return
        now = dt_util.utcnow()
        if now - self._unfound.setdefault(zone, now) >= WARN_AFTER and zone not in self._warned:
            self._warned.add(zone)
            LOGGER.warning(
                "%s: the heat demand sensors of its radiator valves were not found (missing or "
                "disabled in RAMSES RF), so the zone's own heat demand is used. With RAMSES RF "
                "0.61.8 or later that reads 0 for a valve that is open 30 %% or less",
                state.entity_id,
            )


def _fraction(value, state=None):
    """A demand as a fraction, or None when it is no usable demand."""
    try:
        value = float(value)
    except TypeError, ValueError:
        return None
    if state is not None and state.attributes.get("unit_of_measurement") == "%":
        value /= 100
    return value if math.isfinite(value) and 0 <= value <= 1 else None


def _same(a, b):
    return a is b if a is None or b is None else math.isclose(a, b, abs_tol=1e-4)
