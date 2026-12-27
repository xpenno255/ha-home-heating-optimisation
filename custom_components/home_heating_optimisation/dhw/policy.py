"""Pure, clock-injected rules for the DHW target schedule.

HHO only changes the cylinder setpoint. Evohome keeps the DHW schedule, the
on/off decision and its own cutoff; nothing here forces or blocks a charge.
"""

import math
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

SECTION = "dhw_schedule"
WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
MIN_TARGET, MAX_TARGET, TARGET_STEP = 35.0, 85.0, 0.5
DEFAULTS = {
    "enabled": False,
    "water_heater_entity": None,
    "demand_entity": None,
    "cylinder_temp_entity": None,
    "normal_target": 50.0,
    "high_target": 60.0,
    "weekdays": [],
    "window_start": "04:00:00",
    "window_end": "06:00:00",
    # Changes only on explicit enable or a new normal target: permits one normal-target write
    # and re-arms a paused schedule. Unrelated saves and restarts keep it.
    "revision": None,
}
ENTITY_FIELDS = ("water_heater_entity", "demand_entity", "cylinder_temp_entity")
# Charge completion needs this long of continuous, valid, off demand.
OFF_DWELL_SECONDS = 600
# A session opens late (after a restart, a boost or a hold) only with this much of its
# window left, or half the window when that is shorter.
MIN_REMAINING = timedelta(minutes=45)
# A window may begin on the evening before, but a longer one is a slip of the keyboard.
LONGEST_OVERNIGHT = timedelta(hours=12)
SOURCE_STALE = timedelta(minutes=30)
UNAVAILABLE = ("unavailable", "unknown", "none", "")
TEMPORARY_MODES = ("temporary_override", "countdown_override")


def parse_time(value):
    if isinstance(value, time):
        return value
    try:
        return time.fromisoformat(str(value))
    except TypeError, ValueError:
        return None


def valid_target(value):
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
        and MIN_TARGET <= value <= MAX_TARGET
        and float(value * 2).is_integer()
    )


def dhw_config(config):
    """Normalised section; unknown keys are dropped, missing ones take defaults."""
    raw = config.get(SECTION) if isinstance(config, dict) else None
    raw = raw if isinstance(raw, dict) else {}
    out = {**DEFAULTS, **{k: raw[k] for k in DEFAULTS if k in raw}}
    out["enabled"] = bool(out["enabled"])
    for key in ENTITY_FIELDS:
        out[key] = out[key] if isinstance(out[key], str) and out[key] else None
    for key in ("normal_target", "high_target"):
        try:
            out[key] = float(out[key])
        except TypeError, ValueError:
            out[key] = DEFAULTS[key]
    days = out["weekdays"] if isinstance(out["weekdays"], list) else []
    out["weekdays"] = [d for d in WEEKDAYS if d in days]
    for key in ("window_start", "window_end"):
        parsed = parse_time(out[key])
        out[key] = (parsed or parse_time(DEFAULTS[key])).isoformat()
    out["revision"] = out["revision"] if isinstance(out["revision"], str) else None
    return out


def validation_error(values):
    """First problem with a submitted section, as an options-flow error key."""
    normal, high = values.get("normal_target"), values.get("high_target")
    if not valid_target(normal) or not valid_target(high) or high <= normal:
        return "dhw_invalid_targets"
    start, end = parse_time(values.get("window_start")), parse_time(values.get("window_end"))
    if start is None or end is None or start == end:
        return "dhw_invalid_window"
    if start > end:
        any_day = date(2026, 1, 1)
        length = datetime.combine(any_day + timedelta(days=1), end)
        if length - datetime.combine(any_day, start) > LONGEST_OVERNIGHT:
            return "dhw_invalid_window"
    if values.get("enabled") and not all(values.get(k) for k in ENTITY_FIELDS):
        return "dhw_missing_entity"
    return None


