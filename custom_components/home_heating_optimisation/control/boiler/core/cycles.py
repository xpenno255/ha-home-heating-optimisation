"""Read-only observations. Relay states are not proof of water flow."""

from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta
from statistics import median


@dataclass(frozen=True)
class Opportunity:
    phase: str
    remaining_min: float
    wait_min: float


class CallHistory:
    """Learn regular call endings and typical pauses, using only past transitions."""

    def __init__(self):
        self.ends = deque(maxlen=18)
        self.pauses = deque(maxlen=6)
        self.pause_start = None
        self.on = None

    def observe(self, now, on, hot_water):
        if on is None or hot_water is not False:
            if hot_water is not True:
                self.ends.clear()
                self.pauses.clear()
            self.pause_start = None
            self.on = None
            return
        if self.on is True and not on:
            self.ends.append(now)
            self.pause_start = now
        elif self.on is False and on and self.pause_start:
            pause = (now - self.pause_start).total_seconds() / 60
            if 0 < pause <= 20:
                self.pauses.append((now, pause))
        self.on = on

    def estimate(self, now):
        if not self.ends or self.on is None:
            return None
        age = (now - self.ends[-1]).total_seconds() / 60
        pauses = [p for t, p in self.pauses if timedelta() <= now - t <= timedelta(hours=6)]
        if len(pauses) < 2 or not 0 <= age <= 180:
            return None
        gap = median(pauses)
        if not self.on:
            if self.pause_start is None or age >= gap:
                return None
            return Opportunity("between_calls", 0, gap - age)
        # Learn the phase from several aligned stops. Long calls, skipped
        # cycles and cylinder charges need not end on a cycle boundary.
        ends = [t for t in self.ends if now - t <= timedelta(hours=6)]
        intervals = [(y - x).total_seconds() / 60 for x, y in zip(ends, ends[1:])]
        for period in (10, 20):
            if gap >= period or not any(abs(i - period) <= 1 for i in intervals):
                continue
            offsets = [(self.ends[-1] - t).total_seconds() / 60 for t in ends]
            aligned = [x for x in offsets if abs(x - round(x / period) * period) <= 1]
            if len({round(x / period) for x in aligned}) >= 3:
                remaining = period - age % period
                return Opportunity("heating", remaining, remaining + gap)
        return None


@dataclass(frozen=True)
class Reading:
    call: bool | None
    heating: bool | None
    water: bool | None
    flame: bool | None
    flow: float | None
    target: float | None


class Circulation:
    """Capture sustained mismatches and peaks, including residual heat after shutdown."""

    GRACE = timedelta(seconds=20)
    AFTER = timedelta(seconds=90)
    PEAK_C = 80.0

    def __init__(self):
        self.reset()
        self.last_event = None
        self.count = 0

    def reset(self):
        """Discard an incomplete burn without losing completed evidence."""
        self.previous = None
        self.start = self.stop = self.since = None
        self.kind = self.flag = None
        self.peak = self.target = self.at_peak = None
        self.overlap = 0
        self.call_at_mismatch = None

    def _finish(self):
        event = None
        if self.start and (self.flag or (self.peak is not None and self.peak >= self.PEAK_C)):
            event = {
                "outcome": "shadow",
                "event": self.flag or "high_flow_temperature",
                "started_at": self.start.isoformat(),
                "burn_seconds": round((self.stop - self.start).total_seconds()),
                "overlap_seconds": self.overlap,
                "peak_c": self.peak,
                "peak_at": self.at_peak.isoformat() if self.at_peak else None,
                "target_at_peak_c": self.target,
                "call_at_mismatch": self.call_at_mismatch,
                "high_flow_temperature": self.peak is not None and self.peak >= self.PEAK_C,
            }
            self.last_event = event
            self.count += 1
        self.reset()
        return event

    def observe(self, now: datetime, reading: Reading):
        prev = self.previous
        event = None
        if self.stop and (reading.flame or now - self.stop >= self.AFTER):
            event = self._finish()
        # Never infer an ignition on startup or across missing telemetry.
        if reading.flame is None or reading.water is not False or reading.heating is None:
            self.reset()
            return event
        self.previous = reading
        if reading.flame and prev and prev.flame is False:
            self.start = now
        if not self.start:
            return event
        if reading.flow is not None and (self.peak is None or reading.flow > self.peak):
            self.peak, self.target, self.at_peak = reading.flow, reading.target, now
        if not reading.flame and not self.stop:
            self.stop = now
        if self.since:
            elapsed = now - self.since
            self.overlap = max(self.overlap, round(elapsed.total_seconds()))
            if elapsed >= self.GRACE and not self.flag:
                self.flag = self.kind
            if reading.heating or not reading.flame:
                self.since = None
        if reading.flame and not reading.heating and not self.since:
            self.since = now
            self.kind = "started_with_valves_off" if now == self.start else "heating_relay_dropped"
            if not self.flag:
                self.call_at_mismatch = reading.call
        return event

    def report(self):
        return {
            "mode": "shadow",
            "mismatch": self.flag if self.since else None,
            "events_since_start": self.count,
            "last_event": self.last_event,
        }
