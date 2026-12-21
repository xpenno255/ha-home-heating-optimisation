"""Bounded private history, isolated from legacy integrations' storage.

Observations go into daily append-only files (see ``segments``), one series per history era;
a small index names the era in use and holds the adjustments. The single file used up to
0.40 is read once, then left as it is, so that version still starts from it.
"""

import asyncio
import base64
import hashlib
import json
import logging
import math
import time
import zlib

from homeassistant.helpers.storage import Store

from ..const import DOMAIN
from ..segments import Segments, file_stamp
from .const import (
    MAX_ADJUSTMENTS,
    MAX_ARCHIVE_POINTS,
    MAX_CONTEXT_POINTS,
    MAX_IMPORTED_ERAS,
    MAX_POINTS,
    SAMPLE_SECONDS,
    SCHEMA_VERSION,
    SEMANTICS_VERSION,
)

LOGGER = logging.getLogger(__name__)


def source_signature(config, unit):
    """Only input/definition changes create a new history era; names do not."""
    return {
        "semantics": SEMANTICS_VERSION,
        "unit": unit,
        "rooms": sorted(
            (
                {k: v for k, v in r.items() if k != "name" and v is not None}
                for r in config["rooms"]
            ),
            key=lambda r: r["id"],
        ),
        "system": {
            k: v
            for k, v in config.items()
            if k
            not in (
                "rooms",
                "advisor",  # last used in v0.41.0; an older entry may still hold it
                "control",
                "survey_directory",
                "survey_rooms",
                "analytics_enabled",
                "analysis_window_days",
                "update_interval_minutes",
                "comfort_tolerance",
                "recovery_minutes",
            )
            and v is not None
        },
    }


def finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def validate_point(point):
    if not isinstance(point, dict) or not finite(point.get("time")):
        raise ValueError("invalid observation timestamp")
    if not isinstance(point.get("zones"), dict) or not isinstance(point.get("context"), dict):
        raise ValueError("invalid observation collections")
    for zone in point["zones"].values():
        if not isinstance(zone, dict) or not all(
            finite(zone.get(k)) for k in ("valid_until", "demand_valid_until")
        ):
            raise ValueError("invalid observation validity")
        if zone.get("active") is not None and type(zone["active"]) is not bool:
            raise ValueError("invalid demand activity")
        for key in ("temperature", "target", "demand", "temperature_updated", "goal", "schedule"):
            if zone.get(key) is not None and not finite(zone[key]):
                raise ValueError("invalid observed number")
    for key, value in point["context"].items():
        if value is not None and not (
            type(value) is bool if key in ("heating_active", "dhw_active") else finite(value)
        ):
            raise ValueError("invalid context value")
    if not isinstance(point.get("context_valid_until", {}), dict) or not all(
        finite(v) for v in point.get("context_valid_until", {}).values()
    ):
        raise ValueError("invalid context validity")


HISTORY_KEYS = ("observations", "decision_context", "previous_era", "imported_eras")
MAX_HISTORY_BYTES = 512 * 1024 * 1024


def pack_history(data):
    history = {k: data.pop(k, [] if k == "imported_eras" else None) for k in HISTORY_KEYS}
    raw = json.dumps(history, separators=(",", ":"), allow_nan=False).encode()
    if len(raw) > MAX_HISTORY_BYTES:
        raise ValueError("history exceeds decompression limit")
    data["history_zlib"] = base64.b64encode(zlib.compress(raw, 3)).decode()
    return data


def unpack_history(data):
    if "history_zlib" in data:
        decoder = zlib.decompressobj()
        raw = decoder.decompress(
            base64.b64decode(data["history_zlib"], validate=True), MAX_HISTORY_BYTES
        )
        if not decoder.eof or decoder.unconsumed_tail:
            raise ValueError("history exceeds decompression limit")
        history = json.loads(raw)
        data = {
            **data,
            **{k: history[k] for k in ("observations", "decision_context", "previous_era")},
            "imported_eras": history.get("imported_eras", []),
        }
    return data


def validate_imported_eras(eras):
    """Imported legacy eras are inspected, never analysed as current history."""
    if not isinstance(eras, list):
        raise ValueError("invalid imported eras")
    for era in eras:
        if (
            not isinstance(era, dict)
            or not isinstance(era.get("signature"), dict)
            or not isinstance(era.get("observations"), list)
        ):
            raise ValueError("invalid imported era")
        for point in era["observations"]:
            validate_point(point)
    return [
        {**era, "observations": era["observations"][-MAX_ARCHIVE_POINTS:]}
        for era in eras[-MAX_IMPORTED_ERAS:]
    ]


