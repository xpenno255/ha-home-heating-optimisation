"""DHW target schedule: one weekly higher target, restored, never re-raised."""

from copy import deepcopy
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util
from homeassistant.util.file import WriteError

from custom_components.home_heating_optimisation.const import DOMAIN, effective_config
from custom_components.home_heating_optimisation.control.migration import handover
from custom_components.home_heating_optimisation.dhw.policy import (
    Evidence,
    dhw_config,
    next_window,
    session_due,
    validation_error,
)
from custom_components.home_heating_optimisation.source_identity import update_source_references
from tests.control.test_runtime import controlled as controlled  # noqa: F401 - fixture
from tests.control.test_runtime import start
from tests.test_integration import setup

WH = "water_heater.stored_hw"
SENSOR = f"sensor.{DOMAIN}_dhw_schedule"
LONDON = ZoneInfo("Europe/London")
# Monday 28 September 2026, 03:00 local (BST).
SUNDAY_NIGHT = datetime(2026, 9, 28, 2, 0, tzinfo=dt_util.UTC)


def with_dhw(config, **extra):
    config = deepcopy(config)
    config["dhw_schedule"] = {
        "enabled": True,
        "water_heater_entity": WH,
        "demand_entity": "sensor.hw",
        "cylinder_temp_entity": "sensor.cylinder",
        "weekdays": ["mon"],
        "revision": "r1",
        **extra,
    }
    return config


def heater(hass, setpoint=50.0, overrun=2, differential=7.5, active=True, mode="follow_schedule"):
    hass.states.async_set(
        WH,
        "auto",
        {
            "temperature": setpoint,
            "current_temperature": 49.5,
            "params": {
                "config": {"setpoint": setpoint, "overrun": overrun, "differential": differential}
            },
            "mode": {"mode": mode, "active": active, "until": None},
        },
    )


async def begin(hass, controlled, freezer, reply=True, **extra):  # noqa: F811
    await hass.config.async_set_time_zone("Europe/London")
    freezer.move_to(SUNDAY_NIGHT)
    heater(hass)
    entry, controls, calls = await start(hass, with_dhw(controlled, **extra))
    writes = []

    async def set_params(call):
        writes.append(dict(call.data))
        if reply:
            heater(hass, call.data["setpoint"], call.data["overrun"], call.data["differential"])

    hass.services.async_register("ramses_cc", "set_dhw_params", set_params)
    await handover(controls)
    schedule = entry.runtime_data.dhw
    schedule._mono = lambda: dt_util.utcnow().timestamp()
    return entry, schedule, writes


async def at(hass, freezer, schedule, when=None, **delta):
    freezer.move_to(when) if when else freezer.tick(timedelta(**delta))
    await hass.async_block_till_done()
    await schedule.step()
    await hass.async_block_till_done()


def monday(hour, minute=0):
    return datetime(2026, 9, 28, hour, minute, tzinfo=LONDON)


async def test_disabled_by_default_makes_no_writes(hass, controlled, sources, freezer):  # noqa: F811
    heater(hass)
    entry, controls, _ = await start(hass, controlled)
    writes = []
    hass.services.async_register("ramses_cc", "set_dhw_params", lambda c: writes.append(c))
    await handover(controls)
    schedule = entry.runtime_data.dhw
    await schedule.step()
    assert schedule.status == "disabled" and writes == []
    assert hass.states.get(SENSOR).state == "disabled"
    assert controls.report()["dhw_schedule"]["status"] == "disabled"


async def test_completed_session_raises_once_and_restores_preserving_params(
    hass,
    controlled,  # noqa: F811
    sources,
    freezer,
):
    _, schedule, writes = await begin(hass, controlled, freezer)
    await schedule.step()
    assert writes == [] and schedule.status == "armed"  # baseline already normal
    await at(hass, freezer, schedule, monday(3, 59))
    assert writes == []
    await at(hass, freezer, schedule, monday(4))
    assert writes == [{"entity_id": WH, "setpoint": 60.0, "overrun": 2, "differential": 7.5}]
    assert schedule.status == "elevated"
    assert hass.states.get(SENSOR).attributes["transaction"]["day"] == "2026-09-28"

    # Demand off at the start is not completion.
    await at(hass, freezer, schedule, minutes=15)
    assert len(writes) == 1
    hass.states.async_set("sensor.hw", 100)
    await at(hass, freezer, schedule, minutes=20)
    hass.states.async_set("sensor.cylinder", 60.5, {"unit_of_measurement": "°C"})
    hass.states.async_set("sensor.hw", 0)
    await at(hass, freezer, schedule, minutes=5)
    # A thermostat cycle (demand back on) resets the off dwell.
    hass.states.async_set("sensor.hw", 100)
    await at(hass, freezer, schedule, minutes=1)
    hass.states.async_set("sensor.hw", 0)
    await at(hass, freezer, schedule, minutes=9)
    assert len(writes) == 1
    await at(hass, freezer, schedule, minutes=1)
    assert writes[-1] == {"entity_id": WH, "setpoint": 50.0, "overrun": 2, "differential": 7.5}
    assert schedule.status == "restoring"
    await at(hass, freezer, schedule, seconds=90)
    assert schedule.status == "armed"
    assert schedule.store.data["last"]["outcome"] == "complete"
    await at(hass, freezer, schedule, monday(5, 30))
    assert len(writes) == 2  # never a second session on the same date


async def test_deadline_restores_and_records_no_charge(hass, controlled, sources, freezer):  # noqa: F811
    _, schedule, writes = await begin(hass, controlled, freezer)
    await at(hass, freezer, schedule, monday(4))
    await at(hass, freezer, schedule, monday(5, 59))
    assert len(writes) == 1
    await at(hass, freezer, schedule, monday(6))
    assert writes[-1]["setpoint"] == 50.0
    await at(hass, freezer, schedule, minutes=2)
    assert schedule.store.data["last"]["outcome"] == "no_charge"


async def test_deadline_distinguishes_target_not_reached(hass, controlled, sources, freezer):  # noqa: F811
    _, schedule, writes = await begin(hass, controlled, freezer)
    await at(hass, freezer, schedule, monday(4))
    hass.states.async_set("sensor.hw", 100)
    await at(hass, freezer, schedule, monday(6))
    await at(hass, freezer, schedule, minutes=2)
    assert schedule.store.data["last"]["outcome"] == "target_not_reached"


