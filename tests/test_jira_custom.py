"""Custom fields (customfield_*): reading them by name, and setting the simple kinds."""

import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import JsonValue

from productivity_agent_tools.config import Settings
from productivity_agent_tools.errors import AgentToolsError
from productivity_agent_tools.http import AtlassianClient
from productivity_agent_tools.jira.client import FieldChanges, JiraClient
from productivity_agent_tools.jira.custom import custom_kind, read_value, screen_custom_field
from productivity_agent_tools.jira.fields import FieldMeta, parse_editmeta
from productivity_agent_tools.server import Connected, build_server
from tests.conftest import CREATE_FIELDS, EDITMETA, ISSUE, FakeJira

API = "/jira/rest/api/2"
TYPES = "customfieldtypes"
GH = "com.pyxis.greenhopper.jira"


def _ok(body: Any) -> httpx.Response:
    return httpx.Response(200, json=body)


def _custom(name: str, kind: str | None, items: str | None = None, **extra: Any) -> dict[str, Any]:
    schema: dict[str, Any] = {"custom": f"com.atlassian.jira.plugin.system.{TYPES}:{name}"}
    if kind is not None:
        schema["type"] = kind
    if items is not None:
        schema["items"] = items
    return {"schema": schema, **extra}


CUSTOM_FIELDS: dict[str, dict[str, Any]] = {
    "customfield_200": {
        "name": "Severity",
        **_custom("select", "option"),
        "allowedValues": [{"id": "301", "value": "High"}, {"id": "302", "value": "Low"}],
    },
    "customfield_201": {"name": "Team Notes", **_custom("textarea", "string")},
    "customfield_202": {"name": "Cost", **_custom("float", "number")},
    "customfield_203": {"name": "Reviewers", **_custom("multiuserpicker", "array", "user")},
    "customfield_204": {"name": "Approver", **_custom("userpicker", "user")},
    "customfield_205": {"name": "Go-live", **_custom("datepicker", "date")},
    "customfield_206": {"name": "Cutover", **_custom("datetime", "datetime")},
    "customfield_207": {
        "name": "Platforms",
        **_custom("multiselect", "array", "option"),
        "allowedValues": [{"id": "401", "value": "Linux"}, {"id": "402", "value": "Mac"}],
    },
    "customfield_208": {"name": "Tags", **_custom("labels", "array", "string")},
    "customfield_209": {"name": "Region", **_custom("cascadingselect", "option-with-child")},
    "customfield_210": {"name": "Notes list", **_custom("multitext", "array", "string")},
    "customfield_212": {"name": "Team", **_custom("textfield", "string")},
    "customfield_213": {"name": "team", **_custom("textfield", "string")},
    "customfield_214": {"name": "Release"},
    "customfield_215": {"name": "Versions", **_custom("multiversion", "array", "version")},
    "customfield_10102": {
        "name": "Epic Link",
        "schema": {"type": "any", "custom": f"{GH}:gh-epic-link"},
    },
    "customfield_10100": {
        "name": "Sprint",
        "schema": {"type": "array", "items": "string", "custom": f"{GH}:gh-sprint"},
    },
}


@pytest.fixture
def screens(fake: FakeJira) -> FakeJira:
    """A fake Jira whose edit screen has custom fields of every kind."""
    fake.overrides[f"{API}/issue/ABC-1/editmeta"] = _ok(
        {"fields": {**EDITMETA["fields"], **CUSTOM_FIELDS}}
    )
    return fake


def _fields_sent(fake: FakeJira) -> dict[str, Any]:
    return json.loads(fake.writes()[-1].content)["fields"]


