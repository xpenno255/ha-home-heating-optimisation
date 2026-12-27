"""Gentle heating and the cylinder: when a hot water run is on, how hard to fire, how long it takes.

A *run* is the boiler heating the cylinder. Evohome begins and ends it, by its cylinder sensor. A
boost is only permission: it usually goes on after the run in it has ended, and counts for nothing
here. During a run the radiators are off (see ``gentle_rooms``), so that all the heat goes into
the cylinder, for a set time at the most.

The hot water valve's "off" is often heard late, up to 17 minutes. A run is therefore taken as
*probably over* once the boiler's relay and flame are both off and the cylinder was read at its
target during the run. That only lets the rooms start again, at once if the cylinder was read at
all of its target and three minutes later if it was just under: the cylinder's own controls and the
conventional strategy go by the valve. It is never concluded from a missing reading; and at a
higher target the cylinder must have been read at all of it.

The valve's "on" can be missed too. With hot water allowed, the cylinder far below its target, the
boiler called and the radiators' valve shut, the cylinder is what the boiler is called for.

With more *power* allowed than usual the boiler gives all of it while the return is cool, and eases
off as it warms, because a warm return condenses little and the coil can take no more. Once it has
eased off that far that little more would be condensed, the rest of the run may have a higher limit
on the return: there is no cool water left to gain by waiting for it.

Pure functions.
"""

from __future__ import annotations

import math
import statistics
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta


@dataclass(frozen=True)
class WaterConfig:
    most: timedelta = timedelta(minutes=75)  # radiators off for this long at the most...
    most_high: timedelta = timedelta(minutes=120)  # ...or this, to a high target
    high_target: float = 55.0
    near_k: float = 1.0  # of the target: Evohome stops there, give or take a report
    quiet: timedelta = timedelta(seconds=60)
    relit: timedelta = timedelta(seconds=10)  # a call or flame that can only be for this
    same_run: timedelta = timedelta(minutes=10)  # a valve heard off and on again: one run
    reheat_k: float = 5.0  # Evohome heats again this far under the target
    distrust: timedelta = timedelta(minutes=30)  # valve still on: it is not over after all
    unheard: timedelta = timedelta(seconds=60)  # give the valve's own message this long
    unheard_most: timedelta = timedelta(minutes=25)  # Evohome repeats it every 20
    tank_fresh: timedelta = timedelta(minutes=75)  # the sensor reports at least hourly
    # More power. ``power`` at or under ``normal`` leaves the boiler as it always was.
    power: float = 60.0
    normal: float = 60.0
    power_min: float = 31.0
    power_step: float = 5.0
    flow: float = 75.0
    return_limit: float = 60.0
    finish_limit: float = 60.0  # for the rest of the run; at or under the other: no change
    finish_share: float = 0.3  # ...once this little of the extra power is left
    finish_after: timedelta = timedelta(minutes=6)  # of more power
    finish_sure: timedelta = timedelta(seconds=20)
    ease_over_k: float = 10.0  # full power up to this far under the limit
    ease_past_k: float = 2.0  # least power from here
    too_hot_k: float = 6.0  # over the flow target: normal power for the rest of the run
    stops_most: int = 3  # the same when the boiler keeps stopping by itself
    # How long a run takes: minutes, and minutes per kelvin; 27 runs of December 2026.
    base: float = 2.0
    per_k: float = 1.14
    high_extra: float = 30.0  # the coil takes ever less, and the sensor may be silent
    keep: int = 10
    min_climb: float = 8.0


CFG = WaterConfig()
REMEMBERED = timedelta(hours=6)  # over a restart
LONGEST = 110.0  # minutes a run is expected to take at the most


@dataclass(frozen=True)
class WaterReading:
    """The cylinder and its boiler now; None for anything not known."""

    valve: bool | None  # Evohome's hot water valve, or its demand
    call: bool | None  # the boiler's relay
    flame: bool | None
    tank: float | None = None
    tank_at: datetime | None = None  # when it was reported
    goal: float | None = None  # as confirmed; None while it is not
    boost: bool = False
    heating: bool | None = None  # the radiators' zone valve
    rooms: bool | None = None  # a radiator is open or being opened


@dataclass(frozen=True)
class WaterRun:
    since: datetime
    ends_by: datetime  # radiators come back by then, whatever happens
    goal: float | None = None
    tank: float | None = None  # when it began
    fired: bool = False  # the boiler's relay has been on
    call: bool | None = None  # as last heard
    new_call: bool = False  # heard to come on since it seemed over, and not for a radiator yet
    quiet_since: datetime | None = None
    over_at: datetime | None = None  # probably over, though the valve still reads on
    done: bool = False  # ...with the cylinder read at all of its target
    relit_since: datetime | None = None
    off_since: datetime | None = None  # the valve reads off
    boost: bool = False
    stops: int = 0
    lit: bool = False
    tamed: str | None = None  # why it goes on at normal power
    cap: float | None = None
    whole: bool = True  # from a cylinder left to cool, seen without a gap: it may teach
    powered_at: datetime | None = None  # it has had more power without a break
    eased_since: datetime | None = None  # little of it is left
    finishing: bool = False  # with the higher limit on the return, to the end of the run
    high: bool = False  # it has had a high target, and stays so whatever becomes of that

    @property
    def going(self) -> bool:
        return self.over_at is None and self.off_since is None