async def test_schedule_off_after_charging_ends_as_incomplete_once_settled(
    hass,
    controlled,  # noqa: F811
    sources,
    freezer,
):
    _, schedule, writes = await begin(hass, controlled, freezer)
    await at(hass, freezer, schedule, monday(4))
    hass.states.async_set("sensor.hw", 100)
    await at(hass, freezer, schedule, minutes=30)
    hass.states.async_set("sensor.hw", 0)
    heater(hass, 60.0, active=False)
    await at(hass, freezer, schedule, minutes=1)
    assert len(writes) == 1
    await at(hass, freezer, schedule, minutes=10)
    assert writes[-1]["setpoint"] == 50.0
    await at(hass, freezer, schedule, minutes=2)
    assert schedule.store.data["last"]["outcome"] == "incomplete"


async def test_charge_while_mode_reads_inactive_keeps_the_higher_target(
    hass,
    controlled,  # noqa: F811
    sources,
    freezer,
):
    # Live 10 Oct: the charge began while RAMSES still showed the previous day's
    # inactive mode, and the session was restored to 50 °C in the same second.
    _, schedule, writes = await begin(hass, controlled, freezer)
    await at(hass, freezer, schedule, monday(4))
    heater(hass, 60.0, active=False)
    await at(hass, freezer, schedule, minutes=30)
    hass.states.async_set("sensor.hw", 100)
    await at(hass, freezer, schedule, minutes=20)
    assert len(writes) == 1 and schedule.status == "elevated"
    hass.states.async_set("sensor.cylinder", 60.5, {"unit_of_measurement": "°C"})
    hass.states.async_set("sensor.hw", 0)
    await at(hass, freezer, schedule, minutes=11)
    assert writes[-1]["setpoint"] == 50.0
    await at(hass, freezer, schedule, minutes=2)
    assert schedule.store.data["last"]["outcome"] == "complete"


async def test_external_change_pauses_without_overwriting(hass, controlled, sources, freezer):  # noqa: F811
    _, schedule, writes = await begin(hass, controlled, freezer)
    await at(hass, freezer, schedule, monday(4))
    await at(hass, freezer, schedule, minutes=5)
    heater(hass, 55.0)  # someone else set a different target
    await at(hass, freezer, schedule, minutes=1)
    assert len(writes) == 1
    assert schedule.status == "paused"
    assert schedule.store.data["last"]["outcome"] == "external_change"
    await at(hass, freezer, schedule, monday(6, 30))
    assert len(writes) == 1


async def test_unexpected_target_at_opening_pauses(hass, controlled, sources, freezer):  # noqa: F811
    _, schedule, writes = await begin(hass, controlled, freezer)
    heater(hass, 52.0)
    await at(hass, freezer, schedule, monday(4))
    assert writes == [] and schedule.status == "paused"


async def test_a_pause_skips_one_session_only(hass, controlled, sources, freezer):  # noqa: F811
    _, schedule, writes = await begin(hass, controlled, freezer)
    heater(hass, 52.0)
    await at(hass, freezer, schedule, monday(4))
    assert writes == [] and schedule.status == "paused"
    assert schedule.report()["paused_day"] == "2026-09-28"
    # Still paused for the rest of that day, even with the target put back.
    heater(hass, 50.0)
    await at(hass, freezer, schedule, monday(5))
    assert writes == [] and schedule.status == "paused"
    await at(hass, freezer, schedule, monday(12) + timedelta(days=1))
    assert schedule.status == "armed" and schedule.store.data["paused"] is None
    # Next week's session runs.
    await at(hass, freezer, schedule, monday(4) + timedelta(days=7))
    assert len(writes) == 1 and writes[0]["setpoint"] == 60.0
    assert schedule.status == "elevated"


async def test_a_target_still_changed_next_week_is_skipped_again(
    hass, controlled, sources, freezer
):  # noqa: F811
    _, schedule, writes = await begin(hass, controlled, freezer)
    heater(hass, 52.0)
    await at(hass, freezer, schedule, monday(4))
    await at(hass, freezer, schedule, monday(4) + timedelta(days=7))
    assert writes == [] and schedule.status == "paused"
    assert schedule.report()["paused_day"] == "2026-10-05"


async def test_save_failure_means_no_write(hass, controlled, sources, freezer):  # noqa: F811
    _, schedule, writes = await begin(hass, controlled, freezer)
    with patch.object(schedule.store.backend, "async_save", side_effect=OSError("disk")):
        await at(hass, freezer, schedule, monday(4))
    assert writes == []
    assert schedule.store.data["consumed"] == "2026-09-28"
    await at(hass, freezer, schedule, minutes=5)
    assert writes == []


async def test_start_mid_window_skips_the_session(hass, controlled, sources, freezer):  # noqa: F811
    await hass.config.async_set_time_zone("Europe/London")
    freezer.move_to(monday(4, 30))
    heater(hass)
    entry, controls, _ = await start(hass, with_dhw(controlled))
    writes = []
    hass.services.async_register("ramses_cc", "set_dhw_params", lambda c: writes.append(c))
    await handover(controls)
    await entry.runtime_data.dhw.step()
    assert writes == []


async def test_unload_restores_and_restart_never_reraises(hass, controlled, sources, freezer):  # noqa: F811
    entry, schedule, writes = await begin(hass, controlled, freezer)
    await at(hass, freezer, schedule, monday(4))
    await at(hass, freezer, schedule, minutes=10)
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    # Restored before control shut down, with parameters preserved.
    assert writes[-1] == {"entity_id": WH, "setpoint": 50.0, "overrun": 2, "differential": 7.5}
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    schedule = entry.runtime_data.dhw
    schedule._mono = lambda: dt_util.utcnow().timestamp()
    assert schedule.status == "restoring"
    await at(hass, freezer, schedule, minutes=3)
    assert schedule.status == "armed"
    assert schedule.store.data["last"]["outcome"] == "interrupted"
    await at(hass, freezer, schedule, monday(5))
    assert len(writes) == 2


