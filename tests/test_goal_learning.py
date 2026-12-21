"""Warm-ups learnt from the room's own goal, and how learnt leads survive a changed model."""

import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from homeassistant.core import State

from custom_components.home_heating_optimisation.analytics.analyzer import compute_analytics
from custom_components.home_heating_optimisation.analytics.observations import snapshot, wanted
from custom_components.home_heating_optimisation.analytics.sampling import should_capture
from custom_components.home_heating_optimisation.observations import control_goals, make_snapshot
from custom_components.home_heating_optimisation.optimum import learning
from custom_components.home_heating_optimisation.optimum.learning import (
    build_fit,
    fit_all,
    usable_events,
    warmup_events,
)
from custom_components.home_heating_optimisation.optimum.preheat import (
    PreheatPlan,
    avoid_charge,
    carried_lead,
    heats_before_charge,
)
from custom_components.home_heating_optimisation.optimum.scoring import rolling, score_start
from tests.control.test_runtime import controlled as controlled  # noqa: F401 - fixture
from tests.test_optimum_model import BASE, DAY, PARAMS, event, point, replay, warmup
from tests.test_optimum_model import at as minute_at
from tests.test_preheat_runtime import SWITCH, ready

NOW = datetime(2026, 9, 20, 7, 0, tzinfo=timezone.utc)


def with_goal(points, goal, schedule=None, preheat=None):
    """The same observations with the room's own goal recorded: functions of the minute."""
    for p in points:
        m = (p["time"] - BASE.timestamp()) / 60
        p["zones"]["z"].update(
            goal=goal(m),
            schedule=(schedule or goal)(m),
            preheat=bool(preheat and preheat(m)),
        )
    return points


# -- the goal, not the pushed setpoint -----------------------------------------------


def test_a_warmup_is_measured_against_the_goal_not_the_pushed_setpoint():
    # The zone is pushed 1 K over the 21.0 goal, and its thermostat reads 1 K high besides.
    points = warmup(60, 18.0, 21.0, 90)
    for p in points:
        p["zones"]["z"]["target"] += 2.0 if p["zones"]["z"]["target"] > 20 else 0
    assert warmup_events(points, "z", 0.3) == []  # the setpoint is never reached
    [found] = warmup_events(with_goal(points, lambda m: 21.0 if m >= 60 else 16.0), "z", 0.3)
    assert found["goal"] == 21.0 and found["deficit"] == 3.0 and found["basis"] == "goal"
    assert 80 <= found["minutes"] <= 90


def test_a_push_that_ends_is_not_the_end_of_the_warmup_or_a_new_one():
    points = warmup(60, 18.0, 21.0, 90)
    for p in points:
        m = (p["time"] - BASE.timestamp()) / 60
        if 60 <= m < 80 or 100 <= m < 120:
            p["zones"]["z"]["target"] = 22.0
    assert warmup_events(points, "z", 0.3) == []
    found = warmup_events(with_goal(points, lambda m: 21.0 if m >= 60 else 16.0), "z", 0.3)
    assert len(found) == 1 and 80 <= found[0]["minutes"] <= 90


def test_a_goal_rise_counts_only_from_a_schedule_step_or_a_preheat_start():
    def points():
        return warmup(60, 18.0, 21.0, 90)

    def goal(m):
        return 21.0 if m >= 60 else 16.0

    # The schedule was at 21 throughout: a window setback ending, or someone returning.
    assert warmup_events(with_goal(points(), goal, lambda m: 21.0), "z", 0.3) == []
    preheated = with_goal(points(), goal, lambda m: 16.0, lambda m: m >= 60)
    assert len(warmup_events(preheated, "z", 0.3)) == 1


def test_the_two_bases_never_mix_in_one_warmup_but_a_sensor_catching_up_is_passed_over():
    def goal(m):
        return 21.0 if m >= 60 else 16.0

    # HHO let go of the room for half an hour in the middle: not one warm-up.
    points = with_goal(warmup(60, 18.0, 21.0, 90), goal)
    for p in points:
        if 80 <= (p["time"] - BASE.timestamp()) / 60 <= 110:
            del p["zones"]["z"]["goal"]
    assert warmup_events(points, "z", 0.3) == []
    # Two readings without it, as after a reload, change nothing.
    points = with_goal(warmup(60, 18.0, 21.0, 90), goal)
    for p in points:
        if 80 <= (p["time"] - BASE.timestamp()) / 60 <= 85:
            del p["zones"]["z"]["goal"]
    assert len(warmup_events(points, "z", 0.3)) == 1


# -- fragments -------------------------------------------------------------------------


