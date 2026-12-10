"""Custom field defaults for new issues, from ``[jira.custom_field_defaults]``."""

import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from productivity_agent_tools.config import Settings
from productivity_agent_tools.errors import AgentToolsError, ConfigError
from productivity_agent_tools.http import AtlassianClient
from productivity_agent_tools.jira.client import FieldChanges, JiraClient
from productivity_agent_tools.jira.custom import CustomValue
from productivity_agent_tools.jira.settings import JiraSettings, parse_jira_settings
from productivity_agent_tools.server import Connected, build_server
from tests.conftest import CREATE_FIELDS, FakeJira

API = "/jira/rest/api/2"
TASK_SCREEN = f"{API}/issue/createmeta/ABC/issuetypes/3"
SYSTEM = "com.atlassian.jira.plugin.system.customfieldtypes"

WORKSTREAM: dict[str, Any] = {
    "fieldId": "customfield_400",
    "name": "Workstream",
    "schema": {"type": "option", "custom": f"{SYSTEM}:select"},
    "allowedValues": [{"id": "601", "value": "Platform"}, {"id": "602", "value": "Security"}],
}
COST: dict[str, Any] = {
    "fieldId": "customfield_401",
    "name": "Cost",
    "schema": {"type": "number", "custom": f"{SYSTEM}:float"},
}
TAGS: dict[str, Any] = {
    "fieldId": "customfield_402",
    "name": "Tags",
    "schema": {"type": "array", "items": "string", "custom": f"{SYSTEM}:labels"},
}
REGION: dict[str, Any] = {
    "fieldId": "customfield_403",
    "name": "Region",
    "schema": {"type": "option-with-child", "custom": f"{SYSTEM}:cascadingselect"},
}


def _screen(fake: FakeJira, *extra: dict[str, Any]) -> None:
    fake.overrides[TASK_SCREEN] = httpx.Response(
        200, json={"values": [*CREATE_FIELDS["values"], *extra]}
    )


def _fields_sent(fake: FakeJira) -> dict[str, Any]:
    return json.loads(fake.writes()[-1].content)["fields"]


def _jira(
    make_core: Callable[..., AtlassianClient],
    shared: dict[str, CustomValue],
    projects: dict[str, dict[str, CustomValue]] | None = None,
) -> JiraClient:
    settings = JiraSettings(
        custom_field_defaults=shared, project_custom_field_defaults=projects or {}
    )
    return JiraClient(make_core(dry_run=False), settings)


def test_the_table_holds_shared_values_and_tables_per_project() -> None:
    settings = parse_jira_settings(
        {
            "custom_field_defaults": {
                "Workstream": "Platform",
                "Cost": 3,
                "Tags": ["ops"],
                "ops": {"Workstream": "Security", "Tags": ""},
                "WEB": {"Cost": 1.5},
            }
        }
    )
    assert settings.custom_field_defaults == {
        "Workstream": "Platform",
        "Cost": 3.0,
        "Tags": ["ops"],
    }
    assert settings.field_defaults("ABC") == settings.custom_field_defaults
    assert settings.field_defaults("OPS") == {"Workstream": "Security", "Cost": 3.0}
    assert settings.field_defaults("WEB") == {
        "Workstream": "Platform",
        "Cost": 1.5,
        "Tags": ["ops"],
    }
    assert parse_jira_settings({}).field_defaults("ABC") == {}


@pytest.mark.parametrize(
    ("table", "message"),
    [
        ("Platform", "must be a table of field names"),
        ({"Workstream": True}, "value 'Workstream' must be text, a number or a list"),
        ({"Tags": ["a", 1]}, "value 'Tags' must be text"),
        ({"OPS": {"Team": {"x": 1}}}, r"value 'OPS\.Team' must be text"),
        ({"not a key": {"Team": "A"}}, r"'\[jira\.custom_field_defaults\.not a key\]' must be"),
    ],
)
def test_bad_defaults_are_explained(table: object, message: str) -> None:
    with pytest.raises(ConfigError, match=message):
        parse_jira_settings({"custom_field_defaults": table})


async def test_defaults_fill_the_custom_fields_a_new_issue_was_not_given(
    fake: FakeJira, make_core: Callable[..., AtlassianClient]
) -> None:
    _screen(fake, WORKSTREAM, COST, TAGS)
    defaults: dict[str, CustomValue] = {
        "workstream": "platform",
        "Cost": 3.0,
        "customfield_402": ["ops", "infra"],
        "Not on this screen": "x",
    }
    jira = _jira(make_core, defaults)
    _, _, applied = await jira.create_issue("ABC", "Task", FieldChanges(summary="Plan"))
    assert applied == ["Workstream = platform", "Cost = 3", "Tags = ops, infra"]
    sent = _fields_sent(fake)
    assert sent["customfield_400"] == {"id": "601"}
    assert sent["customfield_401"] == 3.0
    assert sent["customfield_402"] == ["ops", "infra"]
    assert "Not on this screen" not in str(sent)


