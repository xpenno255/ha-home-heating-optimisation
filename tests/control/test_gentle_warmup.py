"""When gentle heating starts a warm-up, and what it learns from each."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

import tests.control.gentle_house as pretend
from custom_components.home_heating_optimisation.control.gentle_rooms import (
    GentleRoom,
    GentleRoomsState,
    rooms_step,
)
from custom_components.home_heating_optimisation.control.gentle_warmup import (
    CFG,
    RoomNow,
    Warmth,
    factor,
    follow,
    learn,
    plan_warmup,
    seed,
    usable,
)

RISE = datetime(2026, 12, 26, 7, tzinfo=UTC)


def event(pace=30.0, outdoor=8.0, kw=15.0, late=False, at=RISE - timedelta(days=1)):
    return {
        "at": at.timestamp(),
        "climb": 1.4,
        "minutes": 12 + 1.4 * pace,
        "expected": 50.0,
        "outdoor": outdoor,
        "open_kw": kw,
        "pace": pace,
        "late": late,
        "factor": factor(outdoor, kw),
    }


def lessons(*events, pace=30.0):
    return {"living": {"cold": {"pace": pace, "prior": 30.0, "events": list(events)}}}


def plan(taught=None, climb=1.4, kw=15.0, outdoor=8.0, cold=True, hot_water=None):
    warmth = Warmth(taught or lessons(event(), event()), outdoor, hot_water)
    return plan_warmup("living", RISE, climb, kw, cold, warmth)


def ahead(p):
    return (p.rise_at - p.start_at).total_seconds() / 60


def test_it_starts_a_margin_before_the_time_the_room_has_needed():
    p = plan(kw=12.0)
    assert p.factor == 1.0 and p.minutes == 54.0 and p.lead == 74.0 and not p.cautious
    assert ahead(p) == 74.0


def test_colder_weather_more_radiators_and_a_longer_climb_each_start_it_earlier():
    many = [event(outdoor=-10, kw=30) for _ in range(2)]
    for change in ("outdoor", "kw", "climb"):
        steps = {"outdoor": (12, 8, 4, 0), "kw": (10, 14, 20, 25), "climb": (0.5, 1, 1.5, 2)}
        leads = [plan(lessons(*many), **{change: v}).lead for v in steps[change]]
        assert leads == sorted(leads) and leads[0] < leads[-1], change
    for cold, (low, high) in zip((True, False), CFG.factor, strict=True):
        assert factor(-30, 40, cold) == high and factor(30, 0, cold) == low
    # The weather counts for far more after a night than by day, with the radiators warm already.
    assert factor(0, 12) == pytest.approx(1.49, abs=0.01)
    assert factor(0, 12, cold=False) == pytest.approx(1.17, abs=0.01)


def test_colder_or_fuller_than_ever_seen_it_keeps_to_the_cautious_rule():
    assert not plan(outdoor=5.0).cautious
    cold = plan(outdoor=0.0)
    assert cold.cautious and cold.lead == pytest.approx((30 + 60 * 1.4) * 1.4, abs=0.1)
    assert plan(kw=22.0).cautious
    assert plan(lessons(event())).cautious  # one warm-up is not enough
    assert plan(lessons(event(outdoor=0.0), event(outdoor=0.0)), outdoor=0.0).cautious is False


def test_without_an_outdoor_reading_it_plans_for_the_cold():
    assert plan(outdoor=None).lead == plan(outdoor=0.0).lead


def test_it_never_starts_more_than_four_hours_ahead():
    slow = lessons(event(90.0), event(90.0), pace=90.0)
    p = plan(slow, climb=4.0)
    assert p.lead == 240 and ahead(p) == 240
    by_day = {"living": {"warm": slow["living"]["cold"]}}
    charge = (RISE - timedelta(hours=2), RISE - timedelta(hours=1))
    assert ahead(plan(by_day, climb=4.0, cold=False, hot_water=charge)) == 240


@pytest.mark.parametrize(
    ("begins", "ends", "expected"),
    [
        (150, 108, 74),  # over before the start
        (100, 60, 114),  # starts before it, and gets the 40 minutes back
        (74, 30, 118),
        (20, -20, 94),  # still charging at the rise
        (-10, -50, 74),  # after the rise
    ],
)
def test_time_spent_on_hot_water_is_not_counted_as_heating(begins, ends, expected):
    charge = (RISE - timedelta(minutes=begins), RISE - timedelta(minutes=ends))
    by_day = {"living": {"warm": lessons(event(35.0), event(35.0))["living"]["cold"]}}
    p = plan(by_day, kw=12.0, cold=False, hot_water=charge)
    assert p.lead == 74.0 and ahead(p) == expected


@pytest.mark.parametrize(
    ("begins", "ends", "expected"),
    [
        (150, 108, 74),  # over before the start
        (100, 60, 60),  # inside it: wait, and have less time
        (74, 30, 30),
        (20, -20, 94),  # no time left after it: heat before it
        (-10, -50, 74),
    ],
)
def test_from_cold_a_warm_up_waits_for_hot_water(begins, ends, expected):
    charge = (RISE - timedelta(minutes=begins), RISE - timedelta(minutes=ends))
    p = plan(kw=12.0, hot_water=charge)
    assert ahead(p) == expected and p.waits == (expected < 74)


def test_after_a_late_morning_the_next_start_is_earlier_at_once():
    before = plan()
    after = plan(lessons(event(), event(), event(44.0, late=True)))
    assert after.pace == 44.0 and after.lead > before.lead
    assert plan(lessons(event(), event(), event(90.0, late=True))).pace == 45.0  # within reason


def test_a_past_morning_counts_for_more_the_nearer_its_weather_was():
    cold, mild = ([event(pace, outdoor=out)] * 4 for pace, out in ((45.0, 0.0), (20.0, 9.0)))
    for order in (cold + mild, mild + cold):
        taught = lessons(*order)
        assert plan(taught, outdoor=0.0).pace == 45.0
        assert plan(taught, outdoor=9.0).pace == 20.0


def test_a_late_cold_morning_is_made_up_for_in_the_cold_and_not_on_a_mild_one():
    good = [event(outdoor=8.0)] * 3
    late = event(50.0, outdoor=0.0, late=True)
    for since in ([], [event(outdoor=9.0)]):  # a mild morning in between changes nothing
        taught = lessons(*good, late, *since)
        assert plan(taught, outdoor=1.0).pace == 45.0  # within reason
        assert plan(taught, outdoor=8.0).pace == 30.0


def test_what_was_learnt_before_the_weather_counted_for_more_is_worked_out_again():
    old = event(40.0, outdoor=0.0, kw=12.0)
    del old["factor"]  # 40 minutes a kelvin, after allowing for the 16 % of then
    (now,) = usable(lessons(old))["living"]["cold"]["events"]
    assert now["factor"] == factor(0.0, 12.0)
    assert now["pace"] * now["factor"] == pytest.approx(40 * 1.16, abs=0.1)
    again = usable(lessons(now))["living"]["cold"]["events"]
    assert again == [now]


# --- learning ----------------------------------------------------------------------------


def go(minutes, air, taught=None, hot_water=(), p=None, goal=19.7, **room):
    """Follow a warm-up look by look; ``air`` is {minute: temperature}."""
    p = p or plan()
    start, climbs, done, scored, temperature = p.start_at, {}, [], [], air[0]
    for m in range(minutes):
        temperature = air.get(m, temperature)
        now = RoomNow(temperature, goal, True, **{k: v.get(m) for k, v in room.items()})
        looked = start + timedelta(minutes=m)
        wet = any(a <= m < b for a, b in hot_water)
        plans = {"living": p} if looked < p.rise_at else {}
        climbs, d, s = follow(
            climbs, plans, {"living": now}, looked, start - timedelta(hours=1), wet
        )
        done, scored = done + d, scored + s
    return climbs, done, scored


STEADY = {0: 18.3, 20: 18.6, 30: 19.0, 40: 19.4, 48: 19.7}


def always(value):
    return dict.fromkeys(range(400), value)


def test_a_warm_up_is_timed_to_the_first_moment_at_the_target_and_scored_at_the_rise():
    climbs, done, scored = go(120, STEADY, ours=always(True))
    ((room, climb, minutes, late),) = done
    assert (room, minutes, late) == ("living", 48.0, False) and climbs == {}
    assert [(k, short) for k, _, short in scored] == [("living", 0.0)]
    # Arriving early and cooling again teaches the same, and the score shows it.
    _, done, scored = go(120, {**STEADY, 60: 19.3}, ours=always(True))
    assert done[0][2] == 48.0 and scored[0][2] == 0.4


def test_a_touch_of_the_target_is_not_an_arrival():
    _, done, _ = go(120, {**STEADY, 40: 19.7, 42: 19.4, 48: 19.4, 60: 19.7}, ours=always(True))
    assert done[0][2] == 60.0


def test_a_room_that_never_arrives_counts_as_at_least_that_slow():
    p = plan()
    _, done, _ = go(200, {0: 18.3, 40: 19.0}, ours=always(True))
    ((_, climb, minutes, late),) = done
    assert late and climb.crossed is None
    after, why = learn(lessons(event(), event()), "living", climb, minutes, late, RISE)
    assert why is None and after["living"]["cold"]["events"][-1]["late"]
    assert plan(after).lead > p.lead


@pytest.mark.parametrize(
    ("room", "why"),
    [
        ({"window": {**always(False), 25: True}}, "window"),
        ({"ours": {**always(True), 25: False}}, "not_ours"),
    ],
)
def test_a_disturbed_warm_up_teaches_nothing(room, why):
    _, done, _ = go(120, STEADY, **{"ours": always(True), **room})
    taught = lessons(event(), event())
    assert learn(taught, "living", done[0][1], done[0][2], False, RISE) == (taught, why)


def test_the_oven_lost_readings_and_a_lowered_target_teach_nothing():
    taught = lessons(event(), event())
    _, done, _ = go(120, {0: 18.3, 14: 19.7}, ours=always(True))
    assert learn(taught, "living", done[0][1], done[0][2], False, RISE)[1] == "too_fast"
    p = plan()
    climbs, *_ = follow(
        {}, {"living": p}, {"living": RoomNow(18.3, 19.7, True)}, p.start_at, p.start_at, False
    )
    later = p.start_at + timedelta(minutes=9)
    climbs, *_ = follow(
        climbs, {"living": p}, {"living": RoomNow(18.9, 19.7, True)}, later, p.start_at, False
    )
    assert climbs["living"].spoilt == "readings_lost"
    small = replace(climbs["living"], spoilt=None, goal=18.5)
    assert learn(taught, "living", small, 20, False, RISE)[1] == "too_small"
    blind = replace(climbs["living"], spoilt=None, plan=replace(p, outdoor=None))
    assert learn(taught, "living", blind, 50, False, RISE)[1] == "outdoor_unknown"


@pytest.mark.parametrize("goal", [19.0, 20.4])
def test_a_target_changed_part_way_teaches_nothing(goal):
    p, climbs, done = plan(), {}, []
    for m in range(140):
        look = p.start_at + timedelta(minutes=m)
        now = RoomNow(18.3 + 0.03 * m, 19.7 if m < 20 else goal, True)
        plans = {"living": p} if look < RISE else {}
        climbs, d, _ = follow(climbs, plans, {"living": now}, look, p.start_at, False)
        done += d
    taught = lessons(event(), event())
    ((_, climb, minutes, late),) = done
    assert learn(taught, "living", climb, minutes, late, RISE) == (taught, "target_changed")


def test_a_radiator_that_opened_late_is_timed_over_what_was_left():
    p = plan(climb=2.0)
    _, done, _ = go(120, {0: 18.7, 20: 18.9, 48: 19.7}, ours=always(True), p=p)
    after, _ = learn(lessons(event(), event()), "living", done[0][1], 48.0, False, RISE)
    assert after["living"]["cold"]["events"][-1]["pace"] == pytest.approx(36 / p.factor, abs=0.1)


@pytest.mark.parametrize(("arrives", "why"), [(56, None), (90, "next_rise")])
def test_a_second_rise_an_hour_later_ends_the_first_and_is_followed_itself(arrives, why):
    first = plan(climb=1.0)
    begins = first.rise_at - timedelta(minutes=60)
    first = replace(first, start_at=begins)
    second = replace(first, rise_at=RISE + timedelta(hours=1), start_at=RISE)
    climbs, done, scored = {}, [], []
    for m in range(180):
        look = begins + timedelta(minutes=m)
        air = 18.0 + min(1.0, m / arrives) if m < 100 else 19.5
        due = first if look < RISE else second
        room = RoomNow(air, 19.0 if look < RISE else 19.5, True)
        plans = {"b2": due} if look < second.rise_at else {}
        climbs, d, s = follow(climbs, plans, {"b2": room}, look, begins, False)
        done, scored = done + d, scored + s
    assert [c.plan.rise_at for _, c, *_ in done] == [first.rise_at, second.rise_at]
    assert [c.plan.rise_at for _, c, _ in scored] == [first.rise_at, second.rise_at]
    assert done[0][1].spoilt == why and done[1][1].spoilt is None


def test_a_warm_up_already_going_when_gentle_heating_took_over_is_not_timed():
    p = plan()
    now = p.start_at + timedelta(minutes=20)
    assert (
        follow({}, {"living": p}, {"living": RoomNow(18.9, 19.7, True)}, now, now, False)[0] == {}
    )


def test_a_warm_up_broken_into_by_hot_water_teaches_nothing():
    slow = {0: 18.3, 20: 18.6, 60: 18.6, 75: 19.0, 88: 19.7}
    _, done, _ = go(140, slow, hot_water=[(21, 61)], ours=always(True), p=plan(climb=1.6))
    assert done[0][2] == 48.0 and done[0][1].spoilt == "hot_water"
    # Interrupted before the room had answered, it is timed from when the boiler is back.
    _, done, _ = go(
        140,
        {0: 18.3, 45: 18.6, 73: 19.7},
        hot_water=[(5, 30)],
        ours=always(True),
        p=plan(climb=1.6),
    )
    assert done[0][2] == 43.0 and done[0][1].spoilt is None


def test_two_mornings_that_agree_outweigh_the_first_guess_and_one_odd_one_does_not():
    def after(*minutes):
        taught = lessons()
        for n, m in enumerate(minutes):
            now = RISE + timedelta(days=n)
            _, done, _ = go(
                200, {0: 18.3, 15: 18.6, m: 19.7}, ours=always(True), p=plan(climb=1.4, kw=12.0)
            )
            taught, why = learn(taught, "living", done[0][1], done[0][2], False, now)
            assert why is None
        return taught["living"]["cold"]["pace"]

    assert after(70) == 30.0
    assert after(70, 70) == pytest.approx(41.4)
    assert after(54, 54, 54, 110) == 30.0
    assert after(40) == 30.0
    assert after(40, 40) == 20.0


def test_a_room_starts_from_its_conventional_pace_by_day_slower():
    taught = seed({}, {"living": 23.5, "odd": 400})
    assert taught["living"]["cold"]["pace"] == 29.4 and taught["living"]["warm"]["pace"] == 100
    assert taught["odd"]["cold"]["pace"] == 90
    assert seed(taught, {"living": 60.0}) == taught
    half = {"living": {"cold": {"pace": 41.0, "events": []}}}
    assert seed(half, {"living": 24.0})["living"]["cold"]["pace"] == 41.0
    assert seed(half, {"living": 24.0})["living"]["warm"]["pace"] == 100


def test_what_was_stored_is_checked_before_it_is_used():
    good = lessons(event())
    assert usable(good) == good
    broken = {"living": {"cold": {"pace": 30.0, "events": [event(), {"at": 1}, None]}, "x": 1}}
    assert len(usable(broken)["living"]["cold"]["events"]) == 1
    for bad in (None, [], {"living": None}, {"living": {"cold": {"pace": "fast"}}}):
        assert usable(bad) == {}
    for events in (1, "x", None, {}):
        kept = usable({"living": {"cold": {"pace": 30.0, "prior": "x", "events": events}}})
        assert kept == {"living": {"cold": {"pace": 30.0, "prior": 30.0, "events": []}}}
    assert usable({"living": {"cold": {"pace": float("nan"), "events": []}}}) == {}


# --- in the rooms and the house ------------------------------------------------------------


def room(name="living", air=18.3, kw=7.5, rise=1.2, **changes):
    fields = {"scheduled": 18.5, "next_scheduled": 18.5 + rise, "next_at": RISE, "main": True}
    return replace(GentleRoom(name, air, air, 18.5, kw), **{**fields, **changes})


def test_other_rooms_below_their_target_bring_the_start_forward():
    taught = {k: lessons(event(kw=30), event(kw=30))["living"] for k in ("living", "kitchen")}

    def start(*others):
        step = rooms_step(
            GentleRoomsState(),
            [room(), *others],
            "idle",
            RISE - timedelta(hours=3),
            heating_allowed=False,
            cold=True,
            warmth=Warmth(taught, 8.0),
        )
        return step.state.plans["living"]

    alone = start()
    assert alone.open_kw == 7.5
    warm = start(room("kitchen", air=19.8, kw=9.0))
    assert warm.start_at == alone.start_at
    short = start(room("kitchen", kw=9.0))
    assert short.open_kw == 16.5 and short.start_at < alone.start_at
    later = start(room("kitchen", kw=9.0, next_at=RISE + timedelta(hours=9)))
    assert later.start_at == alone.start_at


def test_a_warm_up_once_begun_keeps_its_plan_and_goes_on():
    warmth = Warmth(lessons(event(), event()), 8.0)
    state, now = GentleRoomsState(), RISE - timedelta(hours=2)
    first = None
    while now < RISE:
        mild = replace(warmth, outdoor=8.0 if first is None else 16.0)
        step = rooms_step(
            state, [room()], "idle", now, heating_allowed=False, cold=True, warmth=mild
        )
        state = step.state
        if state.warmups and first is None:
            first = state.plans["living"]
            assert now - first.start_at < timedelta(minutes=5)
        elif first:
            assert state.warmups and state.plans["living"] == first
        now += timedelta(minutes=5)
    assert first


@pytest.fixture
def mornings(monkeypatch):
    """Pretend mornings in a row, each learning from the ones before."""

    def run(weather, **changes):
        taught, first, out = seed({}, {"living": 23.5, "kitchen": 24.3}), pretend.DAY, []
        for n, outdoor in enumerate(weather):
            monkeypatch.setattr(pretend, "DAY", first + timedelta(days=n))
            short = {k: v - 0.01 for k, v in pretend.NIGHT.items()}
            h = pretend.House(short=short, outdoor=outdoor, hour=2.5, morning=True)
            h.water = h.flow = h.ret = 22.0
            h.leak, h.mass, h.lessons = 0.28, 9.4, taught  # as quick as the real house was
            for key, value in changes.items():
                setattr(h, key, value)
            h.run(5.4)
            assert h.fault is None
            taught = h.lessons
            climb = h.warmups["living"][0]
            out.append((climb.plan, (climb.plan.rise_at - climb.crossed).total_seconds() / 60))
        return out

    return run


def test_it_learns_to_be_ready_a_little_early_and_is_careful_in_new_cold(mornings):
    done = mornings([10, 10, 10, 10, 0, 0, 0])
    early = [round(e) for _, e in done]
    assert [p.cautious for p, _ in done] == [True, True, False, False, True, True, False]
    assert all(10 <= e <= 40 for e in (early[2], early[3], early[6])), early
    assert min(early) >= 10  # never late, the first freezing morning included


def test_a_house_slower_than_the_guess_teaches_it_to_start_sooner(mornings):
    done = mornings([10, 10, 10], leak=1.0, mass=30.0)
    assert done[2][0].pace > 1.5 * done[0][0].pace and done[2][1] >= 0
