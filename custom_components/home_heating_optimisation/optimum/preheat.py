"""Pure planning pieces for the morning pre-heat: the plan, its trajectory, hot water.

A plan says when a room should start warming so that it reaches its goal at the
switchpoint, at a gentle flow. The straight-line trajectory (after the room's dead time)
is the yardstick the room is judged against while it warms. Hot water outranks space
heating, so a start just before the next scheduled charge moves to its end; one with useful
heating time before the charge does not wait for it.

Time is injected: nothing here reads the clock.
"""

import math
import statistics
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone

from homeassistant.util import dt as dt_util

# Charge length assumed until enough real charges have been seen.
DEFAULT_CHARGE_MINUTES = 40
MIN_CHARGES = 3
MAX_CHARGES = 10
# Observed charges outside this range are a glitch (a flickering relay, a stuck flag).
CHARGE_RANGE = (5, 180)
# A pre-heat with this long to heat (after its dead time) before a charge does not wait for it.
USEFUL_HEATING_MINUTES = 30

# The model already learns from pulsed heat. Cover only repeated, long pauses
# near the deadline that exceed the time the model has already allowed.
GAP_WINDOW_MIN = 30
MAX_GAP_LEAD_MIN = 10
MIN_GAP_DAYS = 3


def boiler_gap_minutes(burns, local_switch):
    """Median longest pause in the last half hour at this local switch time.

    Only count days bracketed by completed space-heating burns. A hot-water
    charge or an unobserved stretch over 45 minutes makes the day unusable.
    """
    gaps = []
    for days in range(1, 8):
        end = (local_switch - timedelta(days=days)).timestamp()
        start = end - GAP_WINDOW_MIN * 60
        previous = None
        longest = 0.0
        for at, seconds, _, dhw in burns:
            if at + seconds < start - 45 * 60:
                continue
            if dhw:
                if at + seconds > start:
                    break
                previous = None
                continue
            if at > start:
                if previous is None or at - previous > 45 * 60:
                    break
                longest = max(longest, min(at, end) - max(previous, start))
            previous = at + seconds
            if previous >= end:
                gaps.append(longest / 60)
                break
    return round(statistics.median(gaps), 1) if len(gaps) >= MIN_GAP_DAYS else 0.0


def _at(ts):
    return datetime.fromtimestamp(ts, timezone.utc) if ts is not None else None


def _slot_out(slot):
    return [slot[0].timestamp(), slot[1]] if slot else None


def _slot_in(raw):
    try:
        return (_at(float(raw[0])), float(raw[1]))
    except TypeError, ValueError, IndexError:
        return None


