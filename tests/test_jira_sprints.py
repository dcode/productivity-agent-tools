"""Sprints: listing a board's sprints and moving issues into one, or to the backlog."""

import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from productivity_agent_tools.config import Settings
from productivity_agent_tools.errors import AgentToolsError
from productivity_agent_tools.http import AtlassianClient
from productivity_agent_tools.jira.client import JiraClient, normalize_issue_keys
from productivity_agent_tools.jira.models import Board, Sprint
from productivity_agent_tools.jira.sprints import (
    best_matches,
    in_order,
    listed_boards,
    listed_sprints,
    sprint_names,
    sprint_states,
)
from productivity_agent_tools.server import Connected, build_server
from tests.conftest import AGILE, ISSUE, FakeJira


def _ok(body: Any) -> httpx.Response:
    return httpx.Response(200, json=body)


def _structured(result: Any) -> dict[str, Any]:
    assert not result.is_error, result.content
    return dict(result.structured_content)


def test_sprint_states_are_checked() -> None:
    assert sprint_states(" Closed, active ,closed") == "closed,active"
    assert sprint_states("ALL") == "future,active,closed"
    for bad in ("", "open", "active,done", ","):
        with pytest.raises(AgentToolsError, match="not a sprint state"):
            sprint_states(bad)


def test_names_match_exactly_first_then_by_part() -> None:
    names = ["Sprint 1", "Sprint 12", "Team  Rocket 7"]
    same: Callable[[str], str] = str
    assert best_matches(names, "sprint 1", same) == ["Sprint 1"]
    assert best_matches(names, "12", same) == ["Sprint 12"]
    assert best_matches(names, "team rocket  7", same) == ["Team  Rocket 7"]
    assert best_matches(names, "sprint", same) == ["Sprint 1", "Sprint 12"]
    assert best_matches(names, "nope", same) == []


def test_long_lists_in_messages_are_cut() -> None:
    sprints = [Sprint(id=n, name=f"S{n}", state="future") for n in range(12)]
    assert listed_sprints(sprints).endswith("'S9' (id 9, future) and 2 more")
    boards = [Board(id=n, name=f"B{n}") for n in range(11)]
    assert listed_boards(boards).endswith("'B9' (id 9) and 1 more")
    assert listed_sprints([]) == "none" == listed_boards([])


def test_sprints_are_ordered_as_a_board_shows_them() -> None:
    sprints = [
        Sprint(id=1, name="later", state="future"),
        Sprint(id=2, name="odd", state="unknown"),
        Sprint(id=3, name="old", state="closed", end_date="2026-01-02"),
        Sprint(id=4, name="now", state="active"),
        Sprint(id=5, name="older", state="closed", complete_date="2026-01-01"),
        Sprint(id=6, name="undated", state="closed"),
    ]
    assert [s.name for s in in_order(sprints)] == ["undated", "older", "old", "now", "later", "odd"]


def test_an_issues_sprints_are_read_from_text_or_objects() -> None:
    text = "com.atlassian.greenhopper.service.sprint.Sprint@1a2b[id=3,rapidViewId=1,state=ACTIVE,"
    raw: Any = [
        f"{text}name=Sprint 3,startDate=2026-10-30T09:00:00.000+01:00]",
        "com.atlassian.greenhopper.service.sprint.Sprint@ff[id=4,name=Last]",
        {"id": 5, "name": "Sprint 5", "state": "future"},
        "no sprint here",
        {"id": 6},
        7,
    ]
    assert sprint_names(raw) == ["Sprint 3", "Last", "Sprint 5"]
    assert sprint_names("Sprint 3") == [] == sprint_names(None)


def test_moves_take_one_to_fifty_issues() -> None:
    assert normalize_issue_keys(["abc-1", "ABC-2", " abc-1 "]) == ["ABC-1", "ABC-2"]
    with pytest.raises(AgentToolsError, match="at least one issue"):
        normalize_issue_keys([])
    with pytest.raises(AgentToolsError, match="at most 50 issues at once; 51 were given"):
        normalize_issue_keys([f"ABC-{n}" for n in range(1, 52)])
    with pytest.raises(AgentToolsError, match="not a valid issue key"):
        normalize_issue_keys(["ABC-1", "sprint 3"])


