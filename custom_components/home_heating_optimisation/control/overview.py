"""One sensor carrying every room's live figures, for the HHO rooms card."""

from __future__ import annotations

from datetime import timedelta

from homeassistant.components.sensor import SensorEntity
from homeassistant.core import callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.util import dt as dt_util

from ..const import DOMAIN, NAME, VERSION
from .comfort.coordinator import STATE_FAILED

ENTITY_ID = f"sensor.{DOMAIN}_rooms_overview"
# A comfort target lowered by at least this much (a schedule step down, the away setback)
# leaves the room to cool: until it has, being over the target is not an overshoot.
COOLING_DROP_K = 0.25
# The card calls figures older than 10 minutes stale. In a quiet house nothing in them moves
# for longer than that, so while the rooms' cycles keep running they are published again.
HEARTBEAT = timedelta(minutes=5)
# The room has cooled once it is this close to the lowered target.
COOLING_DONE_K = 0.15


def _round(value, digits=1):
    return None if value is None else round(float(value), digits)


def _demand(controls, c):
    """The room's Evohome heat demand in %, from its primary thermostat (None if unknown)."""
    state = controls.hass.states.get(c._config.get("primary_climate") or "")
    try:
        value = float(state.attributes.get("heat_demand")) if state else None
    except TypeError, ValueError:
        return None
    return None if value is None or not 0 <= value <= 1 else round(value * 100)


def cooling_step(mark, last, d):
    """``(mark, last)`` after this cycle, for a room that is cooling to a lowered target.

    ``mark`` is why the room's comfort target came down while the room was warmer than it
    (``away`` or ``schedule``), or None; ``last`` is the comfort target and away setback
    seen on the cycle before. The mark goes when the room has cooled, when the target
    goes back up, and when a pre-heat takes the room over; a cycle without a room
    reading (a sensor not yet heard after a restart) leaves it alone. A room first seen with the
    away setback already on (nothing remembered from before a restart) is taken to be
    cooling to it.
    """
    comfort = d.target_ot
    if comfort is None:
        return mark, last
    away = d.away_setback_k or 0.0
    if last is None:
        mark = mark or ("away" if away > 0 else None)
    else:
        change = comfort - last[0]
        if change <= -COOLING_DROP_K:
            mark = "away" if away > last[1] else "schedule"
        elif change >= COOLING_DROP_K:
            mark = None
    air, target = d.air_temp, d.air_setpoint
    # Only a reading can show the room has cooled: without one the mark stands.
    cooled = air is not None and target is not None and air - target < COOLING_DONE_K
    if mark and (d.preheating or cooled):
        mark = None
    return mark, (comfort, away)


def spread_lift(d):
    """The heat-spreading lift in the target sent to Evohome, or None when it is not in it.

    The room cycle says whether it is: a lift stands in for the overdrive when it is the
    larger of the two, gives way to predictive braking, and 0.0 is still a lift (it takes a
    negative overdrive off).
    """
    return d.spread_k if d.spread_applied else None


def _room_note(controls, room_id, d):
    """One line of warning: the room's control has failed, or its sensor needs attention."""
    if d.state == STATE_FAILED:
        return "HHO cannot control this room · Evohome schedule in charge"
    watch = getattr(getattr(controls, "heating", None), "sensor_watch", None)
    try:
        return watch.note(room_id) if watch is not None else None
    except Exception:  # noqa: BLE001 - a note must never break the card
        return None


