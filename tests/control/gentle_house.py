"""A pretend house, boiler and Evohome for the gentle heating logic.

The physics are assumed: good for checking what the logic does, not for predicting comfort.
"""

from dataclasses import replace
from datetime import UTC, datetime, timedelta

from custom_components.home_heating_optimisation.control.boiler.core.gentle import (
    HOT_WATER,
    GentleReading,
)
from custom_components.home_heating_optimisation.control.gentle_house import (
    HouseConfig,
    house_step,
    initial_house,
)
from custom_components.home_heating_optimisation.control.gentle_rooms import GentleRoom
from custom_components.home_heating_optimisation.control.gentle_warmup import (
    RoomNow,
    Warmth,
    follow,
    learn,
)

DAY = datetime(2026, 12, 23, tzinfo=UTC)
# room: rated kW, comfort target
ROOMS = {
    "kitchen": (4.4, 19.4),
    "living": (7.47, 20.0),
    "study": (2.49, 18.8),
    "bedroom": (2.59, 18.2),
    "bedroom_2": (2.02, 18.6),
    "studio": (1.24, 18.1),
    "hall": (2.14, 19.1),
    "max_room": (1.78, 18.2),
    "utility": (1.66, 16.2),
}
TOTAL_KW = sum(kw for kw, _ in ROOMS.values())
RISES = {"living": 1.0, "kitchen": 0.5}  # at 16:00, with ``evening``
NIGHT = {"living": 1.2, "kitchen": 1.2, "hall": 1.0, "study": 0.5}  # until 07:00, ``morning``


