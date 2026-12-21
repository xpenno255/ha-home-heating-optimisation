"""The boiler keeps being driven when an input goes missing, a flow is set by hand, the
mode is ``hold`` or Home Assistant restarts; and its store is saved when it matters."""

from datetime import timedelta
from unittest.mock import patch

import pytest
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util
from homeassistant.util.file import WriteError

from custom_components.home_heating_optimisation.const import DOMAIN
from custom_components.home_heating_optimisation.control.boiler.const import (
    CONF_CYLINDER_TEMP_ENTITY,
    CONF_MAX_FLOW_ENTITY,
)
from custom_components.home_heating_optimisation.control.boiler.core.efficiency import (
    PROFILE_BG430I_NATURAL_GAS,
    estimate,
)
from custom_components.home_heating_optimisation.control.store import ControlStore
from tests.control.boiler_setup import _setup
from tests.control.test_dhw_anticycle import burn, dhw, rig
from tests.control.test_runtime import controlled as controlled  # noqa: F401 - fixture

SETPOINT = "number.boiler_selflowtemp"
DIAL = 75.0


async def auto(hass, dial=True):
    entry, calls = await _setup(hass)
    c = entry.runtime_data
    if dial:
        c._config[CONF_MAX_FLOW_ENTITY] = "number.dial"
        hass.states.async_set("number.dial", DIAL)
    hass.states.async_set("sensor.heat_demand", 50)  # neither raises nor lowers the flow
    c.override = "auto"
    await c.async_refresh()
    await c.async_refresh()
    assert calls[-1]["value"] == 55 and c.data.write_status == "confirmed"
    return c, calls


async def cycles(hass, c, freezer, minutes, step=1):
    for _ in range(0, minutes, step):
        freezer.tick(timedelta(minutes=step))
        for entity in ("sensor.heat_demand", "sensor.hw_relay_demand"):
            hass.states.async_set(entity, hass.states.get(entity).state, force_update=True)
        await c.async_refresh()


def issue(hass, key):
    return ir.async_get(hass).async_get_issue(DOMAIN, key)


# -- missing inputs -----------------------------------------------------------------


async def test_missing_outdoor_reading_is_held_then_assumed_cold(hass, freezer):
    c, calls = await auto(hass)
    hass.states.async_set("sensor.outdoor_temp", 10)
    await cycles(hass, c, freezer, 12)
    assert calls[-1]["value"] == 38
    hass.states.async_set("sensor.outdoor_temp", "unavailable")
    sent = len(calls)
    await cycles(hass, c, freezer, 50)
    assert len(calls) >= sent + 50 and calls[-1]["value"] == 38
    assert c.data.outdoor_source == "held" and c.data.outdoor_temp is None
    assert issue(hass, "boiler_outdoor_missing") is None
    await cycles(hass, c, freezer, 15)
    assert issue(hass, "boiler_outdoor_missing") is not None
    await cycles(hass, c, freezer, 75)
    # Past the freshness limit: as if it were freezing, still far below the dial.
    assert c.data.outdoor_source == "fallback" and c.data.outdoor_used == 0
    assert 50 <= calls[-1]["value"] <= 53
    hass.states.async_set("sensor.outdoor_temp", 10)
    await cycles(hass, c, freezer, 12)
    assert c.data.outdoor_source == "live" and calls[-1]["value"] == 38
    assert issue(hass, "boiler_outdoor_missing") is None


async def test_last_outdoor_reading_survives_a_restart(hass, freezer):
    c, _ = await auto(hass)
    hass.states.async_set("sensor.outdoor_temp", "unavailable")
    entry = c.config_entry
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    c = entry.runtime_data.controls.boiler
    await c.async_refresh()
    assert c.data.outdoor_source == "held" and c.data.outdoor_used == -3


async def test_missing_maximum_keeps_the_last_known_limit(hass, freezer):
    c, calls = await auto(hass)
    hass.states.async_set("number.dial", 50)
    await cycles(hass, c, freezer, 1)
    assert calls[-1]["value"] == 50
    hass.states.async_set("number.dial", "unavailable")
    sent = len(calls)
    await cycles(hass, c, freezer, 62)
    assert len(calls) >= sent + 62 and {x["value"] for x in calls[sent:]} == {50}
    assert c.data.max_flow_source == "held"
    assert issue(hass, "boiler_max_flow_missing") is not None
    hass.states.async_set("number.dial", DIAL)
    await cycles(hass, c, freezer, 1)
    assert calls[-1]["value"] == 55 and issue(hass, "boiler_max_flow_missing") is None


