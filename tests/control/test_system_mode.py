"""Hands off while the Evohome controller is in away or off."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from custom_components.home_heating_optimisation.control.comfort.const import (
    ENTITY_EVOHOME_CONTROLLER,
)
from custom_components.home_heating_optimisation.control.comfort.core.policy import (
    Action,
    OverrideMemory,
    State,
    ZoneState,
)
from custom_components.home_heating_optimisation.control.comfort.core.policy import (
    decide as decide,
)
from custom_components.home_heating_optimisation.control.overview import house_view
from custom_components.home_heating_optimisation.control.system_mode import (
    RESUME_AFTER,
    SystemModeGate,
    controller_mode,
)
from custom_components.home_heating_optimisation.scorecard.core import add_passive
from tests.control.test_comfort_policy import T0, held, inputs
from tests.control.test_runtime import controlled as controlled  # noqa: F401 - fixture
from tests.test_preheat_runtime import ready, refresh, writes

NOW = datetime(2026, 12, 2, 8, 0, tzinfo=timezone.utc)


def set_mode(hass, mode, state="heat", **attrs):
    hass.states.async_set(
        ENTITY_EVOHOME_CONTROLLER,
        state,
        {"system_mode": {"system_mode": mode, "until": None}, **attrs},
    )


# --- reading the controller ---------------------------------------------------


def test_controller_mode_reads_the_attribute_and_falls_back():
    def state(value, attrs=None):
        return SimpleNamespace(state=value, attributes=attrs or {})

    assert controller_mode(state("heat", {"system_mode": {"system_mode": "away"}})) == "away"
    assert controller_mode(state("heat", {"system_mode": "auto"})) == "auto"
    # a version without the attribute: the entity state and preset still say it
    assert controller_mode(state("off")) == "heat_off"
    assert controller_mode(state("heat", {"preset_mode": "away"})) == "away"
    assert controller_mode(state("heat", {"preset_mode": "none"})) is None
    for unreadable in ("unavailable", "unknown"):
        assert controller_mode(state(unreadable, {"system_mode": {"system_mode": "away"}})) is None
    assert controller_mode(None) is None


# --- the gate -----------------------------------------------------------------


def test_gate_is_passive_in_away_and_off_immediately(hass):
    gate = SystemModeGate(hass)
    assert gate.check(NOW) is None  # no controller entity yet: no opinion
    for mode, word in (("away", "away"), ("heat_off", "off")):
        gate = SystemModeGate(hass)
        set_mode(hass, mode)
        assert gate.check(NOW) == f"Evohome controller is in {word} mode"
        assert gate.take_changes() == [("passive", mode, NOW)]


def test_other_modes_do_not_stand_the_integration_down(hass):
    gate = SystemModeGate(hass)
    for mode in ("auto", "auto_with_reset", "eco", "day_off", "custom"):
        set_mode(hass, mode)
        assert gate.check(NOW) is None, mode


def test_gate_resumes_only_after_the_resume_delay(hass):
    gate = SystemModeGate(hass)
    set_mode(hass, "away")
    gate.check(NOW)
    set_mode(hass, "auto")
    assert "resuming" in gate.check(NOW + timedelta(minutes=1))
    assert gate.check(NOW + timedelta(minutes=1) + RESUME_AFTER - timedelta(seconds=1))
    assert gate.check(NOW + timedelta(minutes=1) + RESUME_AFTER) is None
    assert [c[0] for c in gate.take_changes()] == ["passive", "resumed"]


def test_the_holiday_automations_reset_flicker_never_resumes(hass):
    """The holiday automation passes through auto for a minute between reset and away."""
    gate = SystemModeGate(hass)
    set_mode(hass, "away")
    gate.check(NOW)
    set_mode(hass, "auto")
    gate.check(NOW + timedelta(minutes=1))
    set_mode(hass, "away")
    assert gate.check(NOW + timedelta(minutes=2)) == "Evohome controller is in away mode"
    # the wait starts again from the next time it leaves
    set_mode(hass, "auto")
    gate.check(NOW + timedelta(minutes=3))
    assert gate.check(NOW + timedelta(minutes=3) + RESUME_AFTER - timedelta(seconds=1))
    assert [c[0] for c in gate.take_changes()] == ["passive"]


def test_an_unreadable_controller_changes_nothing(hass):
    gate = SystemModeGate(hass)
    hass.states.async_set(ENTITY_EVOHOME_CONTROLLER, "unavailable")
    assert gate.check(NOW) is None  # not passive by default: a restart does not stand it down
    set_mode(hass, "away")
    gate.check(NOW)
    hass.states.async_set(ENTITY_EVOHOME_CONTROLLER, "unavailable")
    assert gate.check(NOW + timedelta(hours=2)) == "Evohome controller is in away mode"
    assert gate.report(NOW + timedelta(hours=2))["since"] == NOW.isoformat()


# --- the room policy ------------------------------------------------------------


def test_passive_room_is_off_with_the_reason_and_leaves_a_free_zone_alone():
    d = decide(inputs(passive_reason="Evohome controller is in away mode"))
    assert d.state is State.OFF and d.action is Action.NONE
    assert d.reason == "Evohome controller is in away mode"


def test_passive_room_releases_its_own_held_override_once():
    kw = dict(passive_reason="Evohome controller is in away mode", memory=held())
    d = decide(inputs(zone=ZoneState(19.5, 19.0), **kw))
    assert d.state is State.OFF and d.action is Action.RELEASE
    d2 = decide(inputs(zone=ZoneState(19.5, 19.0), **{**kw, "memory": d.memory}))
    assert d2.action is Action.NONE


def test_the_away_setpoint_is_not_taken_for_a_manual_override():
    """Evohome drops every zone to its away setpoint: that is not somebody turning a dial."""
    d = decide(
        inputs(
            passive_reason="Evohome controller is in away mode",
            zone=ZoneState(current_setpoint=15.0, schedule_setpoint=19.0),
            memory=OverrideMemory(),
        )
    )
    assert d.state is State.OFF and d.memory.manual_detected_at is None
    # and nothing is left behind to hold the room after the controller returns to auto
    back = decide(inputs(zone=ZoneState(19.0, 19.0), now=T0 + timedelta(hours=1), memory=d.memory))
    assert back.state is not State.MANUAL


# --- end to end: rooms, planner, boiler, hot water --------------------------------


async def test_away_stands_down_a_warming_room_and_its_plan_then_resumes(
    hass,
    controlled,  # noqa: F811
    freezer,
):
    heating, controls, calls = await ready(hass, controlled, freezer, "active")
    optimum, room = heating.optimum, controls.rooms["study"]
    plan = optimum.plans["study"]
    freezer.move_to(plan.start_at + timedelta(minutes=1))
    set_mode(hass, "auto")
    await refresh(hass, controls)
    assert room.data.preheating and optimum.plans["study"].started
    held_setpoint = writes(calls)[-1]
    calls.clear()

    # the controller goes to away: the room is released once, and left alone
    freezer.move_to(plan.start_at + timedelta(minutes=2))
    set_mode(hass, "away")
    hass.states.async_set(
        "climate.study",
        "heat",
        {**hass.states.get("climate.study").attributes, "temperature": held_setpoint},
    )
    await refresh(hass, controls)
    assert room.data.state == "off" and "away" in room.data.reason
    assert not room.data.preheating and not room.data.time_window_active
    assert [d for kind, d in calls if kind == "ramses"] == [
        {"entity_id": "climate.study", "mode": "follow_schedule"}
    ]
    assert optimum.preheat("study") is None  # the boiler side sees no pre-heat
    assert controls.preheat_rooms() == []
    assert controls.warmup_rooms()[0][6] is False  # not in its window for warm-up/catch-up
    await optimum.step()
    assert optimum.plans["study"].interrupted  # reported, but it teaches nothing
    events = heating.journal.events(kinds=["mode_change"])
    assert any(e["data"].get("to") == "passive" for e in events)
    assert "away" in house_view(controls)["paused"]  # the card's top line
    calls.clear()
    await refresh(hass, controls)
    assert calls == []  # nothing more is sent while it stays away

    # back to auto: still hands off for the resume delay, then it carries on
    freezer.move_to(plan.start_at + timedelta(minutes=3))
    set_mode(hass, "auto")
    await refresh(hass, controls)
    assert room.data.state == "off" and "resuming" in room.data.reason
    freezer.move_to(plan.start_at + timedelta(minutes=3) + RESUME_AFTER)
    await refresh(hass, controls)
    assert room.data.state != "off"
    assert any(
        e["data"].get("to") == "normal" for e in heating.journal.events(kinds=["mode_change"])
    )
    assert "paused" not in house_view(controls)
    heating.analytics = None


async def test_away_stops_the_boiler_writing_and_it_is_restored_when_back(
    hass,
    controlled,  # noqa: F811
    freezer,
):
    heating, controls, calls = await ready(hass, controlled, freezer, "shadow")
    await controls.set_mode("boiler", "auto")
    boiler = controls.boiler
    set_mode(hass, "auto")
    hass.states.async_set("sensor.study_demand", 60)
    await refresh(hass, controls)
    assert boiler.data.passive_reason is None and boiler.data.override == "auto"
    assert any(kind == "number" for kind, _ in calls)
    calls.clear()

    set_mode(hass, "away")
    hass.states.async_set("sensor.outdoor", 2, {"unit_of_measurement": "°C"})
    await refresh(hass, controls)
    assert "away" in boiler.data.passive_reason
    assert boiler.data.override == "auto"  # the setting itself is untouched
    assert not [
        c for c in calls if c[0] == "number" and c[1]["entity_id"] == "number.flow_setpoint"
    ]
    heating.analytics = None


async def test_hot_water_raises_wait_but_a_raised_target_is_still_restored(
    hass,
    controlled,  # noqa: F811
    freezer,
):
    heating, controls, calls = await ready(hass, controlled, freezer, "shadow")
    set_mode(hass, "auto")
    assert controls.dhw_guard_reason("water_heater.hw") is None
    set_mode(hass, "heat_off")
    assert "off" in controls.dhw_guard_reason("water_heater.hw")
    assert controls.dhw_guard_reason("water_heater.hw", restore=True) is None
    # a mode change and the actuators' own gate are not refused for it
    assert controls.guard_reason("study", passive=False) != controls.guard_reason("study")
    assert controls.can_write("boiler") == (controls.guard_reason("boiler", passive=False) is None)
    heating.analytics = None


def test_scorecard_counts_the_minutes_stood_down():
    day = {}
    add_passive(day, 1.0, False)
    assert "passive_minutes" not in day
    add_passive(day, 1.0, True)
    add_passive(day, 2.5, True)
    assert day["passive_minutes"] == 3.5


def test_gate_status_survives_a_restart_and_ignores_bad_data(hass):
    gate = SystemModeGate(hass)
    set_mode(hass, "away")
    gate.check(NOW)
    saved = gate.snapshot()
    assert saved == {"passive": True, "since": NOW.isoformat(), "mode": "away"}

    hass.states.async_set(ENTITY_EVOHOME_CONTROLLER, "unavailable")
    again = SystemModeGate(hass)
    again.restore(saved)
    # not yet heard from after the restart: still stood down, and no second journal entry
    assert again.check(NOW + timedelta(hours=1)) == "Evohome controller is in away mode"
    assert again.take_changes() == []
    set_mode(hass, "auto")
    later = NOW + timedelta(hours=2)
    assert again.check(later)
    assert again.check(later + RESUME_AFTER) is None

    for bad in (None, [], {"passive": False}, {"passive": True, "since": "nonsense"}):
        fresh = SystemModeGate(hass)
        fresh.restore(bad)
        assert fresh.passive == bool(isinstance(bad, dict) and bad.get("passive"))
        assert fresh.since is None


async def test_a_restart_on_holiday_stays_stood_down_until_the_controller_says_auto(
    hass,
    controlled,  # noqa: F811
    freezer,
):
    heating, controls, calls = await ready(hass, controlled, freezer, "active")
    set_mode(hass, "away")
    assert controls.passive_reason()
    await hass.async_block_till_done()  # the status is saved
    heating.analytics = None

    entry = heating.entry if hasattr(heating, "entry") else None
    entry = entry or hass.config_entries.async_entries("home_heating_optimisation")[0]
    hass.states.async_set(ENTITY_EVOHOME_CONTROLLER, "unavailable")
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    restored = entry.runtime_data.controls
    assert restored.passive_reason() == "Evohome controller is in away mode"
    assert restored.guard_reason("boiler") == "Evohome controller is in away mode"

    set_mode(hass, "auto")
    assert restored.passive_reason()  # waits out the resume delay
    freezer.tick(RESUME_AFTER)
    assert restored.passive_reason() is None
    await hass.async_block_till_done()
    assert restored.settings.get("system_mode")["passive"] is False
    entry.runtime_data.analytics = None


async def test_the_boiler_starts_afresh_and_writes_again_after_a_stand_down(
    hass,
    controlled,  # noqa: F811
    freezer,
):
    heating, controls, calls = await ready(hass, controlled, freezer, "shadow")
    await controls.set_mode("boiler", "auto")
    boiler = controls.boiler
    set_mode(hass, "auto")
    hass.states.async_set("sensor.study_demand", 60)
    await refresh(hass, controls)
    before = boiler._auto_control

    set_mode(hass, "heat_off")
    await refresh(hass, controls)
    assert boiler._auto_control is not before  # nothing carries over into the stand-down
    during = boiler._auto_control
    calls.clear()

    set_mode(hass, "auto")
    await refresh(hass, controls)  # the resume delay runs from when it is first seen
    assert boiler.data.passive_reason
    freezer.tick(RESUME_AFTER)
    hass.states.async_set("sensor.outdoor", -2, {"unit_of_measurement": "°C"})
    await refresh(hass, controls)
    assert boiler.data.passive_reason is None
    assert boiler._auto_control is not during  # nor out of it
    assert [c for c in calls if c[0] == "number" and c[1]["entity_id"] == "number.flow_setpoint"]
    heating.analytics = None


async def test_hot_water_cutoff_may_hand_back_while_stood_down(
    hass,
    controlled,  # noqa: F811
    freezer,
):
    heating, controls, calls = await ready(hass, controlled, freezer, "shadow")
    set_mode(hass, "away")
    assert controls.dhw_guard_reason("water_heater.hw")
    assert controls.dhw_guard_reason("water_heater.hw", release=True) is None
    heating.analytics = None
