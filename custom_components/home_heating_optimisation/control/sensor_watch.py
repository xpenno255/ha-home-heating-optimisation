"""Watch each room's own air sensor: silence and low batteries.

A room is controlled from the air sensor chosen for it (a Govee or Sonoff on a shelf,
say). The thermostat's own reading stands in when that sensor is unavailable, and, with
this watch on, also when it has simply not been heard from for ``sensor_stale_minutes``:
a sensor whose battery has died keeps its last value in Home Assistant, often for hours,
and the room would otherwise be held to a frozen number. That part is the room's own
control (``OTCoordinator._air_temperature``); it reads its limit from ``stale_limit``.

The monitor here only tells the user. It raises one repairs issue (and a notification,
and an event) for a room that has run on the stand-in reading for
``sensor_alert_minutes``, takes it back when the sensor returns, and raises another when
the sensor's battery is at or under ``sensor_battery_percent``. It never writes to the
heating and never changes a control decision.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta

from homeassistant.components import persistent_notification as pn
from homeassistant.core import callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.util import dt as dt_util
from homeassistant.util import slugify

from ..const import DOMAIN

LOGGER = logging.getLogger(__name__)

SECTION = "sensor_watch"
EVENT_SILENT = f"{DOMAIN}_room_sensor_silent"
EVENT_RECOVERED = f"{DOMAIN}_room_sensor_recovered"
EVENT_BATTERY = f"{DOMAIN}_room_sensor_battery_low"
# Stale after three hours unheard. Over 22 Nov - 6 Dec 2026 the longest any room sensor
# here went without one of its measurements changing was 23 minutes (three Govee H5075),
# 79 minutes (four Sonoff SNZB-02P) and 98 minutes (an Evohome sensor, nights).
DEFAULTS = {
    "sensor_watch_enabled": True,
    "sensor_stale_minutes": 180,
    "sensor_alert_minutes": 30,
    "sensor_battery_percent": 20,
    "sensor_notify": True,
    "sensor_events": True,
}
RANGES = {
    "sensor_stale_minutes": (30, 720),
    "sensor_alert_minutes": (5, 240),
    "sensor_battery_percent": (0, 50),  # 0: no battery alert
}
TICK = timedelta(seconds=60)
# A sensor must be back this long before its outage is declared over.
SETTLE = timedelta(minutes=2)
# A battery alert is taken back once the level is this far above the threshold again.
BATTERY_CLEAR_MARGIN = 5.0


def sensor_watch_config(config):
    """Normalised sensor watch options; missing or bad values fall back to the defaults."""
    raw = (config or {}).get(SECTION) or {}
    out = {}
    for key, default in DEFAULTS.items():
        value = raw.get(key, default)
        if isinstance(default, bool):
            out[key] = bool(value)
            continue
        low, high = RANGES[key]
        try:
            value = int(value)
        except TypeError, ValueError:
            value = default
        out[key] = min(max(value, low), high)
    return out


def stale_limit(config) -> timedelta | None:
    """How long a room's own sensor may go unheard before another reading stands in."""
    options = sensor_watch_config(config)
    if not options["sensor_watch_enabled"]:
        return None
    return timedelta(minutes=options["sensor_stale_minutes"])


@dataclass
class RoomSensorState:
    room_id: str
    name: str
    sensor: str | None = None
    status: str = "ok"  # ok | stand_in | unwatched (the room has no sensor of its own)
    reason: str = ""
    since: datetime | None = None
    back_since: datetime | None = None
    heard_at: datetime | None = None
    alerted: bool = False
    outage_count: int = 0
    battery: float | None = None
    battery_entity: str | None = None
    battery_alerted: bool = False

    @property
    def slug(self):
        return slugify(self.room_id)

    def report(self):
        return {
            "sensor": self.sensor,
            "status": self.status,
            "reason": self.reason or None,
            "since": _iso(self.since) if self.status == "stand_in" else None,
            "heard_at": _iso(self.heard_at),
            "alerted": self.alerted,
            "outage_count": self.outage_count,
            "battery": self.battery,
            "battery_entity": self.battery_entity,
            "battery_low": self.battery_alerted,
        }

    def note(self):
        """One line for the rooms card, or None when there is nothing to say."""
        if self.status == "stand_in":
            return f"Room sensor {self.reason or 'not reporting'} · using the thermostat"
        if self.battery_alerted and self.battery is not None:
            return f"Room sensor battery {self.battery:.0f}%"
        return None


def _iso(value):
    return value.isoformat() if value else None


def _minutes(start, now):
    return max(0, round((now - start).total_seconds() / 60)) if start else 0