def room_view(controls, room_id, c, preheat, cooling=None):
    """What the card shows for one room."""
    d = c.data
    plan = preheat.get(room_id) or {}
    if d is not None and d.preheating:
        pre = {"status": "active", "warm_by": plan.get("warm_by")}
    elif plan.get("planned_start") and not plan.get("started"):
        pre = {"status": "planned", "starts": plan["planned_start"], "warm_by": plan.get("warm_by")}
    else:
        pre = None
    climate = c._config.get("primary_climate")
    if d is None:
        return {
            "id": room_id,
            "name": c.room_name,
            "state": "no_data",
            "preheat": pre,
            "climate": climate,
        }
    target = d.preheat_setpoint if d.preheating else d.air_setpoint
    push = d.preheat_push_k if d.preheating else d.overdrive_k
    demand = _demand(controls, c)
    return {
        "id": room_id,
        "name": c.room_name,
        "state": d.state,
        "air": _round(d.air_temp, 2),
        "target": _round(target, 2),
        "overdrive": _round(push),
        "spread": _round(spread_lift(d)),
        "cooling": cooling,
        "comfort": _round(d.target_ot, 2),
        "away": _round(d.away_setback_k),
        "evohome": _round(d.zone_setpoint),
        "evohome_temp": _round(d.zone_temp),
        "demand": demand,
        "calling": bool(demand),
        "preheat": pre,
        "climate": climate,
        "sensor_note": _room_note(controls, room_id, d),
    }


def away_view(controls):
    """The away setback for the card's top line: status and degrees, or nothing."""
    away = getattr(controls, "away", None)
    if away is None:
        return {}
    return {"away_status": away.status, "away_setback": _round(away.setback_k)}


def paused_view(controls):
    """Why the integration is stood down (the Evohome controller is away or off), or nothing."""
    try:
        reason = controls.passive_reason()
    except Exception:  # noqa: BLE001 - the overview must never break on the controller check
        return {}
    return {"paused": reason} if reason else {}


def house_view(controls):
    b = controls.boiler.data if controls.boiler else None
    if b is None:
        return {**away_view(controls), **paused_view(controls)}
    return {
        **away_view(controls),
        **paused_view(controls),
        "outdoor": _round(b.outdoor_temp),
        "flow": _round(b.current_flow),
        "flow_target": _round(b.flow_setpoint),
        "return": _round(b.return_temperature_used),
        "burner": bool(b.burner_power) if b.burner_power is not None else None,
        "mode": b.mode,
    }


def _float(hass, entity_id):
    state = hass.states.get(entity_id or "")
    try:
        return float(state.state) if state else None
    except TypeError, ValueError:
        return None


def hot_water_view(controls):
    """The cylinder: temperature, target, Evohome's schedule state and whether it is charging."""
    heating = controls.heating
    dhw = getattr(heating, "dhw", None)
    cutoff = getattr(heating, "dhw_cutoff", None)
    cfg = dict(getattr(cutoff, "cfg", None) or {})
    cfg.update({k: v for k, v in (getattr(dhw, "cfg", None) or {}).items() if v})
    boiler = controls.boiler
    cylinder = cfg.get("cylinder_temp_entity") or (
        boiler._config.get("cylinder_temp_entity") if boiler else None
    )
    heater = controls.hass.states.get(cfg.get("water_heater_entity") or "")
    if heater is None and cylinder is None:
        return None
    attrs = heater.attributes if heater else {}
    mode = attrs.get("mode") if isinstance(attrs.get("mode"), dict) else {}
    view = {
        "entity": cfg.get("water_heater_entity"),
        "temp": _round(_float(controls.hass, cylinder)),
        "target": _round(attrs.get("temperature")),
        "mode": mode.get("mode"),
        "until": mode.get("until"),
        "charging": bool(boiler.data.dhw_active) if boiler and boiler.data else None,
        "scheduled_on": None,
        "next_change": None,
        "next_state": None,
        "visitor": None,
    }
    cloud = controls.hass.states.get(cfg.get("cloud_entity") or "")
    status = cloud.attributes.get("status") if cloud else None
    setpoints = status.get("setpoints") if isinstance(status, dict) else None
    if isinstance(setpoints, dict):
        this = str(setpoints.get("this_sp_state") or "").lower()
        view["scheduled_on"] = this == "on" if this in ("on", "off") else None
        view["next_change"] = setpoints.get("next_sp_from")
        view["next_state"] = setpoints.get("next_sp_state")
    if dhw is not None:
        try:
            view["visitor"] = bool(dhw._visitor_live(dt_util.utcnow()))
        except Exception:  # noqa: BLE001 - the overview must never break on the DHW store
            view["visitor"] = None
    return view


