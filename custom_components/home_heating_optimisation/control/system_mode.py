"""Hands off while the Evohome controller is in away or off.

The controller's own system mode is the single switch: set Away (by the holiday
automation, the app or the controller) or Off, and every part of the integration that
writes to the heating stands down; set it back to Auto and they resume. The modes that
change the schedule or the setpoints rather than stopping the heating (eco, day off,
custom) are not handled yet and leave the integration running as before.

Going passive is immediate. Coming back waits until the controller has been out of away/off
for ``RESUME_AFTER``: the holiday automation resets the mode to Auto for a minute before it
sets Away, and that flicker must not start a burst of writes.

An unreadable controller (unavailable, unknown, missing) says nothing: the status stays as
it was, so a radio drop-out neither starts nor ends a passive spell. The status is saved
(``snapshot``/``restore``), so a restart does not end one either: after a restart on holiday
the controller may not report its mode for a while, and nothing is written meanwhile.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from homeassistant.util import dt as dt_util

from .comfort.const import ENTITY_EVOHOME_CONTROLLER

# system mode (as the controller reports it) -> words for reasons and the card
PASSIVE_MODES = {"away": "away", "heat_off": "off"}
RESUME_AFTER = timedelta(minutes=5)
UNREADABLE = ("unavailable", "unknown", "", None)


def controller_mode(state) -> str | None:
    """The controller's system mode, or None when it cannot be read.

    ``climate.controller`` reports ``heat`` for most modes, so the system mode attribute is
    the one to read. The state and preset are only a fallback for a version without it.
    """
    if state is None or state.state in UNREADABLE:
        return None
    attr = state.attributes.get("system_mode")
    mode = attr.get("system_mode") if isinstance(attr, dict) else attr
    if isinstance(mode, str) and mode:
        return mode
    if state.state == "off":
        return "heat_off"
    if state.attributes.get("preset_mode") == "away":
        return "away"
    return None


class SystemModeGate:
    """Whether the controller is in a mode that stops the integration, with the resume delay."""

    def __init__(self, hass, entity=ENTITY_EVOHOME_CONTROLLER, resume_after=RESUME_AFTER):
        self.hass, self.entity, self.resume_after = hass, entity, resume_after
        self.mode = None  # last readable system mode
        self.passive = False
        self.since = None  # when the current passive spell began
        self.clear_since = None  # when the controller left away/off, while still waiting to resume
        self.changes = []  # (kind, mode, at) not yet journalled

    def check(self, now=None) -> str | None:
        """Why the integration must stand down now, or None when it may act."""
        now = now or dt_util.utcnow()
        mode = controller_mode(self.hass.states.get(self.entity))
        if mode is not None:
            self.mode = mode
            if mode in PASSIVE_MODES:
                self.clear_since = None
                if not self.passive:
                    self.passive, self.since = True, now
                    self.changes.append(("passive", mode, now))
            elif self.passive:
                if self.clear_since is None:
                    self.clear_since = now
                if now - self.clear_since >= self.resume_after:
                    self.passive, self.since, self.clear_since = False, None, None
                    self.changes.append(("resumed", mode, now))
        if not self.passive:
            return None
        label = PASSIVE_MODES.get(self.mode)
        if label is None:  # left away/off (or unknown since a restart): waiting to resume
            return "Evohome controller left away/off; resuming shortly"
        return f"Evohome controller is in {label} mode"

    def snapshot(self) -> dict:
        """What survives a restart: whether passive, since when, and the mode last read."""
        return {
            "passive": self.passive,
            "since": self.since.isoformat() if self.since else None,
            "mode": self.mode,
        }

    def restore(self, data) -> None:
        """Take up a saved status. A resume that was being waited out starts again."""
        if not isinstance(data, dict) or not data.get("passive"):
            return
        self.passive = True
        mode = data.get("mode")
        self.mode = mode if isinstance(mode, str) else None
        try:
            since = datetime.fromisoformat(data["since"]) if data.get("since") else None
        except TypeError, ValueError:
            since = None
        self.since = since if since is not None and since.tzinfo is not None else None

    def take_changes(self):
        """Status changes since the last call, for the journal."""
        changes, self.changes = self.changes, []
        return changes

    def report(self, now=None) -> dict:
        reason = self.check(now)
        return {
            "passive": reason is not None,
            "reason": reason,
            "system_mode": self.mode,
            "since": self.since.isoformat() if self.since else None,
            "resuming": self.clear_since is not None,
        }