async def test_restart_with_elevation_restores_even_when_disabled(
    hass,
    controlled,  # noqa: F811
    sources,
    freezer,
):
    entry, schedule, writes = await begin(hass, controlled, freezer, reply=False)
    await at(hass, freezer, schedule, monday(4))
    heater(hass, 60.0)  # the controller's reply arrives later
    # Simulate a crash: no unload restore, just a reload with the feature removed.
    schedule.stop = lambda: _noop()
    config = deepcopy(effective_config(entry))
    config.pop("dhw_schedule")
    hass.config_entries.async_update_entry(entry, data=config)
    await hass.async_block_till_done()
    schedule = entry.runtime_data.dhw
    schedule._mono = lambda: dt_util.utcnow().timestamp()
    assert schedule.status == "restoring"
    await at(hass, freezer, schedule, minutes=2)
    assert writes[-1]["setpoint"] == 50.0 and writes[-1]["entity_id"] == WH
    assert len([w for w in writes if w["setpoint"] == 60.0]) == 1


async def _noop():
    return None


async def test_unconfirmed_restore_raises_repair_and_clears(hass, controlled, sources, freezer):  # noqa: F811
    _, schedule, writes = await begin(hass, controlled, freezer, reply=False)
    await at(hass, freezer, schedule, monday(4))
    heater(hass, 60.0)  # the raise is observed; later restores never are
    await at(hass, freezer, schedule, monday(6))
    for _ in range(4):
        await at(hass, freezer, schedule, minutes=6)
    assert 2 <= len([w for w in writes if w["setpoint"] == 50.0]) <= 4
    issue = ir.async_get(hass).async_get_issue(DOMAIN, "dhw_schedule_restore")
    assert issue is not None and schedule.status == "recovery_pending"
    heater(hass, 50.0)
    await at(hass, freezer, schedule, minutes=2)
    assert ir.async_get(hass).async_get_issue(DOMAIN, "dhw_schedule_restore") is None
    assert schedule.status == "armed"


async def test_conflicting_automation_blocks_raise(hass, controlled, sources, freezer):  # noqa: F811
    registered = er.async_get(hass).async_get_or_create(
        "water_heater", "ramses_cc", "hw", suggested_object_id="stored_hw"
    )
    assert registered.entity_id == WH
    entry, schedule, writes = await begin(hass, controlled, freezer)
    automation = SimpleNamespace(
        is_on=True,
        entity_id="automation.boiler_temperature",
        raw_config={
            "actions": [
                {
                    "device_id": "d1",
                    "domain": "water_heater",
                    "type": "set_temperature",
                    "entity_id": registered.id,
                }
            ]
        },
    )
    hass.data["automation"] = SimpleNamespace(entities=[automation])
    controls = entry.runtime_data.controls
    assert controls.dhw_automation_conflicts(WH) == ["automation.boiler_temperature"]
    await at(hass, freezer, schedule, monday(4))
    assert writes == []
    assert "automation" in schedule.report()["blocked"]
    for service in ("ramses_cc.set_dhw_params", "ramses_cc.reset_dhw_params"):
        automation.raw_config = {"actions": [{"action": service}]}
        assert controls.dhw_automation_conflicts(WH)
    # On/off, mode and boost writers (e.g. a voice boost) leave the target alone.
    for action in (
        {"action": "light.turn_on", "target": {"entity_id": WH}},
        {"action": "water_heater.set_operation_mode", "target": {"entity_id": WH}},
        {"action": "water_heater.turn_on", "target": {"entity_id": WH}},
        {"action": "ramses_cc.set_dhw_mode", "data": {"mode": "permanent_override"}},
        {"action": "ramses_cc.set_dhw_boost", "target": {"entity_id": WH}},
        {"action": "ramses_cc.reset_dhw_mode"},
        {"domain": "water_heater", "type": "turn_off", "entity_id": registered.id},
    ):
        automation.raw_config = {"actions": [action]}
        assert controls.dhw_automation_conflicts(WH) == [], action
    # Room and boiler guards are unaffected by DHW-only writers.
    automation.raw_config = {"actions": [{"action": "ramses_cc.set_dhw_params"}]}
    assert controls.automation_conflicts("boiler") == []


async def test_boost_at_window_start_delays_raise(hass, controlled, sources, freezer):  # noqa: F811
    _, schedule, writes = await begin(hass, controlled, freezer)
    heater(hass, mode="temporary_override")
    await at(hass, freezer, schedule, monday(4))
    assert writes == [] and schedule.status == "armed"
    heater(hass)
    await at(hass, freezer, schedule, monday(5))
    assert writes == [{"entity_id": WH, "setpoint": 60.0, "overrun": 2, "differential": 7.5}]
    assert schedule.status == "elevated"


async def test_boiler_uses_scheduled_water_heater_target(hass, controlled, sources, freezer):  # noqa: F811
    entry, schedule, _ = await begin(hass, controlled, freezer)
    boiler = entry.runtime_data.controls.boiler
    assert boiler._config["cylinder_target_entity"] == WH
    await boiler.async_refresh()
    assert boiler.data.cylinder_target == 50.0
    assert boiler.override == "shadow"
    await at(hass, freezer, schedule, monday(4))
    await schedule.step()
    await boiler.async_refresh()
    # Known as soon as the controller shows it, not only once the whole session is over.
    assert schedule.status == "elevated" and not schedule.uncertain
    assert boiler.data.cylinder_target == 60.0 and boiler.data.cylinder_target_known
    heater(hass, 55.0)
    assert schedule.uncertain


async def test_a_target_not_shown_by_the_controller_is_not_known(
    hass, controlled, sources, freezer
):  # noqa: F811
    entry, schedule, _ = await begin(hass, controlled, freezer, reply=False)
    boiler = entry.runtime_data.controls.boiler
    await at(hass, freezer, schedule, monday(4))
    await schedule.step()
    await boiler.async_refresh()
    assert not boiler.data.cylinder_target_known
    assert any("not yet confirmed" in f for f in boiler.data.disabled_features)
    # Nor while it is being put back.
    heater(hass, 60.0)
    await schedule.step()
    assert not schedule.uncertain
    await at(hass, freezer, schedule, monday(6))
    assert schedule.status == "restoring" and schedule.uncertain


