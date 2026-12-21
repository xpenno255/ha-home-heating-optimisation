from datetime import datetime, timedelta

from custom_components.home_heating_optimisation.control.comfort.core.maintenance import (
    CoolingTrend,
)
from custom_components.home_heating_optimisation.control.comfort.core.policy import (
    OverrideMemory,
    PolicyInputs,
    PolicyParams,
    ZoneState,
    decide,
)


def replay(enabled):
    trend = CoolingTrend()
    memory = OverrideMemory()
    readings = {
        0: 20.6,
        5: 20.5,
        12: 20.4,
        28: 20.5,
        38: 20.6,
        41: 20.7,
        46: 20.8,
        54: 21.0,
        57: 21.1,
        64: 21.2,
        66: 21.3,
        71: 21.5,
        74: 21.6,
        76: 21.7,
        79: 21.8,
    }
    pushes = {0: 1.0, 46: 0.6, 54: 0.0, 57: -0.1, 64: -0.2, 66: -0.3, 71: -0.5}
    for m in range(80):
        now = datetime(2026, 12, 21, 17, 22, 41) + timedelta(minutes=m)
        if m in readings:
            air = readings[m]
        if m in pushes:
            push = pushes[m]
        trend.observe(now, "air", 21, air)
        cap = trend.brake_cap(now, 1) if enabled else None
        target = 21 + (push if cap is None else min(push, cap))
        decision = decide(
            PolicyInputs(
                now,
                True,
                True,
                False,
                True,
                False,
                target,
                ZoneState(memory.last_written_setpoint or 20.2, 20.2),
                memory,
                room_wants_heat=air <= 21,
                params=PolicyParams(write_step=0.3),
            )
        )
        memory = decision.memory
        if decision.setpoint is not None:
            yield now.strftime("%H:%M"), decision.setpoint


def test_evening_replay():
    """Minute samples and ordinary push changes from the 21 December recovery."""
    assert list(replay(False)) == [
        ("17:22", 22),
        ("18:07", 22),
        ("18:08", 21.6),
        ("18:16", 21),
        ("18:28", 20.7),
    ]
    assert list(replay(True)) == [("17:22", 22), ("18:05", 21), ("18:18", 20.7)]


def test_braking_guardrails():
    trend = CoolingTrend()
    now = datetime(2026, 12, 21, 18)
    for m in range(21):
        trend.observe(now + timedelta(minutes=m), "air", 21, 20.7 if m < 12 else 21)
        assert trend.brake_cap(now + timedelta(minutes=m), 1) is None
    for m in range(21, 42):
        t = now + timedelta(minutes=m)
        trend.observe(t, "other", 21, 20.6 if m < 29 else 20.8 if m < 36 else 21)
    assert trend.brake_cap(t, 0.2) == -0.2
    trend.observe(t + timedelta(minutes=1), "other", 21, 20.9)
    assert trend.brake_cap(t + timedelta(minutes=1), 1) is None
    trend.observe(t + timedelta(minutes=2), "other", 21.2, 21)
    assert trend.brake_cap(t + timedelta(minutes=2), 1) is None
