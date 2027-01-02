"""v2 coordinator: gather inputs from Home Assistant, run model then policy, act once.

All decisions live in `core.model` and `core.policy`. This module is glue: it
reads entities, converts units, loads the room geometry, calls the pure
functions, performs the single service call the policy asked for, and
publishes a snapshot for the entities.
"""

from __future__ import annotations

import asyncio
import logging
import math
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CoreState, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import TemperatureConverter

from ...optimum.model import last_switchpoint, next_switchpoints, setpoint_at
from ..at_home import saturday_week
from ..realfeel import extra_share
from .const import (
    ACTUATOR_CALL_TIMEOUT,
    AFTERNOON_END,
    CONF_ADAPTIVE_ENABLED,
    CONF_ASYMMETRY_ENABLED,
    CONF_BACKUP_CLIMATE,
    CONF_CAP_DOWN,
    CONF_CAP_UP,
    CONF_DHW_ACTIVE_ENTITY,
    CONF_FLOW_TEMP_ENTITY,
    CONF_GROUND_TEMP,
    CONF_HOUSE_DIR,
    CONF_IRRADIANCE_SENSOR,
    CONF_MANUAL_FLOW_TEMP,
    CONF_MANUAL_HOLD,
    CONF_MODE,
    CONF_NAME,
    CONF_OCCUPANCY_SENSOR,
    CONF_OUTDOOR_TEMP_SENSOR,
    CONF_OVERDRIVE_LIMIT,
    CONF_OVERDRIVE_STRENGTH,
    CONF_OVERRIDE_DURATION,
    CONF_PREHEAT_RELEASE,
    CONF_PRIMARY_CLIMATE,
    CONF_REALFEEL_POINTS,
    CONF_ROOM_FILE,
    CONF_ROOM_ID,
    CONF_RUN_INTERVAL,
    CONF_TIME_WINDOW_ENABLED,
    CONF_TIME_WINDOW_END,
    CONF_TIME_WINDOW_START,
    CONF_TRUST_K,
    CONF_UNOCCUPIED_DURATION,
    CONF_WEATHER_ENTITY,
    CONF_WEEKDAY_AFTERNOON_OFFSET,
    CONF_WEEKDAY_EVENING_OFFSET,
    CONF_WEEKDAY_MORNING_OFFSET,
    CONF_WEEKEND_AFTERNOON_OFFSET,
    CONF_WEEKEND_EVENING_OFFSET,
    CONF_WEEKEND_MORNING_OFFSET,
    CONF_WINDOW_DELAY,
    CONF_WINDOW_OPEN_DELAY,
    CONF_WINDOW_SETPOINT,
    CONF_ZONE_SETPOINT_MAX,
    CONF_ZONE_SETPOINT_MIN,
    CYCLE_TIMEOUT,
    DEFAULT_CAP,
    DEFAULT_GROUND_TEMP,
    DEFAULT_HOUSE_DIR,
    DEFAULT_MANUAL_FLOW_TEMP,
    DEFAULT_MANUAL_HOLD,
    DEFAULT_MODE,
    DEFAULT_OVERDRIVE_LIMIT,
    DEFAULT_OVERDRIVE_STRENGTH,
    DEFAULT_OVERRIDE_DURATION,
    DEFAULT_PREHEAT_RELEASE,
    DEFAULT_REALFEEL_POINTS,
    DEFAULT_RUN_INTERVAL,
    DEFAULT_TIME_WINDOW_ENABLED,
    DEFAULT_TIME_WINDOW_END,
    DEFAULT_TIME_WINDOW_START,
    DEFAULT_TRUST_K,
    DEFAULT_UNOCCUPIED_DURATION,
    DEFAULT_WEEKDAY_AFTERNOON_OFFSET,
    DEFAULT_WEEKDAY_EVENING_OFFSET,
    DEFAULT_WEEKDAY_MORNING_OFFSET,
    DEFAULT_WEEKEND_AFTERNOON_OFFSET,
    DEFAULT_WEEKEND_EVENING_OFFSET,
    DEFAULT_WEEKEND_MORNING_OFFSET,
    DEFAULT_WINDOW_DELAY,
    DEFAULT_WINDOW_OPEN_DELAY,
    DEFAULT_WINDOW_SETPOINT,
    DEFAULT_ZONE_SETPOINT_MAX,
    DEFAULT_ZONE_SETPOINT_MIN,
    DOMAIN,
    ENTITY_AT_HOME_MODE,
    ENTITY_HOLIDAY_MODE,
    EVENING_END,
    MODE_ACTIVE,
    MORNING_END,
    MORNING_START,
    OUTDOOR_CACHE_MAX_AGE_H,
    THERMOSTAT_STEP,
)
from .core.geometry import RoomGeometry, load_house, load_room
from .core.maintenance import LOOKAHEAD, MAX_GAP, MAX_PUSH_K, CoolingTrend
from .core.model import (
    Correction,
    Environment,
    ModelParams,
    operative_temperature,
    radiator_output_w,
    required_air_temperature,
    sky_depression_k,
    steady_state_mrt,
)
from .core.overdrive import (
    HOLD_MAX_K,
    OverdriveState,
    hold_step,
    overdrive_step,
    overdrive_wanted,
    with_hold,
)
from .core.policy import (
    RECENT_WRITES_KEPT,
    Action,
    Decision,
    OverrideMemory,
    PolicyInputs,
    PolicyParams,
    State,
    ZoneState,
    decide,
)
from .core.sensor_match import gap_step, to_zone, zone_offset
from .hub import SAVE_EVERY_S, OTHubData
from .schedule_fetch import ScheduleFetcher
from .store import OTStore

_LOGGER = logging.getLogger(__name__)

UNAVAILABLE = ("unknown", "unavailable", "", None)

# Absolute actuator limits accepted by evohome. Configured policy bounds must
# stay inside this range.
ZONE_SETPOINT_MIN = 5.0
ZONE_SETPOINT_MAX = 35.0

# A service response only tells us that Home Assistant accepted the command.  A
# primary thermostat report newer than the command is required before calling it
# confirmed.  This is deliberately runtime-only: a restart cannot turn an old
# device state into an acknowledgement for a command this coordinator did not
# send.
READBACK_TIMEOUT = timedelta(minutes=3)
STARTUP_SETTLE_TIME = timedelta(minutes=2)
# A restart carries the overdrive over when the room last ran this recently.
OVERDRIVE_RESTORE_MAX_AGE = timedelta(minutes=30)
OVERDRIVE_RESTORE_MAX_K = 3.0
# How long a missing room sensor freezes the overdrive before the thermostat's own
# reading is accepted in its place.
AIR_FALLBACK_HOLD = timedelta(minutes=30)
# A sensor that has shown no sign of life for this long is quiet. It may only be sitting in
# a steady room, so its reading is kept (until the sensor watch's own limit), but it teaches
# the sensor gap nothing, and it is only written on while the thermostat bears it out.
AIR_QUIET = timedelta(minutes=30)
AIR_QUIET_TOLERANCE_K = 0.5
# Longest step the sensor gap learns from at once, however long since the last one.
GAP_MAX_STEP_H = 0.5
# A cloud schedule still short of a switchpoint this long gone is not lagging but stuck.
CLOUD_LAG_MAX = timedelta(hours=1)
# The cooling and braking forecasts need a reading at least this often.
FORECAST_MAX_INTERVAL = timedelta(minutes=5)
# This many failed cycles in a row and the room is published as failed.
CYCLE_FAILURES_MAX = 3
STATE_FAILED = "failed"
# After a start a room sensor may come back with an old cached reading (see _unheard_air).
# Until it is heard from again it is checked against the thermostat's own reading; it is
# taken on trust after this long, or at once when the two agree this closely.
AIR_UNHEARD_MAX = timedelta(minutes=25)
# Measurements a room sensor makes besides temperature. A changed value of one on the
# same device is the device reporting, and so stands behind its unchanged temperature.
EVIDENCE_CLASSES = frozenset(
    {"humidity", "temperature", "atmospheric_pressure", "illuminance", "carbon_dioxide"}
)
AIR_UNHEARD_TOLERANCE_K = 0.2
# Only where the room sensor and the zone's sensor are one device: their usual gap is no
# more than this. A separate room sensor's gap moves too much to judge it by.
AIR_UNHEARD_SAME_K = 0.2
# After a restart RAMSES can re-emit a cached zone target with a fresh
# last_reported stamp.  A post-settling value that contradicts persisted
# ownership must be reported again at least this much later before policy may
# treat it as a hand change; agreeing values reconcile immediately.
STARTUP_CONFIRM_SPAN = timedelta(minutes=5)
READBACK_MAX_AGE = timedelta(minutes=5)
# Same-temperature renewals stay unverified because RAMSES exposes no inbound
# packet provenance to Home Assistant (docs/renewal-acknowledgement-2026-09-20.md).
# These hints describe what the status means and what to check.  They must not
# claim the command was lost or that a valve did or did not move.
READBACK_HINTS = {
    "matching_readback_unverified": (
        "The thermostat reports the requested target, but no setpoint or mode "
        "transition distinguishes this command from earlier state; an expiry-only "
        "change is not accepted for a same-temperature renewal. This is an "
        "unverified acknowledgement, not evidence of a lost command. If the zone "
        "keeps reporting the target and the override expiry, no action is needed."
    ),
    "readback_timed_out": (
        "No qualifying primary thermostat report arrived within 3 minutes of the "
        "service call. Unconfirmed is not the same as undelivered: Home Assistant "
        "attributes cannot show whether a report came from the controller. Check "
        "the RAMSES gateway status and the zone's reported mode and expiry; HHO "
        "keeps its normal bounded retry and does not clear manual holds."
    ),
}
COMFORT_MODEL_VERSION = "steady_state_ot_v4"
# The most an away setback may take off a room's target, whatever the settings say.
AWAY_SETBACK_MAX_K = 2.0
# The most heat spreading may lift a room's zone target, whatever the settings say.
SPREAD_MAX_K = 2.0


@dataclass
class OTCoordinatorData:
    """Snapshot published to entities after each cycle."""

    state: str = State.NO_DATA.value
    reason: str = ""
    action: str = Action.NONE.value
    mode: str = DEFAULT_MODE
    enabled: bool = True
    last_run: datetime | None = None
    last_write: datetime | None = None
    last_written_setpoint: float | None = None
    # Command lifecycle.  `sent` means HA completed the service call; only
    # `confirmed` means the primary thermostat subsequently reported the
    # requested setpoint.
    requested_target: float | None = None
    sent_target: float | None = None
    pending_target: float | None = None
    confirmed_target: float | None = None
    requested_at: datetime | None = None
    sent_at: datetime | None = None
    pending_since: datetime | None = None
    confirmed_at: datetime | None = None
    readback_at: datetime | None = None
    readback_status: str = "not_attempted"
    readback_timed_out: bool = False
    # Actionable explanation for an unconfirmed outcome.  It never asserts
    # failed delivery or valve actuation; see docs/command-confirmation.md.
    readback_hint: str = ""
    write_status: str = "not_attempted"
    # Target
    schedule_setpoint: float | None = None
    schedule_source: str = "none"
    # Optional RF schedule download diagnostics (never on the control path).
    schedule_fetch_status: str = "not_attempted"
    schedule_fetch_failure_class: str | None = None
    schedule_fetch_attempts: int = 0
    schedule_next_retry_at: datetime | None = None
    model_version: str = COMFORT_MODEL_VERSION
    target_ot: float | None = None
    adaptive_shift: float = 0.0
    occupancy_status: str = "no_sensor"
    occupancy_offset: float = 0.0
    # Taken off the target while nobody is at home (see control.away).
    away_setback_k: float = 0.0
    away_status: str = "off"
    next_switchpoint_at: datetime | None = None
    next_switchpoint_setpoint: float | None = None
    # Room state
    air_temp: float | None = None
    air_temp_source: str = ""
    # The sensor chosen for this room's air temperature ("" when it is the thermostat's
    # own), when it was last heard from, and whether another reading is standing in for it
    # this cycle and why: it is unavailable, or it has kept its last value for longer than
    # the sensor watch allows. The stand-in is the zone's own temperature plus the two
    # sensors' usual difference (the stored sensor gap), when one is known.
    air_sensor: str = ""
    air_heard_at: datetime | None = None
    air_standin: bool = False
    air_standin_reason: str = ""
    # The accepted air reading as an observation: when its source was last written, when
    # its value last changed, and whether it is a new report from the room's own sensor ("ok") or something lesser
    # ("fallback", "unchanged since the start", "not heard since the start", "no
    # reading"). Used by the planner, the cooling forecast and the trial record.
    air_reported_at: datetime | None = None
    # When the value last changed: the one time a reading is certainly a new measurement
    # (a radio integration can re-write an unchanged cached value at any time).
    air_changed_at: datetime | None = None
    air_qualified: bool = False
    air_quality: str = "no reading"
    # The latest sign that the sensor itself was physically heard from, and what it was
    # ("value change", "device measurement change", "radio last seen"); None and "none" when
    # there is none since the last restart. The planner's age limit applies to this.
    air_evidence_at: datetime | None = None
    air_evidence: str = "none"
    zone_setpoint: float | None = None
    # The zone's own reading (what Evohome drives the valve from), the filtered gap
    # air_temp - zone_temp, and the offset taken off written targets when matching is on.
    zone_temp: float | None = None
    sensor_gap_k: float | None = None
    sensor_match: bool = False
    sensor_offset_k: float = 0.0
    # Overdrive added to the written zone target (negative: taken off), and the pre-heat
    # push added to a pre-heat target while the room is behind its plan.
    overdrive_k: float = 0.0
    # The part of the overdrive that stays on when the room is on target.
    overdrive_hold_k: float = 0.0
    maintenance_push_k: float = 0.0
    brake_cap_k: float | None = None
    cycle_shadow: dict | None = None
    # Heat spreading: the lift worked out for this room, its mode ("active" or only
    # reported, "shadow"), and whether it is what this cycle's target really carries.
    spread_k: float | None = None
    spread_mode: str = "off"
    spread_applied: bool = False
    preheat_push_k: float = 0.0
    # Gentle heating runs the house, and what it tells this zone (None: the plain target).
    gentle: bool = False
    gentle_setpoint: float | None = None
    # Model
    mrt_steady_state: float | None = None
    operative_temp: float | None = None
    offset_physical: float | None = None
    offset_trusted: float | None = None
    offset_asymmetry: float | None = None
    offset_final: float | None = None
    # RealFeel boost: how far "feels like" is below outdoor (None: not in use or not known),
    # what that adds to the share of the correction (0-1), and the K it adds to the target.
    realfeel_gap_k: float | None = None
    realfeel_share: float = 0.0
    realfeel_k: float = 0.0
    air_setpoint: float | None = None
    # Air target for the next upward switchpoint's setpoint (None unless one is ahead); what a
    # pre-heat commands. `air_setpoint` stays the target for the period now in force.
    preheat_setpoint: float | None = None
    # True while HHO's own pre-heat is the room's decision, so the boiler side judges the
    # room against `preheat_setpoint` rather than `air_setpoint`.
    preheating: bool = False
    preheat_status: str = ""
    would_write: float | None = None
    capped: bool = False
    solar_k: float = 0.0
    sum_l: float | None = None
    # Environment
    outdoor_temp: float | None = None
    outdoor_source: str = ""
    wind_ms: float | None = None
    ghi_wm2: float | None = None
    cloud_fraction: float | None = None
    running_mean_outdoor: float | None = None
    # Outdoor temperature the opaque walls are modelled at (lagged for thermal mass).
    outdoor_opaque: float | None = None
    # Night-sky cooling of a vertical outer face, K below outdoor air (0 by day).
    sky_depression_k: float | None = None
    flow_temp_used: float | None = None
    radiator_output_w: float | None = None
    installed_output_dt50_w: float | None = None
    # Overrides
    window_override_active: bool = False
    time_window_active: bool = True
    # Diagnostics
    fallbacks: list[str] = field(default_factory=list)
    geometry_warnings: list[str] = field(default_factory=list)
    glazed_area_m2: float | None = None
    total_area_m2: float | None = None