def test_a_rise_soon_after_a_gap_is_a_fragment():
    steady = [point(m, 18.0, 16.0) for m in range(-120, -60, 5)]
    late = warmup(60, 18.0, 21.0, 90)
    assert len(warmup_events(steady + late, "z", 0.3)) == 1  # 40 steady minutes after the gap
    restarted = [p for p in late if p["time"] >= late[0]["time"] + 25 * 60]
    assert len(warmup_events(restarted, "z", 0.3)) == 1  # the start of the history is no gap
    assert warmup_events(steady + restarted, "z", 0.3) == []
    # The mark a shutdown leaves is a gap too, however short the restart.
    marker = {**late[5], "time": late[5]["time"] - 60, "zones": {}, "context": {}}
    assert warmup_events([*late[:5], marker, *late[5:]], "z", 0.3) == []


def test_implausible_stored_events_stay_stored_but_out_of_the_fit():
    good = [event(d, 2.0, 60) for d in range(4)]
    blips = [event(d + 0.5, 1.0, 1.0) for d in range(4)]
    assert usable_events(blips + good) == good
    fits, kept = fit_all([], ["z"], PARAMS, {"z": blips + good}, BASE.timestamp() + 5 * DAY)
    assert fits["z"].events == 4 and len(kept["z"]) == 8
    # A quick warm-up measured against the room's own goal is believed.
    quick = {**event(0, 0.5, 5.0), "basis": "goal"}
    assert usable_events([quick]) == [quick]


def test_enough_goal_events_replace_the_setpoint_ones():
    old = [event(d, 2.0, 20) for d in range(6)]
    new = [{**event(10 + d, 2.0, 80), "basis": "goal"} for d in range(4)]
    assert usable_events(old + new[:3]) == old + new[:3]
    assert usable_events(old + new) == new


def test_a_fit_from_old_warmups_only_is_low_confidence():
    events = [event(d, 2.0, 60) for d in range(8)]
    assert build_fit(events, [], PARAMS, BASE.timestamp() + 9 * DAY).confidence != "low"
    stale = build_fit(events, [], PARAMS, BASE.timestamp() + 60 * DAY)
    assert stale.confidence == "low" and stale.model is not None


def test_one_rooms_failure_does_not_cost_the_others_their_fit(monkeypatch):
    original = learning.fit_room

    def fit_room(observations, zone, *args):
        if zone == "bad":
            raise ValueError("bad data")
        return original(observations, zone, *args)

    monkeypatch.setattr(learning, "fit_room", fit_room)
    stored = {"bad": [event(0, 2.0, 60)], "z": [event(d, 2.0, 60) for d in range(4)]}
    fits, kept = fit_all([], ["bad", "z"], PARAMS, stored, BASE.timestamp() + 5 * DAY)
    assert set(fits) == set(kept) == {"z"}


# -- a learnt lead when the model changes ------------------------------------------------


@pytest.mark.parametrize(
    ("bias", "now", "then", "expected"),
    [
        (10.0, 60.0, 60.0, 10.0),  # the same model: nothing changes
        (30.0, 90.0, 60.0, 0.0),  # the model has caught up: the lead is not added again
        (30.0, 75.0, 60.0, 15.0),  # part of the way
        (30.0, 40.0, 60.0, 50.0),  # a quicker model does not start the room later at a stroke
        (0.0, 120.0, 60.0, -40.0),  # a much slower one: twenty minutes earlier at most
        (-10.0, 60.0, 60.0, -10.0),
        (-10.0, 75.0, 60.0, -10.0),  # room that starts late keeps doing so, on the new pace
        (50.0, 20.0, 60.0, 60.0),  # within the range learning keeps to
    ],
)
def test_carried_lead(bias, now, then, expected):
    assert carried_lead(bias, now, then) == expected


def test_a_carried_lead_passes_over_to_the_new_model_by_shares():
    # 90 minutes were right: 60 from the old model and 30 learnt. Today's model says 80.
    assert carried_lead(30.0, 80.0, 60.0, 0.0) == 10.0
    assert carried_lead(20.0, 80.0, 60.0, 0.5) == 10.0
    assert carried_lead(10.0, 80.0, 60.0, 1.0) == 10.0


async def upgraded(hass, controlled, freezer, lead):  # noqa: F811
    """A planner that has learnt ``lead`` on top of its present model."""
    heating, controls, _ = await ready(hass, controlled, freezer, "active")
    optimum = heating.optimum
    plan = optimum.plans.pop("study")
    optimum.lead_bias = {optimum._lead_key("study", SWITCH): lead}
    optimum.models_before = {"study": optimum.fits["study"].model}
    optimum.events["study"] = goal_events(4)
    return heating, optimum, plan


