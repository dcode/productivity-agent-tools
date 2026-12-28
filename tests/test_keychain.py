"""Tests for the system keychain, with a stand-in for one whose entries are limited."""

import contextlib
import sys
import uuid
from collections.abc import Callable

import keyring
import keyring.errors
import pytest

from productivity_agent_tools import keychain
from productivity_agent_tools.errors import KeychainError
from productivity_agent_tools.keychain import read_secret, store_secret
from productivity_agent_tools.microsoft.oauth import RedeemConfig
from productivity_agent_tools.microsoft.session import (
    MicrosoftSession,
    load_session,
    store_session,
)

SERVICE = "productivity-agent-tools"
WINDOWS_ENTRY_BYTES = 2560
LONG = "".join(chr(33 + n % 90) for n in range(5000))


class TooLongError(Exception):
    """What Windows raises through keyring: not a KeyringError."""


class Vault:
    """A keyring that takes entries up to a size, as Windows Credential Manager does."""

    def __init__(self) -> None:
        self.entries: dict[tuple[str, str], str] = {}
        self.writes_left: int | None = None
        self.before_part: Callable[[], None] | None = None
        self.reads = 0

    def get(self, service: str, name: str) -> str | None:
        self.reads += 1
        if service != SERVICE and (act := self.before_part):
            self.before_part = None
            act()
        return self.entries.get((service, name))

    def set(self, service: str, name: str, value: str) -> None:
        if len(value.encode("utf-16-le")) > WINDOWS_ENTRY_BYTES or self.writes_left == 0:
            raise TooLongError(1783, "CredWrite", "The stub received bad data")
        if self.writes_left is not None:
            self.writes_left -= 1
        self.entries[service, name] = value

    def delete(self, service: str, name: str) -> None:
        if (service, name) not in self.entries:
            raise keyring.errors.PasswordDeleteError(service)
        del self.entries[service, name]


@pytest.fixture
def vault(monkeypatch: pytest.MonkeyPatch) -> Vault:
    vault = Vault()
    monkeypatch.setattr(keyring, "get_password", vault.get)
    monkeypatch.setattr(keyring, "set_password", vault.set)
    monkeypatch.setattr(keyring, "delete_password", vault.delete)
    monkeypatch.setattr(keychain, "ENTRY_CHARACTERS", 640)
    return vault


async def test_a_microsoft_sign_in_fits_in_windows_credential_manager(vault: Vault) -> None:
    config = RedeemConfig(
        client_id="client",
        tenant="tenant",
        authority="https://login.example",
        origin="https://app.example",
        redirect_uri="https://app.example/back",
        scope="scope",
    )
    session = MicrosoftSession(
        refresh_token="r" * 1600,
        obtained_at="2026-12-28T10:00:00+00:00",
        config=config,
        access_token="a" * 2400,
    )
    await store_session(session)
    assert await load_session() == session


@pytest.mark.parametrize("secret", [LONG, "x" * 641, "\N{GRINNING FACE}" * 2000])
async def test_a_long_secret_comes_back_whole(vault: Vault, secret: str) -> None:
    await store_secret("microsoft", secret)
    assert await read_secret("microsoft") == secret
    assert len(vault.entries) > 2


async def test_a_short_secret_is_one_plain_entry(vault: Vault) -> None:
    await store_secret("jira", "x" * 640)
    assert vault.entries == {(SERVICE, "jira"): "x" * 640}
    assert await read_secret("jira") == "x" * 640
    assert await read_secret("bitbucket") is None


async def test_replacing_a_secret_leaves_nothing_of_the_old_one(vault: Vault) -> None:
    await store_secret("jira", "token")
    await store_secret("microsoft", LONG)
    first = set(vault.entries)
    await store_secret("microsoft", LONG[::-1])
    assert await read_secret("microsoft") == LONG[::-1]
    assert len(vault.entries) == len(first)
    assert set(vault.entries) & first == {(SERVICE, "jira"), (SERVICE, "microsoft")}
    await store_secret("microsoft", "short")
    assert vault.entries == {(SERVICE, "jira"): "token", (SERVICE, "microsoft"): "short"}


@pytest.mark.parametrize("writes", [0, 3, 8])  # The first part, a later one, the last entry.
async def test_a_failed_save_keeps_the_old_secret(vault: Vault, writes: int) -> None:
    await store_secret("microsoft", LONG)
    before = dict(vault.entries)
    vault.writes_left = writes
    with pytest.raises(KeychainError, match=r"Could not save 'microsoft' .*1783") as failed:
        await store_secret("microsoft", LONG[::-1])
    assert LONG[::-1][:20] not in str(failed.value)
    assert vault.entries == before
    assert await read_secret("microsoft") == LONG


async def test_a_secret_replaced_while_it_is_read_is_read_again(vault: Vault) -> None:
    await store_secret("microsoft", LONG)
    vault.before_part = lambda: keychain._save("microsoft", LONG[::-1])
    assert await read_secret("microsoft") == LONG[::-1]


async def test_a_secret_with_a_part_gone_is_not_there(vault: Vault) -> None:
    await store_secret("microsoft", LONG)
    del vault.entries[next(key for key in vault.entries if key[0].endswith("/2"))]
    assert await read_secret("microsoft") is None


async def test_an_old_part_that_stays_does_not_fail_the_save(
    vault: Vault, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(service: str, name: str) -> None:
        raise TooLongError(5, "CredDelete", "Access is denied")

    await store_secret("microsoft", LONG)
    monkeypatch.setattr(keyring, "delete_password", refuse)
    await store_secret("microsoft", LONG[::-1])
    assert await read_secret("microsoft") == LONG[::-1]


async def test_a_keychain_without_a_limit_gets_one_entry(
    vault: Vault, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(keychain, "ENTRY_CHARACTERS", None)
    monkeypatch.setattr(sys.modules[__name__], "WINDOWS_ENTRY_BYTES", 10**6)
    await store_secret("microsoft", LONG)
    assert vault.entries == {(SERVICE, "microsoft"): LONG}
    assert vault.reads == 0  # Reading first could make the macOS Keychain ask the user.
    assert await read_secret("microsoft") == LONG


async def test_an_unavailable_keychain_holds_nothing_and_says_why_it_cannot_save(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def locked(*_: str) -> None:
        raise keyring.errors.KeyringError("locked")

    monkeypatch.setattr(keyring, "get_password", locked)
    monkeypatch.setattr(keyring, "set_password", locked)
    assert await read_secret("jira") is None
    with pytest.raises(KeychainError, match="Could not save 'jira' in the system keychain: locked"):
        await store_secret("jira", "token")


@pytest.mark.skipif(sys.platform != "win32", reason="needs Windows Credential Manager")
async def test_the_real_windows_credential_manager(monkeypatch: pytest.MonkeyPatch) -> None:
    """The one test on the real store: its limit is the reason parts exist."""
    service = f"{SERVICE}-test-{uuid.uuid4().hex}"
    monkeypatch.setattr(keychain, "KEYRING_SERVICE", service)
    try:
        keyring.set_password(service, "probe", "x" * (WINDOWS_ENTRY_BYTES // 2))
        with pytest.raises(Exception, match="1783"):
            keyring.set_password(service, "probe", "x" * (WINDOWS_ENTRY_BYTES // 2 + 1))
        for secret in (LONG, LONG[::-1], "\N{GRINNING FACE}" * 2000, "short"):
            await store_secret("probe", secret)
            assert await read_secret("probe") == secret
    finally:
        with contextlib.suppress(keyring.errors.PasswordDeleteError):
            keyring.delete_password(service, "probe")