async def test_a_projects_open_sprints_are_listed_across_its_scrum_boards(
    fake: FakeJira, make_jira: Callable[..., JiraClient]
) -> None:
    result = await make_jira().list_sprints("abc")
    assert [b.name for b in result.boards] == ["ABC board", "Platform team"]
    assert (result.state, result.total, result.returned) == ("active,future", 5, 5)
    assert [(s.id, s.name, s.board) for s in result.sprints] == [
        (12, "Sprint 3", "ABC board"),
        (30, "Platform 7", "Platform team"),
        (13, "Sprint 4", "ABC board"),
        (14, "Shared", "ABC board"),
        (31, "Sprint 4", "Platform team"),
    ]
    current = result.sprints[0]
    assert (current.state, current.goal, current.board_id) == ("active", "Ship uploads", 1)
    assert (current.start_date, current.end_date, current.complete_date) == (
        "2026-10-30T09:00:00.000+01:00",
        "2026-11-12T17:00:00.000+01:00",
        None,
    )
    boards = next(r for r in fake.requests if r.url.path == f"{AGILE}/board")
    assert dict(boards.url.params) == {
        "type": "scrum",
        "projectKeyOrId": "ABC",
        "startAt": "0",
        "maxResults": "50",
    }
    pages = [r.url.params["startAt"] for r in fake.requests if r.url.path.endswith("1/sprint")]
    assert pages == ["0", "2"]


async def test_closed_sprints_are_listed_newest_last_and_cut_from_the_oldest(
    make_jira: Callable[..., JiraClient],
) -> None:
    result = await make_jira().list_sprints("ABC", state="closed", max_results=2)
    assert (result.total, result.returned) == (3, 2)
    assert [s.name for s in result.sprints] == ["Sprint 2", "Platform 6"]
    everything = await make_jira().list_sprints(board="platform", state="all", max_results=500)
    assert [s.name for s in everything.sprints] == [
        "Platform 6",
        "Platform 7",
        "Shared",
        "Sprint 4",
    ]


async def test_boards_are_found_by_name_or_id(
    fake: FakeJira, make_jira: Callable[..., JiraClient]
) -> None:
    jira = make_jira()
    assert [b.id for b in await jira.boards("ABC", "board")] == [1]
    assert [b.id for b in await jira.boards(board=" 4 ")] == [4]
    assert fake.requests[-1].url.path == f"{AGILE}/board/4"
    fake.overrides[f"{AGILE}/board/5"] = _ok({"id": 5, "name": "Untyped"})
    assert [b.name for b in await jira.boards(board="5")] == ["Untyped"]
    with pytest.raises(AgentToolsError, match=r"more than one scrum board: 'ABC board' \(id 1\)"):
        await jira.boards(board="board")
    with pytest.raises(AgentToolsError, match="No scrum board in ABC is named 'XYZ board'"):
        await jira.boards("ABC", "XYZ board")
    with pytest.raises(AgentToolsError, match="'ABC kanban' is a kanban board"):
        await jira.boards(board="2")
    with pytest.raises(AgentToolsError, match="DEF has no scrum board"):
        await jira.boards("DEF")
    with pytest.raises(AgentToolsError, match="Give the project key"):
        await jira.boards(" ", " ")
    with pytest.raises(AgentToolsError, match="not a valid project key"):
        await jira.boards("abc-1")
    with pytest.raises(AgentToolsError, match="Does not exist"):
        await jira.boards(board="99")
    fake.overrides[f"{AGILE}/board/6"] = _ok({"name": "No id"})
    with pytest.raises(AgentToolsError, match="did not describe board 6"):
        await jira.boards(board="6")


async def test_odd_agile_pages_are_read_defensively(
    fake: FakeJira, make_jira: Callable[..., JiraClient]
) -> None:
    jira = make_jira()
    fake.overrides[f"{AGILE}/board"] = _ok({"values": [{"id": 1, "type": "scrum"}, {"name": "x"}]})
    assert [b.name for b in await jira.boards("ABC")] == ["1"]
    fake.overrides[f"{AGILE}/board"] = _ok({"isLast": False, "values": []})
    with pytest.raises(AgentToolsError, match="ABC has no scrum board"):
        await jira.boards("ABC")
    endless = {"isLast": False, "values": [{"id": 1, "name": "Loop"}]}
    fake.overrides[f"{AGILE}/board"] = _ok(endless)
    fake.overrides[f"{AGILE}/board/1/sprint"] = _ok(
        {"values": [{"id": 8}, {"name": "No id"}, {"id": 8, "name": "Again"}]}
    )
    fake.requests.clear()
    result = await jira.list_sprints("ABC")
    assert sum(r.url.path == f"{AGILE}/board" for r in fake.requests) == 20
    assert [(s.id, s.name, s.state) for s in result.sprints] == [(8, "8", "unknown")]


