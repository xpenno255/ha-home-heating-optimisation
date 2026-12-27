"""Raise the cylinder target for one weekly session, then restore it.

Only ``ramses_cc.set_dhw_params`` is used, always with all three parameters.
Evohome keeps the DHW schedule, on/off decision and cutoff; no mode, boost or
schedule command is ever sent. A successful service call is only a request:
the controller's reply reaches HA about a minute later, and only that
observed state is treated as the current value.
"""

import asyncio
import logging
import time
import uuid
from datetime import datetime, timedelta

from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_track_state_change_event, async_track_time_interval
from homeassistant.util import dt as dt_util

from ..const import DOMAIN
from .policy import (
    ENTITY_FIELDS,
    TEMPORARY_MODES,
    Evidence,
    demand_value,
    dhw_config,
    next_window,
    params_equal,
    read_allowed,
    read_mode,
    read_params,
    schedule_key,
    session_due,
    session_missed,
    temperature_value,
    usable,
)
from .store import DhwStore

LOGGER = logging.getLogger(__name__)
CALL_TIMEOUT = 30.0
TICK = timedelta(seconds=30)
# HA shows the controller's reply about 60 s after a change; never judge sooner.
SETTLE_SECONDS = 90
# A restore not observed after this long may be sent again; it is never re-sent blindly.
CONFIRM_SECONDS = 300
QUICK_ATTEMPTS = 3
SLOW_RETRY_SECONDS = 1800
# A raise the controller never showed is sent this many times in all.
RAISE_ATTEMPTS = 3
# Unknown actuator state this long past the deadline raises a repair.
UNKNOWN_GRACE = timedelta(minutes=15)
ISSUE_RESTORE = "dhw_schedule_restore"
ISSUE_WEEKLY = "dhw_weekly_incomplete"
# Water heater modes only the owner sets (our own cutoff hold is told apart).
OWNER_MODES = (*TEMPORARY_MODES, "permanent_override", "advanced_override")
CHANGED_BY_OTHERS = "target changed by someone else"
# Visitor mode without an end time holds the higher target for up to this long per check.
VISITOR_OPEN_END = timedelta(days=365)
STATES = (
    "disabled",
    "armed",
    "paused",
    "elevated",
    "visitor",
    "restoring",
    "recovery_pending",
    "storage_read_only",
    "misconfigured",
)