def goal_events(count):
    start = SWITCH.timestamp() - 86400
    return [
        {"start": start - n, "deficit": 3.0, "minutes": 75.0, "basis": "goal"} for n in range(count)
    ]


async def test_the_handover_waits_for_a_model_measured_against_the_goal(
    hass,
    controlled,  # noqa: F811
    freezer,
):
    """Otherwise it is over just as the model changes, and the lead is counted twice."""
    heating, optimum, _ = await upgraded(hass, controlled, freezer, 30.0)
    key = optimum._lead_key("study", SWITCH)
    optimum.events["study"] = goal_events(3)
    ran = []
    for day in range(6):
        if day == 4:  # the fit now rests on the goal, and needs longer
            optimum.events["study"] = goal_events(4)
            fit = optimum.fits["study"]
            slower = replace(fit.model, minutes_per_k=fit.model.minutes_per_k * 1.2)
            optimum.fits["study"] = replace(fit, model=slower)
        optimum.plans.pop("study", None)
        await optimum.step()
        plan = optimum.plans["study"]
        ran.append(plan.start_at)
        good = {"method": "nearest", "value": plan.goal}
        done = replace(
            plan, key=plan.key + day + 1, started=True, switch_temp=plan.goal, capture=good
        )
        optimum._learn_lead("study", done)  # on time every day
        assert optimum.handover.get(key, 0.0) == (0.0 if day < 4 else 0.25 * (day - 3))
    assert max(abs((start - ran[0]).total_seconds()) for start in ran) <= 60
    # A lead set by hand before then still has the change ahead of it.
    optimum.events["study"] = []
    optimum.set_lead("study", key.split("|")[1], 24)
    assert optimum.handover[key] == 0.0 and optimum.lead_bias[key] == 24.0
    heating.analytics = None


async def test_a_slower_model_does_not_add_to_the_lead_that_made_up_for_it(
    hass,
    controlled,  # noqa: F811
    freezer,
):
    heating, optimum, plan = await upgraded(hass, controlled, freezer, 15.0)
    await optimum.step()
    before = optimum.plans.pop("study")
    assert before.lead_bias_minutes == 15.0
    fit = optimum.fits["study"]
    slower = replace(fit.model, minutes_per_k=fit.model.minutes_per_k * 1.2)
    optimum.fits["study"] = replace(fit, model=slower)
    await optimum.step()
    after = optimum.plans["study"]
    assert after.lead_bias_minutes < 15.0 and after.learnt_bias_minutes == 15.0
    assert abs((after.start_at - before.start_at).total_seconds()) <= 60
    # What this one teaches is taken from the lead it ran with, on today's model.
    short = after.goal - 0.6
    done = replace(
        after, started=True, switch_temp=short, capture={"method": "nearest", "value": short}
    )
    learnt = optimum._learn_lead("study", done)
    assert learnt["lead_error_minutes"] > 0
    # Four such arrivals hand over to today's model; each keeps the start this one had, plus
    # what it taught.
    key = optimum._lead_key("study", SWITCH)
    assert optimum.handover == {key: 0.25}
    del optimum.plans["study"]
    await optimum.step()
    again = optimum.plans["study"]
    earlier = (after.start_at - again.start_at).total_seconds() / 60
    assert earlier == pytest.approx(min(20, learnt["lead_error_minutes"] / 2), abs=0.2)
    optimum.handover[key] = 1.0
    del optimum.plans["study"]
    await optimum.step()
    done = optimum.plans["study"]
    assert done.lead_bias_minutes == optimum.lead_bias[key] and done.model_minutes_then is None
    heating.analytics = None


async def test_a_quicker_model_does_not_start_the_room_later_at_a_stroke(
    hass,
    controlled,  # noqa: F811
    freezer,
):
    heating, optimum, plan = await upgraded(hass, controlled, freezer, 0.0)
    fit = optimum.fits["study"]
    quicker = replace(fit.model, minutes_per_k=fit.model.minutes_per_k / 2)
    optimum.fits["study"] = replace(fit, model=quicker)
    await optimum.step()
    assert abs((optimum.plans["study"].start_at - plan.start_at).total_seconds()) <= 60
    # A lead set by hand is meant on top of today's plan.
    optimum.set_lead("study", optimum._lead_key("study", SWITCH).split("|")[1], 0)
    del optimum.plans["study"]
    await optimum.step()
    assert optimum.plans["study"].start_at > plan.start_at + timedelta(minutes=10)
    assert optimum.plans["study"].lead_bias_minutes == 0
    heating.analytics = None


