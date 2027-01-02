"""Gentle heating active: it holds the boiler and the rooms, and always lets go again."""

import asyncio
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace

import pytest
from homeassistant.components.persistent_notification import _async_get_or_create_notifications
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util

from custom_components.home_heating_optimisation.const import DOMAIN, effective_config
from custom_components.home_heating_optimisation.control import gentle_watch
from custom_components.home_heating_optimisation.control.gentle_boiler import (
    BoilerHold,
    StoredLimit,
)
from custom_components.home_heating_optimisation.control.gentle_policy import only_live_changed
from custom_components.home_heating_optimisation.control.gentle_water import WaterReading
from custom_components.home_heating_optimisation.control.migration import handover
from tests.control.test_gentle_watch import boiler, gentle, running, tick  # noqa: F401
from tests.control.test_runtime import controlled as controlled  # noqa: F401

CAP, FLOW = "number.cap", "number.flow_setpoint"
MODE = "select.home_heating_optimisation_gentle_heating_mode"
DEEP = "switch.home_heating_optimisation_gentle_heating_deep_cold"
NIGHTS = "switch.home_heating_optimisation_gentle_heating_nights"


@pytest.fixture
async def live(hass, gentle, sources, freezer):  # noqa: F811
    hass.states.async_set(CAP, 60, {"unit_of_measurement": "%"})
    entry, controls, calls = await running(hass, gentle)
    await handover(controls)
    await controls.set_mode("boiler", "auto")
    await controls.set_mode("study", "active")
    await hass.services.async_call(
        "select", "select_option", {"entity_id": MODE, "option": "active"}, blocking=True
    )
    calls.clear()
    house = House(hass, controls, calls, freezer, entry)
    house.radiators()
    return house


class House:
    def __init__(self, hass, controls, calls, freezer, entry):
        self.hass, self.controls, self.calls = hass, controls, calls
        self.freezer, self.entry = freezer, entry

    @property
    def gentle(self):
        return self.controls.gentle

    def radiators(self):
        room = self.controls.rooms["study"].data
        room.installed_output_dt50_w, room.zone_temp = 7000.0, 18.0

    async def look(self, seconds=10, flow=33.0, ret=31.0, power=0.0, **relays):
        """The house as given, one look at it, and whatever that sets going."""
        self.calls.clear()
        boiler(self.hass, flow, ret, power)
        self.radiators()
        tick(self.controls, self.freezer, seconds, **relays)
        await self.hass.async_block_till_done()
        return self.gentle.status

    def sent(self, entity):
        return [
            d["value"] for kind, d in self.calls if kind == "number" and d["entity_id"] == entity
        ]

    def told(self):
        return [d.get("setpoint", d["mode"]) for kind, d in self.calls if kind == "ramses"]

    async def burn(self):
        assert await self.look() == "burn"

    async def pause(self):
        await self.burn()
        for _ in range(30):
            await self.look(flame=True, power=31.0)
        assert await self.look(flame=True, power=31.0, flow=48.0, ret=36.0) == "pause"


async def test_it_takes_the_boiler_and_the_room_and_keeps_both(hass, live):
    await live.burn()
    assert live.sent(CAP) == [31.0] and live.sent(FLOW) == [50.0]
    numbers = [d["entity_id"] for kind, d in live.calls if kind == "number"]
    assert numbers.index(CAP) < numbers.index(FLOW)
    data = live.controls.rooms["study"].data
    assert live.told() == [round(data.air_setpoint + 1, 1)]  # over 2.5 K above what it reads
    assert data.gentle and data.overdrive_k == 0 and data.reason.startswith("gentle heating")
    # Both lapse by themselves: sent again after 45 s, and not at every look.
    for _ in range(4):
        await live.look(flame=True, power=31.0)
        assert live.sent(CAP) == live.sent(FLOW) == []
    await live.look(flame=True, power=31.0)
    assert live.sent(CAP) == [31.0] and live.sent(FLOW) == [50.0]


