"""Write the plugin's skills (skills/<name>/SKILL.md) from the Goose recipes in contrib/goose.

The recipes are the one source for the daily-workflow instructions: Goose runs them as
recipes, and any agent that reads Agent Skills (Claude Code, Goose) loads the skills
written from them here. The frontmatter keeps to the Agent Skills spec's keys (name,
description), so parameters are described in the body instead of a client-specific
argument hint. Edit a recipe, then run:

    uv run python scripts/build_skills.py

tests/test_plugins.py fails when a skill no longer matches its recipe.
"""

import re
import sys
from pathlib import Path
from typing import Any

from ruamel.yaml import YAML

ROOT = Path(__file__).resolve().parent.parent
RECIPES = ROOT / "contrib" / "goose"
SKILLS = ROOT / "skills"

# When an agent should reach for each skill: the recipes say what they do, and a skill's
# description must also say when to use it.
WHEN: dict[str, str] = {
    "plan-day": (
        "Use when the user asks to plan their day (or tomorrow), or what to work on today."
    ),
    "meeting-prep": (
        "Use when the user asks to prepare for a meeting, or what they need for their next one."
    ),
    "wrap-day": (
        "Use when the user asks to wrap up, close out or review their day, or what got done."
    ),
}

_VARIABLE = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}")


def _load(path: Path) -> dict[str, Any]:
    loaded = YAML(typ="safe", pure=True).load(path.read_text(encoding="utf-8"))
    if not isinstance(loaded, dict):
        raise ValueError(f"{path} is not a recipe")
    return loaded


def _quote(text: str) -> str:
    """Quote a value for YAML frontmatter as a double-quoted scalar."""
    escaped = text.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def render(recipe_path: Path) -> str:
    """Render one recipe as a SKILL.md.

    Args:
        recipe_path: A Goose recipe in contrib/goose.

    Returns:
        The skill's text.

    Raises:
        KeyError: If the recipe has no entry in ``WHEN``.
    """
    name = recipe_path.stem
    recipe = _load(recipe_path)
    parameters: list[dict[str, Any]] = recipe.get("parameters", [])
    description = " ".join(f"{recipe['description'].strip()} {WHEN[name]}".split())

    lines = [
        "---",
        f"name: {name}",
        f"description: {_quote(description)}",
    ]
    lines += [
        "---",
        "",
        f"<!-- Written from contrib/goose/{recipe_path.name} by scripts/build_skills.py:",
        "     edit the recipe, then run the script. -->",
        "",
        f"# {recipe['title']}",
        "",
    ]
    if parameters:
        lines += ["Take these from the arguments, or else from the user's request:", ""]
        for parameter in parameters:
            text = " ".join(parameter["description"].split())
            default = parameter.get("default")
            suffix = f" If not given: {default}." if default is not None else ""
            lines.append(f"- `<{parameter['key']}>`: {text}{suffix}")
        lines.append("")
    body = _VARIABLE.sub(lambda match: f"<{match.group(1)}>", recipe["instructions"])
    lines.append(body.rstrip("\n"))
    return "\n".join(lines) + "\n"


def expected() -> dict[Path, str]:
    """Every skill file the recipes produce, by path.

    Returns:
        The path of each SKILL.md and its text.
    """
    return {
        SKILLS / path.stem / "SKILL.md": render(path) for path in sorted(RECIPES.glob("*.yaml"))
    }


def main() -> int:
    """Write the skills.

    Returns:
        The exit status.
    """
    for path, text in expected().items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        print(f"Wrote {path.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
