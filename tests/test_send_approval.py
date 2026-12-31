"""Who approves a send: this server, or the MCP client.

Sending broke for a whole deployment once without a test noticing. The server
began to require approval through MCP elicitation, and the client reached it
through a stdio-to-HTTP proxy that cannot carry elicitation, so every send was
refused. These tests pin both halves of the fix:

* by default the server still asks, and still refuses a client it cannot ask;
* with ``MAC_MESSAGES_APPROVAL=client`` a client that cannot be asked can
  send, because the operator said the client asks the human itself.

The end-to-end tests at the bottom drive the real server through a real MCP
client session, with and without elicitation support, so they fail if sending
through either kind of client stops working. AppleScript is always mocked;
nothing is sent.
"""

import asyncio
import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from mcp import types
from mcp.shared.memory import create_connected_server_and_client_session

from mac_messages_mcp.messages import (
    APPROVAL_CLIENT,
    APPROVAL_ELICIT,
    APPROVAL_ENV,
    approval_mode,
)
from mac_messages_mcp.server import (
    configure_approval,
    configure_read_only,
    mcp,
    run_server,
    scheduler,
    tool_schedule_message,
    tool_send_message,
)

RECIPIENT = "+15551234567"
FAR_FUTURE = "2099-01-01T00:00:00+00:00"


@pytest.fixture(autouse=True)
def isolated_messages_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / "Library" / "Messages").mkdir(parents=True)
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.delenv("MAC_MESSAGES_ATTACHMENT_DIRS", raising=False)
    monkeypatch.delenv("MAC_MESSAGES_READ_ONLY", raising=False)


@pytest.fixture
def client_approves(monkeypatch):
    """Run the server the way a proxied deployment is configured."""
    monkeypatch.setenv(APPROVAL_ENV, APPROVAL_CLIENT)


class _FakeContext:
    """A request context whose client answers, or cannot answer, elicitation."""

    def __init__(self, approval=None, error=None):
        self.approval = approval
        self.error = error
        self.elicited: str | None = None

    async def elicit(self, message, schema):
        self.elicited = message
        if self.error is not None:
            raise self.error
        return self.approval


def _cannot_ask():
    return _FakeContext(error=RuntimeError("no elicitation handler configured"))


def _accepts():
    return _FakeContext(
        SimpleNamespace(action="accept", data=SimpleNamespace(approve=True)),
    )


# ---------------------------------------------------------------------------
# The setting
# ---------------------------------------------------------------------------


def test_the_server_asks_by_default(monkeypatch):
    monkeypatch.delenv(APPROVAL_ENV, raising=False)

    assert approval_mode() == APPROVAL_ELICIT


@pytest.mark.parametrize("value", ["client", "CLIENT", "  Client  "])
def test_client_approval_is_switched_on_by_its_exact_name(monkeypatch, value):
    monkeypatch.setenv(APPROVAL_ENV, value)

    assert approval_mode() == APPROVAL_CLIENT


@pytest.mark.parametrize(
    "value",
    ["", "elicit", "clent", "clients", "1", "true", "yes", "on", "off", "none"],
)
def test_any_other_value_keeps_the_server_asking(monkeypatch, value):
    """A typo, or a guess such as "1" or "off", must not switch approval off."""
    monkeypatch.setenv(APPROVAL_ENV, value)

    assert approval_mode() == APPROVAL_ELICIT


def test_a_misspelt_setting_still_refuses_a_client_that_cannot_be_asked(monkeypatch):
    monkeypatch.setenv(APPROVAL_ENV, "cilent")
    ctx = _cannot_ask()
    with patch("mac_messages_mcp.server.send_message") as send:
        result = asyncio.run(
            tool_send_message(recipient=RECIPIENT, message="hi", ctx=ctx),
        )

    assert "nothing was sent" in result
    send.assert_not_called()


def test_configure_approval_sets_and_clears_the_mode(monkeypatch):
    monkeypatch.delenv(APPROVAL_ENV, raising=False)

    configure_approval(APPROVAL_CLIENT)
    assert approval_mode() == APPROVAL_CLIENT

    configure_approval(APPROVAL_ELICIT)
    assert approval_mode() == APPROVAL_ELICIT


def test_run_server_flag_leaves_approval_to_the_client(monkeypatch):
    monkeypatch.delenv(APPROVAL_ENV, raising=False)
    seen: list[str] = []

    with patch(
        "mac_messages_mcp.server.mcp.run",
        side_effect=lambda: seen.append(approval_mode()),
    ):
        run_server(["--approval", "client"])

    assert seen == [APPROVAL_CLIENT]
    # monkeypatch.delenv recorded the variable, so it is removed again on teardown.