class DhwSchedule:
    def __init__(self, hass, entry, heating):
        self.hass, self.entry, self.heating = hass, entry, heating
        self.cfg = dhw_config(heating.config)
        self.store = DhwStore(hass, entry.entry_id)
        self.listeners = []
        self.closed = False
        self.stopping = False
        self.armed_since = None
        self.evidence = None
        self.issue = False
        self.last_block = None
        # Why the session now due has not opened: (day, deliberate reason or None).
        self._waiting = None
        self._unsub = []
        self._task = None
        self._step_lock = asyncio.Lock()
        # Monotonic time of the last request of any kind, and of the last restore request.
        self._written = None
        self._restore_sent = None
        self._charge_saved = None  # the session whose charge is on disk

    # -- lifecycle ---------------------------------------------------------

    async def initialise(self):
        await self.store.load()
        await self._arm()
        txn = self.store.data["transaction"]
        if txn is not None:
            # A restart never resumes a weekly elevated session; it is restored instead.
            # Only a raised visitor target survives, while visitor mode is still on.
            keep = txn["kind"] == "visitor" and txn["phase"] == "raised"
            if txn["phase"] != "restoring" and not (keep and self._visitor_live(dt_util.utcnow())):
                txn["phase"] = "restoring"
                txn["outcome"] = "interrupted"
            # Judge nothing until a reply to any earlier request could have arrived.
            self._written = self._since(txn.get("written_at"), SETTLE_SECONDS)
            if txn.get("restore_sent_at"):
                self._restore_sent = self._since(txn["restore_sent_at"], SLOW_RETRY_SECONDS)

    async def _arm(self):
        """Keep when this schedule was set up over restarts, so a missed start opens late."""
        data = self.store.data
        if not usable(self.cfg) or not self.cfg["weekdays"]:
            armed, data["weekly_problem"] = None, None
        else:
            key, armed = schedule_key(self.cfg), data["armed"]
            try:
                known = armed["key"] == key and datetime.fromisoformat(armed["since"]).tzinfo
            except KeyError, TypeError, ValueError:
                known = False
            if not known:
                armed = {"key": key, "since": _now()}
            self.armed_since = datetime.fromisoformat(armed["since"])
        if armed != data["armed"]:
            data["armed"] = armed
            await self.store.save()
        if data["weekly_problem"]:
            self._raise_weekly_issue(data["weekly_problem"])
        else:
            ir.async_delete_issue(self.hass, DOMAIN, ISSUE_WEEKLY)

    def _since(self, stamp, cap):
        age = (dt_util.utcnow() - datetime.fromisoformat(stamp)).total_seconds() if stamp else 0
        return self._mono() - min(max(age, 0), cap)

    def start(self):
        entities = [e for e in self._entities() if e]
        if entities:
            self._unsub.append(async_track_state_change_event(self.hass, entities, self._changed))
        self._unsub.append(async_track_time_interval(self.hass, self._changed, TICK))
        self._kick()

    @callback
    def close(self):
        self.closed = True
        while self._unsub:
            self._unsub.pop()()

    async def stop(self):
        """Stop scheduling and hand back any owned elevation while control is still up."""
        if self.closed:
            return
        self.stopping = True
        while self._unsub:
            self._unsub.pop()()
        async with self._step_lock:
            txn = self.store.data["transaction"]
            # A raised visitor target stays: its intent is persisted and outlives reloads.
            keep = txn is not None and txn["kind"] == "visitor" and txn["phase"] == "raised"
            if (
                txn is not None
                and txn["phase"] != "restoring"
                and not (keep and self._visitor_live(dt_util.utcnow()))
            ):
                txn["phase"] = "restoring"
                txn["outcome"] = "interrupted"
                self.evidence = None
                await self.store.save()
                # One prompt restore from an observed owned value. A restore already in
                # flight is not re-sent; the next start confirms or retries it.
                await self._restore(txn, dt_util.utcnow(), force=True)
        self.close()

    def _mono(self):
        return time.monotonic()

    def _entities(self):
        txn = self.store.data["transaction"]
        own = [self._entity(txn)] if txn else []
        return {*own, *(self.cfg[k] for k in ENTITY_FIELDS)}

    @callback
    def _changed(self, _event=None):
        if self.closed or self.stopping:
            return
        self._observe()
        self._kick()

    def _kick(self):
        if self._task is None or self._task.done():
            self._task = self.hass.async_create_task(self.step(), "hho_dhw_schedule")

    # -- evaluation --------------------------------------------------------

    async def step(self):
        async with self._step_lock:
            if self.closed or self.stopping:
                return
            try:
                await self._step(dt_util.utcnow())
            finally:
                self._notify()

    async def _step(self, now):
        await self._check_missed(now)
        txn = self.store.data["transaction"]
        if txn is not None:
            await self._progress(txn, now)
            return
        cfg, data = self.cfg, self.store.data
        if not self.store.ready:
            return
        if not usable(cfg):
            if data["visitor"]["on"]:
                await self._visitor_end("unusable")
            return
        # An explicit user command: runs even while the weekly schedule is paused.
        if await self.visitor_active(now):
            await self._open_visitor(now)
            return
        if data["paused"] == cfg["revision"]:
            if self._paused(now):
                return
            # The skipped session's day has passed: try the next one as normal.
            data["paused"] = data["paused_day"] = None
            await self.store.save()
            self._journal("resumed", {})
        if data["applied_revision"] != cfg["revision"]:
            await self._baseline(now)
            return
        if (due := self._due(now)) is not None:
            await self._open(*due, now)

    # -- the weekly session's record ---------------------------------------

    def _due(self, now):
        return session_due(
            now,
            self.cfg,
            dt_util.get_default_time_zone(),
            self.armed_since,
            self.store.data["consumed"],
        )

    def session_waiting(self, entity, now):
        """A weekly session for this water heater is due and may open: our own hot water
        hold must make way for it."""
        cfg, data = self.cfg, self.store.data
        return (
            self.store.ready
            and usable(cfg)
            and cfg["water_heater_entity"] == entity
            and data["transaction"] is None
            and data["applied_revision"] == cfg["revision"]
            and not self._visitor_live(now)
            and not self._paused(now)
            and self._due(now) is not None
            and self._guard(entity) is None
        )

    def raised_target(self, entity):
        """The higher target requested for this water heater, seen by HA yet or not."""
        txn = self.store.data["transaction"]
        if txn is None or txn["phase"] == "restoring" or self._entity(txn) != entity:
            return None
        return txn["raised"]["setpoint"] if txn.get("raised") else None

    def _own_hold(self):
        cutoff = getattr(self.heating, "dhw_cutoff", None)
        return cutoff is not None and cutoff.hold_until is not None

    def _deliberate(self, now):
        """Why the owner's own choice keeps the weekly session from running, or None."""
        controls = self.heating.controls
        if controls is not None and (reason := controls.passive_reason()):
            return reason
        if self._visitor_live(now):
            return "visitor mode"
        if self._paused(now):
            return CHANGED_BY_OTHERS
        mode = read_mode(self._state(self.cfg["water_heater_entity"]))
        if mode in OWNER_MODES and not self._own_hold():
            return "hot water override"
        return None

    async def _check_missed(self, now):
        """Record a scheduled session that never opened, once it no longer can."""
        data = self.store.data
        if not self.store.ready or not usable(self.cfg):
            return
        if (due := self._due(now)) is not None:
            # Still possible: remember what is in the way in case it never opens.
            self._waiting = (due[0], self._deliberate(now))
            return
        zone = dt_util.get_default_time_zone()
        day = session_missed(now, self.cfg, zone, self.armed_since, data["consumed"])
        if day is None:
            return
        if self._waiting is not None and self._waiting[0] == day:
            skipped = self._waiting[1]
        else:
            skipped = self._deliberate(now)
        data["consumed"] = day.isoformat()
        self._weekly(day.isoformat(), "missed", skipped)
        await self.store.save()

    def _weekly(self, day, outcome, skipped=None):
        """Note how a weekly session went; anything short of complete raises a repair,
        except a session the owner's own choice kept from running."""
        data = self.store.data
        data["weekly"] = {
            "day": day,
            "outcome": outcome,
            "skipped": None if outcome == "complete" else skipped,
        }
        self._journal("weekly", data["weekly"])
        if outcome == "complete":
            data["weekly_problem"] = None
            ir.async_delete_issue(self.hass, DOMAIN, ISSUE_WEEKLY)
        elif skipped is None:
            data["weekly_problem"] = {"day": day, "outcome": outcome}
            self._raise_weekly_issue(data["weekly_problem"])

    def _raise_weekly_issue(self, problem):
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            ISSUE_WEEKLY,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=ISSUE_WEEKLY,
            translation_placeholders={
                "day": str(problem.get("day")),
                "outcome": str(problem.get("outcome")).replace("_", " "),
                "target": f"{self.cfg['high_target']:g}",
            },
        )

    def _state(self, entity):
        return self.hass.states.get(entity) if entity else None

    def _entity(self, txn):
        """The persisted actuator, following registry renames by its registry id."""
        if uid := txn.get("entity_uuid"):
            resolved = er.async_resolve_entity_id(er.async_get(self.hass), uid)
            if resolved:
                return resolved
        return txn["entity"]

    def _guard(self, entity, restore=False):
        controls = self.heating.controls
        if controls is None:
            return "control unavailable"
        reason = controls.dhw_guard_reason(entity, restore=restore)
        if reason is None and not restore and not self.store.ready:
            return "DHW schedule storage unavailable"
        return reason

    def _block(self, reason):
        if reason != self.last_block:
            self.last_block = reason
            self._journal("blocked", {"reason": reason})

    async def _baseline(self, now):
        """One-time normal-target write for a new revision; reuses the restore path."""
        entity = self.cfg["water_heater_entity"]
        params = read_params(self._state(entity))
        if params is None:
            self._block("water heater parameters unavailable")
            return
        normal = {**params, "setpoint": self.cfg["normal_target"]}
        if params_equal(params, normal):
            await self._finish(
                {"kind": "baseline", "revision": self.cfg["revision"], "day": None}, "baseline_ok"
            )
            return
        txn = self._transaction("baseline", entity, now, None, now, params, normal)
        txn["phase"] = "restoring"
        self.store.data["transaction"] = txn
        if not await self.store.save(verify=True):
            self.store.data["transaction"] = None
            self._block("DHW schedule state could not be saved")
            return
        await self._restore(txn, now)

    def _transaction(self, kind, entity, now, day, deadline, original, restore, raised=None):
        registered = er.async_get(self.hass).async_get(entity)
        return {
            "id": uuid.uuid4().hex,
            "kind": kind,
            "revision": self.cfg["revision"],
            "day": day.isoformat() if day else now.date().isoformat(),
            "entity": entity,
            "entity_uuid": registered.id if registered else None,
            "requested_at": now.isoformat(),
            "deadline": deadline.isoformat(),
            "phase": "raising",
            "original": original,
            "restore": restore,
            "raised": raised,
            "candidates": [p for p in (original, restore, raised) if p is not None],
            "attempts": 0,
            "written_at": None,
            "outcome": None,
        }

    async def _open(self, day, start, end, now):
        cfg = self.cfg
        entity = cfg["water_heater_entity"]
        if reason := self._guard(entity):
            self._block(reason)
            return
        state = self._state(entity)
        params = read_params(state)
        if params is None:
            self._block("water heater parameters unavailable")
            return
        if read_mode(state) in TEMPORARY_MODES:
            self._block(
                "waiting for our own hot water hold to end"
                if self._own_hold()
                else "a manual DHW override is active"
            )
            return
        if abs(params["setpoint"] - cfg["normal_target"]) >= 0.01:
            # Someone else changed the target; never overwrite it.
            await self._pause(day.isoformat(), "external_change")
            return
        raised = {**params, "setpoint": cfg["high_target"]}
        txn = self._transaction("elevation", entity, now, day, end, params, params, raised)
        # Durable intent before any command: the date is consumed even if the write fails.
        previous = dict(self.store.data)
        if start.date() < day:
            # Raised the evening before: a restart in the night must not cost the session.
            txn["consumed_before"] = previous["consumed"]
        self.store.data["consumed"] = day.isoformat()
        self.store.data["transaction"] = txn
        if not await self.store.save(verify=True):
            self.store.data = {**previous, "consumed": day.isoformat()}
            self._record(txn, "storage_failed")
            self._weekly(day.isoformat(), "storage_failed")
            return
        self.evidence = Evidence(early=start.date() < day)
        self._observe()
        result = await self._write(txn, raised, [params], restore=False)
        if result == "conflict":
            await self._end(txn, "external_change", pause=True)
            return
        if result in ("rejected", "blocked"):
            await self._end(txn, f"raise_{result}")
            return
        txn["phase"] = "raised"
        txn["ambiguous"] = result == "ambiguous"
        await self.store.save()

    # -- visitor mode ------------------------------------------------------

    def visitor_until(self):
        until = self.store.data["visitor"]["until"]
        return datetime.fromisoformat(until) if until else None

    def _visitor_live(self, now):
        visitor = self.store.data["visitor"]
        until = self.visitor_until()
        return visitor["on"] and (until is None or now < until)

    async def visitor_active(self, now):
        """True while visitor mode is on and not past its end time; expiry switches it off."""
        if self._visitor_live(now):
            return True
        if self.store.data["visitor"]["on"]:
            await self._visitor_end("expired")
        return False

    async def _visitor_end(self, action):
        self.store.data["visitor"] = {"on": False, "until": None}
        await self.store.save()
        self._journal("visitor", {"action": action})
        self._notify()

    async def _visitor_save(self, visitor, action):
        previous = self.store.data["visitor"]
        self.store.data["visitor"] = visitor
        if not await self.store.save():
            self.store.data["visitor"] = previous
            raise HomeAssistantError("DHW schedule state could not be saved")
        self._journal("visitor", {"action": action, "until": visitor["until"]})
        self._kick()
        self._notify()

    async def set_visitor(self, on):
        until = self.visitor_until() if on else None
        # An end time already past would switch it straight back off: drop it instead.
        until = until.isoformat() if until and until > dt_util.utcnow() else None
        await self._visitor_save({"on": on, "until": until}, "on" if on else "off")

    async def set_visitor_until(self, until):
        visitor = {**self.store.data["visitor"], "until": until.isoformat() if until else None}
        await self._visitor_save(visitor, "until")

    async def _open_visitor(self, now):
        cfg = self.cfg
        entity = cfg["water_heater_entity"]
        if reason := self._guard(entity):
            self._block(reason)
            return
        params = read_params(self._state(entity))
        if params is None:
            self._block("water heater parameters unavailable")
            return
        raised = {**params, "setpoint": cfg["high_target"]}
        restore = {**params, "setpoint": cfg["normal_target"]}
        deadline = self.visitor_until() or now + VISITOR_OPEN_END
        txn = self._transaction("visitor", entity, now, None, deadline, params, restore, raised)
        # Durable intent before any command.
        self.store.data["transaction"] = txn
        if not await self.store.save(verify=True):
            self.store.data["transaction"] = None
            self._block("DHW schedule state could not be saved")
            return
        self.evidence = None
        if params_equal(params, raised):
            # Already at the visitor target (set by hand): adopt it, no write.
            txn["phase"] = "raised"
            txn["ambiguous"] = False
            await self.store.save()
            return
        result = await self._write(txn, raised, [params], restore=False, temporary_ok=True)
        if result == "conflict":
            await self._end(txn, "external_change")
            await self._visitor_end("external_change")
            return
        if result in ("rejected", "blocked"):
            await self._end(txn, f"raise_{result}")
            if result == "rejected":
                # Retrying every tick would only repeat a refused request.
                await self._visitor_end("rejected")
            return
        txn["phase"] = "raised"
        txn["ambiguous"] = result == "ambiguous"
        await self.store.save()

    async def _progress_visitor(self, txn, now):
        if not usable(self.cfg):
            await self._visitor_end("unusable")
        if not await self.visitor_active(now):
            txn["deadline"] = now.isoformat()
            await self._begin_restore(txn, "visitor_ended")
            return
        params = read_params(self._state(self._entity(txn)))
        if self._settled() and params is not None and not self._candidate(txn, params):
            # Someone else changed it; visitor mode gives way and the weekly schedule is untouched.
            await self._end(txn, "external_change")
            await self._visitor_end("external_change")
            return
        await self._confirm_raise(txn, params)

    async def _confirm_raise(self, txn, params):
        """Send a raise again when the controller still shows the old target: radio
        messages get lost. Never once the raise has been seen, nor over another value."""
        if params is None or txn.get("observed"):
            return
        if params_equal(params, txn["raised"]):
            txn["observed"] = True
            await self.store.save()
            return
        attempts = txn.get("raise_attempts", 1)
        if attempts >= RAISE_ATTEMPTS or not self._settled(CONFIRM_SECONDS):
            return
        result = await self._write(
            txn,
            txn["raised"],
            [txn["original"]],
            restore=False,
            temporary_ok=txn["kind"] == "visitor",
        )
        if result in ("sent", "ambiguous", "rejected"):
            txn["raise_attempts"] = attempts + 1
            await self.store.save()

    @callback
    def _observe(self):
        txn = self.store.data["transaction"]
        if txn is None or self.evidence is None or txn["phase"] != "raised":
            return
        now = dt_util.utcnow()
        temp_state = self._state(self.cfg["cylinder_temp_entity"])
        temperature = temperature_value(temp_state, now)
        if temperature is not None:
            seen = getattr(temp_state, "last_reported", None) or temp_state.last_updated
            # A reading from before the request is not evidence from this session.
            if seen < datetime.fromisoformat(txn["requested_at"]):
                temperature = None
        self.evidence.observe(
            self._mono(),
            demand_value(self._state(self.cfg["demand_entity"]), now),
            temperature,
            read_allowed(self._state(self._entity(txn))),
            txn["raised"]["setpoint"],
            read_mode(self._state(self._entity(txn))) == "follow_schedule",
        )
        if self.evidence.begun:
            txn["charged"] = True  # saved with the next step

    async def _progress(self, txn, now):
        if txn["kind"] == "elevation" and txn["phase"] == "raised":
            if await self.visitor_active(now):
                # Keep the raised weekly target instead of restoring it at the window end.
                txn["kind"] = "visitor"
                txn["deadline"] = (self.visitor_until() or now + VISITOR_OPEN_END).isoformat()
                self.evidence = None
                self._weekly(txn["day"], "kept_raised", "visitor mode")
                await self.store.save()
        if txn["kind"] == "visitor" and txn["phase"] == "raised":
            await self._progress_visitor(txn, now)
            return
        if txn["phase"] == "raised":
            if self.evidence is None:
                await self._begin_restore(txn, "interrupted")
                return
            self._observe()
            if txn.get("charged") and self._charge_saved != txn["id"]:
                if await self.store.save():
                    self._charge_saved = txn["id"]
            params = read_params(self._state(self._entity(txn)))
            if self._settled() and params is not None and not self._candidate(txn, params):
                await self._end(txn, "external_change", pause=True)
                return
            await self._confirm_raise(txn, params)
            outcome = self.evidence.result(self._mono())
            if outcome is None and now >= datetime.fromisoformat(txn["deadline"]):
                outcome = self.evidence.deadline_outcome()
            if outcome is not None:
                await self._begin_restore(txn, outcome)
            return
        await self._restore(txn, now)

    def _settled(self, seconds=SETTLE_SECONDS):
        return self._written is None or self._mono() - self._written >= seconds

    def _candidate(self, txn, params):
        return any(params_equal(params, c) for c in txn["candidates"])

    async def _begin_restore(self, txn, outcome):
        txn["phase"] = "restoring"
        txn["outcome"] = outcome
        params = read_params(self._state(self._entity(txn)))
        if txn.get("observed") and params_equal(params, txn["restore"]):
            # The raise was seen and is gone again without a restore from us.
            txn["skipped"] = CHANGED_BY_OTHERS
        else:
            txn["skipped"] = self._deliberate(dt_util.utcnow())
        self.evidence = None
        await self.store.save()
        await self._restore(txn, dt_util.utcnow())

    async def _restore(self, txn, now, force=False):
        """Observe, then restore only from a value this transaction owns."""
        params = read_params(self._state(self._entity(txn)))
        # A raise never seen may still have been applied: send the normal target once anyway.
        unseen = txn["kind"] != "baseline" and not txn.get("observed") and not txn["attempts"]
        if params is not None and params_equal(params, txn["restore"]) and not unseen:
            if self._settled() and not force:
                await self._end(txn, txn.get("outcome") or "baseline_ok")
            return
        if params is None:
            # Unknown state keeps recovery pending rather than guessing.
            if now >= datetime.fromisoformat(txn["deadline"]) + UNKNOWN_GRACE:
                self._raise_issue(txn)
            return
        if not self._candidate(txn, params):
            if self._settled() and not force:
                await self._end(txn, "external_change", pause=True)
            return
        if not force:
            since = None if self._restore_sent is None else self._mono() - self._restore_sent
            if txn["attempts"] >= QUICK_ATTEMPTS and (since is None or since >= CONFIRM_SECONDS):
                # The quick attempts went unconfirmed: tell the owner, keep retrying slowly.
                self._raise_issue(txn)
            wait = CONFIRM_SECONDS if txn["attempts"] < QUICK_ATTEMPTS else SLOW_RETRY_SECONDS
            if not self._settled() or (since is not None and since < wait):
                return
        if txn["attempts"] >= QUICK_ATTEMPTS:
            self._raise_issue(txn)
        # A baseline is a new setpoint choice and takes the full guard; recovering an
        # owned elevation only needs the integration to be running.
        recovery = txn["kind"] != "baseline"
        result = await self._write(txn, txn["restore"], txn["candidates"], restore=recovery)
        if result == "conflict":
            await self._end(txn, "external_change", pause=True)
        elif result != "blocked":
            txn["attempts"] += 1
            self._restore_sent = self._mono()
            txn["restore_sent_at"] = _now()
            await self.store.save()

    async def _write(self, txn, target, expected, restore, temporary_ok=False):
        """Revalidate under the shared controls lock, then send one bounded request."""
        controls = self.heating.controls
        entity = self._entity(txn)
        if controls is None:
            return "blocked"
        async with controls.lock:
            if reason := self._guard(entity, restore=restore):
                self._block(reason)
                return "blocked"
            params = read_params(self._state(entity))
            if params is None:
                return "blocked"
            if not any(params_equal(params, p) for p in expected):
                return "conflict"
            if (
                not restore
                and not temporary_ok
                and read_mode(self._state(entity)) in TEMPORARY_MODES
            ):
                return "blocked"
            request = {
                "entity_id": entity,
                "setpoint": target["setpoint"],
                "overrun": params["overrun"],
                "differential": params["differential"],
            }
            self._journal("command_requested", {**request, "transaction": txn["id"]})
            self._written = self._mono()
            txn["written_at"] = _now()
            try:
                async with asyncio.timeout(CALL_TIMEOUT):
                    await self.hass.services.async_call(
                        "ramses_cc", "set_dhw_params", request, blocking=True
                    )
            except ServiceValidationError as err:
                self._journal("command_result", {"outcome": "rejected", "error": str(err)})
                return "rejected"
            except Exception as err:  # noqa: BLE001 - a timeout or RF fault may still apply
                self._journal("command_result", {"outcome": "ambiguous", "error": str(err)})
                return "ambiguous"
            # Sent to the integration only; the controller's reply is observed later.
            self._journal("command_result", {"outcome": "sent", "transaction": txn["id"]})
            return "sent"

    def _paused(self, now=None):
        """A pause in force: only for the day of the session it skipped.

        Someone else's target is never overwritten, so that session is given up; the
        next one opens only if the target is back at the normal value. A pause with no
        day (a refused normal-target write) holds until the settings change.
        """
        data = self.store.data
        if data["paused"] != self.cfg["revision"]:
            return False
        day = data.get("paused_day")
        if day is None:
            return True
        zone = dt_util.get_default_time_zone()
        return (now or dt_util.utcnow()).astimezone(zone).date().isoformat() <= day

    async def _pause(self, day, outcome):
        self.store.data["paused"] = self.cfg["revision"]
        self.store.data["paused_day"] = day
        self.store.data["consumed"] = max(filter(None, (self.store.data["consumed"], day)))
        self.store.data["last"] = {"outcome": outcome, "day": day, "at": _now()}
        self._weekly(day, outcome, CHANGED_BY_OTHERS)
        await self.store.save()
        self._journal("paused", {"outcome": outcome, "day": day})

    async def _end(self, txn, outcome, pause=False):
        if pause:
            self.store.data["paused"] = txn["revision"]
            self.store.data["paused_day"] = txn.get("day")
        await self._finish(txn, outcome)

    async def _finish(self, txn, outcome):
        data = self.store.data
        data["transaction"] = None
        if txn["kind"] == "baseline" and outcome == "baseline_ok":
            data["applied_revision"] = txn["revision"]
            if data["paused"] == txn["revision"]:
                data["paused"] = data["paused_day"] = None
        self._record(txn, outcome)
        if (
            txn["kind"] == "elevation"
            and txn.get("outcome") == "interrupted"
            and outcome == "interrupted"
            and not txn.get("charged")
            and "consumed_before" in txn
        ):
            # Interrupted before the hot water came on: the session may open again, and is
            # recorded as missed if it no longer can.
            data["consumed"] = txn["consumed_before"]
        elif txn["kind"] == "elevation":
            # How the session itself ended, whatever happened while restoring after it.
            if ended := txn.get("outcome"):
                skipped = txn["skipped"] if "skipped" in txn else self._deliberate(dt_util.utcnow())
            else:
                ended = outcome
                skipped = CHANGED_BY_OTHERS if outcome == "external_change" else None
            self._weekly(txn["day"], ended, skipped)
        self._written = self._restore_sent = None
        self.evidence = None
        self.last_block = None
        await self.store.save()
        if self.issue:
            ir.async_delete_issue(self.hass, DOMAIN, ISSUE_RESTORE)
            self.issue = False

    def _record(self, txn, outcome):
        self.store.data["last"] = {
            "kind": txn["kind"],
            "day": txn.get("day"),
            "outcome": outcome,
            "at": _now(),
        }
        self._journal("session", {"kind": txn["kind"], "outcome": outcome, "day": txn.get("day")})

    def _raise_issue(self, txn):
        if self.issue:
            return
        self.issue = True
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            ISSUE_RESTORE,
            is_fixable=False,
            severity=ir.IssueSeverity.ERROR,
            translation_key=ISSUE_RESTORE,
            translation_placeholders={
                "entity": self._entity(txn),
                "target": str(txn["restore"]["setpoint"]),
            },
        )

    def _journal(self, event, data):
        journal = getattr(self.heating, "journal", None)
        if journal is None:
            return
        try:
            journal.record(
                "dhw_schedule", scope="system", origin="controller", data={"event": event, **data}
            )
        except Exception:  # noqa: BLE001
            pass

    def _notify(self):
        for listener in list(self.listeners):
            listener()

    # -- status ------------------------------------------------------------

    @property
    def uncertain(self):
        """A requested target change is not yet confirmed by an observed reply."""
        txn = self.store.data["transaction"]
        if txn is None:
            return False
        if txn["phase"] != "raised" or not txn.get("observed"):
            return True
        # Raised, and seen to be: known for as long as the controller shows it.
        return not params_equal(read_params(self._state(self._entity(txn))), txn["raised"])

    @property
    def status(self):
        txn = self.store.data["transaction"]
        if txn is not None:
            if self.issue:
                return "recovery_pending"
            if txn["kind"] == "visitor" and txn["phase"] == "raised":
                return "visitor"
            return "elevated" if txn["phase"] == "raised" else "restoring"
        if not self.store.ready:
            return "storage_read_only"
        if not self.cfg["enabled"]:
            return "disabled"
        if not usable(self.cfg):
            return "misconfigured"
        if self._paused():
            return "paused"
        return "armed"

    def report(self):
        txn = self.store.data["transaction"]
        upcoming = None
        if self.status == "armed":
            upcoming = next_window(dt_util.utcnow(), self.cfg, dt_util.get_default_time_zone())
        return {
            "status": self.status,
            "normal_target": self.cfg["normal_target"],
            "high_target": self.cfg["high_target"],
            "weekdays": self.cfg["weekdays"],
            "window": f"{self.cfg['window_start'][:5]}-{self.cfg['window_end'][:5]}",
            "next_window": upcoming.isoformat() if upcoming else None,
            "charging_seen": bool(self.evidence and self.evidence.charged),
            "target_reached": bool(self.evidence and self.evidence.reached),
            "transaction": None
            if txn is None
            else {k: txn.get(k) for k in ("kind", "day", "phase", "deadline", "attempts")},
            "visitor": {
                "on": self.store.data["visitor"]["on"],
                "until": self.store.data["visitor"]["until"],
                "active": self._visitor_live(dt_util.utcnow()),
            },
            "last": self.store.data["last"],
            "weekly": self.store.data["weekly"],
            "weekly_problem": self.store.data["weekly_problem"],
            "paused_day": self.store.data.get("paused_day") if self.status == "paused" else None,
            "blocked": self.last_block,
            "storage": self.store.status,
            "meaning": "requested setpoint changes; controller replies are observed, not assumed",
        }


def _now():
    return dt_util.utcnow().isoformat()
