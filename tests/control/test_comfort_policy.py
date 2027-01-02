"""State machine tests for core.policy (design note §7, §8)."""

from dataclasses import replace
from datetime import datetime, timedelta, timezone

from custom_components.home_heating_optimisation.control.comfort.core.policy import (
    Action,
    OverrideMemory,
    PolicyInputs,
    PolicyParams,
    State,
    ZoneState,
    decide,
)

T0 = datetime(2026, 1, 15, 7, 0, tzinfo=timezone.utc)


def inputs(**kw) -> PolicyInputs:
    base = dict(
        now=T0,
        room_enabled=True,
        hub_enabled=True,
        holiday_mode=False,
        within_time_window=True,
        shadow_mode=False,
        computed_setpoint=19.5,
        zone=ZoneState(current_setpoint=19.0, schedule_setpoint=19.0),
        memory=OverrideMemory(),
    )
    base.update(kw)
    return PolicyInputs(**base)


def held(setpoint=19.5, minutes_ago=10) -> OverrideMemory:
    return OverrideMemory(
        last_written_setpoint=setpoint, last_written_at=T0 - timedelta(minutes=minutes_ago)
    )


# --- off / window / no data ------------------------------------------------


def test_disabled_room_does_nothing_when_nothing_held():
    d = decide(inputs(room_enabled=False))
    assert d.state is State.OFF and d.action is Action.NONE


def test_disabled_room_releases_a_held_override_once():
    # zone still carries our 19.5: confirmed ours, released once
    d = decide(inputs(room_enabled=False, memory=held(), zone=ZoneState(19.5, 19.0)))
    assert d.action is Action.RELEASE
    assert d.memory.last_written_at is None
    # second evaluation: nothing left to release
    d2 = decide(inputs(room_enabled=False, memory=d.memory, zone=ZoneState(19.5, 19.0)))
    assert d2.action is Action.NONE


def test_disabled_room_does_not_release_a_superseded_override():
    """The user changed the zone after our write: releasing would cancel their action."""
    d = decide(inputs(room_enabled=False, memory=held(19.5), zone=ZoneState(22.0, 19.0)))
    assert d.action is Action.NONE and "another hand" in d.reason
    assert d.memory.last_written_at is None  # ownership relinquished, no retry


def test_disabled_room_with_unreadable_zone_lets_override_expire():
    d = decide(inputs(room_enabled=False, memory=held(19.5), zone=ZoneState(None, 19.0)))
    assert d.action is Action.NONE and "expire" in d.reason
    assert d.memory.last_written_at is not None  # kept: confirmation may become possible


def test_hub_disabled_and_holiday_are_off():
    assert decide(inputs(hub_enabled=False)).state is State.OFF
    assert decide(inputs(holiday_mode=True)).state is State.OFF


def test_outside_time_window_releases():
    d = decide(inputs(within_time_window=False, memory=held(), zone=ZoneState(19.5, 19.0)))
    assert d.state is State.OUTSIDE_WINDOW and d.action is Action.RELEASE


def test_no_computed_setpoint_releases_and_reports():
    d = decide(inputs(computed_setpoint=None, memory=held(), zone=ZoneState(19.5, 19.0)))
    assert d.state is State.NO_DATA and d.action is Action.RELEASE


# --- active writes ----------------------------------------------------------


def test_first_active_cycle_writes():
    d = decide(inputs())
    assert d.state is State.ACTIVE and d.action is Action.WRITE and d.setpoint == 19.5
    assert d.memory.last_written_setpoint == 19.5 and d.memory.last_written_at == T0


def test_unchanged_setpoint_is_not_rewritten_while_override_valid():
    d = decide(inputs(memory=held(19.5, minutes_ago=10), zone=ZoneState(19.5, 19.0)))
    assert d.action is Action.NONE and "unchanged" in d.reason


def test_unchanged_setpoint_is_refreshed_near_expiry():
    d = decide(inputs(memory=held(19.5, minutes_ago=50), zone=ZoneState(19.5, 19.0)))
    assert d.action is Action.WRITE and d.setpoint == 19.5


def test_change_of_one_step_writes_smaller_change_does_not():
    p = PolicyParams(step=0.5)
    m = held(19.5, minutes_ago=10)
    assert (
        decide(
            inputs(params=p, memory=m, computed_setpoint=20.0, zone=ZoneState(19.5, 19.0))
        ).action
        is Action.WRITE
    )
    assert (
        decide(
            inputs(params=p, memory=m, computed_setpoint=19.7, zone=ZoneState(19.5, 19.0))
        ).action
        is Action.NONE
    )


def test_write_step_holds_back_small_changes_but_not_big_ones_or_refreshes():
    p = PolicyParams(write_step=0.3)
    m = held(19.5, minutes_ago=10)

    def run(target, memory=m):
        zone = ZoneState(memory.last_written_setpoint, 19.0)
        return decide(inputs(params=p, memory=memory, computed_setpoint=target, zone=zone))

    for target in (19.6, 19.7, 19.3):
        d = run(target)
        assert d.action is Action.NONE and "write step" in d.reason
        assert d.memory.last_written_setpoint == 19.5  # still measured from the value sent
    assert "unchanged" in run(19.5).reason
    for target in (19.8, 19.2, 20.5):
        d = run(target)
        assert d.action is Action.WRITE and d.setpoint == target
    # Near expiry the held-back value is what gets sent.
    d = run(19.7, held(19.5, minutes_ago=50))
    assert d.action is Action.WRITE and d.setpoint == 19.7
    # First write is never held back, and a step below the thermostat's has no effect.
    assert run(19.6, OverrideMemory()).action is Action.WRITE
    first = inputs(params=PolicyParams(write_step=0.05), memory=m, computed_setpoint=19.6)
    assert decide(first).action is Action.WRITE