@dataclass(frozen=True)
class PreheatPlan:
    """One room's planned warm-up to one upward switchpoint.

    The start time stays fixed once warming begins. A material change in comfort
    requirement revises the goal and excludes the episode from lead learning.
    """

    room_id: str
    key: int  # the switchpoint's timestamp: one plan per warm-up
    start_at: datetime
    switch_at: datetime
    schedule_target: float
    goal: float
    start_temp: float
    # Dead time before the room responds, then minutes to climb from start_temp to goal.
    delay_minutes: float
    climb_minutes: float
    planned_minutes: int  # start to switchpoint, margin included
    late_risk_minutes: int = 0  # predicted minutes past the switchpoint (hot water or lead cap)
    plan_factor: float = 1.0
    started: bool = False
    started_at: datetime | None = None
    planned_journaled: bool = False
    arrived_at: datetime | None = None
    peak_temp: float | None = None
    # The latest start that still arrives by the switchpoint at the boost flow (the most a
    # hot water charge may delay it), and what the start actually waited and why.
    latest_start: datetime | None = None
    dhw_wait_minutes: float = 0.0
    start_reason: str = ""
    # The room's temperature at the switchpoint, as far as it could be established: what
    # the next start learns from. None until the capture is finalised, and when it failed.
    switch_temp: float | None = None
    # The last qualified report at or before the switchpoint and the first after it, each
    # ``(report time, value)``; the finalised capture (method, times, values, gap, reason).
    obs_before: tuple | None = None
    obs_after: tuple | None = None
    capture: dict | None = None
    # A restart or reload between the start and the capture: the outcome is still
    # reported, but it teaches nothing.
    interrupted: bool = False
    # A hot water charge was running when this pre-heat was due to begin, however briefly.
    dhw_held: bool = False
    # Minutes of lead added (or, negative, taken off) from earlier arrivals at this time.
    lead_bias_minutes: float = 0.0
    # A changed goal still needs heat, but cannot teach the original start time.
    original_goal: float | None = None
    gap_lead_minutes: float = 0.0
    # Keep the first arrival for diagnosis, but don't learn an early start
    # from a room which subsequently slipped below the band before the rise.
    lost_band: bool = False
    recovering: bool = False
    # The start was kept although a hot water charge is scheduled before the switchpoint.
    charge_ahead: bool = False
    # While the room's model of 0.40 hands over to today's (see ``carried_lead``): the stored
    # extra lead when this was planned, and what each model allowed for this warm-up.
    learnt_bias_minutes: float | None = None
    model_minutes: float | None = None
    model_minutes_then: float | None = None

    @staticmethod
    def recovery_threshold(tolerance):
        return max(0.0, tolerance - 0.1)

    def observe(self, now, temp, tolerance):
        """Recover a lost arrival until one sensor step inside the band."""
        short = round(self.goal - temp, 4)
        arrived = self.arrived_at
        if arrived is None and short <= tolerance:
            arrived = now
        lost, recovering = self.lost_band, self.recovering
        if arrived is not None and now < self.switch_at:
            if short > tolerance:
                lost = recovering = True
            elif short <= self.recovery_threshold(tolerance) + 1e-9:
                recovering = False
        return replace(
            self,
            arrived_at=arrived,
            peak_temp=temp if self.peak_temp is None else max(temp, self.peak_temp),
            lost_band=lost,
            recovering=recovering,
        )

    @property
    def begin(self):
        """When the room actually began warming: the start, or later if it was held back."""
        return self.started_at or self.start_at

    def expected_at(self, now):
        """Where a room on plan would be: flat through the dead time, then a straight climb."""
        elapsed = (now - self.begin).total_seconds() / 60 - self.delay_minutes
        if elapsed <= 0:
            return self.start_temp
        if self.climb_minutes <= 0 or elapsed >= self.climb_minutes:
            return max(self.goal, self.start_temp)
        return self.start_temp + (self.goal - self.start_temp) * elapsed / self.climb_minutes

    def on_plan_k(self, now, temp):
        """Actual minus expected, kelvin (negative: behind plan); None before the start."""
        if not self.started or temp is None:
            return None
        return round(temp - self.expected_at(now), 2)

    def to_dict(self):
        return {
            "room_id": self.room_id,
            "key": self.key,
            "start_ts": self.start_at.timestamp(),
            "switch_ts": self.switch_at.timestamp(),
            "schedule_target": self.schedule_target,
            "goal": self.goal,
            "original_goal": self.original_goal,
            "start_temp": self.start_temp,
            "delay_minutes": self.delay_minutes,
            "climb_minutes": self.climb_minutes,
            "planned_minutes": self.planned_minutes,
            "late_risk_minutes": self.late_risk_minutes,
            "plan_factor": self.plan_factor,
            "started": self.started,
            "started_ts": self.started_at.timestamp() if self.started_at else None,
            "planned_journaled": self.planned_journaled,
            "arrived_ts": self.arrived_at.timestamp() if self.arrived_at else None,
            "peak_temp": self.peak_temp,
            "latest_ts": self.latest_start.timestamp() if self.latest_start else None,
            "dhw_wait_minutes": self.dhw_wait_minutes,
            "start_reason": self.start_reason,
            "switch_temp": self.switch_temp,
            "lead_bias_minutes": self.lead_bias_minutes,
            "gap_lead_minutes": self.gap_lead_minutes,
            "lost_band": self.lost_band,
            "recovering": self.recovering,
            "obs_before": _slot_out(self.obs_before),
            "obs_after": _slot_out(self.obs_after),
            "capture": self.capture,
            "interrupted": self.interrupted,
            "dhw_held": self.dhw_held,
            "charge_ahead": self.charge_ahead,
            "learnt_bias_minutes": self.learnt_bias_minutes,
            "model_minutes": self.model_minutes,
            "model_minutes_then": self.model_minutes_then,
        }

    @classmethod
    def from_dict(cls, raw):
        return cls(
            room_id=str(raw["room_id"]),
            key=int(raw["key"]),
            start_at=_at(raw["start_ts"]),
            switch_at=_at(raw["switch_ts"]),
            schedule_target=float(raw["schedule_target"]),
            goal=float(raw["goal"]),
            original_goal=raw.get("original_goal"),
            start_temp=float(raw["start_temp"]),
            delay_minutes=float(raw["delay_minutes"]),
            climb_minutes=float(raw["climb_minutes"]),
            planned_minutes=int(raw["planned_minutes"]),
            late_risk_minutes=int(raw.get("late_risk_minutes") or 0),
            plan_factor=float(raw.get("plan_factor") or 1.0),
            started=bool(raw.get("started")),
            started_at=_at(raw.get("started_ts")),
            planned_journaled=bool(raw.get("planned_journaled")),
            arrived_at=_at(raw.get("arrived_ts")),
            peak_temp=raw.get("peak_temp"),
            latest_start=_at(raw.get("latest_ts")),
            dhw_wait_minutes=float(raw.get("dhw_wait_minutes") or 0.0),
            start_reason=str(raw.get("start_reason") or ""),
            switch_temp=raw.get("switch_temp"),
            lead_bias_minutes=float(raw.get("lead_bias_minutes") or 0.0),
            gap_lead_minutes=float(raw.get("gap_lead_minutes") or 0.0),
            lost_band=bool(raw.get("lost_band")),
            recovering=bool(raw.get("recovering")),
            obs_before=_slot_in(raw.get("obs_before")),
            obs_after=_slot_in(raw.get("obs_after")),
            capture=raw.get("capture") if isinstance(raw.get("capture"), dict) else None,
            interrupted=bool(raw.get("interrupted")),
            dhw_held=bool(raw.get("dhw_held")),
            charge_ahead=bool(raw.get("charge_ahead")),
            learnt_bias_minutes=raw.get("learnt_bias_minutes"),
            model_minutes=raw.get("model_minutes"),
            model_minutes_then=raw.get("model_minutes_then"),
        )

    def start(self, now, temp, reason="planned", margin_minutes=0):
        """The latched copy: the plan from the moment the pre-heat began.

        Starting after the planned start (held back by hot water) records the wait, and the
        late risk is raised to what arrival from now would be.
        """
        began = max(now, self.start_at)
        wait = round((began - self.start_at).total_seconds() / 60, 1)
        heating = self.delay_minutes + self.climb_minutes + margin_minutes
        late = math.ceil((began + timedelta(minutes=heating) - self.switch_at).total_seconds() / 60)
        return replace(
            self,
            started=True,
            started_at=began,
            start_temp=self.start_temp if temp is None else temp,
            dhw_wait_minutes=wait,
            start_reason=reason,
            late_risk_minutes=max(self.late_risk_minutes, late),
        )


