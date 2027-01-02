"""The warm-up from cold: hot early, cooled down in time, and over when it should be."""

from dataclasses import replace
from datetime import timedelta

import pytest

from custom_components.home_heating_optimisation.control.boiler.core.gentle import GentleReading
from custom_components.home_heating_optimisation.control.boiler.core.warm_start import (
    WarmNeed,
    WarmStart,
    WarmStartConfig,
    warm_step,
)
from tests.control.gentle_house import DAY

DUE = DAY + timedelta(hours=2)
CFG = WarmStartConfig(power=100.0)


def water(flow, ret, power=60.0, flame=True):
    return GentleReading(flame, True, True, True, False, flow, flow, ret, power)


def need(short, due=DUE, open_kw=25.0, **kw):
    return WarmNeed(
        **{"short": short, "lead": short, "worst": short} | kw, due=due, open_kw=open_kw
    )


def ask(short, reading, before=120, cfg=CFG, **kw):
    now = DUE - timedelta(minutes=before)
    return warm_step(WarmStart(), reading, need(short, **kw), 31.0, now, cfg)


def test_cold_water_gets_everything_and_hot_water_only_what_holds_it():
    cold, hot = ask(3.0, water(30, 25)), ask(3.0, water(66, 54 - 1))
    assert (cold.power, cold.target) == (100.0, 67.0)
    assert cold.on and 31 <= hot.power <= 60 and hot.target == 67.0


@pytest.mark.parametrize(
    "short,before,ceiling",
    [(0.75, 120, 53), (0.2, 120, 46), (3.0, 25, 52), (3.0, 10, 44)],
)
def test_the_water_comes_down_with_the_shortfall_and_towards_the_rise(short, before, ceiling):
    """At its ceiling it gets what the radiators take there; two degrees over it, much less."""
    holds = 25.0 * (ceiling - 19) / 14
    there = ask(short, water(ceiling + 4, ceiling - 4), before)
    over = ask(short, water(ceiling + 6, ceiling - 2), before)
    assert there.power == pytest.approx(holds, abs=2.6)
    assert over.power <= there.power - 5 and there.target <= 67


def test_the_finish_can_be_set():
    gentler = replace(CFG, finish=40.0, finish_early=timedelta(minutes=20))
    now, set_so = (ask(3.0, water(47, 41), 25, cfg) for cfg in (CFG, gentler))
    assert set_so.power < now.power and set_so.target < now.target


@pytest.mark.parametrize("ret,most", [(50.0, 91), (52.0, 61), (53.0, 46), (54.0, 31), (58.0, 31)])
def test_a_warm_return_leaves_only_the_least_power(ret, most):
    assert ask(3.0, water(56, ret), open_kw=60.0).power <= most


@pytest.mark.parametrize("flow", [40.0, 52.0, 60.0, 64.0])
def test_easing_off_never_brings_the_target_down_to_the_water(flow):
    """The boiler stops a degree over its target, and that costs minutes."""
    warm = ask(0.3, water(flow, flow - 8), 5)
    assert warm.target >= min(67.0, flow + 3)
    # Nor while the water still climbs and the target is only sent now and then.
    now = DUE - timedelta(minutes=5)
    for n in range(1, 30):
        reading = water(round(min(66.0, flow + n / 5), 1), flow - 8)
        warm = warm_step(warm, reading, need(0.3), 31.0, now + timedelta(seconds=10 * n), CFG)
        assert warm.target >= min(67.0, reading.flow + 2)


def test_it_never_asks_for_more_than_allowed():
    for flow in (20.0, 45.0, 70.0, 95.0):
        for cfg in (CFG, WarmStartConfig()):
            warm = ask(4.0, water(flow, flow - 5), cfg=cfg)
            assert warm.target <= 67 and 31 <= warm.power <= cfg.power
    assert not ask(3.0, water(30, 25), open_kw=0.0).on


def test_a_flame_that_is_out_gets_a_high_target_to_light_again():
    assert ask(1.0, water(52, 46, 0.0, flame=False), 20).target == 67.0


