"""How warm the water must be to hold a room, and how that is learnt."""

from datetime import timedelta

import pytest

from custom_components.home_heating_optimisation.control.gentle_heat import (
    HOLDING,
    Look,
    follow_level,
    holding_water,
    usable_holding,
)
from tests.control.gentle_house import DAY


def test_the_colder_it_is_the_warmer_the_water_that_holds_a_room():
    waters = [holding_water(20.0, outdoor) for outdoor in (15, 10, 5, 0, -5)]
    assert waters == sorted(waters) and waters[0] < 30 < 45 < waters[-1]
    assert holding_water(20.0, 25.0) == 20.0  # warmer outside: no heat at all
    assert holding_water(20.0, 0.0, 3.0) > holding_water(20.0, 0.0)
    assert holding_water(20.0, None) is None and holding_water(None, 5.0) is None


def follow(minutes, air=lambda n: 20.0, water=42.0, outdoor=2.0, holding=None, skip=()):
    looks = ()
    for n in range(minutes):
        if n in skip:
            continue
        look = Look(DAY + timedelta(minutes=n), air(n), water, outdoor)
        looks, holding = follow_level(looks, look, holding)
    return holding


def test_a_room_that_stays_level_teaches_what_held_it():
    seen = (42 - 20) / 18 ** (1 / 1.3)
    assert follow(45) is None
    one, many = follow(46), follow(46 * 40)
    assert HOLDING > one > seen and many == pytest.approx(seen, abs=0.03)
    assert holding_water(20.0, 2.0, many) == pytest.approx(42, abs=0.3)


@pytest.mark.parametrize(
    "case",
    [
        {"air": lambda n: 20.0 + n / 100},  # still warming
        {"air": lambda n: 20.0 if n != 20 else 20.6},
        {"outdoor": 14.0},  # too little to see
        {"water": 24.0},
        {"water": 75.0},  # cannot be
        {"skip": range(20, 30)},
    ],
)
def test_anything_else_teaches_nothing(case):
    assert follow(50, **case) is None


def test_a_radiator_that_shut_begins_it_afresh():
    looks = tuple(Look(DAY + timedelta(minutes=n), 20.0, 42.0, 2.0) for n in range(45))
    assert follow_level(looks, None, 2.2) == ((), 2.2)


def test_only_usable_figures_are_taken_from_the_store():
    stored = {"a": 2.5, "b": 0.1, "c": "x", "d": True, "e": None, "f": float("nan")}
    assert usable_holding(stored) == {"a": 2.5}
    assert usable_holding(None) == usable_holding([1]) == {}