def usable(cfg):
    return cfg["enabled"] and all(cfg[k] for k in ENTITY_FIELDS)


def _number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def read_params(state):
    """RAMSES setpoint, overrun and differential; None unless all three are usable."""
    if state is None or state.state in UNAVAILABLE:
        return None
    params = state.attributes.get("params")
    cfg = params.get("config") if isinstance(params, dict) else None
    if not isinstance(cfg, dict):
        return None
    setpoint, overrun, differential = (cfg.get(k) for k in ("setpoint", "overrun", "differential"))
    if not all(_number(v) for v in (setpoint, overrun, differential)):
        return None
    return {
        "setpoint": float(setpoint),
        "overrun": int(overrun),
        "differential": float(differential),
    }


def params_equal(a, b):
    return (
        a is not None
        and b is not None
        and all(
            abs(float(a[k]) - float(b[k])) < 0.01 for k in ("setpoint", "overrun", "differential")
        )
    )


def _mode(state):
    if state is None:
        return None
    mode = state.attributes.get("mode")
    if not isinstance(mode, dict):
        params = state.attributes.get("params")
        mode = params.get("mode") if isinstance(params, dict) else None
    return mode if isinstance(mode, dict) else None


def read_mode(state):
    mode = _mode(state)
    return mode.get("mode") if mode and isinstance(mode.get("mode"), str) else None


def read_allowed(state):
    """Whether Evohome currently allows DHW heating; None when not known.

    This is permission only, never evidence that the cylinder is charging.
    """
    mode = _mode(state)
    if mode and isinstance(mode.get("active"), bool):
        return mode["active"]
    if state is not None and state.state == "off":
        return False
    return None


def _fresh(state, now):
    seen = getattr(state, "last_reported", None) or state.last_updated
    return timedelta(0) <= now - seen <= SOURCE_STALE


def demand_value(state, now):
    """Physical DHW demand: True, False, or None when missing, unavailable or stale."""
    if state is None or state.state in UNAVAILABLE or not _fresh(state, now):
        return None
    if state.state in ("on", "off"):
        return state.state == "on"
    try:
        value = float(state.state)
    except TypeError, ValueError:
        return None
    return value > 0 if math.isfinite(value) else None


def temperature_value(state, now):
    if state is None or state.state in UNAVAILABLE or not _fresh(state, now):
        return None
    try:
        value = float(state.state)
    except TypeError, ValueError:
        return None
    if state.attributes.get("unit_of_measurement") == "°F":
        value = (value - 32) * 5 / 9
    return value if math.isfinite(value) and -20 <= value <= 110 else None


def window(day: date, cfg, zone):
    """Timezone-aware start and end of the local window that ends on one calendar day.

    A start later than the end is on the evening before. The cylinder sensor asks for the
    target only every 4 hours, and reports often only near the target it was told, so the
    target is best raised at least that long before the hot water comes on.
    """
    start, end = parse_time(cfg["window_start"]), parse_time(cfg["window_end"])
    begins = day - timedelta(days=1) if start > end else day
    return datetime.combine(begins, start, tzinfo=zone), datetime.combine(day, end, tzinfo=zone)


def _days(now, cfg, zone):
    """Today and tomorrow, whose window may begin tonight: those with a session."""
    today = now.astimezone(zone).date()
    days = (today, today + timedelta(days=1))
    return [day for day in days if WEEKDAYS[day.weekday()] in cfg["weekdays"]]


def schedule_key(cfg):
    """Identifies when the schedule was set up: a new key arms it afresh."""
    return "|".join(
        (cfg["revision"] or "", ",".join(cfg["weekdays"]), cfg["window_start"], cfg["window_end"])
    )


def latest_opening(start, end):
    """The last moment a session may still open."""
    return end - min(MIN_REMAINING, (end - start) / 2)