def test_a_raise_is_never_held_back_while_the_room_wants_heat():
    p = PolicyParams(write_step=0.3)
    m = held(19.5, minutes_ago=10)

    def run(target, wants_heat):
        return decide(
            inputs(
                params=p,
                memory=m,
                computed_setpoint=target,
                zone=ZoneState(19.5, 19.0),
                room_wants_heat=wants_heat,
            )
        )

    # At or below its air target: a 0.1 or 0.2 K raise goes out at once.
    for target in (19.6, 19.7):
        d = run(target, True)
        assert d.action is Action.WRITE and d.setpoint == target
    # A lowering is still held back, and so is a raise while the room is over target.
    assert run(19.3, True).action is Action.NONE
    assert "write step" in run(19.7, False).reason
    assert run(19.5, True).action is Action.NONE


# --- manual override ---------------------------------------------------------


def test_manual_dial_change_is_respected_then_resumes():
    # We wrote 19.5; zone now says 21.0 and schedule is 19.0 -> someone turned the dial.
    m = held(19.5, minutes_ago=10)
    d = decide(inputs(memory=m, zone=ZoneState(21.0, 19.0)))
    assert d.state is State.MANUAL and d.action is Action.NONE
    assert d.memory.manual_detected_at == T0
    # 90 minutes later, still within the 120-minute hold
    later = inputs(now=T0 + timedelta(minutes=90), memory=d.memory, zone=ZoneState(21.0, 19.0))
    assert decide(later).state is State.MANUAL
    # After the hold expires we resume and write our value again; the manual record is
    # kept (reclaim pending) until the zone echoes our write, then cleared.
    much_later = inputs(
        now=T0 + timedelta(minutes=125), memory=d.memory, zone=ZoneState(21.0, 19.0)
    )
    d3 = decide(much_later)
    assert d3.state is State.ACTIVE and d3.action is Action.WRITE
    echoed = inputs(
        now=T0 + timedelta(minutes=130), memory=d3.memory, zone=ZoneState(d3.setpoint, 19.0)
    )
    assert decide(echoed).memory.manual_detected_at is None


def test_manual_hold_ends_at_next_switchpoint():
    m = held(19.5, minutes_ago=10)
    d = decide(
        inputs(memory=m, zone=ZoneState(21.0, 19.0, next_switchpoint_at=T0 + timedelta(minutes=30)))
    )
    assert d.state is State.MANUAL
    after = inputs(
        now=T0 + timedelta(minutes=31),
        memory=d.memory,
        zone=ZoneState(21.0, 21.0, next_switchpoint_at=T0 + timedelta(minutes=30)),
    )
    # schedule now 21 too, so the zone matches schedule: not manual anymore
    assert decide(after).state is State.ACTIVE


def test_zone_at_schedule_is_not_manual():
    d = decide(inputs(memory=held(19.5), zone=ZoneState(19.0, 19.0)))
    assert d.state is State.ACTIVE


def test_zone_at_our_value_is_not_manual():
    d = decide(inputs(memory=held(19.5), zone=ZoneState(19.5, 19.0)))
    assert d.state is State.ACTIVE


def test_late_echo_of_an_earlier_write_is_not_manual():
    # 31 Oct-style: we wrote 15.7 then 15.9; a broadcast still carrying 15.7 arrives late.
    t1, t2 = T0 - timedelta(minutes=7), T0 - timedelta(minutes=3)
    first = decide(inputs(now=t1, computed_setpoint=15.7, zone=ZoneState(16.0, 16.0)))
    second = decide(
        inputs(now=t2, computed_setpoint=15.9, memory=first.memory, zone=ZoneState(15.7, 16.0))
    )
    assert second.action is Action.WRITE and second.memory.last_written_setpoint == 15.9
    assert [v for v, _ in second.memory.recent_writes] == [15.7, 15.9]
    late = decide(inputs(computed_setpoint=15.9, memory=second.memory, zone=ZoneState(15.7, 16.0)))
    assert late.state is State.ACTIVE and late.memory.manual_detected_at is None


def test_an_older_write_still_in_force_is_not_manual():
    # 3 Nov Bedroom: wrote 16.0, then 16.1 47 min later; a broadcast carrying 16.0 came back.
    m = OverrideMemory(
        last_written_setpoint=16.1,
        last_written_at=T0 - timedelta(minutes=2),
        recent_writes=((16.0, T0 - timedelta(minutes=47)), (16.1, T0 - timedelta(minutes=2))),
    )
    d = decide(inputs(computed_setpoint=16.1, memory=m, zone=ZoneState(16.0, 18.0)))
    assert d.state is State.ACTIVE and d.memory.manual_detected_at is None


def test_a_write_restored_after_evohome_open_window_is_not_manual():
    # 4 Nov Hall: Evohome's open-window function parked the zone at 5.0, then put back
    # the 17.9 we wrote 54 min earlier.
    m = OverrideMemory(
        last_written_setpoint=18.0,
        last_written_at=T0 - timedelta(minutes=50),
        recent_writes=((17.9, T0 - timedelta(minutes=54)), (18.0, T0 - timedelta(minutes=50))),
    )
    d = decide(inputs(computed_setpoint=18.0, memory=m, zone=ZoneState(17.9, 19.0)))
    assert d.state is State.ACTIVE and d.memory.manual_detected_at is None


def test_an_old_write_echoing_after_its_override_expired_is_manual_again():
    old = OverrideMemory(
        last_written_setpoint=15.9,
        last_written_at=T0 - timedelta(minutes=3),
        recent_writes=((15.7, T0 - timedelta(minutes=61)), (15.9, T0 - timedelta(minutes=3))),
    )
    d = decide(inputs(computed_setpoint=15.9, memory=old, zone=ZoneState(15.7, 16.0)))
    assert d.state is State.MANUAL