def test_it_is_over_when_the_rooms_are_there_and_comes_back_if_they_are_not():
    warm = ask(2.0, water(50, 40))
    for n, (short, on) in enumerate([(0.2, True), (0.1, False), (0.4, False), (0.5, True)], 1):
        warm = warm_step(warm, water(50, 40), need(short), 31.0, DAY + timedelta(minutes=n), CFG)
        assert warm.on is on, short
    # The one that is furthest short decides, whatever the others make of it.
    warm = warm_step(warm, water(50, 40), need(0.0, worst=0.3), 31.0, DAY + timedelta(hours=1), CFG)
    assert warm.on


def creep(minutes, power=lambda n: 31.0, flame=lambda n: True, falling=0.0):
    """Minutes until it gives up, at the least power with the water well over its ceiling."""
    warm = WarmStart()
    for n in range(minutes * 6):
        now = DUE - timedelta(minutes=5) + timedelta(seconds=10 * n)
        drop = falling * n / 6
        warm = warm_step(
            warm, water(58 - drop, 50 - drop, power(n), flame(n)), need(0.3), 31.0, now, CFG
        )
        if warm.over:
            return n / 6
    return None


def test_it_is_over_when_the_least_power_is_more_than_the_radiators_take():
    assert creep(30) == pytest.approx(10, abs=0.2)
    assert creep(12, falling=0.2) is None  # the water is on its way down
    # One odd reading of the flame does not start it afresh; a real break does.
    assert creep(30, flame=lambda n: n != 30) == pytest.approx(10, abs=0.4)
    assert creep(30, power=lambda n: 34.0 if n == 30 else 31.0) == pytest.approx(10, abs=0.4)
    assert creep(14, flame=lambda n: not 30 <= n <= 36) is None


def test_once_over_it_stays_over():
    """Unless clearly more radiator opens: a small room may begin well before the big one."""
    over = WarmStart(over=True, over_kw=4.0)
    for kw, on in ((4.0, False), (6.5, False), (7.0, True)):
        warm = warm_step(over, water(30, 25), replace(need(3.0), open_kw=kw), 31.0, DAY, CFG)
        assert (warm.over, warm.on) == (not on, on)


def test_it_counts_the_heat_that_is_under_way():
    steady = rising = None
    for n in range(60):
        now = DAY + timedelta(seconds=10 * n)
        steady = warm_step(steady or WarmStart(), water(58, 50), need(1.0), 31.0, now, CFG)
        short = 1.0 + 0.06 * (59 - n) / 6  # a degree in 17 minutes
        rising = warm_step(rising or WarmStart(), water(58, 50), need(short), 31.0, now, CFG)
    assert rising.power < steady.power


def test_it_does_not_send_something_new_at_every_look():
    warm, asked = WarmStart(), set()
    for n in range(60):
        flow = 60 + 0.3 * (n % 3)
        now = DAY + timedelta(seconds=10 * n)
        warm = warm_step(warm, water(flow, 50.0), need(2.0), 31.0, now, CFG)
        asked.add((warm.power, warm.target))
    assert len(asked) <= 2


def test_with_the_water_that_holds_the_rooms_known_it_comes_down_to_that_and_no_lower():
    def ceiling(short, hold, before=120):
        """What the water is brought to: the target of a flame that is off is no help."""
        low, high = 30.0, 75.0
        while high - low > 0.05:
            mean = (low + high) / 2
            now = DUE - timedelta(minutes=before)
            warm = warm_step(
                WarmStart(), water(mean + 3, mean - 3, 31.0), need(short, hold=hold), 31.0, now, CFG
            )
            low, high = (mean, high) if warm.much_since is None else (low, mean)
        return low - CFG.too_much_k

    # Short of it the water stays hot for longer than without, and ends where the rooms stay warm.
    assert ceiling(0.7, 46.0) == pytest.approx(54.0, abs=1.5)
    assert ceiling(0.15, 46.0) == pytest.approx(48.0, abs=0.5)
    assert ceiling(0.15, 38.0) < ceiling(0.15, 46.0) < ceiling(0.15, 60.0)
    assert ceiling(0.15, 60.0) == ceiling(0.15, 49.0)  # within limits
    # At the time the rooms are due it is not hot, but neither is it let go cool while they are short.
    assert ceiling(1.0, 46.0, before=0) == pytest.approx(52.0, abs=0.2)
    assert ceiling(1.0, None, before=0) == pytest.approx(44.0, abs=0.2)