# Learning the lead from how a pre-heat turned out. A room within the comfort tolerance of
# its goal has arrived, both for the arrival time and at the switchpoint: one line for both
# (until 0.36.2 the switchpoint was held to 0.2 K while arrival meant 0.3 K, so a room that
# had arrived and stayed put was still scored short). A shortfall or an overshoot at the
# switchpoint is turned into minutes at the pace the plan itself climbed at, without the
# learnt lead in it. A room that arrived more than EARLY_ARRIVAL_MINUTES before the
# switchpoint and is still on its goal there started that much too early, which only ever
# takes back extra lead that was learnt: it never moves a start to later than the model's
# own plan (an overshoot at the switchpoint can). The extra lead stays within the limits
# below, and one arrival never moves it by more than LEAD_STEP_MAX.
ARRIVAL_TOLERANCE_K = 0.3
EARLY_ARRIVAL_MINUTES = 10.0
LEAD_BIAS_MIN = -30.0
LEAD_BIAS_MAX = 60.0
LEAD_STEP_MAX = 20.0
# How much of the way from the model of 0.40 to today's each arrival takes a learnt lead.
HANDOVER_STEP = 0.25


# Capturing the temperature at the switchpoint. Reports are kept only inside this window
# either side of it, and the capture is finalised once the window has closed. Two reports
# that bracket the switchpoint no further apart than BRACKET_SPAN are interpolated;
# failing that the nearest report counts if it is within NEAREST of the switchpoint.
CAPTURE_WINDOW = timedelta(minutes=15)
BRACKET_SPAN = timedelta(minutes=25)
NEAREST = timedelta(minutes=10)


