"""Gentle heating's hold on the boiler: the flow target and the power limit.

Both lapse on their own (the flow target back to the boiler's dial within a minute or two, the
limit within about four), so each is sent again well before that, and at once when the boiler
shows something else. That also means that if Home Assistant dies, nothing gentle stays behind.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import timedelta

from homeassistant.util import dt as dt_util

_LOGGER = logging.getLogger(__name__)

RESEND = timedelta(seconds=45)
RECHECK = timedelta(seconds=15)  # time for a value sent to be read back
GIVE_UP = timedelta(minutes=5)  # by then the limit has lapsed anyway
CALL_TIMEOUT = 20.0
REFUSED_AFTER = timedelta(minutes=2)
NO_FLAME = 25.0  # a flow target that puts the flame out


class BoilerHold:
    def __init__(self, hass, may_write, journal, note_flow):
        self.hass, self.may_write, self.journal = hass, may_write, journal
        self.note_flow = note_flow  # tells the boiler coordinator which flow targets are ours
        self.flow_entity = self.cap_entity = None
        self.sent = {}  # entity -> (value, when)
        self.failed = {}  # entity -> why the last call failed
        self.failing = {}  # entity -> since when every call has failed
        self.releasing_since = None

    @property
    def held(self) -> bool:
        return bool(self.sent)

    def refused(self, now) -> bool:
        """The boiler has not taken a command for so long that it is not under control."""
        return any(now - since >= REFUSED_AFTER for since in self.failing.values())

    def _reads(self, entity, value) -> bool:
        state = self.hass.states.get(entity)
        try:
            return abs(float(state.state) - value) <= 0.6
        except AttributeError, TypeError, ValueError:
            return False

    def _due(self, entity, value, now) -> bool:
        last = self.sent.get(entity)
        if last is None or last[0] != value:
            return True
        age = now - last[1]
        return age >= RESEND or (age >= RECHECK and not self._reads(entity, value))

    async def _send(self, entity, value) -> bool:
        now = dt_util.utcnow()
        changed = entity not in self.sent or self.sent[entity][0] != value
        if not self.may_write():
            self.failing.setdefault(entity, now)
            return False
        if entity == self.flow_entity:
            self.note_flow(value, now)
        # Noted before the call: it may have reached the boiler although it failed.
        self.sent[entity] = (value, now)
        why = None
        try:
            async with asyncio.timeout(CALL_TIMEOUT):
                await self.hass.services.async_call(
                    "number", "set_value", {"entity_id": entity, "value": value}, blocking=True
                )
        except Exception as err:  # noqa: BLE001 - tried again at the next look
            why = type(err).__name__
            _LOGGER.warning("Gentle heating could not set %s to %s: %s", entity, value, why)
        if changed or why != self.failed.get(entity):
            self.journal("command", {"entity": entity, "value": value, "error": why})
        self.failed[entity] = why
        if why is None:
            self.failing.pop(entity, None)
        else:
            self.failing.setdefault(entity, now)
        return why is None

    async def hold(self, flow_entity, cap_entity, wanted):
        """Keep both where the plan wants them. Call it often: it sends only what is due.

        ``wanted()`` is (flow target, limit), or None once the boiler is no longer ours. It is
        asked before each command, because the one before may have taken a while.
        """
        self.flow_entity, self.cap_entity = flow_entity, cap_entity
        self.releasing_since = None
        # The limit first: no burn without it. The flow target is still sent, but one that
        # keeps the flame out; sending nothing would leave the boiler to its dial.
        if (now_wanted := wanted()) is None:
            return
        cap = now_wanted[1]
        if self._due(cap_entity, cap, dt_util.utcnow()):
            await self._send(cap_entity, cap)
        if (now_wanted := wanted()) is None:
            return
        target = now_wanted[0]
        if cap_entity in self.failing:
            target = min(target, NO_FLAME)
        if self._due(flow_entity, target, dt_util.utcnow()):
            await self._send(flow_entity, target)

    async def limit(self, cap_entity, wanted):
        """Keep only the power limit where ``wanted()`` has it, or do nothing once that is None:
        the conventional strategy has the flow target, as in a hot water run."""
        self.cap_entity, self.releasing_since = cap_entity, None
        self.sent.pop(self.flow_entity, None)
        self.failing.pop(self.flow_entity, None)
        if (cap := wanted()) is not None and self._due(cap_entity, cap, dt_util.utcnow()):
            await self._send(cap_entity, cap)

    async def release(self, normal):
        """Put the normal limit back, until the boiler shows it. The flow target is not ours to
        put back: the conventional strategy sends its own as soon as it has the boiler."""
        if not self.held:
            return
        now, entity = dt_util.utcnow(), self.cap_entity
        if self.releasing_since is None:
            self.releasing_since = now
            self.sent.pop(self.flow_entity, None)
        sent = self.sent.get(entity)
        back = sent is not None and sent[0] == normal and self._reads(entity, normal)
        if back or now - self.releasing_since >= GIVE_UP:
            self.journal("released" if back else "limit_left_to_lapse", {"value": normal})
            self.sent, self.failing, self.releasing_since = {}, {}, None
        elif self._due(entity, normal, now):
            await self._send(entity, normal)


class StoredLimit:
    """The power limit in the boiler's own memory, raised for a hot water run and put back.

    The limit ``BoilerHold`` sends cannot pass it. It does not lapse, so whatever happens it must
    be put back. What it was is saved before it is raised, and forgotten only after the boiler has
    shown it again for a while: a command can arrive late, and a reading can be an old one. A
    restart, a fault or gentle heating turned off in between makes no difference.

    Only a value that is neither the old nor the raised one proves that someone else set it; that
    one is left alone. The memory wears, so nothing is written that is not needed, and a run
    raises it twice at the most.
    """

    MOST = 2  # times raised in one run
    TRIES = 3  # to have it raised, each time
    AGAIN = timedelta(seconds=60)
    AGAIN_MOST = timedelta(minutes=10)
    SETTLED = timedelta(seconds=15)  # what is read sooner after a command may be from before it
    SURE = timedelta(seconds=30)  # that a value is someone else's
    WATCH = timedelta(minutes=10)  # after it is back
    ALARM = timedelta(minutes=10)

    def __init__(self, hass, may_write, save, journal, alarm):
        self.hass, self.may_write, self.save = hass, may_write, save
        self.journal, self.alarm = journal, alarm
        # {"entity", "back", "to"} from before it is raised until it is surely back, with the run
        # it was for and how often that has raised it.
        self.held = None
        self.raising = False  # it is to be up now
        self._run, self._raises = None, 0
        self._skip = False  # not again in this run
        self._begin()

    def _begin(self):
        """Another value is to be sent."""
        self._sent_at, self._tries, self._since = None, 0, None
        self._seen = False  # the raised value has been read
        self._back_at = self._other_at = None

    @property
    def up(self) -> bool:
        """It is, or may be, above what it was."""
        return self.held is not None and self._back_at is None

    def restore(self, stored):
        """What was raised when Home Assistant stopped."""
        try:
            entity, back, to = stored["entity"], float(stored["back"]), float(stored["to"])
        except KeyError, TypeError, ValueError:
            return
        if isinstance(entity, str) and entity.startswith("number.") and 0 < back < to <= 100:
            run, raises = stored.get("run"), stored.get("raises")
            self._run = run if isinstance(run, str) else None
            self._raises = raises if type(raises) is int else self.MOST
            self.held = {"entity": entity, "back": back, "to": to}
            self.held |= {"run": self._run, "raises": self._raises}

    def _read(self, entity) -> float | None:
        state = self.hass.states.get(entity)
        if state is None or state.attributes.get("unit_of_measurement") != "%":
            return None
        try:
            value = float(state.state)
        except TypeError, ValueError:
            return None
        return value if 0 < value <= 100 else None

    def _is(self, value, key) -> bool:
        return value is not None and abs(value - self.held[key]) <= 0.6

    async def _send(self, value):
        self._sent_at, self._tries, why = dt_util.utcnow(), self._tries + 1, None
        try:
            async with asyncio.timeout(CALL_TIMEOUT):
                await self.hass.services.async_call(
                    "number",
                    "set_value",
                    {"entity_id": self.held["entity"], "value": value},
                    blocking=True,
                )
        except Exception as err:  # noqa: BLE001 - tried again later
            why = type(err).__name__
            _LOGGER.warning("Could not set %s to %s: %s", self.held["entity"], value, why)
        self.journal("stored_limit", {**self.held, "sent": value, "error": why})

    async def _forget(self, why):
        self.journal(why, dict(self.held))
        self.held, self.raising = None, False
        self._begin()
        self.alarm(None)
        await self.save(None)

    async def _someone_elses(self, value, now) -> bool:
        """It shows neither value: it is left as it is, and forgotten once that is sure."""
        if value is None or self._is(value, "back") or self._is(value, "to"):
            self._other_at = None
            return False
        self._other_at = self._other_at or now
        if now - self._other_at >= self.SURE:
            self._skip = True
            await self._forget("stored_limit_set_by_someone_else")
        return True

    async def follow(self, entity, wanted, run):
        """One look. ``wanted()`` is the limit to raise it to, or None: as it was. ``run`` says
        which hot water run this is."""
        run = run.isoformat() if run else None
        if run is not None and run != self._run:
            self._run, self._raises, self._skip = run, 0, False
        may = self.raising or not (self._skip or self._raises >= self.MOST)
        want = wanted()
        if self.raising and want is not None and want < self.held["to"] - 0.6:
            may = False  # less is asked for than it was raised to
        if want is None or not may:
            if self.held:
                await self._put_back()
        elif self.raising:
            await self._keep_raised()
        elif self.held or entity:
            await self._raise(entity, wanted)

    async def _raise(self, entity, wanted):
        """Raise it, once what it was, and that it is about to be raised, is safely noted."""
        value, held = self._read(entity) if entity else None, self.held
        top = self.hass.states.get(entity).attributes.get("max") if value else None
        to = min(wanted(), top) if isinstance(top, (int, float)) else wanted()
        to = float(round(to))
        if held and (held["entity"], held["to"]) != (entity, to):
            await self._put_back()  # that one first, to its end
            return
        if held and await self._someone_elses(value, dt_util.utcnow()):
            return
        if value is None or not self.may_write() or (not held and value >= to - 0.6):
            return
        back = held["back"] if held else value
        noted = {"entity": entity, "back": back, "to": to}
        noted |= {"run": self._run, "raises": self._raises + 1}
        if not await self.save(noted):
            self._skip = True  # what cannot be remembered is not raised
            return
        # From here on it is put back, whether or not it comes to raising it.
        self.held, self._raises = noted, noted["raises"]
        self._begin()
        # Saving takes a moment.
        if wanted() is None or not self.may_write():
            return
        self.raising = True
        await self._send(to)

    async def _keep_raised(self):
        now, value = dt_util.utcnow(), self._read(self.held["entity"])
        if value is None or await self._someone_elses(value, now):
            return
        # Once seen, the old value is an old reading, or someone's wish: nothing is sent.
        self._seen = self._seen or self._is(value, "to")
        lost = not self._seen and now - self._sent_at >= self.AGAIN
        if lost and self._tries < self.TRIES and self.may_write():
            await self._send(self.held["to"])

    async def _put_back(self):
        now = dt_util.utcnow()
        if self.raising or self._since is None:
            self.raising = False
            self._begin()
            self._since = now
        held, value = self.held, self._read(self.held["entity"])
        if await self._someone_elses(value, now):
            return
        if self._sent_at is None:
            await self._send(held["back"])
            return
        if self._is(value, "back"):
            if now - self._sent_at >= self.SETTLED:
                self._back_at = self._back_at or now
                self._tries, self._since = 0, now
                self.alarm(None)
                if now - self._back_at >= self.WATCH:
                    await self._forget("stored_limit_back")
            return
        self._back_at = None
        if now - self._since >= self.ALARM:
            self.alarm(held)
        wait = min(self.AGAIN_MOST, self.AGAIN * 2 ** max(0, min(self._tries, 10) - 1))
        if now - self._sent_at >= wait:
            await self._send(held["back"])

    async def hand_back(self):
        """Once, before the integration stops. It stays noted, and the next start sees to it."""
        if not self.held:
            return
        value = self._read(self.held["entity"])
        old, raised = self._is(value, "back"), self._is(value, "to")
        if raised or (self.up and (old or value is None)):
            await self._send(self.held["back"])
