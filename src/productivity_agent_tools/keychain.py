"""The system keychain: one secret under each name, however long it is.

Windows Credential Manager refuses an entry over 2,560 bytes ("The stub received bad
data", error 1783), and a Microsoft sign-in, with its refresh and access tokens, is
longer than that. So on Windows a long secret is kept in parts, each an entry of its
own, and the entry under the secret's name says which parts they are.

Every save gives its parts new names and points the main entry at them last. A process
that reads while another saves (a running server and a ``login``) therefore gets the
old secret or the new one, never a mix, and a save that fails leaves the old one.
"""

import asyncio
import contextlib
import re
import sys
import uuid
from collections.abc import Iterable

import keyring
import keyring.errors

from productivity_agent_tools.errors import KeychainError

KEYRING_SERVICE: str = "productivity-agent-tools"
ENTRY_CHARACTERS: int | None = 640 if sys.platform == "win32" else None
"""Longest secret kept in one entry, or None for no limit.

Windows stores UTF-16, which takes up to four bytes a character: 640 always fit.
"""
READ_ATTEMPTS: int = 3
_IN_PARTS = re.compile(r"kept in (?P<count>[1-9][0-9]*) parts as (?P<save>[0-9a-f]{32})")


def _parts(name: str, entry: str | None) -> list[str]:
    """Name the services a secret's parts are stored under.

    Args:
        name: The secret's name.
        entry: What the entry under that name holds.

    Returns:
        The services, in order; empty if the entry is the secret itself, or missing.
    """
    kept = _IN_PARTS.fullmatch(entry or "")
    if kept is None:
        return []
    numbers = range(1, int(kept["count"]) + 1)
    return [f"{KEYRING_SERVICE}/{name}/{kept['save']}/{number}" for number in numbers]


def _delete(name: str, services: Iterable[str]) -> None:
    """Delete parts that are no longer needed, as far as the keychain allows.

    Args:
        name: The secret's name.
        services: The services the parts are stored under.
    """
    for service in services:
        # Nothing reads these parts any more, so one that stays does no harm.
        with contextlib.suppress(Exception):
            keyring.delete_password(service, name)


def _read(name: str) -> str | None:
    """Read a secret, putting its parts together.

    Args:
        name: The secret's name.

    Returns:
        The secret, or None if there is none or a part of it is gone.
    """
    for _ in range(READ_ATTEMPTS):
        entry = keyring.get_password(KEYRING_SERVICE, name)
        services = _parts(name, entry)
        if not services:
            return entry
        found = [keyring.get_password(service, name) for service in services]
        if None not in found:
            return "".join(part for part in found if part)
        # Another process replaced the secret between the two reads: look again.
    return None


def _save(name: str, value: str) -> None:
    """Save a secret, in parts if it is too long for one entry.

    Args:
        name: The secret's name.
        value: The secret.
    """
    if ENTRY_CHARACTERS is None:
        keyring.set_password(KEYRING_SERVICE, name, value)
        return
    replaced = _parts(name, keyring.get_password(KEYRING_SERVICE, name))
    entry = value
    parts: dict[str, str] = {}
    if len(value) > ENTRY_CHARACTERS:
        starts = range(0, len(value), ENTRY_CHARACTERS)
        pieces = [value[start : start + ENTRY_CHARACTERS] for start in starts]
        entry = f"kept in {len(pieces)} parts as {uuid.uuid4().hex}"
        parts = dict(zip(_parts(name, entry), pieces, strict=True))
    try:
        for service, piece in parts.items():
            keyring.set_password(service, name, piece)
        keyring.set_password(KEYRING_SERVICE, name, entry)
    except Exception:
        _delete(name, parts)
        raise
    _delete(name, replaced)


async def read_secret(name: str) -> str | None:
    """Read a secret from the system keychain.

    Args:
        name: Name it is stored under, such as ``"jira"``.

    Returns:
        The secret, or None if none is stored or the keychain is unavailable.
    """
    try:
        return await asyncio.to_thread(_read, name)
    except keyring.errors.KeyringError:
        return None


async def store_secret(name: str, value: str) -> None:
    """Save a secret in the system keychain, replacing any earlier one.

    Args:
        name: Name to store it under, such as ``"jira"``.
        value: The secret.

    Raises:
        KeychainError: If the keychain does not take it.
    """
    try:
        await asyncio.to_thread(_save, name, value)
    except Exception as exc:  # keyring lets each system's own errors through.
        raise KeychainError(f"Could not save '{name}' in the system keychain: {exc}") from exc