def test_a_value_we_never_wrote_is_still_manual():
    m = OverrideMemory(
        last_written_setpoint=16.1,
        last_written_at=T0 - timedelta(minutes=2),
        recent_writes=((16.0, T0 - timedelta(minutes=30)), (16.1, T0 - timedelta(minutes=2))),
    )
    d = decide(inputs(computed_setpoint=16.1, memory=m, zone=ZoneState(16.5, 18.0)))
    assert d.state is State.MANUAL


def test_recent_writes_are_pruned():
    m = OverrideMemory(
        recent_writes=tuple((15.0 + i / 10, T0 - timedelta(minutes=61)) for i in range(3))
    )
    d = decide(inputs(computed_setpoint=19.5, memory=m, zone=ZoneState(19.0, 19.0)))
    assert d.memory.recent_writes == ((19.5, T0),)


def test_exact_prior_command_reversion_is_not_attributed_to_a_person():
    m = held(19.6, minutes_ago=1)
    d = decide(
        inputs(
            memory=m,
            computed_setpoint=19.6,
            zone=ZoneState(19.5, 19.0),
            command_reverted=True,
            retry_reverted_command=False,
        )
    )
    assert d.state is State.ACTIVE
    assert d.action is Action.NONE
    assert d.memory.manual_detected_at is None


def test_exact_prior_command_reversion_can_request_one_coordinator_bounded_retry():
    m = held(19.6, minutes_ago=1)
    d = decide(
        inputs(
            memory=m,
            computed_setpoint=19.6,
            zone=ZoneState(19.5, 19.0),
            command_reverted=True,
            retry_reverted_command=True,
        )
    )
    assert d.state is State.ACTIVE
    assert d.action is Action.WRITE
    assert d.setpoint == 19.6
    assert "retrying command" in d.reason


def test_different_readback_without_reversion_provenance_remains_manual():
    d = decide(
        inputs(
            memory=held(19.6, minutes_ago=1),
            computed_setpoint=19.6,
            zone=ZoneState(19.5, 19.0),
        )
    )
    assert d.state is State.MANUAL


def test_reversion_flag_does_not_override_a_standing_manual_hold():
    manual = OverrideMemory(
        manual_detected_at=T0 - timedelta(minutes=5),
        manual_release_at=T0 + timedelta(minutes=30),
        manual_setpoint=21.0,
    )
    d = decide(
        inputs(
            memory=manual,
            zone=ZoneState(21.0, 19.0),
            command_reverted=True,
            retry_reverted_command=True,
        )
    )
    assert d.state is State.MANUAL
    assert d.action is Action.NONE


def test_reversion_flag_does_not_override_zone_off_protection():
    d = decide(
        inputs(
            zone=ZoneState(5.0, 19.0),
            command_reverted=True,
            retry_reverted_command=True,
        )
    )
    assert d.state is State.OFF
    assert d.action is Action.NONE


# --- window / door -----------------------------------------------------------


def test_window_open_needs_delay_then_writes_setback():
    p = PolicyParams(window_open_delay_minutes=5, window_setpoint=10.0)
    d = decide(inputs(params=p, any_window_open=True))
    assert d.state is State.ACTIVE  # opened just now; delay not elapsed
    assert d.memory.window_open_since == T0
    d2 = decide(
        inputs(params=p, any_window_open=True, now=T0 + timedelta(minutes=6), memory=d.memory)
    )
    assert d2.state is State.WINDOW_OPEN and d2.action is Action.WRITE and d2.setpoint == 10.0


def test_window_close_delay_keeps_setback_then_resumes():
    p = PolicyParams(window_close_delay_minutes=15)
    m = OverrideMemory(
        last_written_setpoint=10.0,
        last_written_at=T0 - timedelta(minutes=1),
        window_open_since=T0 - timedelta(minutes=30),
        window_override_engaged=True,
    )
    d = decide(inputs(params=p, any_window_open=False, memory=m, zone=ZoneState(10.0, 19.0)))
    assert d.state is State.WINDOW_OPEN and d.memory.window_closed_at == T0
    d2 = decide(
        inputs(
            params=p,
            any_window_open=False,
            now=T0 + timedelta(minutes=16),
            memory=d.memory,
            zone=ZoneState(10.0, 19.0),
        )
    )
    assert d2.state is State.ACTIVE and d2.action is Action.WRITE and d2.setpoint == 19.5


def test_short_opening_does_not_start_the_close_delay():
    # 2 Dec 07:26 Kitchen bifold: open 3 s, seen by one room check, then closed. The room
    # must carry on as normal, not sit at the window setpoint for the close delay.
    p = PolicyParams(window_open_delay_minutes=5, window_close_delay_minutes=15)
    d = decide(inputs(params=p, any_window_open=True))
    assert d.state is State.ACTIVE and not d.memory.window_override_engaged
    d2 = decide(
        inputs(params=p, any_window_open=False, now=T0 + timedelta(minutes=1), memory=d.memory)
    )
    assert d2.state is State.ACTIVE and d2.setpoint != 10.0
    assert d2.memory.window_open_since is None and d2.memory.window_closed_at is None


def test_opening_just_under_the_delay_does_not_start_the_close_delay():
    # Last check while open at 4 min, first check closed at 5 min: the setback never
    # started, so closing must not start the close delay either.
    p = PolicyParams(window_open_delay_minutes=5, window_close_delay_minutes=15)
    d = decide(inputs(params=p, any_window_open=True))
    d = decide(
        inputs(params=p, any_window_open=True, now=T0 + timedelta(minutes=4), memory=d.memory)
    )
    assert d.state is State.ACTIVE
    d = decide(
        inputs(params=p, any_window_open=False, now=T0 + timedelta(minutes=5), memory=d.memory)
    )
    assert d.state is State.ACTIVE and d.memory.window_closed_at is None