class OTCoordinator(DataUpdateCoordinator[OTCoordinatorData]):
    """Coordinator for one room."""

    # Whether the room is checked often enough for the cooling and braking forecasts.
    _forecast_fits = True

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        store: OTStore,
        *,
        config=None,
        state_reader=None,
        write_guard=None,
        journal=None,
        preheat_hint=None,
        preheat_push_hint=None,
        overdrive_settings=None,
        away_setback=None,
        realfeel_hint=None,
        spread_hint=None,
        gentle_hint=None,
        gentle_holds=None,
        gentle_until=None,
        cycle_hint=None,
        passive_hint=None,
        at_home_hint=None,
        stale_limit=None,
    ) -> None:
        self._cycle_lock = asyncio.Lock()
        self._entry = entry
        self._store = store
        self.journal = journal
        # Stable HHO room id (the control config key); Controls sets it after construction.
        self.journal_room_id: str | None = None
        self._journal_last: dict[str, Any] = {}
        self._config: dict[str, Any] = (
            dict(config) if config is not None else {**entry.data, **entry.options}
        )
        self._state_reader = state_reader or hass.states.get
        # ``(safe) -> str | None``: why the zone may not be written, or None. ``safe`` is a
        # release or the open-window setback, which need no room reading to be right.
        self._write_guard = write_guard or (lambda _safe: "no write guard")
        # ``(now) -> (mode, plan)``: the planner's pre-heat for this room (see Optimum.preheat).
        self._preheat_hint = preheat_hint or (lambda _now, _zone, _goal: ("off", None))
        # ``() -> K``: the pre-heat push while this room pre-heats behind its plan (else 0).
        self._preheat_push_hint = preheat_push_hint or (lambda: 0.0)
        # ``() -> dict``: warm-up settings with the overdrive limit, strength and period.
        self._overdrive_settings = overdrive_settings or (lambda: {})
        # (setback K, status) while nobody is at home; lowers the target, never raises it.
        self._away_setback = away_setback or (lambda _now: (0.0, "off"))
        # ``(now, outdoor) -> (gap K or None, most points)``: see control.realfeel.
        self._realfeel_hint = realfeel_hint or (lambda _now, _outdoor: (None, 0))
        # (lift K, mode) from the house's heat spreading (see control.spread).
        self._spread_hint = spread_hint or (lambda _now: (None, "off"))
        self._cycle_hint = cycle_hint
        # ``() -> (steering, target for the zone or None)``: see control.gentle_watch.
        self._gentle_hint = gentle_hint or (lambda: (False, None))
        self._gentle_holds = gentle_holds or (lambda: False)
        # ``() -> datetime | None``: when a radiator turned down for hot water must be back.
        self._gentle_until = gentle_until or (lambda: None)
        self._last_cycle_proposal = None
        self._cycle_limit = 0.0
        # ``() -> str | None``: why the integration must stand down (the Evohome controller
        # is in away or off), or None. While set the room is left alone, as in holiday mode.
        self._passive_hint = passive_hint or (lambda: None)
        self._at_home_hint = at_home_hint or (lambda now: ())
        # ``() -> timedelta | None``: how long the room's own air sensor may go unheard
        # before the thermostat's reading stands in (the sensor watch); None: no limit.
        self._stale_limit = stale_limit or (lambda: None)
        # This cycle's verdict on the room's own air sensor (see _air_temperature).
        self._air_sensor = ""
        self._air_standin_reason = ""
        self._air_heard_at: datetime | None = None
        self._gap_evidence_at: datetime | None = None  # see _sensor_gap
        self._overdrive = self._restored_overdrive(store)
        self.predictive_maintenance_enabled = False
        self.at_home_enabled = False  # follow Saturday's schedule in at-home mode
        self.predictive_braking_enabled = False
        self._cooling = CoolingTrend()
        self._air_fallback_since: datetime | None = None
        # The room sensor's value when first seen after this start, and when that was;
        # _air_heard once it has changed.
        self._air_first: tuple | None = None
        self._air_heard = False
        # The same question for the published observation record (any source): the first
        # (source, value) seen since this start, and whether its value has changed since.
        self._obs_first: tuple | None = None
        self._obs_new = False
        self._obs_seen: tuple | None = None  # (source, value, cycle that first saw it)
        # Evidence older than this proves nothing. Coming up with Home Assistant, every
        # state has just been put back from a cache, so only what arrives once it is
        # running counts; set up on its own (an options save), the states around it are
        # the real ones and all of it counts.
        self.air_observed: OTCoordinatorData | None = None
        self._evidence_restart = hass.state is not CoreState.running
        self._evidence_floor: datetime | None = None
        self.write_status = "not_attempted"
        # Command/readback state is intentionally not persisted.  Policy memory
        # remains persistent exactly as before, but it is not an acknowledgement
        # from a device after an integration restart.
        self._requested_target: float | None = None
        self._sent_target: float | None = None
        self._pending_target: float | None = None
        self._confirmed_target: float | None = None
        self._requested_at: datetime | None = None
        self._sent_at: datetime | None = None
        self._pending_since: datetime | None = None
        self._confirmed_at: datetime | None = None
        self._readback_at: datetime | None = None
        self._readback_status = "not_attempted"
        self._readback_timed_out = False
        self._pre_send_setpoint: float | None = None
        self._pre_send_mode: str | None = None
        self._pre_send_until: datetime | str | None = None
        self._pre_send_owned = False
        self._service_echo_state: tuple[float, str | None, datetime | str | None] | None = None
        self._owned_command_state: tuple[float, str | None, datetime | str | None] | None = None
        self._service_completed_at: datetime | None = None
        self._command_reverted = False
        self._reversion_retry_used = False
        # A write whose service call failed or timed out, which may still have arrived.
        self._attempted: tuple[float, datetime] | None = None
        # The last command was already the one repeat a lost command gets.
        self._lost_retry_used = False
        self._block: str | None = None
        self._cycle_failures = 0
        self._saved_at: datetime | None = None
        self._pending_action: Action | None = None
        self._enabled: bool = True
        self._occupancy_enabled: bool = True
        self._sensor_match_enabled: bool = False
        self._mode: str = str(self._config.get(CONF_MODE, DEFAULT_MODE))
        self._geometry: RoomGeometry | None = None
        self._geometry_error: str | None = None
        self._retry_cancel = None
        self._schedule_fetcher = ScheduleFetcher(hass, store)
        self._schedule_source = "none"
        self._restore_complete: bool = False  # set by setup once restored entity states are in
        self._startup_reconciliation_pending = any(
            store.get(key) is not None
            for key in (
                "last_written_setpoint",
                "last_written_at",
                "manual_detected_at",
                "manual_release_at",
                "manual_setpoint",
            )
        )
        self._startup_reconcile_after: datetime | None = None
        self._startup_candidate: tuple[float, datetime] | None = None
        self._tunables: dict[str, float] = {}
        hub_cfg = (hass.data.get(DOMAIN, {}).get("hub") or {}).get("config") or {}
        for key, default in (
            (CONF_TRUST_K, DEFAULT_TRUST_K),
            (CONF_REALFEEL_POINTS, DEFAULT_REALFEEL_POINTS),
            (CONF_CAP_UP, DEFAULT_CAP),
            (CONF_CAP_DOWN, DEFAULT_CAP),
            (CONF_OVERDRIVE_LIMIT, DEFAULT_OVERDRIVE_LIMIT),
            (CONF_OVERDRIVE_STRENGTH, DEFAULT_OVERDRIVE_STRENGTH),
        ):
            stored = store.get(key)
            fallback = self._config.get(
                key, hub_cfg.get(key, default)
            )  # room override > hub default > built-in
            self._tunables[key] = float(stored if stored is not None else fallback)
        interval = timedelta(
            minutes=float(self._config.get(CONF_RUN_INTERVAL, DEFAULT_RUN_INTERVAL))
        )
        self._forecast_fits = interval <= FORECAST_MAX_INTERVAL
        super().__init__(
            hass, _LOGGER, config_entry=entry, name=f"OT {self.room_name}", update_interval=interval
        )

    # ------------------------------------------------------------------
    # Properties used by entities
    # ------------------------------------------------------------------

    @property
    def room_name(self) -> str:
        return str(self._config.get(CONF_NAME, "Room"))

    @property
    def room_id(self) -> str:
        rid = self._config.get(CONF_ROOM_ID)
        return str(rid) if rid else self.room_name.lower().replace(" ", "_")

    @property
    def enabled(self) -> bool:
        return self._enabled

    @enabled.setter
    def enabled(self, value: bool) -> None:
        self._enabled = value

    @property
    def occupancy_enabled(self) -> bool:
        return self._occupancy_enabled

    @occupancy_enabled.setter
    def occupancy_enabled(self, value: bool) -> None:
        self._occupancy_enabled = value

    @property
    def sensor_match_enabled(self) -> bool:
        return self._sensor_match_enabled

    @sensor_match_enabled.setter
    def sensor_match_enabled(self, value: bool) -> None:
        self._sensor_match_enabled = value

    @property
    def mode(self) -> str:
        return self._mode

    @mode.setter
    def mode(self, value: str) -> None:
        self._mode = value

    @property
    def geometry(self) -> RoomGeometry | None:
        return self._geometry

    def get_tunable(self, key: str) -> float:
        return self._tunables[key]

    def set_tunable(self, key: str, value: float) -> None:
        self._tunables[key] = float(value)
        self._store.set(key, float(value))

    # ------------------------------------------------------------------
    # Geometry
    # ------------------------------------------------------------------

    def _house_dir(self) -> Path:
        hub = self._hub_config()
        raw = hub.get(CONF_HOUSE_DIR)
        if not raw:
            return Path(__file__).parent / DEFAULT_HOUSE_DIR  # shipped with the integration
        p = Path(str(raw))
        return p if p.is_absolute() else Path(self.hass.config.path(str(raw)))

    def _load_geometry_sync(self) -> RoomGeometry:
        house_dir = self._house_dir()
        house = load_house(house_dir / "house.yaml")
        room_file = self._config.get(CONF_ROOM_FILE)
        path = Path(room_file) if room_file else house_dir / "rooms" / f"{self.room_id}.yaml"
        return load_room(path, house)

    async def async_load_geometry(self) -> None:
        """(Re)load the room's survey file. Errors are kept, not raised."""
        try:
            self._geometry = await self.hass.async_add_executor_job(self._load_geometry_sync)
            self._geometry_error = None
            for w in self._geometry.warnings:
                _LOGGER.warning("OT %s geometry: %s", self.room_name, w)
        except Exception as exc:  # noqa: BLE001
            self._geometry = None
            self._geometry_error = f"{type(exc).__name__}: {exc}"
            _LOGGER.error(
                "OT %s: cannot load room geometry: %s", self.room_name, self._geometry_error
            )

    # ------------------------------------------------------------------
    # Small HA helpers
    # ------------------------------------------------------------------

    def _state(self, entity_id: str | None):
        return self._state_reader(entity_id) if entity_id else None

    def _float_state(self, entity_id: str | None) -> float | None:
        st = self._state(entity_id)
        if st is None or st.state in UNAVAILABLE:
            return None
        try:
            value = float(st.state)
            return value if math.isfinite(value) else None
        except ValueError, TypeError:
            return None

    def _float_attr(self, entity_id: str | None, attr: str) -> float | None:
        st = self._state(entity_id)
        # An unavailable entity retains its last attributes; they are stale, not data.
        if st is None or st.state in UNAVAILABLE:
            return None
        try:
            v = st.attributes.get(attr)
            value = float(v) if v is not None else None
            return value if value is not None and math.isfinite(value) else None
        except ValueError, TypeError:
            return None

    def _is_on(self, entity_id: str | None) -> bool | None:
        """True for binary 'on', or for a numeric sensor reading above zero (e.g. a relay demand %)."""
        st = self._state(entity_id)
        if st is None or st.state in UNAVAILABLE:
            return None
        if st.state in ("on", "off"):
            return st.state == "on"
        try:
            return float(st.state) > 0.0
        except TypeError, ValueError:
            return None

    def _temperature_state(self, entity_id: str | None) -> float | None:
        value, state = self._float_state(entity_id), self._state(entity_id)
        unit = state.attributes.get("unit_of_measurement", "°C") if state else "°C"
        return self._celsius(value, unit)

    def _temperature_attr(self, entity_id: str | None, attr: str) -> float | None:
        value, state = self._float_attr(entity_id, attr), self._state(entity_id)
        unit = (
            state.attributes.get("temperature_unit", self.hass.config.units.temperature_unit)
            if state
            else "°C"
        )
        return self._celsius(value, unit)

    @staticmethod
    def _celsius(value: float | None, unit: str) -> float | None:
        if value is None:
            return None
        try:
            converted = TemperatureConverter.convert(value, unit, "°C")
            return converted if math.isfinite(converted) else None
        except ValueError, TypeError, HomeAssistantError:
            return None

    def _hub(self) -> OTHubData | None:
        info = self.hass.data.get(DOMAIN, {}).get("hub")
        return info["data"] if info else None

    def _hub_config(self) -> dict[str, Any]:
        info = self.hass.data.get(DOMAIN, {}).get("hub")
        return dict(info["config"]) if info else {}

    # ------------------------------------------------------------------
    # Time window and occupancy (carried over from v1)
    # ------------------------------------------------------------------

    def _within_time_window(self, now_local: datetime) -> bool:
        if not self._config.get(CONF_TIME_WINDOW_ENABLED, DEFAULT_TIME_WINDOW_ENABLED):
            return True
        cur = now_local.hour * 60 + now_local.minute
        s = str(self._config.get(CONF_TIME_WINDOW_START, DEFAULT_TIME_WINDOW_START)).split(":")
        e = str(self._config.get(CONF_TIME_WINDOW_END, DEFAULT_TIME_WINDOW_END)).split(":")
        start, end = int(s[0]) * 60 + int(s[1]), int(e[0]) * 60 + int(e[1])
        if start <= end:
            return start <= cur < end
        return cur >= start or cur < end

    def _passive(self) -> str | None:
        """Why the room is stood down (the Evohome controller is away or off), or None."""
        try:
            return self._passive_hint() or None
        except Exception:  # noqa: BLE001 - the controller check must never break the room cycle
            _LOGGER.debug("OT %s: passive check failed", self.room_name, exc_info=True)
            return None

    def _spread_now(self, now, preheating) -> tuple[float | None, str]:
        """This room's lift from heat spreading (None when it has none) and the mode.

        A lift of 0.0 is still a lift: it stands in for a take-off. Nothing while the room
        pre-heats.
        """
        try:
            k, mode = self._spread_hint(now)
            k = None if k is None else float(k)
        except Exception:  # noqa: BLE001 - spreading must never break the room cycle
            _LOGGER.debug("OT %s: heat spreading failed", self.room_name, exc_info=True)
            return None, "off"
        if preheating or k is None or not math.isfinite(k) or k < 0:
            return None, mode
        return round(min(k, SPREAD_MAX_K), 1), mode

    def _override_minutes(self, now: datetime) -> int:
        """How long the next override lasts: never past the end of a hot water run by much."""
        minutes = int(self._config.get(CONF_OVERRIDE_DURATION, DEFAULT_OVERRIDE_DURATION))
        try:
            until = self._gentle_until()
        except Exception:  # noqa: BLE001 - gentle heating must never break the room cycle
            _LOGGER.debug("OT %s: gentle heating hint failed", self.room_name, exc_info=True)
            until = None
        if until is None:
            return minutes
        return max(5, min(minutes, math.ceil((until - now).total_seconds() / 60)))

    def _gentle_now(self) -> tuple[bool, float | None]:
        """Whether gentle heating runs the house, and what it tells this zone."""
        try:
            steering, target = self._gentle_hint()
        except Exception:  # noqa: BLE001 - gentle heating must never break the room cycle
            _LOGGER.debug("OT %s: gentle heating hint failed", self.room_name, exc_info=True)
            return False, None
        usable = isinstance(target, (int, float)) and math.isfinite(target)
        return bool(steering), float(target) if steering and usable else None

    def _away_now(self, now) -> tuple[float, str]:
        """The away setback right now, whatever the room's window; never negative."""
        try:
            k, status = self._away_setback(now)
            k = float(k)
        except Exception:  # noqa: BLE001 - the away tracker must never break the room cycle
            _LOGGER.debug("OT %s: away setback failed", self.room_name, exc_info=True)
            return 0.0, "off"
        if not math.isfinite(k) or k <= 0:
            return 0.0, status
        return round(min(k, AWAY_SETBACK_MAX_K), 1), status

    def _occupancy(self, now_local: datetime) -> tuple[str, float]:
        """Return (status, offset applied to the target)."""
        if not self._occupancy_enabled:
            return "disabled", 0.0
        sensor = self._config.get(CONF_OCCUPANCY_SENSOR)
        st = self._state(sensor)
        if st is None or st.state in UNAVAILABLE:
            return "no_sensor", 0.0
        if st.state != "off":
            return "occupied", 0.0
        elapsed = (dt_util.utcnow() - st.last_changed).total_seconds() / 60.0
        if elapsed < float(self._config.get(CONF_UNOCCUPIED_DURATION, DEFAULT_UNOCCUPIED_DURATION)):
            return "occupied", 0.0
        cur = now_local.hour * 60 + now_local.minute
        weekend = now_local.weekday() >= 5 or (self._is_on(ENTITY_AT_HOME_MODE) is True)
        if MORNING_START <= cur < MORNING_END:
            keys = (
                (CONF_WEEKEND_MORNING_OFFSET, DEFAULT_WEEKEND_MORNING_OFFSET)
                if weekend
                else (CONF_WEEKDAY_MORNING_OFFSET, DEFAULT_WEEKDAY_MORNING_OFFSET)
            )
        elif MORNING_END <= cur < AFTERNOON_END:
            keys = (
                (CONF_WEEKEND_AFTERNOON_OFFSET, DEFAULT_WEEKEND_AFTERNOON_OFFSET)
                if weekend
                else (CONF_WEEKDAY_AFTERNOON_OFFSET, DEFAULT_WEEKDAY_AFTERNOON_OFFSET)
            )
        elif AFTERNOON_END <= cur < EVENING_END:
            keys = (
                (CONF_WEEKEND_EVENING_OFFSET, DEFAULT_WEEKEND_EVENING_OFFSET)
                if weekend
                else (CONF_WEEKDAY_EVENING_OFFSET, DEFAULT_WEEKDAY_EVENING_OFFSET)
            )
        else:
            return "unoccupied", 0.0
        return "unoccupied", float(self._config.get(keys[0], keys[1]))

    # ------------------------------------------------------------------
    # Inputs
    # ------------------------------------------------------------------

    def _schedule(self, now: datetime | None = None, record: bool = True) -> ZoneState:
        """Scheduled target from the evohome cloud entity, else the ramses schedule attribute.

        `now` is the control cycle's clock: the switchpoint grace compares the recorded
        change time against it, so both must come from the same reading. Only the cycle
        itself records what it saw; anyone else asking passes ``record=False``."""
        now = now or dt_util.utcnow()
        primary = self._config.get(CONF_PRIMARY_CLIMATE)
        backup = self._config.get(CONF_BACKUP_CLIMATE)
        current = self._temperature_attr(primary, "temperature")
        st = self._state(backup)
        sched: float | None = None
        nxt_at: datetime | None = None
        nxt_sp: float | None = None
        # An unavailable cloud entity retains its last attributes; stale switchpoints
        # must not outrank a live RF fallback.
        if st is not None and st.state in UNAVAILABLE:
            st = None
        if st is not None:
            status = st.attributes.get("status")
            sp = (status.get("setpoints") if isinstance(status, dict) else None) or {}
            # Each field parsed on its own: a bad next-switchpoint must not erase the current target.
            try:
                sched = float(sp["this_sp_temp"]) if sp.get("this_sp_temp") is not None else None
            except (TypeError, ValueError) as exc:
                _LOGGER.warning(
                    "OT %s: cannot parse this_sp_temp %r: %s",
                    self.room_name,
                    sp.get("this_sp_temp"),
                    exc,
                )
            try:
                nxt_sp = float(sp["next_sp_temp"]) if sp.get("next_sp_temp") is not None else None
            except (TypeError, ValueError) as exc:
                _LOGGER.warning(
                    "OT %s: cannot parse next_sp_temp %r: %s",
                    self.room_name,
                    sp.get("next_sp_temp"),
                    exc,
                )
            try:
                raw_at = sp.get("next_sp_from")
                nxt_at = dt_util.parse_datetime(str(raw_at)) if raw_at else None
                if nxt_at is not None:
                    nxt_at = dt_util.as_utc(nxt_at)
            except Exception as exc:  # noqa: BLE001
                _LOGGER.warning(
                    "OT %s: cannot parse next_sp_from %r: %s",
                    self.room_name,
                    sp.get("next_sp_from"),
                    exc,
                )
                nxt_at = None
            if sched is None and not sp:
                _LOGGER.debug(
                    "OT %s: %s has no status.setpoints (attributes: %s)",
                    self.room_name,
                    backup,
                    list(st.attributes),
                )
        origin = self._schedule_source
        if sched is None:
            sched = self._schedule_from_ramses(primary, record)
            if sched is not None:
                origin = "ramses"
                nxt_at, nxt_sp = self._next_from_ramses(primary, now, record)
        else:
            origin = "evohome"
            # Cloud lag: if the next switchpoint time has passed but evohome still reports the
            # previous period, the zone is already on the new value. Use it.
            if nxt_at is not None and nxt_sp is not None and now >= nxt_at:
                sched = nxt_sp
                origin = "evohome (next switchpoint, cloud lagging)"
                if now - nxt_at > CLOUD_LAG_MAX:
                    # Not lag: the cloud entity is stuck, and more switchpoints may have
                    # passed. The controller's own schedule knows; without it, keep this.
                    radio = self._schedule_from_ramses(primary, record)
                    if radio is not None:
                        sched, origin = radio, "ramses (cloud schedule out of date)"
                        # Its next switchpoint too, or the room would not take up a pre-heat.
                        nxt_at, nxt_sp = self._next_from_ramses(primary, now, record)
        controller = None
        week = self._at_home_week(now, record)
        local = dt_util.as_local(now)
        at_home = setpoint_at(week, local) if week else None
        if at_home is not None:
            controller = self._controllers_own(sched, nxt_at, nxt_sp, local, record)
            sched, origin = at_home, "at home (Saturday's schedule)"
            upcoming = next_switchpoints(week, local, 1)
            nxt_at, nxt_sp = (
                (dt_util.as_utc(upcoming[0][0]), upcoming[0][1]) if upcoming else (None, None)
            )
        if record:
            self._schedule_source = origin
        # Track schedule value changes so the policy can excuse a zone briefly lagging a switchpoint.
        last = self._store.get("last_schedule_setpoint")
        if sched is not None and record:
            if last is not None and abs(float(last) - sched) > 1e-6:
                self._store.set("prev_schedule_setpoint", float(last))
                self._store.set("schedule_changed_at", now.isoformat())
            if last is None or abs(float(last) - sched) > 1e-6:
                self._store.set("last_schedule_setpoint", sched)
        prev_sp = self._store.get("prev_schedule_setpoint")
        changed_raw = self._store.get("schedule_changed_at")
        changed_at = dt_util.parse_datetime(str(changed_raw)) if changed_raw else None
        return ZoneState(
            current_setpoint=current,
            schedule_setpoint=sched,
            next_switchpoint_at=nxt_at,
            next_switchpoint_setpoint=nxt_sp,
            previous_schedule_setpoint=float(prev_sp) if prev_sp is not None else None,
            schedule_changed_at=dt_util.as_utc(changed_at) if changed_at is not None else None,
            controller=controller,
        )

    def _at_home_week(self, now: datetime, record: bool = True) -> list | None:
        """The week with Saturday on the days at-home mode covers; None when it changes nothing."""
        days = self._at_home_hint(now) if self.at_home_enabled else ()
        if not days:
            return None
        return saturday_week(
            self._ramses_schedule(self._config.get(CONF_PRIMARY_CLIMATE), record), days
        )

    def weekly_schedule(self, now: datetime) -> list | None:
        """The weekly schedule this room is heated by, at-home mode included."""
        return self._at_home_week(now) or self._ramses_schedule(
            self._config.get(CONF_PRIMARY_CLIMATE)
        )

    def _controllers_own(self, sched, nxt_at, nxt_sp, local, record) -> ZoneState:
        """Evohome's own schedule as the policy needs it to recognise a zone that is on it."""
        own = self._ramses_schedule(self._config.get(CONF_PRIMARY_CLIMATE), record)
        last = last_switchpoint(own, local)
        return ZoneState(
            current_setpoint=None,
            schedule_setpoint=sched,
            next_switchpoint_at=nxt_at,
            next_switchpoint_setpoint=nxt_sp,
            previous_schedule_setpoint=(
                setpoint_at(own, last[0] - timedelta(seconds=1)) if last else None
            ),
            schedule_changed_at=dt_util.as_utc(last[0]) if last else None,
        )

    def _ramses_schedule(self, entity_id: str | None, record: bool = True) -> list | None:
        """Live ramses schedule if present (and cache it), else the cached copy from the store."""
        st = self._state(entity_id)
        schedule = st.attributes.get("schedule") if st and st.state not in UNAVAILABLE else None
        if isinstance(schedule, list) and schedule:
            if record and self._store.get("ramses_schedule") != schedule:
                self._store.set("ramses_schedule", schedule)
                self._store.set("ramses_schedule_saved_at", dt_util.utcnow().isoformat())
            return schedule
        cached = self._store.get("ramses_schedule")
        saved = dt_util.parse_datetime(str(self._store.get("ramses_schedule_saved_at", "")))
        fresh = saved is not None and timedelta(0) <= dt_util.utcnow() - dt_util.as_utc(
            saved
        ) <= timedelta(hours=48)
        return cached if fresh and isinstance(cached, list) and cached else None

    async def _maybe_fetch_ramses_schedule(self, entity_id: str | None) -> None:
        """Refresh the fallback without blocking control or flooding a failing radio."""
        hub = self._hub()
        if entity_id and hub is not None:
            self._schedule_fetcher.request(
                entity_id,
                hub.schedule_fetch_lock,
                lambda: self._ramses_schedule(entity_id) is not None,
            )

    def _next_from_ramses(self, entity_id, now: datetime, record: bool = True):
        """``(when, setpoint)`` of the controller's next switchpoint, or two Nones."""
        upcoming = next_switchpoints(
            self._ramses_schedule(entity_id, record), dt_util.as_local(now), 1
        )
        return (dt_util.as_utc(upcoming[0][0]), upcoming[0][1]) if upcoming else (None, None)

    def _schedule_from_ramses(self, entity_id: str | None, record: bool = True) -> float | None:
        schedule = self._ramses_schedule(entity_id, record)
        if not schedule:
            return None
        now = dt_util.now()
        dow, hhmm = now.weekday(), now.strftime("%H:%M")
        for day in schedule:
            if day.get("day_of_week") == dow:
                active = None
                for sp in day.get("switchpoints", []):
                    if (
                        str(sp.get("time_of_day", "")) <= hhmm
                        and sp.get("heat_setpoint") is not None
                    ):
                        active = float(sp["heat_setpoint"])
                if active is not None:
                    return active
        for day in schedule:
            if day.get("day_of_week") == (dow - 1) % 7 and day.get("switchpoints"):
                last = day["switchpoints"][-1]
                return (
                    float(last.get("heat_setpoint"))
                    if last.get("heat_setpoint") is not None
                    else None
                )
        return None

    def _sensor_gap(self, d: OTCoordinatorData, now: datetime) -> float | None:
        """Filtered ``air_temp - zone_temp``, kept across restarts; 0 when they are one sensor.

        Learnt only while the room's sensor shows signs of life (``air_evidence_at``): the
        last value of a sensor that has stopped, set against a room still warming or
        cooling, would teach it nonsense. Up to ``AIR_QUIET`` of that is unavoidable, so the
        gap as it stood at the latest sign of life is kept too (``sensor_gap_sure``), and
        that is the one a stand-in reading is corrected by.
        """
        if d.air_temp_source.startswith(f"{self._config.get(CONF_PRIMARY_CLIMATE)}."):
            return 0.0
        previous = self._store.get("sensor_gap")
        at = dt_util.parse_datetime(str(self._store.get("sensor_gap_at") or ""))
        if d.air_temp is None or d.zone_temp is None:
            return None if previous is None else round(float(previous), 2)
        heard = d.air_evidence_at
        if previous is not None and (heard is None or now - heard > AIR_QUIET):
            return round(float(previous), 2)
        elapsed_h = (now - at).total_seconds() / 3600 if at is not None else 0.0
        gap = gap_step(
            None if previous is None else float(previous),
            d.air_temp - d.zone_temp,
            min(elapsed_h, GAP_MAX_STEP_H),
        )
        self._store.set("sensor_gap", gap)
        self._store.set("sensor_gap_at", now.isoformat())
        if heard is not None and heard != self._gap_evidence_at:
            self._gap_evidence_at = heard
            self._store.set("sensor_gap_sure", gap)
        return round(gap, 2)

    def _sure_gap(self) -> float | None:
        """The sensor gap as it stood when the room's sensor was last heard from."""
        gap = self._store.get("sensor_gap")
        if gap is None:
            return None
        return float(self._store.get("sensor_gap_sure", gap))

    def quiet_reading_holds(self, air: float, source: str) -> bool:
        """Whether the thermostat bears out a room sensor that has gone quiet.

        In a steady room a sensor that only reports changes is silent for an hour or more;
        one with a dead battery is silent too, and its last value drifts away from the room.
        The zone's own temperature plus the sensors' usual difference tells them apart.
        """
        zone = self._temperature_attr(self._config.get(CONF_PRIMARY_CLIMATE), "current_temperature")
        gap = self._sure_gap()
        if source != self._air_sensor or zone is None or gap is None:
            return False
        return abs(air - (zone + gap)) <= AIR_QUIET_TOLERANCE_K + 1e-9

    def _air_observation(self, d, geometry, source_read, unheard, now):
        """Describe this cycle's air reading for the pre-heat planner and the record.

        Sets ``air_reported_at``, ``air_changed_at``, ``air_qualified``, ``air_quality``,
        ``air_evidence_at`` and ``air_evidence`` on ``d``. The optional cooling
        forecast also needs fresh evidence from the selected sensor.

        Qualified means a reading from the room's own sensor (or the zone's, where the
        room has no other) that is known to be newer than this start. Not qualified, with
        the reason as the quality:

        - ``fallback``: the room's own sensor gave nothing and another reading stood in;
        - ``unchanged since the start``: the reading was replaced (see ``_unheard_air``);
        - ``not heard since the start``: the value is still the one found at the start,
          or when the sensor came back, which may be a cached one put back by its
          integration. Only a changed value shows a new measurement has arrived.

        ``reported at`` is the source entity's last write. It is no measurement time: the
        radio integration writes all its sensors again every minute, changed or not (seen
        live 24 Nov 2026). ``changed at`` is when the value last changed, which only a
        new measurement does: that is the time a reading is filed under as evidence of
        the temperature. It is change-based sampling: a report that repeats the value is
        not seen. For a zone's temperature, an attribute, it is the cycle that first saw
        the value. The evidence fields are ``_air_evidence``'s.
        """
        # The planner is asked for this room's pre-heat later in this same cycle: it reads
        # the observation from here, not from the previous cycle's finished record.
        self.air_observed = d
        d.air_reported_at = d.air_changed_at = d.air_evidence_at = None
        d.air_qualified, d.air_quality, d.air_evidence = False, "no reading", "none"
        if d.air_temp is None or not source_read:
            # Whatever comes back after a gap has to show it is new, like at a start.
            self._obs_first, self._obs_new = None, False
            return
        attribute = source_read.endswith(".current_temperature")
        entity_id = source_read.removesuffix(".current_temperature")
        state = self._state(entity_id)
        if state is None:
            return
        d.air_reported_at = getattr(state, "last_reported", None) or state.last_updated
        value = str(state.attributes.get("current_temperature")) if attribute else state.state
        if self._obs_seen is None or self._obs_seen[:2] != (source_read, value):
            self._obs_seen = (source_read, value, now)
        d.air_changed_at = self._obs_seen[2] if attribute else state.last_changed
        if self._obs_first is None or self._obs_first[0] != source_read:
            # A different source from the one first seen starts its own count.
            self._obs_first, self._obs_new = (source_read, value), False
        if value != self._obs_first[1]:
            self._obs_new = True
        d.air_evidence_at, d.air_evidence = self._air_evidence(entity_id, d.air_changed_at, now)
        preferred = self._config.get("air_temp_sensor") or (
            geometry.preferred_air_temperature_entity if geometry else None
        )
        primary = f"{self._config.get(CONF_PRIMARY_CLIMATE)}.current_temperature"
        if unheard:
            d.air_quality = "unchanged since the start"
        elif not (source_read == preferred or (not preferred and source_read == primary)):
            d.air_quality = "fallback"
        elif not self._obs_new:
            d.air_quality = "not heard since the start"
        else:
            d.air_qualified, d.air_quality = True, "ok"

    def _air_evidence(self, entity_id, changed, now):
        """``(time, kind)`` of the latest sign the sensor was physically heard from.

        A write to the state machine is not one: an integration may write an unchanged
        cached value at any time. Nor is any other state change on the device: its
        connectivity sensor going off is the opposite of hearing from it. What counts,
        newest first wins:

        - ``value change``: the reading itself changed;
        - ``device measurement change``: another measurement the same device makes
          (``EVIDENCE_CLASSES``: humidity and the like) changed value. A room sensor's
          humidity moves while its temperature holds steady for an hour or two. This
          shows the device is reporting; it is not a new temperature;
        - ``radio last seen``: an entity on the device publishes the time its radio last
          heard the device, as the Evohome integration does for a wall thermostat, whose
          reading is unchanged for two or three hours on a quiet night while it still
          transmits every twenty minutes or so. Only that time is used, never when the
          entity carrying it changed.

        Nothing stamped at or before a restart of Home Assistant counts (those states were
        put back from a cache), nor anything later than now. ``(None, "none")`` when there
        is no such sign: the reading's freshness is then not established.
        """
        if self._evidence_floor is None:
            if not self._evidence_restart:
                self._evidence_floor = datetime.min.replace(tzinfo=timezone.utc)
            elif self.hass.state is CoreState.running:
                self._evidence_floor = now
            else:
                return None, "none"
        best = (None, "none")

        def offer(at, kind):
            nonlocal best
            if at is None or not self._evidence_floor < at <= now:
                return
            if best[0] is None or at > best[0]:
                best = (at, kind)

        if self._obs_new or not self._evidence_restart:
            offer(changed, "value change")
        for at, kind in self._heard_signs(entity_id):
            if kind != "value change":
                offer(at, kind)
        return best

    @staticmethod
    def _is_measurement(entry, state) -> bool:
        """A physical quantity the device itself measures, with a number for a state:
        not a diagnostic (battery, signal), a status or a counter."""
        if entry.domain != "sensor" or entry.entity_category is not None:
            return False
        kind = (
            state.attributes.get("device_class")
            or entry.device_class
            or entry.original_device_class
        )
        try:
            float(state.state)
        except TypeError, ValueError:
            return False
        return kind in EVIDENCE_CLASSES

    def _stand_in_air(self, d: OTCoordinatorData, fallbacks: list[str]) -> bool:
        """Correct the zone's temperature standing in for the room's own sensor.

        The two sensors differ by a steady amount (a valve head by the radiator against a
        sensor on a shelf: up to 0.9 K in this house), and the room is controlled in the
        room sensor's terms. So while the zone's temperature stands in, the stored sensor
        gap, their usual difference, is added to it, and the gap itself is left as it was:
        the room is then held where it was held before its sensor stopped, for as long as
        that takes to notice. Without a stored gap the zone's temperature stands as it is.
        True when the reading was corrected.
        """
        primary = f"{self._config.get(CONF_PRIMARY_CLIMATE)}.current_temperature"
        gap = self._sure_gap()
        if not d.air_standin or d.air_temp is None or d.air_temp_source != primary or gap is None:
            return False
        self._store.set("sensor_gap", gap)
        d.air_temp = round(d.air_temp + gap, 2)
        fallbacks.append(f"stand-in reading corrected by the usual sensor gap ({gap:+.1f} K)")
        return True

    def _unheard_air(self, d: OTCoordinatorData, now: datetime, fallbacks: list[str]) -> bool:
        """Replace a thermostat reading that predates this start and looks stale.

        After a restart the radio integration can bring a wall thermostat's sensor back
        with a cached reading tens of minutes old, and it stays there until the thermostat
        next transmits (about every 19 minutes), while the zone's own temperature is right
        again within a minute. On 22 Nov 2026 the Living room came back as 20.1 when it was
        21.1 and was pushed a full degree for five minutes.

        This is for a room whose air sensor is the zone's own thermostat (their usual gap
        is next to nothing), where the zone temperature is the same measurement. Until the
        sensor's value has changed since the start, a reading more than
        ``AIR_UNHEARD_TOLERANCE_K`` from the zone temperature is replaced by it, and the
        source says so (which also freezes the overdrive, as for any fallback reading).
        A changed report time is not enough: the integration writes the cached value more
        than once while it starts. A separate room sensor is left alone; it reports within
        minutes and its gap to the zone moves too much to judge it by. True when the
        reading was replaced.
        """
        if self._air_heard or d.air_temp is None or d.air_temp_source.startswith("climate."):
            return False
        state = self._state(d.air_temp_source)
        if state is None:
            return False
        if self._air_first is None:
            self._air_first = (d.air_temp_source, state.state, now)
        source, first_value, first_seen = self._air_first
        if source != d.air_temp_source or state.state != first_value:
            self._air_heard = True  # a new reading, or a different sensor altogether
            return False
        if now - first_seen >= AIR_UNHEARD_MAX:
            self._air_heard = True
            return False
        gap = self._store.get("sensor_gap")
        if gap is None or abs(float(gap)) > AIR_UNHEARD_SAME_K or d.zone_temp is None:
            return False
        estimate = round(d.zone_temp + float(gap), 1)
        if abs(d.air_temp - estimate) <= AIR_UNHEARD_TOLERANCE_K + 1e-9:
            return False
        fallbacks.append(
            f"room sensor unchanged since the start (reads {d.air_temp:.1f}); "
            f"using {estimate:.1f} from the thermostat"
        )
        d.air_temp = estimate
        d.air_temp_source = f"{source} (unchanged since the start)"
        return True

    def _heard_signs(self, entity_id):
        """``(time, kind)`` for each sign that the device behind ``entity_id`` was heard.

        The sensor's own value changing, another measurement the same device makes
        changing (``EVIDENCE_CLASSES``), and any ``last_seen`` time an entity on the device
        publishes. Unavailable entities give nothing. See ``_air_evidence`` for why a mere
        write to the state machine is not one.
        """
        registry = er.async_get(self.hass)
        entry = registry.async_get(entity_id)
        siblings = []
        if entry is not None and entry.device_id is not None:
            siblings = [
                sibling
                for sibling in er.async_entries_for_device(registry, entry.device_id)
                if sibling.entity_id != entity_id and sibling.domain in ("sensor", "binary_sensor")
            ]
        for eid, sibling in [(entity_id, None), *((s.entity_id, s) for s in siblings)]:
            state = self._state(eid)
            if state is None or state.state in ("unavailable", "unknown"):
                continue
            if sibling is None:
                yield state.last_changed, "value change"
            elif self._is_measurement(sibling, state):
                yield state.last_changed, "device measurement change"
            seen = state.attributes.get("last_seen")
            if isinstance(seen, str):
                seen = dt_util.parse_datetime(seen)
            if isinstance(seen, datetime) and seen.tzinfo is not None:
                yield dt_util.as_utc(seen), "radio last seen"

    def _heard_at(self, entity_id, now):
        """When the room's own sensor was last heard from, as far as its states show.

        The newest of ``_heard_signs`` that is not in the future. After a restart of Home
        Assistant every state is at least as new as the restart (integrations put their
        cached values back then), so a sensor that died before it counts as heard at the
        restart: the limit then runs from there, which is late but never wrong.
        """
        times = [at for at, _ in self._heard_signs(entity_id) if at is not None and at <= now]
        return max(times) if times else None

    def _air_temperature(
        self, geometry: RoomGeometry | None, fallbacks: list[str], now: datetime | None = None
    ) -> tuple[float | None, str]:
        """The room's air temperature and where it came from.

        The room's own sensor when it has a reading that is not stale; else the zone's
        temperature, else the backup climate entity's. Stale is the sensor watch's rule: a
        reading whose device has given no sign of life (``_heard_at``) for longer than the
        limit is a number left behind by a sensor that stopped, not a measurement.
        """
        preferred = self._config.get("air_temp_sensor") or (
            geometry.preferred_air_temperature_entity if geometry else None
        )
        now = now or dt_util.utcnow()
        self._air_sensor, self._air_standin_reason, self._air_heard_at = preferred or "", "", None
        val = self._temperature_state(preferred)
        if preferred and val is None:
            self._air_standin_reason = "unavailable"
        elif preferred:
            self._air_heard_at = self._heard_at(preferred, now)
            limit = self._stale_limit()
            if limit and self._air_heard_at is not None and now - self._air_heard_at > limit:
                minutes = round((now - self._air_heard_at).total_seconds() / 60)
                self._air_standin_reason = f"not heard from for {minutes} min"
                val = None
        if val is not None:
            return val, preferred or ""
        if preferred:
            fallbacks.append(f"preferred air sensor {preferred} {self._air_standin_reason}")
        primary = self._config.get(CONF_PRIMARY_CLIMATE)
        val = self._temperature_attr(primary, "current_temperature")
        if val is not None:
            return val, f"{primary}.current_temperature"
        backup = self._config.get(CONF_BACKUP_CLIMATE)
        val = self._temperature_attr(backup, "current_temperature")
        if val is not None:
            fallbacks.append("air temperature from backup climate entity")
            return val, f"{backup}.current_temperature"
        return None, ""

    def _environment(
        self, geometry: RoomGeometry | None, fallbacks: list[str]
    ) -> tuple[Environment | None, dict[str, Any]]:
        hub = self._hub_config()
        weather = hub.get(CONF_WEATHER_ENTITY) or self._config.get(CONF_WEATHER_ENTITY)
        # Outdoor temperature
        t_out = self._temperature_state(hub.get(CONF_OUTDOOR_TEMP_SENSOR))
        src = str(hub.get(CONF_OUTDOOR_TEMP_SENSOR) or "")
        if t_out is None:
            t_out = self._temperature_attr(weather, "temperature")
            src = f"{weather}.temperature"
            if t_out is not None and hub.get(CONF_OUTDOOR_TEMP_SENSOR):
                fallbacks.append("outdoor temperature from weather entity")
        hub_data = self._hub()
        if t_out is not None and hub_data is not None and hub_data.store is not None:
            hub_data.store.set("outdoor_cache", t_out)
            hub_data.store.set("outdoor_cache_at", dt_util.utcnow().isoformat())
        if t_out is None and hub_data is not None and hub_data.store is not None:
            cached, at = hub_data.store.get("outdoor_cache"), hub_data.store.get("outdoor_cache_at")
            parsed = dt_util.parse_datetime(str(at)) if at else None
            if cached is not None and parsed is not None:
                age = dt_util.utcnow() - dt_util.as_utc(parsed)
                if age < timedelta(hours=OUTDOOR_CACHE_MAX_AGE_H):
                    t_out = float(cached)
                    src = f"cache ({int(age.total_seconds() // 60)} min old)"
                    fallbacks.append(
                        f"outdoor temperature from cache, {int(age.total_seconds() // 60)} min old"
                    )
        if t_out is None:
            return None, {"outdoor_source": "none"}
        # Wind: use the weather entity's declared unit
        wind = self._float_attr(weather, "wind_speed")
        unit = (
            self._state(weather).attributes.get("wind_speed_unit") if self._state(weather) else None
        ) or "km/h"
        if wind is None:
            wind_ms = 0.0
            fallbacks.append("wind unavailable, 0 m/s")
        elif unit in ("km/h", "km/hr"):
            wind_ms = wind / 3.6
        elif unit == "mph":
            wind_ms = wind * 0.44704
        elif unit == "kn":
            wind_ms = wind * 0.514444
        else:
            wind_ms = wind
        # Irradiance / cloud
        ghi = self._float_state(hub.get(CONF_IRRADIANCE_SENSOR))
        irradiance_state = self._state(hub.get(CONF_IRRADIANCE_SENSOR))
        irradiance_unit = (
            irradiance_state.attributes.get("unit_of_measurement", "W/m²")
            if irradiance_state
            else "W/m²"
        )
        if ghi is not None:
            if irradiance_unit in ("kW/m²", "kW/m2"):
                ghi *= 1000
            elif irradiance_unit not in ("W/m²", "W/m2"):
                fallbacks.append(
                    f"unsupported irradiance unit {irradiance_unit}; solar correction withheld"
                )
                ghi = None
        cloud = self._float_attr(weather, "cloud_coverage")
        cloud_fraction = None if cloud is None else max(0.0, min(1.0, cloud / 100.0))
        if ghi is None and hub.get(CONF_IRRADIANCE_SENSOR):
            fallbacks.append("irradiance sensor unavailable; solar correction withheld")
        if ghi is None and cloud_fraction is None:
            fallbacks.append("cloud cover unavailable, assuming 50%")
        # Sun
        elev = self._float_attr("sun.sun", "elevation")
        az = self._float_attr("sun.sun", "azimuth")
        if ghi is not None and (elev is None or az is None):
            fallbacks.append("sun position unavailable; solar correction withheld")
            ghi = None
        # Adjacent rooms: other coordinators' air temperatures
        adjacent: dict[str, float] = {}
        rooms = self.hass.data.get(DOMAIN, {}).get("rooms", {})
        if geometry:
            for s in geometry.surfaces:
                neighbours = s.adjacent_fractions or ({s.adjacent: 1.0} if s.adjacent else {})
                for room_id in neighbours:
                    neighbour = rooms.get(room_id)
                    # Read the sensor now: coordinator snapshots can retain stale data
                    # after an update failure and depend on room polling order.
                    if neighbour is not None:
                        value, _ = neighbour._air_temperature(neighbour.geometry, [])
                        if value is not None:
                            adjacent[room_id] = value
        env = Environment(
            t_out=t_out,
            wind_ms=wind_ms,
            ghi_wm2=ghi,
            cloud_fraction=cloud_fraction,
            sun_elevation_deg=elev if elev is not None else -10.0,
            sun_azimuth_deg=az if az is not None else 180.0,
            day_of_year=dt_util.now().timetuple().tm_yday,
            t_ground=float(hub.get(CONF_GROUND_TEMP, DEFAULT_GROUND_TEMP)),
            adjacent_temps=adjacent,
        )
        return env, {"outdoor_source": src, "wind_ms": wind_ms, "ghi": ghi, "cloud": cloud_fraction}

    def _flow_temperature(self) -> float | None:
        hub_data, hub = self._hub(), self._hub_config()
        value = self._temperature_state(hub.get(CONF_FLOW_TEMP_ENTITY))
        dhw = self._is_on(hub.get(CONF_DHW_ACTIVE_ENTITY))
        manual = float(hub.get(CONF_MANUAL_FLOW_TEMP, DEFAULT_MANUAL_FLOW_TEMP))
        if hub_data is None:
            # DHW state unknown counts as possibly-active: the reading may be DHW-elevated.
            return value if (value is not None and dhw is False) else manual
        return hub_data.sample_flow_temp(value, dhw, manual)

    def _model_params(self, geometry: RoomGeometry | None) -> ModelParams:
        asym_on = bool(
            self._config.get(
                CONF_ASYMMETRY_ENABLED, geometry.asymmetry_enabled if geometry else False
            )
        )
        return ModelParams(
            trust_k=self._tunables[CONF_TRUST_K],
            cap_up=self._tunables[CONF_CAP_UP],
            cap_down=self._tunables[CONF_CAP_DOWN],
            step=THERMOSTAT_STEP,
            asymmetry_a=0.5 if asym_on else 0.0,
        )

    def _zone_setpoint_bounds(self) -> tuple[float, float]:
        """Validate explicit policy bounds; legacy min/max keys remain ignored."""
        try:
            low = float(self._config.get(CONF_ZONE_SETPOINT_MIN, DEFAULT_ZONE_SETPOINT_MIN))
            high = float(self._config.get(CONF_ZONE_SETPOINT_MAX, DEFAULT_ZONE_SETPOINT_MAX))
        except (TypeError, ValueError) as exc:
            raise ValueError("invalid zone setpoint bounds") from exc
        if not (
            math.isfinite(low)
            and math.isfinite(high)
            and ZONE_SETPOINT_MIN <= low < high <= ZONE_SETPOINT_MAX
        ):
            raise ValueError(
                f"zone setpoint bounds must satisfy {ZONE_SETPOINT_MIN} <= min < max <= "
                f"{ZONE_SETPOINT_MAX}"
            )
        return low, high

    def _write_step(self) -> float:
        """Smallest change in the zone target worth sending (warm-up settings)."""
        try:
            value = float((self._overdrive_settings() or {}).get("room_write_step"))
        except Exception:  # noqa: BLE001 - settings must never break the room cycle
            return THERMOSTAT_STEP
        return value if math.isfinite(value) and value > THERMOSTAT_STEP else THERMOSTAT_STEP

    def _policy_params(self) -> PolicyParams:
        zone_min, zone_max = self._zone_setpoint_bounds()
        return PolicyParams(
            step=THERMOSTAT_STEP,
            write_step=self._write_step(),
            override_minutes=int(
                self._config.get(CONF_OVERRIDE_DURATION, DEFAULT_OVERRIDE_DURATION)
            ),
            manual_hold_minutes=int(self._config.get(CONF_MANUAL_HOLD, DEFAULT_MANUAL_HOLD)),
            window_open_delay_minutes=int(
                self._config.get(CONF_WINDOW_OPEN_DELAY, DEFAULT_WINDOW_OPEN_DELAY)
            ),
            window_close_delay_minutes=int(
                self._config.get(CONF_WINDOW_DELAY, DEFAULT_WINDOW_DELAY)
            ),
            preheat_release_minutes=int(
                self._config.get(CONF_PREHEAT_RELEASE, DEFAULT_PREHEAT_RELEASE)
            ),
            window_setpoint=float(self._config.get(CONF_WINDOW_SETPOINT, DEFAULT_WINDOW_SETPOINT)),
            zone_setpoint_min=zone_min,
            zone_setpoint_max=zone_max,
        )

    def _memory(self) -> OverrideMemory:
        def dt(key: str) -> datetime | None:
            raw = self._store.get(key)
            if not raw:
                return None
            parsed = dt_util.parse_datetime(str(raw))
            return dt_util.as_utc(parsed) if parsed else None

        sp = self._store.get("last_written_setpoint")
        msp = self._store.get("manual_setpoint")
        recent = []
        for item in self._store.get("recent_writes") or []:
            try:
                at = dt_util.parse_datetime(str(item[1]))
                if at is not None:
                    recent.append((float(item[0]), dt_util.as_utc(at)))
            except TypeError, ValueError, IndexError:
                continue
        return OverrideMemory(
            last_written_setpoint=float(sp) if sp is not None else None,
            last_written_at=dt("last_written_at"),
            manual_detected_at=dt("manual_detected_at"),
            manual_release_at=dt("manual_release_at"),
            manual_setpoint=float(msp) if msp is not None else None,
            window_open_since=dt("window_open_since"),
            window_closed_at=dt("window_closed_at"),
            window_override_engaged=bool(self._store.get("window_override_engaged")),
            recent_writes=tuple(recent),
        )

    def _save_memory(self, m: OverrideMemory) -> None:
        self._store.set("last_written_setpoint", m.last_written_setpoint)
        self._store.set(
            "last_written_at", m.last_written_at.isoformat() if m.last_written_at else None
        )
        self._store.set(
            "manual_detected_at", m.manual_detected_at.isoformat() if m.manual_detected_at else None
        )
        self._store.set(
            "manual_release_at", m.manual_release_at.isoformat() if m.manual_release_at else None
        )
        self._store.set("manual_setpoint", m.manual_setpoint)
        self._store.set(
            "window_open_since", m.window_open_since.isoformat() if m.window_open_since else None
        )
        self._store.set(
            "window_closed_at", m.window_closed_at.isoformat() if m.window_closed_at else None
        )
        self._store.set("window_override_engaged", m.window_override_engaged)
        self._store.set("recent_writes", [[v, at.isoformat()] for v, at in m.recent_writes])

    def _any_on(self, entity_ids: list[str]) -> bool:
        return any(self._is_on(e) is True for e in entity_ids)

    def _schedule_retry(self, delay_s: float = 60.0) -> None:
        """Inputs were missing (typically right after a restart): try again soon, once."""
        if self._retry_cancel is not None:
            return

        @callback
        def _fire(_now) -> None:  # @callback: run in the event loop, not the executor
            self._retry_cancel = None
            self.hass.async_create_task(self.async_request_refresh())

        from homeassistant.helpers.event import async_call_later

        self._retry_cancel = async_call_later(self.hass, delay_s, _fire)

    async def async_shutdown(self) -> None:
        if self._retry_cancel is not None:
            self._retry_cancel()
            self._retry_cancel = None
        ir.async_delete_issue(self.hass, DOMAIN, self._failure_issue)
        await self._schedule_fetcher.stop()
        await super().async_shutdown()

    # ------------------------------------------------------------------
    # Action
    # ------------------------------------------------------------------

    def _realfeel_now(self, d, now) -> None:
        """How much more of the correction this weather asks for (see control.realfeel)."""
        points = self._tunables[CONF_REALFEEL_POINTS]
        try:
            gap, most = self._realfeel_hint(now, d.outdoor_temp)
            share = extra_share(gap, points, most)
        except Exception:  # noqa: BLE001 - the weather extra must never break the room cycle
            _LOGGER.debug("OT %s: RealFeel boost failed", self.room_name, exc_info=True)
            return
        if points > 0:
            d.realfeel_gap_k, d.realfeel_share = gap, round(share, 3)

    def _required_air(self, d, geometry, env, target) -> tuple[Correction, float]:
        """The air target for ``target``, and the K in it that come from the RealFeel boost.

        Only a correction upwards is boosted: with warm surfaces or sun on the glass there is
        no cold to make up for.
        """
        params = self._model_params(geometry)
        plain = required_air_temperature(geometry.surfaces, env, target, params)
        if d.realfeel_share <= 0 or plain.offset_physical <= 0:
            return plain, 0.0
        params = replace(
            params, trust_k=max(params.trust_k, min(1.0, params.trust_k + d.realfeel_share))
        )
        more = required_air_temperature(geometry.surfaces, env, target, params)
        return more, more.offset_final - plain.offset_final

    def _preheat_target(self, d, zone, geometry, env, fallbacks, away_k=0.0):
        """Air target for the upward switchpoint ahead, same model as the target in force."""
        if (
            geometry is None
            or env is None
            or not geometry.surfaces
            or zone.schedule_setpoint is None
            or zone.next_switchpoint_setpoint is None
            or zone.next_switchpoint_at is None
            or zone.next_switchpoint_setpoint <= zone.schedule_setpoint
        ):
            return None
        try:
            target = zone.next_switchpoint_setpoint + d.occupancy_offset - away_k
            air = self._required_air(d, geometry, env, target)[0].air_setpoint
        except ValueError as exc:
            fallbacks.append(f"pre-heat model: {exc}")
            return None
        return air if air is not None and math.isfinite(air) else None

    def _preheat_push(self) -> float:
        try:
            k = float(self._preheat_push_hint() or 0.0)
        except Exception:  # noqa: BLE001 - the boiler side must never break the room cycle
            _LOGGER.debug("OT %s: pre-heat push hint failed", self.room_name, exc_info=True)
            return 0.0
        return k if math.isfinite(k) and k > 0 else 0.0

    @staticmethod
    def _restored_overdrive(store) -> OverdriveState:
        """The overdrive in force when the room last ran, if that was recent.

        A restart then carries on from the same push instead of starting from nothing.
        """
        raw = store.get("overdrive")
        try:
            seen = dt_util.parse_datetime(str(raw["seen_at"]))
            if seen is None or dt_util.utcnow() - dt_util.as_utc(seen) > OVERDRIVE_RESTORE_MAX_AGE:
                return OverdriveState()
            changed = raw.get("changed_at")
            changed = dt_util.parse_datetime(str(changed)) if changed else None
            value = float(raw["value"])
        except Exception:  # noqa: BLE001 - absent or malformed: start from nothing
            return OverdriveState()
        if not math.isfinite(value) or abs(value) > OVERDRIVE_RESTORE_MAX_K:
            return OverdriveState()
        try:
            hold = float(raw.get("hold") or 0.0)
        except TypeError, ValueError:
            hold = 0.0
        hold = hold if math.isfinite(hold) and 0 <= hold <= HOLD_MAX_K else 0.0
        return OverdriveState(value, dt_util.as_utc(changed) if changed else None, hold)

    def _hold_overdrive(self, d, now, preferred) -> bool:
        """True while this cycle's readings are not fit to move the overdrive.

        Just after a start the room sensor is often not back yet, so the air reading comes
        from the thermostat's own sensor (in a radiator valve head that reads warm while
        heating) and would cut the push. The same holds for a short drop-out of the room
        sensor later. The overdrive is frozen, not reset, until real readings return.
        """
        fallback = bool(preferred) and d.air_temp_source != preferred
        if not fallback:
            self._air_fallback_since = None
        elif self._air_fallback_since is None:
            self._air_fallback_since = now
        starting = not self._restore_complete or self._startup_reconciliation_pending
        brief = fallback and now - self._air_fallback_since < AIR_FALLBACK_HOLD
        return starting or brief

    def _forecasting(self) -> bool:
        return self.predictive_maintenance_enabled or self.predictive_braking_enabled

    def _maintenance_now(self, d, now, limit, period_s) -> float:
        # A room with no occupancy sensor to ask goes by the house, like one with it off.
        by_house = d.occupancy_status == "disabled" or not self._config.get(CONF_OCCUPANCY_SENSOR)
        occupied = (
            d.occupancy_status == "occupied" and d.away_status in ("home", "visitor", "off")
        ) or (by_house and d.away_status in ("home", "visitor"))
        if (
            not occupied
            or d.away_setback_k
            or not d.air_qualified
            or d.air_standin
            or not d.air_temp_source
            or not d.air_evidence_at
            or not timedelta() <= now - d.air_evidence_at <= MAX_GAP
            or (d.next_switchpoint_at and d.next_switchpoint_at <= now + LOOKAHEAD)
        ):
            self._cooling.clear()
            return 0.0
        args = (now, d.air_temp_source, d.air_setpoint, d.air_temp)
        if self.predictive_maintenance_enabled:
            push = self._cooling.push(*args, limit, period_s)
        else:
            self._cooling.observe(*args)
            push = 0.0
        if self.predictive_braking_enabled:
            d.brake_cap_k = self._cooling.brake_cap(now, limit)
        return push

    def _cycle_shadow(self, d, inputs, zone_push):
        """Evaluate the alternative after deciding, with no access to the write path."""
        now = inputs.now
        try:
            forecast = self._cooling.cycle_forecast(now, self._cycle_hint(now))
            if not forecast:
                return
            d.cycle_shadow = {
                "mode": "shadow",
                **forecast,
                "comfort_goal_c": d.target_ot,
                "operative_c": d.operative_temp,
                "push_k": 0.0,
                "would_write": None,
            }
            if not forecast["early"] or self._cycle_limit <= zone_push or self._cycle_limit <= 0:
                return
            if (
                self._last_cycle_proposal
                and (now - self._last_cycle_proposal).total_seconds() < self._cycle_period
            ):
                return
            target = to_zone(d.air_setpoint, d.sensor_offset_k)
            if target is None:
                return
            alternative = decide(
                replace(
                    inputs,
                    shadow_mode=False,
                    computed_setpoint=round(target + self._cycle_limit, 2),
                )
            )
            d.cycle_shadow["push_k"] = self._cycle_limit
            if alternative.action is not Action.WRITE or alternative.state is not State.ACTIVE:
                return
            if alternative.setpoint is None or (
                d.would_write is not None and alternative.setpoint <= d.would_write
            ):
                return
            self._last_cycle_proposal = now
            d.cycle_shadow["would_write"] = alternative.setpoint
            self._journal(
                "cycle_maintenance",
                {**d.cycle_shadow, "outcome": "shadow", "actual_target": d.would_write},
            )
        except Exception:
            _LOGGER.debug("Cycle forecast unavailable", exc_info=True)

    def _overdrive_now(self, d, now, preheating, hold=False) -> float:
        """Advance this room's overdrive (see ``core.overdrive``); returns it in K.

        Nothing outside the room's window, while it pre-heats or without both temperatures.
        ``hold`` freezes it at its present value for this cycle.
        """
        if hold:
            self._cooling.clear()
            return self._overdrive.value
        try:
            cfg = self._overdrive_settings() or {}
            limit = cfg.get("catchup_overdrive_k")
            # A room's own limit, when set, replaces the house-wide one.
            room_limit = self._tunables.get(CONF_OVERDRIVE_LIMIT, 0.0)
            if room_limit and room_limit > 0:
                limit = room_limit
            strength = float(cfg.get("overdrive_strength", 1.0))
            period_s = float(cfg.get("overdrive_period_min", 10)) * 60
        except Exception:  # noqa: BLE001 - settings must never break the room cycle
            _LOGGER.debug("OT %s: overdrive settings failed", self.room_name, exc_info=True)
            limit = None
        if not limit:
            self._cooling.clear()
            self._overdrive = OverdriveState()
            return 0.0
        usable = d.time_window_active and None not in (d.air_temp, d.air_setpoint)
        if not usable or preheating:
            self._cooling.clear()
            # Outside the room's window, without readings, or while the pre-heat push has
            # taken over: no overdrive, but the hold is kept for when the room is back. It
            # describes the room, not the hour, and takes hours to learn.
            self._overdrive = OverdriveState(hold=self._overdrive.hold)
            return 0.0
        state = self._overdrive
        short = d.air_setpoint - d.air_temp
        house_push = overdrive_wanted(short, strength, limit)
        push = house_push
        # A room's own strength acts only while the room is under target: easing off
        # above it is unchanged. The hold is still fed by the house-wide push, so a
        # stronger push does not also fill the hold faster.
        room_strength = self._tunables.get(CONF_OVERDRIVE_STRENGTH, 0.0)
        if room_strength and room_strength > 0 and short > 0:
            push = overdrive_wanted(short, room_strength, limit)
        seconds = (now - state.hold_at).total_seconds() if state.hold_at else None
        hold = hold_step(state.hold, short, house_push, seconds, limit)
        state = replace(state, hold=hold, hold_at=now)
        self._overdrive = overdrive_step(state, with_hold(push, hold, limit, short), now, period_s)
        # A forecast never feeds the learned hold or the restored overdrive.
        if self._forecasting() and self._forecast_fits:
            self._cycle_limit = min(MAX_PUSH_K, limit)
            self._cycle_period = period_s
            d.maintenance_push_k = self._maintenance_now(d, now, limit, period_s)
        else:
            self._cooling.clear()
        return self._overdrive.value

    def _preheat_now(self, now, zone, goal):
        """``(mode, due, planned)``: the planner's say on the switchpoint ahead.

        ``due``: this room should be warming right now. ``planned``: HHO starts this warm-up
        itself, now or later. ``mode`` is ``off`` unless it is due.
        """
        if zone.next_switchpoint_at is None or zone.next_switchpoint_at <= now:
            return "off", False, False
        try:
            mode, plan = self._preheat_hint(now, zone, goal)
        except Exception:  # noqa: BLE001 - the planner must never break the room cycle
            _LOGGER.debug("OT %s: pre-heat hint failed", self.room_name, exc_info=True)
            return "off", False, False
        if goal is None or mode not in ("shadow", "active") or plan is None:
            return "off", False, False
        if abs((plan.switch_at - zone.next_switchpoint_at).total_seconds()) > 600:
            return "off", False, False  # a plan for some other switchpoint
        planned = mode == "active"
        return (mode, True, planned) if plan.started else ("off", False, planned)

    def _end_window_setback(self, decision: Decision, inputs: PolicyInputs) -> Decision:
        """Hand the room back when its next target cannot be sent after a window setback.

        The setback goes out whatever the room sensor says; an ordinary target does not. With
        a quiet sensor the room would stay at the setback until the override ran out.
        """
        held = inputs.memory.last_written_setpoint
        if (
            decision.action is not Action.WRITE
            or decision.state is State.WINDOW_OPEN
            or held is None
            or abs(held - inputs.params.window_setpoint) > THERMOSTAT_STEP / 2
            or self._write_guard(False) is None
            or self._write_guard(True) is not None
        ):
            return decision
        return replace(
            decision,
            action=Action.RELEASE,
            setpoint=None,
            reason=f"{decision.reason}; window closed, room sensor not usable: "
            "back to the schedule",
            memory=replace(
                inputs.memory,
                last_written_setpoint=None,
                last_written_at=None,
                window_open_since=decision.memory.window_open_since,
                window_closed_at=decision.memory.window_closed_at,
                window_override_engaged=decision.memory.window_override_engaged,
            ),
        )

    def _command_target(self, decision: Decision, zone: ZoneState) -> float | None:
        """The thermostat setpoint expected after a command.

        A follow-schedule command can only be compared when the current schedule
        is available.  It is still sent when the policy asks for it; the missing
        comparison target is reported as a readback error, never a confirmation.
        """
        if decision.action is Action.WRITE:
            return float(decision.setpoint) if decision.setpoint is not None else None
        if decision.action is Action.RELEASE:
            return zone.schedule_setpoint
        return None

    @staticmethod
    def _canonical_until(value: Any) -> datetime | str | None:
        """Make an exposed RAMSES expiry comparable without guessing its timezone."""
        parsed = value if isinstance(value, datetime) else None
        if parsed is None and isinstance(value, str):
            parsed = dt_util.parse_datetime(value)
        if parsed is not None and parsed.tzinfo is not None:
            return dt_util.as_utc(parsed)
        if isinstance(value, datetime):
            return value.isoformat()
        return value if isinstance(value, str) else None

    @classmethod
    def _primary_status(cls, state) -> tuple[str | None, datetime | str | None]:
        """Return explicit RAMSES command mode and expiry, never generic climate state."""
        if state is None:
            return None, None
        attrs = state.attributes
        # RAMSES zones expose `mode: {mode, setpoint, until}`.  Some source
        # versions expose the equivalent field under `status`; both are
        # device-reported command state, unlike HA's generic climate state.
        for container in (attrs.get("mode"), attrs.get("status")):
            mode = container.get("mode") if isinstance(container, dict) else None
            if isinstance(mode, str):
                return mode, cls._canonical_until(container.get("until"))
        params = attrs.get("params")
        nested = params.get("mode") if isinstance(params, dict) else None
        mode = nested.get("mode") if isinstance(nested, dict) else None
        if isinstance(mode, str):
            return mode, cls._canonical_until(nested.get("until"))
        return (nested, None) if isinstance(nested, str) else (None, None)

    @classmethod
    def _primary_status_mode(cls, state) -> str | None:
        """Return the explicit RAMSES command mode for compatibility callers."""
        return cls._primary_status(state)[0]

    def _primary_setpoint_observation(
        self,
    ) -> tuple[float | None, datetime | None, str, str | None, datetime | str | None]:
        """Read the current primary setpoint and its source-specific mode evidence."""
        primary = self._config.get(CONF_PRIMARY_CLIMATE)
        st = self._state(primary)
        if st is None or st.state in UNAVAILABLE:
            return None, None, "readback_unavailable", None, None
        reported = getattr(st, "last_reported", None)
        if not isinstance(reported, datetime):
            return None, None, "readback_error", None, None
        try:
            reported = dt_util.as_utc(reported)
            age = dt_util.utcnow() - reported
        except TypeError, ValueError:
            return None, None, "readback_error", None, None
        mode, until = self._primary_status(st)
        if age < timedelta(0) or age > READBACK_MAX_AGE:
            return None, reported, "readback_stale", mode, until
        value = self._temperature_attr(primary, "temperature")
        if value is None:
            return None, reported, "readback_error", mode, until
        return value, reported, "readback_observed", mode, until

    def _read_primary_setpoint(
        self, sent_at: datetime
    ) -> tuple[float | None, datetime | None, str, str | None, datetime | str | None]:
        """Read a fresh primary-thermostat setpoint for command confirmation."""
        value, reported, status, mode, until = self._primary_setpoint_observation()
        if status == "readback_observed" and reported <= sent_at:
            return None, reported, "readback_no_echo", mode, until
        return value, reported, status, mode, until

    def _has_command_evidence(self, value: float, mode: str | None) -> bool:
        """Require a compatible transition after sending, not just a heartbeat."""
        if self._pending_action is Action.RELEASE:
            return (
                self._pre_send_mode is not None
                and mode == "follow_schedule"
                and mode != self._pre_send_mode
            )
        if self._pending_action is Action.WRITE:
            changed_target = (
                self._pre_send_setpoint is not None
                and abs(value - self._pre_send_setpoint) > THERMOSTAT_STEP / 2
            )
            changed_mode = (
                self._pre_send_mode is not None
                and mode == "temporary_override"
                and mode != self._pre_send_mode
            )
            return changed_target or changed_mode
        return False

    @staticmethod
    def _same_command_state(
        left: tuple[float, str | None, datetime | str | None] | None,
        right: tuple[float, str | None, datetime | str | None] | None,
    ) -> bool:
        return bool(
            left is not None
            and right is not None
            and abs(left[0] - right[0]) <= THERMOSTAT_STEP / 2
            and left[1:] == right[1:]
        )

    @staticmethod
    def _override_is_in_force(
        state: tuple[float, str | None, datetime | str | None] | None, now: datetime
    ) -> bool:
        return bool(
            state is not None
            and state[1] == "temporary_override"
            and isinstance(state[2], datetime)
            and state[2] > now
        )

    def _is_command_reversion(
        self,
        value: float,
        mode: str | None,
        until: datetime | str | None,
        now: datetime,
    ) -> bool:
        """Recognise only an exact return to a still-valid command HHO had confirmed."""
        current = (value, mode, until)
        pre_send = (
            (self._pre_send_setpoint, self._pre_send_mode, self._pre_send_until)
            if self._pre_send_setpoint is not None
            else None
        )
        return (
            self._pre_send_owned
            and self._service_echo_state is not None
            and self._override_is_in_force(pre_send, now)
            and not self._same_command_state(self._service_echo_state, pre_send)
            and self._same_command_state(current, pre_send)
        )

    # ------------------------------------------------------------------
    # Journal hooks: optional, defensive, never affect control
    # ------------------------------------------------------------------

    def _journal(
        self,
        kind: str,
        data: dict[str, Any],
        origin: str = "controller",
        routine: bool = False,
    ) -> None:
        journal = self.journal
        if journal is None:
            return
        try:
            room_id = self.journal_room_id or self.room_id
            journal.record(
                kind,
                room_id=room_id,
                scope=room_id,
                origin=origin,
                data=data,
                provenance={
                    "model_version": COMFORT_MODEL_VERSION,
                    "schedule_source": self._schedule_source,
                },
                routine=routine,
            )
        except Exception:  # noqa: BLE001
            _LOGGER.debug("OT %s: journal hook failed", self.room_name, exc_info=True)

    def _journal_changed(self, key: str, value: Any) -> bool:
        """True the first time and whenever the tracked value differs from last record."""
        marker = object()
        if self._journal_last.get(key, marker) == value:
            return False
        self._journal_last[key] = value
        return True

    def _journal_readback(self) -> None:
        if self._sent_at is None:
            return  # nothing has been commanded yet; there is no readback to journal
        state = (
            self._readback_status,
            self._readback_timed_out,
            self._pending_target,
            self._confirmed_target,
        )
        if self._journal_changed("readback", state):
            self._journal(
                "readback",
                {
                    "status": self._readback_status,
                    "timed_out": self._readback_timed_out,
                    "pending_target": self._pending_target,
                    "confirmed_target": self._confirmed_target,
                    "sent_target": self._sent_target,
                    "readback_at": self._readback_at,
                    "outcome": self._readback_status,
                },
                origin="source",
            )

    def _refresh_readback(self, now: datetime) -> None:
        """Advance only a command already accepted by the HA service layer."""
        self._advance_readback(now)
        self._journal_readback()

    def _advance_readback(self, now: datetime) -> None:
        if self._sent_at is None:
            return
        boundary = self._service_completed_at or self._sent_at
        value, reported, status, mode, until = self._read_primary_setpoint(boundary)
        self._readback_at = reported
        if status == "readback_observed":
            if self._is_command_reversion(value, mode, until, now):
                self._command_reverted = True
                self._confirmed_target = None
                self._confirmed_at = None
                self._pending_target = self._sent_target
                self._pending_since = self._sent_at
                pre_send = (
                    self._pre_send_setpoint,
                    self._pre_send_mode,
                    self._pre_send_until,
                )
                self._owned_command_state = pre_send
                self._readback_timed_out = now - self._sent_at >= READBACK_TIMEOUT
                self._readback_status = "readback_reverted"
                self.write_status = "readback_reverted"
                return
            self._command_reverted = False
        if self._pending_target is None:
            # Confirmation remains a fact unless the exact owned pre-send state
            # returns after a different service-local projection (handled above).
            if self._confirmed_target is not None:
                self._readback_status = "confirmed"
                self.write_status = "confirmed"
                return
            self._readback_status = "readback_error"
            return
        self._readback_timed_out = bool(
            self._pending_since is not None and now - self._pending_since >= READBACK_TIMEOUT
        )
        if status == "readback_observed":
            if abs(value - self._pending_target) <= THERMOSTAT_STEP / 2:
                if self._has_command_evidence(value, mode):
                    self._confirmed_target = self._pending_target
                    self._confirmed_at = now
                    self._owned_command_state = (value, mode, until)
                    self._pending_target = None
                    self._pending_since = None
                    self._command_reverted = False
                    self._reversion_retry_used = False
                    self._readback_timed_out = False
                    self._readback_status = "confirmed"
                    self.write_status = "confirmed"
                    return
                status = "matching_readback_unverified"
            else:
                status = "readback_different"
        self._readback_status = status
        self.write_status = status

    def _command_data(self, d: OTCoordinatorData) -> None:
        """Copy runtime-only command provenance into the published snapshot."""
        d.requested_target = self._requested_target
        d.sent_target = self._sent_target
        d.pending_target = self._pending_target
        d.confirmed_target = self._confirmed_target
        d.requested_at = self._requested_at
        d.sent_at = self._sent_at
        d.pending_since = self._pending_since
        d.confirmed_at = self._confirmed_at
        d.readback_at = self._readback_at
        d.readback_status = self._readback_status
        d.readback_timed_out = self._readback_timed_out
        d.readback_hint = self.readback_hint(self._readback_status, self._readback_timed_out)
        d.write_status = self.write_status

    @staticmethod
    def readback_hint(status: str, timed_out: bool) -> str:
        """Explain an unconfirmed readback without asserting delivery or actuation."""
        if status == "confirmed":
            return ""
        hint = READBACK_HINTS.get(status, "")
        if timed_out and status != "readback_reverted":
            timeout_hint = READBACK_HINTS["readback_timed_out"]
            hint = f"{hint} {timeout_hint}" if hint else timeout_hint
        return hint

    async def _perform(self, decision: Decision) -> bool:
        """Carry out the decision's action. Returns False when the service call did not
        complete, so the caller must not record the action as done."""
        if decision.action is Action.NONE:
            return True
        command = {
            "action": decision.action.value,
            "setpoint": decision.setpoint,
            "reason": decision.reason,
            "service": "ramses_cc.set_zone_mode",
        }
        # Handing the zone back and closing it down for an open window are right whatever the
        # room sensor says, so a quiet or missing one does not stop them.
        block = self._write_guard(
            decision.action is Action.RELEASE or decision.state is State.WINDOW_OPEN
        )
        self._block = block
        # A guard that keeps blocking the same command every cycle is journalled once
        # at the standard level; the repeats are routine.
        first_block = self._journal_changed(
            "blocked", None if block is None else (command["action"], command["setpoint"], block)
        )
        routine = block is not None and not first_block
        self._journal("command_requested", {**command, "outcome": "requested"}, routine=routine)
        if block is not None:
            self.write_status = "blocked"
            self._journal(
                "command_result",
                {**command, "outcome": "blocked", "block_reason": block},
                routine=routine,
            )
            return False
        primary = self._config.get(CONF_PRIMARY_CLIMATE)
        if not primary:
            _LOGGER.warning(
                "OT %s: no primary climate entity; cannot %s", self.room_name, decision.action.value
            )
            self._journal("command_result", {**command, "outcome": "no_actuator"})
            return False
        if decision.action is Action.WRITE:
            # Bounds are applied in the policy's _write so memory matches the wire; this
            # is a last-resort refusal for anything non-finite or out of range anyway.
            setpoint = float(decision.setpoint)
            zone_min, zone_max = self._zone_setpoint_bounds()
            if not math.isfinite(setpoint) or not (zone_min <= setpoint <= zone_max):
                _LOGGER.error(
                    "OT %s: refusing to write invalid setpoint %s",
                    self.room_name,
                    decision.setpoint,
                )
                self._journal(
                    "command_result",
                    {**command, "outcome": "refused_out_of_bounds", "bounds": [zone_min, zone_max]},
                )
                return False
            data = {
                "entity_id": primary,
                "mode": "temporary_override",
                "setpoint": setpoint,
                "duration": {"minutes": self._override_minutes(dt_util.utcnow())},
            }
        else:
            data = {"entity_id": primary, "mode": "follow_schedule"}
        try:
            self.write_status = "attempted"
            async with asyncio.timeout(ACTUATOR_CALL_TIMEOUT):
                await self.hass.services.async_call(
                    "ramses_cc", "set_zone_mode", data, blocking=True
                )
            self.write_status = "service_succeeded"
        except TimeoutError:
            self.write_status = "service_timeout"
            _LOGGER.warning(
                "OT %s: ramses_cc.set_zone_mode did not return within %.0f s; treating as failed",
                self.room_name,
                ACTUATOR_CALL_TIMEOUT,
            )
            self._journal("command_result", {**command, "outcome": "service_timeout"})
            return False
        except Exception as exc:  # noqa: BLE001
            self.write_status = "failed"
            _LOGGER.warning("OT %s: ramses_cc.set_zone_mode failed: %s", self.room_name, exc)
            self._journal(
                "command_result",
                {**command, "outcome": "service_failed", "error": type(exc).__name__},
            )
            return False
        self._journal("command_sent", {**command, "outcome": "service_succeeded"})
        self._journal("command_result", {**command, "outcome": "service_succeeded"})
        _LOGGER.info(
            "OT %s: %s %s (%s)",
            self.room_name,
            decision.action.value,
            decision.setpoint,
            decision.reason,
        )
        return True

    # ------------------------------------------------------------------
    # Main cycle
    # ------------------------------------------------------------------

    def mark_restore_complete(self) -> None:
        """Called by setup after entity platforms (and their restored states) are loaded."""
        if not self._restore_complete and self._startup_reconciliation_pending:
            self._startup_reconcile_after = dt_util.utcnow() + STARTUP_SETTLE_TIME
        self._restore_complete = True

    def _startup_ready(self, now: datetime, zone: ZoneState) -> bool:
        """Wait for settled source data before reconciling persisted policy ownership."""
        if not self._startup_reconciliation_pending:
            return True
        deadline = self._startup_reconcile_after
        if deadline is None or now < deadline or zone.schedule_setpoint is None:
            return False
        value, reported, status, _, _ = self._primary_setpoint_observation()
        # A recently restored HA state can contain a partial/cached RAMSES target.
        # Require a primary report after the settling interval, not just fresh age.
        if status != "readback_observed" or reported is None or reported < deadline:
            return False
        if not self._startup_value_agrees(value, zone):
            # A contradicting target may still be a replayed cache entry: hold off until
            # the same value is reported again STARTUP_CONFIRM_SPAN later.
            candidate = self._startup_candidate
            if candidate is None or abs(candidate[0] - value) > THERMOSTAT_STEP / 2:
                self._startup_candidate = (value, reported)
                return False
            if reported - candidate[1] < STARTUP_CONFIRM_SPAN:
                return False
        self._startup_candidate = None
        self._startup_reconciliation_pending = False
        return True

    def _startup_value_agrees(self, value: float, zone: ZoneState) -> bool:
        """True when the reported target matches persisted ownership or the schedule."""
        memory = self._memory()
        known = [memory.last_written_setpoint, memory.manual_setpoint, zone.schedule_setpoint]
        if zone.controller is not None:
            known.append(zone.controller.schedule_setpoint)
        return any(k is not None and abs(value - k) <= THERMOSTAT_STEP / 2 for k in known)

    async def _async_update_data(self) -> OTCoordinatorData:
        try:
            # The lock is released by ``async with`` whichever way the cycle ends,
            # including the cancellation that asyncio.timeout uses to enforce the bound.
            async with self._cycle_lock:
                async with asyncio.timeout(CYCLE_TIMEOUT):
                    data = await self._cycle()
            if self._cycle_failures:
                self._cycle_failures = 0
                ir.async_delete_issue(self.hass, DOMAIN, self._failure_issue)
            return data
        except TimeoutError:
            _LOGGER.error(
                "OT %s: control cycle exceeded %.0f s and was abandoned",
                self.room_name,
                CYCLE_TIMEOUT,
            )
            self._journal("decision", {"outcome": "cycle_timeout", "timeout_s": CYCLE_TIMEOUT})
            if self.data is not None:
                return self._after_failure("cycle timed out")
            self._count_failure("cycle timed out")
            raise UpdateFailed("control cycle timed out") from None
        except Exception as exc:  # noqa: BLE001
            _LOGGER.exception("OT %s: update failed", self.room_name)
            if self.data is not None:
                return self._after_failure(f"update failed ({type(exc).__name__})")
            self._count_failure(f"update failed ({type(exc).__name__})")
            raise UpdateFailed(str(exc)) from exc

    @property
    def _failure_issue(self) -> str:
        return f"room_control_failed_{self.journal_room_id or self.room_id}"

    def _after_failure(self, what: str) -> OTCoordinatorData:
        """The last good data for a failure or two; after that the room is shown as failed.

        A failed room carries no temperatures or targets, so the boiler, heat spreading and
        the warm-up planner leave it out rather than act on figures that stopped moving.
        """
        self._count_failure(what)
        if self._cycle_failures < CYCLE_FAILURES_MAX:
            note = f"{what}; showing last good data"
            if note not in self.data.fallbacks:
                self.data.fallbacks = [*self.data.fallbacks, note]
            return self.data
        self.air_observed = None
        failed = OTCoordinatorData(
            state=STATE_FAILED,
            reason=f"{what} {self._cycle_failures} times in a row; the room is not being "
            "controlled and returns to its Evohome schedule",
            mode=self._mode,
            enabled=self._enabled,
            last_run=self.data.last_run,
            last_write=self.data.last_write,
            last_written_setpoint=self.data.last_written_setpoint,
            time_window_active=False,
        )
        self._command_data(failed)
        return failed

    def _count_failure(self, what: str) -> None:
        """One more failed check in a row; the third is reported."""
        self._cycle_failures += 1
        if self._cycle_failures == CYCLE_FAILURES_MAX:
            self._cooling.clear()
            self._journal("decision", {"state": STATE_FAILED, "reason": what, "outcome": "failed"})
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                self._failure_issue,
                is_fixable=False,
                severity=ir.IssueSeverity.ERROR,
                translation_key="room_control_failed",
                translation_placeholders={"room": self.room_name, "error": what},
            )

    def _unconfirmed(self, now: datetime, zone: ZoneState, minutes: float) -> float | None:
        """A setpoint of ours that may be on the zone without our knowing, or None.

        Two cases. A write whose service call failed or timed out may still have gone out:
        until a later command gets through, that value is ours and what is wanted now is sent
        again. And a command that was sent, but after the readback time the zone still
        reports exactly what it did before it: that one is repeated once.
        """
        span = timedelta(minutes=minutes)
        if self._attempted is not None:
            value, at = self._attempted
            if timedelta(0) <= now - at < span:
                return value
            self._attempted = None
        before, current = self._pre_send_setpoint, zone.current_setpoint
        if (
            self._lost_retry_used
            or self._command_reverted
            or not self._readback_timed_out
            or self._readback_status != "readback_different"
            or None in (self._pending_target, self._sent_at, before, current)
            or now - self._sent_at >= span
            or abs(current - before) > THERMOSTAT_STEP / 2
        ):
            return None
        return before if self._pending_action is Action.RELEASE else self._pending_target

    async def _cycle(self) -> OTCoordinatorData:
        now = dt_util.utcnow()
        now_local = dt_util.as_local(now)
        fallbacks: list[str] = []
        geometry = self._geometry
        hub_data = self._hub()
        d = OTCoordinatorData(mode=self._mode, enabled=self._enabled, last_run=now)
        # A prior service completion remains pending until a *newer* primary
        # thermostat report is seen.  This does not affect policy inputs or
        # persisted write memory.
        self._refresh_readback(now)
        if geometry is not None:
            d.geometry_warnings = list(geometry.warnings)
            d.glazed_area_m2 = round(geometry.glazed_area_m2, 2)
            d.total_area_m2 = round(geometry.total_area_m2, 1)
            d.installed_output_dt50_w = sum(e.output_dt50_w for e in geometry.emitters) or None
        elif self._geometry_error:
            fallbacks.append(f"geometry: {self._geometry_error}")

        # --- target -------------------------------------------------------
        await self._maybe_fetch_ramses_schedule(self._config.get(CONF_PRIMARY_CLIMATE))
        zone = self._schedule(now)
        d.schedule_source = self._schedule_source
        if self._journal_changed("schedule", (zone.schedule_setpoint, self._schedule_source)):
            self._journal(
                "schedule_change",
                {
                    "schedule_setpoint": zone.schedule_setpoint,
                    "previous_schedule_setpoint": zone.previous_schedule_setpoint,
                    "schedule_source": self._schedule_source,
                    "next_switchpoint_at": zone.next_switchpoint_at,
                    "next_switchpoint_setpoint": zone.next_switchpoint_setpoint,
                    "outcome": "observed",
                },
                origin="source",
            )
        fetch = self._schedule_fetcher.snapshot()
        d.schedule_fetch_status = fetch["status"]
        d.schedule_fetch_failure_class = fetch["failure_class"]
        d.schedule_fetch_attempts = fetch["attempts"]
        d.schedule_next_retry_at = fetch["next_retry_at"]
        d.schedule_setpoint, d.zone_setpoint = zone.schedule_setpoint, zone.current_setpoint
        d.next_switchpoint_at, d.next_switchpoint_setpoint = (
            zone.next_switchpoint_at,
            zone.next_switchpoint_setpoint,
        )
        if zone.schedule_setpoint is None:
            fallbacks.append("schedule setpoint unavailable")
            self._schedule_retry()

        d.occupancy_status, d.occupancy_offset = self._occupancy(now_local)
        passive = self._passive()
        # A stood-down room is outside its window as far as everything that learns from or
        # pushes the room is concerned: no overdrive, no warm-up, no catch-up.
        d.time_window_active = self._within_time_window(now_local) and passive is None
        away_k, d.away_status = self._away_now(now)
        # Outside the window the room follows its schedule. A pre-heat that starts before
        # the window opens is still for an empty house, so it does take the setback.
        d.away_setback_k = away_k if d.time_window_active else 0.0

        # --- environment and model -------------------------------------
        env, env_info = self._environment(geometry, fallbacks)
        d.outdoor_source = env_info.get("outdoor_source", "")
        if env is not None:
            d.outdoor_temp, d.wind_ms, d.ghi_wm2, d.cloud_fraction = (
                env.t_out,
                env.wind_ms,
                env.ghi_wm2,
                env.cloud_fraction,
            )
            if hub_data is not None:
                d.running_mean_outdoor = hub_data.sample_outdoor(env.t_out, now_local)
                # Walls see the night sky too, but through their mass: lag the sky-adjusted value.
                sky_k = sky_depression_k(env)
                d.sky_depression_k = round(sky_k, 2)
                lagged = hub_data.sample_outdoor_lagged(env.t_out - sky_k, now)
                env = replace(env, t_out_opaque=lagged)
            self._realfeel_now(d, now)
            if env.t_out_opaque is not None:
                d.outdoor_opaque = round(env.t_out_opaque, 2)
        d.air_temp, d.air_temp_source = self._air_temperature(geometry, fallbacks, now)
        d.zone_temp = self._temperature_attr(
            self._config.get(CONF_PRIMARY_CLIMATE), "current_temperature"
        )
        d.air_sensor, d.air_heard_at = self._air_sensor, self._air_heard_at
        d.air_standin = bool(d.air_sensor) and d.air_temp_source != d.air_sensor
        d.air_standin_reason = self._air_standin_reason if d.air_standin else ""
        source_read = d.air_temp_source
        stood_in = self._stand_in_air(d, fallbacks)
        unheard = self._unheard_air(d, now, fallbacks)
        self._air_observation(d, geometry, source_read, unheard, now)
        if unheard or stood_in:
            # The stored gap stands: a made-up reading must not teach the filter anything.
            d.sensor_gap_k = round(float(self._store.get("sensor_gap")), 2)
        else:
            d.sensor_gap_k = self._sensor_gap(d, now)
        d.sensor_match = self._sensor_match_enabled
        d.sensor_offset_k = zone_offset(d.sensor_gap_k) if d.sensor_match else 0.0

        hub_cfg = self._hub_config()
        if zone.schedule_setpoint is not None:
            target = zone.schedule_setpoint + d.occupancy_offset - d.away_setback_k
            # Existing entries may still store adaptive_enabled=True. Retire the
            # subtraction in the control path, not merely in defaults for new rooms.
            if hub_cfg.get(CONF_ADAPTIVE_ENABLED):
                fallbacks.append(
                    "legacy adaptive setback ignored; scheduled comfort target preserved"
                )
            d.target_ot = round(target, 2)

        correction: Correction | None = None
        if (
            geometry is not None
            and env is not None
            and d.target_ot is not None
            and geometry.surfaces
        ):
            try:
                correction, lift = self._required_air(d, geometry, env, d.target_ot)
                d.realfeel_k = round(lift, 2)
            except ValueError as exc:
                fallbacks.append(f"model: {exc}")
        if correction is not None:
            d.mrt_steady_state = round(correction.mrt_at_setpoint, 2)
            d.offset_physical = round(correction.offset_physical, 3)
            d.offset_trusted = round(correction.offset_trusted, 3)
            d.offset_asymmetry = round(correction.offset_asymmetry, 3)
            d.offset_final = round(correction.offset_final, 3)
            d.air_setpoint = correction.air_setpoint
            if d.air_setpoint is not None and not math.isfinite(d.air_setpoint):
                fallbacks.append("model produced a non-finite setpoint; discarded")
                d.air_setpoint = None
            d.capped = correction.capped
            d.solar_k = round(correction.solar_k, 3)
            d.sum_l = round(correction.sum_l, 4)
            if d.air_temp is not None:
                # Current-condition estimate: MRT must be evaluated at the measured air
                # temperature, not at the hypothetical setpoint air (both remain
                # steady-state approximations, not measurements).
                try:
                    mrt_now = steady_state_mrt(
                        geometry.surfaces, env, d.air_temp, self._model_params(geometry)
                    )
                    d.operative_temp = round(operative_temperature(d.air_temp, mrt_now.mrt), 2)
                except ValueError:
                    pass

        preheat_goal = self._preheat_target(d, zone, geometry, env, fallbacks, away_k)
        d.preheat_setpoint = preheat_goal
        d.flow_temp_used = self._flow_temperature()
        if geometry is not None and d.flow_temp_used is not None and d.air_temp is not None:
            d.radiator_output_w = round(
                radiator_output_w(geometry.emitters, d.flow_temp_used, d.air_temp)
            )

        # --- policy -----------------------------------------------------------
        window_ids = geometry.window_contacts if geometry else []
        preheat_mode, preheat_now, preheat_planned = self._preheat_now(now, zone, preheat_goal)
        d.gentle, d.gentle_setpoint = self._gentle_now() if passive is None else (False, None)
        if passive or d.gentle:
            preheat_mode, preheat_now, preheat_planned = "off", False, False
        preheating = preheat_now and preheat_mode == "active"
        preferred = self._config.get("air_temp_sensor") or (
            geometry.preferred_air_temperature_entity if geometry else None
        )
        d.overdrive_k = self._overdrive_now(
            d,
            now,
            # Gentle heating stands in for every push of ours, and none may learn from it.
            preheating or d.gentle,
            hold=not d.gentle and self._hold_overdrive(d, now, preferred),
        )
        self._store.set(
            "overdrive",
            {
                "value": self._overdrive.value,
                "changed_at": self._overdrive.changed_at.isoformat()
                if self._overdrive.changed_at
                else None,
                "hold": round(self._overdrive.hold, 3),
                "seen_at": now.isoformat(),
            },
        )
        d.overdrive_hold_k = round(self._overdrive.hold, 2)
        d.preheat_push_k = self._preheat_push() if preheating else 0.0
        d.spread_k, d.spread_mode = self._spread_now(
            now, preheating or passive is not None or d.gentle
        )
        computed = to_zone(d.air_setpoint, d.sensor_offset_k)
        window_open = self._any_on(window_ids)
        if window_open:
            self._cooling.clear()
            d.maintenance_push_k = 0.0
            d.brake_cap_k = None
        maintaining = d.maintenance_push_k > 0 and d.maintenance_push_k > d.overdrive_k
        zone_push = d.maintenance_push_k if maintaining else d.overdrive_k
        spreading = d.spread_mode == "active" and d.spread_k is not None and d.spread_k > zone_push
        if spreading:
            zone_push = d.spread_k
        braking = d.brake_cap_k is not None and zone_push > d.brake_cap_k
        if braking:
            zone_push = d.brake_cap_k
        if computed is not None and zone_push:
            computed = round(computed + zone_push, 2)
        preheat_zone = to_zone(preheat_goal, d.sensor_offset_k)
        if preheat_zone is not None and d.preheat_push_k:
            # The pre-heat push: a room behind its plan keeps its valve open.
            preheat_zone = round(preheat_zone + d.preheat_push_k, 2)
        params = self._policy_params()
        lost = self._unconfirmed(now, zone, params.override_minutes)
        inputs = PolicyInputs(
            now=now,
            room_enabled=self._enabled,
            hub_enabled=hub_data.global_enabled if hub_data else True,
            holiday_mode=self._is_on(ENTITY_HOLIDAY_MODE) is True,
            passive_reason=passive,
            gentle_setpoint=d.gentle_setpoint,
            gentle_holds=passive is None and bool(self._gentle_holds()),
            within_time_window=d.time_window_active,
            shadow_mode=self._mode != MODE_ACTIVE,
            computed_setpoint=computed,
            zone=zone,
            memory=self._memory(),
            any_window_open=window_open,
            command_reverted=self._command_reverted,
            retry_reverted_command=(self._command_reverted and not self._reversion_retry_used),
            unconfirmed_setpoint=lost,
            preheat_setpoint=preheat_zone if preheating else None,
            # Pre-heating means the room is below where it is being taken.
            room_wants_heat=preheating
            or (
                d.gentle_setpoint is None
                and d.air_temp is not None
                and d.air_setpoint is not None
                and d.air_temp <= d.air_setpoint + 1e-6
            ),
            short_of_goal_k=round(d.air_setpoint - d.air_temp, 3)
            if preheat_planned and d.air_temp is not None and d.air_setpoint is not None
            else None,
            params=params,
        )
        restored = self._restore_complete and hub_data is not None and hub_data.restore_complete
        if not restored:
            decision = Decision(
                State.NO_DATA,
                Action.NONE,
                None,
                "deferred: awaiting hub/restored state",
                inputs.memory,
            )
        elif not self._startup_ready(now, zone):
            decision = Decision(
                State.NO_DATA,
                Action.NONE,
                None,
                "deferred: awaiting startup thermostat reconciliation",
                inputs.memory,
            )
            self._schedule_retry()
        else:
            decision = self._end_window_setback(decide(inputs), inputs)
        if decision.state not in (State.ACTIVE, State.SHADOW):
            self._cooling.clear()
            d.maintenance_push_k = 0.0
            d.brake_cap_k = None
        d.state, d.reason, d.action = decision.state.value, decision.reason, decision.action.value
        d.would_write = (
            decision.would_write if decision.state is State.SHADOW else decision.setpoint
        )
        if (
            self._cycle_hint
            and self.predictive_maintenance_enabled
            and decision.state in (State.ACTIVE, State.SHADOW)
            and not window_open
            and not d.gentle
        ):
            self._cycle_shadow(d, inputs, zone_push)
        if preheat_now and preheat_mode == "active":
            d.preheating = decision.state is State.PREHEAT
            d.preheat_status = "pre-heating" if d.preheating else "blocked"
        elif preheat_now and preheat_mode == "shadow":
            d.preheat_status = "shadow"
            d.reason += f"; pre-heat (shadow) would command {preheat_goal:.1f}"
        if d.away_setback_k and decision.state in (State.ACTIVE, State.SHADOW, State.PREHEAT):
            d.reason += f"; away -{d.away_setback_k:.1f}"
        if d.realfeel_k >= 0.05 and decision.state in (State.ACTIVE, State.SHADOW):
            d.reason += f"; RealFeel +{d.realfeel_k:.1f}"
        if braking and decision.state in (State.ACTIVE, State.SHADOW):
            d.overdrive_k = zone_push
            d.reason += f"; predictive braking {zone_push:+.1f}"
        elif spreading and decision.state in (State.ACTIVE, State.SHADOW):
            d.spread_applied = decision.state is State.ACTIVE
            d.reason += f"; spreading heat {d.spread_k:+.1f}"
        elif maintaining and decision.state in (State.ACTIVE, State.SHADOW):
            # The rooms card shows the effective push, while the store retains
            # only the ordinary shortfall control for restart.
            d.overdrive_k = d.maintenance_push_k
            d.reason += f"; predictive maintenance {d.maintenance_push_k:+.1f}"
        elif d.overdrive_k and decision.state in (State.ACTIVE, State.SHADOW):
            d.reason += f"; overdrive {d.overdrive_k:+.1f}"
            if d.overdrive_hold_k >= 0.05:
                d.reason += f" (hold {d.overdrive_hold_k:+.1f})"
        elif d.preheat_push_k and decision.state is State.PREHEAT:
            d.reason += f"; pre-heat push +{d.preheat_push_k:.1f}"
        if self._journal_changed("decision", (d.state, d.action, d.reason, d.would_write)):
            self._journal(
                "decision",
                {
                    "state": d.state,
                    "action": d.action,
                    "reason": d.reason,
                    "target": d.would_write,
                    "mode": self._mode,
                    "bounds": list(self._zone_setpoint_bounds()),
                    "schedule_setpoint": zone.schedule_setpoint,
                    "air_setpoint": d.air_setpoint,
                    "sensor_offset_k": d.sensor_offset_k,
                    "overdrive_k": d.overdrive_k,
                    "overdrive_hold_k": d.overdrive_hold_k,
                    "maintenance_push_k": d.maintenance_push_k,
                    "brake_cap_k": d.brake_cap_k,
                    "spread_k": d.spread_k,
                    "spread_mode": d.spread_mode,
                    "preheat_push_k": d.preheat_push_k,
                    "target_ot": d.target_ot,
                    "air_temp": d.air_temp,
                    "outcome": "shadow"
                    if d.state == State.SHADOW.value
                    else "command_requested"
                    if d.action != Action.NONE.value
                    else "no_action",
                },
            )
        d.window_override_active = decision.state is State.WINDOW_OPEN or (
            decision.state is State.SHADOW and inputs.any_window_open
        )
        if self._forecasting() and not self._forecast_fits:
            fallbacks.append(
                "predictive maintenance and braking are paused: they need a room check at "
                "least every 5 minutes"
            )
        d.fallbacks = fallbacks

        memory = decision.memory
        if decision.action is not Action.NONE:
            target = self._command_target(decision, zone)
            self._requested_target = target
            self._requested_at = now
            self.write_status = "requested"
            # Keep the actual send/start time for provenance, but require a
            # report newer than service completion.  RAMSES may project its
            # transmitted packet into HA state while this call is still running;
            # that local projection is transport evidence, not a readback.
            sent_at = dt_util.utcnow()
            pre_value, _, pre_status, pre_mode, pre_until = self._primary_setpoint_observation()
            pre_state = (
                (pre_value, pre_mode, pre_until)
                if pre_status == "readback_observed" and pre_value is not None
                else None
            )
            policy_memory = inputs.memory
            manual_standing = bool(
                policy_memory.manual_detected_at is not None
                and policy_memory.manual_release_at is not None
                and sent_at < policy_memory.manual_release_at
            )
            memory_owned = bool(
                policy_memory.last_written_setpoint is not None
                and policy_memory.last_written_at is not None
                and timedelta(0)
                <= sent_at - policy_memory.last_written_at
                < timedelta(minutes=inputs.params.override_minutes)
                and pre_state is not None
                and abs(pre_state[0] - policy_memory.last_written_setpoint) <= THERMOSTAT_STEP / 2
            )
            pre_owned = bool(
                not manual_standing
                and (memory_owned or inputs.retry_reverted_command)
                and self._same_command_state(pre_state, self._owned_command_state)
                and self._override_is_in_force(pre_state, sent_at)
            )
            if await self._perform(decision):
                service_completed_at = dt_util.utcnow()
                echo_value, _, echo_status, echo_mode, echo_until = (
                    self._primary_setpoint_observation()
                )
                service_echo = (
                    (echo_value, echo_mode, echo_until)
                    if echo_status == "readback_observed" and echo_value is not None
                    else None
                )
                # A successful service call is only a send.  Discard any older
                # acknowledgement, including one for an identical retry, until
                # this command has a thermostat report newer than completion.
                self._sent_target = target
                self._sent_at = sent_at
                self._service_completed_at = service_completed_at
                self._pending_target = target
                self._pending_since = sent_at
                self._pending_action = decision.action
                self._pre_send_setpoint = pre_value if pre_status == "readback_observed" else None
                self._pre_send_mode = pre_mode if pre_status == "readback_observed" else None
                self._pre_send_until = pre_until if pre_status == "readback_observed" else None
                self._pre_send_owned = pre_owned
                self._service_echo_state = service_echo
                self._command_reverted = False
                if inputs.retry_reverted_command and decision.action is Action.WRITE:
                    self._reversion_retry_used = True
                self._lost_retry_used = lost is not None and self._attempted is None
                self._attempted = None
                self._confirmed_target = None
                self._confirmed_at = None
                self._readback_at = None
                self._readback_status = "pending_readback"
                self._readback_timed_out = False
                self.write_status = "pending_readback"
                self._refresh_readback(dt_util.utcnow())
            else:
                # The service never completed, so do not create a pending device
                # acknowledgement.  Preserve any older pending command for a
                # later observation, while this attempted command is explicit.
                uncertain = self.write_status in ("service_timeout", "failed")
                self._readback_status = (
                    self.write_status
                    if self.write_status in ("blocked", "service_timeout")
                    else "service_failed"
                )
                self.write_status = self._readback_status
                memory = replace(
                    inputs.memory,
                    window_open_since=memory.window_open_since,
                    window_closed_at=memory.window_closed_at,
                    window_override_engaged=memory.window_override_engaged,
                )
                why = "service call failed"
                if self._readback_status == "blocked":
                    why = f"not sent: {self._block}"
                elif uncertain and decision.action is Action.WRITE:
                    # The packet may have gone out all the same: the value is ours if it
                    # turns up on the zone, also after a restart.
                    self._attempted = (target, now)
                    memory = replace(
                        memory,
                        recent_writes=(
                            *(w for w in memory.recent_writes if w[0] != target),
                            (target, now),
                        )[-RECENT_WRITES_KEPT:],
                    )
                d.reason = f"{decision.reason} ({why}; will retry)"
        manual = (memory.manual_detected_at, memory.manual_release_at, memory.manual_setpoint)
        if self._journal_changed("manual", manual):
            self._journal(
                "manual_override",
                {
                    "status": "set" if memory.manual_detected_at is not None else "cleared",
                    "detected_at": memory.manual_detected_at,
                    "release_at": memory.manual_release_at,
                    "held_setpoint": memory.manual_setpoint,
                    "zone_setpoint": zone.current_setpoint,
                    "schedule_setpoint": zone.schedule_setpoint,
                    "outcome": "holding" if memory.manual_detected_at is not None else "released",
                },
                origin="user" if memory.manual_detected_at is not None else "controller",
            )
        self._save_memory(memory)
        d.last_written_setpoint = memory.last_written_setpoint
        d.last_write = memory.last_written_at
        self._command_data(d)
        await self._save(None if memory != inputs.memory else now)
        if hub_data is not None:
            await hub_data.async_save(now)
        return d

    async def flush(self) -> None:
        """Write anything still waiting; nothing if no cycle has run."""
        if self._saved_at is not None:
            await self._save()

    async def _save(self, now: datetime | None = None) -> None:
        """Write the room's store; with ``now``, only when the last write is long enough ago.

        Overrides and commands are written at once (``now`` left out). What the room learns
        between them moves every minute and waits (see ``hub.SAVE_EVERY_S``).
        """
        at = now or dt_util.utcnow()
        if (
            now is not None
            and self._saved_at is not None
            and 0 <= (at - self._saved_at).total_seconds() < SAVE_EVERY_S
        ):
            return
        self._saved_at = at
        await self._store.async_save()