async def test_simple_custom_fields_are_set_by_their_screen_name(
    screens: FakeJira, make_jira: Callable[..., JiraClient]
) -> None:
    jira = make_jira(dry_run=False)
    values: dict[str, str | float | list[str]] = {
        "severity": "low",
        " team  notes ": "Needs a *review*",
        "Cost": 3.0,
        "Reviewers": ["kim", "me"],
        "Approver": "Jo Lee",
        "Go-live": "2026-12-24",
        "Cutover": "2026-12-24T18:00:00+00:00",
        "Platforms": ["linux", "MAC"],
        "Tags": ["ops", "q4"],
        "customfield_212": "Platform",
    }
    changed, _ = await jira.edit_issue("ABC-1", FieldChanges(custom_fields=values))
    assert changed == [
        "Severity",
        "Team Notes",
        "Cost",
        "Reviewers",
        "Approver",
        "Go-live",
        "Cutover",
        "Platforms",
        "Tags",
        "Team",
    ]
    assert _fields_sent(screens) == {
        "customfield_200": {"id": "302"},
        "customfield_201": "Needs a *review*",
        "customfield_202": 3.0,
        "customfield_203": [{"name": "kim"}, {"name": "pat"}],
        "customfield_204": {"name": "jlee"},
        "customfield_205": "2026-12-24",
        "customfield_206": "2026-12-24T18:00:00.000+0000",
        "customfield_207": [{"id": "401"}, {"id": "402"}],
        "customfield_208": ["ops", "q4"],
        "customfield_212": "Platform",
    }


async def test_custom_fields_are_cleared_or_take_a_single_list_item(
    screens: FakeJira, make_jira: Callable[..., JiraClient]
) -> None:
    jira = make_jira(dry_run=False)
    clear: dict[str, str | float | list[str]] = {
        "Severity": "none",
        "Cost": " ",
        "Approver": "None",
        "Go-live": "clear",
        "Platforms": [],
        "Tags": "solo",
        "Reviewers": "kim",
    }
    await jira.edit_issue("ABC-1", FieldChanges(custom_fields=clear))
    assert _fields_sent(screens) == {
        "customfield_200": None,
        "customfield_202": None,
        "customfield_204": None,
        "customfield_205": None,
        "customfield_207": [],
        "customfield_208": ["solo"],
        "customfield_203": [{"name": "kim"}],
    }
    await jira.edit_issue("ABC-1", FieldChanges(custom_fields={"Cost": "2.5", "Team Notes": 42.0}))
    assert _fields_sent(screens) == {"customfield_202": 2.5, "customfield_201": "42"}
    await jira.edit_issue("ABC-1", FieldChanges(custom_fields={"Severity": 301.0}))
    assert _fields_sent(screens) == {"customfield_200": {"id": "301"}}


@pytest.mark.parametrize(
    ("values", "message"),
    [
        ({"Colour": "red"}, r"no custom field named 'Colour' on the edit screen of ABC-1\. "),
        ({"priority": "High"}, "'priority' is a standard field"),
        ({"Team": "x"}, r"more than one custom field.*Team \(customfield_212\), team \(customf"),
        ({"Epic Link": "ABC-9"}, "Set Epic Link with the epic parameter instead"),
        ({"Sprint": "Sprint 3"}, "with jira_move_to_sprint, not Sprint"),
        ({"Region": "EU"}, r"Region \(customfield_209\) holds option-with-child, which"),
        ({"Notes list": ["a"]}, "holds array of string, which this tool cannot set"),
        ({"Versions": ["1.0"]}, "holds array of version"),
        ({"Release": "1.0"}, "holds an unknown type"),
        ({"Severity": ["High"]}, "Severity takes one value, not a list"),
        ({"Cost": "lots"}, "Cost takes a number, not 'lots'"),
        ({"Severity": "Medium"}, r"'Medium' is not a valid Severity\. Allowed: High, Low"),
        ({"Platforms": 3.0}, r"Platforms takes a list of names, such as \[\"a\", \"b\"\]"),
        ({"Tags": ["two words"]}, "single words"),
        ({"Go-live": "Friday"}, "not a date"),
        ({"Cutover": "tonight"}, "not an ISO 8601"),
        ({"Approver": "zed"}, "Nobody matching 'zed'"),
        ({"Severity": "High", "customfield_200": "Low"}, "Severity was given twice"),
    ],
)
async def test_custom_values_that_do_not_suit_the_field_are_refused(
    screens: FakeJira,
    make_jira: Callable[..., JiraClient],
    values: dict[str, str | float | list[str]],
    message: str,
) -> None:
    with pytest.raises(AgentToolsError, match=message):
        await make_jira(dry_run=False).edit_issue("ABC-1", FieldChanges(custom_fields=values))
    assert screens.writes() == []


def test_long_lists_of_a_screens_custom_fields_are_cut() -> None:
    raw: JsonValue = {
        "fields": {f"customfield_{n}": {"name": f"F{n}"} for n in range(52)} | {"summary": {}}
    }
    with pytest.raises(AgentToolsError, match=r"F0, F1, .*F49 and 2 more\.$"):
        screen_custom_field(parse_editmeta(raw), "nope", "a screen")
    with pytest.raises(AgentToolsError, match="Custom fields there: none"):
        screen_custom_field({}, "nope", "a screen")