async def test_a_sprint_is_found_by_name_among_open_sprints(
    fake: FakeJira, make_jira: Callable[..., JiraClient]
) -> None:
    jira = make_jira()
    assert (await jira.find_sprint(" sprint  3 ", "ABC")).id == 12
    assert (await jira.find_sprint("shared", "ABC")).id == 14
    assert (await jira.find_sprint("platform", "ABC")).id == 30  # Platform 6 is closed
    assert (await jira.find_sprint("Sprint 4", board="ABC board")).id == 13
    with pytest.raises(AgentToolsError, match=r"more than one open sprint: 'Sprint 4' \(id 13"):
        await jira.find_sprint("Sprint 4", "ABC")
    with pytest.raises(
        AgentToolsError, match=r"'sprint 1' is a closed sprint \('Sprint 1' \(id 10"
    ):
        await jira.find_sprint("sprint 1", "ABC")
    with pytest.raises(AgentToolsError, match=r"No open sprint on 'ABC board' \(id 1\), 'Platf"):
        await jira.find_sprint("Sprint 9", "ABC")
    with pytest.raises(AgentToolsError, match=r"Open sprints: 'Sprint 3' \(id 12, active, ABC"):
        await jira.find_sprint("Sprint 9", "ABC")
    with pytest.raises(AgentToolsError, match="Give the project key"):
        await jira.find_sprint("Sprint 3")
    with pytest.raises(AgentToolsError, match="Give the sprint's name or id"):
        await jira.find_sprint("  ", "ABC")
    assert fake.writes() == []


async def test_a_sprint_is_found_by_id_unless_closed(
    fake: FakeJira, make_jira: Callable[..., JiraClient]
) -> None:
    jira = make_jira()
    found = await jira.find_sprint("12")
    assert (found.name, found.board_id, found.board) == ("Sprint 3", 1, None)
    assert (await jira.find_sprint("13")).board_id is None
    with pytest.raises(AgentToolsError, match=r"Sprint 'Sprint 2' \(id 11\) is closed"):
        await jira.find_sprint("11")
    with pytest.raises(AgentToolsError, match="Does not exist"):
        await jira.find_sprint("99")
    fake.overrides[f"{AGILE}/sprint/98"] = _ok({"name": "No id"})
    with pytest.raises(AgentToolsError, match="did not describe sprint 98"):
        await jira.find_sprint("98")


async def test_an_issue_shows_its_sprints(
    fake: FakeJira, make_jira: Callable[..., JiraClient]
) -> None:
    sprint_field = {"custom": "com.pyxis.greenhopper.jira:gh-sprint", "type": "array"}
    fake.overrides["/jira/rest/api/2/field"] = _ok(
        [{"id": "customfield_10100", "name": "Sprint", "schema": sprint_field}]
    )
    raw = "com.atlassian.greenhopper.service.sprint.Sprint@1[id=12,state=ACTIVE,name=Sprint 3]"
    issue = {**ISSUE, "fields": {**ISSUE["fields"], "customfield_10100": [raw]}}
    fake.overrides["/jira/rest/api/2/issue/ABC-1"] = _ok(issue)
    detail = await make_jira().get_issue("ABC-1")
    assert detail.sprints == ["Sprint 3"]
    assert fake.requests[-1].url.params["fields"].endswith(",customfield_10100")


async def test_moving_issues_through_the_tools(
    fake: FakeJira,
    make_core: Callable[..., AtlassianClient],
    make_settings: Callable[..., Settings],
) -> None:
    dry = build_server(make_settings(), {"jira": Connected(make_core(), "test")})
    move = {"keys": ["abc-1", "ABC-2"], "sprint": "Sprint 3", "project": "ABC"}
    blocked = _structured(await dry.call_tool("jira_move_to_sprint", move))
    assert (blocked["sent"], blocked["sprint"], blocked["sprint_id"]) == (False, "Sprint 3", 12)
    assert blocked["request"] == {
        "method": "POST",
        "path": f"{AGILE}/sprint/12/issue",
        "body": {"issues": ["ABC-1", "ABC-2"]},
    }
    assert blocked["message"].startswith("DRY RUN")
    listed = _structured(await dry.call_tool("jira_list_sprints", {"project": "ABC"}))
    assert listed["returned"] == 5
    with pytest.raises(ToolError, match="more than one open sprint"):
        await dry.call_tool("jira_move_to_sprint", {**move, "sprint": "Sprint 4"})
    assert fake.writes() == []

    live = build_server(
        make_settings(dry_run=False), {"jira": Connected(make_core(dry_run=False), "test")}
    )
    moved = _structured(await live.call_tool("jira_move_to_sprint", move))
    by_id = {"keys": ["ABC-1", "abc-2"], "sprint": "12"}
    again = _structured(await live.call_tool("jira_move_to_sprint", by_id))
    assert moved["message"] == "Moved ABC-1, ABC-2 to sprint 'Sprint 3' (active)."
    assert (moved["issue_keys"], again["repeat_suppressed"]) == (["ABC-1", "ABC-2"], True)

    back = _structured(await live.call_tool("jira_move_to_backlog", {"keys": ["abc-2"]}))
    assert (back["message"], back["sprint"], back["sprint_id"]) == (
        "Moved ABC-2 to the backlog.",
        None,
        None,
    )
    assert [(r.url.path, json.loads(r.content)) for r in fake.writes()] == [
        (f"{AGILE}/sprint/12/issue", {"issues": ["ABC-1", "ABC-2"]}),
        (f"{AGILE}/backlog/issue", {"issues": ["ABC-2"]}),
    ]