def note_report(plan, reported_at, value):
    """``plan`` with a qualified report filed in its slot, if it belongs in one.

    The slots are the last report at or before the switchpoint and the first after it,
    both inside the capture window. A report already filed, one outside the window, and
    anything once the capture is final or the plan interrupted change nothing.
    """
    if plan.capture is not None or plan.interrupted or reported_at is None or value is None:
        return plan
    if abs(reported_at - plan.switch_at) > CAPTURE_WINDOW:
        return plan
    if reported_at <= plan.switch_at:
        if plan.obs_before is None or reported_at > plan.obs_before[0]:
            return replace(plan, obs_before=(reported_at, float(value)))
    elif plan.obs_after is None or reported_at < plan.obs_after[0]:
        return replace(plan, obs_after=(reported_at, float(value)))
    return plan


def finalise_capture(plan):
    """``plan`` with its capture settled from the reports in its two slots.

    Interpolated between two reports that bracket the switchpoint within ``BRACKET_SPAN``;
    else the nearest report within ``NEAREST``; else nothing, with the reason. Never
    extrapolated. The record keeps the method, both reports and the gap between them (or
    from the one report to the switchpoint), in minutes.
    """
    if plan.capture is not None:
        return plan
    before, after, switch = plan.obs_before, plan.obs_after, plan.switch_at
    record = {
        "method": None,
        "value": None,
        "before": [before[0].isoformat(), before[1]] if before else None,
        "after": [after[0].isoformat(), after[1]] if after else None,
        "gap_minutes": None,
        "reason": None,
    }
    if plan.interrupted:
        record["reason"] = "restart or reload during the pre-heat"
    elif before and after and after[0] - before[0] <= BRACKET_SPAN:
        span = (after[0] - before[0]).total_seconds()
        share = (switch - before[0]).total_seconds() / span if span > 0 else 0.0
        record["method"] = "interpolated"
        record["value"] = round(before[1] + (after[1] - before[1]) * share, 2)
        record["gap_minutes"] = round(span / 60, 1)
    else:
        near = [slot for slot in (before, after) if slot and abs(slot[0] - switch) <= NEAREST]
        if near:
            slot = min(near, key=lambda item: abs(item[0] - switch))
            record["method"] = "nearest"
            record["value"] = slot[1]
            record["gap_minutes"] = round(abs(slot[0] - switch).total_seconds() / 60, 1)
        else:
            record["reason"] = "no qualified report within 10 minutes of the switchpoint"
    return replace(plan, capture=record, switch_temp=record["value"])


# A start within this of its planned minute is the control cycle catching up: of the 21
# starts journalled 18 to 21 Nov 2026, 13 began 0.1 to 0.7 minutes after their planned
# time with nothing in the way. Later than this, for whatever reason, the room did not
# get the start it was planned.
LATE_START_MINUTES = 2.0


def held_back(plan) -> bool:
    """Whether this pre-heat did not get the start it was planned.

    A hot water charge was running when it was due (``dhw_held``, set at the time and
    kept, so a charge that ended a minute later still counts), it began while one was
    running or with one still to come (the start reasons other than ``planned``), or it
    began late for any other reason. How the room then arrived says nothing about the plan.
    """
    return (
        plan.dhw_held
        or plan.start_reason not in ("", "planned")
        or plan.dhw_wait_minutes > LATE_START_MINUTES
    )