class SensorWatch:
    """One alert per outage, one recovery, one per low battery; a report for each room."""

    def __init__(self, hass, entry, heating):
        self.hass, self.entry, self.heating = hass, entry, heating
        options = sensor_watch_config(heating.config)
        self.options = options
        self.enabled = options["sensor_watch_enabled"]
        self.alert_after = timedelta(minutes=options["sensor_alert_minutes"])
        self.battery_threshold = float(options["sensor_battery_percent"])
        self.notify = options["sensor_notify"]
        self.events = options["sensor_events"]
        self.states: dict[str, RoomSensorState] = {}
        self.stopped = False
        self.last_error = None
        self.listeners = []
        self._unsub = []

    def start(self):
        if not self.enabled or self._unsub:
            return
        self.stopped = False
        self._unsub.append(async_track_time_interval(self.hass, self._on_tick, TICK))
        self.evaluate()

    @callback
    def stop(self):
        self.stopped = True
        for unsub in self._unsub:
            unsub()
        self._unsub.clear()

    @callback
    def _on_tick(self, now):
        self.evaluate()

    def _rooms(self):
        controls = getattr(self.heating, "controls", None)
        return dict(getattr(controls, "rooms", None) or {})

    def evaluate(self, now=None):
        """Re-read every room; failures are logged and never propagate."""
        if self.stopped or not self.enabled:
            return
        now = now or dt_util.utcnow()
        changed = False
        for room_id, room in self._rooms().items():
            try:
                changed |= self._evaluate_one(room_id, room, now)
            except Exception as err:  # noqa: BLE001 - optional feature must stay isolated
                self.last_error = f"{type(err).__name__}: {err}"
                LOGGER.exception("Sensor watch failed for %s", room_id)
        if changed:
            for listener in list(self.listeners):
                listener()

    def _evaluate_one(self, room_id, room, now):
        data = getattr(room, "data", None)
        if data is None:
            return False
        state = self.states.get(room_id)
        if state is None:
            state = self.states[room_id] = RoomSensorState(room_id, room.room_name)
        before = (state.status, state.alerted, state.battery_alerted, state.reason)
        state.name = room.room_name
        state.sensor = getattr(data, "air_sensor", "") or None
        state.heard_at = getattr(data, "air_heard_at", None)
        if state.sensor is None:
            state.status, state.reason, state.since, state.back_since = "unwatched", "", None, None
            state.battery = state.battery_entity = None
            if state.alerted:
                self._recover(state, now)
            if state.battery_alerted:
                self._battery_clear(state)
            return before != (state.status, state.alerted, state.battery_alerted, state.reason)
        if getattr(data, "air_standin", False):
            state.status, state.back_since = "stand_in", None
            state.reason = getattr(data, "air_standin_reason", "") or "not reporting"
            if state.since is None:
                state.since = now
            if not state.alerted and now - state.since >= self.alert_after:
                self._alert(state, now)
        else:
            state.status = "ok"
            if state.since is not None:
                if state.back_since is None:
                    state.back_since = now
                if not state.alerted:
                    # A short drop-out that never reached the alert: forgotten at once.
                    state.since = state.back_since = None
                    state.reason = ""
                elif now - state.back_since >= SETTLE:
                    self._recover(state, now)
                else:
                    state.status = "stand_in"  # back, but not yet for long enough to say so
        self._battery(state)
        return before != (state.status, state.alerted, state.battery_alerted, state.reason)

    # -- silence ---------------------------------------------------------------------------

    def _alert(self, state, now):
        state.alerted = True
        state.outage_count += 1
        minutes = _minutes(state.since, now)
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            f"room_sensor_silent_{state.slug}",
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="room_sensor_silent",
            translation_placeholders={
                "room": state.name,
                "entity": state.sensor or "",
                "reason": state.reason,
                "since": self._local(state.since),
                "minutes": str(minutes),
            },
        )
        if self.notify:
            pn.async_create(
                self.hass,
                f"The {state.name} room sensor ({state.sensor}) is {state.reason}. Since "
                f"{self._local(state.since)} ({minutes} minutes) the {state.name} has been "
                "controlled from its thermostat's own reading instead, corrected by the two "
                "sensors' usual difference where one is known. Heating carries on. Check the "
                "sensor's batteries and that it is in range.",
                title=f"{state.name}: room sensor not reporting",
                notification_id=self._notification_id(state),
            )
        self._fire(EVENT_SILENT, state, {"reason": state.reason, "duration_minutes": minutes})
        self._journal(state, "silent", {"reason": state.reason, "duration_minutes": minutes})

    def _recover(self, state, now):
        minutes = _minutes(state.since, now)
        state.alerted = False
        state.status = "ok" if state.sensor else "unwatched"
        state.since = state.back_since = None
        state.reason = ""
        ir.async_delete_issue(self.hass, DOMAIN, f"room_sensor_silent_{state.slug}")
        pn.async_dismiss(self.hass, self._notification_id(state))
        if self.notify:
            pn.async_create(
                self.hass,
                f"The {state.name} room sensor is reporting again after about {minutes} "
                f"minutes; the {state.name} is controlled from it again.",
                title=f"{state.name}: room sensor back",
                notification_id=f"{self._notification_id(state)}_recovered",
            )
        self._fire(EVENT_RECOVERED, state, {"duration_minutes": minutes})
        self._journal(state, "recovered", {"duration_minutes": minutes})

    # -- battery ---------------------------------------------------------------------------

    def _battery_source(self, sensor):
        """The battery level entity on the same device as ``sensor``, if it has one."""
        registry = er.async_get(self.hass)
        entry = registry.async_get(sensor)
        if entry is None or entry.device_id is None:
            return None
        for sibling in er.async_entries_for_device(registry, entry.device_id):
            if sibling.domain != "sensor" or sibling.disabled:
                continue
            state = self.hass.states.get(sibling.entity_id)
            kind = (
                (state.attributes.get("device_class") if state else None)
                or sibling.device_class
                or sibling.original_device_class
            )
            if kind == "battery":
                return sibling.entity_id
        return None

    def _battery(self, state):
        state.battery_entity = self._battery_source(state.sensor)
        raw = self.hass.states.get(state.battery_entity) if state.battery_entity else None
        try:
            state.battery = float(raw.state) if raw is not None else None
        except TypeError, ValueError:
            state.battery = None  # unavailable or unknown: no reading, no change of mind
            return
        if state.battery is None:
            if state.battery_alerted and state.battery_entity is None:
                self._battery_clear(state)
            return
        low = self.battery_threshold > 0 and state.battery <= self.battery_threshold
        if low and not state.battery_alerted:
            state.battery_alerted = True
            level = f"{state.battery:.0f}"
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                f"room_sensor_battery_{state.slug}",
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key="room_sensor_battery",
                translation_placeholders={
                    "room": state.name,
                    "entity": state.battery_entity,
                    "level": level,
                },
            )
            if self.notify:
                pn.async_create(
                    self.hass,
                    f"The {state.name} room sensor's battery is at {level} % "
                    f"({state.battery_entity}). The {state.name} is controlled from this "
                    "sensor; when it stops, the thermostat's own reading stands in. Replace "
                    "the batteries.",
                    title=f"{state.name}: room sensor battery low",
                    notification_id=f"{self._notification_id(state)}_battery",
                )
            self._fire(EVENT_BATTERY, state, {"battery": state.battery})
            self._journal(state, "battery_low", {"battery": state.battery})
        elif state.battery_alerted and (
            self.battery_threshold <= 0
            or state.battery >= self.battery_threshold + BATTERY_CLEAR_MARGIN
        ):
            self._battery_clear(state)

    def _battery_clear(self, state):
        state.battery_alerted = False
        ir.async_delete_issue(self.hass, DOMAIN, f"room_sensor_battery_{state.slug}")
        pn.async_dismiss(self.hass, f"{self._notification_id(state)}_battery")

    # -- plumbing --------------------------------------------------------------------------

    def _notification_id(self, state):
        return f"{DOMAIN}_room_sensor_{state.slug}"

    def _local(self, value):
        return dt_util.as_local(value).strftime("%Y-%m-%d %H:%M") if value else "unknown"

    def _fire(self, event, state, extra):
        if not self.events:
            return
        self.hass.bus.async_fire(
            event,
            {
                "room_id": state.room_id,
                "room": state.name,
                "entity_id": state.sensor,
                "since": _iso(state.since),
                **extra,
            },
        )

    def _journal(self, state, status, extra):
        journal = getattr(self.heating, "journal", None)
        if journal is None:
            return
        try:
            journal.record(
                "sensor_watch",
                room_id=state.room_id,
                scope=state.room_id,
                origin="source",
                data={"entity_id": state.sensor, "state": status, "outcome": status, **extra},
            )
        except Exception:  # noqa: BLE001 - journal is optional
            LOGGER.debug("Journal rejected sensor watch event", exc_info=True)

    def note(self, room_id):
        state = self.states.get(room_id)
        return state.note() if state and self.enabled else None

    def report(self):
        if not self.enabled:
            status = "off"
        elif any(s.status == "stand_in" for s in self.states.values()):
            status = "stand_in"
        elif any(s.battery_alerted for s in self.states.values()):
            status = "battery_low"
        else:
            status = "ok"
        return {
            "status": status,
            "stale_minutes": self.options["sensor_stale_minutes"],
            "alert_minutes": self.options["sensor_alert_minutes"],
            "battery_percent": self.options["sensor_battery_percent"],
            "notify": self.notify,
            "events": self.events,
            "last_error": self.last_error,
            "rooms": {s.name: s.report() for s in self.states.values()},
        }
