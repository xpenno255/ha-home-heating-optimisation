"""The warm-up from cold: hot water early, none left in the radiators when people get up.

After the night the radiators, the pipes and the rooms are all cold. The boiler gets all the power
allowed until the water is hot, and then as much as holds it there: one long burn, because a
boiler that stops and starts loses the time a warm-up does not have. The water is held under a
*ceiling* (mean of flow and return) that comes down

- as the main rooms arrive, counting the heat that is on its way to them already, down to the
  water that will hold them there in this weather;
- towards the time they are due, as far as they are on course to be there by then, so that the
  radiators are no hotter than they need to be when people get up;
- as the return nears the temperature above which it no longer condenses.

It is over once the rooms are there, or when the least the boiler can give is more than the
radiators take and the water creeps up all the same. Gentle burns and pauses then go on from there,
unless clearly more radiator opens: a small room may start to warm well before the big one.

The figures come from a contest of designs on a simulated house, fitted to four mornings of
December 2026, and were tried on some hundreds of random mornings; none of them is delicate.

Pure functions. ``gentle.gentle_step`` calls ``warm_step`` at every look and does what it says.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta


@dataclass(frozen=True)
class WarmStartConfig:
    power: float = 60.0  # the most, %
    # The ceiling: ``hot`` with the rooms ``wide_k`` further short than ``near_k``, else less.
    hot: float = 60.0
    low: float = 46.0
    near_k: float = 0.25
    wide_k: float = 1.0
    # With the water that holds the rooms known, that and no less is where it ends, so it may
    # stay hot for longer: until they are this near.
    hold_near_k: float = 0.1
    hold_wide_k: float = 0.6
    hold_over: float = 1.0  # over the water that would only hold them
    hold_range: tuple = (40.0, 50.0)
    late_most: float = 52.0  # once people are up
    # By this long before the rooms are due it is down to ``finish``, over the time before that.
    finish: float = 44.0
    finish_early: timedelta = timedelta(minutes=10)
    ease: timedelta = timedelta(minutes=30)
    # A room goes on rising on the heat in its radiator: the shortfall counted is this many times
    # its lag behind its own average over some four minutes less.
    ahead: float = 1.5
    average: timedelta = timedelta(seconds=250)
    flow_max: float = 67.0
    return_ease: float = 52.0  # from here the ceiling comes down, ``return_k`` for each degree...
    return_k: float = 3.0
    return_max: float = 54.0  # ...and here only the least power is left
    power_per_return_k: float = 15.0
    power_per_k: float = 8.0  # for each degree the water is under its ceiling
    there_k: float = 0.1
    again_k: float = 0.45  # a room this far short again has it all back
    too_much_k: float = 3.0  # over the ceiling at the least power...
    too_much_for: timedelta = timedelta(minutes=10)  # ...and not falling
    more_kw: float = 3.0  # rated, opened since: it may take it after all
    # Fewer commands: the power moves in steps, the flow target by no less than this.
    power_step: float = 5.0
    target_step: float = 1.5
    # The boiler stops a degree or so over its flow target (seen 24-27 Dec 2026), and then waits
    # until the water is 10 K under it. So the target keeps this far over the water, and it is the
    # power that eases off.
    over_water_k: float = 4.0
    stops_most: int = 3  # it stops all the same: enough


@dataclass(frozen=True)
class WarmNeed:
    """The main rooms in a warm-up, and what their radiators take."""

    short: float  # K under their targets, by radiator size
    lead: float  # the one with the biggest radiator
    worst: float  # the one furthest short
    due: datetime  # the first of their rises
    open_kw: float  # rated, of every radiator open
    hold: float | None = None  # the water that holds the main rooms at their targets


@dataclass(frozen=True)
class WarmStart:
    average: float | None = None  # of the shortfall
    looked_at: datetime | None = None
    there: bool = False  # the rooms have arrived
    over: bool = False  # the least power was too much...
    over_kw: float = 0.0  # ...for this much radiator
    much_since: datetime | None = None  # over the ceiling at the least power
    much_mean: float = 0.0  # the water then
    much_at: datetime | None = None  # when it was last so
    # What is asked of the boiler; None while the warm-up asks for nothing.
    power: float | None = None
    target: float | None = None

    @property
    def on(self) -> bool:
        return self.power is not None

    def off(self) -> WarmStart:
        return replace(self, power=None, target=None, much_since=None, much_at=None)


def stepped(exact, last, step, low, high):
    """In steps, and not to and fro between two."""
    if exact <= low:
        return low
    if last is not None and last > low and abs(exact - last) < step * 0.75:
        return min(high, last)
    return min(high, max(low, float(round(exact / step) * step)))


def warm_step(
    warm: WarmStart,
    reading,
    need: WarmNeed | None,
    least: float,
    now: datetime,
    cfg: WarmStartConfig = WarmStartConfig(),
) -> WarmStart:
    """One look. ``need``: None when no main room is warming up from cold; ``least`` is the
    boiler's lowest power. The readings must be complete."""
    if need is None or need.open_kw <= 0:
        return warm.off()
    gap = (2 * need.lead + need.short) / 3
    share = 1.0
    if warm.looked_at is not None:
        share = max(0.0, min(1.0, (now - warm.looked_at) / cfg.average))
    average = gap if warm.average is None else warm.average + (gap - warm.average) * share
    warm = replace(warm, average=average, looked_at=now)
    there = need.worst < cfg.again_k if warm.there else need.worst <= cfg.there_k
    warm = replace(warm, there=there)
    if warm.over and need.open_kw >= warm.over_kw + cfg.more_kw:
        warm = replace(warm, over=False)
    if warm.over or there:
        return warm.off()

    left = gap - cfg.ahead * max(0.0, average - gap)
    before = max(0.0, min(1.0, (need.due - cfg.finish_early - now) / cfg.ease))
    if need.hold is None:
        behind = max(0.0, min(1.0, (left - cfg.near_k) / cfg.wide_k))
        ceiling = cfg.low + (cfg.hot - cfg.low) * behind
        ceiling = min(ceiling, cfg.finish + (cfg.hot - cfg.finish) * before)
    else:
        low, high = cfg.hold_range
        low = max(low, min(high, need.hold + cfg.hold_over))
        behind = max(0.0, min(1.0, (left - cfg.hold_near_k) / cfg.hold_wide_k))
        ceiling = low + (cfg.hot - low) * behind
        if before < 1:
            ceiling = min(ceiling, max(low, cfg.late_most) + (cfg.hot - cfg.late_most) * before)
    ceiling -= cfg.return_k * max(0.0, reading.ret - cfg.return_ease)

    mean = reading.mean
    much = reading.flame and reading.power <= least + 2 and mean > ceiling + cfg.too_much_k
    if much:
        if warm.much_since is None:
            warm = replace(warm, much_since=now, much_mean=mean)
        elif now - warm.much_since >= cfg.too_much_for:
            if mean > warm.much_mean - 0.5:
                return replace(warm, over=True, over_kw=need.open_kw).off()
            warm = replace(warm, much_since=now, much_mean=mean)
        warm = replace(warm, much_at=now)
    elif warm.much_at is not None:
        # One odd reading of the flame or its power proves nothing; cooler water does.
        odd = mean > ceiling + cfg.too_much_k and now - warm.much_at <= timedelta(seconds=25)
        if not odd:
            warm = replace(warm, much_since=None, much_at=None)

    # What the open radiators take at the ceiling (rated at 50 K over a room of 19 C), in % of
    # a 30 kW boiler. It need not be exact: the water's distance from the ceiling corrects it.
    holds = need.open_kw * (ceiling - 19) / 14
    exact = holds + cfg.power_per_k * (ceiling - mean)
    exact = min(exact, least + cfg.power_per_return_k * max(0.0, cfg.return_max - reading.ret))
    most = max(least, cfg.power)
    exact = max(least, min(most, exact))
    power = stepped(exact, warm.power, cfg.power_step, least, most)
    # Well over the water, or the flame would stop; and with the flame out as high as may be, so
    # that it soon lights again.
    wanted = max(reading.flow + cfg.over_water_k, ceiling + exact / 9 + 2)
    if not reading.flame and mean < ceiling:
        wanted = cfg.flow_max
    wanted = min(cfg.flow_max, wanted)
    target = warm.target
    close = target is not None and target < min(cfg.flow_max, reading.flow + cfg.over_water_k / 2)
    if target is None or close or abs(wanted - target) >= cfg.target_step:
        target = float(round(wanted))
    return replace(warm, power=power, target=target)
