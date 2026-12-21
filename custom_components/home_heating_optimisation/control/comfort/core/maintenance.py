"""Short-term room cooling forecast for occupied comfort periods."""

from collections import deque
from datetime import datetime, timedelta
from statistics import median_low

HISTORY = timedelta(minutes=30)
LOOKAHEAD = timedelta(minutes=20)
MAX_GAP = timedelta(minutes=6)
MAX_PUSH_K = 0.3
EARLY_MARGIN_K = 0.1
# The air goal is rounded to 0.1 K and flickers between two values as the weather moves.
# That is the same goal: only a larger change starts the history again.
GOAL_FLICKER_K = 0.1


class CoolingTrend:
    """Keep only continuous observations for one sensor and one air goal.

    ``_key`` is the sensor and the goal the history began under; ``_goal`` is the goal now,
    which may flicker around it and is the one every forecast is judged against.
    """

    def __init__(self):
        self._samples: deque[tuple[datetime, float]] = deque()
        self._key = None
        self._goal = None
        self._last_start: datetime | None = None
        self._brake = None
        self._active = False

    def clear(self):
        self._brake = None
        self._samples.clear()
        self._active = False

    def observe(self, now, source, goal, air):
        samples = self._samples
        key = self._key
        same = key and key[0] == source and abs(key[1] - goal) <= GOAL_FLICKER_K + 1e-6
        if not same or (samples and not timedelta() <= now - samples[-1][0] <= MAX_GAP):
            self.clear()
        if not samples:
            self._key = (source, goal)
        self._goal = goal
        while samples and now - samples[0][0] > HISTORY:
            samples.popleft()
        # Extra refreshes within a minute must not give one reading more weight.
        if not samples or now - samples[-1][0] >= timedelta(minutes=1):
            samples.append((now, air))
        else:
            samples[-1] = (samples[-1][0], air)

    def brake_cap(self, now, limit):
        """Bridge brief forecast gaps while the room remains level or warmer."""
        if not self._samples or not timedelta() <= now - self._samples[-1][0] <= MAX_GAP:
            self._brake = None
            return None
        air = self._samples[-1][1]
        cap = self._forecast_cap(now, limit)
        if self._brake:
            at, previous_air, previous_cap = self._brake
            if now - at < timedelta(minutes=6) and air >= previous_air:
                if cap is None or cap > previous_cap:
                    return max(-limit, previous_cap)
        self._brake = (now, air, cap) if cap is not None else None
        return cap

    def _forecast_cap(self, now, limit):
        """Cap the zone push only on a sustained approach to the air goal."""
        goal = self._goal
        air = self._samples[-1][1]
        if air < goal - 0.3 - 1e-6:
            return None
        groups = [[], [], []]
        for t, value in self._samples:
            age = (now - t).total_seconds() / 60
            if age <= 20:
                groups[0 if age >= 13 else 1 if age >= 5 else 2].append((t, value))
        if any(not g for g in groups):
            return None
        first, middle, recent = (median_low([v for _, v in g]) for g in groups)
        if (
            middle - first < 0.1 - 1e-6
            or recent - middle < 0.1 - 1e-6
            or air < max(v for _, v in groups[2])
        ):
            return None
        # Extrapolate conservatively using the full window between observations.
        span = now - groups[0][0][0]
        projected = recent + (recent - first) * (LOOKAHEAD / span)
        if projected < goal - 1e-6:
            return None
        if air >= goal and projected >= goal + 0.3 - 1e-6:
            return -min(0.3, limit)
        return 0.0

    def push(self, now, source, goal, air, limit, period_s) -> float:
        self.observe(now, source, goal, air)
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

    def cycle_forecast(self, now, opportunity):
        """Read the accepted trend without changing live cooldown or learned state."""
        if not self._samples or not opportunity:
            return None
        span = (now - self._samples[0][0]).total_seconds() / 60
        if span < 20:
            return None
        goal = self._goal
        air = self._samples[-1][1]
        # Project to the next call plus a small allowance for radiator response.
        horizon = min(20, opportunity.wait_min + 4)
        readings = [((now - t).total_seconds() / 60, v) for t, v in self._samples]
        first = [v for age, v in readings if age >= 15]
        mid = [v for age, v in readings if 3 <= age < 12]
        recent = [v for age, v in readings if age < 5]
        if min(len(first), len(mid), len(recent)) < 2:
            return None
        start, middle = median_low(first), median_low(mid)
        predicted = air - max(0, start - air) * horizon / span
        # A second drop matters sooner when a long pause is looming. Require
        # three distinct levels, and leave established deficits to recovery.
        early = (
            opportunity.remaining_min <= 6
            and opportunity.wait_min >= 5
            and goal - 0.2 + 1e-6 < air <= goal + 0.2 + 1e-6
            and air <= min(recent)
            and start - middle >= 0.1 - 1e-6
            and middle - air >= 0.1 - 1e-6
            and predicted <= goal + 1e-6
        )
        return {
            "phase": opportunity.phase,
            "remaining_min": round(opportunity.remaining_min, 1),
            "wait_min": round(opportunity.wait_min, 1),
            "horizon_min": round(horizon, 1),
            "predicted_air_c": round(predicted, 2),
            "goal_c": goal,
            "air_c": air,
            "early": early,
        }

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
