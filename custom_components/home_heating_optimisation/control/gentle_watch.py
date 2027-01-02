"""Gentle heating at work: it reads the house, asks for the plan and has it carried out.

Its mode is ``shadow`` or ``active``, like a room's or the boiler's.

*Active*: the readings are real, the flow target and the power limit are held by
``gentle_boiler``, and each room's coordinator asks ``room_target`` what to tell its zone, so
manual holds, open windows and read-back stay as they are. The boiler coordinator stands aside
while ``boiler_target`` gives a value. Whenever gentle heating is not steering (hot water, the
night, a missing reading, the boiler not in auto, this timer failing) that value is None and the
conventional strategy simply has the boiler and the rooms. A fault ends it until someone
chooses ``active`` again.

With ``nights`` on it also steers through the night and for rooms outside their operating window,
which are then held at their scheduled temperature as it is.

*Shadow*: nothing is sent. The conventional strategy is running the boiler, so the flame, the
call and the pump do not follow the plan. They are imagined to (a planned burn has its flame, an
open room keeps the call and the pump on) while every temperature is the real one. So the shadow
shows when gentle heating would start and stop and which rooms it would open, not how the water
or the rooms would then have behaved.
"""

from __future__ import annotations

import logging
import math
from dataclasses import asdict, replace
from datetime import timedelta

from homeassistant.core import callback
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.util import dt as dt_util

from ..dhw.cutoff_policy import cloud_on, cutoff_config
from ..dhw.policy import dhw_config, planned_target, read_allowed, read_mode
from .boiler.const import CONF_CYLINDER_TEMP_ENTITY
from .boiler.core.gentle import BURN, HOT_WATER, NO_READINGS, REST, GentleReading
from .gentle_boiler import BoilerHold, StoredLimit
from .gentle_heat import Look, follow_level, usable_holding
from .gentle_house import house_step, initial_house
from .gentle_policy import gentle_config, house_config, is_night
from .gentle_rooms import SHUT, WELL_OPEN, GentleRoom, GentleRoomsState
from .gentle_warmup import RoomNow, Warmth, follow, learn, seed, usable
from .gentle_water import (
    WaterReading,
    expected_minutes,
    lesson,
    radiators_off,
    restore,
    store,
    taken_as_on,
    unheard_since,
    usable_lessons,
    water_step,
)

_LOGGER = logging.getLogger(__name__)

EVERY = timedelta(seconds=10)
# Older than this a reading is not used. The room cycle runs every one to ten minutes.
BOILER_FRESH = timedelta(minutes=8)
ROOM_FRESH = timedelta(minutes=15)
PUBLISH_EVERY = timedelta(minutes=1)
NO_READINGS_AFTER = timedelta(minutes=2)
READINGS_BACK_FOR = timedelta(minutes=2)
KEEP_STORED = timedelta(minutes=5)  # the boiler's stored limit up without a use for it
# A plan older than this is not carried out: the timer or the plan has failed.
PLAN_FRESH = timedelta(seconds=90)
# A room in one of these states is under HHO's control, or would be if it were not in shadow.
CONTROLLED = ("active", "preheat")
# A run that begins this soon after the last is a reheat: it says little of a whole one.
REHEAT_WITHIN = timedelta(minutes=60)
# At night the boiler is normal control's from this long before hot water is due, so that a burn
# has ended, until it is heard to have begun or for this long. Not with the cylinder this warm.
CHARGE_BEFORE, CHARGE_UNHEARD = timedelta(minutes=10), timedelta(minutes=25)
CHARGE_UNDER_K = 3.0
NO_ROOMS = "HHO is running none of the rooms"


