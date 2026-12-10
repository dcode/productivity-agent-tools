"""Custom Jira fields (``customfield_*``): finding them by name, reading and setting values.

A custom field's id differs on every server, so people and agents name it as
Jira shows it, such as "Severity". For reading, the name is looked up in the
server's list of fields; for writing, on the edit or create screen, whose
metadata also says the field's type and the values it allows. Only the simple
types are set: text, numbers, single and multiple choices, people, dates,
dates with times, and labels. Anything else (cascading selects, versions,
groups, fields added by apps) is refused with the reason, rather than sent in
a shape the server might misread.
"""

import re
from collections.abc import Sequence

from pydantic import JsonValue

from productivity_agent_tools.errors import AgentToolsError
from productivity_agent_tools.jira.fields import (
    AGILE_FIELDS,
    MAX_LISTED_VALUES,
    READ_AGILE_FIELDS,
    SPRINT,
    FieldMeta,
)

type CustomValue = str | float | list[str]
"""A value given for a custom field: text, a number, or a list of names."""

ALL: frozenset[str] = frozenset({"all", "*"})
_CUSTOM_ID = re.compile(r"^customfield_[0-9]+$")
_SINGLE_KINDS: frozenset[str] = frozenset(
    {"string", "number", "option", "user", "date", "datetime"}
)
_LIST_KINDS: dict[str, str] = {"option": "options", "user": "users"}
_LABELS_SUFFIX = ":labels"
MAX_SIMILAR: int = 10


def is_custom(field_id: str) -> bool:
    """Tell whether a field id is a custom field's.

    Args:
        field_id: Such as ``customfield_10010`` or ``priority``.

    Returns:
        True for ``customfield_`` followed by a number.
    """
    return bool(_CUSTOM_ID.fullmatch(field_id))


def _folded(name: str) -> str:
    """Fold a field name for comparison: single spaces, any letter case.

    Args:
        name: The name.

    Returns:
        The folded name.
    """
    return " ".join(name.split()).casefold()


def custom_kind(meta: FieldMeta) -> str | None:
    """Say which kind of value a custom field takes, if this tool can set it.

    Args:
        meta: The field, from a screen.

    Returns:
        One of ``string``, ``number``, ``option``, ``user``, ``date``, ``datetime``,
        ``options``, ``users`` or ``labels``; None for a field this tool does not set.
    """
    if not is_custom(meta.id):
        return None
    if any(kind.matches(meta.name, meta.custom) for kind in READ_AGILE_FIELDS):
        return None
    if meta.type == "array":
        if meta.items == "string":
            return "labels" if (meta.custom or "").endswith(_LABELS_SUFFIX) else None
        return _LIST_KINDS.get(meta.items or "")
    return meta.type if meta.type in _SINGLE_KINDS else None


def bare_field(field_id: str) -> FieldMeta:
    """Describe a field the server's field list did not name.

    Args:
        field_id: The field id.

    Returns:
        A field named by its id, with no type.
    """
    return FieldMeta(field_id, field_id, False, False, None, None, (), ())


def _named(fields: dict[str, FieldMeta], name: str) -> list[FieldMeta]:
    """Find the fields on a screen with a name or id.

    Args:
        fields: The screen's fields.
        name: A field name (any letter case and spacing) or id.

    Returns:
        The fields it names.
    """
    wanted = _folded(name)
    return [m for m in fields.values() if wanted in {m.id.casefold(), _folded(m.name)}]


def on_screen(fields: dict[str, FieldMeta], name: str) -> bool:
    """Tell whether a screen has a custom field with a name or id.

    Args:
        fields: The screen's fields.
        name: A field name (any letter case and spacing) or id.

    Returns:
        True when at least one custom field there has that name or id.
    """
    return any(is_custom(m.id) for m in _named(fields, name))