async def test_a_limit_never_known_suspends_and_says_so(hass):
    c, calls = await auto(hass, dial=False)
    c._config[CONF_MAX_FLOW_ENTITY] = "number.dial"
    sent = len(calls)
    await c.async_refresh()
    assert len(calls) == sent and c.data.write_status == "suspended"


async def test_a_blocked_write_is_reported_as_blocked(hass):
    c, _ = await auto(hass)
    c._write_guard = lambda: False
    await c.async_refresh()
    assert c.data.write_status == "blocked"


# -- a flow set by hand, and the hold mode --------------------------------------------


async def test_a_hand_set_flow_is_kept_for_the_hold_period(hass, freezer):
    c, calls = await auto(hass)
    hass.states.async_set(SETPOINT, 47)
    sent = len(calls)
    await cycles(hass, c, freezer, 30)
    assert c.data.mode == "manual_hold" and c.data.manual_hold_active
    assert len(calls) >= sent + 30 and {x["value"] for x in calls[sent:]} == {47}
    await cycles(hass, c, freezer, 2)
    assert calls[-1]["value"] == 55 and not c.data.manual_hold_active


async def test_a_hand_set_flow_respects_the_limits_and_hot_water(hass, freezer):
    c, calls = await auto(hass)
    hass.states.async_set(SETPOINT, 72)
    await cycles(hass, c, freezer, 1)
    assert calls[-1]["value"] == 65  # the configured heating maximum
    hass.states.async_set(SETPOINT, 40)
    await cycles(hass, c, freezer, 1)
    assert calls[-1]["value"] == 40
    c._config[CONF_CYLINDER_TEMP_ENTITY] = "sensor.cylinder"
    hass.states.async_set("sensor.cylinder", 50)
    hass.states.async_set("sensor.hw_relay_demand", 100)
    await cycles(hass, c, freezer, 1)
    assert calls[-1]["value"] == 65  # enough to finish a 60 C charge
    hass.states.async_set("sensor.hw_relay_demand", 0)
    await cycles(hass, c, freezer, 1)
    assert calls[-1]["value"] == 40


async def test_a_stand_down_ends_a_manual_hold_and_sends_nothing(hass, freezer):
    c, calls = await auto(hass)
    hass.states.async_set(SETPOINT, 47)
    await cycles(hass, c, freezer, 1)
    assert c.data.manual_hold_active
    c._passive_hint = lambda: "away"
    sent = len(calls)
    await cycles(hass, c, freezer, 3)
    assert len(calls) == sent and not c.data.manual_hold_active
    c._passive_hint = lambda: None
    await cycles(hass, c, freezer, 12)
    assert calls[-1]["value"] == 55 and not c.data.manual_hold_active


async def test_a_timed_out_write_that_applied_is_not_a_hand_change(hass, freezer):
    c, calls = await auto(hass)
    freezer.tick(timedelta(minutes=11))

    async def late(call):
        hass.states.async_set(call.data["entity_id"], call.data["value"])
        raise TimeoutError

    hass.services.async_register("number", "set_value", late)
    hass.states.async_set("sensor.outdoor_temp", 10)
    await cycles(hass, c, freezer, 1)
    assert hass.states.get(SETPOINT).state == "38.0" and c._hub.last_written_setpoint == 55
    await cycles(hass, c, freezer, 1)
    assert not c.data.manual_hold_active


