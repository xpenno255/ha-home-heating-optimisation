"""How warm the water must be to hold a room in this weather.

A room at its target loses heat in proportion to how much colder it is outside, and a radiator
gives it by how much hotter its water (mean of flow and return) is than the room, to the power
1.3. So the water that just holds a room at ``target`` is

    target + holding x (target - outdoor) ^ (1 / 1.3)

with one figure for the room and its radiator, its *holding*. It is learnt from hours in which the
room stayed level with its radiator open. Without it the water could only follow a shortfall, and
in the cold a room then rests some tenths under its target for good.

Pure functions.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

EMISSION = 1.3
HOLDING = 2.5  # until a room has its own
RANGE = (1.5, 4.0)


@dataclass(frozen=True)
class HoldingConfig:
    over: timedelta = timedelta(minutes=45)
    every: timedelta = timedelta(minutes=45)  # so each lesson has minutes of its own
    level_k: float = 0.15  # moved less than this in the whole of it
    colder_by: float = 8.0  # outside than in: with less there is too little to see
    share: float = 0.15  # of the way to what was seen


CFG = HoldingConfig()


def holding_water(target, outdoor, holding=None) -> float | None:
    """The mean water temperature that holds a room at ``target``."""
    if target is None or outdoor is None:
        return None
    holding = HOLDING if holding is None else holding
    return round(target + holding * max(0.0, target - outdoor) ** (1 / EMISSION), 1)


@dataclass(frozen=True)
class Look:
    at: datetime
    air: float
    water: float
    outdoor: float


def follow_level(looks: tuple, look: Look | None, holding, cfg=CFG) -> tuple:
    """(looks kept, holding): one look a minute while a radiator is open with its water going
    round; None when it is not, or something else heats the room, and it all begins afresh."""
    if look is None:
        return (), holding
    if looks and not timedelta() < look.at - looks[-1].at <= timedelta(minutes=3):
        looks = ()
    looks = (*looks, look)
    if look.at - looks[0].at < cfg.over:
        return looks, holding
    airs = [x.air for x in looks]
    half = len(looks) // 2
    early, late = (sum(part) / len(part) for part in (airs[:half], airs[half:]))
    level = max(airs) - min(airs) <= 2 * cfg.level_k and abs(late - early) <= cfg.level_k / 2
    mean = {k: sum(getattr(x, k) for x in looks) / len(looks) for k in ("air", "water", "outdoor")}
    colder = mean["air"] - mean["outdoor"]
    if level and colder >= cfg.colder_by and mean["water"] > mean["air"] + 5:
        seen = (mean["water"] - mean["air"]) / colder ** (1 / EMISSION)
        if RANGE[0] <= seen <= RANGE[1]:
            before = HOLDING if holding is None else holding
            holding = round(before + cfg.share * (seen - before), 3)
    return looks[-1:], holding


def usable_holding(stored) -> dict:
    """What was stored, without anything that cannot be used."""
    return {
        k: float(v)
        for k, v in (stored if isinstance(stored, dict) else {}).items()
        if isinstance(v, (int, float)) and not isinstance(v, bool) and RANGE[0] <= v <= RANGE[1]
    }
