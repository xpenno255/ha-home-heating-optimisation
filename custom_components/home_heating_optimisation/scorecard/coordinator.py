"""Collects the daily scorecard from the running controllers; never writes to a device.

Optional evidence: every entry point swallows its own errors so a fault here cannot
disturb heating control.
"""

import logging
from datetime import datetime, time, timedelta

from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from ..energy.meter import meter_specs, to_kwh
from ..segments import file_stamp
from ..stopping import async_listen_stop
from .core import (
    ARRIVAL_STEP_K,
    BASE_C,
    CONTROL_STATES,
    GLOBE_FACTOR,
    GLOBE_FRESH_MINUTES,
    MAX_DAYS,
    MAX_STEP_MINUTES,
    METER_FRESH_MINUTES,
    METER_MAX_SILENCE_MINUTES,
    SHORT_K,
    TOLERANCE_K,
    add_away,
    add_gas,
    add_globe,
    add_meter_gas,
    add_passive,
    add_sample,
    add_spread,
    add_write,
    burner_summary,
    day_part,
    empty_day,
    finalise,
    gas_delta,
    note_arrival,
    progress_arrivals,
    restore_day,
    with_expected_gas,
)

LOGGER = logging.getLogger(__name__)
SCHEMA = 1
SAMPLE_SECONDS = 60
SAVE_EVERY_SAMPLES = 10
SENSOR_DAYS = 14