async def test_hold_mode_keeps_sending_the_flow_it_started_with(hass, freezer):
    c, calls = await auto(hass)
    c.override = "hold"
    hass.states.async_set("sensor.outdoor_temp", 15)
    sent = len(calls)
    await cycles(hass, c, freezer, 40)
    assert len(calls) >= sent + 40 and {x["value"] for x in calls[sent:]} == {55}
    # A restart: shadow until set-up is done, then hold again, with the same value.
    guard, c._write_guard = c._write_guard, lambda: False
    c.override = "shadow"
    freezer.tick(timedelta(minutes=5))
    hass.states.async_set(SETPOINT, DIAL)
    await c.async_refresh()
    c._write_guard = guard
    c.override = "hold"
    await cycles(hass, c, freezer, 1)
    assert calls[-1]["value"] == 55
    # Set by hand meanwhile: that is what is held from then on.
    await cycles(hass, c, freezer, 1)
    hass.states.async_set(SETPOINT, 45)
    await cycles(hass, c, freezer, 40)
    assert calls[-1]["value"] == 45
    c.override = "auto"
    await cycles(hass, c, freezer, 12)
    assert calls[-1]["value"] != 45 and c._store.get("hold_setpoint") is None


# -- the boiler turned off by hand ------------------------------------------------------


async def dial(hass, c, freezer, setpoint=None, maximum=None):
    """One cycle after either reading of the front dial changed."""
    if setpoint is not None:
        hass.states.async_set(SETPOINT, setpoint, {"min": 0})
    if maximum is not None:
        hass.states.async_set("number.dial", maximum)
    await cycles(hass, c, freezer, 1)


@pytest.mark.parametrize("mode", ["auto", "hold"])
@pytest.mark.parametrize("off_first", ["setpoint", "maximum"])
@pytest.mark.parametrize("on_first", ["setpoint", "maximum"])
async def test_a_dial_turned_off_is_left_alone_until_turned_back_up(
    hass, freezer, mode, off_first, on_first
):
    c, calls = await auto(hass)
    c.override = mode
    await cycles(hass, c, freezer, 5)
    sent = len(calls)
    # The two readings follow the dial one or more cycles apart, in either order.
    await dial(hass, c, freezer, **{off_first: 0})
    await cycles(hass, c, freezer, 3)
    await dial(hass, c, freezer, setpoint=0, maximum=0)
    await cycles(hass, c, freezer, 50)
    assert len(calls) == sent and hass.states.get(SETPOINT).state == "0"
    assert c.data.write_status == "suspended"
    await dial(hass, c, freezer, **{on_first: DIAL})
    assert len(calls) == sent
    await dial(hass, c, freezer, setpoint=DIAL, maximum=DIAL)
    await cycles(hass, c, freezer, 2)
    assert {x["value"] for x in calls[sent:]} == {55} and not c.data.manual_hold_active


async def test_off_without_a_change_of_limit_ends_with_the_setpoint_or_the_hold(hass, freezer):
    c, calls = await auto(hass)
    sent = len(calls)
    await dial(hass, c, freezer, setpoint=0)
    hass.states.async_set("sensor.hw_relay_demand", 100)  # nor for hot water
    await cycles(hass, c, freezer, 10)
    hass.states.async_set("sensor.hw_relay_demand", 0)
    await dial(hass, c, freezer, setpoint=10)  # still off
    assert len(calls) == sent and c.data.manual_hold_active
    assert any("taken as off" in x for x in c.data.disabled_features)
    # Turned up to anything but the known limit: normal control, not a flow to keep.
    await dial(hass, c, freezer, setpoint=60)
    assert calls[-1]["value"] == 55 and not c.data.manual_hold_active
    await cycles(hass, c, freezer, 2)
    sent = len(calls)
    await dial(hass, c, freezer, setpoint=0)
    await cycles(hass, c, freezer, 28)
    assert len(calls) == sent
    await cycles(hass, c, freezer, 3)
    assert calls[-1]["value"] == 55 and not c.data.manual_hold_active


async def test_a_running_manual_hold_gives_way_to_off(hass, freezer):
    c, calls = await auto(hass)
    await dial(hass, c, freezer, setpoint=47)
    assert calls[-1]["value"] == 47
    sent = len(calls)
    # The limit first: 0 is not sent as the capped value.
    await dial(hass, c, freezer, setpoint=47, maximum=0)
    await dial(hass, c, freezer, setpoint=0)
    assert len(calls) == sent


