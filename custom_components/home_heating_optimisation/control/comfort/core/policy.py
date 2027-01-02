"""Write policy: decide what, if anything, to write to the zone (design note §7, §8).

Pure functions over plain inputs. The coordinator gathers the inputs from Home
Assistant, calls `decide`, and performs the single action returned. Nothing in
here knows about entities, services or time zones; times are `datetime` values
supplied by the caller.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from enum import Enum


class State(str, Enum):
    OFF = "off"
    OUTSIDE_WINDOW = "outside_window"
    MANUAL = "manual"
    WINDOW_OPEN = "window_open"
    PREHEAT = "preheat"
    SHADOW = "shadow"
    ACTIVE = "active"
    NO_DATA = "no_data"


class Action(str, Enum):
    NONE = "none"  # nothing to do
    WRITE = "write"  # set a temporary override to `setpoint`
    RELEASE = "release"  # return the zone to its schedule (follow_schedule)


# A room this far under its present goal is not handed back ahead of the next rise, and one
# still held is kept until it is within SHORT_DONE_K. The gap between the two keeps a
# reading that flickers by a step from sending and releasing in turn.
SHORT_K = 0.3
SHORT_DONE_K = 0.1

# Most recent writes remembered for recognising late echoes (busy rooms write ~8/h).
RECENT_WRITES_KEPT = 16


@dataclass(frozen=True)
class PolicyParams:
    step: float = 0.1  # thermostat resolution; writes below this are suppressed
    # Smallest change from the last written target worth sending. Below `step` it has
    # no effect. `step` alone still sets the tolerance for recognising a reading.
    write_step: float = 0.1
    override_minutes: int = 60
    refresh_before_expiry_minutes: int = 15
    manual_hold_minutes: int = 120
    window_open_delay_minutes: int = 5
    window_close_delay_minutes: int = 15
    preheat_release_minutes: int = (
        60  # phase-1 pre-heat: release this long before an upward switchpoint
    )
    window_setpoint: float = 10.0
    switchpoint_grace_minutes: int = (
        30  # tolerance for schedule-source lag either side of a switchpoint
    )
    zone_off_setpoint: float = (
        5.0  # a zone parked at or below this is off (evohome floor), not manual
    )
    # Final absolute bounds on any written target. Applied inside _write so the value
    # remembered as ours is exactly the value transmitted (ownership depends on it).
    zone_setpoint_min: float = 5.0
    zone_setpoint_max: float = 30.0
    # A reading equal to one of our own writes this recent is ours, not a hand. Matches
    # override_minutes: any write that could still be in force on the controller can come
    # back (a late broadcast, a lost newer write, Evohome's open-window restore).
    recent_write_minutes: int = 60


@dataclass(frozen=True)
class ZoneState:
    """What the zone looks like right now."""

    current_setpoint: float | None  # zone's target as reported by ramses
    schedule_setpoint: float | None  # what the schedule says it should be now
    next_switchpoint_at: datetime | None = None
    next_switchpoint_setpoint: float | None = None
    previous_schedule_setpoint: float | None = None  # value before the last schedule change
    schedule_changed_at: datetime | None = None  # when the schedule source last changed value
    # What Evohome's own schedule says while HHO follows another one (at-home mode), else None.
    # A zone on it is following its schedule too, not a hand.
    controller: ZoneState | None = None


@dataclass(frozen=True)
class OverrideMemory:
    """What we last did, persisted by the coordinator."""

    last_written_setpoint: float | None = None
    last_written_at: datetime | None = None
    manual_detected_at: datetime | None = None
    manual_release_at: datetime | None = None  # hold deadline frozen at detection time
    manual_setpoint: float | None = None  # the hand-set value; a different value restarts the hold
    window_open_since: datetime | None = None
    window_closed_at: datetime | None = None
    # The setback started during the current opening (it stayed open for the open delay).
    # Only then does closing start the close delay: a shorter opening changes nothing.
    window_override_engaged: bool = False
    # Our recent writes as ``(setpoint, written_at)``, newest last (see recent_write_minutes).
    recent_writes: tuple = ()


@dataclass(frozen=True)
class PolicyInputs:
    now: datetime
    room_enabled: bool
    hub_enabled: bool
    holiday_mode: bool
    within_time_window: bool
    shadow_mode: bool
    computed_setpoint: float | None  # from the model; None if it could not be computed
    zone: ZoneState
    memory: OverrideMemory
    any_window_open: bool = False
    # The primary thermostat returned to the exact, still-valid HHO command
    # captured before our latest write.  The coordinator only sets this after
    # observing a different service-local projection first, so the return is a
    # command reconciliation rather than evidence that somebody moved the dial.
    command_reverted: bool = False
    retry_reverted_command: bool = False
    # HHO's own pre-heat: raise the zone to this target ahead of the upward switchpoint.
    # Set by the coordinator only when the planner says this room should be warming now.
    preheat_setpoint: float | None = None
    # The room is at or below the air temperature it is being driven to. A raise of the
    # zone target is then never held back by the write step: holding it leaves Evohome
    # aiming low, so the room has to sag further before the push arrives.
    room_wants_heat: bool = False
    # How far the room is under the air temperature it is being driven to now, given only when
    # HHO has a warm-up planned for the switchpoint ahead. None: hand the room back for
    # Evohome's optimum start, which cannot act while an override stands.
    short_of_goal_k: float | None = None
    # A setpoint of ours the zone may be holding although we cannot tell: its command ended
    # in a timeout, or was never seen to arrive. It is ours, not a hand's, and whatever is
    # wanted now is sent again rather than assumed to be in force.
    unconfirmed_setpoint: float | None = None
    params: PolicyParams = field(default_factory=PolicyParams)
    # What gentle heating tells this zone now (radiator open, or turned down), or None. It
    # stands in for the model target; a hand on the dial and open windows still win, and a
    # warm-up for a rise ahead may start before the operating window, like HHO's pre-heat.
    gentle_setpoint: float | None = None
    # Gentle heating has this room though it is outside its operating window: all night, or from
    # its warm-up's start. A hand and an open window then count even while it tells it nothing.
    gentle_holds: bool = False
    # Why the integration is stood down (the Evohome controller is in away or off), or None.
    passive_reason: str | None = None


@dataclass(frozen=True)
class Decision:
    state: State
    action: Action
    setpoint: float | None  # value to write when action is WRITE
    reason: str
    memory: OverrideMemory  # updated memory for the coordinator to persist
    would_write: float | None = None  # in shadow mode: what ACTIVE would have written


# ---------------------------------------------------------------------------


def _holding_override(m: OverrideMemory, now: datetime, p: PolicyParams) -> bool:
    """True if an override we wrote is probably still in force on the zone."""
    if m.last_written_at is None:
        return False
    return now - m.last_written_at < timedelta(minutes=p.override_minutes)


def _override_expiring(m: OverrideMemory, now: datetime, p: PolicyParams) -> bool:
    if m.last_written_at is None:
        return True
    remaining = timedelta(minutes=p.override_minutes) - (now - m.last_written_at)
    return remaining <= timedelta(minutes=p.refresh_before_expiry_minutes)


def _still_short(m: OverrideMemory, inp: PolicyInputs) -> bool:
    """Whether the room has yet to reach its present goal and HHO starts its next warm-up.

    Handing it back would leave it cooling on the bare schedule until that start (Bedroom 2,
    22 Dec: 0.6 K short at 07:02, released for the 08:00 rise, taken up again at 07:10).
    """
    if inp.short_of_goal_k is None:
        return False
    if _holding_override(m, inp.now, inp.params):
        return inp.short_of_goal_k > SHORT_DONE_K + 1e-6
    return inp.short_of_goal_k >= SHORT_K - 1e-6


def _at_unconfirmed(inp: PolicyInputs) -> bool:
    """True when the zone reports a setpoint of ours whose command was never confirmed."""
    cur, value = inp.zone.current_setpoint, inp.unconfirmed_setpoint
    return None not in (cur, value) and abs(cur - value) < inp.params.step / 2 + 1e-6


def _release_or_none(
    state: State, reason: str, inp: PolicyInputs, memory: OverrideMemory | None = None
) -> Decision:
    """Leave the zone alone; release once if the zone still carries OUR override.

    Releasing blindly would cancel a newer manual override (someone turned the dial,
    or parked the zone at the off floor, after our write). So only send follow_schedule
    when the zone's current setpoint still matches what we wrote; if it differs, the
    override was superseded — relinquish ownership without touching the zone. If the
    zone is unreadable, do nothing and let the temporary override expire on its own.

    `memory` carries bookkeeping already updated this evaluation (window/manual fields);
    it defaults to the inputs' memory for branches that run before any update.
    """
    m = memory if memory is not None else inp.memory
    cleared = replace(m, last_written_setpoint=None, last_written_at=None)
    if _at_unconfirmed(inp) and not _hold_standing(m, inp.now):
        return Decision(state, Action.RELEASE, None, reason + "; releasing held override", cleared)
    if not _holding_override(m, inp.now, inp.params):
        return Decision(state, Action.NONE, None, reason, m)
    cur = inp.zone.current_setpoint
    tol = inp.params.step / 2 + 1e-6
    if (
        cur is not None
        and m.last_written_setpoint is not None
        and abs(cur - m.last_written_setpoint) < tol
    ):
        return Decision(state, Action.RELEASE, None, reason + "; releasing held override", cleared)
    if cur is not None:
        return Decision(
            state,
            Action.NONE,
            None,
            reason + "; zone changed by another hand, leaving alone",
            cleared,
        )
    return Decision(
        state, Action.NONE, None, reason + "; zone unreadable, letting override expire", m
    )


def _update_window_memory(inp: PolicyInputs) -> OverrideMemory:
    m = inp.memory
    if inp.any_window_open:
        if m.window_open_since is None:
            m = replace(
                m, window_open_since=inp.now, window_closed_at=None, window_override_engaged=False
            )
        if not m.window_override_engaged and inp.now - m.window_open_since >= timedelta(
            minutes=inp.params.window_open_delay_minutes
        ):
            m = replace(m, window_override_engaged=True)
        return m
    if m.window_open_since is not None:
        # transition open -> closed: start the close delay, but only after a setback that
        # actually started. A door opened for a few seconds must not cost the room
        # the close delay at the window setpoint (Kitchen bifold, 20 Nov - 2 Dec).
        closed_at = inp.now if m.window_override_engaged else None
        return replace(
            m, window_open_since=None, window_closed_at=closed_at, window_override_engaged=False
        )
    return m


def _window_override_active(m: OverrideMemory, inp: PolicyInputs) -> bool:
    p = inp.params
    if inp.any_window_open and m.window_open_since is not None:
        return inp.now - m.window_open_since >= timedelta(minutes=p.window_open_delay_minutes)
    if not inp.any_window_open and m.window_closed_at is not None:
        return inp.now - m.window_closed_at < timedelta(minutes=p.window_close_delay_minutes)
    return False


def _manual_override(inp: PolicyInputs) -> bool:
    """Zone setpoint differs from both what we wrote and the schedule: someone touched the dial."""
    z, m, p = inp.zone, inp.memory, inp.params
    if inp.command_reverted:
        return False
    if z.current_setpoint is None or z.schedule_setpoint is None:
        return False  # without a schedule reference we cannot tell manual from scheduled
    tol = p.step / 2 + 1e-6
    # While a manual hold stands, the dial belongs to the user: even a value equal to
    # our own earlier write is their (re)adjustment, not our command echoing back.
    hold_standing = (
        m.manual_detected_at is not None
        and m.manual_release_at is not None
        and inp.now < m.manual_release_at
    )
    # Only an override still in force counts as ours; an expired write's value could
    # equally be a fresh manual selection of the same number.
    matches_ours = (
        not hold_standing
        and m.last_written_setpoint is not None
        and _holding_override(m, inp.now, p)
        and abs(z.current_setpoint - m.last_written_setpoint) < tol
    )
    # A zone still reporting one of our own recent writes is a late or out-of-order echo:
    # the controller's broadcasts can trail a newer write by a few minutes.
    matches_recent = not hold_standing and any(
        abs(z.current_setpoint - value) < tol
        and inp.now - at <= timedelta(minutes=p.recent_write_minutes)
        for value, at in m.recent_writes
    )
    matches_unconfirmed = not hold_standing and _at_unconfirmed(inp)
    if matches_ours or matches_recent or matches_unconfirmed:
        return False
    # If we never wrote anything, a non-schedule setpoint is still someone else's doing.
    return not any(
        _follows(z.current_setpoint, schedule, inp) for schedule in (z, z.controller) if schedule
    )


def _at_schedule(z: ZoneState, tol: float) -> bool:
    """The zone is at the scheduled value: HHO's or, in at-home mode, Evohome's own."""
    return z.current_setpoint is not None and any(
        s.schedule_setpoint is not None and abs(z.current_setpoint - s.schedule_setpoint) < tol
        for s in (z, z.controller)
        if s is not None
    )


def _follows(current: float, z: ZoneState, inp: PolicyInputs) -> bool:
    """Whether a zone at ``current`` may be following the schedule ``z`` describes."""
    p = inp.params
    tol = p.step / 2 + 1e-6
    if z.schedule_setpoint is not None and abs(current - z.schedule_setpoint) < tol:
        return True
    # Around a switchpoint the cloud schedule source lags the zone by minutes: a zone already
    # sitting at the next switchpoint's value is following its schedule, not a hand. Before the
    # switchpoint the window must also cover evohome's optimum start, which raises the zone to
    # the next value up to preheat_release_minutes early.
    if (
        z.next_switchpoint_setpoint is not None
        and z.next_switchpoint_at is not None
        and abs(current - z.next_switchpoint_setpoint) < tol
    ):
        ahead = (z.next_switchpoint_at - inp.now).total_seconds()
        before = max(p.switchpoint_grace_minutes, p.preheat_release_minutes) * 60
        if -p.switchpoint_grace_minutes * 60 <= ahead <= before:
            return True
    # Just after a switchpoint the zone lags the schedule the other way: still holding the
    # previous scheduled value while the source already reports the new one.
    return (
        z.previous_schedule_setpoint is not None
        and z.schedule_changed_at is not None
        and abs(current - z.previous_schedule_setpoint) < tol
        and timedelta(0)
        <= inp.now - z.schedule_changed_at
        <= timedelta(minutes=p.switchpoint_grace_minutes)
    )


def _write_needed(target: float, m: OverrideMemory, inp: PolicyInputs) -> bool:
    p = inp.params
    if inp.retry_reverted_command or inp.unconfirmed_setpoint is not None:
        return True
    if m.last_written_setpoint is None:
        return True
    change = target - m.last_written_setpoint
    if abs(change) >= max(p.step, p.write_step) - 1e-6:
        return True
    if inp.room_wants_heat and change >= p.step - 1e-6:
        return True
    return _override_expiring(m, inp.now, p)


def _bound(target: float | None, p: PolicyParams) -> float | None:
    """The target as it would go on the wire: None for non-finite, else clamped."""
    if target is None or not math.isfinite(target):
        return None
    return min(max(target, p.zone_setpoint_min), p.zone_setpoint_max)


def _hold_standing(m: OverrideMemory, now: datetime) -> bool:
    return (
        m.manual_detected_at is not None
        and m.manual_release_at is not None
        and now < m.manual_release_at
    )


def _write(
    state: State, target: float, reason: str, inp: PolicyInputs, m: OverrideMemory
) -> Decision:
    p = inp.params
    bounded = _bound(target, p)
    if bounded is None:
        return Decision(
            state, Action.NONE, None, reason + f"; non-finite target {target} discarded", m
        )
    if bounded != target:
        reason += f"; clamped {target} to zone bounds -> {bounded}"
        target = bounded
    if inp.retry_reverted_command:
        reason += "; retrying command after prior state returned"
    elif inp.unconfirmed_setpoint is not None:
        reason += "; sending again, the last command was not confirmed"
    if not _write_needed(target, m, inp):
        held_back = abs(target - m.last_written_setpoint) >= p.step - 1e-6
        note = (
            f"; change below the {p.write_step:g} K write step, not sent"
            if held_back
            else "; unchanged, override still valid"
        )
        return Decision(state, Action.NONE, None, reason + note, m)
    window = timedelta(minutes=p.recent_write_minutes)
    recent = tuple(w for w in m.recent_writes if inp.now - w[1] <= window)
    new_m = replace(
        m,
        last_written_setpoint=target,
        last_written_at=inp.now,
        recent_writes=(*recent, (target, inp.now))[-RECENT_WRITES_KEPT:],
    )
    return Decision(state, Action.WRITE, target, reason, new_m)


def decide(inp: PolicyInputs) -> Decision:
    """One policy evaluation. Exactly one state; at most one action."""
    p = inp.params
    # Doors and windows are followed on every evaluation, whatever happens next. A room
    # outside its operating window still sees the contact close, so the close delay runs
    # out overnight instead of starting when the window next opens (Kitchen bifold, open
    # 19:20-22:40 on 18 Dec, cost 10 C for 05:22-05:38 the next morning).
    m = _update_window_memory(inp)

    # 1. Off / holiday / outside window: hands off, releasing anything we hold.
    if not inp.room_enabled or not inp.hub_enabled or inp.holiday_mode or inp.passive_reason:
        why = (
            "room disabled"
            if not inp.room_enabled
            else (
                "hub disabled"
                if not inp.hub_enabled
                else "holiday mode"
                if inp.holiday_mode
                else inp.passive_reason
            )
        )
        return _release_or_none(State.OFF, why, inp, m)
    # A due pre-heat runs before the operating window opens: that is its whole point
    # (live 25 Oct: windows open at 06:30, so 05:45 and 06:22 starts waited until 06:30).
    preheat_due = (
        inp.preheat_setpoint is not None
        and inp.zone.next_switchpoint_at is not None
        and inp.zone.next_switchpoint_at > inp.now
    )
    outside = not inp.within_time_window and not preheat_due and inp.gentle_setpoint is None
    if outside and not inp.gentle_holds:
        return _release_or_none(State.OUTSIDE_WINDOW, "outside operating window", inp, m)

    # 2. Zone deliberately off (parked at the evohome floor): hands off, and never "manual".
    # The exception is the echo of our own in-force floor-clamped write, which must flow
    # through the normal write path or the clamp floor becomes a write/release loop.
    tol = p.step / 2 + 1e-6
    cur = inp.zone.current_setpoint
    if cur is not None and cur <= p.zone_off_setpoint + p.step / 2:
        echo_of_ours = (
            inp.memory.last_written_setpoint is not None
            and _holding_override(inp.memory, inp.now, p)
            and abs(cur - inp.memory.last_written_setpoint) < tol
        ) or _at_unconfirmed(inp)
        if not echo_of_ours:
            return _release_or_none(
                State.OFF, f"zone setpoint {cur} at off floor; leaving alone", inp, m
            )

    # 3. Manual override detection and hold. The hold deadline is frozen when the manual
    # change is first seen (min of the hold duration and the then-upcoming switchpoint),
    # so a schedule source that later advertises the following switchpoint cannot extend
    # it. A hand moving the dial to a different value restarts the hold. While a hold
    # stands it outranks every later branch (window, door, pre-heat, writes): the only
    # exits are expiry or the user putting the zone back on its schedule.
    z = inp.zone
    hold = _hold_standing(m, inp.now)
    back_at_schedule = _at_schedule(z, tol)
    if hold and back_at_schedule:
        m = replace(m, manual_detected_at=None, manual_release_at=None, manual_setpoint=None)
    elif hold or _manual_override(inp):
        readjusted = (
            m.manual_setpoint is not None
            and z.current_setpoint is not None
            and abs(z.current_setpoint - m.manual_setpoint) >= tol
        )
        if m.manual_detected_at is None or readjusted:
            since = inp.now
            release_at = since + timedelta(minutes=p.manual_hold_minutes)
            if z.next_switchpoint_at is not None and inp.now < z.next_switchpoint_at < release_at:
                release_at = z.next_switchpoint_at
        else:
            since = m.manual_detected_at
            release_at = m.manual_release_at or (since + timedelta(minutes=p.manual_hold_minutes))
        held_value = z.current_setpoint if z.current_setpoint is not None else m.manual_setpoint
        m = replace(
            m, manual_detected_at=since, manual_release_at=release_at, manual_setpoint=held_value
        )
        if inp.now < release_at:
            # The user has taken over: our old write no longer constitutes ownership.
            # Keeping it would let off/disable branches "release" the user's setting,
            # or let the floor exemption mistake their 5.0 for our clamp echo.
            m = replace(m, last_written_setpoint=None, last_written_at=None)
            return Decision(
                State.MANUAL,
                Action.NONE,
                None,
                f"zone setpoint {held_value} set by hand; holding",
                m,
            )
        # Hold expired (a zero-minute hold expires immediately): reclaim pending. Keep
        # the record (with its past deadline) so the unchanged manual target is not
        # re-detected as a fresh hold before control actually resumes. An in-force write
        # made AFTER detection is a reclaim the zone has not yet echoed — keep it so the
        # normal suppression/refresh cadence applies instead of re-sending every cycle.
        # A write predating the manual change is dead: clear it so reclaim happens now.
        reclaim_in_flight = (
            m.last_written_at is not None
            and m.manual_detected_at is not None
            and m.last_written_at >= m.manual_detected_at
            and _holding_override(m, inp.now, p)
        )
        if not reclaim_in_flight:
            m = replace(m, last_written_setpoint=None, last_written_at=None)
    elif m.manual_detected_at is not None:
        # Clear the record only on positive evidence the manual episode ended: the zone
        # sits at its schedule value, or it echoes our own in-force write (successful
        # reclaim). A missing schedule or a grace-window match is not proof — keep the
        # record so a pending reclaim is not re-detected as a fresh hold.
        echo_of_ours = (
            z.current_setpoint is not None
            and m.last_written_setpoint is not None
            and m.last_written_at is not None
            and m.manual_detected_at is not None
            and m.last_written_at >= m.manual_detected_at  # only a reclaim write counts
            and _holding_override(m, inp.now, p)
            and abs(z.current_setpoint - m.last_written_setpoint) < tol
        )
        if back_at_schedule or echo_of_ours:
            m = replace(m, manual_detected_at=None, manual_release_at=None, manual_setpoint=None)

    # 4. Window override (windows and external doors) beats the model.
    if _window_override_active(m, inp):
        target = p.window_setpoint
        state, reason = (
            State.WINDOW_OPEN,
            ("window open" if inp.any_window_open else "window recently closed"),
        )
        if inp.shadow_mode:
            return Decision(
                State.SHADOW,
                Action.NONE,
                None,
                reason + " (shadow)",
                m,
                would_write=_bound(target, p),
            )
        return _write(state, target, reason, inp, m)

    # 4a. Gentle heating has this radiator.
    if inp.gentle_setpoint is not None:
        if inp.shadow_mode:
            return Decision(
                State.SHADOW,
                Action.NONE,
                None,
                "gentle heating (shadow)",
                m,
                would_write=_bound(inp.gentle_setpoint, p),
            )
        return _write(State.ACTIVE, inp.gentle_setpoint, "gentle heating", inp, m)

    # Held, and told nothing now: its schedule has it.
    if outside:
        if m.manual_detected_at is not None and not inp.shadow_mode:
            # What a hand had set has had its time. Should this not arrive, it is a new hold.
            m = replace(m, manual_detected_at=None, manual_release_at=None, manual_setpoint=None)
            return Decision(
                State.OUTSIDE_WINDOW, Action.RELEASE, None, "manual hold over; back to schedule", m
            )
        return _release_or_none(State.OUTSIDE_WINDOW, "outside operating window", inp, m)

    # 4b. HHO pre-heat: the planner says this room should be warming for the switchpoint
    # ahead. Manual hold and open windows (above) still win. The override is written like
    # any other, so the ownership check recognises it and the switchpoint hand-over, where
    # the model setpoint is about the same value, needs no new write.
    if (
        inp.preheat_setpoint is not None
        and z.next_switchpoint_at is not None
        and z.next_switchpoint_at > inp.now
    ):
        if inp.shadow_mode:
            return Decision(
                State.SHADOW,
                Action.NONE,
                None,
                "pre-heat (shadow)",
                m,
                would_write=_bound(inp.preheat_setpoint, p),
            )
        return _write(
            State.PREHEAT,
            inp.preheat_setpoint,
            f"HHO pre-heat to {inp.preheat_setpoint:.1f} before the switchpoint",
            inp,
            m,
        )

    # 5. Nothing to correct with.
    if inp.computed_setpoint is None:
        return _release_or_none(State.NO_DATA, "no computed setpoint", inp, m)

    # 6. Phase-1 pre-heat: release ahead of an upward switchpoint so evohome's optimum start can act.
    # Not a room that is still short of its present goal when HHO will start it itself.
    z = inp.zone
    if (
        z.next_switchpoint_at is not None
        and z.next_switchpoint_setpoint is not None
        and z.schedule_setpoint is not None
        and z.next_switchpoint_setpoint > z.schedule_setpoint
        and timedelta(0)
        <= z.next_switchpoint_at - inp.now
        <= timedelta(minutes=p.preheat_release_minutes)
        and not _still_short(m, inp)
    ):
        if inp.shadow_mode:
            return Decision(
                State.SHADOW,
                Action.NONE,
                None,
                "pre-heat release window (shadow)",
                m,
                would_write=None,
            )
        return _release_or_none(
            State.PREHEAT, "upward switchpoint soon; leaving zone to optimum start", inp, m
        )

    # 7. Normal operation.
    target = inp.computed_setpoint
    if inp.shadow_mode:
        # would_write previews exactly what ACTIVE would transmit (bounded the same way).
        return Decision(
            State.SHADOW, Action.NONE, None, "shadow mode", m, would_write=_bound(target, p)
        )
    return _write(State.ACTIVE, target, "model setpoint", inp, m)