def sunday(hour, minute=0):
    return datetime(2026, 9, 27, hour, minute, tzinfo=LONDON)


async def overnight(hass, controlled, freezer, **extra):  # noqa: F811
    """Mondays, from 23:00 on Sunday until 06:00; now Sunday, 22:00."""
    with patch(f"{__name__}.SUNDAY_NIGHT", sunday(22)):
        return await begin(hass, controlled, freezer, window_start="23:00:00", **extra)


async def test_a_window_that_begins_the_evening_before(hass, controlled, sources, freezer):  # noqa: F811
    _, schedule, writes = await overnight(hass, controlled, freezer)
    heater(hass, active=False)
    # An evening charge whose end has not been heard yet is not the session.
    hass.states.async_set("sensor.hw", 100)
    await at(hass, freezer, schedule, sunday(22, 59))
    assert writes == [] and schedule.report()["next_window"].startswith("2026-09-27T23:00")
    await at(hass, freezer, schedule, sunday(23))
    assert [w["setpoint"] for w in writes] == [60.0]
    heater(hass, 60.0, active=False)
    hass.states.async_set("sensor.hw", 0)
    for _ in range(4):
        await at(hass, freezer, schedule, minutes=15)
    assert len(writes) == 1 and schedule.status == "elevated"
    # Evohome's own period, and the target reached.
    await at(hass, freezer, schedule, monday(4))
    heater(hass, 60.0)
    hass.states.async_set("sensor.hw", 100)
    await at(hass, freezer, schedule, minutes=70)
    hass.states.async_set("sensor.cylinder", 61.0, {"unit_of_measurement": "°C"})
    hass.states.async_set("sensor.hw", 0)
    await at(hass, freezer, schedule, minutes=1)
    await at(hass, freezer, schedule, minutes=10)
    assert [w["setpoint"] for w in writes] == [60.0, 50.0]
    await at(hass, freezer, schedule, minutes=2)
    assert schedule.store.data["weekly"] == {
        "day": "2026-09-28",
        "outcome": "complete",
        "skipped": None,
    }
    await at(hass, freezer, schedule, monday(23, 30))  # Tuesday has none
    assert len(writes) == 2


async def test_an_evening_period_still_on_when_the_window_begins(
    hass,
    controlled,  # noqa: F811
    sources,
    freezer,
):
    _, schedule, writes = await overnight(hass, controlled, freezer)
    hass.states.async_set("sensor.hw", 100)  # on by the schedule, and heating
    await at(hass, freezer, schedule, sunday(23))
    await at(hass, freezer, schedule, minutes=10)
    assert not schedule.store.data["transaction"].get("charged")
    hass.states.async_set("sensor.hw", 0)
    heater(hass, 60.0, active=False)
    for _ in range(3):
        await at(hass, freezer, schedule, minutes=15)
    assert len(writes) == 1 and schedule.status == "elevated"
    # The morning's, which Evohome ends before the cylinder is hot.
    await at(hass, freezer, schedule, monday(4))
    heater(hass, 60.0)
    hass.states.async_set("sensor.hw", 100)
    await at(hass, freezer, schedule, minutes=30)
    assert schedule.store.data["transaction"]["charged"]
    hass.states.async_set("sensor.hw", 0)
    heater(hass, 60.0, active=False)
    await at(hass, freezer, schedule, minutes=1)
    await at(hass, freezer, schedule, minutes=10)
    assert [w["setpoint"] for w in writes] == [60.0, 50.0]
    # Hot already in the evening is as good.
    ev = Evidence(early=True)
    ev.observe(0, True, 61.0, True, 60)
    ev.observe(10, False, None, True, 60)
    assert ev.begun and ev.result(700) == "complete"


def test_heat_of_the_evening_is_not_the_morning_charge():
    ev = Evidence(early=True)
    ev.observe(0, True, 48.0, False, 60)  # still heard as on at 23:00
    ev.observe(60, False, 50.0, False, 60)
    ev.observe(18_000, False, 45.0, True, 60)  # 04:00, and the boiler has yet to follow
    assert ev.schedule_on and not ev.begun and ev.result(18_001) is None
    ev.observe(18_010, False, 45.0, False, 60)
    assert ev.result(20_000) is None
    ev.observe(20_000, True, 45.0, True, 60)
    assert ev.begun
    # Heating already when the period is seen to come on: that is its charge.
    ev = Evidence(early=True)
    ev.observe(0, False, 48.0, False, 60)
    ev.observe(18_000, True, 20.0, False, 60)
    assert not ev.begun
    ev.observe(18_600, True, 25.0, True, 60)
    assert ev.begun


async def test_that_a_charge_began_is_saved_in_every_session(hass, controlled, sources, freezer):  # noqa: F811
    _, schedule, _ = await overnight(hass, controlled, freezer)
    schedule._charge_saved = "last week's"
    await at(hass, freezer, schedule, sunday(23))
    heater(hass, 60.0, active=False)
    await at(hass, freezer, schedule, monday(4))
    heater(hass, 60.0)
    hass.states.async_set("sensor.hw", 100)
    await hass.async_block_till_done()
    schedule._observe()
    await at(hass, freezer, schedule, minutes=1)
    stored = await schedule.store.backend.async_load()
    assert stored["state"]["transaction"]["charged"] is True


@pytest.mark.parametrize("charged", [False, True])
async def test_a_restart_in_the_night_before_the_hot_water(
    hass,
    controlled,  # noqa: F811
    sources,
    freezer,
    charged,
):
    entry, schedule, writes = await overnight(hass, controlled, freezer)
    await at(hass, freezer, schedule, sunday(23))
    # An evening charge not heard to have ended is no reason to lose the session.
    heater(hass, 60.0, active=False)
    hass.states.async_set("sensor.hw", 100)
    await at(hass, freezer, schedule, minutes=30)
    if charged:
        heater(hass, 60.0)
        await at(hass, freezer, schedule, minutes=30)
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert [w["setpoint"] for w in writes] == [60.0, 50.0]
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    schedule = entry.runtime_data.dhw
    schedule._mono = lambda: dt_util.utcnow().timestamp()
    for _ in range(3):
        await at(hass, freezer, schedule, minutes=3)
    if charged:
        assert len(writes) == 2 and schedule.store.data["weekly"]["outcome"] == "interrupted"
    else:
        assert [w["setpoint"] for w in writes] == [60.0, 50.0, 60.0]
        assert schedule.status == "elevated" and schedule.store.data["weekly_problem"] is None


