# Copyright (c) 2023 Carter Lasalle
"""Guards shared by every test.

The suite must never send a real message or read a contributor's real
Messages or Contacts data. Individual tests mock what they exercise; these
fixtures make that the default, so a test that forgets fails loudly instead of
texting someone from the machine it runs on.
"""

import os

import pytest

import mac_messages_mcp.messages as messages


@pytest.fixture(autouse=True)
def _no_real_applescript(monkeypatch):
    """Fail any test that reaches Messages.app or Contacts.app for real."""

    def blocked(script, timeout=None):
        raise AssertionError(
            "A test tried to run real AppleScript. Patch "
            "mac_messages_mcp.messages.run_applescript in the test.\n" + str(script),
        )

    monkeypatch.setattr(messages, "run_applescript", blocked)


@pytest.fixture(autouse=True)
def _no_real_databases(monkeypatch, tmp_path):
    """Point chat.db and the AddressBook at nothing unless a test sets them up."""
    missing = tmp_path / "no-such-chat.db"
    monkeypatch.setattr(messages, "get_messages_db_path", lambda: str(missing))
    monkeypatch.setattr(
        messages,
        "_addressbook_db_paths",
        lambda: ([], str(tmp_path / "no-such-addressbook")),
    )
    # The contacts cache and person index are module state; start each test clean.
    monkeypatch.setattr(messages, "_CONTACTS_CACHE", None)
    monkeypatch.setattr(messages, "_LAST_CACHE_UPDATE", 0)
    monkeypatch.setattr(messages, "_PHONE_TO_DETAILS_MAP", {})
    monkeypatch.setattr(messages, "_KEY_TO_PERSON", {}, raising=False)
    monkeypatch.setattr(messages, "_PERSON_KEYS", {}, raising=False)


@pytest.fixture(autouse=True)
def _default_approval_settings():
    """Start and end every test the way the server ships.

    The server asks for approval itself and trusts nobody. A test that changes
    either setting through the environment or a ``configure_*`` call cannot
    leak it into the next test, where it would quietly switch approval off.
    """
    from mac_messages_mcp import server

    def reset():
        os.environ.pop(messages.APPROVAL_ENV, None)
        os.environ.pop(messages.TRUSTED_CONTACTS_ENV, None)
        server._approved_attachments.clear()
        server._sync_optional_tools()

    reset()
    yield
    reset()