async def test_create_takes_custom_fields_and_names_the_ones_it_needs(
    fake: FakeJira, make_jira: Callable[..., JiraClient]
) -> None:
    impact = {
        "fieldId": "customfield_300",
        "name": "Impact",
        "required": True,
        **_custom("select", "option"),
        "allowedValues": [{"id": "501", "value": "Major"}],
    }
    region = {"fieldId": "customfield_301", "name": "Region", "required": True}
    task = f"{API}/issue/createmeta/ABC/issuetypes/3"
    fake.overrides[task] = _ok({"values": [*CREATE_FIELDS["values"], impact]})
    jira = make_jira(dry_run=False)
    with pytest.raises(AgentToolsError, match=r"also needs: Impact \(in custom_fields\)\. Ask"):
        await jira.create_issue("ABC", "Task", FieldChanges(summary="Plan"))
    with pytest.raises(AgentToolsError, match="no custom field named 'Severity' on the create"):
        await jira.create_issue(
            "ABC", "Task", FieldChanges(summary="Plan", custom_fields={"Severity": "x"})
        )
    fake.overrides[task] = _ok({"values": [*CREATE_FIELDS["values"], impact, region]})
    with pytest.raises(AgentToolsError, match=r"also needs: Region \(customfield_301\)\. This"):
        await jira.create_issue("ABC", "Task", FieldChanges(summary="Plan"))
    fake.overrides[task] = _ok({"values": [*CREATE_FIELDS["values"], impact]})
    await jira.create_issue(
        "ABC", "Task", FieldChanges(summary="Plan", custom_fields={"impact": "major"})
    )
    assert _fields_sent(fake)["customfield_300"] == {"id": "501"}


FIELD_LIST: list[dict[str, Any]] = [
    {"id": "summary", "name": "Summary", "schema": {"type": "string"}},
    {
        "id": "customfield_200",
        "name": "Severity",
        "schema": CUSTOM_FIELDS["customfield_200"]["schema"],
    },
    {
        "id": "customfield_203",
        "name": "Reviewers",
        "schema": CUSTOM_FIELDS["customfield_203"]["schema"],
    },
    {
        "id": "customfield_209",
        "name": "Region",
        "schema": CUSTOM_FIELDS["customfield_209"]["schema"],
    },
    {"id": "customfield_201", "name": "Team Notes", "schema": {"type": "string"}},
    {"id": "customfield_202", "name": "Severity score", "schema": {"type": "number"}},
    {
        "id": "customfield_10106",
        "name": "Story Points",
        "schema": {"type": "number", "custom": "x"},
    },
]
CUSTOM_ISSUE: dict[str, Any] = {
    **ISSUE,
    "fields": {
        **ISSUE["fields"],
        "customfield_200": {"self": "x", "id": "301", "value": "High"},
        "customfield_203": [{"name": "kim", "displayName": "Kim Park"}, {"name": "pat"}],
        "customfield_209": {"value": "EU", "id": "1", "child": {"value": "Berlin", "id": "2"}},
        "customfield_201": "",
        "customfield_202": None,
        "customfield_10106": 3.0,
        "customfield_777": [],
        "customfield_778": {"key": "ABC"},
        "customfield_779": 12,
    },
}


async def test_custom_fields_are_read_by_name(
    fake: FakeJira, make_jira: Callable[..., JiraClient]
) -> None:
    fake.overrides[f"{API}/field"] = _ok(FIELD_LIST)
    fake.overrides[f"{API}/issue/ABC-1"] = _ok(CUSTOM_ISSUE)
    jira = make_jira()
    detail = await jira.get_issue(
        "ABC-1", custom_fields=["severity", " Region ", "customfield_779"]
    )
    assert [(c.id, c.name, c.type, c.value) for c in detail.custom_fields] == [
        ("customfield_200", "Severity", "option", "High"),
        ("customfield_209", "Region", "option-with-child", "EU / Berlin"),
        ("customfield_779", "customfield_779", None, 12),
    ]
    asked = fake.requests[-1].url.params["fields"]
    assert asked.endswith(",customfield_10106,customfield_200,customfield_209,customfield_779")

    everything = await jira.get_issue("ABC-1", custom_fields=["Team Notes", "ALL"])
    assert fake.requests[-1].url.params["fields"] == "*all"
    assert [(c.name, c.value) for c in everything.custom_fields] == [
        ("Severity", "High"),
        ("Reviewers", ["Kim Park", "pat"]),
        ("Region", "EU / Berlin"),
        ("customfield_778", "ABC"),
        ("customfield_779", 12),
    ]
    assert everything.story_points == 3.0
    assert (await jira.get_issue("ABC-1")).custom_fields == []