def test_long_opening_keeps_the_close_delay():
    p = PolicyParams(window_open_delay_minutes=5, window_close_delay_minutes=15)
    d = decide(inputs(params=p, any_window_open=True))
    d = decide(
        inputs(params=p, any_window_open=True, now=T0 + timedelta(minutes=6), memory=d.memory)
    )
    assert d.state is State.WINDOW_OPEN and d.memory.window_override_engaged
    closed = T0 + timedelta(minutes=8)
    d = decide(inputs(params=p, any_window_open=False, now=closed, memory=d.memory))
    assert d.state is State.WINDOW_OPEN and d.memory.window_closed_at == closed
    assert not d.memory.window_override_engaged
    # Reopened briefly inside the close delay: the earlier setback does not count for it.
    d = decide(
        inputs(params=p, any_window_open=True, now=closed + timedelta(minutes=2), memory=d.memory)
    )
    assert not d.memory.window_override_engaged
    d = decide(
        inputs(params=p, any_window_open=False, now=closed + timedelta(minutes=3), memory=d.memory)
    )
    assert d.state is State.ACTIVE and d.memory.window_closed_at is None


def test_short_opening_in_shadow_reports_nothing_after_closing():
    p = PolicyParams(window_open_delay_minutes=5)
    d = decide(inputs(params=p, shadow_mode=True, any_window_open=True))
    d = decide(
        inputs(
            params=p,
            shadow_mode=True,
            any_window_open=False,
            now=T0 + timedelta(minutes=1),
            memory=d.memory,
        )
    )
    assert d.state is State.SHADOW and d.would_write != 10.0


def test_open_external_door_writes_window_setpoint():
    # An outdoor door (e.g. the bifold) is an opening contact, so it drives the window override.
    m = OverrideMemory(window_open_since=T0 - timedelta(minutes=10))
    d = decide(inputs(any_window_open=True, memory=m))
    assert d.state is State.WINDOW_OPEN and d.setpoint == 10.0


def _kitchen_morning(memory, now, door_open=False):
    """The Kitchen at the start of its pre-heat, before its operating window opens."""
    zone = ZoneState(
        18.0,
        18.0,
        next_switchpoint_at=datetime(2026, 12, 19, 7, 0, tzinfo=timezone.utc),
        next_switchpoint_setpoint=19.7,
    )
    return inputs(
        params=PolicyParams(window_open_delay_minutes=5, window_close_delay_minutes=15),
        now=now,
        within_time_window=False,
        any_window_open=door_open,
        zone=zone,
        memory=memory,
        preheat_setpoint=21.0,
    )


def test_door_closed_outside_the_window_does_not_set_back_the_next_morning():
    # 18 Dec: the Kitchen bifold was open 19:20-22:40, the operating window closed at
    # 22:30. The close was only noticed when the pre-heat began at 05:22, which then held
    # the Kitchen at 10 C until 05:38. The close delay must run out overnight instead.
    p = PolicyParams(window_open_delay_minutes=5, window_close_delay_minutes=15)
    at = lambda h, m: datetime(2026, 12, 18, h, m, tzinfo=timezone.utc)  # noqa: E731
    d = decide(inputs(params=p, now=at(19, 20), any_window_open=True))
    d = decide(inputs(params=p, now=at(19, 26), any_window_open=True, memory=d.memory))
    assert d.state is State.WINDOW_OPEN
    d = decide(
        inputs(
            params=p,
            now=at(22, 31),
            within_time_window=False,
            any_window_open=True,
            memory=d.memory,
        )
    )
    assert d.state is State.OUTSIDE_WINDOW
    d = decide(
        inputs(
            params=p,
            now=at(22, 41),
            within_time_window=False,
            any_window_open=False,
            memory=d.memory,
        )
    )
    assert d.state is State.OUTSIDE_WINDOW
    assert d.memory.window_open_since is None and d.memory.window_closed_at == at(22, 41)

    morning = datetime(2026, 12, 19, 5, 22, tzinfo=timezone.utc)
    d = decide(_kitchen_morning(d.memory, morning))
    assert d.state is State.PREHEAT and d.setpoint == 21.0


def test_door_left_open_overnight_sets_back_as_soon_as_the_room_starts():
    # Opened after the window closed and still open at the pre-heat: it has been open for
    # hours, so the setback applies at once rather than after another open delay.
    opened = datetime(2026, 12, 18, 22, 50, tzinfo=timezone.utc)
    p = PolicyParams(window_open_delay_minutes=5)
    d = decide(inputs(params=p, now=opened, within_time_window=False, any_window_open=True))
    assert d.state is State.OUTSIDE_WINDOW and d.memory.window_open_since == opened
    morning = datetime(2026, 12, 19, 5, 22, tzinfo=timezone.utc)
    d = decide(_kitchen_morning(d.memory, morning, door_open=True))
    assert d.state is State.WINDOW_OPEN and d.setpoint == 10.0


def test_door_closed_just_before_the_pre_heat_keeps_the_rest_of_the_close_delay():
    p = PolicyParams(window_open_delay_minutes=5, window_close_delay_minutes=15)
    at = lambda h, m: datetime(2026, 12, 19, h, m, tzinfo=timezone.utc)  # noqa: E731
    d = decide(inputs(params=p, now=at(4, 50), within_time_window=False, any_window_open=True))
    d = decide(
        inputs(
            params=p,
            now=at(5, 0),
            within_time_window=False,
            any_window_open=True,
            memory=d.memory,
        )
    )
    d = decide(
        inputs(
            params=p,
            now=at(5, 15),
            within_time_window=False,
            any_window_open=False,
            memory=d.memory,
        )
    )
    assert d.memory.window_closed_at == at(5, 15)
    d = decide(_kitchen_morning(d.memory, at(5, 22)))
    assert d.state is State.WINDOW_OPEN and d.setpoint == 10.0
    d = decide(_kitchen_morning(d.memory, at(5, 31)))
    assert d.state is State.PREHEAT and d.setpoint == 21.0