class Scorecard:
    def __init__(self, hass, entry, heating):
        self.hass, self.entry, self.heating = hass, entry, heating
        name = f"home_heating_optimisation.{entry.entry_id}.scorecard"
        # The finished days, written when there is a new one and at shutdown; the day under way
        # is small and has its own file, so saving it often costs little.
        self.store = Store(hass, SCHEMA, name)
        self.current_store = Store(hass, SCHEMA, f"{name}_current")
        self.days: list[dict] = []
        self.current: dict | None = None
        self.meter: dict | None = None  # last fuel reading: {"kwh", "at"}
        self.listeners = []
        self.status = "starting"
        self._last_sample: datetime | None = None
        self._last_write: dict = {}
        self._unsub = None
        self._samples = 0
        self._failed = False
        self._days_unsaved = False  # a finished day is not yet known to be on disk
        self._unsub_stop = None
        specs = [s for s in meter_specs(heating.config) if s["kind"] == "fuel_input"]
        self.meter_spec = specs[0] if specs else None
        # The supplier's meter, when one is configured: slow, but it is what is billed.
        self.billing_entity = (heating.config.get("energy") or {}).get("billing_meter") or None
        self.billing: dict | None = None  # last reading: {"kwh", "changed", "seen"}
        # A black globe thermometer and the room it stands in, when one is set.
        card = heating.config.get("scorecard") or {}
        self.globe_entity = card.get("globe_entity") or None
        self.globe_room = card.get("globe_room") or None
        self._last_target: dict = {}
        self._last_effective: dict = {}

    async def initialise(self):
        data = await self.store.async_load()
        if isinstance(data, dict):
            days = data.get("days")
            if isinstance(days, list):
                self.days = [d for d in days if isinstance(d, dict) and d.get("date")]
            self._take_current(data)
        try:
            data = await self.current_store.async_load()
        except Exception:  # noqa: BLE001 - costs at most the hours since the last full save
            LOGGER.warning("Today's scorecard could not be read", exc_info=True)
            data = None
        if isinstance(data, dict):
            self._take_current(data)
        self.status = "ready"

    def _take_current(self, data):
        """Take the day under way from a stored document, unless a later one was read already."""
        current = restore_day(data.get("current"))
        if self.current is not None and (
            current is None
            or (current["date"], current["minutes"])
            <= (self.current["date"], self.current["minutes"])
        ):
            return
        self.current = current
        meter, billing = data.get("meter"), data.get("billing")
        if isinstance(meter, dict) and "kwh" in meter and "at" in meter:
            self.meter = meter
        if isinstance(billing, dict) and all(k in billing for k in ("kwh", "changed", "seen")):
            self.billing = billing

    def start(self):
        self._unsub = async_track_time_interval(
            self.hass, self.sample, timedelta(seconds=SAMPLE_SECONDS)
        )
        self._unsub_stop = async_listen_stop(self.hass, self.stop)

    async def stop(self, _event=None):
        if self._unsub_stop:
            self._unsub_stop()
            self._unsub_stop = None
        if self._unsub:
            self._unsub()
            self._unsub = None
        await self._save()

    async def _save(self, full=True):
        data = {"current": self.current, "meter": self.meter, "billing": self.billing}
        try:
            if full or self._days_unsaved:
                self._days_unsaved = True
                run = self.hass.async_add_executor_job
                before = await run(file_stamp, self.store.path)
                await self.store.async_save({"days": self.days, **data})
                # Store only logs a failed write: look for the new file, else try again next time.
                self._days_unsaved = await run(file_stamp, self.store.path) == before
            else:
                await self.current_store.async_save(data)
            self.status = "ready"
        except Exception:  # noqa: BLE001 - evidence only
            self.status = "save_failed"
            LOGGER.warning("Daily scorecard could not be saved")

    async def sample(self, now=None):
        """One sample; rolls the day over at local midnight. Never raises."""
        try:
            rolled = self._sample(dt_util.utcnow())
            self._samples += 1
            if rolled or self._samples % SAVE_EVERY_SAMPLES == 0:
                await self._save(full=rolled)
                for listener in list(self.listeners):
                    listener()
            self._failed = False
        except Exception:  # noqa: BLE001 - evidence only
            if not self._failed:
                LOGGER.exception("Daily scorecard sample failed")
            self._failed = True

    def _bounds(self, date: str):
        day = datetime.fromisoformat(date).date()
        zone = dt_util.get_default_time_zone()
        start = datetime.combine(day, time.min, tzinfo=zone)
        end = datetime.combine(day + timedelta(days=1), time.min, tzinfo=zone)
        return start.timestamp(), end.timestamp()

    def _finalise(self, day, now):
        start, end = self._bounds(day["date"])
        passed = (min(now.timestamp(), end) - start) / 60
        return finalise(day, self._burner(day["date"]), passed)

    def _burner(self, date: str):
        boiler = getattr(self.heating.controls, "boiler", None)
        if boiler is None:
            return None
        return burner_summary(boiler.burn_rows(), *self._bounds(date))

    def _sample(self, now: datetime) -> bool:
        controls = self.heating.controls
        date = dt_util.as_local(now).date().isoformat()
        rolled = False
        if self.current is not None and self.current["date"] != date:
            row = self._finalise(self.current, now)
            self.days = [d for d in self.days if d["date"] != row["date"]]
            self.days = sorted([*self.days, row], key=lambda d: d["date"])[-MAX_DAYS:]
            self.current, rolled = None, True
        if self.current is None:
            self.current = empty_day(date)
        day = self.current
        minutes = SAMPLE_SECONDS / 60
        if self._last_sample is not None:
            minutes = (now - self._last_sample).total_seconds() / 60
        self._last_sample = now
        boiler = getattr(controls, "boiler", None)
        bdata = boiler.data if boiler is not None else None
        dhw = bool(bdata.dhw_active) if bdata is not None else False
        self._gas(day, now, dhw)
        meter_live = self._billing(day, now)
        rooms = {}
        for room_id, c in (getattr(controls, "rooms", None) or {}).items():
            d = c.data
            if d is None:
                continue
            rooms[room_id] = {
                "name": c.room_name,
                "state": d.state,
                "in_window": d.time_window_active,
                "air": d.air_temp,
                "target": d.air_setpoint,
                "offset": d.offset_final,
            }
            self._arrival(day, now, room_id, c.room_name, d)
            stamp = d.last_write.isoformat() if d.last_write else None
            if room_id in self._last_write and stamp and stamp != self._last_write[room_id]:
                add_write(day, room_id, c.room_name)
            self._last_write[room_id] = stamp
        add_sample(
            day,
            minutes,
            boiler=None
            if bdata is None
            else {
                "outdoor": bdata.outdoor_temp,
                "dhw": dhw,
                "power": bdata.burner_power,
                "return_c": bdata.return_temperature_used if bdata.return_fresh else None,
            },
            rooms=rooms,
            meter_live=meter_live,
        )
        self._globe(day, now, minutes, bdata)
        passive = getattr(controls, "passive_reason", None)
        add_passive(day, minutes, bool(passive and passive()))
        away = getattr(controls, "away", None)
        if away is not None:
            add_away(day, minutes, away.setback_k)
        spread = getattr(controls, "spread", None)
        if spread is not None:
            add_spread(
                day,
                minutes,
                spread.state.engaged and not spread.state.yielding,
                len(spread.lifts),
            )
        return rolled

    def _arrival(self, day, now, room_id, name, d):
        """Note a rise in the room's scheduled target, and close open ones on arrival."""
        previous, target = self._last_target.get(room_id), d.schedule_setpoint
        effective = self._last_effective.get(room_id)
        if target is None or d.target_ot is None:
            return
        self._last_target[room_id] = target
        self._last_effective[room_id] = d.target_ot
        step = target - previous if previous is not None else 0.0
        change = d.target_ot - effective if effective is not None else 0.0
        valid = d.air_temp is not None and d.air_setpoint is not None
        error = d.air_temp - d.air_setpoint if valid else None
        progress_arrivals(
            day,
            room_id,
            ts=now.timestamp(),
            error_k=error,
            air=d.air_temp,
            target_changed=step != 0 or abs(change) >= ARRIVAL_STEP_K - 1e-9,
        )
        setback = step == 0 and change >= ARRIVAL_STEP_K - 1e-9
        if (
            valid
            and (step >= ARRIVAL_STEP_K - 1e-9 or setback)
            and d.state in CONTROL_STATES
            and d.time_window_active
        ):
            note_arrival(
                day,
                room_id,
                name,
                at=dt_util.as_local(now).strftime("%H:%M"),
                ts=now.timestamp(),
                step_k=change if setback else step,
                error_k=error,
                air_goal=d.air_setpoint,
                setback=setback,
            )

    def _globe(self, day, now, minutes, bdata):
        if not self.globe_entity or not self.globe_room:
            return
        room = (getattr(self.heating.controls, "rooms", None) or {}).get(self.globe_room)
        state = self.hass.states.get(self.globe_entity)
        if room is None or room.data is None or state is None:
            return
        try:
            globe = float(state.state)
        except TypeError, ValueError:
            return
        reported = getattr(state, "last_reported", None) or state.last_updated
        if (now - reported).total_seconds() / 60 > GLOBE_FRESH_MINUTES:
            return
        d = room.data
        add_globe(
            day,
            day_part(dt_util.as_local(now).hour),
            minutes,
            air=d.air_temp,
            globe=globe,
            applied=d.offset_final,
            target=d.target_ot,
            outdoor=bdata.outdoor_temp if bdata is not None else None,
        )

    def _billing(self, day, now) -> bool:
        """Read the billing meter; True while it is reporting."""
        if not self.billing_entity:
            return False
        state = self.hass.states.get(self.billing_entity)
        if state is None:
            return False
        try:
            value = float(state.state)
        except TypeError, ValueError:
            return False
        spec = self.meter_spec or {}
        kwh = to_kwh(
            value,
            state.attributes.get("unit_of_measurement"),
            **{k: spec[k] for k in ("calorific_value_mj_m3", "volume_correction") if spec.get(k)},
        )
        if kwh is None:
            return False
        reported = getattr(state, "last_reported", None) or state.last_updated
        if (now - reported).total_seconds() / 60 > METER_FRESH_MINUTES:
            return False
        last = self.billing
        changed = state.last_changed.isoformat()
        if last is None:
            self.billing = {"kwh": kwh, "changed": changed, "seen": now.isoformat()}
            return True
        if kwh != last["kwh"]:
            try:
                silence = (now - datetime.fromisoformat(last["seen"])).total_seconds() / 60
                since = (now - datetime.fromisoformat(last["changed"])).total_seconds() / 60
            except TypeError, ValueError:
                silence = since = None
            # After a long silence the jump covers time nobody watched: leave it out.
            delta = None
            if silence is not None and silence <= METER_MAX_SILENCE_MINUTES:
                delta = gas_delta(last["kwh"], kwh, since)
            if delta is not None:
                add_meter_gas(day, delta)
            else:
                day["meter_missed"] = True
            last = {"kwh": kwh, "changed": changed}
        self.billing = {**last, "seen": now.isoformat()}
        return True

    def _gas(self, day, now, dhw):
        spec = self.meter_spec
        if spec is None:
            return
        state = self.heating.telemetry.get(spec["entity"])
        if state is None:
            return
        try:
            value = float(state.state)
        except TypeError, ValueError:
            return
        kwh = to_kwh(
            value,
            spec["unit"] or state.attributes.get("unit_of_measurement"),
            calorific_value_mj_m3=spec["calorific_value_mj_m3"],
            volume_correction=spec["volume_correction"],
        )
        if kwh is None:
            return
        if self.meter is not None:
            try:
                elapsed = (now - datetime.fromisoformat(self.meter["at"])).total_seconds() / 60
            except TypeError, ValueError:
                elapsed = None
            delta = gas_delta(self.meter["kwh"], kwh, elapsed)
            if delta is not None:
                add_gas(day, delta, dhw=dhw, split=elapsed <= MAX_STEP_MINUTES)
        self.meter = {"kwh": kwh, "at": now.isoformat()}

    def today(self):
        if self.current is None:
            return None
        return self._finalise(self.current, dt_util.utcnow())

    def latest(self):
        return with_expected_gas(self.days[-1], self.days) if self.days else None

    def report(self, days=30):
        return {
            "status": self.status,
            "definitions": {
                "degree_day_base_c": BASE_C,
                "on_target_band_k": TOLERANCE_K,
                "short_below_k": SHORT_K,
                "comfort": "room air against its air target before overdrive, only while the "
                "room is in normal control",
                "gas": "billing meter for the amount when it covered the day, else the boiler "
                "counter; the boiler counter always gives the heating / hot water split",
                "comfort_not_short": "share of that time no more than the on-target band below "
                "the target",
                "comfort_over": "share of it more than the band above the target",
                "gas_expected_kwh": "heating gas this house would have used on a day with these "
                "degree-days, from a straight line through its own days in the six weeks "
                "before; wind, sun and visitors are not in it. gas_fit says what it rests on",
                "boiler_counter": spec["entity"] if (spec := self.meter_spec) else None,
                "billing_meter": self.billing_entity,
                "globe": self.globe_entity,
                "globe_room": self.globe_room,
                "globe_factor": GLOBE_FACTOR,
                "arrivals": "Scheduled rises and setback recoveries are tracked separately "
                "against their original air goals for up to 180 minutes. A changed target "
                "ends an open attempt without crediting a recovery.",
            },
            "today": self.today(),
            "days": [with_expected_gas(d, self.days) for d in self.days[-days:]],
        }

    def sensor_view(self):
        recent = [with_expected_gas(d, self.days) for d in self.days[-SENSOR_DAYS:]]
        compact = [{k: v for k, v in d.items() if k not in ("rooms", "gas_fit")} for d in recent]
        return {"today": self.today(), "days": compact}
