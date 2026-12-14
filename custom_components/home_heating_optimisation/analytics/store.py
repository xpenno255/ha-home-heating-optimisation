"""Bounded private history, isolated from legacy integrations' storage."""

import asyncio
import base64
import json
import logging
import math
import zlib

from homeassistant.helpers.storage import Store

from ..const import DOMAIN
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
                "advisor",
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
        for key in ("temperature", "target", "demand", "temperature_updated"):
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


class HistoryStore:
    def __init__(self, hass, entry_id):
        self.hass = hass
        self.decision_context = []
        self.backend = Store(hass, 1, f"{DOMAIN}.{entry_id}.history")
        self.observations = []
        self.adjustments = []
        self.signature = None
        self.previous_era = None
        self.imported_eras = []
        self.status = "ready"
        self.truncated = False
        self.lock = asyncio.Lock()

    async def load(self, signature):
        try:
            data = await self.backend.async_load()
            if data is not None:
                if data.get("schema") not in (1, SCHEMA_VERSION):
                    raise ValueError("unsupported history schema")
                data = await self.hass.async_add_executor_job(unpack_history, data)
                observations = data["observations"]
                adjustments = data["adjustments"]
                if not isinstance(observations, list) or not isinstance(adjustments, list):
                    raise ValueError("invalid history collections")
                for point in observations:
                    validate_point(point)
                if any(a["time"] >= b["time"] for a, b in zip(observations, observations[1:])):
                    raise ValueError("history timestamps must increase")
                for note in adjustments:
                    if (
                        not isinstance(note, dict)
                        or not finite(note.get("time"))
                        or not isinstance(note.get("note"), str)
                    ):
                        raise ValueError("invalid adjustment")
                self.observations, migrated_context = await self.hass.async_add_executor_job(
                    split_context, observations[-MAX_POINTS:]
                )
                decisions = data.get("decision_context", migrated_context)
                if not isinstance(decisions, list) or any(
                    not isinstance(p, dict)
                    or not finite(p.get("time"))
                    or not isinstance(p.get("intent"), dict)
                    for p in decisions
                ):
                    raise ValueError("invalid decision context")
                self.decision_context = decisions[-MAX_CONTEXT_POINTS:]
                self.adjustments = adjustments[-MAX_ADJUSTMENTS:]
                self.signature = data.get("signature")
                self.previous_era = data.get("previous_era")
                if self.previous_era and "observations" in self.previous_era:
                    self.previous_era["observations"], _ = await self.hass.async_add_executor_job(
                        split_context, self.previous_era["observations"][-MAX_ARCHIVE_POINTS:]
                    )
                self.imported_eras = await self.hass.async_add_executor_job(
                    validate_imported_eras, data.get("imported_eras", [])
                )
                self.truncated = data.get("truncated", False)
            if self.signature != signature:
                if self.observations:
                    # Retain one bounded prior era for inspection, never analyse it as current.
                    self.previous_era = {
                        "signature": self.signature,
                        "observations": self.observations[-MAX_ARCHIVE_POINTS:],
                    }
                self.observations = []
                self.decision_context = []
                self.truncated = False
                self.signature = signature
        except Exception:
            # Preserve unreadable/unsupported files; memory-only collection remains useful.
            self.observations = []
            self.adjustments = []
            self.imported_eras = []
            self.status = "storage_read_only"
            LOGGER.exception("Heating history could not be loaded; preserving the existing file")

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
            by_time = {p["time"]: p for p in combined}
            by_time.update({p["time"]: p for p in newer})
            combined = [by_time[t] for t in sorted(by_time)]
        contexts = {p["time"]: p for p in decisions}
        contexts.update({p["time"]: p for p in self.decision_context})
        self.decision_context = [contexts[t] for t in sorted(contexts)][-MAX_CONTEXT_POINTS:]
        self.observations = combined
        self.limit()

    def append(self, point):
        if point.get("intent") and (
            not self.decision_context
            or point["time"] - self.decision_context[-1]["time"] >= SAMPLE_SECONDS
        ):
            self.decision_context.append({"time": point["time"], "intent": point["intent"]})
            self.decision_context = self.decision_context[-MAX_CONTEXT_POINTS:]
        point = {k: v for k, v in point.items() if k != "intent"}
        if self.observations and self.observations[-1]["time"] == point["time"]:
            self.observations[-1] = point
        else:
            self.observations.append(point)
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

    async def save(self):
        if self.status == "storage_read_only":
            return
        async with self.lock:
            # Points and note dictionaries are immutable after insertion. Copy lists
            # so concurrent capture cannot alter the payload while HA serialises it.
            data = {
                "schema": SCHEMA_VERSION,
                "signature": self.signature,
                "observations": list(self.observations),
                "decision_context": list(self.decision_context),
                "adjustments": list(self.adjustments),
                "previous_era": self.previous_era,
                "imported_eras": list(self.imported_eras),
                "truncated": self.truncated,
            }
            try:
                packed = await self.hass.async_add_executor_job(pack_history, data)
                await self.backend.async_save(packed)
                self.status = "ready"
            except Exception:
                self.status = "save_failed"
                LOGGER.exception("Heating history save failed; retaining observations in memory")