def split_context(points):
    measurements, decisions = [], []
    last = None
    for point in points:
        measurements.append({k: v for k, v in point.items() if k != "intent"})
        if point.get("intent") and (last is None or point["time"] - last >= SAMPLE_SECONDS):
            decisions.append({"time": point["time"], "intent": point["intent"]})
            last = point["time"]
    return measurements, decisions[-MAX_CONTEXT_POINTS:]


def _same_sample(first, second):
    """Recorder timestamps the update, live capture timestamps its callback."""
    if first["context"] != second["context"] or first["zones"].keys() != second["zones"].keys():
        return False
    if first.keys() != second.keys():
        return False
    # Same values alone are insufficient. Preserve fresh source reports and gap edges.
    if first.get("context_valid_until", {}).keys() != second.get("context_valid_until", {}).keys():
        return False
    for k, expiry in first.get("context_valid_until", {}).items():
        other = second.get("context_valid_until", {}).get(k)
        if other is None or abs(expiry - other) > 1:
            return False
    for key, zone in first["zones"].items():
        other = second["zones"][key]
        if any(
            zone.get(k) != other.get(k)
            for k in (
                "temperature",
                "temperature_updated",
                "target",
                "active",
                "demand",
            )
        ):
            return False
        for k in (
            "valid_until",
            "demand_valid_until",
            "change_valid_until",
            "demand_change_valid_until",
        ):
            a, b = zone.get(k), other.get(k)
            if a != b and (not finite(a) or not finite(b) or abs(a - b) > 1):
                return False
    return True


def merge_samples(recorded, live):
    """Collapse only adjacent, equivalent cross-source pairs, favouring live data."""
    merged = {p["time"]: p for p in recorded}
    recorded_times = set(merged)
    existing = {p["time"]: p for p in live}
    merged.update(existing)
    out = []
    for t in sorted(merged):
        point = merged[t]
        if (
            out
            and t - out[-1]["time"] <= 1
            and ((t in recorded_times) != (out[-1]["time"] in recorded_times))
            and _same_sample(out[-1], point)
        ):
            if t not in recorded_times:
                out[-1] = point
            continue
        out.append(point)
    return out


def _backfill_samples(points, live):
    observations, decisions = split_context(points)
    return merge_samples(observations, live), decisions


INDEX_SCHEMA = 1


def era_name(signature):
    """A short stable name for a history era, for its files."""
    text = json.dumps(signature, sort_keys=True, default=str)
    return hashlib.sha256(text.encode()).hexdigest()[:12]


def validate_context(point):
    if (
        not isinstance(point, dict)
        or not finite(point.get("time"))
        or not isinstance(point.get("intent"), dict)
    ):
        raise ValueError("invalid decision context")


def validate_notes(notes):
    if not isinstance(notes, list) or any(
        not isinstance(n, dict) or not finite(n.get("time")) or not isinstance(n.get("note"), str)
        for n in notes
    ):
        raise ValueError("invalid adjustment")
    return notes[-MAX_ADJUSTMENTS:]


def by_time(*lists):
    """One list in time order; of two points for one moment, the later list's is kept."""
    points = {p["time"]: p for rows in lists for p in rows}
    return [points[t] for t in sorted(points)]


def read_single_file(data):
    """The contents of the pre-0.41 history file, checked; raises when it cannot be used."""
    if not isinstance(data, dict) or data.get("schema") not in (1, SCHEMA_VERSION):
        raise ValueError("unsupported history schema")
    data = unpack_history(data)
    observations = data["observations"]
    if not isinstance(observations, list):
        raise ValueError("invalid history collections")
    for point in observations:
        validate_point(point)
    if any(a["time"] >= b["time"] for a, b in zip(observations, observations[1:])):
        raise ValueError("history timestamps must increase")
    observations, context = split_context(observations[-MAX_POINTS:])
    context = data.get("decision_context", context)
    if not isinstance(context, list):
        raise ValueError("invalid decision context")
    for point in context:
        validate_context(point)
    previous = data.get("previous_era") or {}
    earlier, _ = split_context((previous.get("observations") or [])[-MAX_ARCHIVE_POINTS:])
    return {
        "signature": data.get("signature"),
        "observations": observations,
        "decision_context": context[-MAX_CONTEXT_POINTS:],
        "adjustments": validate_notes(data["adjustments"]),
        "previous": (previous.get("signature"), earlier),
        "imported_eras": validate_imported_eras(data.get("imported_eras", [])),
        "truncated": bool(data.get("truncated", False)),
    }