class RoomsOverviewSensor(SensorEntity, RestoreEntity):
    """State: rooms calling for heat. Attributes: every room's figures and the boiler's."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_icon = "mdi:home-thermometer"
    # Live view only: the room lists change every minute and are already recorded elsewhere.
    _unrecorded_attributes = frozenset({"rooms", "house", "hot_water", "checked_at"})

    def __init__(self, controls):
        self.controls = controls
        self.entity_id = ENTITY_ID
        self._attr_unique_id = f"{controls.entry.entry_id}:system:rooms_overview"
        self._attr_name = "Rooms overview"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, controls.entry.entry_id)},
            name=NAME,
            sw_version=VERSION,
            manufacturer=NAME,
            model="Heating control and analytics",
        )
        self._snapshot = None
        self._published_at = None
        # Per room: why it is cooling to a lowered target, and the target it last had.
        self._cooling = {}
        self._comfort = {}

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        self._restore(await self.async_get_last_state())
        sources = [c for c in (self.controls.boiler, *self.controls.rooms.values()) if c]
        for coordinator in sources:
            self.async_on_remove(coordinator.async_add_listener(self._changed))
        self._changed()

    def _restore(self, last):
        """Carry the cooling marks over a restart, so a room mid-cool is not an overshoot."""
        rooms = last.attributes.get("rooms") if last is not None else None
        for room in rooms if isinstance(rooms, list) else []:
            try:
                room_id, comfort = room["id"], float(room["comfort"])
                away = float(room.get("away") or 0.0)
            except KeyError, TypeError, ValueError:
                continue
            self._comfort[room_id] = (comfort, away)
            if room.get("cooling") in ("away", "schedule"):
                self._cooling[room_id] = room["cooling"]

    def _cooling_now(self, room_id, c):
        # While a room is still starting up its readings are not yet the room's own (a
        # thermostat's restored value, a target worked out before the sensor is heard):
        # they neither end a mark nor start one.
        if c.data is None or c.data.state in ("no_data", STATE_FAILED):
            return self._cooling.get(room_id)
        mark, last = cooling_step(self._cooling.get(room_id), self._comfort.get(room_id), c.data)
        if last is not None:
            self._comfort[room_id] = last
        if mark:
            self._cooling[room_id] = mark
        else:
            self._cooling.pop(room_id, None)
        return mark

    def _preheat(self):
        optimum = getattr(self.controls.heating, "optimum", None)
        try:
            return optimum.preheat_report()["rooms"] if optimum else {}
        except Exception:  # noqa: BLE001 - the overview must never break on the planner
            return {}

    @callback
    def _changed(self):
        preheat = self._preheat()
        rooms = [
            room_view(self.controls, rid, c, preheat, self._cooling_now(rid, c))
            for rid, c in self.controls.rooms.items()
        ]
        try:
            hot_water = hot_water_view(self.controls)
        except Exception:  # noqa: BLE001 - the overview must never break on hot water
            hot_water = None
        snapshot = {"rooms": rooms, "house": house_view(self.controls), "hot_water": hot_water}
        now = dt_util.utcnow()
        quiet = snapshot == self._snapshot
        if quiet and self._published_at is not None and now - self._published_at < HEARTBEAT:
            return
        self._snapshot, self._published_at = snapshot, now
        self._attr_native_value = sum(1 for r in rooms if r.get("calling"))
        self._attr_extra_state_attributes = {
            **snapshot,
            "card_version": VERSION,
            "checked_at": now.isoformat(),
        }
        if self.hass is not None:
            self.async_write_ha_state()
