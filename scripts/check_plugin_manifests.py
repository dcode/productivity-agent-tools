#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# ///
"""Check that the repo's plugin manifests agree.

The portable Agent Plugins manifest lives at plugin.json; Claude's plugin loaders and
claude.ai marketplace sync only read .claude-plugin/plugin.json, and they don't follow
symlinks. So the two are kept as identical copies, and this check fails when they drift.
It also checks that the version in .claude-plugin/marketplace.json's entry for this
plugin matches the manifest version, so installs keep updating.

Copied from github.com/dcode/skills (scripts/check_plugin_manifests.py).

Usage: uv run scripts/check_plugin_manifests.py [REPO_ROOT]   (default: .)
Exit status is 1 on any mismatch.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

PORTABLE = Path("plugin.json")
CLAUDE = Path(".claude-plugin/plugin.json")
MARKETPLACE = Path(".claude-plugin/marketplace.json")


def load(path: Path) -> dict[str, Any]:
    """Read a JSON file whose top level is an object."""
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise TypeError(f"{path}: top level is not a JSON object")
    return data


def check(root: Path) -> list[str]:
    """Return a list of problems; empty means the manifests agree."""
    errors: list[str] = []
    for rel in (PORTABLE, CLAUDE, MARKETPLACE):
        path = root / rel
        if path.is_symlink() or not path.is_file():
            errors.append(
                f"{rel}: must be a regular file "
                "(claude.ai and `claude plugin validate` skip symlinks)"
            )
    if errors:
        return errors

    if (root / PORTABLE).read_bytes() != (root / CLAUDE).read_bytes():
        errors.append(
            f"{CLAUDE} differs from {PORTABLE}; edit {PORTABLE} and run: cp {PORTABLE} {CLAUDE}"
        )

    manifest = load(root / PORTABLE)
    name = manifest.get("name")
    version = manifest.get("version")
    entries = [
        e
        for e in load(root / MARKETPLACE).get("plugins", [])
        if isinstance(e, dict) and e.get("name") == name
    ]
    if len(entries) != 1:
        errors.append(
            f"{MARKETPLACE}: expected exactly one plugin entry named {name!r}, found {len(entries)}"
        )
    elif entries[0].get("version") != version:
        errors.append(
            f"{MARKETPLACE}: entry {name!r} has version {entries[0].get('version')!r}, "
            f"but {PORTABLE} has {version!r}; set both to the same SemVer"
        )
    return errors


def main(argv: list[str]) -> int:
    """Print each problem and return 1 if there were any."""
    root = Path(argv[1]) if len(argv) > 1 else Path()
    try:
        errors = check(root)
    except (
        OSError,
        TypeError,
        ValueError,
    ) as exc:  # json.JSONDecodeError is a ValueError
        errors = [str(exc)]
    for err in errors:
        print(f"error: {err}", file=sys.stderr)
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
