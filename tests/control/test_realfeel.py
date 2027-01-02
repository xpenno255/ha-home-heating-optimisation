"""RealFeel boost: a larger share of the comfort correction while it feels colder than it is."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from custom_components.home_heating_optimisation.control.comfort.core.model import (
    Correction,
)
from custom_components.home_heating_optimisation.control.migration import handover
from custom_components.home_heating_optimisation.control.realfeel import (
    RealFeelTracker,
    extra_share,
    realfeel_config,
)
from tests.control.test_runtime import controlled as controlled  # noqa: F401 - fixture
from tests.control.test_runtime import start
from tests.test_integration import setup

T0 = datetime(2027, 1, 2, 9, 0, tzinfo=timezone.utc)
MIN = timedelta(minutes=1)
SENSOR = "sensor.feels_like"
POINTS = "number.home_heating_optimisation_living_room_control_realfeel_points"


class Weather:
    """A "feels like" sensor that is heard whenever it is set."""

    def __init__(self, saved=None):
        self.states = {}
        self.saved = {"sensor": SENSOR, **(saved or {})}
        self.sensor = SENSOR
        store = SimpleNamespace(get=self.saved.get, set=self.saved.__setitem__)
        self.tracker = RealFeelTracker(
            store, lambda: realfeel_config({"realfeel": {"sensor": self.sensor}}), self.states.get
        )

    def feels(self, value, at, unit="°C"):
        self.states[self.sensor] = SimpleNamespace(
            state=str(value),
            attributes={"unit_of_measurement": unit},
            last_reported=at,
            last_updated=at,
        )

    def run(self, minutes, outdoor, feels=None, start=0):
        """Step every minute; ``feels`` None leaves the sensor silent."""
        for m in range(start, start + minutes):
            if feels is not None:
                self.feels(feels, T0 + m * MIN)
            self.tracker.step(T0 + m * MIN, outdoor)
        return self.tracker.gap


# -- rules --------------------------------------------------------------------


def test_points_for_each_degree_up_to_the_most():
    assert extra_share(3.0, 5, 30) == pytest.approx(0.15)
    assert extra_share(6.0, 5, 30) == extra_share(9.0, 5, 30) == pytest.approx(0.30)
    assert extra_share(3.0, 0, 30) == 0.0
    # Feels warmer than it is, or nothing is known: never less than usual.
    assert extra_share(-4.0, 5, 30) == extra_share(0.0, 5, 30) == extra_share(None, 5, 30) == 0.0


@pytest.mark.parametrize("raw", [None, {}, {"sensor": "weather.home"}, {"sensor": 5}, "x"])
def test_off_without_a_sensor(raw):
    assert realfeel_config({"realfeel": raw}) == {"sensor": "", "max_points": 30}


@pytest.mark.parametrize("most", [-1, 61, "30", True, float("nan"), None])
def test_an_impossible_maximum_is_the_default(most):
    assert realfeel_config({"realfeel": {"max_points": most}})["max_points"] == 30


# -- the average ----------------------------------------------------------------


def test_the_gap_is_an_hours_average():
    w = Weather()
    assert w.run(60, 5.0, 2.0) == 3.0
    # Ten minutes that feel 6 K colder still are a sixth of the hour: 3 -> 4.
    w.run(10, 5.0, -4.0, start=60)
    assert w.tracker.average == pytest.approx(4.0)
    # An hour later only the new weather is left.
    w.run(60, 5.0, -4.0, start=70)
    assert w.tracker.average == pytest.approx(9.0) and w.tracker.gap == pytest.approx(9.0, abs=1.0)


def test_small_changes_do_not_move_it():
    w = Weather()
    w.run(60, 5.0, 2.0)
    assert w.run(120, 5.0, 2.8, start=60) == 3.0
    # Feels like 0.5 below: it comes down in steps, and ends less than one step away.
    assert w.run(120, 5.0, 4.5, start=180) == pytest.approx(0.5, abs=0.99)


def test_a_silent_sensor_counts_for_three_hours_and_then_not():
    w = Weather()
    w.run(60, 5.0, 2.0)
    del w.states[SENSOR]
    assert w.run(175, 5.0, start=60) == 3.0
    assert w.tracker.status == "waiting"
    assert w.run(10, 5.0, start=235) is None
    assert w.tracker.status == "no_reading"


def test_a_frozen_reading_is_not_sampled_for_ever():
    w = Weather()
    w.feels(2.0, T0)  # heard once, and the state just stays there
    assert w.run(179, 5.0) == 3.0
    assert w.run(200, 5.0, start=179) is None


@pytest.mark.parametrize("bad", ["unknown", "unavailable", "nan", "-300", ""])
def test_what_is_not_a_temperature_is_left_out(bad):
    w = Weather()
    assert w.run(10, 5.0, bad) is None
    assert w.run(1, None, 2.0, start=10) is None  # nor without an outdoor temperature
    assert w.tracker.status == "no_reading"


def test_fahrenheit_is_converted():
    w = Weather()
    w.feels(32, T0, "°F")
    w.tracker.step(T0, 5.0)
    assert w.tracker.gap == 5.0


def test_a_restart_carries_on_from_the_saved_hour():
    w = Weather()
    w.run(60, 5.0, 2.0)
    again = Weather(w.saved)
    again.tracker.step(T0 + 62 * MIN, 5.0)  # the weather service is not back yet
    assert again.tracker.gap == 3.0
    late = Weather(w.saved)
    late.tracker.step(T0 + 300 * MIN, 5.0)
    assert late.tracker.gap is None
    assert Weather({"samples": [["x", "y"], 3]}).run(1, 5.0, 2.0) == 3.0


def test_rooms_a_moment_apart_share_the_samples():
    w = Weather()
    w.run(60, 5.0, 2.0)
    taken = len(w.tracker._samples)
    w.tracker.step(T0 + 55 * MIN - timedelta(milliseconds=5), 5.0)
    assert len(w.tracker._samples) == taken
    w.tracker.step(T0 - 60 * MIN, 5.0)  # the clock was put back an hour
    assert w.tracker.gap is None or len(w.tracker._samples) < taken


def test_another_sensor_starts_afresh_and_none_is_off():
    w = Weather()
    w.run(60, 5.0, 2.0)
    w.sensor = "sensor.other"
    assert w.run(1, 5.0, 5.0, start=60) == 0.0
    w.sensor = ""
    assert w.run(1, 5.0, start=61) is None and w.tracker.status == "off"


# -- a real room ------------------------------------------------------------------


async def house(hass, controlled, feels=1.0):  # noqa: F811
    controlled["realfeel"] = {"sensor": SENSOR, "max_points": 30}
    controlled["control"]["rooms"]["study"]["seed"] = {"trust_k": 0.4}
    hass.states.async_set(SENSOR, feels, {"unit_of_measurement": "°C"})
    entry, controls, calls = await start(hass, controlled)
    return controls, controls.rooms["study"], calls


async def points(room, value):
    # ``start`` puts a stand-in in place of Home Assistant's own number service.
    room.set_tunable("realfeel_points", value)
    await room.async_refresh()


async def test_the_number_sets_it_and_is_kept(hass, controlled, sources):  # noqa: F811
    controlled["realfeel"] = {"sensor": SENSOR}
    hass.states.async_set(SENSOR, 1.0, {"unit_of_measurement": "°C"})
    entry = await setup(hass, controlled)
    room = entry.runtime_data.controls.rooms["study"]
    assert hass.states.get(POINTS).state == "0.0"
    await hass.services.async_call(
        "number", "set_value", {"entity_id": POINTS, "value": 5}, blocking=True
    )
    assert room._store.get("realfeel_points") == 5.0 and room.data.realfeel_share == 0.2


async def test_the_room_is_warmer_by_its_points(hass, controlled, sources):  # noqa: F811
    controls, room, _ = await house(hass, controlled)  # 5 °C outside, feels like 1
    plain = room.data
    assert (plain.realfeel_gap_k, plain.realfeel_share, plain.realfeel_k) == (None, 0.0, 0.0)
    await points(room, 5)
    d = room.data
    assert (d.realfeel_gap_k, d.realfeel_share) == (4.0, 0.2)
    assert d.offset_trusted == pytest.approx(0.6 * d.offset_physical, abs=0.002)
    assert d.realfeel_k == pytest.approx(0.2 * d.offset_physical, abs=0.01)
    assert d.air_setpoint > plain.air_setpoint
    assert d.target_ot == plain.target_ot  # the schedule itself is left alone
    assert controls.report()["realfeel"]["gap_k"] == 4.0
    # The house maximum, and never more than the whole correction.
    await points(room, 20)
    assert room.data.realfeel_share == 0.3
    room.set_tunable("trust_k", 0.9)
    await room.async_refresh()
    assert room.data.offset_trusted == pytest.approx(room.data.offset_physical, abs=0.002)


async def test_it_is_sent_to_the_zone_with_the_reason(hass, controlled, sources):  # noqa: F811
    controls, room, calls = await house(hass, controlled)
    await points(room, 5)
    await handover(controls)
    await controls.set_mode("study", "active")
    await room.async_refresh()
    sent = [c for kind, c in calls if kind == "ramses"][-1]
    assert sent["setpoint"] >= room.data.air_setpoint
    assert f"RealFeel +{room.data.realfeel_k:.1f}" in room.data.reason


async def test_a_calm_or_warm_day_changes_nothing(hass, controlled, sources):  # noqa: F811
    _, room, _ = await house(hass, controlled, feels=7.0)
    before = room.data.air_setpoint
    await points(room, 5)
    assert room.data.realfeel_gap_k == -2.0 and room.data.realfeel_k == 0.0
    assert room.data.air_setpoint == before


async def test_a_room_with_warm_walls_is_not_lowered_further(  # noqa: F811
    hass, controlled, sources
):
    hass.states.async_set("sensor.outdoor", 30, {"unit_of_measurement": "°C"})
    _, room, _ = await house(hass, controlled, feels=24.0)
    before = room.data
    assert before.offset_physical < 0
    await points(room, 5)
    assert room.data.realfeel_share == 0.3 and room.data.realfeel_k == 0.0
    assert room.data.air_setpoint == before.air_setpoint


async def test_a_warm_up_aims_for_it_too(hass, controlled, sources):  # noqa: F811
    _, room, _ = await house(hass, controlled)
    zone = SimpleNamespace(
        schedule_setpoint=18.5, next_switchpoint_setpoint=20.0, next_switchpoint_at=T0
    )

    def goal():
        d = room.data
        env, _ = room._environment(room.geometry, [])
        return room._preheat_target(d, zone, room.geometry, env, [])

    before = goal()
    await points(room, 5)
    assert goal() > before


async def test_a_fault_in_it_leaves_the_room_as_usual(hass, controlled, sources):  # noqa: F811
    _, room, _ = await house(hass, controlled)
    before = room.data.air_setpoint
    await points(room, 5)

    def broken(_now, _outdoor):
        raise RuntimeError("weather")

    room._realfeel_hint = broken
    await room.async_refresh()
    assert room.last_update_success and room.data.air_setpoint == before
    assert isinstance(
        room._required_air(room.data, room.geometry, room._environment(room.geometry, [])[0], 20.0)[
            0
        ],
        Correction,
    )