class GentleWatch:
    def __init__(self, hass, controls):
        self.hass, self.controls = hass, controls
        self._timer = None
        self._listeners = []
        self._published_at = None
        self.last_burn_at = None
        self.aim = None  # where a restart takes the water temperature up again
        self.cold_at = None  # and the warm-up from cold, when it began
        self.mode = "shadow"
        self.deep_cold = False  # whether deep cold may have warmer water and more power
        self.nights = False  # whether the rooms are held through the night too
        self.fault = None
        self.boiler = None
        self.stored = StoredLimit(
            hass,
            lambda: controls.can_write("boiler"),
            controls.gentle_save_limit,
            self._command,
            controls.gentle_stored_limit,
        )
        self._tasks = {}
        self._was_steering = False
        self._had_boiler = False, None  # and the flow target asked for hot water
        self._ways = {}  # room_id -> open, low or left, as last carried out
        self.lessons = {}  # what each room's warm-ups have taught
        self.holding = {}  # how warm the water must be to hold each main room: ``gentle_heat``
        self.last_warmups = {}  # room_id -> how its last one went
        self.water = None  # the hot water run, in either mode
        self.water_lessons = []
        self.water_ended = None  # when the last run did
        self.water_seen, self.last_water = {}, None  # what this run reached, and the last one
        self._water_looked = False
        self._unheard = None  # since when hot water must be on, the valve not heard to open
        self._water_kept = None
        self._extra_at = None  # when hot water last got more power
        self._water_ends = None  # also in the minutes after the run
        self.reset()

    def reset(self):
        self.state = self.plan = self.reading = self.rooms = None
        self.status = "off"
        self.error = self.blocked = None
        self._climbs, self._since = {}, None
        self._looks = {}
        self._holding_now = False  # ``nights``, but for the minutes before hot water
        self._taken = {}  # room_id -> until when a warm-up begun has it
        self._missing_since = self._back_since = self._stepped_at = None

    @property
    def cfg(self):
        return gentle_config(self.controls.heating.config)

    def start(self):
        if self.cfg["mode"] == "off" and not self.stored.held:
            return
        self.status = "starting" if self.cfg["mode"] != "off" else "off"
        self._timer = async_track_time_interval(self.hass, self._tick, EVERY)

    @callback
    def stop(self):
        if self._timer:
            self._timer()
        self._timer = None

    async def hand_back(self):
        """Once, before the integration stops: do not leave the boiler limited."""
        self.stop()
        for task in self._tasks.values():
            task.cancel()
        if self.boiler and self.boiler.held:
            await self.boiler.release(self.cfg["normal_power"])
        await self.stored.hand_back()

    def restore(self, memory):
        """What a restart needs: when the radiators were last hot, and how warm the water was."""
        memory = memory if isinstance(memory, dict) else {}
        burnt, aim, cold = (memory.get(k) for k in ("last_burn_at", "aim", "cold_at"))
        self.last_burn_at = dt_util.parse_datetime(burnt) if isinstance(burnt, str) else None
        self.cold_at = dt_util.parse_datetime(cold) if isinstance(cold, str) else None
        # It is saved as a phase begins, and a burn from cold is a burn: one cut short by a
        # restart is taken up again, not begun anew.
        if self.cold_at and (self.last_burn_at is None or self.last_burn_at < self.cold_at):
            self.last_burn_at = self.cold_at
        self.aim = float(aim) if isinstance(aim, (int, float)) else None
        self.lessons = usable(memory.get("warmups"))
        self.holding = usable_holding(memory.get("holding"))
        water = memory.get("water")
        water = water if isinstance(water, dict) else {}
        self.water = restore(water.get("run"), dt_util.utcnow())
        self.water_lessons = usable_lessons(water.get("lessons"))
        ended = water.get("ended")
        self.water_ended = dt_util.parse_datetime(ended) if isinstance(ended, str) else None

    def water_memory(self):
        return {
            "run": store(self.water),
            "lessons": self.water_lessons,
            "ended": self.water_ended.isoformat() if self.water_ended else None,
        }

    def set_mode(self, mode):
        """Start afresh: what the shadow imagined of the boiler is not how it stands."""
        history = self.state.rooms.history if self.state else ()
        self.reset()
        self.mode, self._history = mode, history
        if mode == "active":
            self.fault = None
        self.status = "starting"

    # --- what the coordinators ask -------------------------------------------------------

    @property
    def steering(self) -> bool:
        """Gentle heating runs the house now (the rooms, and but for hot water the boiler)."""
        return bool(
            self.mode == "active"
            and self._timer
            and self.plan
            and self.status != REST
            and self._stepped_at
            and dt_util.utcnow() - self._stepped_at <= PLAN_FRESH
        )

    def boiler_target(self) -> float | None:
        return self.plan.target if self.steering else None

    def room_target(self, room_id) -> tuple[bool, float | None]:
        return (True, self.plan.told.get(room_id)) if self.steering else (False, None)

    def room_held(self, room_id) -> bool:
        """Whether a room outside its operating window is gentle heating's all the same."""
        until = self._taken.get(room_id)
        warming = until is not None and dt_util.utcnow() < until
        # With a window open in every room there is none to run, but that is the windows' doing:
        # let go for it, the room would be taken up again at the next look.
        idle = self.mode == "active" and self.blocked == NO_ROOMS
        return (self.steering or idle) and (self._holding_now or warming)

    def _keep_water(self):
        """Save what a restart needs of the run as soon as it changes, not at the next phase."""
        memory = self.water_memory()
        if memory != self._water_kept:
            self._water_kept = memory
            self.controls.gentle_remember()

    def room_until(self, room_id):
        """When a radiator turned down for hot water must be back at the latest, or None."""
        if not self.steering or room_id not in self.plan.state.rooms.low:
            return None
        return self._water_ends

    def water_flow(self) -> float | None:
        """The flow target for hot water at more power, or None: the usual one."""
        return self.plan.water_flow if self.steering else None

    def _water_cap(self) -> float | None:
        return self.plan.cap if self.water_flow() is not None else None

    def _stored_wanted(self) -> float | None:
        """What the limit in the boiler's memory must be raised to, or None: as it was."""
        cfg = self.cfg
        # The same for hot water and the warm-up after it, so one can take it over from the other.
        # The limit that lapses keeps each to its own power.
        most = max(cfg["water_power"], cfg["cold_power"])
        if not cfg["stored_cap_entity"] or most <= cfg["normal_power"] or not self.steering:
            return None
        if self.water_flow() is not None or self._warm_power():
            return most
        # A radiator opening for a minute is no reason to write to the boiler's memory again, and
        # neither are the minutes between hot water and the warm-up.
        run, now = self.water, dt_util.utcnow()
        going = run is not None and run.going and run.tamed is None and radiators_off(run, now)
        soon = self.state.boiler.warm.on or (
            cfg["cold_power"] > cfg["normal_power"] and self.state.demand.warming > 0
        )
        lately = self._extra_at is not None and now - self._extra_at <= KEEP_STORED
        return most if self.stored.raising and (going or soon) and lately else None

    def _warm_power(self) -> bool:
        """The warm-up from cold is asking for more power than the stored limit usually allows."""
        plan = self.plan
        warm = plan.state.boiler.phase == BURN and plan.state.boiler.warm.on
        return warm and plan.cap is not None and plan.cap > self.cfg["normal_power"]

    def add_listener(self, listener):
        self._listeners.append(listener)
        return lambda: self._listeners.remove(listener)

    # --- inputs ----------------------------------------------------------------------

    def _fresh(self, entity, now, limit=BOILER_FRESH):
        state = self.hass.states.get(entity) if entity else None
        if state is None or state.attributes.get("restored"):
            return None
        # A report that arrived just after this tick's time is a moment old, not wrong.
        age = max(timedelta(), now - state.last_reported)
        return state if limit is None or age <= limit else None

    def _number(self, entity, now, unit, limit=BOILER_FRESH):
        state = self._fresh(entity, now, limit)
        if state is None or state.attributes.get("unit_of_measurement") != unit:
            return None
        try:
            value = float(state.state)
        except TypeError, ValueError:
            return None
        return value if math.isfinite(value) else None

    def _read(self, cfg, now) -> GentleReading:
        relays = self.controls.cycle_watch.reading
        boiler = self.controls.config["boiler"]["config"]
        # The boiler reports its power only when it changes, so its age says nothing; the flow
        # temperature comes from the same gateway and does tell whether that is alive.
        flow = self._number(boiler.get("current_flow_entity"), now, "°C")
        pump = self.hass.states.get(cfg["pump_entity"] or "")
        power = None
        if flow is not None:
            power = self._number(boiler.get("burner_power_entity"), now, "%", None)
        flame = relays.flame if relays else None
        if flame is None and power is not None:
            flame = power > 0
        return GentleReading(
            flame=flame,
            call=relays.call if relays else None,
            valve=relays.heating if relays else None,
            # The pump can stay as it is for hours, so its age says nothing.
            pump={"on": True, "off": False}.get(pump.state) if pump else None,
            hot_water=relays.water if relays else None,
            flow=flow,
            supply=self._number(cfg["supply_entity"], now, "°C") if cfg["supply_entity"] else flow,
            ret=self._number(boiler.get("return_temp_entity"), now, "°C"),
            power=power,
        )

    def _rooms(self, cfg, now) -> list[GentleRoom]:
        rooms = []
        for room_id, c in self.controls.rooms.items():
            d = c.data
            if d is None:
                continue
            fresh = d.last_run is not None and now - d.last_run <= ROOM_FRESH
            # Before its operating window a room may still be warmed for the morning.
            ours = d.state in CONTROLLED or (d.state == "outside_window" and c.enabled)
            if self.mode == "active":
                ours = ours and c.mode == "active"
            else:
                ours = ours or d.state == "shadow"
            climate = self.controls.reading(c._config.get("primary_climate"))
            valve = climate.attributes.get("heat_demand") if climate else None
            outside = d.state == "outside_window" or not d.time_window_active
            held = outside and self._holding_now and d.schedule_setpoint is not None
            rooms.append(
                GentleRoom(
                    room_id,
                    air=d.air_temp if fresh else None,
                    zone=d.zone_temp,
                    target=d.air_setpoint,
                    rated_kw=(d.installed_output_dt50_w or 0.0) / 1000,
                    valve=valve if isinstance(valve, (int, float)) and 0 <= valve <= 1 else None,
                    controllable=ours,
                    zone_target=d.zone_setpoint,
                    window=d.window_override_active,
                    scheduled=d.schedule_setpoint,
                    next_scheduled=d.next_switchpoint_setpoint,
                    next_at=d.next_switchpoint_at,
                    main=room_id in cfg["main_rooms"],
                    comfort=room_id in cfg["comfort_rooms"],
                    circulation=room_id == cfg["circulation_room"],
                    early=outside and not held,
                    night=d.schedule_setpoint if held else None,
                    close_at_level=room_id in cfg["close_at_level_rooms"],
                    starts_alone=room_id in cfg["starts_alone_rooms"],
                )
            )
        return rooms

    def _read_water(self, real, now) -> WaterReading:
        controls = self.controls
        data = controls.boiler.data
        entity = controls.config["boiler"]["config"].get(CONF_CYLINDER_TEMP_ENTITY)
        # The sensor can be silent for an hour, so its age is passed on and not judged here.
        tank = self._number(entity, now, "°C", None)
        state = self.hass.states.get(entity) if tank is not None else None
        heater = self.hass.states.get(
            cutoff_config(controls.heating.config)["water_heater_entity"] or ""
        )
        mode, allowed = read_mode(heater), read_allowed(heater)
        # In a burn for the rooms an unheard valve does not mean that the flame is for the tank.
        burning = self.state is not None and self.state.boiler.phase == BURN
        heating = None if burning and real.valve is False else real.valve
        reading = WaterReading(
            valve=real.hot_water,
            call=real.call,
            flame=real.flame,
            heating=heating,
            rooms=self._radiators_wanted(),
            tank=tank,
            tank_at=state.last_reported if state else None,
            goal=data.cylinder_target if data and data.cylinder_target_known else None,
            boost=mode not in (None, "follow_schedule") and allowed is True,
        )
        if not allowed and mode in (None, "follow_schedule"):
            # On by the schedule, which the radio can be ten minutes late to show.
            cloud = cutoff_config(controls.heating.config)["cloud_entity"]
            allowed = cloud_on(self.hass.states.get(cloud or ""), now)
        if self.state and self.state.rooms.opened:
            allowed = None  # the boiler may be called for the radiators we are opening
        self._unheard = unheard_since(self._unheard, reading, allowed, now)
        return replace(reading, valve=True) if taken_as_on(self._unheard, now) else reading

    def water_unheard(self) -> bool:
        """The cylinder is being heated, though the hot water valve is not heard to be open."""
        now = dt_util.utcnow()
        looked = bool(self._stepped_at and now - self._stepped_at <= PLAN_FRESH)
        return self.mode == "active" and looked and taken_as_on(self._unheard, now)

    def _radiators_wanted(self) -> bool | None:
        """Whether any radiator is open, or gentle heating is opening one; None: not known."""
        if self.rooms is None:
            return None
        opened = self.state.rooms.opened if self.state else ()
        if opened or any(r.valve is not None and r.valve > SHUT for r in self.rooms):
            return True
        return None if any(r.valve is None for r in self.rooms) else False

    def _follow_water(self, real, now, cfg):
        """The hot water run one look further; the reading with what is taken to be so."""
        reading = self._read_water(real, now)
        run, what = water_step(self.water, reading, now, cfg)
        if what == "started" and (not self._water_looked or self._just_heated(now)):
            run = replace(run, whole=False)  # begun before we looked, or only a reheat
        self._water_looked = self._water_looked or reading.valve is not None
        before, self.water = self.water, run
        self._water_ends = run.ends_by if run else self._water_ends
        if what == "started":
            self.water_seen = {}
        if run is not None and run.going:
            limit = self._number(self.cfg["cap_entity"], now, "%", None)
            for key, value in (
                ("power", real.power),
                ("flow", real.flow),
                ("return", real.ret),
                ("limit_read", limit),
                ("limit_asked", run.cap),
            ):
                if value is not None:
                    self.water_seen[key] = max(value, self.water_seen.get(key, value))
        if what:
            self._water_event(what, before, reading, now)
        self._keep_water()
        # Taken as heard while nothing is known of a run.
        wet = None if reading.valve is None else bool(run is not None and run.going)
        return replace(real, hot_water=wet)

    def _just_heated(self, now) -> bool:
        return bool(self.water_ended and now - self.water_ended < REHEAT_WITHIN)

    def _water_event(self, what, before, reading, now):
        run = self.water
        told = {
            "outcome": f"hot_water_{what}",
            "cylinder": reading.tank,
            "target": run.goal if run else None,
            "minutes": round((now - run.since).total_seconds() / 60, 1) if run else None,
        }
        if run and what in ("ended", "probably_over"):
            told |= {
                "cylinder_before": run.tank,
                "most": dict(self.water_seen),
                "boiler_stops": run.stops,
                "normal_power_because": run.tamed,
            }
            self.last_water, self.water_ended = {"ended": now.isoformat(), **told}, now
            in_run = reading.tank_at is not None and reading.tank_at >= run.since
            taught = lesson(run, reading.tank if in_run else None, now)
            if taught and self.mode == "active":
                self.water_lessons = [*self.water_lessons, taught][-10:]
        elif run:
            # What was learnt when a run seemed over goes if it went on after all.
            begun = run.since.isoformat()
            self.water_lessons = [e for e in self.water_lessons if e.get("run") != begun]
            told["radiators_back_by"] = run.ends_by.isoformat()
        self.controls.journal_event("gentle", "boiler", told)

    def _charge_due(self, now) -> bool:
        """Hot water is about to begin, or should have and has not been heard to. Normal control
        has the boiler meanwhile, for its water is hot enough for a cylinder heated unheard."""
        optimum = getattr(self.controls.heating, "optimum", None)
        charge = optimum.next_charge(now) if optimum else None
        if charge is None or self.water is not None:
            return False
        if not charge[0] - CHARGE_BEFORE <= now < charge[0] + CHARGE_UNHEARD:
            return False
        if self.water_ended and self.water_ended >= charge[0] - CHARGE_BEFORE:
            return False  # it has been
        data = self.controls.boiler.data
        goal = planned_target(
            dhw_config(self.controls.heating.config),
            dt_util.as_local(charge[0]),
            data.cylinder_target if data else None,
        )
        entity = self.controls.config["boiler"]["config"].get(CONF_CYLINDER_TEMP_ENTITY)
        tank = self._number(entity, now, "°C", None)
        return None in (tank, goal) or goal - tank >= CHARGE_UNDER_K

    def _next_charge(self, optimum, now):
        """(from, to) of the hot water run under way or next, as long as it will really take."""
        run, tank = self.water, None
        if run is not None and run.going:
            length = expected_minutes(run.goal, run.tank, self.water_lessons)
            return run.since, max(now, run.since + timedelta(minutes=length))
        charge = optimum.next_charge(now) if optimum else None
        if charge is None or charge[0] <= now and run is not None:
            return None  # over, though the valve's "off" has yet to be heard
        entity = self.controls.config["boiler"]["config"].get(CONF_CYLINDER_TEMP_ENTITY)
        tank = self._number(entity, now, "°C", None)
        data = self.controls.boiler.data
        goal = planned_target(
            dhw_config(self.controls.heating.config),
            dt_util.as_local(charge[0]),
            data.cylinder_target if data else None,
        )
        length = expected_minutes(goal, tank, self.water_lessons)
        return charge[0], max(now, charge[0] + timedelta(minutes=length))

    # --- the plan ----------------------------------------------------------------------

    def _obedient(self, real: GentleReading) -> GentleReading:
        """The real temperatures, with the boiler and Evohome doing as the plan last asked."""
        burning = self.state.boiler.phase == BURN
        target = self.plan.target if self.plan else None
        # A burn for a room set by hand opens no radiator of ours, but water moves all the same.
        moving = burning or bool(self.plan and self.plan.told)
        return replace(
            real,
            # Conventional water can be far hotter than the plan's, which is no fault here.
            flow=real.flow if None in (real.flow, target) else min(real.flow, max(target, 30.0)),
            flame=burning,
            call=moving,
            valve=moving,
            pump=moving,
            power=self.plan.cap if self.plan and burning and self.plan.cap else 0.0,
        )

    def _block(self, cfg) -> str | None:
        """Why active gentle heating must wait, or None."""
        controls = self.controls
        if not controls.ready or controls.closed:
            return "control is starting or stopping"
        if not controls.boiler.enabled or controls.boiler.override != "auto":
            return "the boiler control is not in auto"
        flow = controls.config["boiler"]["config"].get("flow_setpoint_entity")
        for entity, unit in ((flow, "°C"), (cfg["cap_entity"], "%")):
            state = self.hass.states.get(entity) if entity else None
            if state is None or state.state in ("unavailable", "unknown"):
                return "the boiler's flow target or power limit is not available"
            if state.attributes.get("unit_of_measurement") != unit:
                return "the boiler's flow target or power limit has another unit"
        return controls.guard_reason("boiler", passive=False)

    @callback
    def _tick(self, now):
        if self._timer is None:
            return
        if self.cfg["mode"] == "off":  # only here to put the boiler's stored limit back
            if self.stored.held:
                self._carry_out()
            else:
                self.stop()
            return
        try:
            self._step(now)
            self._stepped_at, self.error = now, None
        except Exception as err:  # noqa: BLE001 - it must never disturb conventional heating
            self.reset()
            self.status, self.error = "error", type(err).__name__
            _LOGGER.warning(
                "Gentle heating failed; conventional control has the heating", exc_info=True
            )
        self._carry_out()
        self._publish(now)

    def _let_go(self, status, why=None):
        if self.status != status:
            self.status, self.blocked, self.plan = status, why, None
            self._journal(why or status)
        self.blocked = why
        self.state = self.plan = None  # begins afresh afterwards
        self._climbs = {}

    def _step(self, now):
        cfg = self.cfg
        house = house_config(cfg, self.deep_cold)
        active = self.mode == "active"
        self.reading = real = self._read(cfg, now)
        night = is_night(cfg, dt_util.as_local(now))
        self._holding_now = self.nights and not (night and self._charge_due(now))
        self.rooms = self._rooms(cfg, now)
        real = self._follow_water(real, now, house.water)
        # Whether the radiators are cold depends on real burns, not on imagined ones.
        taken = self.state is not None and self.state.boiler.valve_taken
        if real.flame and (real.valve or taken) and real.hot_water is False:
            self.last_burn_at = now
        # As the boiler control last found it: asking the gate itself would move its timers.
        if self.controls.boiler.data and self.controls.boiler.data.passive_reason:
            return self._let_go("stood_down")
        if active and (why := self._block(cfg)):
            return self._let_go("waiting", why)
        if active and self.rooms and not any(r.controllable for r in self.rooms):
            return self._let_go("waiting", NO_ROOMS)
        if active and self.boiler and self.boiler.held and self.boiler.refused(now):
            return self._failed("boiler_commands_refused")
        reading = real
        if not active and self.state:
            reading = self._obedient(real)
        resting = self.state is not None and self.state.boiler.phase == REST
        if reading.complete:
            self._missing_since = None
            self._back_since = self._back_since or now
            if self.status == NO_READINGS and now - self._back_since < READINGS_BACK_FOR:
                return None
        elif resting:
            self._missing_since = None  # hot water that starts now begins with a clean slate
        else:
            self._back_since = None
            self._missing_since = self._missing_since or now
            if self.status == NO_READINGS or self.state is None:
                return self._let_go(NO_READINGS)
            if now - self._missing_since >= NO_READINGS_AFTER:
                return self._let_go(NO_READINGS)
        if self.state is None:
            self.state = self._begin(now, house)
            if not active:
                reading = self._obedient(real)
        self.blocked = None
        boiler = replace(self.state.boiler, last_burn_at=self.last_burn_at)
        self.plan = house_step(
            replace(self.state, boiler=boiler),
            reading,
            self.rooms,
            now,
            house,
            heating_allowed=self._holding_now or not night,
            warmth=self._warmth(now),
            water=self.water,
            more_power=not self.controls.boiler.data.manual_hold_active
            if self.controls.boiler.data
            else False,
            night=self._holding_now and night,
        )
        warmed = self.state.boiler.warm.on
        self.state, self.water = self.plan.state, self.plan.water
        self._taken = {k: at for k, at in self._taken.items() if now < at}
        self._taken |= self.state.rooms.warmups
        if self.plan.water_flow is not None or self._warm_power():
            self._extra_at = now
        self._keep_water()
        if self.plan.fault:
            return self._failed(self.plan.fault)
        phase, self.status = self.status, self.state.boiler.phase
        if active:
            self.aim, self.cold_at = self.state.boiler.aim, self.state.boiler.cold_at
            self._learn(now)
            self._learn_holding(now)
        warm = self.state.boiler.warm
        if warm.on != warmed and self.status == phase:
            self._journal(
                "warm_up_power" if warm.on else "warm_up_power_over",
                {"warm_up_power": self._warm_report(warm)},
            )
        if self.status != phase:
            self._journal(next((w for who, w in self.plan.events if who == "boiler"), None))
            self.controls.gentle_remember()
        return None

    # --- warm-ups ------------------------------------------------------------------------

    def _warmth(self, now) -> Warmth:
        """What the start of a warm-up depends on besides the room itself."""
        optimum = getattr(self.controls.heating, "optimum", None)
        fits = getattr(optimum, "fits", None) or {}
        # Only once they have been loaded: what is seeded here is kept.
        paces = {
            k: fits[k].model.minutes_per_k
            for k in self.controls.rooms
            if len(self.lessons.get(k, ())) < 2 and k in fits and fits[k].model
        }
        if paces:
            self.lessons = seed(self.lessons, paces)
        outdoor = optimum.outdoor_now() if optimum else None
        self._outdoor = outdoor
        return Warmth(self.lessons, outdoor, self._next_charge(optimum, now), self.holding)

    def _learn_holding(self, now):
        """How warm the water was while a main room stayed level with its radiator open. By day the
        sun may have held it."""
        sun, real = self.hass.states.get("sun.sun"), self.reading
        known = real.complete and self._outdoor is not None
        going = known and real.circulating and not real.hot_water
        dark = sun is None or sun.state == "below_horizon"
        for room in self.rooms:
            looks = self._looks.get(room.room_id, ())
            if not room.main or looks and now - looks[-1].at < timedelta(seconds=55):
                continue
            opened = room.room_id in self.state.rooms.opened and not room.window
            steady = going and dark and opened and (room.valve or 0.0) >= WELL_OPEN
            look = None
            if steady and room.controllable and room.air is not None:
                look = Look(now, room.air, real.mean, self._outdoor)
            before = self.holding.get(room.room_id)
            self._looks[room.room_id], new = follow_level(looks, look, before)
            if new is not None and new != before:
                self.holding = {**self.holding, room.room_id: new}

    def _learn(self, now):
        """Follow the warm-ups under way, and learn from each that ends."""
        house = self.state.rooms
        rooms = {
            r.room_id: RoomNow(
                r.air,
                house.targets.get(r.room_id),
                r.room_id in house.opened,
                r.controllable,
                r.window,
            )
            for r in self.rooms
        }
        under_way = {
            k: plan
            for k, plan in house.plans.items()
            if house.warmups.get(k) == plan.rise_at  # not the next one's
        }
        self._climbs, done, scored = follow(
            self._climbs, under_way, rooms, now, self._since, self.state.boiler.phase == HOT_WATER
        )
        for room_id, climb, minutes, late in done:
            before = self.lessons
            self.lessons, left_out = learn(before, room_id, climb, minutes, late, now)
            plan, kind = climb.plan, "cold" if climb.plan.cold else "warm"
            self.last_warmups[room_id] = told = {
                "for": plan.rise_at.isoformat(),
                "began": climb.began.isoformat(),
                "expected_minutes": plan.minutes,
                "took_minutes": minutes,
                "arrived": climb.crossed is not None,
                "ready_early_minutes": round((plan.rise_at - climb.crossed).total_seconds() / 60)
                if climb.crossed
                else None,
                "climb": round(climb.goal - climb.air, 2),
                "outdoor": plan.outdoor,
                "radiators_kw": plan.open_kw,
                "pace_before": before.get(room_id, {}).get(kind, {}).get("pace"),
                "pace_after": self.lessons.get(room_id, {}).get(kind, {}).get("pace"),
                "left_out": left_out,
            }
            self._event("warmup_ended", room_id, told)
            if self.lessons is not before:
                self.controls.gentle_remember()
        for room_id, climb, short in scored:
            self._event("warmup_due", room_id, {"short": short, "arrived": bool(climb.crossed)})

    def _event(self, what, room_id, data):
        self.controls.journal_event("gentle", room_id, {"outcome": what, **data})

    def _begin(self, now, house):
        self._since = now
        state = initial_house(now, house)
        history, self._history = getattr(self, "_history", ()), ()
        if self.mode == "active" and self.aim is not None:
            aim = min(house.boiler.aim_max, max(house.boiler.aim_min, self.aim))
            # A warm-up that was cut short by a restart takes up its hot water again.
            state = replace(state, boiler=replace(state.boiler, aim=aim, cold_at=self.cold_at))
        return replace(state, rooms=GentleRoomsState(history=history))

    def _failed(self, fault):
        """A fault: back to conventional control. Active stays off until it is chosen again."""
        self.status, was = "fault", self.status
        self._journal(fault, {"during": was, "readings": asdict(self.reading)})
        if self.mode == "active":
            self.controls.gentle_failed(fault)
        self.fault = fault
        self.state = self.plan = None

    # --- carrying it out -----------------------------------------------------------------

    def _carry_out(self):
        """Have the plan carried out. The boiler and the rooms each have their own round,
        because radio commands can take long and the boiler must not wait for them. A round
        still going when the next look comes is left to finish; the one after catches up."""
        steering, rounds = self.steering, []
        raised = self.stored.up
        if self.stored.held or self._stored_wanted() is not None:
            rounds.append(("stored", self._stored_round))
        busy = steering or self._was_steering or raised or bool(self.boiler and self.boiler.held)
        if busy and self.controls.ready and self.cfg["mode"] != "off":
            rounds += [("boiler", self._boiler_round), ("rooms", self._rooms_round)]
        for name, work in rounds:
            task = self._tasks.get(name)
            if task is None or task.done():
                self._tasks[name] = self.hass.async_create_task(
                    self._guarded(work), f"hho gentle heating {name}"
                )

    async def _guarded(self, work):
        try:
            await work()
        except Exception:  # noqa: BLE001 - the next look tries again
            _LOGGER.warning("Gentle heating could not carry out its plan", exc_info=True)

    def _boiler_wanted(self):
        return (self.plan.target, self.plan.cap) if self.boiler_target() is not None else None

    async def _stored_round(self):
        # Whichever began last, hot water or a warm-up: going back to the one before would allow
        # it its writes all over again.
        began = (self.water.since if self.water else None, self.cold_at)
        run = max((at for at in began if at), default=None)
        await self.stored.follow(self.cfg["stored_cap_entity"], self._stored_wanted, run)

    async def _boiler_round(self):
        controls, cfg = self.controls, self.cfg
        if self.boiler is None:
            self.boiler = BoilerHold(
                self.hass,
                lambda: controls.can_write("boiler"),
                self._command,
                controls.boiler.note_own_value,
            )
        has_boiler = self._boiler_wanted() is not None
        if (has_boiler, self.water_flow()) != self._had_boiler:
            # The conventional strategy stands aside, or takes over, now and not in a minute.
            self._had_boiler = has_boiler, self.water_flow()
            await controls.boiler.async_refresh()
        if has_boiler:
            flow = controls.config["boiler"]["config"]["flow_setpoint_entity"]
            await self.boiler.hold(flow, cfg["cap_entity"], self._boiler_wanted)
        elif self._water_cap() is not None:
            await self.boiler.limit(cfg["cap_entity"], self._water_cap)
        elif self.stored.up and cfg["cap_entity"] and controls.can_write("boiler"):
            # With nothing sent the boiler would soon be limited by the raised one alone.
            await self.boiler.limit(cfg["cap_entity"], lambda: self.cfg["normal_power"])
        else:
            await self.boiler.release(cfg["normal_power"])

    def _way(self, room_id):
        """How a radiator is steered now; None: it is not."""
        if not self.steering:
            return None
        house = self.plan.state.rooms
        if room_id in house.opened:
            return "open"
        return "low" if room_id in house.low else "left"

    async def _rooms_round(self):
        """Have the rooms whose radiator should change looked at now, those to open first."""
        self._was_steering = self.steering
        changed = [k for k in self.controls.rooms if self._way(k) != self._ways.get(k)]
        changed.sort(key=lambda k: self._way(k) != "open")
        for room_id in changed:
            self._ways[room_id] = self._way(room_id)
            await self.controls.rooms[room_id].async_refresh()

    # --- keeping others informed -----------------------------------------------------------

    def _command(self, what, data):
        self.controls.journal_event("gentle", "boiler", {"outcome": what, **data})

    def _journal(self, why, extra=None):
        plan = self.plan
        self.controls.journal_event(
            "gentle",
            "boiler",
            {
                "outcome": "applied" if self.mode == "active" else "shadow",
                "phase": self.status,
                "why": why,
                "target": plan.target if plan else None,
                "cap": plan.cap if plan else None,
                "aim": plan.state.boiler.aim if plan else None,
                "open_rooms": sorted(plan.state.rooms.opened) if plan else [],
                "observed": self.observed(),
                **(extra or {}),
            },
        )

    def _publish(self, now):
        key = (
            self.mode,
            self.status,
            self.blocked,
            self.plan and (self.plan.target, self.plan.cap, self.plan.told),
        )
        due = self._published_at is None or now - self._published_at[0] >= PUBLISH_EVERY
        if due or key != self._published_at[1]:
            self._published_at = (now, key)
            self.tell()

    def tell(self):
        for listener in list(self._listeners):
            try:
                listener()
            except Exception:  # noqa: BLE001 - one listener must not stop the others
                _LOGGER.debug("Gentle heating listener failed", exc_info=True)

    # --- reporting ---------------------------------------------------------------------

    def missing(self) -> list[str]:
        """Readings gentle heating could not run without."""
        r = self.reading
        return [n for n in GentleReading.__dataclass_fields__ if r and getattr(r, n) is None]

    def observed(self) -> dict:
        r, relays = self.reading, self.controls.cycle_watch.reading
        if r is None:
            return {}
        known = r.supply is not None and r.ret is not None
        return {
            "flame": r.flame,
            "power": r.power,
            "flow": r.flow,
            "flow_target": relays.target if relays else None,
            "return": r.ret,
            "mean": r.mean if known else None,
            "pump": r.pump,
            "hot_water": r.hot_water,
            "cylinder_run": self._water_report(),
        }

    def _water_report(self) -> dict | None:
        run = self.water
        if run is None:
            return None
        return {
            "since": run.since.isoformat(),
            "target": run.goal,
            "cylinder_before": run.tank,
            "expected_minutes": expected_minutes(run.goal, run.tank, self.water_lessons),
            "radiators_back_by": run.ends_by.isoformat(),
            "probably_over": run.over_at.isoformat() if run.over_at else None,
            "power_limit": run.cap,
            "finishing": run.finishing,
            "normal_power_because": run.tamed,
        }

    def report(self) -> dict:
        cfg = self.cfg
        on = cfg["mode"] == "on"
        out = {
            "mode": self.mode if on else "off",
            "status": self.status,
            "sends_commands": self.steering,
        }
        if self.blocked:
            out["waiting_for"] = self.blocked
        if self.fault:
            out["last_fault"] = self.fault
        if self.last_water:
            out["last_hot_water"] = self.last_water
        if self.stored.held:
            held = {k: self.stored.held[k] for k in ("entity", "back", "to")}
            out["stored_limit"] = {**held, "raised": self.stored.up}
        if self.error:
            out["error"] = self.error
        if not on or self.reading is None:
            return out
        out |= {"missing": self.missing(), "observed": self.observed()}
        if self.plan is None or self.state is None:
            return out
        boiler, house, demand = self.state.boiler, self.state.rooms, self.state.demand
        names = {k: c.room_name for k, c in self.controls.rooms.items()}
        return out | {
            "since": boiler.since.isoformat(),
            "flow_target": self.plan.target,
            "power_limit": self.plan.cap,
            "aim": boiler.aim,
            "waiting_for_radiators": boiler.phase == BURN and not boiler.ready,
            "deep_cold": self._deep_report(boiler, house_config(cfg).boiler),
            "warm_up_power": self._warm_report(boiler.warm),
            "nights": "held" if self.nights else "normal_control",
            # Mean of flow and return that holds the main rooms in this weather.
            "holding_water": demand.hold,
            "cycle": boiler.cycle,
            "led_by": names.get(demand.lead),
            "rooms": {
                names[r.room_id]: {
                    "valve": "open"
                    if r.room_id in house.opened
                    else "turn_down"
                    if r.room_id in house.low
                    else "leave",
                    "tell_evohome": self.plan.told.get(r.room_id),
                    "air": r.air,
                    "target": r.goal,
                    "level": house.levels.get(r.room_id),
                    "valve_now": None if r.valve is None else round(r.valve * 100),
                    "warming_for": house.warmups[r.room_id].isoformat()
                    if r.room_id in house.warmups
                    else None,
                    "warm_up": self._warmup_report(r.room_id, house),
                    "last_warm_up": self.last_warmups.get(r.room_id),
                }
                for r in self.rooms or ()
            },
        }

    def _deep_report(self, boiler, cfg):
        """Whether the warmer water for deep cold is allowed, and in use now."""
        if not self.deep_cold:
            return "off"
        return "in_use" if boiler.aim > cfg.aim_max else "ready"

    @staticmethod
    def _warm_report(warm):
        """Whether the hot part of a warm-up from cold is on, and if not, why it ended."""
        if warm.on:
            return "on"
        return "more_than_radiators_take" if warm.over else "rooms_there" if warm.there else "off"

    @staticmethod
    def _warmup_report(room_id, house):
        """The room's next warm-up, and what its start was worked out from."""
        plan = house.plans.get(room_id)
        if plan is None:
            return None
        return {
            "for": plan.rise_at.isoformat(),
            "start": plan.start_at.isoformat(),
            "expected_minutes": plan.minutes,
            "allowed_minutes": plan.lead,
            "climb": plan.climb,
            "from_cold": plan.cold,
            "outdoor": plan.outdoor,
            "radiators_kw": plan.open_kw,
            "minutes_per_k": plan.pace,
            "weather_and_load": plan.factor,
            "still_cautious": plan.cautious,
            "waits_for_hot_water": plan.waits,
        }