def lead_lesson(plan, tolerance=ARRIVAL_TOLERANCE_K) -> tuple[float | None, str]:
    """What a finished pre-heat says about its start: (minutes it was out by, why).

    Positive minutes: it should have started that much earlier. Negative: later. None:
    nothing fair to learn. The reasons:

    - ``late``: never within ``tolerance`` of its goal before the switchpoint and short at
      it. The shortfall, in minutes at the plan's pace.
    - ``over``: more than ``tolerance`` over its goal at the switchpoint. The overshoot, in
      minutes at the plan's pace.
    - ``early``: on its goal at the switchpoint, having climbed there more than
      ``EARLY_ARRIVAL_MINUTES`` before it. The minutes beyond that allowance; ``learn_lead``
      lets this take back learnt lead only.
    - ``on_time``: on its goal at the switchpoint, and not early.
    - ``sagged``: it arrived before the switchpoint and was short again at it. That is the
      room not being held, which no start time cures, so nothing is learnt: learning
      "earlier" from it only lengthens the wait at the same shortfall, and learning
      "later" would cost a room that is slow in cold weather.
    - ``target_changed``: the room warmed towards more than one goal.
    - ``unusable``: no captured reading, an interrupted pre-heat, a plan that never
      started or was held back by hot water, or a room that had no climb to make.

    The pace is the plan's climb without the learnt lead (``climb_minutes`` carries it):
    with it, the same shortfall counted for more minutes the longer the lead had grown.
    """
    if plan.original_goal is not None:
        return None, "target_changed"
    if plan.interrupted or not plan.capture or plan.capture.get("method") is None:
        return None, "unusable"
    if not plan.started or plan.switch_temp is None or held_back(plan):
        return None, "unusable"
    rise = plan.goal - plan.start_temp
    if rise <= 0 or plan.climb_minutes <= 0:
        return None, "unusable"
    climb = plan.climb_minutes - plan.lead_bias_minutes
    if climb <= 0:
        climb = plan.climb_minutes
    # Rounded: 20.6 - 20.4 is 0.2000000000000028 in floating point, which is not "within 0.2".
    short = round(plan.goal - plan.switch_temp, 2)
    edge = tolerance + 1e-9
    early = 0.0
    # An arrival only times the start if the room had a climb to make: one that began
    # inside the tolerance "arrived" at once, whenever it started.
    if plan.arrived_at is not None and rise > edge and not plan.lost_band:
        ahead = (plan.switch_at - plan.arrived_at).total_seconds() / 60
        early = round(max(0.0, ahead - EARLY_ARRIVAL_MINUTES), 1)
    if short > edge:
        if plan.arrived_at is not None and plan.arrived_at < plan.switch_at:
            return None, "sagged"
        return round(short * climb / rise, 1), "late"
    if short < -edge:
        return round(short * climb / rise, 1), "over"
    if early > 0:
        return -early, "early"
    return 0.0, "on_time"


def lead_error_minutes(plan, tolerance=ARRIVAL_TOLERANCE_K) -> float | None:
    """Minutes the start was out by (see ``lead_lesson``); None when nothing is learnt."""
    return lead_lesson(plan, tolerance)[0]


def learn_lead(bias, error_minutes, gain, lesson="") -> float:
    """The extra lead after one more arrival: a share (``gain``) of the error is taken up.

    An ``early`` lesson (see ``lead_lesson``) stops at zero: it takes back lead that was
    learnt, and leaves a lead already at or below zero where it is.
    """
    if error_minutes is None or not gain or gain <= 0:
        return bias
    step = max(-LEAD_STEP_MAX, min(LEAD_STEP_MAX, gain * error_minutes))
    after = max(LEAD_BIAS_MIN, min(LEAD_BIAS_MAX, bias + step))
    if lesson == "early":
        after = max(after, min(bias, 0.0))
    return round(after, 1)


def handover_minutes(minutes, minutes_then, share) -> float:
    """What the room's model allows for a warm-up, part way from an old model to a new one."""
    return (1 - share) * minutes_then + share * minutes


def carried_lead(bias, minutes, minutes_then, share=0.0) -> float:
    """The extra lead to use while a new model takes over from the one it was learnt on.

    ``bias`` was learnt on top of a model which would allow ``minutes_then`` for this
    warm-up; today's allows ``minutes``. What was right was their sum, so that is kept: a
    model that has since learnt it needs longer does not have the extra lead added on top
    again, and one that has become quicker does not start the room later at a stroke. A
    slower model may bring the start forward by up to ``LEAD_STEP_MAX``.

    ``share`` is how far the handover has come: each arrival that teaches anything takes it
    ``HANDOVER_STEP`` further, and at 1 the extra lead rests on today's model alone.
    """
    before = handover_minutes(minutes, minutes_then, share) + bias
    total = min(max(minutes + min(bias, 0.0), before), before + LEAD_STEP_MAX)
    return round(min(LEAD_BIAS_MAX, total - minutes), 1)