def test_the_length_of_a_window_over_midnight():
    cfg = dhw_config(with_dhw({}, window_start="23:00:00", window_end="07:00:00"))
    assert validation_error(cfg) is None
    assert validation_error({**cfg, "window_start": "07:00:00"}) == "dhw_invalid_window"
    assert validation_error({**cfg, "window_start": "18:59:00"}) == "dhw_invalid_window"
    armed = sunday(12)
    assert session_due(sunday(22, 59), cfg, LONDON, armed, None) is None
    for now in (sunday(23), monday(0, 30), monday(6)):
        assert session_due(now, cfg, LONDON, armed, None)[0].isoformat() == "2026-09-28"
        assert session_due(now, cfg, LONDON, armed, "2026-09-28") is None
    assert session_due(monday(6, 30), cfg, LONDON, armed, None) is None
    assert next_window(monday(0), cfg, LONDON) == sunday(23) + timedelta(days=7)


async def test_options_flow_validates_and_rearms(hass, config, sources):
    heater(hass)
    entry = await setup(hass, config)

    async def submit(values):
        flow = await hass.config_entries.options.async_init(entry.entry_id)
        assert "dhw_schedule" in flow["menu_options"]
        flow = await hass.config_entries.options.async_configure(
            flow["flow_id"], {"next_step_id": "dhw_schedule"}
        )
        return await hass.config_entries.options.async_configure(flow["flow_id"], values)

    base = {
        "enabled": True,
        "water_heater_entity": WH,
        "demand_entity": "sensor.hw",
        "cylinder_temp_entity": "sensor.cylinder",
        "normal_target": 50,
        "high_target": 60,
        "weekdays": ["mon"],
        "window_start": "04:00:00",
        "window_end": "06:00:00",
    }
    assert (await submit({**base, "high_target": 50}))["errors"] == {"base": "dhw_invalid_targets"}
    assert (await submit({**base, "window_end": "03:00:00"}))["errors"] == {
        "base": "dhw_invalid_window"
    }
    hass.states.async_set("water_heater.other", "on", {})
    assert (await submit({**base, "water_heater_entity": "water_heater.other"}))["errors"] == {
        "base": "dhw_params_unavailable"
    }
    assert (await submit(base))["type"] == "create_entry"
    await hass.async_block_till_done()
    stored = effective_config(entry)
    first = stored["dhw_schedule"]["revision"]
    assert first and stored["rooms"] == config["rooms"]
    # An unrelated change keeps the revision; a new normal target re-arms.
    assert (await submit({**base, "weekdays": ["mon", "thu"]}))["type"] == "create_entry"
    await hass.async_block_till_done()
    assert effective_config(entry)["dhw_schedule"]["revision"] == first
    assert effective_config(entry)["dhw_schedule"]["weekdays"] == ["mon", "thu"]
    assert (await submit({**base, "normal_target": 48}))["type"] == "create_entry"
    await hass.async_block_till_done()
    assert effective_config(entry)["dhw_schedule"]["revision"] != first
    # Disabled with no weekdays and no entities is accepted.
    assert (await submit({"enabled": False, "normal_target": 50, "high_target": 60}))[
        "type"
    ] == "create_entry"
    # Wait for the final options reload before tearing down its interval listeners.
    await hass.async_block_till_done()
    assert await hass.config_entries.async_unload(entry.entry_id)


def test_policy_window_consumption_and_dst():
    cfg = dhw_config({"dhw_schedule": {"enabled": True, "weekdays": ["sun"]}})
    armed = datetime(2026, 10, 24, 12, tzinfo=dt_util.UTC)
    # 25 October 2026: clocks go back at 02:00 BST; 04:00 is GMT.
    opening = datetime(2026, 10, 25, 4, 0, tzinfo=LONDON)
    due = session_due(opening, cfg, LONDON, armed, None)
    assert due is not None and due[0].isoformat() == "2026-10-25"
    assert session_due(opening, cfg, LONDON, armed, "2026-10-25") is None
    assert (
        session_due(opening + timedelta(minutes=30), cfg, LONDON, opening + timedelta(1), None)
        is None
    )
    assert next_window(armed, cfg, LONDON) == opening
    assert next_window(armed, dhw_config({}), LONDON) is None
    assert validation_error({**cfg, "normal_target": 50.2}) == "dhw_invalid_targets"
    assert validation_error({**cfg, "water_heater_entity": None}) == "dhw_missing_entity"


def test_evidence_needs_charge_target_and_continuous_off():
    ev = Evidence()
    ev.observe(0, False, None, True, 60)
    assert ev.result(10_000) is None and ev.deadline_outcome() == "no_charge"
    ev.observe(10, True, 61, True, 60)
    ev.observe(20, False, None, True, 60)
    ev.observe(300, None, None, True, 60)  # stale demand resets the dwell
    ev.observe(310, False, None, True, 60)
    assert ev.result(900) is None
    assert ev.result(910) == "complete"


def test_evidence_ignores_inactive_mode_during_a_charge():
    ev = Evidence()
    ev.observe(0, True, None, False, 60)
    assert ev.charged and ev.result(10) is None
    # Neither a stale nor a briefly off demand makes that mode believable ...
    ev.observe(20, None, None, False, 60)
    assert ev.result(700) is None
    ev.observe(720, False, None, False, 60)
    assert ev.result(730) is None
    # ... only demand that stays off does.
    assert ev.result(1320) == "incomplete"


def test_rename_updates_dhw_section():
    config = with_dhw({"rooms": []})
    updated = update_source_references(config, WH, "water_heater.cylinder")
    assert updated["dhw_schedule"]["water_heater_entity"] == "water_heater.cylinder"
    assert config["dhw_schedule"]["water_heater_entity"] == WH


