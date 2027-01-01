"""At-home mode: a weekday heated like a Saturday, for a bank holiday or a day off.

The mode is the user's own switch (``input_boolean.at_home_mode``). Turned on by day it
covers that day; turned on in the evening it covers the next day too, so that the morning's
warm-up already aims for it. It is turned off again at the midnight that ends its last day.

Only HHO's reading of the schedule changes. Evohome keeps its own, and a zone HHO lets go of
is on the weekday's value: the policy is told that value too (``ZoneState.controller``), or it
would take it for a hand on the dial.
"""

import logging
from datetime import date, datetime, timedelta

from homeassistant.const import STATE_OFF, STATE_ON
from homeassistant.core import callback
from homeassistant.helpers.event import async_track_state_change_event, async_track_time_interval
from homeassistant.util import dt as dt_util

from .comfort.const import ENTITY_AT_HOME_MODE

LOGGER = logging.getLogger(__name__)

SATURDAY = 5
EVENING_HOUR = 18  # from here on the next day is meant as well
EVERY = timedelta(minutes=1)
SETTING = "at_home_days"


def first_and_last(local: datetime) -> tuple[date, date]:
    """The days covered by turning the mode on at ``local``."""
    today = local.date()
    return today, today + timedelta(days=1 if local.hour >= EVENING_HOUR else 0)


def saturday_week(schedule, days):
    """``schedule`` with Saturday's switchpoints on the weekdays among ``days``.

    None when there is nothing to change: no weekday among them, or no Saturday to go by.
    """
    weekdays = {day.weekday() for day in days if day.weekday() < SATURDAY}
    if not weekdays or not isinstance(schedule, list):
        return None
    entries = {e.get("day_of_week"): e for e in schedule if isinstance(e, dict)}
    points = (entries.get(SATURDAY) or {}).get("switchpoints")
    if not isinstance(points, list) or not points:
        return None
    entries.update({d: {"day_of_week": d, "switchpoints": points} for d in weekdays})
    return list(entries.values())


class AtHome:
    """Which days the mode covers, kept over a restart, and its end."""

    def __init__(self, controls):
        self.controls, self.hass = controls, controls.hass
        self.days: tuple[date, date] | None = None
        self._unsub = []

    def start(self):
        try:
            first, last = (date.fromisoformat(d) for d in self.controls.settings.get(SETTING))
            self.days = (first, last)
        except TypeError, ValueError:
            self.days = None
        self._unsub = [
            async_track_state_change_event(self.hass, ENTITY_AT_HOME_MODE, self._changed),
            async_track_time_interval(self.hass, self._tick, EVERY),
        ]

    def stop(self):
        while self._unsub:
            self._unsub.pop()()

    def wanted(self):
        return any(c.at_home_enabled for c in self.controls.rooms.values())

    def covered(self, now) -> tuple[date, ...]:
        """The days the mode covers, or none when it is not in force at ``now``."""
        state = self.hass.states.get(ENTITY_AT_HOME_MODE)
        # Only a plain "off" ends it: while Home Assistant starts the switch may be missing.
        if self.days is None or (state is not None and state.state == STATE_OFF):
            return ()
        first, last = self.days
        if not first <= dt_util.as_local(now).date() <= last:
            return ()
        return tuple(first + timedelta(days=n) for n in range((last - first).days + 1))

    async def step(self, now):
        """Follow the switch. True when what it covers has changed."""
        state = self.hass.states.get(ENTITY_AT_HOME_MODE)
        before = self.days
        if state is None or state.state not in (STATE_ON, STATE_OFF):
            return False
        if state.state == STATE_OFF or not self.wanted():
            self.days = None
        elif self.days is None:
            self.days = first_and_last(dt_util.as_local(now))
        elif dt_util.as_local(now).date() > self.days[1]:
            # Over. The days are kept until the switch reads off, so that a failed call is
            # tried again and never starts another day.
            await self._turn_off()
        if self.days == before:
            return False
        self.controls.settings.set(SETTING, [d.isoformat() for d in self.days or ()] or None)
        await self.controls.settings.async_save()
        return True

    async def _turn_off(self):
        try:
            await self.hass.services.async_call(
                "input_boolean", "turn_off", {"entity_id": ENTITY_AT_HOME_MODE}, blocking=True
            )
        except Exception:  # noqa: BLE001 - the mode is over either way
            LOGGER.warning("Could not turn off %s; trying again", ENTITY_AT_HOME_MODE)

    async def _follow(self, now):
        if self.controls.closed:
            return
        if await self.step(now):
            await self.controls.refresh()

    async def _tick(self, now):
        await self._follow(now)

    @callback
    def _changed(self, _event):
        self.controls.entry.async_create_task(
            self.hass, self._follow(dt_util.utcnow()), "at-home mode"
        )