@dataclass(frozen=True)
class PreheatRoom:
    """A room that is pre-heating now, as the boiler side needs to see it."""

    room_id: str
    name: str
    goal: float
    commanded: float | None  # what the room controller is asking its zone for
    air_temp: float | None
    expected_temp: float
    # Kelvin behind the planned trajectory (positive: behind, zero or negative: on or ahead).
    behind_k: float | None
    started_at: datetime
    switch_at: datetime
    planned_minutes: int
    # At its goal less tolerance and the room's coast-up: heat already stored in the
    # radiators will carry it the rest of the way, so it asks for no more.
    done: bool = False
    coast_up_k: float = 0.0
    # Rated radiator output, kW: its say over the flow temperature (None: full say).
    output_kw: float | None = None


def dhw_wait_deadline(plan, charge_end, grace_minutes=10):
    """When a pre-heat held back by a hot water charge must start anyway.

    The earlier of the expected end of the charge plus a grace, and the latest start that
    still arrives by the switchpoint at the boost flow. Also why: ``dhw_grace`` or
    ``latest_start``. Past it the system heats the cylinder and the radiators together.
    """
    grace = charge_end + timedelta(minutes=grace_minutes)
    latest = plan.latest_start or plan.start_at
    if latest <= grace:
        return max(latest, plan.start_at), "latest_start"
    return grace, "dhw_grace"


# -- hot water --------------------------------------------------------------


def next_dhw_on(state):
    """Start of the next scheduled DHW On period from the Evohome cloud water heater.

    The entity reports ``status.setpoints.next_sp_from`` and ``next_sp_state`` ("On" or
    "Off"); None when the next change is to Off, or when it gives no usable answer.
    """
    if state is None or state.state in ("unavailable", "unknown"):
        return None
    status = state.attributes.get("status")
    setpoints = status.get("setpoints") if isinstance(status, dict) else None
    if not isinstance(setpoints, dict):
        return None
    if str(setpoints.get("next_sp_state") or "").lower() != "on":
        return None
    raw = setpoints.get("next_sp_from")
    parsed = dt_util.parse_datetime(str(raw)) if raw else None
    return dt_util.as_utc(parsed) if parsed is not None else None


def charge_length(durations):
    """Expected DHW charge length in minutes: the median of recent charges, else a default."""
    recent = [d for d in durations if CHARGE_RANGE[0] <= d <= CHARGE_RANGE[1]][-MAX_CHARGES:]
    if len(recent) < MIN_CHARGES:
        return DEFAULT_CHARGE_MINUTES
    return statistics.median(recent)


def heats_before_charge(start_at, switch_at, dhw_on, delay_minutes=0.0):
    """Whether a start has useful heating time before a charge due before the switchpoint.

    Useful: ``USEFUL_HEATING_MINUTES`` left after the room's dead time. Such a pre-heat
    begins when planned and carries on through the charge, like any other under way.
    """
    if dhw_on is None or dhw_on >= switch_at:
        return False
    return dhw_on - start_at >= timedelta(minutes=delay_minutes + USEFUL_HEATING_MINUTES)


def avoid_charge(start_at, switch_at, lead_minutes, dhw_on, charge_minutes, delay_minutes=0.0):
    """``(start, late_risk_minutes)`` with the start moved past a charge it would overlap.

    The window from the start to the switchpoint overlaps the charge when the start is
    before the charge ends and the charge starts before the switchpoint. Late risk is how
    far past the switchpoint the room would then arrive (0 when still on time). A start with
    useful heating time before the charge stays; the charge may then cost its own length.
    """
    if dhw_on is None:
        return start_at, 0
    charge_end = dhw_on + timedelta(minutes=charge_minutes)
    if not (start_at < charge_end and dhw_on < switch_at):
        return start_at, 0
    if heats_before_charge(start_at, switch_at, dhw_on, delay_minutes):
        lost = (min(charge_end, switch_at) - dhw_on).total_seconds() / 60
        arrives = start_at + timedelta(minutes=lead_minutes + lost)
        return start_at, max(0, math.ceil((arrives - switch_at).total_seconds() / 60))
    late = math.ceil(
        (charge_end + timedelta(minutes=lead_minutes) - switch_at).total_seconds() / 60
    )
    return min(charge_end, switch_at), max(0, late)