@pytest.fixture(autouse=True)
def _no_real_ramses():
    yield


# -- visitor mode ------------------------------------------------------------

VISITOR_SWITCH = f"switch.{DOMAIN}_visitor_mode"
VISITOR_UNTIL = f"datetime.{DOMAIN}_visitor_mode_until"
RAISED = {"entity_id": WH, "setpoint": 60.0, "overrun": 2, "differential": 7.5}
NORMAL = {**RAISED, "setpoint": 50.0}


async def visitor(hass, schedule, on=True):
    await hass.services.async_call(
        "switch", "turn_on" if on else "turn_off", {"entity_id": VISITOR_SWITCH}, blocking=True
    )
    await hass.async_block_till_done()


async def test_visitor_on_raises_once_and_off_restores(hass, controlled, sources, freezer):  # noqa: F811
    _, schedule, writes = await begin(hass, controlled, freezer)
    await at(hass, freezer, schedule, seconds=1)
    assert writes == []
    await visitor(hass, schedule)
    await at(hass, freezer, schedule, seconds=1)
    assert writes == [RAISED]
    assert schedule.status == "visitor" and hass.states.get(SENSOR).state == "visitor"
    assert hass.states.get(VISITOR_SWITCH).state == "on"
    await at(hass, freezer, schedule, minutes=10)
    assert writes == [RAISED]
    await visitor(hass, schedule, on=False)
    await at(hass, freezer, schedule, seconds=1)
    assert writes[-1] == NORMAL
    await at(hass, freezer, schedule, seconds=90)
    assert schedule.store.data["transaction"] is None
    assert schedule.store.data["last"]["kind"] == "visitor"
    assert schedule.status == "armed" and len(writes) == 2


async def test_visitor_adopts_existing_high_target(hass, controlled, sources, freezer):  # noqa: F811
    _, schedule, writes = await begin(hass, controlled, freezer)
    heater(hass, 60.0)
    await visitor(hass, schedule)
    await at(hass, freezer, schedule, seconds=1)
    assert writes == [] and schedule.status == "visitor"
    await visitor(hass, schedule, on=False)
    await at(hass, freezer, schedule, seconds=1)
    assert writes == [NORMAL]


async def test_visitor_until_restores_and_clears(hass, controlled, sources, freezer):  # noqa: F811
    _, schedule, writes = await begin(hass, controlled, freezer)
    until = dt_util.utcnow() + timedelta(minutes=30)
    await hass.services.async_call(
        "datetime", "set_value", {"entity_id": VISITOR_UNTIL, "datetime": until}, blocking=True
    )
    assert schedule.store.data["visitor"]["on"] is False
    await visitor(hass, schedule)
    await at(hass, freezer, schedule, seconds=1)
    assert writes == [RAISED]
    await at(hass, freezer, schedule, minutes=30)
    assert writes[-1] == NORMAL
    assert schedule.store.data["visitor"] == {"on": False, "until": None}
    await at(hass, freezer, schedule, seconds=90)
    assert schedule.store.data["transaction"] is None
    assert hass.states.get(VISITOR_UNTIL).state == "unknown"


async def test_visitor_on_drops_an_end_time_already_past(hass, controlled, sources, freezer):  # noqa: F811
    _, schedule, writes = await begin(hass, controlled, freezer)
    until = dt_util.utcnow() + timedelta(minutes=5)
    await hass.services.async_call(
        "datetime", "set_value", {"entity_id": VISITOR_UNTIL, "datetime": until}, blocking=True
    )
    await at(hass, freezer, schedule, minutes=10)
    await visitor(hass, schedule)
    await at(hass, freezer, schedule, seconds=1)
    assert schedule.store.data["visitor"] == {"on": True, "until": None}
    assert writes == [RAISED] and schedule.status == "visitor"


async def test_visitor_during_window_blocks_weekly_session(hass, controlled, sources, freezer):  # noqa: F811
    _, schedule, writes = await begin(hass, controlled, freezer)
    await visitor(hass, schedule)
    await at(hass, freezer, schedule, monday(4, 30))
    await at(hass, freezer, schedule, monday(5))
    assert writes == [RAISED]
    assert schedule.store.data["consumed"] is None


async def test_visitor_converts_raised_weekly_session(hass, controlled, sources, freezer):  # noqa: F811
    _, schedule, writes = await begin(hass, controlled, freezer)
    await at(hass, freezer, schedule, monday(4))
    assert schedule.status == "elevated"
    await visitor(hass, schedule)
    await at(hass, freezer, schedule, minutes=1)
    assert schedule.status == "visitor"
    assert schedule.store.data["transaction"]["kind"] == "visitor"
    await at(hass, freezer, schedule, monday(6, 30))
    assert writes == [RAISED]


async def test_visitor_survives_restart_and_unload(hass, controlled, sources, freezer):  # noqa: F811
    entry, schedule, writes = await begin(hass, controlled, freezer)
    await visitor(hass, schedule)
    await at(hass, freezer, schedule, seconds=1)
    assert writes == [RAISED]
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert writes == [RAISED]
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    schedule = entry.runtime_data.dhw
    schedule._mono = lambda: dt_util.utcnow().timestamp()
    await at(hass, freezer, schedule, minutes=3)
    assert schedule.status == "visitor" and writes == [RAISED]


async def test_visitor_external_change_ends_without_pausing(hass, controlled, sources, freezer):  # noqa: F811
    _, schedule, writes = await begin(hass, controlled, freezer)
    await visitor(hass, schedule)
    await at(hass, freezer, schedule, seconds=1)
    heater(hass, 55.0)
    await at(hass, freezer, schedule, minutes=3)
    assert writes == [RAISED]
    assert schedule.store.data["visitor"]["on"] is False
    assert schedule.store.data["transaction"] is None
    assert schedule.store.data["paused"] is None


async def test_boost_does_not_block_visitor_raise(hass, controlled, sources, freezer):  # noqa: F811
    _, schedule, writes = await begin(hass, controlled, freezer)
    heater(hass, mode="temporary_override")
    await visitor(hass, schedule)
    await at(hass, freezer, schedule, seconds=1)
    assert writes == [RAISED]