async def test_an_older_store_ties_its_leads_to_the_model_beside_them(hass, controlled, freezer):  # noqa: F811
    heating, _, _ = await ready(hass, controlled, freezer, "active")
    optimum = heating.optimum
    document = json.loads(json.dumps(optimum._document()))
    del document["models_before"], document["handover"]
    document["lead_bias"] = {"study|07:00": 12.0}
    # A later version's extra field must not cost the room its learning, nor another
    # section's fault the rest.
    document["fits"]["study"]["added_later"] = 1
    document["fits"]["study"]["model"]["added_later"] = 1
    document["scores"] = 7
    again = type(optimum)(hass, optimum.entry, heating)

    async def load():
        return document

    again._store.async_load = load
    await again.initialise()
    model = optimum.fits["study"].model
    assert again.fits["study"].model == model and again.lead_bias == {"study|07:00": 12.0}
    assert again.events == optimum.events and again.plans.keys() == optimum.plans.keys()
    assert again.models_before == {"study": model} and again.handover == {}
    # Written back, and read by the next start, the tie is kept as the room's model moves on.
    again.handover = {"study|07:00": 0.5}
    document.update(json.loads(json.dumps(again._document())))
    document["fits"]["study"]["model"]["minutes_per_k"] = 99.0
    third = type(optimum)(hass, optimum.entry, heating)
    third._store.async_load = load
    await third.initialise()
    assert third.models_before == {"study": model} and third.handover == {"study|07:00": 0.5}
    assert third.fits["study"].model.minutes_per_k == 99.0
    heating.analytics = None


async def test_one_rooms_failure_leaves_the_other_plans(hass, controlled, freezer, monkeypatch):  # noqa: F811
    heating, controls, _ = await ready(hass, controlled, freezer, "active")
    optimum = heating.optimum
    del optimum.plans["study"]
    original = optimum._room

    def room(now, room_id, *args):
        if room_id == "bad":
            raise ValueError("bad room")
        return original(now, room_id, *args)

    monkeypatch.setattr(optimum, "_room", room)
    study = controls.rooms["study"]
    monkeypatch.setattr(controls, "rooms", {"bad": study, "study": study})
    await optimum.step()
    assert "study" in optimum.plans and optimum.last_error == "bad: ValueError: bad room"
    monkeypatch.setattr(controls, "rooms", {"study": study})
    await optimum.step()
    assert optimum.last_error is None
    heating.analytics = None


# -- a hot water charge on the way ----------------------------------------------------------


def test_a_long_preheat_starts_on_time_when_it_can_heat_before_the_charge():
    begin = SWITCH - timedelta(minutes=150)
    charge = begin + timedelta(minutes=60)
    # Sixty minutes, twenty of them dead time: worth having. The charge may cost its length.
    assert avoid_charge(begin, SWITCH, 150, charge, 40, 20) == (begin, 40)
    assert heats_before_charge(begin, SWITCH, charge, 20)
    # Dead time leaves less than half an hour of heat: past the charge, as before.
    moved, _ = avoid_charge(begin, SWITCH, 150, charge, 40, 40)
    assert moved == charge + timedelta(minutes=40)
    assert not heats_before_charge(begin, SWITCH, SWITCH + timedelta(minutes=5), 20)


async def test_a_preheat_ahead_of_a_charge_teaches_nothing(hass, controlled, freezer):  # noqa: F811
    charge = {"next_sp_state": "On", "next_sp_from": (SWITCH - timedelta(minutes=5)).isoformat()}
    hass.states.async_set("water_heater.cloud", "heat", {"status": {"setpoints": charge}})
    heating, controls, _ = await ready(
        hass, controlled, freezer, "active", dhw_cutoff={"cloud_entity": "water_heater.cloud"}
    )
    optimum = heating.optimum
    plan = optimum.plans["study"]
    assert plan.charge_ahead and plan.start_at < SWITCH - timedelta(minutes=35)
    from custom_components.home_heating_optimisation.optimum.preheat import held_back
    from tests.test_preheat_runtime import refresh

    freezer.move_to(plan.start_at + timedelta(minutes=1))
    await refresh(hass, controls)
    started = optimum.plans["study"]
    assert started.started and started.start_reason == "before_charge" and held_back(started)
    assert PreheatPlan.from_dict(json.loads(json.dumps(started.to_dict()))) == started
    heating.analytics = None


# -- scoring -----------------------------------------------------------------------------------


