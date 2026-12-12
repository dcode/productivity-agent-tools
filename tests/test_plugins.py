"""The plugin: Agent Plugins manifests, Claude Code's copies, the server bridge, and skills."""

import importlib.util
import json
import os
import shutil
import subprocess
import tomllib
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from productivity_agent_tools import __version__

ROOT = Path(__file__).resolve().parent.parent
CLAUDE = ROOT / ".claude-plugin"
NAME = "productivity-agent-tools"
UV_ARGS = ["--frozen", "--no-dev", "--quiet", "--project"]


def _json(path: Path) -> dict[str, Any]:
    loaded = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(loaded, dict)
    return loaded


def _script(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _build_skills() -> ModuleType:
    return _script("build_skills")


def _console_script() -> str:
    scripts = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"][
        "scripts"
    ]
    assert NAME in scripts
    return NAME


def test_the_manifest_names_the_plugin_at_this_version() -> None:
    manifest = _json(ROOT / "plugin.json")
    assert manifest["$schema"] == "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json"
    assert manifest["name"] == NAME
    assert manifest["version"] == __version__, "bump plugin.json (and its copy) with __version__"
    assert manifest["description"]


def test_claude_reads_an_identical_copy_and_a_matching_marketplace_entry() -> None:
    assert _script("check_plugin_manifests").check(ROOT) == []


def test_the_repository_is_its_own_claude_marketplace() -> None:
    marketplace = _json(CLAUDE / "marketplace.json")
    assert marketplace["name"] == NAME
    assert marketplace["owner"]["name"]
    assert [(plugin["name"], plugin["source"]) for plugin in marketplace["plugins"]] == [
        (NAME, "./")
    ]


def test_mcp_json_starts_the_server_from_the_locked_project() -> None:
    config = _json(ROOT / "mcp.json")
    assert config["$schema"] == "https://agent-plugins.org/schemas/1.0.0/mcp.schema.json"
    assert list(config["mcpServers"]) == ["productivity"]
    server = config["mcpServers"]["productivity"]
    assert (server["type"], server["command"]) == ("stdio", "uv")
    # The lockfile pins what runs; development tools stay out of the agent's environment;
    # uv reads the first word after its own options as the program to start.
    assert server["args"] == ["run", *UV_ARGS, "${PLUGIN_ROOT}", _console_script(), "serve"]
    # The plugin's folder is replaced on update; its data folder is kept.
    assert server["env"] == {"UV_PROJECT_ENVIRONMENT": "${PLUGIN_DATA}/venv"}


def _bridge() -> list[str]:
    servers = _json(ROOT / ".mcp.json")["mcpServers"]
    assert list(servers) == ["productivity"]
    server = servers["productivity"]
    assert server["command"] == "sh"
    assert set(server) == {"command", "args"}
    # Braces would be rewritten by Claude Code's (or, for ${PLUGIN_ROOT}, Goose's) own
    # expansion before the shell sees them.
    assert "${" not in server["args"][1]
    return [server["command"], *server["args"]]


def _run_bridge(tmp_path: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    """Run the .mcp.json command with a stand-in uv that prints what it was given."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_uv = bin_dir / "uv"
    fake_uv.write_text(
        '#!/bin/sh\nprintf "env=%s\\n" "${UV_PROJECT_ENVIRONMENT-unset}"\n'
        'for arg in "$@"; do printf "%s\\n" "$arg"; done\n',
        encoding="utf-8",
    )
    fake_uv.chmod(0o755)
    base = {"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}
    shell = shutil.which("sh")
    assert shell is not None
    command = _bridge()
    return subprocess.run(
        [shell, *command[1:]], env={**base, **env}, capture_output=True, text=True, check=False
    )


@pytest.mark.parametrize(
    ("env", "root", "venv"),
    [
        (
            {"CLAUDE_PLUGIN_ROOT": "/c/root", "CLAUDE_PLUGIN_DATA": "/c/data"},
            "/c/root",
            "/c/data/venv",
        ),
        ({"PLUGIN_ROOT": "/g/root"}, "/g/root", "unset"),
        ({"PLUGIN_ROOT": "/a/root", "PLUGIN_DATA": "/a/data"}, "/a/root", "/a/data/venv"),
    ],
    ids=["claude-code", "goose", "agent-plugins"],
)
def test_the_bridge_starts_the_same_server_under_each_agent(
    tmp_path: Path, env: dict[str, str], root: str, venv: str
) -> None:
    result = _run_bridge(tmp_path, env)
    assert result.returncode == 0, result.stderr
    lines = result.stdout.splitlines()
    assert lines[0] == f"env={venv}"
    assert lines[1:] == ["run", *UV_ARGS, root, _console_script(), "serve"]


def test_the_bridge_refuses_to_start_outside_a_plugin(tmp_path: Path) -> None:
    result = _run_bridge(tmp_path, {})
    assert result.returncode == 1
    assert "no plugin root" in result.stderr
    assert result.stdout == ""


def test_the_claude_icon_is_a_square_png() -> None:
    data = (CLAUDE / "icon.png").read_bytes()
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    width = int.from_bytes(data[16:20])
    height = int.from_bytes(data[20:24])
    assert width == height
    assert 512 <= width <= 2048
    assert len(data) < 2 * 1024 * 1024


def test_the_skills_follow_the_agent_skills_spec() -> None:
    assert _script("validate_skills").main(["validate_skills", str(ROOT / "skills")]) == 0


def test_the_skills_are_written_from_the_recipes() -> None:
    build = _build_skills()
    expected = build.expected()
    written = {path: path.read_text(encoding="utf-8") for path in build.SKILLS.glob("*/SKILL.md")}
    assert set(written) == set(expected), "run scripts/build_skills.py"
    for path, text in expected.items():
        assert written[path] == text, f"{path.parent.name} is stale: run scripts/build_skills.py"


def test_every_recipe_says_when_to_use_its_skill() -> None:
    build = _build_skills()
    assert set(build.WHEN) == {path.stem for path in build.RECIPES.glob("*.yaml")}


def test_a_skill_has_frontmatter_and_no_recipe_variables() -> None:
    build = _build_skills()
    for path, text in build.expected().items():
        assert text.startswith(f'---\nname: {path.parent.name}\ndescription: "')
        assert "Use when" in text.split("---")[1]
        assert "{{" not in text


def test_a_recipe_without_parameters_renders_without_a_parameter_list(tmp_path: Path) -> None:
    build = _build_skills()
    recipe = tmp_path / "plan-day.yaml"
    recipe.write_text(
        'title: T\ndescription: Does "a" thing.\ninstructions: |\n  Step one.\nprompt: Go.\n',
        encoding="utf-8",
    )
    text = build.render(recipe)
    assert "Take these from the arguments" not in text
    assert 'description: "Does \\"a\\" thing. Use when' in text
    assert text.endswith("# T\n\nStep one.\n")


def test_a_recipe_that_is_not_a_mapping_is_refused(tmp_path: Path) -> None:
    build = _build_skills()
    recipe = tmp_path / "plan-day.yaml"
    recipe.write_text("- a list\n", encoding="utf-8")
    with pytest.raises(ValueError, match="not a recipe"):
        build.render(recipe)


def test_the_script_writes_every_skill(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    build = _build_skills()
    monkeypatch.setattr(build, "SKILLS", tmp_path / "skills")
    monkeypatch.setattr(build, "ROOT", tmp_path)
    assert build.main() == 0
    names = sorted(path.parent.name for path in (tmp_path / "skills").glob("*/SKILL.md"))
    assert names == sorted(build.WHEN)
