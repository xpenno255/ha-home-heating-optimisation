"""Occupied-period maintenance and room-specific compensation."""

from datetime import datetime, timedelta, timezone

import pytest

from custom_components.home_heating_optimisation.control.comfort.coordinator import (
    OTCoordinator,
    OTCoordinatorData,
)
from custom_components.home_heating_optimisation.control.comfort.core.maintenance import (
    CoolingTrend,
)
from custom_components.home_heating_optimisation.control.comfort.core.overdrive import (
    OverdriveState,
)
from custom_components.home_heating_optimisation.control.migration import handover
from tests.control.test_runtime import controlled as controlled  # noqa: F401 - fixture
from tests.control.test_runtime import setup, start

T0 = datetime(2026, 12, 16, 20, tzinfo=timezone.utc)
SWITCH = "switch.home_heating_optimisation_living_room_control_predictive_maintenance_enabled"
TRUST = "number.home_heating_optimisation_living_room_control_trust_k"


def push(trend, minute, air, limit=1, source="air", goal=20):
    return trend.push(T0 + timedelta(minutes=minute), source, goal, air, limit, 600)


def test_falling_at_target_anticipates_a_dip_and_stops_on_rebound():
    trend = CoolingTrend()
    for minute, temp in enumerate([20.3] * 8 + [20.2] * 8 + [20.1] * 4):
        assert push(trend, minute, temp) == 0
    assert push(trend, 20, 20) == 0.3
    assert push(trend, 21, 19.9, limit=0.2) == 0.2
    assert push(trend, 22, 20) == 0
    assert push(trend, 23, 19.9) == 0  # too soon for another start


@pytest.mark.parametrize(
    "series",
    [
        [20.0] * 32,
        [20.1, 20.0] * 16,
        [20.3] * 15 + [19.9] * 17,
        [19.8] * 10 + [19.9] * 10 + [20] * 12,
        [20.4] * 10 + [20.3] * 10 + [20.2] * 12,
        [20.2] * 10 + [20.1] * 10 + [19.7] * 12,
    ],
)
def test_no_push_for_flat_noise_single_drop_rise_surplus_or_recovery(series):
    trend = CoolingTrend()
    assert not any(push(trend, m, v) for m, v in enumerate(series))


@pytest.mark.parametrize("goal", [19.9, 20.1])
def test_recent_second_step_starts_early_only_after_a_repeated_low(goal):
    trend = CoolingTrend()
    readings = [20.2] * 19 + [20.1] * 7 + [20.0, 20.1]
    for minute, temp in enumerate(readings):
        assert push(trend, minute, temp, goal=goal) == 0
    assert push(trend, 28, 20.0, goal=goal) == 0.3
    assert push(trend, 29, 20.0, goal=goal, limit=0.2) == 0.2
    assert push(trend, 30, 20.1, goal=goal) == 0


def test_above_goal_a_single_low_does_not_start_a_push():
    trend = CoolingTrend()
    for minute, temp in enumerate([20.3] * 12 + [20.2] * 12 + [20.1, 20.2, 20.2]):
        assert push(trend, minute, temp) == 0


@pytest.mark.parametrize("change", [{"source": "other"}, {"goal": 19.85}, {"minute": 27}])
def test_a_new_sensor_goal_or_gap_restarts_observation(change):
    trend = CoolingTrend()
    for m in range(20):
        push(trend, m, 20.3 if m < 8 else 20.1)
    assert push(trend, **{"minute": 20, "air": 20, **change}) == 0


@pytest.mark.parametrize(
    "block",
    [
        {"occupancy_status": "unoccupied"},
        {"occupancy_status": "no_sensor"},
        {"away_status": "off"},
        {"away_status": "waiting"},
        {"away_setback_k": 0.5},
        {"air_standin": True},
        {"air_qualified": False},
        {"air_evidence_at": T0},
        {"next_switchpoint_at": T0 + timedelta(minutes=30)},
        {"time_window_active": False},
        {"preheating": True},
        {"hold": True},
    ],
)
def test_ineligible_cycle_discards_the_trend(block):
    room = OTCoordinator.__new__(OTCoordinator)
    room._cooling = CoolingTrend()
    room.predictive_maintenance_enabled = True
    room.predictive_braking_enabled = True
    room._overdrive = OverdriveState()
    room._overdrive_settings = lambda: {"catchup_overdrive_k": 1}
    room._tunables = {}
    room._config = {"occupancy_sensor": "binary_sensor.study"}
    for m in range(22):
        now = T0 + timedelta(minutes=m)
        d = OTCoordinatorData(
            occupancy_status="disabled",
            away_status="home",
            air_temp_source="sensor.air",
            air_evidence_at=now,
            air_qualified=True,
            air_temp=20.3 if m < 8 else 20.1 if m < 20 else 20,
            air_setpoint=20,
            time_window_active=True,
        )
        overrides = block if m == 20 else {}
        for k, v in overrides.items():
            if k not in ("preheating", "hold"):
                setattr(d, k, v)
        room._overdrive_now(
            d, now, overrides.get("preheating", False), overrides.get("hold", False)
        )
        assert d.maintenance_push_k == 0


