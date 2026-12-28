"""Options for gentle heating; saved on their own, never via a control edit."""

from __future__ import annotations

import math
import re
from dataclasses import replace
from datetime import timedelta

from .gentle_house import HouseConfig

SECTION = "gentle"
# "on" gives it a sensor and a mode of its own, shadow or active, like every room and the boiler.
MODES = ("off", "on")
ENTITY_FIELDS = ("pump_entity", "supply_entity", "cap_entity", "stored_cap_entity")
DEFAULTS = {
    "mode": "off",
    # Is the boiler's pump running? And a flow sensor on the pipe, away from the heat
    # exchanger, which follows the radiators better than the boiler's own.
    "pump_entity": None,
    "supply_entity": None,
    # The boiler's power limit, a number that lapses unless it is sent again. Needed to be active.
    "cap_entity": None,
    # The limit kept in the boiler's memory, if it holds the one above down. Raised for hot water
    # at more power, and put back after it. Empty: never touched.
    "stored_cap_entity": None,
    # See gentle_rooms: main rooms lead the water and the power; comfort rooms are only
    # looked after more closely.
    "main_rooms": [],
    "comfort_rooms": [],
    "circulation_room": None,
    # Rooms that overshoot (close on reaching their level) and rooms that cool so fast that
    # any shortfall is worth a burn.
    "close_at_level_rooms": [],
    "starts_alone_rooms": [],
    # No heating between these but for a rise that is coming.
    "night_from": "22:00",
    "night_to": "07:00",
    "power_min": 31.0,
    # The warm-up from cold: its highest power, and the water (mean of flow and return) that the
    # radiators are eased down to this many minutes before their rooms are due.
    "cold_power": 60.0,
    "warm_finish": 44.0,
    "warm_finish_minutes": 10.0,
    # The limit put back when the conventional strategy has the boiler.
    "normal_power": 60.0,
    "aim_start": 35.0,
    "start_kw": 6.0,
    # Hot water. More power than ``normal_power`` also means this flow target, both only with
    # the radiators shut; the power eases off to hold the return near its limit.
    "water_power": 60.0,
    "water_flow": 75.0,
    "water_return": 60.0,
    # The same for the rest of a run once the power has eased off most of the way; no higher
    # than the one above: no change.
    "water_finish": 60.0,
}
ROOM_LISTS = ("main_rooms", "comfort_rooms", "close_at_level_rooms", "starts_alone_rooms")
TIMES = ("night_from", "night_to")
LIMITS = {
    "power_min": (10.0, 60.0),
    "cold_power": (20.0, 100.0),
    "warm_finish": (38.0, 50.0),
    "warm_finish_minutes": (0.0, 45.0),
    "normal_power": (20.0, 100.0),
    "aim_start": (31.0, 44.0),
    "start_kw": (1.0, 20.0),
    "water_power": (20.0, 100.0),
    "water_flow": (60.0, 80.0),
    "water_return": (45.0, 70.0),
    "water_finish": (45.0, 72.0),
}


# Applied at once, in the middle of a hot water run or a warm-up too; any other option needs a
# reload.
LIVE = ("water_power", "water_flow", "water_return", "water_finish")
LIVE += ("cold_power", "warm_finish", "warm_finish_minutes")


def _minutes(value) -> int | None:
    match = re.fullmatch(r"([01]\d|2[0-3]):([0-5]\d)(?::[0-5]\d)?", str(value))
    return int(match[1]) * 60 + int(match[2]) if match else None


def _in_range(value, key) -> bool:
    low, high = LIMITS[key]
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
        and low <= value <= high
    )


def gentle_config(config) -> dict:
    """The gentle section with defaults; anything unusable falls back to its default."""
    raw = config.get(SECTION) if isinstance(config, dict) else None
    raw = raw if isinstance(raw, dict) else {}
    out = {**DEFAULTS, **{k: raw[k] for k in DEFAULTS if k in raw}}
    if out["mode"] not in MODES:
        out["mode"] = "off"
    for key in (*ENTITY_FIELDS, "circulation_room"):
        out[key] = out[key] if isinstance(out[key], str) and out[key] else None
    for key in ROOM_LISTS:
        value = out[key] if isinstance(out[key], (list, tuple)) else []
        out[key] = [r for r in value if isinstance(r, str)]
    for key in TIMES:
        out[key] = str(out[key])[:5] if _minutes(out[key]) is not None else DEFAULTS[key]
    for key in LIMITS:
        out[key] = float(out[key]) if _in_range(out[key], key) else DEFAULTS[key]
    if out["cold_power"] < out["power_min"]:
        out["cold_power"] = out["power_min"]
    return out


def validation_error(values) -> str | None:
    """An error key for values that cannot be saved, or None."""
    if values.get("mode") not in MODES or any(_minutes(values.get(k)) is None for k in TIMES):
        return "gentle_invalid"
    if any(not _in_range(values.get(k), k) for k in LIMITS):
        return "gentle_invalid"
    if values["cold_power"] < values["power_min"]:
        return "gentle_invalid"
    if values.get("stored_cap_entity") and values["stored_cap_entity"] == values.get("cap_entity"):
        return "gentle_same_limit"
    main, comfort = set(values.get("main_rooms") or ()), set(values.get("comfort_rooms") or ())
    if main & comfort or values.get("circulation_room") in main | comfort:
        return "gentle_rooms_overlap"
    if values["mode"] != "off" and not main:
        return "gentle_needs_main_room"
    return None


def only_live_changed(old, new) -> bool:
    """Whether saved options differ only in what is read afresh at every look."""

    def rest(config):
        section = config.get(SECTION)
        if not isinstance(section, dict):
            return None
        kept = {k: v for k, v in section.items() if k not in LIVE}
        return {**config, SECTION: kept}

    return old != new and rest(old) is not None and rest(old) == rest(new)


def is_night(cfg, local) -> bool:
    now = local.hour * 60 + local.minute
    start, end = _minutes(cfg["night_from"]), _minutes(cfg["night_to"])
    return start <= now < end if start <= end else now >= start or now < end


def house_config(cfg, deep_cold=False) -> HouseConfig:
    base = HouseConfig()
    low, step = cfg["power_min"], base.boiler.power_step
    boiler = replace(
        base.boiler,
        aim_start=cfg["aim_start"],
        power_min=low,
        power_max=max(low, min(100.0, low + 2 * step)),
        deep_cold=deep_cold,
        deep_power=min(100.0, (low + 4 * step) // step * step),
        warm=replace(
            base.boiler.warm,
            power=cfg["cold_power"],
            finish=cfg["warm_finish"],
            finish_early=timedelta(minutes=cfg["warm_finish_minutes"]),
        ),
    )
    water = replace(
        base.water,
        power=cfg["water_power"],
        normal=cfg["normal_power"],
        power_min=low,
        flow=cfg["water_flow"],
        return_limit=cfg["water_return"],
        finish_limit=cfg["water_finish"],
    )
    return HouseConfig(boiler, replace(base.rooms, start_kw=cfg["start_kw"]), water)