class House:
    """Looks at the plan every 8 s and carries it out at once."""

    def __init__(
        self, short=None, outdoor=11.0, hour=9.5, evening=False, morning=False, cfg=None, **faults
    ):
        self.t, self.hour0, self.outdoor = 0.0, hour, outdoor
        self.leak, self.mass = 1.0, 14.0  # share of the loss the air feels, hours of storage
        self.evening, self.morning = evening, morning
        self.faults = faults
        self.cfg = cfg or HouseConfig()
        self.air = {k: target - (short or {}).get(k, 0.0) for k, (_, target) in ROOMS.items()}
        self.valve_open = dict.fromkeys(ROOMS, 0.2)
        self.water = self.flow = self.ret = 33.0
        self.flame = self.call = self.pump = self.valve = False
        self.power, self.off_at, self.lit_at, self.call_at = 0.0, -1e9, 0.0, 0.0
        self.state = initial_house(self.now, self.cfg)
        if morning:  # nothing has burnt since last evening
            boiler = replace(self.state.boiler, last_burn_at=self.now - timedelta(hours=7))
            self.state = replace(self.state, boiler=boiler)
        self.told, self.by_hand = {}, {}
        self.target = self.cap = None
        self.fault, self.events, self.starts, self.trace = None, [], 0, []
        self.returns = []
        # With ``lessons`` the house learns its warm-ups, as gentle_watch has it do.
        self.lessons, self.hot_water, self.climbs, self.warmups = None, None, {}, {}
        self.nights = False  # held through the night by gentle heating too

    @property
    def boiler(self):
        return self.state.boiler

    @property
    def rooms(self):
        return self.state.rooms

    @property
    def now(self):
        return DAY + timedelta(hours=self.hour0, seconds=self.t)

    @property
    def hour(self):
        return self.hour0 + self.t / 3600

    def on(self, name):
        start, end = self.faults.get(name, (1e9, 1e9))
        return start <= self.t < end

    def comfort(self, key):
        target = ROOMS[key][1]
        if self.evening:
            target += RISES.get(key, 0.0) if self.hour >= 16 else 0.0
            target -= 1.5 if self.hour >= 22 else 0.0
        if self.morning and self.hour < 7:
            target -= NIGHT.get(key, 0.0)
        return target

    def room_list(self):
        out = []
        for key, (kw, _) in ROOMS.items():
            rise, at = (RISES.get(key), 16) if self.evening and self.hour < 16 else (None, None)
            if self.morning and self.hour < 7:
                rise, at = NIGHT.get(key), 7
            now_told = self.comfort(key)
            held = self.nights and self.at_night
            out.append(
                GentleRoom(
                    key,
                    round(self.air[key], 1),
                    round(self.air[key], 1),
                    self.comfort(key) + (0.4 if held else 0.0),  # by day it has a correction
                    kw,
                    night=now_told if held else None,
                    controllable=key not in self.by_hand,
                    window=key in self.faults.get("windows", ()),
                    scheduled=now_told if rise else None,
                    next_scheduled=now_told + rise if rise else None,
                    next_at=DAY + timedelta(hours=at) if rise else None,
                    main=key in ("living", "kitchen"),
                    comfort=key in ("study", "bedroom_2"),
                    circulation=key == "utility",
                    close_at_level=key in ("kitchen", "study"),
                    starts_alone=key == "kitchen",
                )
            )
        return out

    def reading(self):
        if self.on("down"):
            return GentleReading(*[None] * 9)
        return GentleReading(
            self.flame,
            self.call and not self.on("call_unheard"),
            self.valve and not self.on("valve_unheard"),
            self.pump,
            self.on("hot_water"),
            round(self.flow, 1),
            round(self.flow, 2),
            round(self.ret, 2),
            float(self.power),
        )

    @property
    def at_night(self):
        return self.hour >= 22.1 or (self.morning and self.hour < 7)

    def control(self):
        plan = house_step(
            self.state,
            self.reading(),
            self.room_list(),
            self.now,
            self.cfg,
            heating_allowed=self.nights or not self.at_night,
            night=self.nights and self.at_night,
            warmth=None
            if self.lessons is None
            else Warmth(self.lessons, self.outdoor, self.hot_water),
        )
        self.state, self.told = plan.state, plan.told
        if self.lessons is not None:
            self.learn()
        self.target, self.cap, self.fault = plan.target, plan.cap, plan.fault
        self.events += [(self.t, f"{who} {what}") for who, what in plan.events]

    def learn(self):
        house = self.state.rooms
        rooms = {
            r.room_id: RoomNow(
                r.air,
                house.targets.get(r.room_id),
                r.room_id in house.opened,
                r.controllable,
                r.window,
            )
            for r in self.room_list()
        }
        under_way = {k: p for k, p in house.plans.items() if house.warmups.get(k) == p.rise_at}
        since = DAY + timedelta(hours=self.hour0)
        self.climbs, done, _ = follow(
            self.climbs, under_way, rooms, self.now, since, self.boiler.phase == HOT_WATER
        )
        for key, climb, minutes, late in done:
            self.lessons, why = learn(self.lessons, key, climb, minutes, late, self.now)
            self.warmups[key] = (climb, minutes, late, why)

    def run(self, hours, until=None):
        end = self.t + hours * 3600
        while self.t < end and not self.fault and not (until and until(self)):
            self.control()
            for _ in range(2):
                self.physics(4)
        return self

    def physics(self, dt):
        self.t += dt
        hot_water = self.on("hot_water")
        most = 0.0
        for key in ROOMS:
            steered = key in self.told
            told = self.by_hand.get(key, self.told.get(key, self.comfort(key)))
            demand = min(1.0, max(0.0, (told - self.air[key]) / 2 + (0 if steered else 0.25)))
            self.valve_open[key] += (demand - self.valve_open[key]) * dt / 60
            most = max(most, demand)
        self.call = most >= 0.95 or (self.t % 1200) < 1200 * max(0.0, most - 0.35)
        if self.on("lost_call"):
            self.call = False
        if self.call:
            self.call_at = self.t
        conventional = self.boiler.phase == HOT_WATER or self.target is None
        target = 58.0 if conventional else self.target
        cap = 60.0 if conventional or "cap_ignored" in self.faults else self.cap
        pump_fault = self.call and target < self.faults.get("pump_needs", 0)
        self.pump = (self.call or self.t - self.call_at < 180) and not pump_fault and not hot_water
        self.valve = self.call and not hot_water and not self.on("valve_shut")
        want = self.call and not hot_water
        if self.flame and (not want or self.flow >= target) and not self.faults.get("stuck"):
            self.flame, self.off_at = False, self.t
        elif not self.flame and want and self.flow < target - 10 and self.t - self.off_at >= 180:
            if not (self.faults.get("no_light") and self.starts):
                self.flame, self.lit_at = True, self.t
                self.starts += 1
        if self.on("trip") and self.flame and self.t - self.lit_at > 100:
            self.flame, self.off_at = False, self.t
        self.power = 0.0
        if self.flame:
            self.power = max(31.0, min(cap, 31 + 6 * max(0.0, target - self.flow)))
            if self.t - self.lit_at < 20:
                self.power = 55.0
        heat = self.power / 100 * 28
        moving = self.pump and self.valve
        given = {
            k: kw
            * self.valve_open[k]
            * (max(0.0, self.water - self.air[k]) / 50) ** 1.3
            * (1.0 if moving else 0.6)
            for k, (kw, _) in ROOMS.items()
        }
        self.water += ((heat if moving else 0.0) - sum(given.values())) * dt / 360
        if moving:
            self.flow += (self.water + heat / 2.2 - self.flow) * dt / 25
            self.ret = 2 * self.water - self.flow
        else:
            self.flow += heat * dt / 14.4 - (self.flow - self.water) * dt / 600
            self.ret = self.water
        for key, (kw, _) in ROOMS.items():
            loss = 0.36 * kw / TOTAL_KW
            change = given[key] * 0.9 - self.leak * loss * (self.air[key] - self.outdoor)
            self.air[key] += change * dt / 3600 / (loss * self.mass)
        self.trace.append((self.t, self.boiler.phase, self.flame, self.pump, self.flow, self.cap))
        self.returns.append((self.t, self.flame, self.ret, self.cap, self.target))

    def saw(self, text):
        return any(text in event for _, event in self.events)