@pytest.mark.parametrize("override", ["none", "window", "manual"])
async def test_opt_in_writes_one_bounded_push_and_does_not_learn_it(  # noqa: F811
    hass, controlled, sources, freezer, override
):
    hass.states.async_set("climate.study", "auto", {"current_temperature": 20, "temperature": 20})
    _, controls, calls = await start(hass, controlled)
    await handover(controls)
    await controls.set_mode("study", "active")
    room = controls.rooms["study"]
    room._away_setback = lambda now: (0, "home")
    room._overdrive_settings = lambda: {"catchup_overdrive_k": 1}
    assert hass.states.get(SWITCH).state == "off"
    await hass.services.async_call("switch", "turn_on", {"entity_id": SWITCH}, blocking=True)
    assert controls.settings.get("flags")["study:predictive_maintenance_enabled"]
    goal = room.data.air_setpoint
    for m in range(21):
        freezer.tick(timedelta(minutes=1))
        if m == 20 and override == "window":
            room._any_on = lambda ids: True
        if m == 20 and override == "manual":
            hass.states.async_set(
                "climate.study", "auto", {"current_temperature": 20, "temperature": 23}
            )
        hass.states.async_set(
            "sensor.air", round(goal + (20 - m) * 0.02, 2), {"unit_of_measurement": "°C"}
        )
        await room.async_refresh()
    if override != "none":
        assert room.data.maintenance_push_k == 0
        assert "predictive maintenance" not in room.data.reason
        if override == "manual":
            assert room.data.state == "manual"
        return
    assert room.data.maintenance_push_k == room.data.overdrive_k == 0.3
    assert "predictive maintenance" in room.data.reason
    assert [d for kind, d in calls if kind == "ramses"][-1]["setpoint"] == pytest.approx(goal + 0.3)
    assert room._store.get("overdrive")["value"] <= 0
    assert room.data.overdrive_hold_k == 0
    await hass.services.async_call("switch", "turn_off", {"entity_id": SWITCH}, blocking=True)
    assert room.data.maintenance_push_k == 0


@pytest.mark.parametrize(("before", "trial"), [(0.4, 0.5), (0.2, 0.3)])
async def test_compensation_trial_uses_the_persistent_room_number(  # noqa: F811
    hass, controlled, sources, before, trial
):
    hass.states.async_set("sensor.air", 20, {"unit_of_measurement": "°C"})
    hass.states.async_set("climate.cloud", "auto", {"status": {"setpoints": {"this_sp_temp": 20}}})
    entry = await setup(hass, controlled)
    room = entry.runtime_data.controls.rooms["study"]
    for value in (before, trial):
        await hass.services.async_call(
            "number", "set_value", {"entity_id": TRUST, "value": value}, blocking=True
        )
        assert room.get_tunable("trust_k") == room._store.get("trust_k") == value
        assert room.data.offset_trusted == pytest.approx(
            room.data.offset_physical * value, abs=0.001
        )
        assert room.data.schedule_setpoint == 20


async def test_braking_without_maintenance(hass, controlled, sources, freezer):  # noqa: F811
    hass.states.async_set("climate.study", "auto", {"current_temperature": 20, "temperature": 20})
    _, controls, calls = await start(hass, controlled)
    await handover(controls)
    await controls.set_mode("study", "active")
    room = controls.rooms["study"]
    room._away_setback = lambda now: (0, "home")
    room._overdrive_settings = lambda: {"catchup_overdrive_k": 1}
    switch = SWITCH.replace("maintenance", "braking")
    assert hass.states.get(switch).state == "off"
    await hass.services.async_call("switch", "turn_on", {"entity_id": switch}, blocking=True)
    assert controls.settings.get("flags")["study:predictive_braking_enabled"]
    goal = room.data.air_setpoint
    for m in range(21):
        freezer.tick(timedelta(minutes=1))
        hass.states.async_set(
            "sensor.air", round(goal - (20 - m) * 0.03, 2), {"unit_of_measurement": "°C"}
        )
        await room.async_refresh()
    assert room.data.brake_cap_k == -0.3
    assert "predictive braking" in room.data.reason
    assert [d for kind, d in calls if kind == "ramses"][-1]["setpoint"] == pytest.approx(goal - 0.3)
    assert room._store.get("overdrive")["value"] >= 0
    await hass.services.async_call("switch", "turn_off", {"entity_id": switch}, blocking=True)
    assert room.data.brake_cap_k is None
