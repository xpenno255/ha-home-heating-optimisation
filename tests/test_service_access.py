"""Who may run which service, and what needs an explicit confirmation."""

import json
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
import voluptuous as vol
import yaml
from homeassistant.core import Context
from homeassistant.exceptions import Unauthorized

from custom_components.home_heating_optimisation.const import DOMAIN
from tests.control.test_runtime import controlled as controlled
from tests.control.test_runtime import start

COMPONENT = Path(__file__).parents[1] / "custom_components" / DOMAIN
CONFIRMED = (
    "import_controls",
    "handover_controls",
    "rollback_controls",
    "migrate_identities",
    "rollback_identity_migration",
)
ADMIN = {
    **{name: {"confirm": True} for name in CONFIRMED},
    "import_history": {"confirm": True},
    "retire_legacy_store": {"confirm": True},
    "set_preheat_lead": {"room_id": "study", "time": "16:00:00", "minutes": 12},
    "reload_house_model": {},
    "get_journal": {"include_private": True},
    "get_recommendations": {"include_private": True},
}
OPEN = ("get_control_report", "get_journal", "get_recommendations", "get_scorecard")


async def call(hass, name, data, user=None):
    context = Context(user_id=user.id) if user else Context()
    returns = name != "reload_house_model"
    return await hass.services.async_call(
        DOMAIN, name, data, blocking=True, return_response=returns, context=context
    )


async def test_only_administrators_change_control_or_history(
    hass, controlled, sources, hass_read_only_user, hass_admin_user
):
    entry, controls, _ = await start(hass, controlled)
    before = dict(entry.options)
    for name, data in ADMIN.items():
        with pytest.raises(Unauthorized):
            await call(hass, name, data, hass_read_only_user)
    assert dict(entry.options) == before
    for name in OPEN:
        assert await call(hass, name, {}, hass_read_only_user) is not None
    # An administrator, and an automation that runs without a user, are both allowed.
    for user in (hass_admin_user, None):
        assert "events" in await call(hass, "get_journal", {"include_private": True}, user)
        assert await call(hass, "set_preheat_lead", ADMIN["set_preheat_lead"], user)


@pytest.mark.parametrize(
    ("name", "target"),
    [
        ("import_controls", "control.migration.import_controls"),
        ("handover_controls", "control.migration.handover"),
        ("rollback_controls", "control.migration.rollback"),
        ("migrate_identities", "control.identity_migration.execute"),
        ("rollback_identity_migration", "control.identity_migration.rollback"),
    ],
)
async def test_giving_up_or_replacing_control_needs_confirmation(
    hass, controlled, sources, name, target
):
    done = AsyncMock(return_value={"done": True})
    with patch(f"custom_components.{DOMAIN}.{target}", done):
        await start(hass, controlled)
        for data in ({}, {"confirm": False}):
            with pytest.raises(vol.Invalid):
                await call(hass, name, data)
        assert not done.called
        assert await call(hass, name, {"confirm": True}) == {"done": True}


async def test_every_service_is_described(hass, controlled, sources):
    await start(hass, controlled)
    registered = set(hass.services.async_services_for_domain(DOMAIN))
    described = yaml.safe_load((COMPONENT / "services.yaml").read_text())
    for name in ("strings.json", "translations/en.json"):
        text = json.loads((COMPONENT / name).read_text())["services"]
        assert registered == set(text) == set(described)
        for service, spec in described.items():
            assert set((spec or {}).get("fields", {})) == set(text[service].get("fields", {}))