def test_run_server_without_the_flag_keeps_the_server_asking(monkeypatch):
    monkeypatch.delenv(APPROVAL_ENV, raising=False)
    seen: list[str] = []

    with patch(
        "mac_messages_mcp.server.mcp.run",
        side_effect=lambda: seen.append(approval_mode()),
    ):
        run_server([])

    assert seen == [APPROVAL_ELICIT]


def test_run_server_rejects_an_unknown_approval_mode():
    with patch("mac_messages_mcp.server.mcp.run") as run:
        with pytest.raises(SystemExit):
            run_server(["--approval", "nobody"])

    run.assert_not_called()


def test_start_up_log_says_when_the_server_will_not_ask(client_approves, caplog):
    with patch("mac_messages_mcp.server.mcp.run"):
        with caplog.at_level(logging.INFO, logger="mac_messages_mcp"):
            run_server([])

    assert "left to the MCP client" in caplog.text


def test_start_up_log_flags_a_value_it_ignored(monkeypatch, caplog):
    monkeypatch.setenv(APPROVAL_ENV, "cilent")
    with patch("mac_messages_mcp.server.mcp.run"):
        with caplog.at_level(logging.INFO, logger="mac_messages_mcp"):
            run_server([])

    assert "Ignoring MAC_MESSAGES_APPROVAL='cilent'" in caplog.text
    assert "asks through MCP elicitation" in caplog.text


# ---------------------------------------------------------------------------
# Sending when the client approves
# ---------------------------------------------------------------------------


def test_client_approval_sends_through_a_client_that_cannot_be_asked(
    client_approves,
):
    """The regression: a proxied client must be able to send again."""
    ctx = _cannot_ask()
    with patch("mac_messages_mcp.server.send_message", return_value="SENT") as send:
        result = asyncio.run(
            tool_send_message(recipient=RECIPIENT, message="hi", ctx=ctx),
        )

    assert "SENT" in result
    assert ctx.elicited is None, "the server must not ask in client mode"
    send.assert_called_once()
    assert send.call_args.kwargs["recipient"] == RECIPIENT
    assert send.call_args.kwargs["message"] == "hi"


def test_client_approval_sends_without_a_request_context(client_approves):
    with patch("mac_messages_mcp.server.send_message", return_value="SENT") as send:
        result = asyncio.run(tool_send_message(recipient=RECIPIENT, message="hi"))

    assert "SENT" in result
    send.assert_called_once()


def test_client_approval_does_not_depend_on_the_confirm_argument(client_approves):
    """The agent's own confirm flag was never approval, so it changes nothing."""
    with patch("mac_messages_mcp.server.send_message", return_value="SENT") as send:
        result = asyncio.run(
            tool_send_message(recipient=RECIPIENT, message="hi", confirm=False),
        )

    assert "SENT" in result
    send.assert_called_once()


def test_client_approval_does_not_ask_a_client_that_could_answer(client_approves):
    ctx = _accepts()
    with patch("mac_messages_mcp.server.send_message", return_value="SENT") as send:
        asyncio.run(tool_send_message(recipient=RECIPIENT, message="hi", ctx=ctx))

    assert ctx.elicited is None
    send.assert_called_once()


def test_client_approval_still_honours_read_only(client_approves):
    configure_read_only(True)
    try:
        with patch("mac_messages_mcp.server.send_message") as send:
            result = asyncio.run(
                tool_send_message(recipient=RECIPIENT, message="hi"),
            )
    finally:
        configure_read_only(False)

    assert "read-only" in result
    send.assert_not_called()


def test_client_approval_still_blocks_attachments_outside_the_allowlist(
    client_approves,
    tmp_path,
):
    """Leaving approval to the client must not reopen file exfiltration."""
    secret = tmp_path / "id_ed25519"
    secret.write_text("private key")
    with patch("mac_messages_mcp.server.send_message") as send:
        result = asyncio.run(
            tool_send_message(
                recipient=RECIPIENT,
                message="hi",
                attachment_paths=[str(secret)],
            ),
        )

    assert result.startswith("Error")
    send.assert_not_called()