def test_door_followed_while_the_room_is_off():
    # Holiday, disabled or stood down: the contact is still followed, as outside the window.
    opened = T0 - timedelta(minutes=30)
    d = decide(inputs(holiday_mode=True, now=opened, any_window_open=True))
    assert d.state is State.OFF and d.memory.window_open_since == opened
    d = decide(
        inputs(
            holiday_mode=True,
            now=opened + timedelta(minutes=10),
            any_window_open=True,
            memory=d.memory,
        )
    )
    assert d.memory.window_override_engaged
    d = decide(inputs(holiday_mode=True, any_window_open=False, memory=d.memory))
    assert d.memory.window_open_since is None and d.memory.window_closed_at == T0


# --- pre-heat ----------------------------------------------------------------


def test_preheat_release_before_upward_switchpoint():
    z = ZoneState(
        19.5, 18.0, next_switchpoint_at=T0 + timedelta(minutes=40), next_switchpoint_setpoint=20.0
    )
    d = decide(inputs(memory=held(19.5), zone=z))
    assert d.state is State.PREHEAT and d.action is Action.RELEASE
    # once released the zone follows its schedule; nothing more to do until the switchpoint passes
    z_released = ZoneState(
        18.0, 18.0, next_switchpoint_at=z.next_switchpoint_at, next_switchpoint_setpoint=20.0
    )
    d2 = decide(inputs(memory=d.memory, zone=z_released))
    assert d2.state is State.PREHEAT and d2.action is Action.NONE


def _rise_ahead(current, minutes=40):
    return ZoneState(
        current,
        18.0,
        next_switchpoint_at=T0 + timedelta(minutes=minutes),
        next_switchpoint_setpoint=18.5,
    )


def test_a_room_still_short_is_not_handed_back_before_the_next_rise():
    # Bedroom 2, 22 Dec: 0.6 K short at 07:02 with 18.5 due at 08:00, released until 07:10.
    d = decide(inputs(memory=held(19.5), zone=_rise_ahead(19.5), short_of_goal_k=0.6))
    assert d.state is State.ACTIVE and d.action is Action.NONE
    assert d.memory.last_written_setpoint == 19.5
    # Kept up to its goal, not dropped again just inside the comfort tolerance.
    d = decide(inputs(memory=held(19.5), zone=_rise_ahead(19.5), short_of_goal_k=0.2))
    assert d.state is State.ACTIVE
    for short in (0.1, 0.0, -0.4):
        d = decide(inputs(memory=held(19.5), zone=_rise_ahead(19.5), short_of_goal_k=short))
        assert d.state is State.PREHEAT and d.action is Action.RELEASE


def test_a_room_handed_back_is_taken_up_again_only_when_clearly_short():
    released = OverrideMemory()
    for short in (0.0, 0.1, 0.2, 0.29):
        d = decide(inputs(memory=released, zone=_rise_ahead(18.0), short_of_goal_k=short))
        assert d.state is State.PREHEAT and d.action is Action.NONE
    d = decide(inputs(memory=released, zone=_rise_ahead(18.0), short_of_goal_k=0.3))
    assert d.state is State.ACTIVE and d.action is Action.WRITE and d.setpoint == 19.5


def test_without_a_planned_warmup_a_short_room_is_left_to_evohome():
    d = decide(inputs(memory=held(19.5), zone=_rise_ahead(19.5), short_of_goal_k=None))
    assert d.state is State.PREHEAT and d.action is Action.RELEASE


def test_a_short_room_before_a_rise_still_yields_to_windows_hands_and_a_due_preheat():
    short = {"zone": _rise_ahead(19.5), "short_of_goal_k": 0.6}
    d = decide(inputs(memory=held(19.5), preheat_setpoint=20.0, **short))
    assert d.state is State.PREHEAT and d.setpoint == 20.0
    d = decide(inputs(memory=held(19.5), holiday_mode=True, **short))
    assert d.state is State.OFF and d.action is Action.RELEASE
    opened = replace(held(19.5), window_open_since=T0 - timedelta(minutes=10))
    d = decide(inputs(memory=opened, any_window_open=True, **short))
    assert d.state is State.WINDOW_OPEN and d.setpoint == 10.0
    d = decide(inputs(memory=held(19.5), **{**short, "zone": _rise_ahead(22.0)}))
    assert d.state is State.MANUAL and d.action is Action.NONE


def test_a_short_room_before_a_rise_is_previewed_in_shadow():
    d = decide(inputs(shadow_mode=True, zone=_rise_ahead(18.0), short_of_goal_k=0.6))
    assert d.state is State.SHADOW and d.would_write == 19.5
    d = decide(inputs(shadow_mode=True, zone=_rise_ahead(18.0), short_of_goal_k=0.0))
    assert d.state is State.SHADOW and d.would_write is None


def test_no_preheat_for_downward_or_distant_switchpoint():
    down = ZoneState(
        19.5, 20.0, next_switchpoint_at=T0 + timedelta(minutes=40), next_switchpoint_setpoint=18.0
    )
    far = ZoneState(
        19.5, 18.0, next_switchpoint_at=T0 + timedelta(minutes=200), next_switchpoint_setpoint=20.0
    )
    assert decide(inputs(zone=down, memory=held(19.5))).state is State.ACTIVE
    assert decide(inputs(zone=far, memory=held(19.5))).state is State.ACTIVE


# --- shadow ------------------------------------------------------------------


