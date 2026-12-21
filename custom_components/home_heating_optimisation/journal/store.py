"""Bounded, validated journal persistence; corrupt files are preserved, never rewritten.

Events are added to daily files (see ``segments``), a save writing only the new ones. The
single file used up to 0.40 is read once, then left as it is, so that version still starts
from it.
"""

import asyncio
import bisect
import logging
import math
import time

from homeassistant.helpers.storage import Store

from ..const import DOMAIN
from ..segments import Segments, file_stamp
from .const import (
    MAX_EVENTS,
    MAX_RARE_EVENTS,
    RETENTION_SECONDS,
    ROUTINE_KINDS,
    SCHEMA_VERSION,
    STORE_NAME,
)

LOGGER = logging.getLogger(__name__)
EVENT_FIELDS = ("schema", "id", "time", "kind", "room_id", "scope", "origin", "data", "provenance")


def finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def validate_event(event):
    """Accept any historical kind string so old definitions are preserved on load."""
    if not isinstance(event, dict) or any(key not in event for key in EVENT_FIELDS):
        raise ValueError("invalid journal event")
    if not isinstance(event["schema"], int) or event["schema"] < 1:
        raise ValueError("invalid journal event schema")
    if not isinstance(event["id"], str) or not event["id"]:
        raise ValueError("invalid journal event id")
    if not finite(event["time"]):
        raise ValueError("invalid journal event time")
    if not isinstance(event["kind"], str) or not isinstance(event["origin"], str):
        raise ValueError("invalid journal event kind or origin")
    for key in ("room_id", "scope"):
        if event[key] is not None and not isinstance(event[key], str):
            raise ValueError("invalid journal event link")
    if not isinstance(event["data"], dict) or not isinstance(event["provenance"], dict):
        raise ValueError("invalid journal event payload")


def read_single_file(data):
    """The events of the pre-0.41 journal file, checked; raises when it cannot be used."""
    if not isinstance(data, dict) or data.get("schema") != SCHEMA_VERSION:
        raise ValueError("unsupported journal schema")
    events = data.get("events")
    if not isinstance(events, list):
        raise ValueError("invalid journal collection")
    for event in events:
        validate_event(event)
    return events


def series_of(event):
    return "routine" if event["kind"] in ROUTINE_KINDS else "rare"


CAPS = {"routine": MAX_EVENTS, "rare": MAX_RARE_EVENTS}


class JournalStore:
    def __init__(self, hass, entry_id):
        self.hass = hass
        name = f"{DOMAIN}.{entry_id}.{STORE_NAME}"
        self.backend = Store(hass, 1, name)  # the single file used up to 0.40: only read
        self.index_store = Store(hass, 1, f"{name}_index")
        self.segments = Segments(hass, f"{name}_log")
        self.events = []
        self.pending = []  # recorded but not yet in the files
        self.status = "ready"
        self.truncated = False
        self._single_file = None  # stamp of the single file when it was last read
        self._saved_index = None
        self._tidy_at = 0.0
        self.lock = asyncio.Lock()

    @property
    def dirty(self):
        return bool(self.pending)

    async def load(self):
        run = self.hass.async_add_executor_job
        try:
            index = await self.index_store.async_load()
            if index is None:
                index = {"single_file": "never read"}
            elif not isinstance(index, dict) or index.get("schema") != SCHEMA_VERSION:
                raise ValueError("unsupported journal index")
            self.truncated = bool(index.get("truncated"))
            self.events, self.pending = await run(self._read), []
            stamp = await run(file_stamp, self.backend.path)
            if index.get("single_file") != stamp:
                # First start since 0.40, or the first after going back to it for a while.
                data = await self.backend.async_load()
                if data is not None:
                    self.truncated |= (
                        bool(data.get("truncated")) if isinstance(data, dict) else False
                    )
                    await self._take_in(await run(read_single_file, data))
            self._single_file = stamp
            self.limit()
            self.status = "ready"
        except Exception:
            # Preserve the unreadable file for inspection; the journal stays read-only.
            self.events, self.pending = [], []
            self.status = "storage_read_only"
            LOGGER.exception("Heating journal could not be loaded; preserving the existing file")

    def _read(self):
        found, unreadable = {}, 0
        for series in CAPS:
            events, lost = self.segments.read(series, validate_event)
            # Once each, though a save that failed half way may have written one twice.
            found.update((e["id"], e) for e in events)
            unreadable += lost
        if unreadable:
            LOGGER.warning("Heating journal: %d unreadable records passed over", unreadable)
        return sorted(found.values(), key=lambda e: e["time"])

    async def _take_in(self, events):
        known = {e["id"] for e in self.events}
        new = [e for e in events if e["id"] not in known]
        self.pending.extend(new)
        self.events = sorted([*self.events, *new], key=lambda e: e["time"])

    def append(self, event):
        if self.events and event["time"] < self.events[-1]["time"]:
            index = bisect.bisect_right(self.events, event["time"], key=lambda e: e["time"])
            self.events.insert(index, event)
        else:
            self.events.append(event)
        self.pending.append(event)
        # Each series is held to its own cap at the next save; this only bounds a burst.
        if len(self.events) > sum(CAPS.values()) + 1000:
            self.limit()

    def limit(self):
        excess = {
            series: sum(series_of(e) == series for e in self.events) - cap
            for series, cap in CAPS.items()
        }
        if max(excess.values()) <= 0:
            return
        kept = []
        for event in self.events:
            series = series_of(event)
            if excess[series] > 0:
                excess[series] -= 1
            else:
                kept.append(event)
        self.events = kept
        self.truncated = True

    def prune(self, now):
        cutoff = now - RETENTION_SECONDS
        if self.events and self.events[0]["time"] < cutoff:
            self.events = [e for e in self.events if e["time"] >= cutoff]
        self.limit()

    def _write(self, events, oldest):
        """Executor: add what is new and, once a day, delete the days no longer held."""
        for series in CAPS:
            self.segments.append(series, [e for e in events if series_of(e) == series])
        try:
            for series, at in (oldest or {}).items():
                self.segments.clean(series, at)
        except OSError:
            # The records are written, so this must not have them written again.
            LOGGER.warning("Old heating journal files could not be deleted", exc_info=True)

    async def save(self):
        if self.status == "storage_read_only":
            return
        async with self.lock:
            # Events are never changed once recorded, and more may arrive during the write.
            events = list(self.pending)
            now = time.time()
            oldest = None
            if now - self._tidy_at >= 86400:
                oldest = dict.fromkeys(CAPS, now - RETENTION_SECONDS)
                for event in reversed(self.events):
                    oldest[series_of(event)] = event["time"]
            index = {
                "schema": SCHEMA_VERSION,
                "truncated": self.truncated,
                "single_file": self._single_file,
            }
            try:
                await self.hass.async_add_executor_job(self._write, events, oldest)
                del self.pending[: len(events)]
                if oldest is not None:
                    self._tidy_at = now
                if index != self._saved_index:
                    await self.index_store.async_save(index)
                    self._saved_index = index
                self.status = "ready"
            except Exception:
                self.pending = self.pending[-sum(CAPS.values()) :]
                self.status = "save_failed"
                LOGGER.exception("Heating journal save failed; retaining events in memory")