def test_client_approval_schedules_through_a_client_that_cannot_be_asked(
    client_approves,
):
    ctx = _cannot_ask()
    try:
        result = asyncio.run(
            tool_schedule_message(
                recipient=RECIPIENT,
                message="later",
                send_at=FAR_FUTURE,
                ctx=ctx,
            ),
        )
        pending = [job for job in scheduler.list() if job.status == "pending"]
    finally:
        scheduler.stop()

    assert "Scheduled msg-" in result
    assert ctx.elicited is None
    assert len(pending) == 1
    assert pending[0].recipient == RECIPIENT


# ---------------------------------------------------------------------------
# The default is unchanged
# ---------------------------------------------------------------------------


def test_by_default_a_client_that_cannot_be_asked_is_refused():
    ctx = _cannot_ask()
    with patch("mac_messages_mcp.server.send_message") as send:
        result = asyncio.run(
            tool_send_message(recipient=RECIPIENT, message="hi", ctx=ctx),
        )

    assert "could not ask the user to confirm" in result
    assert "nothing was sent" in result
    assert ctx.elicited is not None
    send.assert_not_called()


def test_by_default_scheduling_through_such_a_client_is_refused():
    ctx = _cannot_ask()
    with patch("mac_messages_mcp.server.scheduler.schedule") as schedule:
        result = asyncio.run(
            tool_schedule_message(
                recipient=RECIPIENT,
                message="later",
                send_at=FAR_FUTURE,
                ctx=ctx,
            ),
        )

    assert "nothing was scheduled" in result
    schedule.assert_not_called()


def test_the_way_out_is_told_to_the_operator_and_not_to_the_agent(caplog):
    """The log names the setting; the tool result, which the agent reads, does not."""
    ctx = _cannot_ask()
    with patch("mac_messages_mcp.server.send_message"):
        with caplog.at_level(logging.WARNING, logger="mac_messages_mcp"):
            result = asyncio.run(
                tool_send_message(recipient=RECIPIENT, message="hi", ctx=ctx),
            )

    assert f"{APPROVAL_ENV}={APPROVAL_CLIENT}" in caplog.text
    assert APPROVAL_ENV not in result


# ---------------------------------------------------------------------------
# End to end: the real server behind a real MCP client session
# ---------------------------------------------------------------------------


async def _approve_everything(context, params):
    return types.ElicitResult(action="accept", content={"approve": True})


async def _decline_everything(context, params):
    return types.ElicitResult(action="decline")


def _call_send_tool(elicitation_callback=None) -> str:
    """Call tool_send_message through a real client session and return its text.

    With no callback the client does not support elicitation, which is how the
    server sees a client behind a stdio-to-HTTP proxy.
    """

    async def scenario() -> str:
        async with create_connected_server_and_client_session(
            mcp,
            elicitation_callback=elicitation_callback,
        ) as session:
            result = await session.call_tool(
                "tool_send_message",
                {"recipient": RECIPIENT, "message": "hello from the test"},
            )
            return "\n".join(
                block.text for block in result.content if hasattr(block, "text")
            )

    return asyncio.run(scenario())


def test_end_to_end_a_client_without_elicitation_sends_when_the_client_approves(
    client_approves,
):
    """The deployment that broke: no elicitation, operator opted in, send works."""
    with patch("mac_messages_mcp.server.send_message", return_value="SENT") as send:
        text = _call_send_tool()

    assert "SENT" in text
    send.assert_called_once()
    assert send.call_args.kwargs["recipient"] == RECIPIENT
    assert send.call_args.kwargs["message"] == "hello from the test"


def test_end_to_end_a_client_without_elicitation_is_refused_by_default():
    with patch("mac_messages_mcp.server.send_message") as send:
        text = _call_send_tool()

    assert "could not ask the user to confirm" in text
    assert "nothing was sent" in text
    send.assert_not_called()


def test_end_to_end_a_client_with_elicitation_sends_after_the_human_accepts():
    with patch("mac_messages_mcp.server.send_message", return_value="SENT") as send:
        text = _call_send_tool(_approve_everything)

    assert "SENT" in text
    send.assert_called_once()


def test_end_to_end_a_client_with_elicitation_does_not_send_after_a_decline():
    with patch("mac_messages_mcp.server.send_message") as send:
        text = _call_send_tool(_decline_everything)

    assert "cancelled" in text.lower()
    send.assert_not_called()


def test_the_send_tool_is_offered_in_both_modes(monkeypatch):
    for mode in (APPROVAL_ELICIT, APPROVAL_CLIENT):
        monkeypatch.setenv(APPROVAL_ENV, mode)
        names = {tool.name for tool in asyncio.run(mcp.list_tools())}
        assert "tool_send_message" in names
        assert "tool_schedule_message" in names
