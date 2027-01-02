"""RealFeel boost: a larger share of the comfort correction on raw, windy days.

Each room applies a share of the correction its walls and windows ask for (``trust_k``).
This adds to that share while the weather service's "feels like" temperature is below the
outdoor temperature: so many percentage points for each degree, set per room, up to one
maximum for the house. It never takes any away. The gap is averaged over an hour, so gusts
do not move the targets, and it only counts while the sensor is really being heard.
"""

from __future__ import annotations

import math
from datetime import datetime, timedelta

from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import TemperatureConverter

SECTION = "realfeel"
DEFAULTS = {"sensor": "", "max_points": 30}
MAX_POINTS = (0, 60)
# The gap is averaged over this long, from a sample this often.
WINDOW = timedelta(hours=1)
SAMPLE = timedelta(minutes=5)
# A sensor not heard for this long says nothing about the weather now. Until then the last
# average stands.
MAX_AGE = timedelta(hours=3)
# The gap in use follows the average in steps of this: on real winter weather about three
# moves of a target a day instead of six, for less than 0.1 K off the exact figure.
STEP_K = 1.0
PLAUSIBLE = (-60.0, 60.0)


def realfeel_config(config):
    """The RealFeel section with defaults. No sensor: the boost is off."""
    raw = config.get(SECTION) if isinstance(config, dict) else None
    raw = raw if isinstance(raw, dict) else {}
    sensor, most = raw.get("sensor"), raw.get("max_points")
    good = isinstance(sensor, str) and sensor.startswith("sensor.")
    low, high = MAX_POINTS
    number = isinstance(most, (int, float)) and not isinstance(most, bool)
    return {
        "sensor": sensor if good else "",
        "max_points": int(most) if number and low <= most <= high else DEFAULTS["max_points"],
    }


def extra_share(gap, points, most) -> float:
    """What is added to a room's share of its correction (0-1) for ``gap`` K."""
    if gap is None or gap <= 0 or points <= 0:
        return 0.0
    return min(float(most), points * gap) / 100


class RealFeelTracker:
    """How far "feels like" has been below the outdoor temperature, averaged over an hour."""

    def __init__(self, store, config, reading):
        self._store = store
        self._config = config
        self._reading = reading  # entity id -> State or None
        self.gap: float | None = None  # the one in use
        self.average: float | None = None
        self.status = "off"
        self._samples = self._restored()

    def _restored(self):
        out = []
        try:
            for at, gap in self._store.get("samples") or ():
                at, gap = dt_util.parse_datetime(str(at)), float(gap)
                if at is not None and math.isfinite(gap):
                    out.append((dt_util.as_utc(at), gap))
        except Exception:  # noqa: BLE001 - malformed: start afresh
            return []
        return out

    def _feels_like(self, entity, now):
        """The sensor's temperature in °C, or None when it is missing or too old."""
        state = self._reading(entity)
        try:
            value = float(state.state)
            unit = state.attributes.get("unit_of_measurement")
            if unit not in (None, "°C"):
                value = TemperatureConverter.convert(value, unit, "°C")
            heard = getattr(state, "last_reported", None) or state.last_updated
        except Exception:  # noqa: BLE001 - missing, unavailable or not a temperature
            return None
        if not math.isfinite(value) or not PLAUSIBLE[0] <= value <= PLAUSIBLE[1]:
            return None
        return value if now - heard <= MAX_AGE else None

    def step(self, now: datetime, outdoor) -> bool:
        """Take a sample if one is due and work out the gap. True when there is one to save."""
        entity = self._config()["sensor"]
        if not entity:
            self.gap, self.average, self.status = None, None, "off"
            return False
        if self._store.get("sensor") != entity:
            # Another service's figure: the old samples do not belong with it.
            self._samples, self.gap = [], None
            self._store.set("sensor", entity)
        taken = False
        # A clock set back leaves samples in the future; those go too. (Rooms take turns, and
        # one that started a moment earlier is no such thing.)
        self._samples = [s for s in self._samples if -SAMPLE <= now - s[0] <= MAX_AGE]
        if outdoor is not None and (not self._samples or now - self._samples[-1][0] >= SAMPLE):
            feels = self._feels_like(entity, now)
            if feels is not None:
                self._samples.append((now, outdoor - feels))
                taken = True
        recent = [gap for at, gap in self._samples if now - at < WINDOW]
        if recent:
            self.average, self.status = sum(recent) / len(recent), "ok"
        elif self._samples and self.average is None:
            self.average, self.status = self._samples[-1][1], "waiting"
        elif self._samples:
            self.status = "waiting"
        else:
            self.gap, self.average, self.status = None, None, "no_reading"
        if self.average is not None and (
            self.gap is None or abs(self.average - self.gap) >= STEP_K
        ):
            self.gap = round(self.average, 1)
        if taken:
            self._store.set(
                "samples", [[at.isoformat(), round(gap, 2)] for at, gap in self._samples]
            )
        return taken

    def report(self) -> dict:
        cfg = self._config()
        return {
            "status": self.status,
            "sensor": cfg["sensor"] or None,
            "gap_k": self.gap,
            "average_gap_k": None if self.average is None else round(self.average, 2),
            "max_points": cfg["max_points"],
        }