def _begin(reading, now, cfg, whole=True) -> WaterRun:
    high = reading.goal is not None and reading.goal >= cfg.high_target
    ends_by = now + (cfg.most_high if high else cfg.most)
    boost = reading.boost
    return WaterRun(now, ends_by, reading.goal, reading.tank, boost=boost, whole=whole, high=high)


def water_step(run: WaterRun | None, reading: WaterReading, now: datetime, cfg=CFG):
    """(run or None, what happened or None) after one look."""
    if run is None:
        return (_begin(reading, now, cfg), "started") if reading.valve else (None, None)
    if reading.valve is None:
        return replace(run, whole=False, quiet_since=None), None
    raised = None not in (reading.goal, run.goal) and reading.goal >= run.goal + 0.5
    if reading.goal is not None and reading.goal != run.goal:
        run = replace(run, goal=reading.goal, quiet_since=None if raised else run.quiet_since)
        if reading.goal >= cfg.high_target:  # raised after it began
            run = replace(run, high=True, ends_by=max(run.ends_by, run.since + cfg.most_high))
    in_run = reading.tank_at is not None and reading.tank_at >= run.since
    tank = reading.tank if in_run else None
    # At a high target nothing less than all of it, even should the target have been lowered.
    enough = None if run.goal is None else run.goal - cfg.near_k
    if run.high and enough is not None:
        enough = max(run.goal, cfg.high_target)
    reached = None not in (tank, enough) and tank >= enough
    if not reading.valve:
        if run.off_since is None:
            return replace(run, off_since=now, quiet_since=None), "ended" if run.going else None
        # Heard off with the cylinder still cold, and soon on again: a false report.
        done = run.over_at or reached or now - run.off_since >= cfg.same_run
        return (None, None) if done else (run, None)
    if run.off_since is not None:
        if run.over_at or reached or now - run.off_since >= cfg.same_run:
            return _begin(reading, now, cfg, whole=False), "started"
        return replace(run, off_since=None), "resumed"

    event = None
    if run.over_at:
        cold = None not in (tank, run.goal) and reading.tank_at > run.over_at
        if cold and tank <= run.goal - cfg.reheat_k + 0.5:
            return _begin(reading, now, cfg, whole=False), "started"  # water was used: a new run
        # The boiler is called again, and not for the radiators. Their zone valve may be heard
        # as open long after it shut, and gentle heating may be keeping the flame out, so a new
        # call with every radiator shut will do. One that merely goes on proves nothing, and
        # neither does one whose beginning was not heard. An unknown radiator only delays it.
        new = run.new_call or (reading.call is True and run.call is False)
        new = new and reading.call is not False and reading.rooms is not True
        run = replace(run, new_call=new)
        relit = (reading.flame and reading.heating is False) or (new and reading.rooms is False)
        run = replace(run, relit_since=(run.relit_since or now) if relit else None)
        wanted = raised or (reading.boost and not run.boost and not reached)
        wanted = wanted or (relit and now - run.relit_since >= cfg.relit)
        if wanted or now - run.over_at >= cfg.distrust:
            run = replace(run, over_at=None, relit_since=None, quiet_since=None)
            run = replace(run, fired=False, new_call=False, done=False)
            event = "resumed"
    if reading.flame is not None:
        stopped = run.lit and not reading.flame and reading.call is True
        run = replace(run, lit=reading.flame, stops=run.stops + stopped)
    call = run.call if reading.call is None else reading.call
    run = replace(run, fired=run.fired or call is True, call=call, boost=reading.boost)
    quiet = run.fired and reading.call is False and reading.flame is False
    quiet_since = (run.quiet_since or now) if quiet else None
    run = replace(run, quiet_since=quiet_since)
    if run.going and quiet and reached and now - quiet_since >= cfg.quiet:
        return replace(run, over_at=now, done=tank >= run.goal), "probably_over"
    return run, event


def unheard_since(since, reading: WaterReading, allowed, now: datetime, cfg=CFG):
    """Since when the boiler must be heating the cylinder with the valve still heard as shut.

    ``allowed``: Evohome has hot water on now. None: nothing says so.
    """
    known = None not in (reading.tank, reading.goal, reading.tank_at)
    if not known or now - reading.tank_at > cfg.tank_fresh:
        return None
    under = reading.goal - reading.tank
    cold = under >= (cfg.near_k if since else cfg.reheat_k + 0.5)
    called = reading.valve is False and reading.call is True and reading.heating is False
    return (since or now) if allowed is True and called and cold else None


def taken_as_on(since: datetime | None, now: datetime, cfg=CFG) -> bool:
    """Whether that has lasted long enough, and not so long that it cannot be true."""
    return since is not None and cfg.unheard <= now - since < cfg.unheard_most