def test_shadow_never_acts_but_reports_would_write():
    d = decide(inputs(shadow_mode=True))
    assert d.state is State.SHADOW and d.action is Action.NONE and d.would_write == 19.5
    dw = decide(
        inputs(
            shadow_mode=True,
            any_window_open=True,
            memory=OverrideMemory(window_open_since=T0 - timedelta(minutes=10)),
        )
    )
    assert dw.state is State.SHADOW and dw.would_write == 10.0
    assert dw.memory.last_written_at is None


def test_shadow_still_releases_when_turned_off():
    """Switching a room off while a v1-era override is held should still release it."""
    d = decide(inputs(shadow_mode=True, room_enabled=False, memory=held(19.0)))
    assert d.action is Action.RELEASE


def test_unknown_schedule_is_never_manual():
    """Right after a restart the schedule can be missing; a non-matching zone setpoint is not 'manual'."""
    d = decide(inputs(computed_setpoint=None, zone=ZoneState(19.0, None)))
    assert d.state is State.NO_DATA


def test_zone_at_next_switchpoint_value_near_switchpoint_is_not_manual():
    """Cloud schedule still says 18 at 06:31 while the zone already moved to 19 at 06:30."""
    z = ZoneState(
        19.0, 18.0, next_switchpoint_at=T0 - timedelta(minutes=1), next_switchpoint_setpoint=19.0
    )
    d = decide(inputs(memory=held(18.2), zone=z))
    assert d.state is not State.MANUAL
    far = ZoneState(
        19.0, 18.0, next_switchpoint_at=T0 + timedelta(hours=3), next_switchpoint_setpoint=19.0
    )
    assert decide(inputs(memory=held(18.2), zone=far)).state is State.MANUAL


def test_zone_parked_at_off_floor_is_off_not_manual():
    """A zone the owner turned off (evohome 5.0 floor) is deliberately off, not a dial change."""
    d = decide(inputs(zone=ZoneState(5.0, 18.0)))
    assert d.state is State.OFF and d.action is Action.NONE and "off floor" in d.reason
    # the 5.0 superseded any override of ours: never release it back to schedule
    d2 = decide(inputs(zone=ZoneState(5.0, 18.0), memory=held()))
    assert d2.state is State.OFF and d2.action is Action.NONE
    assert d2.memory.last_written_at is None  # ownership relinquished


def test_zone_raised_by_optimum_start_is_not_manual():
    """Evohome optimum start moves the zone to the next value up to an hour before the switchpoint."""
    z = ZoneState(
        19.0, 18.0, next_switchpoint_at=T0 + timedelta(minutes=55), next_switchpoint_setpoint=19.0
    )
    d = decide(inputs(memory=held(18.2), zone=z))
    assert d.state is not State.MANUAL


def test_manual_hold_deadline_is_frozen_at_detection():
    """A schedule source that later advertises the FOLLOWING switchpoint must not extend the hold."""
    z = ZoneState(
        21.0, 19.0, next_switchpoint_at=T0 + timedelta(minutes=30), next_switchpoint_setpoint=18.0
    )
    d = decide(inputs(memory=held(19.5), zone=z))
    assert d.state is State.MANUAL and d.memory.manual_release_at == T0 + timedelta(minutes=30)
    # 31 min on: the switchpoint passed; cloud already advertises tomorrow's switchpoint
    later_zone = ZoneState(
        21.0, 19.0, next_switchpoint_at=T0 + timedelta(hours=9), next_switchpoint_setpoint=18.0
    )
    d2 = decide(inputs(now=T0 + timedelta(minutes=31), memory=d.memory, zone=later_zone))
    assert d2.state is not State.MANUAL  # hold ended at the original switchpoint


def test_manual_readjustment_restarts_the_hold():
    d = decide(inputs(memory=held(19.5), zone=ZoneState(21.0, 19.0)))
    assert d.state is State.MANUAL and d.memory.manual_setpoint == 21.0
    # 110 min later the user picks a new value: a fresh hold starts
    late = T0 + timedelta(minutes=110)
    d2 = decide(inputs(now=late, memory=d.memory, zone=ZoneState(22.5, 19.0)))
    assert d2.state is State.MANUAL and d2.memory.manual_detected_at == late
    # 30 min after that (past the original 120-min mark) it is still holding
    d3 = decide(
        inputs(now=late + timedelta(minutes=30), memory=d2.memory, zone=ZoneState(22.5, 19.0))
    )
    assert d3.state is State.MANUAL


def test_written_target_is_clamped_and_remembered_as_transmitted():
    """Memory must hold the value that went on the wire, or the echo looks manual."""
    d = decide(inputs(computed_setpoint=31.0))
    assert d.action is Action.WRITE and d.setpoint == 30.0
    assert d.memory.last_written_setpoint == 30.0 and "clamped" in d.reason
    # zone echoes 30: recognised as ours, not manual
    d2 = decide(
        inputs(
            now=T0 + timedelta(minutes=5),
            memory=d.memory,
            computed_setpoint=31.0,
            zone=ZoneState(30.0, 19.0),
        )
    )
    assert d2.state is State.ACTIVE and d2.action is Action.NONE


def test_dial_returned_to_our_old_value_during_hold_stays_manual():
    """User sets 22, then changes their mind back to our unexpired 20.5: still their call."""
    m = held(20.5, minutes_ago=20)
    d = decide(inputs(memory=m, zone=ZoneState(22.0, 19.0)))
    assert d.state is State.MANUAL
    d2 = decide(inputs(now=T0 + timedelta(minutes=10), memory=d.memory, zone=ZoneState(20.5, 19.0)))
    assert d2.state is State.MANUAL  # readjustment, not our echo
    assert d2.memory.manual_detected_at == T0 + timedelta(minutes=10)  # fresh hold