@pytest.mark.parametrize(
    ("name", "message"),
    [
        ("summary", "'summary' is a standard field, not a custom one; jira_get_issue shows"),
        ("sev", r"No custom field is named 'sev'\. Similar: Severity, Severity score\."),
        ("Colour", r"No custom field is named 'Colour'\. Ask for 'all'"),
    ],
)
async def test_unknown_custom_field_names_are_refused_with_suggestions(
    fake: FakeJira, make_jira: Callable[..., JiraClient], name: str, message: str
) -> None:
    fake.overrides[f"{API}/field"] = _ok(FIELD_LIST)
    with pytest.raises(AgentToolsError, match=message):
        await make_jira().get_issue("ABC-1", custom_fields=[name])


def test_custom_values_are_simplified_for_reading() -> None:
    assert read_value({"value": "EU", "child": "odd"}) == "EU"
    assert read_value({"displayName": "Kim Park", "name": "kim"}) == "Kim Park"
    assert read_value({"name": "1.0", "id": "20"}) == "1.0"
    assert read_value({"key": "ABC", "id": "1"}) == "ABC"
    assert read_value({"id": "1", "other": 2}) == {"id": "1", "other": 2}
    assert read_value([{"value": "a"}, "b", 3]) == ["a", "b", 3]
    assert read_value(None) is None


def test_only_simple_custom_fields_are_settable() -> None:
    fields = parse_editmeta({"fields": {**EDITMETA["fields"], **CUSTOM_FIELDS}})
    settable = {fid: custom_kind(meta) for fid, meta in fields.items() if custom_kind(meta)}
    assert settable == {
        "customfield_200": "option",
        "customfield_201": "string",
        "customfield_202": "number",
        "customfield_203": "users",
        "customfield_204": "user",
        "customfield_205": "date",
        "customfield_206": "datetime",
        "customfield_207": "options",
        "customfield_208": "labels",
        "customfield_212": "string",
        "customfield_213": "string",
    }


def test_type_names_describe_arrays() -> None:
    meta = FieldMeta("customfield_1", "X", False, False, "array", "user", (), ())
    assert meta.type_name == "array of user"
    assert FieldMeta("f", "Y", False, False, "array", None, (), ()).type_name == "array"


async def test_custom_fields_through_the_tools(
    screens: FakeJira,
    make_core: Callable[..., AtlassianClient],
    make_settings: Callable[..., Settings],
) -> None:
    screens.overrides[f"{API}/field"] = _ok(FIELD_LIST)
    screens.overrides[f"{API}/issue/ABC-1"] = _ok(CUSTOM_ISSUE)
    server = build_server(make_settings(), {"jira": Connected(make_core(), "test")})
    read = await server.call_tool("jira_get_issue", {"key": "ABC-1", "custom_fields": ["Severity"]})
    assert getattr(read, "structured_content", {})["custom_fields"] == [
        {"id": "customfield_200", "name": "Severity", "type": "option", "value": "High"}
    ]
    edit = {"key": "ABC-1", "custom_fields": {"Severity": "High", "Cost": 2, "Tags": ["x"]}}
    result = await server.call_tool("jira_edit_issue", edit)
    planned = getattr(result, "structured_content", {})
    assert planned["request"]["body"]["fields"] == {
        "customfield_200": {"id": "301"},
        "customfield_202": 2.0,
        "customfield_208": ["x"],
    }
    with pytest.raises(ToolError, match="holds option-with-child"):
        await server.call_tool(
            "jira_edit_issue", {"key": "ABC-1", "custom_fields": {"Region": "EU"}}
        )
    new = {"project": "ABC", "issue_type": "Task", "summary": "x", "custom_fields": {"Nope": "y"}}
    with pytest.raises(ToolError, match="no custom field named 'Nope'"):
        await server.call_tool("jira_create_issue", new)
    assert screens.writes() == []