def test_a_warmup_hho_started_is_scored_even_when_the_room_was_ready():
    def temp(m):
        return min(19.3, 18.0 + max(0, m + 60) * 0.025)

    begin = minute_at(-60)
    record = replay(temp, lambda m: 19.3 if m >= -60 else 18.0, hho_commanded=begin)
    score = score_start(record)
    assert score["outcome"] == "scored" and score["model_error_min"] is not None
    assert score["evohome_lateness_min"] < 0
    figures = rolling([score])
    assert figures["scored"] == 1 and figures["median_hho_lateness_min"] < 0
    assert figures["median_evohome_lateness_min"] is None


# -- where the goal comes from -------------------------------------------------------------------


def room(state="active", mode="active", **data):
    base = dict(
        state=state,
        preheating=False,
        preheat_setpoint=21.0,
        air_setpoint=20.0,
        zone_setpoint=19.6,
        sensor_offset_k=0.8,
        schedule_setpoint=19.5,
    )
    return SimpleNamespace(mode=mode, data=SimpleNamespace(**{**base, **data}))


@pytest.mark.parametrize(
    ("controller", "goal"),
    [
        (room(), 20.0),
        (room("preheat", preheating=True), 21.0),
        (room("preheat"), 20.4),
        (room("manual"), 20.4),
        (room("window_open"), 20.4),
        (room("outside_window"), 20.4),
        (room("no_data"), None),
        (room("manual", zone_setpoint=None), None),
        (room("active", mode="shadow"), None),
        (SimpleNamespace(mode="active", data=None), None),
    ],
)
def test_the_goal_of_a_controlled_room(controller, goal):
    found = control_goals(SimpleNamespace(rooms={"study": controller})).get("study")
    assert (found or {}).get("air_goal") == goal


def test_no_controls_no_goals():
    assert control_goals(None) == {}


def test_the_deficit_follows_the_goal_not_the_zone_setpoint(config):
    states = {
        "climate.study": State(
            "climate.study",
            "auto",
            {"temperature": 22, "current_temperature": 19},
            last_reported=NOW,
        )
    }
    goals = {"study": {"air_goal": 20.0, "schedule_setpoint": 20.0, "preheating": False}}
    assert make_snapshot(states, config, NOW, "°C", goals).rooms[0].deficit == 1.0
    assert make_snapshot(states, config, NOW, "°C").rooms[0].deficit == 3.0


async def test_the_deficit_sensor_carries_the_goal_and_the_history_records_it(
    hass,
    controlled,  # noqa: F811
    freezer,
):
    heating, controls, _ = await ready(hass, controlled, freezer, "active")
    data = controls.rooms["study"].data
    data.state, data.air_setpoint, data.sensor_offset_k = "active", 19.0, 0.5
    heating.changed(None)
    await hass.async_block_till_done()
    from homeassistant.helpers import entity_registry as er

    entity = er.async_get(hass).async_get_entity_id(
        "sensor", "home_heating_optimisation", f"{heating.config_entry.entry_id}:room:study:deficit"
    )
    state = hass.states.get(entity)
    assert state.attributes["air_goal"] == 19.0
    assert float(state.state) == 2.0  # the room reads 17.0
    config = {
        **heating.config,
        "rooms": [{**heating.config["rooms"][0], "air_goal_sensor": entity}],
    }
    states = {s.entity_id: s for s in hass.states.async_all()}
    zone = snapshot(states, NOW, config, "°C")["zones"]["study"]
    assert wanted(zone) == (19.0, True) and zone["preheat"] is False
    heating.analytics = None


def test_the_analytics_measure_comfort_against_the_goal():
    # At its goal of 21 while the zone is pushed to 22.
    points = [point(m, 21.0, 22.0) for m in range(0, 1441, 5)]
    now = BASE + timedelta(days=1)
    stats = compute_analytics(points, ["z"], 1, now=now).zone_stats["z"]
    assert stats.within_band == 0 and stats.deficit_degree_hours > 15
    stats = compute_analytics(with_goal(points, lambda m: 21.0), ["z"], 1, now=now).zone_stats["z"]
    assert stats.within_band == 100 and stats.deficit_degree_hours == 0


def test_a_changed_goal_is_captured_but_a_changed_deficit_is_not(config):
    config["rooms"][0]["air_goal_sensor"] = "sensor.deficit"

    def states(deficit, goal, preheating=False):
        attributes = {"air_goal": goal, "preheating": preheating}
        return {"sensor.deficit": State("sensor.deficit", str(deficit), attributes)}

    def capture(before, after):
        return should_capture(config, {"sensor.deficit"}, before, after, 1000, 990)

    assert not capture(states(0.4, 20.0), states(0.5, 20.0))
    assert capture(states(0.4, 20.0), states(0.4, 21.0))
    assert capture(states(0.4, 20.0), states(0.4, 20.0, True))
