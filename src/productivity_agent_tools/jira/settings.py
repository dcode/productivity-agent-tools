"""Settings for the Jira product, read from the ``[jira]`` config table."""

import re
from dataclasses import dataclass, field
from typing import Any

from productivity_agent_tools.config import (
    ProductSettings,
    as_str,
    max_results,
    product_overrides,
    sub_path,
)
from productivity_agent_tools.errors import ConfigError
from productivity_agent_tools.jira.custom import CustomValue

DEFAULT_TASKS_JQL: str = (
    "assignee = currentUser() AND resolution = Unresolved ORDER BY updated DESC"
)
"""The issues another product (the Obsidian vault) treats as the user's open tasks."""

DEFAULT_PRESETS: dict[str, str] = {
    "mine-open": ("assignee = currentUser() AND resolution = Unresolved ORDER BY updated DESC"),
    "updated-since-yesterday": (
        "assignee = currentUser() AND updated >= startOfDay(-1d) ORDER BY updated DESC"
    ),
    "current-sprint": (
        "assignee = currentUser() AND sprint in openSprints() ORDER BY status ASC, updated DESC"
    ),
}


@dataclass(frozen=True, slots=True, kw_only=True)
class JiraSettings(ProductSettings):
    """Settings for the Jira module, which is on only when ``[jira]`` is configured.

    Attributes:
        path: Sub-path Jira is served under, or an empty string when it is at the site root.
        default_max_results: Row cap for searches when the caller gives none.
        presets: Named JQL queries the agent can run by name.
        tasks_jql: The issues offered as the user's open tasks to other products (the
            Obsidian sync), at most 100.
        custom_field_defaults: Values for custom fields on new issues, by field name
            (or id), from ``[jira.custom_field_defaults]``; used when the create screen
            has the field and the caller gave it no value.
        project_custom_field_defaults: Per-project values by project key, from
            ``[jira.custom_field_defaults.<KEY>]``, over ``custom_field_defaults``; an
            empty string or list there turns a default off for that project.
    """

    path: str = "/jira"
    default_max_results: int = 25
    presets: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_PRESETS))
    tasks_jql: str = DEFAULT_TASKS_JQL
    custom_field_defaults: dict[str, CustomValue] = field(default_factory=dict)
    project_custom_field_defaults: dict[str, dict[str, CustomValue]] = field(default_factory=dict)

    def field_defaults(self, project: str) -> dict[str, CustomValue]:
        """The custom field defaults for new issues in one project.

        Args:
            project: The project key, upper case.

        Returns:
            Values by field name (or id), the project's own over the shared ones,
            without those the project turns off.
        """
        merged = {
            **self.custom_field_defaults,
            **self.project_custom_field_defaults.get(project, {}),
        }
        return {name: value for name, value in merged.items() if value not in ("", [])}


_TABLE = "jira.custom_field_defaults"
_PROJECT_KEY = re.compile(r"^[A-Z][A-Z0-9_]+$")


def _default_value(value: object, where: str) -> CustomValue:
    """Check one custom field default from the config.

    Args:
        value: The value as TOML gave it.
        where: The key, for the error message, such as ``Workstream``.

    Returns:
        Text, a number, or a list of names.

    Raises:
        ConfigError: If it is none of those.
    """
    if isinstance(value, str):
        return value
    if isinstance(value, int | float) and not isinstance(value, bool):
        return float(value)
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return [str(item) for item in value]
    raise ConfigError(
        f"'[{_TABLE}]' value '{where}' must be text, a number or a list of names, got {value!r}."
    )


def _field_defaults(
    raw: dict[str, Any],
) -> tuple[dict[str, CustomValue], dict[str, dict[str, CustomValue]]]:
    """Read ``[jira.custom_field_defaults]``: shared values, and tables of them per project.

    Args:
        raw: Parsed ``[jira]`` table.

    Returns:
        The shared defaults, and each project's by its key.

    Raises:
        ConfigError: If the table, a project key or a value is not valid.
    """
    table = raw.get("custom_field_defaults", {})
    if not isinstance(table, dict):
        raise ConfigError(f"'[{_TABLE}]' must be a table of field names and values.")
    shared: dict[str, CustomValue] = {}
    projects: dict[str, dict[str, CustomValue]] = {}
    for name, value in table.items():
        if not isinstance(value, dict):
            shared[str(name).strip()] = _default_value(value, str(name))
            continue
        key = str(name).strip().upper()
        if not _PROJECT_KEY.fullmatch(key):
            raise ConfigError(f"'[{_TABLE}.{name}]' must be named by a project key, such as ABC.")
        projects[key] = {
            str(field).strip(): _default_value(item, f"{name}.{field}")
            for field, item in value.items()
        }
    return shared, projects


def parse_jira_settings(raw: dict[str, Any]) -> JiraSettings:
    """Build Jira settings from the ``[jira]`` table.

    Args:
        raw: Parsed ``[jira]`` table (possibly empty).

    Returns:
        The Jira settings.

    Raises:
        ConfigError: If a value has the wrong type.
    """
    defaults = JiraSettings()
    presets_raw = raw.get("presets")
    if presets_raw is None:
        presets = dict(DEFAULT_PRESETS)
    elif isinstance(presets_raw, dict) and all(isinstance(v, str) for v in presets_raw.values()):
        presets = {str(name): str(jql) for name, jql in presets_raw.items()}
    else:
        raise ConfigError("Config table 'jira.presets' must map preset names to JQL strings.")
    shared, projects = _field_defaults(raw)
    return JiraSettings(
        path=sub_path(raw, defaults.path),
        default_max_results=max_results(raw, "jira", defaults.default_max_results),
        presets=presets,
        tasks_jql=(as_str(raw, "tasks_jql", None) or "").strip() or DEFAULT_TASKS_JQL,
        custom_field_defaults=shared,
        project_custom_field_defaults=projects,
        **product_overrides(raw, "jira"),
    )