def session_due(now, cfg, zone, armed_since, consumed):
    """The window to open now, if any.

    ``armed_since`` is when this schedule was enabled or last changed, kept over restarts:
    enabling it mid-window never raises at once, while a start missed by a restart still
    opens late. ``consumed`` is a high-watermark of local dates: clock or DST repeats never
    open a date twice.
    """
    if armed_since is None:
        return None
    for day in _days(now, cfg, zone):
        if consumed is not None and day.isoformat() <= consumed:
            continue
        start, end = window(day, cfg, zone)
        if armed_since <= start <= now <= latest_opening(start, end):
            return day, start, end
    return None


def session_missed(now, cfg, zone, armed_since, consumed):
    """The date of the latest scheduled session that can no longer open and never did."""
    if armed_since is None or not cfg["weekdays"]:
        return None
    today = now.astimezone(zone).date()
    for offset in range(8):
        day = today - timedelta(days=offset)
        if WEEKDAYS[day.weekday()] not in cfg["weekdays"]:
            continue
        start, end = window(day, cfg, zone)
        if now <= latest_opening(start, end):
            continue
        if start < armed_since or (consumed is not None and day.isoformat() <= consumed):
            return None
        return day
    return None


def planned_target(cfg, local, now_set=None):
    """The target a charge that begins at this local time is meant to have."""
    if cfg["enabled"]:
        for day in _days(local, cfg, local.tzinfo):
            start, end = window(day, cfg, local.tzinfo)
            if start <= local < end:
                return cfg["high_target"]
    return cfg["normal_target"] if cfg["enabled"] or now_set is None else now_set


def next_window(now, cfg, zone):
    if not cfg["weekdays"]:
        return None
    today = now.astimezone(zone).date()
    for offset in range(9):
        day = today + timedelta(days=offset)
        if WEEKDAYS[day.weekday()] in cfg["weekdays"]:
            start, _ = window(day, cfg, zone)
            if start > now:
                return start
    return None


@dataclass
class Evidence:
    """First-session charge evidence, counted from the moment of the request."""

    charged: bool = False
    reached: bool = False
    off_since: float | None = None
    schedule_off: bool = False
    was_off: bool = False
    early: bool = False  # the session began hours before Evohome's hot water period...
    schedule_on: bool = False  # ...which has been seen to come on since

    def observe(self, mono, demand, temperature, allowed, high, scheduled=True):
        if demand is True:
            self.charged = True
            self.off_since = None
        elif demand is None:
            # Unknown or stale demand never counts towards the off dwell.
            self.off_since = None
        elif self.charged and self.off_since is None:
            self.off_since = mono
        if self.charged and temperature is not None and temperature >= high:
            self.reached = True
        # An inactive mode can be the previous day's (live 10 Oct), so it counts only once
        # demand has stayed off for the whole dwell: see ``result``.
        # On at first is the evening's own period, or an old reading of it: only one that comes
        # on after an "off" is the session's.
        if self.early and not self.schedule_on and self.was_off and allowed and scheduled:
            # Whatever was heated before says nothing about it, unless it did the whole work.
            self.schedule_on = True
            if not self.reached:
                self.charged, self.off_since = demand is True, None
        self.was_off = self.was_off or allowed is False
        self.schedule_off = allowed is False

    @property
    def begun(self):
        """The session's own charge has begun, or an earlier one did its work."""
        return self.reached or (self.charged and (self.schedule_on or not self.early))

    def result(self, mono):
        """An early end established by evidence, or None to keep waiting."""
        if self.off_since is None or mono - self.off_since < OFF_DWELL_SECONDS:
            return None
        if self.reached:
            return "complete"
        # A boost, or an earlier charge still heard as on, that ends before Evohome's period
        # has begun is not the session.
        over = self.schedule_off and (self.schedule_on or not self.early)
        return "incomplete" if over else None

    def deadline_outcome(self):
        if not self.charged:
            return "no_charge"
        if not self.reached:
            return "target_not_reached"
        return "insufficient_evidence"