def radiators_off(run: WaterRun | None, now: datetime) -> bool:
    return run is not None and now < run.ends_by


# -- power ----------------------------------------------------------------


def water_power(
    run: WaterRun, flow, ret, sealed: bool, now: datetime, cfg=CFG
) -> tuple[WaterRun, float | None]:
    """The run, and its power limit in %; None: the boiler's usual power and flow target.

    ``sealed``: no radiator is open, so the hotter water stays between boiler and cylinder.
    """
    if cfg.power <= cfg.normal or not run.going or None in (flow, ret) or not sealed:
        return replace(run, cap=None, powered_at=None, eased_since=None), None
    if run.tamed is None:
        if flow >= cfg.flow + cfg.too_hot_k:
            run = replace(run, tamed="water_too_hot")
        elif run.stops >= cfg.stops_most:
            run = replace(run, tamed="boiler_kept_stopping")
    if run.tamed:
        return replace(run, cap=None), None
    run = replace(run, powered_at=run.powered_at or now)
    limit = max(cfg.return_limit, cfg.finish_limit) if run.finishing else cfg.return_limit
    low, high = limit - cfg.ease_over_k, limit + cfg.ease_past_k
    share = max(0.0, min(1.0, (high - ret) / (high - low)))
    exact = cfg.power_min + (cfg.power - cfg.power_min) * share
    cap = min(cfg.power, max(cfg.power_min, round(exact / cfg.power_step) * cfg.power_step))
    if run.cap is not None and cap != run.cap and abs(exact - run.cap) < cfg.power_step * 0.75:
        cap = min(cfg.power, run.cap)  # not to and fro between two steps
    eased = cap <= cfg.power_min + (cfg.power - cfg.power_min) * cfg.finish_share
    since = (run.eased_since or now) if eased else None
    if since and now - since >= cfg.finish_sure and now - run.powered_at >= cfg.finish_after:
        run = replace(run, finishing=True)  # from the next look
    return replace(run, cap=cap, eased_since=since), cap


# -- how long -------------------------------------------------------------


def expected_minutes(goal, tank, lessons=(), cfg=CFG) -> float:
    """From the first call until the rooms can have the boiler: for planning, never to end a run."""
    if goal is None or tank is None:
        goal, tank = goal or 50.0, 20.0
    paces = [cfg.per_k] + [e["pace"] for e in lessons][-cfg.keep :]
    minutes = cfg.base + statistics.median(paces) * max(0.0, goal - tank)
    if goal >= cfg.high_target:
        minutes += cfg.high_extra
    return round(min(LONGEST, max(5.0, minutes)), 1)


def lesson(run: WaterRun, tank, ended_at, cfg=CFG) -> dict | None:
    """What a run that ended teaches; None from a reheat, a high target or one not finished."""
    if (
        not run.whole
        or None in (run.goal, run.tank, tank)
        or run.high
        or tank < run.goal - cfg.near_k
    ):
        return None
    climb, minutes = run.goal - run.tank, (ended_at - run.since).total_seconds() / 60
    if climb < cfg.min_climb or minutes <= cfg.base:
        return None
    pace = round((minutes - cfg.base) / climb, 3)
    return {"run": run.since.isoformat(), "pace": pace} if 0.2 <= pace <= 6 else None


def usable_lessons(stored) -> list:
    def good(e):
        pace = e.get("pace") if isinstance(e, dict) else None
        real = isinstance(pace, (int, float)) and not isinstance(pace, bool)
        return real and math.isfinite(pace) and 0.2 <= pace <= 6

    return [e for e in stored if good(e)][-CFG.keep :] if isinstance(stored, list) else []


# -- over a restart ---------------------------------------------------------

_TIMES = (
    "since",
    "ends_by",
    "quiet_since",
    "over_at",
    "relit_since",
    "off_since",
)


def store(run: WaterRun | None) -> dict | None:
    if run is None:
        return None
    # Not what changes at every look: it is written to disk.
    now_only = {"quiet_since": None, "relit_since": None}
    now_only |= {"powered_at": None, "eased_since": None}
    out = asdict(replace(run, **now_only, call=None, lit=False, cap=None))
    return out | {k: out[k].isoformat() for k in _TIMES if out[k]}


def restore(stored, now: datetime) -> WaterRun | None:
    """The run that was on when Home Assistant stopped, with the time limit it had, passed or
    not: a valve that is stuck on must not turn the radiators down afresh. None if too old."""
    try:
        data = {k: stored[k] for k in WaterRun.__dataclass_fields__ if k in stored}
        data |= {k: datetime.fromisoformat(data[k]) for k in _TIMES if data.get(k)}
        run = WaterRun(**data)
        numbers = all(isinstance(v, (int, float, type(None))) for v in (run.goal, run.tank))
        fresh = run.since <= now < run.since + REMEMBERED
        return replace(run, whole=False) if numbers and type(run.stops) is int and fresh else None
    except AttributeError, TypeError, ValueError, KeyError:
        return None