def screen_custom_field(fields: dict[str, FieldMeta], name: str, where: str) -> FieldMeta:
    """Find a custom field on a screen by its name or id, refusing what cannot be set.

    Args:
        fields: The screen's fields.
        name: The field's name as Jira shows it (any letter case), or its id.
        where: The screen, for messages, such as "the edit screen of ABC-1".

    Returns:
        The field, which ``custom_kind`` can set.

    Raises:
        AgentToolsError: If no custom field there has that name, several do, it is a
            standard or Jira Software field with a parameter of its own, or its type
            is one this tool does not set.
    """
    named = _named(fields, name)
    custom = [m for m in named if is_custom(m.id)]
    if not custom:
        if named:
            raise AgentToolsError(
                f"'{name}' is a standard field, not a custom one: set it with this tool's own "
                "parameter for it."
            )
        names = [m.name for m in fields.values() if is_custom(m.id)]
        more = len(names) - MAX_LISTED_VALUES
        listed = ", ".join(names[:MAX_LISTED_VALUES]) or "none"
        raise AgentToolsError(
            f"There is no custom field named '{name}' on {where}. Custom fields there: "
            f"{listed}{f' and {more} more' if more > 0 else ''}."
        )
    if len(custom) > 1:
        listed = ", ".join(f"{m.name} ({m.id})" for m in custom)
        raise AgentToolsError(
            f"'{name}' names more than one custom field on {where}: {listed}. Pass the id instead."
        )
    meta = custom[0]
    agile = next((k for k in AGILE_FIELDS if k.matches(meta.name, meta.custom)), None)
    if agile is not None:
        raise AgentToolsError(f"Set {meta.name} with the {agile.parameter} parameter instead.")
    if SPRINT.matches(meta.name, meta.custom):
        raise AgentToolsError(f"Move issues between sprints with jira_move_to_sprint, not {name}.")
    if custom_kind(meta) is None:
        raise AgentToolsError(
            f"{meta.name} ({meta.id}) holds {meta.type_name or 'an unknown type'}, which this "
            "tool cannot set. "
            "Ask the user to set it in the browser."
        )
    return meta


def catalogue_custom_fields(
    catalogue: dict[str, FieldMeta], names: Sequence[str]
) -> list[FieldMeta] | None:
    """Find the custom fields an issue read asks for, in the server's field list.

    Args:
        catalogue: Every field on the server, by id (``rest/api/2/field``).
        names: Field names as Jira shows them, or ids; ``all`` for every custom field.

    Returns:
        The fields, each once; None when every custom field is wanted.

    Raises:
        AgentToolsError: If a name is not a custom field's.
    """
    chosen: dict[str, FieldMeta] = {}
    for name in names:
        wanted = _folded(name)
        if wanted in ALL:
            return None
        named = [m for m in catalogue.values() if wanted in {m.id.casefold(), _folded(m.name)}]
        found = [m for m in named if is_custom(m.id)]
        if not found and is_custom(wanted):
            found = [bare_field(wanted)]
        if not found:
            if named:
                raise AgentToolsError(
                    f"'{name}' is a standard field, not a custom one; jira_get_issue shows "
                    "the standard fields it knows without being asked."
                )
            similar = [
                m.name for m in catalogue.values() if is_custom(m.id) and wanted in _folded(m.name)
            ]
            hint = (
                f" Similar: {', '.join(similar[:MAX_SIMILAR])}."
                if similar
                else " Ask for 'all' to see every custom field that has a value."
            )
            raise AgentToolsError(f"No custom field is named '{name}'.{hint}")
        for meta in found:
            chosen.setdefault(meta.id, meta)
    return list(chosen.values())


def read_value(raw: JsonValue) -> JsonValue:
    """Simplify a custom field's value for reading.

    Choices become their value (a cascading choice "parent / child"), people
    their display name, and other named objects (versions, groups, projects)
    their name. Anything else is returned as Jira sent it.

    Args:
        raw: The value from the issue's ``fields``.

    Returns:
        The simplified value.
    """
    if isinstance(raw, list):
        return [read_value(item) for item in raw]
    if not isinstance(raw, dict):
        return raw
    choice = raw.get("value")
    if isinstance(choice, str):
        child = raw.get("child")
        below = child.get("value") if isinstance(child, dict) else None
        return f"{choice} / {below}" if isinstance(below, str) else choice
    for key in ("displayName", "name", "key"):
        named = raw.get(key)
        if isinstance(named, str):
            return named
    return raw


def has_value(raw: JsonValue) -> bool:
    """Tell whether a field holds something worth showing.

    Args:
        raw: The value from the issue's ``fields``.

    Returns:
        False for null, an empty string and an empty list.
    """
    return raw not in (None, "", [])
