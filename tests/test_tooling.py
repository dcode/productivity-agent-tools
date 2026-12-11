"""Guards that every developer tool's version comes from uv.lock alone.

Dependabot updates uv.lock (and the GitHub Actions it uses). A version pinned
anywhere else, such as a pre-commit hook's ``rev:`` or ``hatch fmt``'s own
install, is a second copy that Dependabot never moves, so the two drift apart
and the same check passes one way and fails the other.
"""

import re
import tomllib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from ruamel.yaml import YAML

ROOT = Path(__file__).resolve().parent.parent
PYPROJECT: dict[str, Any] = tomllib.loads((ROOT / "pyproject.toml").read_text())
UV_RUN = "uv run --frozen "


def _yaml(path: Path) -> Any:
    return YAML(typ="safe").load(path.read_text())


def _hooks() -> Iterator[dict[str, Any]]:
    for repo in _yaml(ROOT / ".pre-commit-config.yaml")["repos"]:
        yield from repo["hooks"]


def _dev_tools() -> set[str]:
    names = (re.match(r"[A-Za-z0-9._-]+", req) for req in PYPROJECT["dependency-groups"]["dev"])
    return {name.group().lower() for name in names if name}


def test_pre_commit_hooks_are_all_local() -> None:
    repos = [repo["repo"] for repo in _yaml(ROOT / ".pre-commit-config.yaml")["repos"]]
    assert repos == ["local"], "Hooks run the locked tools through uv; no remote rev pins."


@pytest.mark.parametrize("hook", list(_hooks()), ids=lambda hook: hook["id"])
def test_each_hook_runs_a_locked_dev_tool(hook: dict[str, Any]) -> None:
    entry: str = hook["entry"]
    if entry.startswith("uv lock"):
        return
    assert entry.startswith(UV_RUN), f"{hook['id']}: start the entry with '{UV_RUN}'."
    tool = entry.removeprefix(UV_RUN).split()[0]
    assert tool in _dev_tools(), f"{hook['id']}: add {tool} to the dev dependency group."


def test_hatch_fmt_uses_the_locked_ruff() -> None:
    env = PYPROJECT["tool"]["hatch"]["envs"]["hatch-static-analysis"]
    assert env["dependencies"] == []
    for name in ("lint-check", "lint-fix", "format-check", "format-fix"):
        assert env["scripts"][name].startswith("uv run --quiet --frozen ruff "), name


def test_ci_takes_the_uv_version_from_pyproject() -> None:
    assert PYPROJECT["tool"]["uv"]["required-version"].startswith(">=")
    steps = [
        step
        for workflow in sorted((ROOT / ".github" / "workflows").glob("*.yml"))
        for job in _yaml(workflow)["jobs"].values()
        for step in job.get("steps", [])
        if str(step.get("uses", "")).startswith("astral-sh/setup-uv@")
    ]
    assert steps, "No setup-uv step found; update this test."
    for step in steps:
        assert "version" not in step.get("with", {}), "Let setup-uv read required-version."