def test_standing_hold_outranks_preheat_release():
    """User at 20.5 during a hold, next switchpoint also 20.5 soon: still MANUAL, no release."""
    m = held(20.5, minutes_ago=20)
    d = decide(inputs(memory=m, zone=ZoneState(22.0, 19.0)))
    assert d.state is State.MANUAL
    z = ZoneState(
        20.5, 19.0, next_switchpoint_at=T0 + timedelta(minutes=40), next_switchpoint_setpoint=20.5
    )
    d2 = decide(inputs(now=T0 + timedelta(minutes=10), memory=d.memory, zone=z))
    assert d2.state is State.MANUAL and d2.action is Action.NONE


def test_standing_hold_ends_when_zone_back_at_schedule():
    d = decide(inputs(zone=ZoneState(22.0, 19.0)))
    assert d.state is State.MANUAL
    d2 = decide(inputs(now=T0 + timedelta(minutes=10), memory=d.memory, zone=ZoneState(19.0, 19.0)))
    assert d2.state is State.ACTIVE and d2.memory.manual_detected_at is None


def test_floor_clamped_write_echo_is_not_user_off():
    """Computed 4 -> write 5; the echo of our own 5 must not release/loop."""
    d = decide(inputs(computed_setpoint=4.0, zone=ZoneState(6.0, 6.0)))
    assert d.action is Action.WRITE and d.setpoint == 5.0
    d2 = decide(
        inputs(
            now=T0 + timedelta(minutes=5),
            memory=d.memory,
            computed_setpoint=4.0,
            zone=ZoneState(5.0, 6.0),
        )
    )
    assert d2.action is Action.NONE and d2.state is State.ACTIVE
    # but a 5.0 we did NOT write is still the owner's off
    d3 = decide(inputs(computed_setpoint=4.0, zone=ZoneState(5.0, 6.0)))
    assert d3.state is State.OFF


def test_non_finite_targets_are_never_written():
    inf = float("inf")
    d = decide(inputs(computed_setpoint=inf))
    assert d.action is Action.NONE and "non-finite" in d.reason
    # shadow preview matches: nothing to preview
    d3 = decide(inputs(shadow_mode=True, computed_setpoint=inf))
    assert d3.would_write is None


def test_shadow_would_write_is_bounded_like_active():
    d = decide(inputs(shadow_mode=True, computed_setpoint=31.0))
    assert d.would_write == 30.0


def test_manual_takeover_relinquishes_write_ownership():
    """Once manual control is detected, our old write is dead: disable must not release."""
    d = decide(inputs(memory=held(20.5, minutes_ago=10), zone=ZoneState(22.0, 19.0)))
    assert d.state is State.MANUAL and d.memory.last_written_at is None
    # user returns to our old value, then OT is disabled: their setting stays
    d2 = decide(inputs(now=T0 + timedelta(minutes=10), memory=d.memory, zone=ZoneState(20.5, 19.0)))
    assert d2.state is State.MANUAL
    d3 = decide(
        inputs(
            now=T0 + timedelta(minutes=15),
            room_enabled=False,
            memory=d2.memory,
            zone=ZoneState(20.5, 19.0),
        )
    )
    assert d3.action is Action.NONE


def test_user_five_after_manual_takeover_is_owner_off():
    """OT wrote 5 (clamp), user set 22, user set 5: that 5 is the owner's off, not our echo."""
    d = decide(inputs(computed_setpoint=4.0, zone=ZoneState(6.0, 6.0)))
    assert d.setpoint == 5.0
    d2 = decide(
        inputs(
            now=T0 + timedelta(minutes=5),
            memory=d.memory,
            computed_setpoint=4.0,
            zone=ZoneState(22.0, 6.0),
        )
    )
    assert d2.state is State.MANUAL
    d3 = decide(
        inputs(
            now=T0 + timedelta(minutes=10),
            memory=d2.memory,
            computed_setpoint=4.0,
            zone=ZoneState(5.0, 6.0),
        )
    )
    assert d3.state is State.OFF and d3.action is Action.NONE


def test_cancelled_hold_survives_no_data_and_preheat_paths():
    """Zone back at schedule clears the hold even when the branch taken is NO_DATA/PREHEAT."""
    d = decide(inputs(zone=ZoneState(22.0, 19.0)))
    assert d.state is State.MANUAL
    # back at schedule + no computed setpoint: NO_DATA must persist the cleared hold
    d2 = decide(
        inputs(
            now=T0 + timedelta(minutes=10),
            memory=d.memory,
            computed_setpoint=None,
            zone=ZoneState(19.0, 19.0),
        )
    )
    assert d2.state is State.NO_DATA and d2.memory.manual_detected_at is None
    # back at schedule + imminent upward switchpoint: PREHEAT must persist it too
    z = ZoneState(
        19.0, 19.0, next_switchpoint_at=T0 + timedelta(minutes=40), next_switchpoint_setpoint=21.0
    )
    d3 = decide(inputs(now=T0 + timedelta(minutes=10), memory=d.memory, zone=z))
    assert d3.state is State.PREHEAT and d3.memory.manual_detected_at is None


def test_expired_hold_is_not_redetected_before_reclaim():
    """Hold expires during a NO_DATA gap; on recovery the unchanged value must resume, not re-hold."""
    d = decide(inputs(zone=ZoneState(22.0, 19.0)))
    assert d.state is State.MANUAL
    after = T0 + timedelta(minutes=125)  # past the 120-min hold
    # data gap at expiry: NO_DATA keeps the (expired) record
    d2 = decide(
        inputs(now=after, memory=d.memory, computed_setpoint=None, zone=ZoneState(22.0, 19.0))
    )
    assert d2.state is State.NO_DATA and d2.memory.manual_release_at is not None
    # data recovers: resume and write, no fresh hold
    d3 = decide(
        inputs(now=after + timedelta(minutes=5), memory=d2.memory, zone=ZoneState(22.0, 19.0))
    )
    assert d3.state is State.ACTIVE and d3.action is Action.WRITE
    # once the zone echoes our write, the manual record is finally cleared
    d4 = decide(
        inputs(
            now=after + timedelta(minutes=10), memory=d3.memory, zone=ZoneState(d3.setpoint, 19.0)
        )
    )
    assert d4.memory.manual_detected_at is None