async def test_hold_chosen_while_the_boiler_is_off_does_not_keep_off(hass, freezer):
    c, calls = await auto(hass)
    c.override = "shadow"
    await cycles(hass, c, freezer, 5)
    hass.states.async_set(SETPOINT, 0)
    c.override = "hold"
    sent = len(calls)
    await cycles(hass, c, freezer, 5)
    assert len(calls) == sent and c._store.get("hold_setpoint") == 55
    await dial(hass, c, freezer, setpoint=DIAL)
    await cycles(hass, c, freezer, 5)
    assert {x["value"] for x in calls[sent:]} == {55}


async def test_a_maximum_of_zero_is_never_the_last_known_limit(hass, freezer):
    c, calls = await auto(hass)
    assert c._store.get("max_flow_good")["value"] == DIAL
    await dial(hass, c, freezer, setpoint=0, maximum=0)
    assert c._store.get("max_flow_good") is None
    sent = len(calls)
    await dial(hass, c, freezer, maximum="unavailable")
    # Neither 0 nor the limit from before the dial was turned off.
    assert c.data.max_flow is None and c.data.max_flow_source == "missing"
    assert len(calls) == sent
    await dial(hass, c, freezer, setpoint=DIAL, maximum=DIAL)
    assert calls[-1]["value"] == 55 and c._store.get("max_flow_good")["value"] == DIAL


# -- the burner's minimum period --------------------------------------------------------


async def test_burn_period_is_restored_straight_after_a_restart(hass, controlled, sources, freezer):  # noqa: F811
    c, _ = await rig(hass, controlled)
    await dhw(hass, c, True)
    assert burn(hass) == 5
    hass.states.async_set("sensor.hw", 0)
    entry = c.entry
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    c = entry.runtime_data.controls
    for _ in range(2):
        freezer.tick(timedelta(minutes=1))
        hass.states.async_set("sensor.hw", 0, force_update=True)
        await c.boiler.async_refresh()
    assert burn(hass) == 15 and c.boiler.data.dhw_anticycle_state == "normal"


async def test_burn_period_is_not_lowered_when_its_normal_value_cannot_be_saved(
    hass, controlled, sources
):  # noqa: F811
    c, _ = await rig(hass, controlled)

    async def full(self, data):
        raise WriteError("disk full")

    with patch("homeassistant.helpers.storage.Store._async_write_data", full):
        await dhw(hass, c, True)
    assert burn(hass) == 15 and c.boiler._store.get("anticycle_pending") is False


async def test_verified_save_compares_only_the_keys_asked_for(hass):
    store = ControlStore(hass, "entry.boiler")
    await store.async_load()
    store.set("normal", 15.0)
    store.set("history", [(1, 2)])  # comes back as a list: not a failed save
    assert await store.async_save(verify=("normal",)) is True


# -- saving -----------------------------------------------------------------------------


async def test_store_is_saved_on_change_every_ten_minutes_and_when_stopping(hass, freezer):
    c, _ = await auto(hass)
    await cycles(hass, c, freezer, 11)
    saves = []
    real = c._store.async_save

    async def save(**kwargs):
        saves.append(dt_util.utcnow())
        return await real(**kwargs)

    with patch.object(c._store, "async_save", save):
        await cycles(hass, c, freezer, 30)
        assert 2 <= len(saves) <= 4  # was once a minute
        saves.clear()
        hass.states.async_set("sensor.outdoor_temp", 10)  # the target changes
        await cycles(hass, c, freezer, 1)
        assert len(saves) == 1
        saves.clear()
        await cycles(hass, c, freezer, 1)
        assert saves == []
        hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
        await hass.async_block_till_done()
        assert len(saves) == 1
        assert c._store.get("last_written_at") == c._hub.last_written_at.isoformat()
        await c.async_shutdown()
        assert len(saves) == 2


# -- the efficiency averages ----------------------------------------------------------------


@pytest.mark.parametrize(("return_c", "exact"), [(68.0, 87.476), (24.0, 92.724), (120.0, None)])
def test_returns_outside_the_range_still_count_in_the_averages(return_c, exact):
    result = estimate(
        PROFILE_BG430I_NATURAL_GAS,
        heating_active=True,
        burner_power=40,
        return_c=return_c,
        burn_seconds=900,
    )
    assert result.percent is None and result.status == "return_out_of_range"
    assert result.exact == (None if exact is None else pytest.approx(exact, abs=0.01))