async def test_a_value_the_caller_gives_wins_over_the_default(
    fake: FakeJira, make_core: Callable[..., AtlassianClient]
) -> None:
    _screen(fake, WORKSTREAM, COST)
    jira = _jira(make_core, {"Workstream": "Platform", "Cost": 3.0})
    given: dict[str, CustomValue] = {"Workstream": "Security", "customfield_401": "none"}
    _, _, applied = await jira.create_issue(
        "ABC", "Task", FieldChanges(summary="Plan", custom_fields=given)
    )
    assert applied == []
    sent = _fields_sent(fake)
    assert (sent["customfield_400"], sent["customfield_401"]) == ({"id": "602"}, None)


async def test_a_project_table_overrides_and_turns_off_defaults(
    fake: FakeJira, make_core: Callable[..., AtlassianClient]
) -> None:
    _screen(fake, WORKSTREAM, COST)
    jira = _jira(
        make_core, {"Workstream": "Platform", "Cost": 3.0}, {"ABC": {"Workstream": "Security"}}
    )
    _, _, applied = await jira.create_issue("ABC", "Task", FieldChanges(summary="Plan"))
    assert applied == ["Workstream = Security", "Cost = 3"]
    jira = _jira(make_core, {"Workstream": "Platform"}, {"ABC": {"Workstream": ""}})
    _, _, applied = await jira.create_issue("ABC", "Task", FieldChanges(summary="Other"))
    assert applied == []
    assert "customfield_400" not in _fields_sent(fake)


async def test_a_default_that_does_not_suit_its_field_stops_the_create(
    fake: FakeJira, make_core: Callable[..., AtlassianClient]
) -> None:
    _screen(fake, WORKSTREAM, REGION)
    jira = _jira(make_core, {"Workstream": "Retired"})
    with pytest.raises(
        AgentToolsError, match=r"default for 'Workstream' in the config's"
    ) as caught:
        await jira.create_issue("ABC", "Task", FieldChanges(summary="Plan"))
    assert "Pass the field in custom_fields to override it" in str(caught.value)
    with pytest.raises(AgentToolsError, match="holds option-with-child"):
        await _jira(make_core, {"Region": "EU"}).create_issue(
            "ABC", "Task", FieldChanges(summary="Plan")
        )
    assert fake.writes() == []


async def test_the_create_fields_show_the_defaults(
    fake: FakeJira, make_core: Callable[..., AtlassianClient]
) -> None:
    _screen(fake, WORKSTREAM, REGION)
    jira = _jira(make_core, {"Workstream": "Platform", "Region": "EU", "Gone": "x"})
    shown = await jira.create_fields("ABC", "Task")
    defaults = {f.name: f.config_default for f in shown.fields if f.config_default is not None}
    assert defaults == {"Workstream": "Platform"}


async def test_the_create_tool_reports_the_defaults_it_used(
    fake: FakeJira,
    make_core: Callable[..., AtlassianClient],
    make_settings: Callable[..., Settings],
) -> None:
    _screen(fake, WORKSTREAM)
    jira = JiraSettings(custom_field_defaults={"Workstream": "Platform"})
    new = {"project": "ABC", "issue_type": "Task", "summary": "Write docs"}

    dry = build_server(
        make_settings(products={"jira": jira}),
        {"jira": Connected(make_core(products={"jira": jira}), "test")},
    )
    planned = await dry.call_tool("jira_create_issue", new)
    content = getattr(planned, "structured_content", {})
    assert content["config_defaults"] == ["Workstream = Platform"]
    assert content["request"]["body"]["fields"]["customfield_400"] == {"id": "601"}

    live = build_server(
        make_settings(dry_run=False, products={"jira": jira}),
        {"jira": Connected(make_core(dry_run=False, products={"jira": jira}), "test")},
    )
    created = getattr(await live.call_tool("jira_create_issue", new), "structured_content", {})
    assert created["message"] == "Created Task ABC-2. From the config: Workstream = Platform."
    assert created["created_id"] == "ABC-2"
    shown = await live.call_tool("jira_get_create_fields", {"project": "ABC", "issue_type": "Task"})
    fields = getattr(shown, "structured_content", {})["fields"]
    assert {"Workstream": "Platform"} == {
        f["name"]: f["config_default"] for f in fields if f.get("config_default") is not None
    }