class HistoryStore:
    def __init__(self, hass, entry_id):
        self.hass = hass
        name = f"{DOMAIN}.{entry_id}.history"
        self.backend = Store(hass, 1, name)  # the single file used up to 0.40: only read
        self.index_store = Store(hass, 1, f"{name}_index")
        self.archive_store = Store(hass, 1, f"{name}_imported")
        self.segments = Segments(hass, f"{name}_log")
        self.decision_context = []
        self.observations = []
        self.adjustments = []
        self.signature = None
        self.previous_signature = None  # the era before this one: its files are kept, not read
        self.imported_eras = []
        self.status = "ready"
        self.truncated = False
        self.pending = {}  # series -> records not yet in its files
        self._single_file = None  # stamp of the single file when it was last read
        self._saved_index = None
        self._saved_eras = self.imported_eras
        self._tidy_at = 0.0
        self.lock = asyncio.Lock()

    def _series(self, kind, signature=None):
        return f"{kind}-{era_name(self.signature if signature is None else signature)}"

    def _queue(self, series, records):
        if records and self.status != "storage_read_only":
            self.pending.setdefault(series, []).extend(records)

    async def load(self, signature):
        run = self.hass.async_add_executor_job
        try:
            index = await self.index_store.async_load()
            if index is not None:
                if not isinstance(index, dict) or index.get("schema") != INDEX_SCHEMA:
                    raise ValueError("unsupported history index")
                validate_notes(index.get("adjustments"))
            self._saved_index = index
            index = index or {"legacy": "never read"}
            stamp = await run(file_stamp, self.backend.path)
            single = None
            if index["legacy"] != stamp:
                # First start since 0.40, or the first after going back to it for a while.
                data = await self.backend.async_load()
                single = await run(read_single_file, data) if data is not None else None
            await self._assemble(signature, index, single)
            self._single_file = stamp
            self.status = "ready"
        except Exception:
            # Preserve unreadable/unsupported files; memory-only collection remains useful.
            self.observations = []
            self.adjustments = []
            self.imported_eras = []
            self.pending = {}
            self.status = "storage_read_only"
            LOGGER.exception("Heating history could not be loaded; preserving the existing file")

    async def _assemble(self, signature, index, single):
        """Take in the files of the era ``signature`` and what the single file adds to them."""
        run = self.hass.async_add_executor_job
        stored = index.get("signature") or (single or {}).get("signature")
        self.signature = signature
        # Retain one prior era for inspection, never analyse it as current.
        self.previous_signature = (
            stored
            if stored is not None and stored != signature
            else index.get("previous_signature")
        )
        self.truncated = bool(index.get("truncated")) and stored == signature
        self.adjustments = list(index.get("adjustments") or [])
        self.pending = {}
        await self._load_imported()
        observations, lost = await run(self.segments.read, self._series("obs"), validate_point)
        context, more = await run(self.segments.read, self._series("ctx"), validate_context)
        if lost + more:
            LOGGER.warning("Heating history: %d unreadable records passed over", lost + more)
        if single is not None:
            notes = {(n["time"], n["note"]): n for n in single["adjustments"]}
            notes.update({(n["time"], n["note"]): n for n in self.adjustments})
            self.adjustments = [notes[k] for k in sorted(notes)][-MAX_ADJUSTMENTS:]
            known = {e["signature"].get("checksum") for e in self.imported_eras}
            new = [
                e for e in single["imported_eras"] if e["signature"].get("checksum") not in known
            ]
            if new:
                self.imported_eras = [*new, *self.imported_eras][-MAX_IMPORTED_ERAS:]
            if single["signature"] == signature:
                self.truncated |= single["truncated"]
                times = {p["time"] for p in observations}
                added = [p for p in single["observations"] if p["time"] not in times]
                self._queue(self._series("obs"), added)
                times = {p["time"] for p in context}
                more = [p for p in single["decision_context"] if p["time"] not in times]
                self._queue(self._series("ctx"), more)
                observations, context = [*added, *observations], [*more, *context]
                earlier_signature, earlier = single["previous"]
                if self.previous_signature is None and earlier_signature is not None:
                    self.previous_signature = earlier_signature
                    self._queue(self._series("obs", self.previous_signature), earlier)
            elif single["signature"] is not None and single["signature"] == self.previous_signature:
                self._queue(self._series("obs", self.previous_signature), single["observations"])
        self.observations = await run(by_time, observations)
        self.decision_context = by_time(context)[-MAX_CONTEXT_POINTS:]
        self.limit()

    async def _load_imported(self):
        self.imported_eras = []
        try:
            data = await self.archive_store.async_load()
            if data is not None:
                data = await self.hass.async_add_executor_job(unpack_history, data)
                self.imported_eras = await self.hass.async_add_executor_job(
                    validate_imported_eras, data["imported_eras"]
                )
        except Exception:  # noqa: BLE001 - only inspected, never analysed: not worth stopping for
            LOGGER.warning("Imported heating history could not be read", exc_info=True)
        self._saved_eras = self.imported_eras

    async def merge(self, observations):
        live = list(self.observations)
        combined, decisions = await self.hass.async_add_executor_job(
            _backfill_samples, observations, live
        )
        # Capture remains live while the executor compares the two timelines.
        cutoff = live[-1]["time"] if live else -math.inf
        newer = [
            p
            for p in self.observations
            if p["time"] > cutoff or (p["time"] == cutoff and p is not live[-1])
        ]
        if newer:
            combined = by_time(combined, newer)
        context = {p["time"] for p in self.decision_context}
        self.decision_context = by_time(decisions, self.decision_context)[-MAX_CONTEXT_POINTS:]
        self._queue(
            self._series("ctx"), [p for p in self.decision_context if p["time"] not in context]
        )
        known = {p["time"] for p in self.observations}
        self.observations = combined
        self.limit()
        self._queue(self._series("obs"), [p for p in self.observations if p["time"] not in known])

    def append(self, point):
        if point.get("intent") and (
            not self.decision_context
            or point["time"] - self.decision_context[-1]["time"] >= SAMPLE_SECONDS
        ):
            context = {"time": point["time"], "intent": point["intent"]}
            self.decision_context.append(context)
            self.decision_context = self.decision_context[-MAX_CONTEXT_POINTS:]
            self._queue(self._series("ctx"), [context])
        point = {k: v for k, v in point.items() if k != "intent"}
        if self.observations and self.observations[-1]["time"] == point["time"]:
            self.observations[-1] = point
        else:
            self.observations.append(point)
        # Of two records for one moment the later is kept when the files are read.
        self._queue(self._series("obs"), [point])
        self.limit()

    def limit(self):
        if len(self.observations) > MAX_POINTS:
            self.observations = self.observations[-MAX_POINTS:]
            self.truncated = True

    def prune(self, now):
        cutoff = now - 15 * 86400
        self.decision_context = [p for p in self.decision_context if p["time"] >= cutoff]
        before = [p for p in self.observations if p["time"] < cutoff]
        self.observations = before[-1:] + [p for p in self.observations if p["time"] >= cutoff]

    def _index(self):
        return {
            "schema": INDEX_SCHEMA,
            "signature": self.signature,
            "previous_signature": self.previous_signature,
            "adjustments": list(self.adjustments),
            "truncated": self.truncated,
            "legacy": self._single_file,
        }

    def _write(self, batches, tidy):
        """Executor: add what is new and, once a day, delete the days no longer held."""
        for series, records in batches.items():
            self.segments.append(series, records)
        if tidy is None:
            return
        try:
            self.segments.keep_only(*tidy["keep"])
            for series, oldest in tidy["oldest"].items():
                self.segments.clean(series, oldest)
        except OSError:
            # The records are written, so this must not have them written again.
            LOGGER.warning("Old heating history files could not be deleted", exc_info=True)

    def _tidy(self):
        obs, ctx = self._series("obs"), self._series("ctx")
        keep = [obs, ctx]
        if self.previous_signature is not None:
            keep.append(self._series("obs", self.previous_signature))
        held = {obs: self.observations, ctx: self.decision_context}
        return {"keep": keep, "oldest": {k: v[0]["time"] for k, v in held.items() if v}}

    async def save(self):
        if self.status == "storage_read_only":
            return
        async with self.lock:
            # Records are never changed once queued, and more may be queued meanwhile.
            batches = {series: list(records) for series, records in self.pending.items()}
            now = time.time()
            tidy = self._tidy() if now - self._tidy_at >= 86400 else None
            try:
                await self.hass.async_add_executor_job(self._write, batches, tidy)
                for series, records in batches.items():
                    del self.pending[series][: len(records)]
                if tidy is not None:
                    self._tidy_at = now
                eras = self.imported_eras
                if eras is not self._saved_eras:
                    packed = await self.hass.async_add_executor_job(
                        pack_history, {"schema": SCHEMA_VERSION, "imported_eras": eras}
                    )
                    await self.archive_store.async_save(packed)
                    self._saved_eras = eras
                index = self._index()
                if index != self._saved_index:
                    await self.index_store.async_save(index)
                    self._saved_index = index
                self.status = "ready"
            except Exception:
                self.pending = {k: v[-MAX_POINTS:] for k, v in self.pending.items()}
                self.status = "save_failed"
                LOGGER.exception("Heating history save failed; retaining observations in memory")
