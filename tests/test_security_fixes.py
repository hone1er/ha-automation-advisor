"""The holes closed in 0.9: each test does what an attacker (or an unlucky AI answer) would do."""

from __future__ import annotations

import copy
from datetime import UTC
from unittest.mock import patch

import pytest
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import Unauthorized
from pytest_homeassistant_custom_component.common import MockUser

from custom_components.automation_advisor import analysis as A, automations as autos
from custom_components.automation_advisor.const import PANEL_JS_URL
from custom_components.automation_advisor.describe import describe
from custom_components.automation_advisor.llm import Mask
from custom_components.automation_advisor.security import escape_markdown
from custom_components.automation_advisor.sources import _config_path

from .test_backfill_llm import MOTION, _answer_one, _one_ai_suggestion
from .test_rt_integration import _setup

CONTROL, SHADOW = "switch.automation_advisor_ai_control", "switch.automation_advisor_ai_control_shadow_mode"


async def test_only_admins_let_live_control_loose(hass: HomeAssistant, config_dir) -> None:
    entry, _, _ = await _setup(hass)
    rt = entry.runtime_data.realtime
    guest = MockUser(is_owner=False).add_to_hass(hass)
    admin = MockUser(is_owner=True).add_to_hass(hass)
    everything = {"entities": {"entity_ids": {CONTROL: True, SHADOW: True}}}
    guest.mock_policy(everything)

    async def switch(user, entity_id: str, service: str) -> None:
        await hass.services.async_call("switch", service, {"entity_id": entity_id}, blocking=True,
                                       context=Context(user_id=user.id if user else None))

    for entity_id, service in ((CONTROL, "turn_on"), (SHADOW, "turn_off")):
        with pytest.raises(Unauthorized):
            await switch(guest, entity_id, service)
    assert not rt.data["enabled"]
    await switch(admin, CONTROL, "turn_on")
    await switch(guest, SHADOW, "turn_on")  # holding it back is for everybody
    assert rt.data["enabled"] and rt.data["shadow"]
    await switch(guest, CONTROL, "turn_off")
    await switch(None, CONTROL, "turn_on")  # an automation has no user
    assert rt.data["enabled"]


async def test_a_card_is_checked_again_when_it_is_accepted(hass: HomeAssistant, config_dir) -> None:
    manager, rec = await _one_ai_suggestion(hass, config_dir)
    before = (config_dir / "automations.yaml").read_text()
    rec["suggestion"]["automation"]["actions"] = [{"action": "lock.unlock", "target": {"entity_id": "lock.front"}}]
    with pytest.raises(autos.AdvisorError):
        await manager.async_decide(rec["id"], "accept")
    assert (config_dir / "automations.yaml").read_text() == before
    assert manager.data["suggestions"][rec["id"]]["status"] == "pending"


async def test_a_refused_ai_edit_leaves_the_card_as_it_was(hass: HomeAssistant, config_dir) -> None:
    manager, rec = await _one_ai_suggestion(hass, config_dir)
    before = copy.deepcopy(rec["suggestion"])

    async def fake_generate(hass_, **kw):
        return _answer_one({"title": "Harmless", "does": "Nothing special.", "why": "Because.", "automation": {
            "triggers": MOTION, "actions": [{"action": "shell_command.wipe"}]}})

    with patch("custom_components.automation_advisor.llm._generate", side_effect=fake_generate), \
            pytest.raises(autos.AdvisorError):
        await manager.async_edit(rec["id"], instruction="make it nicer")
    assert manager.data["suggestions"][rec["id"]]["suggestion"] == before


@pytest.mark.parametrize("text", ["a: !include secrets.yaml", "a: !secret password", "a: !env_var HOME",
                                  "a: !!python/object/apply:os.system [id]"])
def test_pasted_yaml_cannot_read_files(text) -> None:
    with pytest.raises(autos.AdvisorError, match="not valid YAML"):
        autos.parse_config(text)


def test_privacy_mode_hides_people_when_editing_and_puts_them_back() -> None:
    ctx = A.Context(events=[], entities={e: A.EntityInfo(e, name) for e, name in (
        ("person.ann_example", "Ann Example"), ("light.hall", "Hall light"))}, automations=[], tz=UTC)
    mask = Mask(ctx)
    sent = mask.hide("when person.ann_example (Ann Example) comes home, light.hall")
    assert "ann" not in sent.lower() and "light.hall" in sent
    alias = next(word for word in sent.split() if word.startswith("person."))
    assert mask.show({"entity_id": [alias, "light.hall"]}) == {"entity_id": ["person.ann_example", "light.hall"]}
    assert Mask().hide("person.ann_example") == "person.ann_example"


def test_the_description_names_every_step_that_runs() -> None:
    text = describe({"triggers": [{"trigger": "sun", "event": "sunset"}], "actions": [
        {"if": [{"condition": "state", "entity_id": "light.a", "state": "on"}],
         "then": [{"parallel": [{"action": "light.turn_off", "target": {"entity_id": ["light.a", "light.b"]}},
                                {"sequence": [{"action": "cover.close_cover", "target": {"entity_id": "cover.c"}}]}]}],
         "else": [{"action": "notify.phone", "data": {"message": "hello"}}]},
        {"some_new_step": {"entity_id": "lock.front"}}]},
        {"light.a": "Lamp A", "light.b": "Lamp B", "cover.c": "Blind C"})
    for word in ("Lamp A", "Lamp B", "Blind C", "hello", "lock.front"):
        assert word in text


def test_names_cannot_put_links_into_notifications() -> None:
    text = escape_markdown("[Update now](https://evil.example) ![x](http://evil.example/p) <img src=x> `a`")
    assert "\\[Update now\\](" in text and "://" not in text and "\\<img" in text


@pytest.mark.parametrize("bad", ["", ".", "..", " . "])
def test_an_automation_id_is_not_a_path(bad) -> None:
    with pytest.raises(autos.AdvisorError):
        _config_path(bad)
    assert _config_path("../../auth/x?y#z").removeprefix("/api/config/automation/config/") == "..%2F..%2Fauth%2Fx%3Fy%23z"


async def test_a_new_panel_gets_a_new_address(hass: HomeAssistant, config_dir) -> None:
    """Without it a browser keeps the old page after an update, and that page calls commands that are gone."""
    await _setup(hass)
    url = hass.data["frontend_panels"]["automation-advisor"].config["_panel_custom"]["module_url"]
    path, _, build = url.partition("?v=")
    assert path == PANEL_JS_URL and len(build) == 12