async def test_visitor_switch_needs_usable_schedule(hass, controlled, sources, freezer):  # noqa: F811
    from homeassistant.exceptions import HomeAssistantError

    from custom_components.home_heating_optimisation.dhw.visitor import (
        VisitorModeSwitch,
        VisitorUntilDateTime,
    )

    _, schedule, writes = await begin(hass, controlled, freezer, enabled=False)
    switch = VisitorModeSwitch(schedule)
    assert switch.available is False
    with pytest.raises(HomeAssistantError):
        await switch.async_turn_on()
    with pytest.raises(HomeAssistantError):
        await VisitorUntilDateTime(schedule).async_set_value(dt_util.utcnow() - timedelta(hours=1))
    assert schedule.store.data["visitor"] == {"on": False, "until": None}


async def test_store_without_visitor_key_loads(hass, controlled, sources, freezer):  # noqa: F811
    from custom_components.home_heating_optimisation.dhw.store import DhwStore

    store = DhwStore(hass, "x")
    state = {"consumed": None, "transaction": None}
    for bad in (None, "x", {"on": "yes", "until": None}, {"on": True, "until": "junk"}):
        stored = {"schema": 1, "state": {**state, "visitor": bad} if bad else state}

        async def load(stored=stored):
            return stored

        store.backend.async_load = load
        await store.load()
        assert store.ready and store.data["visitor"] == {"on": False, "until": None}


# -- the weekly session never fails unnoticed ---------------------------------------

WEEKLY = "dhw_weekly_incomplete"


def weekly_issue(hass):
    return ir.async_get(hass).async_get_issue(DOMAIN, WEEKLY)


async def restart(hass, entry, freezer, down_until):
    """HA stops without unloading (as at a crash or shutdown) and starts again later."""
    entry.runtime_data.dhw.stop = lambda: _noop()
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    freezer.move_to(down_until)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    schedule = entry.runtime_data.dhw
    schedule._mono = lambda: dt_util.utcnow().timestamp()
    return schedule


async def complete(hass, freezer, schedule):
    """Charge to the higher target, settle and restore."""
    await at(hass, freezer, schedule, minutes=2)
    hass.states.async_set("sensor.hw", 100)
    await at(hass, freezer, schedule, minutes=20)
    hass.states.async_set("sensor.cylinder", 60.5, {"unit_of_measurement": "°C"})
    hass.states.async_set("sensor.hw", 0)
    await at(hass, freezer, schedule, seconds=1)
    await at(hass, freezer, schedule, minutes=10)
    await at(hass, freezer, schedule, minutes=2)


async def test_a_start_missed_by_a_restart_opens_late_once(hass, controlled, sources, freezer):  # noqa: F811
    entry, schedule, writes = await begin(hass, controlled, freezer)
    await at(hass, freezer, schedule, monday(3, 59))
    schedule = await restart(hass, entry, freezer, monday(4, 20))
    await at(hass, freezer, schedule, seconds=30)
    assert writes == [RAISED] and schedule.status == "elevated"
    await complete(hass, freezer, schedule)
    assert schedule.store.data["weekly"] == {
        "day": "2026-09-28",
        "outcome": "complete",
        "skipped": None,
    }
    await at(hass, freezer, schedule, monday(5, 10))
    assert writes == [RAISED, NORMAL] and weekly_issue(hass) is None


async def test_too_little_window_left_is_missed_with_a_repair_until_the_next_complete_one(
    hass, controlled, sources, freezer
):  # noqa: F811
    entry, schedule, writes = await begin(hass, controlled, freezer)
    await at(hass, freezer, schedule, monday(3, 59))
    schedule = await restart(hass, entry, freezer, monday(5, 30))
    await at(hass, freezer, schedule, seconds=30)
    assert writes == [] and schedule.status == "armed"
    assert schedule.report()["weekly"]["outcome"] == "missed"
    assert weekly_issue(hass) is not None
    # Still there after a restart; gone with the next complete session.
    schedule = await restart(hass, entry, freezer, monday(12))
    await at(hass, freezer, schedule, seconds=30)
    assert weekly_issue(hass) is not None
    await at(hass, freezer, schedule, monday(4) + timedelta(days=7))
    assert writes == [RAISED] and weekly_issue(hass) is not None
    await complete(hass, freezer, schedule)
    assert weekly_issue(hass) is None and schedule.report()["weekly_problem"] is None


async def test_changing_the_window_midway_does_not_raise_at_once(
    hass, controlled, sources, freezer
):  # noqa: F811
    entry, schedule, writes = await begin(
        hass, controlled, freezer, window_start="01:00:00", window_end="02:00:00"
    )
    await at(hass, freezer, schedule, monday(4, 30))
    config = deepcopy(effective_config(entry))
    config["dhw_schedule"].update(window_start="04:00:00", window_end="06:00:00")
    hass.config_entries.async_update_entry(entry, data=config)
    await hass.async_block_till_done()
    schedule = entry.runtime_data.dhw
    await at(hass, freezer, schedule, minutes=1)
    await at(hass, freezer, schedule, monday(6, 30))
    assert writes == [] and weekly_issue(hass) is None


async def test_a_raise_never_seen_is_sent_again_a_few_times(hass, controlled, sources, freezer):  # noqa: F811
    _, schedule, writes = await begin(hass, controlled, freezer, reply=False)
    for minute in range(0, 119, 2):
        await at(hass, freezer, schedule, monday(4) + timedelta(minutes=minute))
    assert writes == [RAISED] * 3
    # HA never saw the raise, but the controller may have taken it: restored all the same.
    await at(hass, freezer, schedule, monday(6))
    assert writes == [RAISED] * 3 + [NORMAL]
    await at(hass, freezer, schedule, minutes=2)
    assert schedule.store.data["transaction"] is None
    assert schedule.store.data["last"]["outcome"] == "no_charge"
    assert weekly_issue(hass) is not None


