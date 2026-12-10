"""Reading Jira Software's boards and sprints, and choosing one by name.

Sprints belong to scrum boards and are reached only through the agile REST
API (``rest/agile/1.0``): a board's sprints are listed page by page, and
issues are put in a sprint by the sprint's id. These helpers read those
answers defensively and match a board or sprint name the way a person would
say it: the exact name in any letter case first, otherwise a single name that
contains it.
"""

import re
from collections.abc import Callable, Sequence

from pydantic import JsonValue

from productivity_agent_tools.errors import AgentToolsError
from productivity_agent_tools.jira.models import Board, Sprint
from productivity_agent_tools.payload import JsonObject, number, text

SPRINT_STATES: tuple[str, ...] = ("future", "active", "closed")
OPEN_STATES: str = "active,future"
"""The states a sprint can take issues in."""
MAX_ISSUES_PER_MOVE: int = 50
"""Jira moves at most 50 issues into a sprint, or to the backlog, at once."""
MAX_LISTED: int = 10
_STATE_ORDER: dict[str, int] = {"closed": 0, "active": 1, "future": 2}
# Jira Data Center's API v2 gives an issue's sprints as Java toString text, such as
# "com.atlassian.greenhopper.service.sprint.Sprint@1a2b[id=3,rapidViewId=1,state=ACTIVE,
# name=Sprint 3,...]"; newer servers may give objects with a name instead.
_SPRINT_TEXT = re.compile(r"[\[,]name=([^,\]]*)")


def sprint_states(state: str) -> str:
    """Validate the sprint states to list.

    Args:
        state: ``active``, ``future``, ``closed``, a comma-separated mix, or ``all``.

    Returns:
        The states as Jira takes them, such as ``active,future``.

    Raises:
        AgentToolsError: If a state is not one of Jira's.
    """
    wanted = [part.strip().casefold() for part in state.split(",") if part.strip()]
    if wanted == ["all"]:
        return ",".join(SPRINT_STATES)
    if not wanted or any(part not in SPRINT_STATES for part in wanted):
        raise AgentToolsError(
            f"'{state}' is not a sprint state. Use active, future or closed, a "
            "comma-separated mix such as active,future, or all."
        )
    return ",".join(dict.fromkeys(wanted))


def parse_board(item: JsonObject) -> Board | None:
    """Read one board from the agile API.

    Args:
        item: One decoded board.

    Returns:
        The board, or None if it has no id.
    """
    board_id = number(item, "id")
    if board_id is None:
        return None
    return Board(id=board_id, name=text(item, "name") or str(board_id), type=text(item, "type"))


def parse_sprint(item: JsonObject, board: Board | None = None) -> Sprint | None:
    """Read one sprint from the agile API.

    Args:
        item: One decoded sprint.
        board: The board it was listed on; when None, the board it was made on is used.

    Returns:
        The sprint, or None if it has no id.
    """
    sprint_id = number(item, "id")
    if sprint_id is None:
        return None
    return Sprint(
        id=sprint_id,
        name=text(item, "name") or str(sprint_id),
        state=(text(item, "state") or "unknown").casefold(),
        start_date=text(item, "startDate"),
        end_date=text(item, "endDate"),
        complete_date=text(item, "completeDate"),
        goal=text(item, "goal") or None,
        board_id=board.id if board else number(item, "originBoardId"),
        board=board.name if board else None,
    )


def in_order(sprints: Sequence[Sprint]) -> list[Sprint]:
    """Order sprints as a board shows them, across several boards.

    Args:
        sprints: Sprints in the order the boards listed them.

    Returns:
        Closed sprints by when they ended, then active ones, then future ones in
        the boards' own order.
    """

    def key(sprint: Sprint) -> tuple[int, str]:
        ended = (sprint.complete_date or sprint.end_date or "") if sprint.state == "closed" else ""
        return _STATE_ORDER.get(sprint.state, len(_STATE_ORDER)), ended

    return sorted(sprints, key=key)


def sprint_names(raw: JsonValue) -> list[str]:
    """Read the names out of an issue's Sprint field.

    Args:
        raw: The field's value: a list of sprint objects, or of the text Jira Data
            Center writes for each sprint.

    Returns:
        The sprint names, in Jira's order. A name containing a comma is cut at the
        comma when Jira sends text.
    """
    names: list[str] = []
    for item in raw if isinstance(raw, list) else []:
        if isinstance(item, dict):
            name = text(item, "name")
        else:
            found = _SPRINT_TEXT.search(item) if isinstance(item, str) else None
            name = found.group(1) if found else None
        if name:
            names.append(name)
    return names


def best_matches[T](items: Sequence[T], wanted: str, name: Callable[[T], str]) -> list[T]:
    """Find the items a name means: exact names first, else names that contain it.

    Args:
        items: The candidates.
        wanted: The name asked for.
        name: Reads an item's name.

    Returns:
        The items with exactly that name (any letter case) if there are any,
        otherwise those whose name contains it.
    """
    folded = " ".join(wanted.split()).casefold()
    exact = [item for item in items if " ".join(name(item).split()).casefold() == folded]
    return exact or [item for item in items if folded in name(item).casefold()]


def listed_sprints(sprints: Sequence[Sprint]) -> str:
    """Describe sprints for a message, ten at most.

    Args:
        sprints: The sprints.

    Returns:
        Such as ``'Sprint 4' (id 13, future, ABC board)``, joined with commas.
    """
    shown = ", ".join(
        f"'{s.name}' (id {s.id}, {s.state}{f', {s.board}' if s.board else ''})"
        for s in sprints[:MAX_LISTED]
    )
    more = f" and {len(sprints) - MAX_LISTED} more" if len(sprints) > MAX_LISTED else ""
    return (shown or "none") + more


def listed_boards(boards: Sequence[Board]) -> str:
    """Describe boards for a message, ten at most.

    Args:
        boards: The boards.

    Returns:
        Such as ``'ABC board' (id 1)``, joined with commas.
    """
    shown = ", ".join(f"'{b.name}' (id {b.id})" for b in boards[:MAX_LISTED])
    more = f" and {len(boards) - MAX_LISTED} more" if len(boards) > MAX_LISTED else ""
    return (shown or "none") + more