def test_expired_hold_readjustment_still_starts_fresh_hold():
    d = decide(inputs(zone=ZoneState(22.0, 19.0)))
    after = T0 + timedelta(minutes=125)
    d2 = decide(inputs(now=after, memory=d.memory, zone=ZoneState(23.5, 19.0)))
    assert d2.state is State.MANUAL and d2.memory.manual_detected_at == after


def test_missing_schedule_does_not_clear_reclaim_record():
    """Schedule vanishes while a reclaim is pending: the record must survive its return."""
    d = decide(inputs(zone=ZoneState(22.0, 19.0)))
    after = T0 + timedelta(minutes=125)
    d2 = decide(
        inputs(now=after, memory=d.memory, computed_setpoint=None, zone=ZoneState(22.0, None))
    )
    assert d2.memory.manual_release_at is not None  # kept: no schedule, no evidence
    # schedule returns: unchanged 22 resumes with a write, no fresh hold
    d3 = decide(
        inputs(now=after + timedelta(minutes=5), memory=d2.memory, zone=ZoneState(22.0, 19.0))
    )
    assert d3.state is State.ACTIVE and d3.action is Action.WRITE


def test_accepted_reclaim_is_not_resent_every_cycle():
    """Zone hasn't echoed the reclaim write yet: normal suppression applies, no write storm."""
    d = decide(inputs(zone=ZoneState(22.0, 19.0)))
    after = T0 + timedelta(minutes=125)
    d2 = decide(inputs(now=after, memory=d.memory, zone=ZoneState(22.0, 19.0)))
    assert d2.action is Action.WRITE  # the reclaim
    # next cycle: zone still shows 22 (echo lag) — no second write
    d3 = decide(
        inputs(now=after + timedelta(minutes=5), memory=d2.memory, zone=ZoneState(22.0, 19.0))
    )
    assert d3.action is Action.NONE and "unchanged" in d3.reason


def test_zero_minute_hold_reclaims_immediately():
    p = PolicyParams(manual_hold_minutes=0)
    d = decide(inputs(params=p, memory=held(19.5), zone=ZoneState(22.0, 19.0)))
    assert d.state is State.ACTIVE and d.action is Action.WRITE


def test_expired_write_value_is_not_treated_as_ours():
    """Someone selecting the same number as an old, expired OT write is a manual change."""
    m = held(19.5, minutes_ago=90)  # override expired (60 min)
    d = decide(inputs(memory=m, zone=ZoneState(19.5, 19.0)))
    assert d.state is State.MANUAL


def test_zone_lagging_after_downward_switchpoint_is_not_manual():
    """At 21:00 the schedule drops to 16 but the zone still reports 19 for a few minutes."""
    z = ZoneState(
        19.0, 16.0, previous_schedule_setpoint=19.0, schedule_changed_at=T0 - timedelta(minutes=5)
    )
    d = decide(inputs(memory=held(19.2, minutes_ago=70), zone=z))
    assert d.state is not State.MANUAL
    # but a stale change long past no longer excuses it
    old = ZoneState(
        19.0, 16.0, previous_schedule_setpoint=19.0, schedule_changed_at=T0 - timedelta(hours=2)
    )
    assert decide(inputs(memory=held(19.2, minutes_ago=70), zone=old)).state is State.MANUAL


# --- held by gentle heating outside the operating window ---------------------------------


def test_held_by_gentle_heating_at_night_hands_and_windows_count_as_by_day():
    night = {"within_time_window": False, "gentle_holds": True}
    at_schedule, by_hand = ZoneState(19.0, 19.0), ZoneState(23.0, 19.0)
    opened = OverrideMemory(window_open_since=T0 - timedelta(hours=1))
    for told in (None, 21.5):  # whether or not it has a target for the radiator just now
        kw = night | {"gentle_setpoint": told}
        assert decide(inputs(**kw, zone=by_hand)).state is State.MANUAL
        d = decide(inputs(**kw, zone=at_schedule, memory=opened, any_window_open=True))
        assert d.state is State.WINDOW_OPEN and d.action is Action.WRITE
    # Told nothing, it is at its schedule, without the correction it has by day.
    d = decide(inputs(**night, zone=at_schedule))
    assert (d.state, d.action) == (State.OUTSIDE_WINDOW, Action.NONE)
    d = decide(inputs(**night, zone=ZoneState(19.5, 19.0), memory=held()))
    assert (d.state, d.action) == (State.OUTSIDE_WINDOW, Action.RELEASE)
    # Left alone otherwise, as ever.
    d = decide(inputs(within_time_window=False, zone=by_hand))
    assert (d.state, d.action) == (State.OUTSIDE_WINDOW, Action.NONE)


def test_a_hold_that_is_over_at_night_goes_back_to_the_schedule_once():
    night = {"within_time_window": False, "gentle_holds": True, "zone": ZoneState(23.0, 19.0)}
    hold = OverrideMemory(
        manual_detected_at=T0 - timedelta(hours=9),
        manual_release_at=T0 - timedelta(minutes=1),
        manual_setpoint=23.0,
    )
    d = decide(inputs(**night, memory=hold))
    assert d.action is Action.RELEASE and d.memory.manual_detected_at is None
    # Not heard to have arrived, it is a new hold and not a command at every look.
    assert decide(inputs(**night, memory=d.memory)).state is State.MANUAL