async def test_a_resent_raise_that_arrives_carries_on(hass, controlled, sources, freezer):  # noqa: F811
    _, schedule, writes = await begin(hass, controlled, freezer, reply=False)
    await at(hass, freezer, schedule, monday(4))
    await at(hass, freezer, schedule, minutes=6)
    assert writes == [RAISED] * 2
    heater(hass, 60.0)
    for _ in range(5):
        await at(hass, freezer, schedule, minutes=6)
    # Seen once: a later return to the old value is someone else's doing, never overridden.
    heater(hass, 50.0)
    for _ in range(3):
        await at(hass, freezer, schedule, minutes=6)
    assert writes == [RAISED] * 2
    await at(hass, freezer, schedule, monday(6))
    await at(hass, freezer, schedule, minutes=2)
    assert writes == [RAISED] * 2
    assert schedule.report()["weekly"]["skipped"] == "target changed by someone else"
    assert weekly_issue(hass) is None


@pytest.mark.parametrize(
    ("cause", "reason"),
    [
        ("away", "away"),
        ("boost", "hot water override"),
        ("target", "target changed by someone else"),
        ("visitor", "visitor mode"),
    ],
)
async def test_a_deliberate_skip_is_only_noted(hass, controlled, sources, freezer, cause, reason):  # noqa: F811
    _, schedule, writes = await begin(hass, controlled, freezer)
    await at(hass, freezer, schedule, monday(3, 50))
    if cause == "away":
        hass.states.async_set("climate.controller", "heat", {"system_mode": "away"})
    elif cause == "boost":
        heater(hass, mode="temporary_override")
    elif cause == "target":
        heater(hass, 55.0)
    else:
        await visitor(hass, schedule)
    await at(hass, freezer, schedule, monday(4))
    await at(hass, freezer, schedule, monday(5, 10))
    await at(hass, freezer, schedule, monday(6, 10))
    assert writes == ([RAISED] if cause == "visitor" else [])
    assert reason in schedule.report()["weekly"]["skipped"]
    assert weekly_issue(hass) is None


async def test_a_blocked_session_is_a_fault(hass, controlled, sources, freezer):  # noqa: F811
    _, schedule, writes = await begin(hass, controlled, freezer)
    await at(hass, freezer, schedule, monday(3, 59))
    hass.states.async_set(WH, "unavailable")
    await at(hass, freezer, schedule, monday(4))
    await at(hass, freezer, schedule, monday(5, 30))
    assert writes == [] and schedule.report()["weekly"]["skipped"] is None
    assert weekly_issue(hass) is not None


async def test_restoring_never_gives_up_nor_overwrites_another_value(
    hass, controlled, sources, freezer
):  # noqa: F811
    entry, schedule, writes = await begin(hass, controlled, freezer, reply=False)
    await at(hass, freezer, schedule, monday(4))
    heater(hass, 60.0)
    await at(hass, freezer, schedule, monday(4, 5))
    await at(hass, freezer, schedule, monday(6))
    for _ in range(30):
        await at(hass, freezer, schedule, minutes=10)
    sent = writes.count(NORMAL)
    assert 9 <= sent <= 14  # three quick ones, then every half hour
    schedule = await restart(hass, entry, freezer, dt_util.utcnow() + timedelta(minutes=5))
    for _ in range(12):
        await at(hass, freezer, schedule, minutes=10)
    assert writes.count(NORMAL) >= sent + 3
    heater(hass, 55.0)
    sent = len(writes)
    for _ in range(6):
        await at(hass, freezer, schedule, minutes=10)
    assert len(writes) == sent and schedule.store.data["transaction"] is None


async def test_a_disk_error_home_assistant_only_logs_stops_the_raise(
    hass, controlled, sources, freezer
):  # noqa: F811
    _, schedule, writes = await begin(hass, controlled, freezer)

    async def full(self, data):
        raise WriteError("disk full")

    with patch("homeassistant.helpers.storage.Store._async_write_data", full):
        await at(hass, freezer, schedule, monday(4))
        assert writes == [] and schedule.store.status == "save_failed"
    assert weekly_issue(hass) is not None


async def test_our_own_cutoff_hold_makes_way_for_the_session(hass, controlled, sources, freezer):  # noqa: F811
    config = {
        **controlled,
        "dhw_cutoff": {
            "enabled": True,
            "water_heater_entity": WH,
            "demand_entity": "sensor.hw",
            "cylinder_temp_entity": "sensor.cylinder",
        },
    }
    entry, schedule, writes = await begin(hass, config, freezer)
    modes = []

    async def set_mode(call):
        modes.append(call.data["mode"])
        heater(hass, mode=call.data["mode"], active=call.data.get("active", True))

    hass.services.async_register("ramses_cc", "set_dhw_mode", set_mode)
    cutoff = entry.runtime_data.dhw_cutoff

    async def both(when):
        freezer.move_to(when)
        hass.states.async_set(
            "sensor.cylinder", 51.5, {"unit_of_measurement": "°C"}, force_update=True
        )
        hass.states.async_set(
            "sensor.hw", hass.states.get("sensor.hw").state, {}, force_update=True
        )
        await hass.async_block_till_done()
        await cutoff.step()
        await schedule.step()
        await hass.async_block_till_done()

    hass.states.async_set("sensor.hw", 100)
    await both(monday(3, 45))
    hass.states.async_set("sensor.hw", 0)
    await both(monday(3, 46))
    assert modes == ["temporary_override"] and cutoff.status == "holding"
    await both(monday(4))
    await both(monday(4, 1))
    assert modes == ["temporary_override", "follow_schedule"] and writes == [RAISED]
    # The charge starts before HA shows the raised target: it is not stopped at the old one.
    heater(hass)
    hass.states.async_set("sensor.hw", 100)
    await both(monday(4, 2))
    assert modes == ["temporary_override", "follow_schedule"]


async def test_store_from_this_version_loads_the_old_way(hass, controlled, sources, freezer):  # noqa: F811
    """v0.40.1 reads the keys it knows and ignores the rest: they must stay valid."""
    from custom_components.home_heating_optimisation.dhw.store import valid_transaction

    _, schedule, _ = await begin(hass, controlled, freezer)
    await at(hass, freezer, schedule, monday(4))
    data = await schedule.store.backend.async_load()
    assert data["schema"] == 1 and valid_transaction(data["state"]["transaction"])
    assert {"consumed", "applied_revision", "paused", "paused_day", "last", "visitor"} <= set(
        data["state"]
    )
