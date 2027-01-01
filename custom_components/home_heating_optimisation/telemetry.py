"""Source readings: MQTT payloads by when they came in, zones by how open their valves are."""

import json
import logging
import math
from datetime import timedelta

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import State, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.util import dt as dt_util

from .valves import RadiatorValves

LOGGER = logging.getLogger(__name__)
RETRY = timedelta(seconds=10)


class Telemetry:
    def __init__(self, hass, bindings):
        self.hass = hass
        self.bindings = {b["entity_id"]: b for b in bindings}
        self.valves = RadiatorValves(hass)
        self.received = {}
        self.unsubscribers = []
        self.listeners = []
        self.closed = False
        self._retry = None

    async def start(self):
        """Subscribe now, or keep trying: MQTT coming up late must never stop the heating.

        Until a live message arrives the bound sources read as unavailable, which the
        controllers already treat as "not known": the boiler keeps its weather curve with
        the return and cycling refinements off, and the rooms keep the last known flow.
        """
        if not self.bindings or await self._subscribe():
            return
        LOGGER.warning(
            "MQTT is not available yet; heating control starts without the boiler's live "
            "readings and picks them up when MQTT is ready"
        )
        self._retry = async_track_time_interval(self.hass, self._try_again, RETRY)

    async def _try_again(self, _now=None):
        if self._retry is None or not await self._subscribe():
            return
        if self._retry is not None:
            self._retry()
            self._retry = None
        LOGGER.info("MQTT is available; the boiler's live readings are connected")

    async def _subscribe(self):
        """Subscribe to every topic; True when done. All of them or none."""
        if not any(
            entry.state is ConfigEntryState.LOADED
            for entry in self.hass.config_entries.async_entries("mqtt")
        ):
            return False
        from homeassistant.components import mqtt

        added = []
        try:
            for topic in sorted({b["topic"] for b in self.bindings.values()}):
                added.append(await mqtt.async_subscribe(self.hass, topic, self.message))
        except HomeAssistantError:
            LOGGER.debug("MQTT subscription not possible yet", exc_info=True)
        else:
            if not self.closed:
                self.unsubscribers.extend(added)
                return True
        for unsubscribe in added:
            unsubscribe()
        return False

    @callback
    def message(self, message):
        # A retained replay is not evidence of a live measurement after restart.
        if message.retain:
            return
        try:
            payload = json.loads(message.payload)
        except ValueError, TypeError:
            return
        if not isinstance(payload, dict):
            return
        now = dt_util.utcnow()
        updated = False
        for entity, binding in self.bindings.items():
            if binding["topic"] != message.topic or binding["field"] not in payload:
                continue
            value = payload[binding["field"]]
            if binding["kind"] == "binary":
                if value not in ("on", "off"):
                    self.received.pop(entity, None)
                    continue
            else:
                try:
                    if isinstance(value, bool) or not math.isfinite(float(value)):
                        raise ValueError
                    value = str(float(value))
                except ValueError, TypeError:
                    self.received.pop(entity, None)
                    continue
            self.received[entity] = (value, now)
            updated = True
        if updated:
            for listener in self.listeners:
                listener()

    def get(self, entity_id):
        source = self.hass.states.get(entity_id)
        if source is None or entity_id not in self.bindings:
            return self.valves.corrected(source)
        if source.state in ("unavailable", "unknown"):
            return source
        if entity_id not in self.received:
            return State(entity_id, "unavailable", source.attributes)
        value, received = self.received[entity_id]
        return State(
            entity_id,
            str(value),
            source.attributes,
            last_changed=source.last_changed,
            last_updated=received,
            last_reported=received,
        )

    def stop(self):
        self.closed = True
        if self._retry is not None:
            self._retry()
            self._retry = None
        for unsubscribe in self.unsubscribers:
            unsubscribe()
        self.unsubscribers.clear()
        self.listeners.clear()