async def test_deep_cold_is_off_until_switched_on_and_is_remembered(hass, live):
    sensor = "sensor.home_heating_optimisation_gentle_heating"
    await live.burn()
    assert hass.states.get(DEEP).state == "off"
    assert live.gentle.report()["deep_cold"] == "off"
    for service, state in (("turn_on", "ready"), ("turn_off", "off"), ("turn_on", "ready")):
        await hass.services.async_call("switch", service, {"entity_id": DEEP}, blocking=True)
        assert hass.states.get(DEEP).state == service.removeprefix("turn_")
        await live.look(seconds=61, flame=True, power=31.0)
        assert live.gentle.status == "burn"  # nothing begins afresh
        assert hass.states.get(sensor).attributes["deep_cold"] == state
    boiler_state = replace(live.gentle.state.boiler, aim=46.0)
    live.gentle.state = replace(live.gentle.state, boiler=boiler_state)
    assert live.gentle.report()["deep_cold"] == "in_use"
    assert live.controls.settings.get("gentle_deep_cold") is True
    await hass.config_entries.async_reload(live.entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get(DEEP).state == "on"
    assert live.entry.runtime_data.controls.gentle.deep_cold


async def test_deep_cold_that_cannot_be_saved_is_never_left_on(hass, live, monkeypatch):
    async def lost(verify=()):
        return False

    def switch(service):
        return hass.services.async_call("switch", service, {"entity_id": DEEP}, blocking=True)

    settings = live.controls.settings
    with monkeypatch.context() as broken:
        broken.setattr(settings, "async_save", lost)
        with pytest.raises(HomeAssistantError, match="stays off"):
            await switch("turn_on")
        assert not live.gentle.deep_cold and not settings.get("gentle_deep_cold")
    await switch("turn_on")
    assert live.gentle.deep_cold
    with monkeypatch.context() as broken:
        broken.setattr(settings, "async_save", lost)
        with pytest.raises(HomeAssistantError, match="could not be saved"):
            await switch("turn_off")
    assert not live.gentle.deep_cold and hass.states.get(DEEP).state == "off"


@pytest.mark.parametrize("was_on", [False, True])
@pytest.mark.parametrize("undo_works", [False, True])
async def test_a_failed_turn_on_puts_the_old_choice_back(
    hass, live, monkeypatch, was_on, undo_works
):
    settings, saved = live.controls.settings, []
    if was_on:
        await live.controls.set_gentle_deep_cold(True)

    async def unsure(verify=()):
        """The first write lands but cannot be read back."""
        saved.append(settings.get("gentle_deep_cold"))
        return len(saved) > 1 and undo_works

    monkeypatch.setattr(settings, "async_save", unsure)
    with pytest.raises(HomeAssistantError) as told:
        await live.controls.set_gentle_deep_cold(True)
    assert saved == [True, was_on]
    assert live.gentle.deep_cold is was_on and settings.get("gentle_deep_cold") is was_on
    assert f"stays {'on' if was_on else 'off'}" in str(told.value)
    assert ("after a restart" in str(told.value)) is not undo_works


async def test_a_lost_limit_is_sent_again_soon(hass, live):
    await live.burn()
    hass.states.async_set(CAP, 60, {"unit_of_measurement": "%"})
    await live.look(flame=True)
    assert live.sent(CAP) == []
    await live.look(flame=True)
    assert live.sent(CAP) == [31.0] and live.sent(FLOW) == []


async def test_conventional_control_stands_aside_and_takes_over_for_hot_water(hass, live):
    await live.pause()
    assert float(hass.states.get(FLOW).state) == 25.0
    live.calls.clear()
    await live.controls.boiler.async_refresh()
    data = live.controls.boiler.data
    assert live.sent(FLOW) == [] and data.gentle_target == 25.0 and data.override == "auto"
    # The 25 C of a pause must not look like a boiler turned off by hand.
    hass.states.async_set("sensor.hw", 100)
    assert await live.look(water=True, heating=False) == "hot_water"
    assert live.sent(FLOW)[0] >= 55 and live.sent(CAP) == [60.0]
    data = live.controls.boiler.data
    assert data.dhw_active and not data.manual_hold_active and data.gentle_target is None
    await live.look(water=True, heating=False)
    assert not live.gentle.boiler.held and live.sent(CAP) == []


async def test_a_fault_hands_everything_back_and_says_so(hass, live):
    await live.burn()
    for _ in range(18):
        await live.look(flame=True, heating=False, power=31.0, flow=49.0)
        if live.gentle.mode == "shadow":
            break
    assert live.gentle.fault == "firing_with_radiator_valve_shut"
    assert hass.states.get(MODE).state == "shadow"
    assert live.sent(CAP) == [60.0] and live.sent(FLOW)[0] >= 45
    data = live.controls.rooms["study"].data
    assert not data.gentle and data.gentle_setpoint is None
    assert ir.async_get(hass).async_get_issue(DOMAIN, "gentle_heating_stopped")
    assert f"{DOMAIN}_gentle_heating" in _async_get_or_create_notifications(hass)
    assert live.controls.settings.get("modes")["gentle"] == "shadow"
    # It stays that way until it is chosen again.
    for _ in range(3):
        await live.look()
    assert not live.gentle.steering
    await live.controls.set_gentle_mode("active")
    assert not ir.async_get(hass).async_get_issue(DOMAIN, "gentle_heating_stopped")
    await live.burn()


async def test_a_missing_reading_lets_go_and_comes_back_by_itself(hass, live):
    await live.burn()
    for _ in range(2):
        live.calls.clear()
        boiler(hass)
        hass.states.async_set("sensor.return", "unavailable")
        tick(live.controls, live.freezer, 61)
        await hass.async_block_till_done()
        live.radiators()
    boiler(hass)
    hass.states.async_set("sensor.return", "unavailable")
    tick(live.controls, live.freezer, 61)
    await hass.async_block_till_done()
    assert live.gentle.status == "no_readings" and live.gentle.mode == "active"
    assert float(hass.states.get(CAP).state) == 60 and float(hass.states.get(FLOW).state) >= 45
    assert await live.look() == "no_readings"
    assert await live.look(121) == "burn"


@pytest.mark.parametrize("mode", ["shadow", "hold"])
async def test_it_waits_while_the_boiler_is_not_in_auto(hass, live, mode):
    await live.burn()
    await live.controls.set_mode("boiler", mode)
    assert await live.look() == "waiting" and live.sent(CAP) == [60.0]
    assert "auto" in live.gentle.report()["waiting_for"]
    await live.controls.set_mode("boiler", "auto")
    await live.burn()


async def test_evohome_away_and_a_failing_plan_let_go(hass, live):
    await live.burn()
    live.controls.boiler.data.passive_reason = "Evohome is away"
    assert await live.look() == "stood_down" and live.sent(CAP) == [60.0]
    live.controls.boiler.data.passive_reason = None
    await live.look(20)
    await live.burn()
    live.gentle._rooms = lambda *_: 1 / 0
    assert await live.look() == "error" and live.sent(CAP) == [60.0]
    assert not live.gentle.steering


async def test_a_stopped_timer_cannot_keep_the_boiler(hass, live):
    await live.burn()
    assert live.gentle.boiler_target() == 50.0
    live.freezer.tick(91)
    assert live.gentle.boiler_target() is None
    assert live.gentle.room_target("study") == (False, None)


async def test_the_night_belongs_to_conventional_control(hass, live, freezer):
    await live.burn()
    freezer.move_to("2026-12-24 06:30:00+00:00")  # 22:30 in the tests' time zone
    await live.look(flame=True, power=31.0)
    for _ in range(8):
        await live.look(60)
    assert live.gentle.status == "rest" and not live.gentle.steering
    assert float(hass.states.get(CAP).state) == 60 and float(hass.states.get(FLOW).state) >= 45
    assert not live.controls.rooms["study"].data.gentle


async def test_a_room_set_by_hand_is_not_touched(hass, live):
    await live.burn()
    live.controls.rooms["study"].data.state = "manual"
    live.gentle.state = None
    await live.look()
    assert live.gentle.status == "waiting" and "none of the rooms" in live.gentle.blocked
    assert not live.gentle.boiler.held or live.sent(CAP) == [60.0]


async def test_switched_on_it_holds_the_rooms_at_night_at_their_scheduled_temperature(
    hass, live, freezer, monkeypatch
):
    assert hass.states.get(NIGHTS).state == "off"
    room = live.controls.rooms["study"]
    monkeypatch.setitem(room._config, "time_window_enabled", True)
    freezer.move_to("2026-12-24 08:00:00+00:00")  # midnight
    await live.controls.refresh()
    assert not room.data.time_window_active and room.data.air_setpoint > 20.0
    assert await live.look() == "rest" and live.gentle.boiler_target() is None

    await hass.services.async_call("switch", "turn_on", {"entity_id": NIGHTS}, blocking=True)
    await live.look()  # the night is over for it
    assert await live.look() == "burn"
    assert live.gentle.boiler_target() == 50.0 and room.data.state == "active"
    steered = live.gentle.rooms[0]
    assert (steered.night, steered.early) == (room.data.schedule_setpoint, False)
    assert live.gentle.state.rooms.levels["study"] == 20.0  # without the correction it has by day
    report = live.gentle.report()
    assert report["nights"] == "held" and report["rooms"]["Living room"]["target"] == 20.0

    # It is remembered, and off is off at once.
    await hass.config_entries.async_reload(live.entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get(NIGHTS).state == "on"
    controls = live.entry.runtime_data.controls
    assert controls.gentle.nights and controls.settings.get("gentle_nights") is True
    await hass.services.async_call("switch", "turn_off", {"entity_id": NIGHTS}, blocking=True)
    assert not controls.gentle.nights and hass.states.get(NIGHTS).state == "off"


@pytest.fixture
async def at_night(hass, live, freezer, monkeypatch):
    """Midnight, outside the room's operating window, with a thermostat that obeys."""
    room, sent = live.controls.rooms["study"], []

    def thermostat(**changes):
        old = hass.states.get("climate.study").attributes
        hass.states.async_set("climate.study", "auto", {**old, **changes}, force_update=True)

    async def obey(call):
        sent.append(call.data.get("setpoint", call.data["mode"]))
        thermostat(temperature=call.data.get("setpoint", 20))

    hass.services.async_register("ramses_cc", "set_zone_mode", obey)
    monkeypatch.setitem(room._config, "time_window_enabled", True)
    freezer.move_to("2026-12-24 08:00:00+00:00")
    await live.controls.refresh()
    assert not room.data.time_window_active

    async def go(minutes, air):
        """Looks every 10 s with fresh sensors; the states the room was in."""
        states = []
        for n in range(minutes * 6):
            thermostat(current_temperature=air)
            for entity, value, more in (
                ("sensor.air", air, {"unit_of_measurement": "°C"}),
                ("climate.cloud", "auto", {"status": {"setpoints": {"this_sp_temp": 20}}}),
            ):
                hass.states.async_set(entity, value, more, force_update=True)
            on = (live.gentle.boiler_target() or 0) > 40
            await live.look(10, flame=on, power=31.0 if on else 0.0)
            if n % 12 == 11:
                await room.async_refresh()
                live.radiators()
            states.append(room.data.state)
        return states

    return SimpleNamespace(room=room, sent=sent, thermostat=thermostat, go=go)


@pytest.mark.parametrize("held", ["nights", "warm_up"])
async def test_an_open_window_outside_the_operating_window_is_acted_on_once(
    hass, live, at_night, monkeypatch, held
):
    """It was told 10 C and its schedule in turn, every 10 s."""
    if held == "nights":
        await live.controls.set_gentle_nights(True)
    else:
        rise, rooms = dt_util.utcnow() + timedelta(hours=1.1), live.gentle._rooms
        rising = {"scheduled": 20.0, "next_scheduled": 21.5, "next_at": rise}
        live.gentle._rooms = lambda *a: [replace(r, **rising) for r in rooms(*a)]
    monkeypatch.setattr(at_night.room, "_any_on", lambda ids: True)
    states = await at_night.go(60, 18.0)
    assert set(states[90:]) == {"window_open"}
    assert at_night.sent.count(10.0) <= 2 and len(at_night.sent) < 8
    assert live.gentle.fault is None


async def test_a_room_turned_up_by_hand_at_night_gets_heat(hass, live, at_night):
    await live.controls.set_gentle_nights(True)
    await at_night.go(15, 20.2)  # warm enough: gentle heating tells it nothing
    assert live.gentle.plan.told == {} and live.gentle.steering
    at_night.sent.clear()
    at_night.thermostat(temperature=23, heat_demand=1.0)
    states = await at_night.go(20, 20.2)
    assert set(states[30:]) == {"manual"} and at_night.sent == []
    # The only room there is, so normal control has the boiler.
    assert live.gentle.status == "waiting" and live.gentle.boiler_target() is None


@pytest.mark.parametrize(("tank", "rests"), [(35, True), (49, False)])
async def test_normal_control_has_the_boiler_when_hot_water_is_due_at_night(
    hass, live, at_night, monkeypatch, tank, rests
):
    """Or a valve that is not heard to open would leave the cylinder with cool water."""
    await live.controls.set_gentle_nights(True)
    due = dt_util.utcnow() + timedelta(minutes=30)
    optimum = live.gentle.controls.heating.optimum
    monkeypatch.setattr(optimum, "next_charge", lambda now: (due, due + timedelta(minutes=50)))
    monkeypatch.setattr(
        live.gentle, "_read_water", lambda real, now: WaterReading(False, None, None)
    )
    monkeypatch.setattr(gentle_watch, "planned_target", lambda *_: 50.0)
    number = live.gentle._number

    def cylinder(entity, *args):
        return float(tank) if entity == "sensor.cylinder" else number(entity, *args)

    monkeypatch.setattr(live.gentle, "_number", cylinder)
    seen = {}
    for _ in range(70):
        await at_night.go(1, 20.3)
        seen[round((dt_util.utcnow() - due).total_seconds() / 60)] = live.gentle.status
    assert seen[-15] != "rest" and seen[30] != "rest"  # it never came: on as before
    assert {seen[m] for m in range(0, 24)} == ({"rest"} if rests else {"idle"})


async def test_it_learns_how_warm_the_water_must_be_from_a_room_that_stays_level(hass, live):
    live.gentle.controls.heating.optimum.outdoor_now = lambda: 2.0
    hass.states.async_set("sun.sun", "above_horizon")
    rooms = live.gentle._rooms

    def level(cfg, now):
        """Its radiator well open, and its temperature as it is."""
        return [replace(r, valve=1.0) for r in rooms(cfg, now)]

    live.gentle._rooms = level
    await live.burn()

    async def hour():
        for _ in range(61):
            await live.look(60, flame=True, flow=39.0, ret=35.0, power=31.0)
            assert live.gentle.status == "burn"

    await hour()
    assert live.gentle.holding == {}  # the sun may have helped
    hass.states.async_set("sun.sun", "below_horizon")
    await hour()
    learnt = live.gentle.holding["study"]
    assert 2.0 < learnt < 2.6 and live.gentle._warmth(dt_util.utcnow()).holding == {"study": learnt}
    assert live.gentle.report()["holding_water"] > 35
    live.controls.gentle_remember()
    live.gentle.holding = {}
    live.gentle.restore(live.controls.settings.get("gentle_memory"))
    assert live.gentle.holding == {"study": learnt}


async def test_stopping_puts_the_limit_back_and_a_restart_goes_on(hass, live):
    await live.burn()
    await hass.config_entries.async_reload(live.entry.entry_id)
    await hass.async_block_till_done()
    assert live.sent(CAP)[-1] == 60.0
    controls = live.entry.runtime_data.controls
    assert controls is not live.controls and controls.gentle.mode == "active"
    assert controls.gentle.aim == 35.0


async def test_active_needs_the_power_limit(hass, gentle, sources, freezer):  # noqa: F811
    gentle["gentle"]["cap_entity"] = None
    _, controls, _ = await running(hass, gentle)
    await handover(controls)
    with pytest.raises(ServiceValidationError, match="power"):
        await controls.set_gentle_mode("active")
    assert controls.gentle.mode == "shadow" and dt_util.utcnow()


async def test_no_burn_without_the_power_limit_and_then_it_gives_up(hass, live):
    real = hass.services.async_services_internal()["number"]["set_value"].job.target

    async def refuse(call):
        if call.data["entity_id"] == CAP and call.data["value"] < 60:
            raise HomeAssistantError("no")
        await real(call)

    hass.services.async_register("number", "set_value", refuse)
    await live.burn()
    assert live.sent(FLOW) == [25.0]  # and not nothing: the boiler would go to its dial
    for _ in range(14):
        await live.look()
        if live.gentle.mode == "shadow":
            break
    assert live.gentle.fault == "boiler_commands_refused"
    assert float(hass.states.get(FLOW).state) >= 45


async def test_slow_rooms_do_not_hold_up_the_boiler(hass, live):
    stuck = asyncio.Event()
    refresh, live.controls.rooms["study"].async_refresh = (
        live.controls.rooms["study"].async_refresh,
        stuck.wait,
    )
    live.calls.clear()
    boiler(hass)
    tick(live.controls, live.freezer)
    for _ in range(6):
        for _ in range(20):
            await asyncio.sleep(0)
        boiler(hass)
        live.radiators()
        tick(live.controls, live.freezer, flame=True)
    for _ in range(20):
        await asyncio.sleep(0)
    assert live.gentle.status == "burn" and len(live.sent(FLOW)) == 2
    stuck.set()
    live.controls.rooms["study"].async_refresh = refresh
    await hass.async_block_till_done()


async def test_a_flow_target_is_not_sent_once_the_boiler_has_changed_hands(hass):
    sent, wanted = [], [(50.0, 31.0)]

    async def number(call):
        sent.append((call.data["entity_id"], call.data["value"]))
        wanted[0] = None  # hot water, just now

    hass.services.async_register("number", "set_value", number)
    hold = BoilerHold(hass, lambda: True, lambda *_: None, lambda *_: None)
    await hold.hold(FLOW, CAP, lambda: wanted[0])
    assert sent == [(CAP, 31.0)]


async def test_it_learns_from_a_warm_up_and_remembers_it(hass, live, monkeypatch):
    watch, optimum = live.gentle, live.controls.heating.optimum
    monkeypatch.setattr(optimum, "outdoor_now", lambda: 6.0)
    monkeypatch.setattr(
        optimum, "fits", {"study": SimpleNamespace(model=SimpleNamespace(minutes_per_k=24.0))}
    )
    rise, air = dt_util.utcnow() + timedelta(minutes=220), [18.0]
    real = watch._rooms

    def rooms(cfg, now):
        due = now < rise
        return [
            replace(
                r,
                air=air[0],
                target=18.0 if due else 19.0,
                scheduled=18.0 if due else 19.0,
                next_scheduled=19.0 if due else 18.0,
                next_at=rise if due else rise + timedelta(hours=8),
                early=False,
            )
            for r in real(cfg, now)
        ]

    monkeypatch.setattr(watch, "_rooms", rooms)
    seen = []
    monkeypatch.setattr(
        live.controls, "journal_event", lambda kind, scope, data, **_: seen.append((scope, data))
    )
    await live.look(60)
    report = watch.report()["rooms"]["Living room"]
    assert report["warm_up"]["outdoor"] == 6.0 and report["warm_up"]["still_cautious"]
    assert watch.lessons["study"]["warm"]["pace"] == 100
    for minute in range(240):
        air[0] = min(19.0, 18.0 + 0.1 * (max(0, minute - 30) // 12))
        await live.look(60, flame=watch.status == "burn", power=31.0)
    ended = [d for scope, d in seen if scope == "study" and d["outcome"] == "warmup_ended"]
    due = [d for scope, d in seen if scope == "study" and d["outcome"] == "warmup_due"]
    assert len(ended) == len(due) == 1 and ended[0]["left_out"] is None
    assert ended[0]["took_minutes"] == pytest.approx(120, abs=8) and ended[0]["arrived"]
    assert watch.report()["rooms"]["Living room"]["last_warm_up"].items() <= ended[0].items()
    stored = live.controls.settings.get("gentle_memory")
    assert len(stored["warmups"]["study"]["warm"]["events"]) == 1
    fresh = type(watch)(hass, live.controls)
    fresh.restore(stored)
    assert fresh.lessons == watch.lessons


@pytest.mark.parametrize("cold", [True, False])
async def test_a_room_without_a_pace_of_its_own_still_learns(hass, live, monkeypatch, cold):
    from custom_components.home_heating_optimisation.control import gentle_watch
    from custom_components.home_heating_optimisation.control.gentle_warmup import (
        Climb,
        Warmth,
        plan_warmup,
    )

    await live.look()
    now = dt_util.utcnow()
    plan = plan_warmup("study", now, 1.0, 7.0, cold, Warmth({}, 8.0))
    began = now - timedelta(minutes=60)
    done = [("study", Climb(plan, began, 18.0, 19.0, now, crossed=now), 60.0, False)]
    monkeypatch.setattr(gentle_watch, "follow", lambda *a: ({}, done, []))
    other = "warm" if cold else "cold"
    live.gentle.lessons = {"study": {other: {"pace": 50.0, "prior": 50.0, "events": []}}}
    await live.look()
    assert live.gentle.error is None and live.gentle.status == "burn"
    assert set(live.gentle.lessons["study"]) == {"cold", "warm"}


async def test_the_shadow_learns_nothing(hass, live, monkeypatch):
    await hass.services.async_call(
        "select", "select_option", {"entity_id": MODE, "option": "shadow"}, blocking=True
    )
    monkeypatch.setattr(live.gentle, "_learn", lambda now: pytest.fail("learnt from imagination"))
    await live.look()
    assert live.gentle.status == "burn"


async def test_the_next_charge_is_the_one_under_way_or_else_the_next(hass, live, monkeypatch):
    optimum, now = live.controls.heating.optimum, dt_util.utcnow()
    monkeypatch.setattr(optimum, "dhw_charges", [45.0] * 5)
    monkeypatch.setattr(optimum, "_dhw_on", lambda: None)
    assert optimum.next_charge(now) is None
    later = now + timedelta(hours=6)
    monkeypatch.setattr(optimum, "_dhw_on", lambda: later)
    assert optimum.next_charge(now) == (later, later + timedelta(minutes=45))
    # Due, but the boiler has not started it yet: still counted on, though not for long.
    monkeypatch.setattr(optimum, "_dhw_on", lambda: None)
    for late, expected in ((5, later), (11, None)):
        got = optimum.next_charge(later + timedelta(minutes=late))
        assert (got and got[0]) == expected
    # The same when the schedule was not read again and still names the charge that never came.
    monkeypatch.setattr(optimum, "_dhw_on", lambda: later)
    assert optimum.next_charge(later + timedelta(minutes=9))[0] == later
    for minutes in (10, 20, 60):
        assert optimum.next_charge(later + timedelta(minutes=minutes)) is None
    monkeypatch.setattr(optimum, "_dhw_blocking", lambda: True)
    monkeypatch.setattr(optimum, "_dhw_since", now - timedelta(minutes=50))
    assert optimum.next_charge(now) == (now - timedelta(minutes=50), now)  # overrunning


# --- hot water -----------------------------------------------------------------------------


@pytest.fixture
async def cylinder(hass, live, monkeypatch):
    """A cylinder at 20 C heading for 50, the radiators' valve shut, and more power allowed."""
    config = live.controls.heating.config
    monkeypatch.setitem(config, "gentle", {**config["gentle"], "water_power": 100.0})
    monkeypatch.setitem(live.controls.boiler._config, "dhw_target", 50.0)
    monkeypatch.setitem(live.controls.boiler._config, "dhw_flow_max", 75.0)
    hass.states.async_set("sensor.hw", 100)
    hass.states.async_set("number.limit", 75, {"unit_of_measurement": "°C"})
    room, celsius = live.controls.rooms["study"], {"unit_of_measurement": "°C"}
    hass.states.async_set("sensor.air", room.data.air_setpoint - 0.4, celsius)
    await room.async_refresh()
    await live.controls.boiler.async_refresh()
    live.tank = lambda value: hass.states.async_set(
        "sensor.cylinder", value, {"unit_of_measurement": "°C"}, force_update=True
    )
    live.tank(20.0)

    async def wet(seconds=10, **kw):
        return await live.look(seconds, **{"water": True, "heating": False, "flame": True} | kw)

    live.wet = wet
    return live


def durations(live):
    return [d["duration"]["minutes"] for kind, d in live.calls if kind == "ramses"]


async def test_hot_water_gets_more_power_and_the_radiators_make_way(hass, cylinder):
    live = cylinder
    await live.pause()
    assert await live.wet(flow=40.0, ret=30.0) == "hot_water"
    assert live.sent(CAP) == [100.0] and live.sent(FLOW)[-1] == 75.0
    assert live.told() == [16.0] and durations(live) == [60]
    data = live.controls.boiler.data
    assert data.dhw_active and data.gentle_target is None and not data.manual_hold_active
    # The conventional strategy still keeps the flow target; the limit lapses unless sent again.
    live.calls.clear()
    for _ in range(5):
        await live.wet(flow=60.0, ret=45.0)
    assert float(hass.states.get(CAP).state) == 100.0
    await live.wet(flow=72.0, ret=56.0)
    assert 60 <= live.sent(CAP)[0] <= 70
    await live.wet(flow=74.0, ret=64.0)
    assert live.sent(CAP) == [31.0]
    report = live.gentle.report()["observed"]["cylinder_run"]
    assert report["power_limit"] == 31.0 and report["cylinder_before"] == 20.0
    # At its target, and the boiler stops: the rooms may start though the valve still reads on.
    live.tank(50.4)
    await live.wet(flow=74.0, ret=64.0)
    for _ in range(8):
        await over(live)
        if live.gentle.water.over_at:
            break
    # Read at all of its target, so nothing more is waited for: gentle heating has the boiler.
    assert live.gentle.water.over_at and live.gentle.status in ("idle", "burn")
    for _ in range(2):
        await over(live)
    assert float(hass.states.get(CAP).state) < 60.0
    ended = live.gentle.last_water
    assert ended["outcome"] == "hot_water_probably_over" and ended["most"]["limit_asked"] == 100
    assert live.gentle.water_lessons == []  # far too quick to be true
    for _ in range(20):
        await over(live)
    assert live.gentle.status == "burn" and live.controls.boiler.data.dhw_active
    assert live.gentle.boiler_target() is not None


async def over(live, seconds=10):
    """One look with the boiler's relay off and the hot water valve still heard as on."""
    from custom_components.home_heating_optimisation.control.boiler.core.cycles import Reading

    live.calls.clear()
    boiler(live.hass, 40.0, 38.0)
    live.radiators()
    live.freezer.tick(seconds)
    now = dt_util.utcnow()
    for c in live.controls.rooms.values():
        c.data.last_run = now
    live.controls.cycle_watch.reading = Reading(False, False, True, False, 40.0, 55.0)
    live.gentle._tick(now)
    await live.hass.async_block_till_done()


async def test_an_open_radiator_keeps_hot_water_at_the_usual_power(hass, cylinder):
    await cylinder.wet(heating=True, flow=40.0, ret=30.0)
    assert cylinder.gentle.status == "hot_water" and cylinder.gentle.water_flow() is None
    assert not [v for v in cylinder.sent(CAP) if v > 60]


async def test_hotter_water_comes_and_goes_at_once(hass, cylinder):
    """26 Dec 2026: the radiators shut after two minutes, and 75 C waited for another eight."""
    live = cylinder

    def shown():
        return [float(hass.states.get(e).state) for e in (FLOW, CAP)]

    await live.wet(heating=True, flow=40.0, ret=30.0)
    assert shown() == [70.0, 60.0]
    await live.wet(120, flow=42.0, ret=36.0)
    assert shown() == [75.0, 100.0]
    # A radiator that opens, or a boiler that gets too hot, ends it just as soon.
    await live.wet(heating=True, flow=60.0, ret=45.0)
    assert shown() == [55.0, 60.0]
    await live.wet(flow=60.0, ret=45.0)
    assert shown()[0] == 75.0
    await live.wet(flow=81.5, ret=50.0)
    assert shown() == [55.0, 60.0]
    assert not live.controls.boiler.data.manual_hold_active


async def test_the_radiators_come_back_in_time_even_without_home_assistant(hass, cylinder):
    live = cylinder
    await live.wet()
    ends = live.gentle.water.ends_by
    room = live.controls.rooms["study"]
    for minutes, expected in ((0, 60), (40, 35), (74, 5)):
        live.freezer.move_to(ends - timedelta(minutes=75 - minutes))
        live.gentle._stepped_at = dt_util.utcnow()
        assert room._override_minutes(dt_util.utcnow()) == expected
    live.freezer.move_to(ends)
    boiler(hass)
    await live.wet(0)
    assert live.gentle.status == "hot_water" and live.gentle.room_target("study")[1] > 20
    assert room._override_minutes(dt_util.utcnow()) == 60


async def test_a_restart_during_hot_water_keeps_its_end(hass, cylinder):
    live = cylinder
    await live.wet()
    ends = live.gentle.water.ends_by
    await live.wet(600)
    await hass.config_entries.async_reload(live.entry.entry_id)
    await hass.async_block_till_done()
    controls = live.entry.runtime_data.controls
    assert controls is not live.controls
    assert controls.gentle.water.ends_by == ends and not controls.gentle.water.whole


async def test_what_was_learnt_of_the_boiler_in_a_run_is_saved_at_once(hass, cylinder):
    live = cylinder
    await live.wet(flow=40.0, ret=30.0)
    assert live.gentle.water_flow() == 75.0
    await live.wet(flow=81.5, ret=50.0)
    assert live.gentle.water_flow() is None and live.sent(CAP) == [60.0]
    fresh = type(live.gentle)(hass, live.controls)
    fresh.restore(live.controls.settings.get("gentle_memory"))
    assert fresh.water.tamed == "water_too_hot"
    live.tank(60.0)
    live.controls.boiler._config["dhw_target"] = 60.0
    await live.controls.boiler.async_refresh()
    await live.wet()
    fresh.restore(live.controls.settings.get("gentle_memory"))
    assert fresh.water.high and fresh.water.ends_by == live.gentle.water.ends_by


async def test_what_a_run_taught_goes_when_it_goes_on_and_a_reheat_is_known(hass, cylinder):
    live = cylinder
    watch = live.gentle
    await live.wet()
    begun, now = watch.water.since, dt_util.utcnow()
    watch.water_lessons = [{"run": "another", "pace": 1.1}, {"run": begun.isoformat(), "pace": 1.0}]
    watch._water_event("resumed", watch.water, watch._read_water(watch.reading, now), now)
    assert watch.water_lessons == [{"run": "another", "pace": 1.1}]
    # When the last run ended is known after a restart as well.
    watch._water_event("ended", watch.water, watch._read_water(watch.reading, now), now)
    watch._keep_water()
    fresh = type(watch)(hass, live.controls)
    fresh.restore(live.controls.settings.get("gentle_memory"))
    assert fresh._just_heated(now + timedelta(minutes=59))
    assert not fresh._just_heated(now + timedelta(minutes=61))


async def test_a_hand_on_the_boiler_stops_the_extra_power(hass, cylinder):
    live = cylinder
    await live.wet(flow=40.0, ret=30.0)
    assert float(hass.states.get(CAP).state) == 100.0
    live.controls.boiler.data.manual_hold_active = True
    await live.wet(flow=40.0, ret=30.0)
    assert live.gentle.water_flow() is None and float(hass.states.get(CAP).state) == 60.0


async def test_evohome_away_during_hot_water_stops_everything(hass, cylinder):
    live = cylinder
    await live.wet(flow=40.0, ret=30.0)
    live.controls.boiler.data.passive_reason = "Evohome is away"
    await live.wet(flow=40.0, ret=30.0)
    assert live.gentle.status == "stood_down" and live.gentle.water_flow() is None
    assert live.sent(CAP) == [60.0]


async def test_a_target_that_is_only_a_stand_in_is_not_believed(hass, cylinder, monkeypatch):
    live = cylinder
    heater = "water_heater.cylinder"
    monkeypatch.setitem(live.controls.boiler._config, "cylinder_target_entity", heater)
    hass.states.async_set(heater, "on", {"temperature": 60.0})
    await live.controls.boiler.async_refresh()
    await live.wet()
    assert live.gentle.water.high
    hass.states.async_set(heater, "unavailable")
    await live.controls.boiler.async_refresh()
    live.tank(51.0)
    for _ in range(12):
        await over(live)
    assert live.controls.boiler.data.cylinder_target == 50.0  # what is configured
    assert live.gentle.water.going and live.gentle.water.goal == 60.0


async def test_hot_water_at_night_turns_the_radiators_down(hass, cylinder, freezer):
    live = cylinder
    freezer.move_to("2026-12-24 12:30:00+00:00")  # 04:30 in the tests' time zone
    air = hass.states.get("sensor.air")
    hass.states.async_set("sensor.air", air.state, air.attributes, force_update=True)
    await live.controls.rooms["study"].async_refresh()
    for _ in range(4):
        await live.look(60)
    assert live.gentle.status == "rest" and not live.gentle.steering
    assert await live.wet() == "hot_water"
    assert live.gentle.room_target("study") == (True, 16.0) and live.sent(CAP) == [100.0]
    live.tank(50.4)
    await live.wet()
    for _ in range(30):
        await over(live)
    assert live.gentle.status == "rest"
    assert float(hass.states.get(CAP).state) == 60.0
    assert not live.controls.rooms["study"].data.gentle


async def test_the_next_warm_up_counts_on_a_run_as_long_as_the_cylinder_is_cold(
    hass, cylinder, monkeypatch
):
    watch, now = cylinder.gentle, dt_util.utcnow()
    later = now + timedelta(hours=6)
    optimum = SimpleNamespace(next_charge=lambda _: (later, later + timedelta(minutes=99)))
    begins, ends = watch._next_charge(optimum, now)
    assert begins == later and 35 <= (ends - begins).total_seconds() / 60 <= 38
    await cylinder.wet()
    begins, ends = watch._next_charge(optimum, dt_util.utcnow())
    assert begins == watch.water.since and ends - begins < timedelta(minutes=40)
    # Over, but the conventional side still thinks it is on.
    watch.water = replace(watch.water, over_at=now)
    stale = SimpleNamespace(next_charge=lambda _: (now, now + timedelta(minutes=40)))
    assert watch._next_charge(stale, dt_util.utcnow()) is None
    assert watch._next_charge(optimum, dt_util.utcnow())[0] == later


async def test_hot_water_whose_valve_is_not_heard_to_open(hass, cylinder, monkeypatch):
    """26 Dec 2026: for 12 minutes the boiler heated the cylinder at the radiators' flow target."""
    live = cylinder
    room = live.controls.rooms["study"]
    warm = room.data.air_setpoint + 1.0
    hass.states.async_set("sensor.air", warm, {"unit_of_measurement": "°C"})
    await room.async_refresh()
    hass.states.async_set("sensor.hw", 0)
    assert await live.look(heating=False) == "idle"
    cutoff = {"water_heater_entity": "water_heater.radio", "cloud_entity": "water_heater.cloud"}
    monkeypatch.setitem(live.controls.heating.config, "dhw_cutoff", cutoff)
    # The radio still shows yesterday's state; Evohome's cloud has the hot water on.
    radio = {"mode": {"mode": "follow_schedule", "active": False}}
    hass.states.async_set("water_heater.radio", "auto", radio)

    def cloud(state, ends=60):
        ends = (dt_util.utcnow() + timedelta(minutes=ends)).isoformat()
        status = {"state_status": {"state": state, "mode": "FollowSchedule"}}
        status["setpoints"] = {"next_sp_from": ends}
        hass.states.async_set("water_heater.cloud", "auto", {"status": status})

    cloud("Off")
    boiler = live.controls.boiler
    # The flow target of a pause keeps the flame out, so only the call shows it.
    dry = {"water": False, "heating": False, "flame": False, "flow": 40.0, "ret": 30.0}
    for _ in range(12):
        await live.wet(**dry)
    await boiler.async_refresh()
    assert live.gentle.water is None and not boiler.data.dhw_active
    # An "on" left over from a period that has ended is not believed.
    cloud("On", ends=-1)
    for _ in range(8):
        await live.wet(**dry)
    assert live.gentle.water is None
    cloud("On")
    # Nor is the boiler's call taken for hot water with a radiator of ours being opened.
    rooms = live.gentle.state.rooms
    live.gentle.state = replace(live.gentle.state, rooms=replace(rooms, opened=("study",)))
    assert live.gentle._read_water(live.gentle.reading, dt_util.utcnow()).valve is False
    assert live.gentle._unheard is None
    live.gentle.state = replace(live.gentle.state, rooms=rooms)
    for _ in range(8):
        await live.wet(**dry)
    await boiler.async_refresh()
    assert live.gentle.status == "hot_water" and live.gentle.water.going
    assert boiler.data.dhw_active and boiler.data.dhw_source == "boiler_call"
    assert boiler.data.requested_target >= 65.0
    # Heard at last: the same run, with the time limit it had.
    ends_by = live.gentle.water.ends_by
    hass.states.async_set("sensor.hw", 100)
    await live.wet(flow=50.0, ret=40.0)
    await boiler.async_refresh()
    assert live.gentle.water.ends_by == ends_by and boiler.data.dhw_source == "relay"
    # And it is not taken as on once gentle heating has stopped looking.
    hass.states.async_set("sensor.hw", 0)
    for _ in range(8):
        await live.wet(**dry)
    assert live.gentle.water_unheard()
    live.freezer.tick(300)
    assert not live.gentle.water_unheard()


async def test_hot_water_settings_apply_in_the_middle_of_a_run(hass, cylinder):
    live = cylinder
    controls = live.controls
    await live.pause()
    await live.wet(flow=66.0, ret=54.0)
    assert live.sent(CAP) == [75.0]
    began = live.gentle.water.since

    async def save(section, **values):
        options = effective_config(live.entry)
        options[section] = {**options[section], **values}
        hass.config_entries.async_update_entry(live.entry, options=options)
        await hass.async_block_till_done()

    await save("gentle", water_power=100.0, water_return=54.0)
    assert live.entry.runtime_data.controls is controls
    await live.wet(flow=66.0, ret=54.0)
    assert live.sent(CAP) == [40.0] and live.gentle.water.since == began
    await save("gentle", water_power=60.0)
    await live.wet(flow=66.0, ret=54.0)
    assert live.gentle.water_flow() is None and live.gentle.status == "hot_water"
    # Any other option still means a reload.
    await save("gentle", aim_start=36.0)
    assert live.entry.runtime_data.controls is not controls


def test_which_changes_need_no_reload():
    old = {"gentle": {"mode": "on", "water_power": 60.0}, "dhw_schedule": {"enabled": True}}
    assert only_live_changed(old, {**old, "gentle": {"mode": "on", "water_power": 100.0}})
    assert only_live_changed(old, {**old, "gentle": {**old["gentle"], "water_return": 55.0}})
    assert only_live_changed(old, {**old, "gentle": {**old["gentle"], "water_finish": 70.0}})
    assert only_live_changed(old, {**old, "gentle": {**old["gentle"], "warm_finish": 42.0}})
    assert not only_live_changed(old, old)
    assert not only_live_changed(old, {**old, "gentle": {"mode": "off", "water_power": 100.0}})
    assert not only_live_changed(old, {"gentle": {"mode": "on", "water_power": 100.0}})
    assert not only_live_changed({}, old) and not only_live_changed(old, {})


# --- the limit in the boiler's memory ------------------------------------------------------

STORED = "number.stored"
PERCENT = {"unit_of_measurement": "%"}


@pytest.fixture
async def memory(hass, cylinder, monkeypatch):
    """The same, with a stored limit of 60 % that holds the other one down."""
    config = cylinder.controls.heating.config
    monkeypatch.setitem(config, "gentle", {**config["gentle"], "stored_cap_entity": STORED})
    hass.states.async_set(STORED, 60, PERCENT)
    cylinder.stored = lambda: float(hass.states.get(STORED).state)

    def kept():
        noted = cylinder.controls.settings.get("gentle_stored_limit")
        return noted and {k: noted[k] for k in NOTED}

    cylinder.kept = kept
    return cylinder


NOTED = {"entity": STORED, "back": 60.0, "to": 100.0}


async def test_the_stored_limit_is_raised_once_for_a_run_and_put_back(hass, memory):
    live = memory
    await live.pause()
    assert live.stored() == 60 and live.kept() is None
    await live.wet(flow=40.0, ret=30.0)
    assert live.stored() == 100 and live.kept() == NOTED
    assert live.gentle.report()["stored_limit"] == {**NOTED, "raised": True}
    for _ in range(12):
        await live.wet(flow=60.0, ret=45.0)
        assert not live.sent(STORED)
    # A radiator opens for a moment: normal power, sent all the time, but nothing is stored.
    for _ in range(12):
        await live.wet(heating=True, flow=60.0, ret=45.0)
        assert not live.sent(STORED) and float(hass.states.get(CAP).state) == 60
    hass.states.async_set(CAP, 100, PERCENT)  # lapsed: now only the stored one counts
    for _ in range(3):
        await live.wet(heating=True, flow=60.0, ret=45.0)
    assert float(hass.states.get(CAP).state) == 60
    await live.wet(flow=60.0, ret=45.0)
    assert float(hass.states.get(CAP).state) == 100 and not live.sent(STORED)
    live.tank(50.4)
    for _ in range(8):
        await over(live)
    assert live.gentle.water.over_at and live.stored() == 60
    # Noted a while longer: a command or a reading can be late.
    for _ in range(9):
        assert live.kept() == NOTED
        await over(live, 60)
        assert not live.sent(STORED)
    for _ in range(2):
        await over(live, 60)
    assert live.kept() is None and not live.gentle.stored.held


@pytest.mark.parametrize("how", ["shadow", "fault", "hold", "too_hot", "time"])
async def test_the_stored_limit_is_put_back_whatever_ends_it(hass, memory, how):
    live = memory
    await live.wet(flow=40.0, ret=30.0)
    assert live.stored() == 100
    flow = 40.0
    if how == "shadow":
        await live.controls.set_gentle_mode("shadow")
    elif how == "fault":
        live.gentle._failed("flow_far_above_target")
    elif how == "hold":
        await live.controls.set_mode("boiler", "hold")
    elif how == "too_hot":
        flow = 81.5
    else:
        live.freezer.move_to(live.gentle.water.ends_by)
    await live.wet(flow=flow, ret=30.0)
    assert live.stored() == 60
    for _ in range(12):
        await live.wet(60, flow=flow, ret=30.0)
        assert not live.sent(STORED)
    assert live.kept() is None


async def test_reloading_puts_it_back_at_once(hass, memory):
    await memory.wet(flow=40.0, ret=30.0)
    memory.calls.clear()
    await hass.config_entries.async_unload(memory.entry.entry_id)
    assert memory.stored() == 60 and memory.sent(STORED) == [60.0]


@pytest.mark.parametrize("mode", ["on", "off"])
async def test_a_crash_in_a_run_leaves_nothing_behind(hass, memory, monkeypatch, mode):
    """Home Assistant is gone with 100 % stored; the next start puts it back, gentle or not."""
    live = memory
    await live.wet(flow=40.0, ret=30.0)
    config = live.controls.heating.config
    monkeypatch.setitem(config, "gentle", {**config["gentle"], "mode": mode})
    fresh = type(live.gentle)(hass, live.controls)
    fresh.stored.restore(live.controls.settings.get("gentle_stored_limit"))
    live.controls.gentle = fresh
    fresh.start()
    assert fresh._timer
    fresh._tick(dt_util.utcnow())
    await hass.async_block_till_done()
    assert live.stored() == 60 and live.kept() == NOTED
    for _ in range(13):
        live.freezer.tick(60)
        fresh._tick(dt_util.utcnow())
        await hass.async_block_till_done()
    assert live.stored() == 60 and live.kept() is None
    assert bool(fresh._timer) is (mode == "on")
    fresh.stop()


async def test_a_stored_limit_set_by_hand_is_left_alone(hass, memory):
    live = memory
    await live.wet(flow=40.0, ret=30.0)
    await live.wet(flow=50.0, ret=35.0)
    hass.states.async_set(STORED, 80, PERCENT)
    for _ in range(10):
        await live.wet(flow=60.0, ret=45.0)
    assert live.stored() == 80 and live.kept() is None and not live.sent(STORED)


async def test_what_cannot_be_noted_is_not_raised(hass, memory, monkeypatch):
    async def fail(verify=()):
        return False

    monkeypatch.setattr(memory.controls.settings, "async_save", fail)
    for _ in range(3):
        await memory.wet(flow=40.0, ret=30.0)
        assert not memory.sent(STORED)
    assert memory.stored() == 60 and not memory.gentle.stored.held


async def test_a_stored_limit_that_stays_up_is_tried_again_and_told(hass, memory):
    live = memory
    await live.wet(flow=40.0, ret=30.0)
    sent = []

    async def lost(call):
        if call.data["entity_id"] == STORED:
            sent.append(call.data["value"])
        else:
            hass.states.async_set(call.data["entity_id"], call.data["value"], PERCENT)

    hass.services.async_register("number", "set_value", lost)
    await live.controls.set_gentle_mode("shadow")
    issue = (DOMAIN, "gentle_stored_limit")
    for _ in range(30):
        await live.wet(60)
    assert set(sent) == {60.0} and 4 <= len(sent) <= 8
    assert issue in ir.async_get(hass).issues and live.kept() == NOTED
    hass.states.async_set(STORED, 60, PERCENT)
    await live.wet()
    assert issue not in ir.async_get(hass).issues
    for _ in range(11):
        await live.wet(60)
    assert live.kept() is None and len(sent) <= 8


async def test_an_old_reading_in_a_run_is_not_taken_for_someone(hass, memory):
    """100 seen, then 60 once: forgotten, it would have stayed at 100 for good."""
    live = memory
    await live.wet(flow=40.0, ret=30.0)
    await live.wet(flow=50.0, ret=35.0)
    hass.states.async_set(STORED, 60, PERCENT)
    for _ in range(8):
        await live.wet(flow=60.0, ret=45.0)
    assert live.kept() == NOTED and not live.sent(STORED)
    hass.states.async_set(STORED, 100, PERCENT)
    await live.controls.set_gentle_mode("shadow")
    await live.wet()
    assert live.stored() == 60


async def test_a_raise_that_arrives_after_it_was_put_back_does_not_stay(hass, memory):
    live = memory
    await live.wet(flow=40.0, ret=30.0)
    await live.controls.set_gentle_mode("shadow")
    for _ in range(5):
        await live.wet(60)
    assert live.stored() == 60
    hass.states.async_set(STORED, 100, PERCENT)
    await live.wet()
    assert live.stored() == 60 and live.kept() == NOTED


async def test_a_value_set_while_home_assistant_was_away_is_left_alone(hass, memory):
    live = memory
    await live.wet(flow=40.0, ret=30.0)
    noted = live.controls.settings.get("gentle_stored_limit")
    hass.states.async_set(STORED, 80, PERCENT)
    fresh = type(live.gentle)(hass, live.controls)
    fresh.stored.restore(noted)
    live.controls.gentle = fresh
    fresh._timer, live.calls[:] = lambda: None, []
    await fresh.stored.hand_back()
    for _ in range(6):
        live.freezer.tick(10)
        fresh._tick(dt_util.utcnow())
        await hass.async_block_till_done()
    assert live.stored() == 80 and live.kept() is None and not live.sent(STORED)


async def test_a_value_set_soon_after_a_run_survives_the_next(hass, memory):
    live = memory
    await live.wet(flow=40.0, ret=30.0)
    await live.wet(flow=40.0, ret=30.0)
    live.tank(50.4)
    for _ in range(12):
        await over(live)
    assert live.stored() == 60 and live.kept() == NOTED
    hass.states.async_set(STORED, 80, PERCENT)
    live.tank(20.0)
    live.gentle.water = None
    for _ in range(8):
        await live.wet(flow=40.0, ret=30.0)
        assert live.stored() == 80 and not live.sent(STORED)
    assert live.gentle.water_flow() and live.kept() is None


async def test_a_run_that_stops_and_starts_does_not_wear_the_memory(hass, memory):
    """The hot water valve heard off and on again, and radiators that stay open for long."""
    live, writes = memory, 0
    for _ in range(6):
        for water, heating in ((True, False), (False, False), (True, True)):
            for _ in range(7):
                await live.wet(
                    60 if heating else 10, flow=50.0, ret=35.0, water=water, heating=heating
                )
                writes += len(live.sent(STORED))
    assert live.stored() == 60 and 2 <= writes <= 5


async def test_an_open_radiator_gets_the_stored_limit_put_back(hass, memory):
    live = memory
    await live.wet(flow=40.0, ret=30.0)
    for n in range(8):
        assert live.stored() == (100 if n < 6 else 60)
        await live.wet(60, heating=True, flow=60.0, ret=45.0)


async def test_a_limit_as_high_already_and_no_entity_mean_no_writing(hass, memory):
    hass.states.async_set(STORED, 100, PERCENT)
    await memory.wet(flow=40.0, ret=30.0)
    assert memory.gentle.water_flow() and not memory.sent(STORED) and memory.kept() is None


@pytest.mark.parametrize("goal", [50.0, 60.0])
async def test_a_cold_room_does_not_hold_back_a_run(hass, memory, monkeypatch, goal):
    """27 Dec 2026: three rooms a degree short kept 75 C and full power from the whole run."""
    live = memory
    room = live.controls.rooms["study"]
    hass.states.async_set("sensor.air", room.data.air_setpoint - 1.6, {"unit_of_measurement": "°C"})
    await room.async_refresh()
    monkeypatch.setitem(live.controls.boiler._config, "dhw_target", goal)
    await live.controls.boiler.async_refresh()
    for _ in range(2):
        await live.wet(flow=40.0, ret=30.0)
    assert live.gentle.water.high is (goal > 55) and not live.gentle.state.rooms.spared
    assert live.gentle.water_flow() == 75.0 and live.stored() == 100


# --- the stored limit by itself --------------------------------------------------------------


class Memory:
    """A StoredLimit, what it saved and sent, and a boiler that does as it is told."""

    def __init__(self, hass, freezer):
        self.hass, self.freezer = hass, freezer
        self.want, self.sent, self.noted, self.disk = 100.0, [], [], True
        self.run = dt_util.utcnow()
        self.fresh()
        hass.states.async_set(STORED, 60, PERCENT)
        hass.states.async_set("number.other", 60, PERCENT)
        hass.services.async_register("number", "set_value", self.set)

    def fresh(self):
        self.limit = StoredLimit(self.hass, lambda: True, self.save, lambda *a: 0, lambda h: 0)
        if self.noted:
            self.limit.restore(self.noted[-1])

    async def save(self, held):
        self.noted.append(held)
        if isinstance(self.disk, BaseException):
            raise self.disk
        return self.disk

    async def set(self, call):
        self.sent.append((call.data["entity_id"], call.data["value"]))
        self.hass.states.async_set(call.data["entity_id"], call.data["value"], PERCENT)

    async def look(self, times=1, seconds=10, entity=STORED):
        for _ in range(times):
            self.freezer.tick(seconds)
            await self.limit.follow(entity, lambda: self.want, self.run)
        return float(self.hass.states.get(STORED).state)


async def test_another_entity_or_limit_waits_until_the_first_is_back(hass, freezer):
    m = Memory(hass, freezer)
    assert await m.look() == 100
    m.want = None
    assert await m.look(5) == 60
    m.want, m.run = 80.0, dt_util.utcnow()
    await m.look(10, 30, "number.other")
    assert m.sent == [(STORED, 100), (STORED, 60)]
    await m.look(20, 30, "number.other")
    assert m.sent[2:] == [("number.other", 80)] and m.noted[-1]["back"] == 60


async def test_a_late_raise_just_before_stopping_is_put_back(hass, freezer):
    m = Memory(hass, freezer)
    await m.look()
    m.want = None
    await m.look(5)
    await m.limit.hand_back()
    assert m.sent == [(STORED, 100), (STORED, 60)]  # it is back: nothing to send
    hass.states.async_set(STORED, 100, PERCENT)
    await m.limit.hand_back()
    assert m.sent[-1] == (STORED, 60) and len(m.sent) == 3


async def test_a_cancelled_save_raises_nothing(hass, freezer):
    m = Memory(hass, freezer)
    m.disk = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await m.look()
    assert not m.sent and not m.limit.held
    m.disk = False
    assert await m.look(3) == 60 and not m.sent


async def test_restarts_do_not_give_a_run_more_raises(hass, freezer):
    m = Memory(hass, freezer)
    for _ in range(5):
        m.want = 100.0
        await m.look(3)
        m.fresh()
        m.want = None  # until its readings are in
        await m.look(3)
    assert [v for _, v in m.sent].count(100) == 2
    assert hass.states.get(STORED).state == "60.0"


@pytest.mark.parametrize("lost", [True, False])
async def test_less_power_asked_for_is_never_followed_by_the_old_raise(hass, freezer, lost):
    m = Memory(hass, freezer)
    if lost:
        hass.services.async_register("number", "set_value", lambda call: None)
    await m.look()
    hass.services.async_register("number", "set_value", m.set)
    m.sent.clear()
    m.want = 80.0
    await m.look(12)
    assert m.sent == [(STORED, 60)]
    assert await m.look(12, 60) == 80  # once that is surely over
    assert m.sent == [(STORED, 60), (STORED, 80)]


@pytest.fixture
async def morning(hass, memory, monkeypatch):
    """Two hours before the study, a main room here, is to be 3 K warmer; all is cold."""
    config, watch = memory.controls.heating.config, memory.gentle
    monkeypatch.setitem(config, "gentle", {**config["gentle"], "cold_power": 100.0})
    real, rise, memory.air = watch._rooms, dt_util.utcnow() + timedelta(hours=2), 17.0

    def rooms(cfg, now):
        due = {"next_at": rise, "scheduled": 17.0, "next_scheduled": 20.0, "target": 17.0}
        after = {"next_at": None, "scheduled": 20.0, "next_scheduled": None, "target": 20.0}
        kw = {"air": memory.air, "zone": memory.air, "early": False, "main": True}
        return [replace(r, **kw, **(due if now < rise else after)) for r in real(cfg, now)]

    monkeypatch.setattr(watch, "_rooms", rooms)
    monkeypatch.setattr(type(watch), "_next_charge", lambda *_: None)
    memory.rooms = rooms
    watch.last_burn_at = dt_util.utcnow() - timedelta(hours=8)
    return memory


async def test_a_warm_up_from_cold_gets_full_power_and_the_stored_limit(hass, morning):
    live = morning
    assert await live.look(flow=26.0, ret=25.0) == "burn"
    assert live.sent(CAP) == [100.0] and live.sent(FLOW) == [67.0]
    assert live.stored() == 100 and live.kept() == NOTED
    assert live.gentle.report()["warm_up_power"] == "on"
    for _ in range(6):
        await live.look(flame=True, power=95.0, flow=50.0, ret=38.0)
        assert not live.sent(STORED)
    # The room is there: ordinary power at once, and the stored limit a few minutes later.
    live.air = 20.0
    for _ in range(20):
        await live.look(flame=live.gentle.status == "burn", power=31.0, flow=60.0, ret=50.0)
    assert live.gentle.report()["warm_up_power"] == "rooms_there"
    assert live.gentle.status == "pause" and float(hass.states.get(CAP).state) == 31
    for _ in range(35):
        await live.look(flow=40.0, ret=39.0)
    assert live.stored() == 60


async def test_hot_water_hands_the_raised_limit_to_the_warm_up(hass, morning):
    live = morning
    for _ in range(3):
        await live.wet(flow=40.0, ret=30.0)
    assert live.gentle.status == "hot_water" and live.stored() == 100
    live.tank(50.4)
    writes = []
    for _ in range(12):
        if live.gentle.status == "hot_water":
            await over(live)
        else:
            lit = live.gentle.status == "burn"
            await live.look(water=True, flame=lit, power=90.0 * lit, flow=45.0, ret=35.0)
        writes += live.sent(STORED)
    assert live.gentle.status == "burn" and live.gentle.report()["warm_up_power"] == "on"
    assert writes == [] and live.stored() == 100


@pytest.mark.parametrize("how", ["fault", "shadow", "unload"])
async def test_the_stored_limit_is_put_back_when_a_warm_up_is_cut_short(hass, morning, how):
    live = morning
    await live.look(flow=26.0, ret=25.0)
    assert live.stored() == 100
    if how == "unload":
        await hass.config_entries.async_unload(live.entry.entry_id)
    elif how == "fault":
        live.gentle._failed("flow_far_above_target")
    else:
        await live.controls.set_gentle_mode("shadow")
    if how != "unload":
        await live.look(flow=45.0, ret=35.0)
    assert live.stored() == 60


async def test_a_warm_up_goes_on_after_a_crash_as_the_same_one(hass, morning, monkeypatch):
    """With nothing but what was saved, and no second lot of writes to the boiler's memory."""
    live = morning
    await live.look(flow=26.0, ret=25.0)
    await live.look(flame=True, power=95.0, flow=40.0, ret=30.0)
    began, settings = live.gentle.cold_at, live.controls.settings
    assert began is not None and live.stored() == 100
    fresh = type(live.gentle)(hass, live.controls)
    fresh.restore(settings.get("gentle_memory"))
    fresh.stored.restore(settings.get("gentle_stored_limit"))
    fresh.set_mode("active")
    monkeypatch.setattr(fresh, "_rooms", live.rooms)
    live.controls.gentle = fresh
    fresh.start()
    assert await live.look(300, flow=45.0, ret=35.0) == "burn"
    await live.look(flame=True, power=90.0, flow=46.0, ret=35.0)
    assert fresh.report()["warm_up_power"] == "on" and fresh.plan.cap > 60
    assert fresh.cold_at == began and live.stored() == 100
    assert settings.get("gentle_stored_limit")["raises"] == 2
    # A second crash: it may not be raised a third time.
    again = type(live.gentle)(hass, live.controls)
    again.restore(settings.get("gentle_memory"))
    again.stored.restore(settings.get("gentle_stored_limit"))
    fresh.stop()
    again.set_mode("active")
    monkeypatch.setattr(again, "_rooms", live.rooms)
    live.controls.gentle = again
    again.start()
    for _ in range(40):
        await live.look(flame=again.status == "burn", power=60.0, flow=45.0, ret=35.0)
    assert again.report()["warm_up_power"] == "on" and live.stored() == 60
    again.stop()


async def warm_after_water(live):
    for _ in range(3):
        await live.wet(flow=40.0, ret=30.0)
    live.tank(50.4)
    for _ in range(12):
        if live.gentle.status == "hot_water":
            await over(live)
        else:
            lit = live.gentle.status == "burn"
            await live.look(water=True, flame=lit, power=90.0 * lit, flow=45.0, ret=35.0)
    assert live.gentle.status == "burn" and live.stored() == 100 and live.gentle.water


# Near its ceiling a warm-up needs little power, well under it all of it.
LITTLE, ALL = {"flow": 63.0, "ret": 53.5}, {"flow": 45.0, "ret": 35.0}


async def test_a_limit_set_by_hand_in_a_warm_up_after_hot_water_stays(hass, morning):
    live = morning
    await warm_after_water(live)
    hass.states.async_set(STORED, 80, PERCENT)
    for turn in (ALL, LITTLE, ALL):
        for _ in range(10):
            await live.look(flame=True, power=60.0, **turn)
            assert live.stored() == 80 and not live.sent(STORED)
        assert live.gentle._warm_power() is (turn is ALL)


async def test_a_warm_up_whose_power_goes_up_and_down_raises_the_limit_twice(hass, morning):
    """At the most, after the one for the hot water before it: that memory wears."""
    live, writes = morning, []
    await warm_after_water(live)
    for turn in (LITTLE, ALL) * 4:
        for _ in range(22):
            await live.look(20, flame=True, power=live.gentle.plan.cap, **turn)
            writes += live.sent(STORED)
        assert live.gentle.status == "burn" and live.gentle._warm_power() is (turn is ALL)
    assert writes == [60, 100, 60, 100, 60]  # and the third time it needs it, no more


async def test_a_warm_up_without_its_readings_lets_the_stored_limit_go(hass, morning):
    live = morning
    await live.look(flow=26.0, ret=25.0)
    assert live.gentle._warm_power()
    await live.look(flame=True, power=95.0, flow=40.0, ret=None)
    assert live.gentle.status == "burn" and not live.gentle._warm_power()
    assert live.sent(CAP)[-1] == 31.0
