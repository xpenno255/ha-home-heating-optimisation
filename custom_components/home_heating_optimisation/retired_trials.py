"""Undo a tuning trial that an earlier release left running.

Trials changed one setting for a while and put it back afterwards. They were removed in
v0.41.0, so nothing is left to end one that was still running at the upgrade: its original
value is restored here, once, before the controllers start. The stored file is otherwise
left as it is, and an earlier release still reads it.
"""

import logging
import math

from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import DOMAIN

LOGGER = logging.getLogger(__name__)
ISSUE = "trial_rollback_failed"
# States in which a trial's value was, or may have been, in use.
RUNNING = ("starting", "running", "rollback_failed")
# What a trial was able to change, with the range it was kept to. Nothing else is written.
ROOM_RANGES = {"trust_k": (0.0, 1.0), "cap_up": (0.0, 3.0), "cap_down": (0.0, 3.0)}
BOILER_RANGES = {
    "design_flow": (30.0, 80.0),
    "design_outdoor": (-15.0, 10.0),
    "return_ceiling": (30.0, 70.0),
}


async def async_restore(hass, entry, heating):
    """Never raises: an unreadable file or a failed restore must not stop the heating."""
    store = Store(hass, 1, f"{DOMAIN}.{entry.entry_id}.trials")
    try:
        data = await store.async_load()
        running = [t for t in (data or {}).get("trials", []) if t.get("state") in RUNNING]
    except Exception:  # noqa: BLE001
        LOGGER.warning("The stored trials could not be read; no setting was restored")
        return
    restored = False
    for trial in running:
        try:
            await _restore(heating.controls, trial)
        except Exception as err:  # noqa: BLE001
            LOGGER.error("The value before a tuning trial could not be restored: %s", err)
            ir.async_create_issue(
                hass,
                DOMAIN,
                f"{ISSUE}_{trial.get('id')}",
                is_fixable=False,
                severity=ir.IssueSeverity.ERROR,
                translation_key=ISSUE,
                translation_placeholders={
                    "scope": str(trial.get("scope")),
                    "parameter": str(trial.get("parameter")),
                    "value": str(trial.get("rollback_value")),
                },
            )
            continue
        LOGGER.warning(
            "Restored %s of %s to %s; the tuning trial that changed it has ended",
            trial["parameter"],
            trial["scope"],
            trial["rollback_value"],
        )
        # As the earlier release marked it, so that it is not restored again next time.
        now = dt_util.utcnow().isoformat()
        trial.update(state="stopped", stop_reason="restart", updated_at=now, ended_at=now)
        trial.setdefault("history", []).append({"state": "stopped", "at": now, "by": "controller"})
        restored = True
    if restored:
        try:
            await store.async_save(data)
        except Exception:  # noqa: BLE001
            LOGGER.warning("The ended trial could not be marked; it is restored again next start")


async def _restore(controls, trial):
    scope, parameter, value = trial["scope"], trial["parameter"], float(trial["rollback_value"])
    coordinator = controls.boiler if scope == "boiler" else controls.rooms.get(scope)
    if coordinator is None:
        raise ValueError(f"{scope} is not controlled")
    low, high = (BOILER_RANGES if scope == "boiler" else ROOM_RANGES)[parameter]
    if not math.isfinite(value) or not low <= value <= high:
        raise ValueError(f"{value} is outside {low} to {high}")
    coordinator.set_tunable(parameter, value)
    await coordinator._store.async_save()
    if not getattr(coordinator._store, "ready", True):
        raise ValueError("the control store is not writable")
