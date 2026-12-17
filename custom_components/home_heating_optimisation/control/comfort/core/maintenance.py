"""Short-term room cooling forecast for occupied comfort periods."""

from collections import deque
from datetime import datetime, timedelta
from statistics import median_low

HISTORY = timedelta(minutes=30)
LOOKAHEAD = timedelta(minutes=20)
MAX_GAP = timedelta(minutes=6)
MAX_PUSH_K = 0.3
EARLY_MARGIN_K = 0.1


class CoolingTrend:
    """Keep only continuous observations for one sensor and one air goal."""

    def __init__(self):
        self._samples: deque[tuple[datetime, float]] = deque()
        self._key = None
        self._last_start: datetime | None = None
        self._active = False

    def clear(self):
        self._samples.clear()
        self._active = False

    def push(self, now, source, goal, air, limit, period_s) -> float:
        samples = self._samples
        key = (source, goal)
        if self._key != key or (samples and not timedelta() <= now - samples[-1][0] <= MAX_GAP):
            self.clear()
        self._key = key
        while samples and now - samples[0][0] > HISTORY:
            samples.popleft()
        # Extra refreshes within a minute must not give one reading more weight.
        if not samples or now - samples[-1][0] >= timedelta(minutes=1):
            samples.append((now, air))
        else:
            samples[-1] = (samples[-1][0], air)

        if not self._falling(now, goal, air):
            self._active = False
            return 0.0
        if not self._active:
            if self._last_start and (now - self._last_start).total_seconds() < period_s:
                return 0.0
            self._last_start = now
            self._active = True
        return min(MAX_PUSH_K, limit)

    def _falling(self, now, goal, air):
        # Leave recovery to the normal shortfall control. Stop on a rebound.
        if not -EARLY_MARGIN_K - 1e-6 <= goal - air < 0.2 - 1e-6:
            return False
        samples = self._samples
        span = now - samples[0][0]
        if span < timedelta(minutes=20):
            return False
        early = [v for t, v in samples if now - t >= span * 2 / 3]
        middle = [v for t, v in samples if span / 3 <= now - t < span * 2 / 3]
        recent = [v for t, v in samples if now - t < span / 3]
        if min(len(early), len(middle), len(recent)) < 2 or air > min(recent):
            return False
        if self._confirmed_decline(now, air):
            return True
        if air > goal + 1e-6:
            return False
        # An observed intermediate level rules out a single step down. Use the
        # full elapsed time for a conservative extrapolation to the lower band.
        start, mid = median_low(early), median_low(middle)
        return (
            start - mid >= 0.1 - 1e-6
            and mid - air >= 0.1 - 1e-6
            and air - (start - air) * (LOOKAHEAD / span) <= goal - 0.2 + 1e-6
        )

    def _confirmed_decline(self, now, air):
        """Catch a recent second step before it reaches the middle third."""
        # A single low reading near the goal can be sensor jitter.
        if not any(
            timedelta(minutes=2) <= now - t < timedelta(minutes=5) and v == air
            for t, v in self._samples
        ):
            return False
        first = [v for t, v in self._samples if now - t >= timedelta(minutes=15)]
        middle = [
            v for t, v in self._samples if timedelta(minutes=5) <= now - t < timedelta(minutes=15)
        ]
        if min(len(first), len(middle)) < 2:
            return False
        mid = median_low(middle)
        return median_low(first) - mid >= 0.1 - 1e-6 and mid - air >= 0.1 - 1e-6
