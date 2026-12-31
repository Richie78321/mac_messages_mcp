# Copyright (c) 2023 Carter Lasalle
"""Core functionality for interacting with macOS Messages app."""

import base64
import difflib
import logging
import operator
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import time
import urllib.parse
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from mcp.server.fastmcp import Image
from thefuzz import fuzz

from . import decoder
from .phone import (
    canonical_handle,
    contact_key,
    digits_only,
    get_default_region,
    handle_variants,
    is_email_handle,
    lookup_keys,
    to_dialable_e164,
)
from .untrusted import (
    bound_untrusted_output,
    fit_untrusted_text,
    neutralize_untrusted_text,
)

logger = logging.getLogger(__name__)

_APPLESCRIPT_TIMEOUT_SECONDS = 30

# Process-level security switches. Read dynamically so CLI flags, tests, and
# the scheduler all observe the same policy.
READ_ONLY_ENV = "MAC_MESSAGES_READ_ONLY"
ATTACHMENT_DIRS_ENV = "MAC_MESSAGES_ATTACHMENT_DIRS"
ATTACHMENT_PARSING_ENV = "MAC_MESSAGES_ALLOW_ATTACHMENT_PARSING"
MARK_READ_ENV = "MAC_MESSAGES_ALLOW_MARK_READ"
APPROVAL_ENV = "MAC_MESSAGES_APPROVAL"
APPROVAL_ELICIT = "elicit"
APPROVAL_CLIENT = "client"
TRUSTED_CONTACTS_ENV = "MAC_MESSAGES_TRUSTED_CONTACTS"


def _env_flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


def is_read_only() -> bool:
    """Return True when sending and contact creation are disabled."""
    return _env_flag(READ_ONLY_ENV)


def mark_read_allowed() -> bool:
    """Return True only when marking conversations read/unread was enabled."""
    return _env_flag(MARK_READ_ENV)


def approval_mode() -> str:
    """Return who asks the human for approval: this server or the MCP client.

    Sends, scheduled sends, and opening a file from a sender who is not trusted
    all need a human to say yes. "elicit", the default, has the server ask
    through MCP elicitation and refuse when it cannot. "client" leaves the
    asking to the MCP client's own tool-call approval, for clients and proxies
    that cannot carry elicitation. Any other value counts as "elicit", so a
    typo never switches approval off.
    """
    value = os.environ.get(APPROVAL_ENV, "").strip().lower()
    if value == APPROVAL_CLIENT:
        return APPROVAL_CLIENT
    return APPROVAL_ELICIT


_EMAIL_ADDRESS_RE = re.compile(r"[^@\s,;<>]+@[^@\s,;<>]+\.[^@\s,;<>]+")


def normalize_contact_address(value: str | None) -> str | None:
    """Return one exact, comparable address: an E.164 number or an email.

    Returns None for anything else, a contact name, a ``contact:N`` selector,
    and a chat ID among them, so trust is only ever decided on the address a
    message is actually sent to or came from.
    """
    text = str(value or "").strip()
    if not text:
        return None
    if "@" in text:
        return text.lower() if _EMAIL_ADDRESS_RE.fullmatch(text) else None
    if _looks_like_phone_input(text):
        return _format_phone_for_messages(text) or None
    return None


def _trusted_contact_entries() -> tuple[frozenset[str], tuple[str, ...]]:
    """Parse the operator's trusted-contacts list into addresses and rejects."""
    raw = os.environ.get(TRUSTED_CONTACTS_ENV, "")
    trusted: set[str] = set()
    rejected: list[str] = []
    for entry in re.split(r"[,;\n]", raw):
        if not entry.strip():
            continue
        address = normalize_contact_address(entry)
        if address is None:
            rejected.append(entry.strip())
        else:
            trusted.add(address)
    return frozenset(trusted), tuple(rejected)


def trusted_contacts() -> frozenset[str]:
    """Return the addresses the operator trusts, as exact numbers and emails.

    The list comes only from the server's own configuration
    (``MAC_MESSAGES_TRUSTED_CONTACTS``, separated by commas, semicolons, or
    newlines). No tool can change it, so an agent cannot add to it. Text-only
    messages to these addresses are sent without asking, and files they sent
    are opened without asking. Entries that are not a usable phone number or
    email are left out rather than guessed at.
    """
    return _trusted_contact_entries()[0]


def rejected_trusted_contact_entries() -> tuple[str, ...]:
    """Return list entries that were ignored because they are not an address."""
    return _trusted_contact_entries()[1]


def is_trusted_contact(address: str | None) -> bool:
    """Whether this exact phone number or email is on the trusted list."""
    normalized = normalize_contact_address(address)
    return normalized is not None and normalized in trusted_contacts()


_GROUP_CHAT_SERVICES = frozenset({"imessage", "sms", "rcs", "any"})
_CHAT_IDENTIFIER_RE = re.compile(r"[A-Za-z0-9._@+-]+")


def _group_chat_identifier(chat_id: str | None) -> str | None:
    """Return the ``chat_identifier`` inside a group chat ID, or None if malformed.

    Accepts the bare identifier (``chat123``) and the guid form Messages uses
    (``iMessage;+;chat123``). Anything else is refused, so the chat whose
    members are checked is the chat the message is sent to.
    """
    text = str(chat_id or "").strip()
    parts = text.split(";")
    if len(parts) == 3:
        service, marker, identifier = parts
        if service.lower() not in _GROUP_CHAT_SERVICES or marker not in {"+", "-"}:
            return None
    elif len(parts) == 1:
        identifier = parts[0]
    else:
        return None
    return identifier if _CHAT_IDENTIFIER_RE.fullmatch(identifier) else None


def group_chat_trust(chat_id: str | None) -> tuple[bool, str]:
    """Whether every member of this group chat is on the trusted list.

    Returns ``(True, "")`` only when the chat is found, its members can be
    read, and each member's address is trusted. Otherwise ``(False, reason)``;
    any doubt, a lookup error included, reads as not trusted.
    """
    identifier = _group_chat_identifier(chat_id)
    if identifier is None:
        return False, "that is not a group chat ID"
    rows = query_messages_db(
        "SELECT ROWID AS chat_row_id FROM chat WHERE chat_identifier = ? "
        "ORDER BY ROWID",
        (identifier,),
    )
    if not rows or "error" in rows[0]:
        return False, "that group chat was not found"
    rowids = [
        rowid
        for row in rows
        if (rowid := _int_or_none(row.get("chat_row_id"))) is not None
    ]
    members = {
        handle for handles in _group_participants(rowids).values() for handle in handles
    }
    if not members:
        return False, "the members of that group chat could not be read"
    outsiders = sorted(m for m in members if not is_trusted_contact(m))
    if outsiders:
        return False, (
            f"{len(outsiders)} of its {len(members)} member(s) are not on the "
            "trusted-contacts list: " + ", ".join(outsiders[:5])
        )
    return True, ""


def attachment_parsing_allowed() -> bool:
    """Return True only when in-process attachment decoding was enabled."""
    return _env_flag(ATTACHMENT_PARSING_ENV)


def _allowed_attachment_roots() -> tuple[Path, ...]:
    """Return the resolved directories configured as the attachment allowlist.

    An unset or empty ``MAC_MESSAGES_ATTACHMENT_DIRS`` means attachments are
    disabled; invalid or non-directory entries are ignored (fail closed).
    """
    configured = os.environ.get(ATTACHMENT_DIRS_ENV, "")
    roots: list[Path] = []
    for raw in configured.split(os.pathsep):
        entry = raw.strip()
        if not entry:
            continue
        try:
            root = Path(entry).expanduser().resolve(strict=True)
        except (OSError, RuntimeError):
            continue
        if root.is_dir():
            roots.append(root)
    return tuple(roots)


def _attachment_denied_reason(
    raw_path: Path,
    resolved_path: Path,
    home: Path,
) -> str | None:
    """Return why a path is always denied, or None when not on the deny list."""
    try:
        home = home.resolve(strict=False)
    except (OSError, RuntimeError):
        pass
    for label, denied_root in (
        ("~/.ssh", home / ".ssh"),
        ("~/Library", home / "Library"),
    ):
        try:
            denied = denied_root.resolve(strict=False)
        except (OSError, RuntimeError):
            denied = denied_root
        for candidate in (raw_path, resolved_path):
            if candidate == denied or candidate.is_relative_to(denied):
                return f"paths under {label} are never allowed"
    for candidate in (raw_path, resolved_path):
        if candidate.is_relative_to(home):
            relative = candidate.relative_to(home)
            if any(part.startswith(".") for part in relative.parts):
                return "hidden files and directories (dotfiles) are never allowed"
    return None


def _has_hidden_relative_component(path: Path, root: Path) -> bool:
    """Return True when any component below an allowed root is a dotfile/dir."""
    if not path.is_relative_to(root):
        return False
    relative = path.relative_to(root)
    return any(part.startswith(".") for part in relative.parts)


_FULL_DISK_ACCESS_HINT = (
    "PLEASE TELL THE USER TO GRANT FULL DISK ACCESS TO THE TERMINAL "
    "APPLICATION(CURSOR, TERMINAL, CLAUDE, ETC.) AND RESTART THE "
    "APPLICATION. DO NOT RETRY UNTIL NEXT MESSAGE."
)


def _connect_sqlite_readonly(path: str) -> sqlite3.Connection:
    """Open a local SQLite database without write, journal, or creation access."""
    uri = f"{Path(path).expanduser().resolve().as_uri()}?mode=ro"
    connection = sqlite3.connect(uri, uri=True)
    connection.execute("PRAGMA query_only = ON")
    return connection


def run_applescript(script: str, timeout: float = _APPLESCRIPT_TIMEOUT_SECONDS) -> str:
    """Run an AppleScript and return the result."""
    proc = subprocess.Popen(
        ["osascript", "-e", script],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    with proc:
        try:
            out, err = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
            return f"Error: AppleScript timed out after {timeout:g} seconds"
    if proc.returncode != 0:
        return f"Error: {err.decode('utf-8')}"
    return out.decode("utf-8").strip()


def escape_applescript(value: str | None) -> str:
    """Escape a string for safe interpolation into an AppleScript double-quoted string.

    Escapes backslashes first (so subsequent escapes aren't double-escaped), then
    double quotes, then control characters that would otherwise terminate the
    AppleScript string literal or break the script (newlines, carriage returns,
    tabs). Also handles Unicode line/paragraph separators (U+2028 / U+2029),
    which AppleScript treats as line terminators.
    """
    if value is None:
        return ""
    return (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\r\n", "\\n")
        .replace("\r", "\\n")
        .replace("\n", "\\n")
        .replace("\t", "\\t")
        .replace("\u2028", "\\n")
        .replace("\u2029", "\\n")
    )


def _chat_mapping_rows(cursor: sqlite3.Cursor) -> list[tuple[str, str]]:
    """Fetch (room_name, display_name) pairs, tolerating schemas without style."""
    try:
        cursor.execute("SELECT room_name, display_name FROM chat WHERE style = 43")
    except sqlite3.OperationalError:
        # Schema without style (older DBs / minimal test fixtures).
        cursor.execute("SELECT room_name, display_name FROM chat")
    return cursor.fetchall()


def get_chat_mapping() -> dict[str, str]:
    """Get mapping from room_name to display_name for group chats (style 43).

    1:1 and business chats (style 45) carry a display_name too, but prefixing
    their messages with it misattributes the thread (e.g. "[Poke] You:").
    Only group chats get the "[Name]" prefix.

    Returns an empty dict if the database is inaccessible or locked.
    """
    conn = None
    try:
        conn = _connect_sqlite_readonly(get_messages_db_path())
        cursor = conn.cursor()
        result_set = _chat_mapping_rows(cursor)
    except (sqlite3.Error, OSError) as e:
        logger.warning("Error reading chat mapping: %s", e)
        return {}
    else:
        return dict(result_set)
    finally:
        if conn:
            conn.close()


def extract_body_from_attributed(attributed_body: bytes | None) -> str | None:
    """Extract message content from attributedBody binary data, or None.

    The typedstream layout the decoder walks is documented on
    ``_decode_attributed_body``.
    """
    try:
        return _decode_attributed_body(attributed_body)
    except (AttributeError, IndexError, TypeError, ValueError):
        return None


def _decode_attributed_body(attributed_body: bytes | None) -> str | None:
    r"""Decode the UTF-8 text out of an Apple typedstream blob.

    The attributedBody column contains an Apple typedstream blob
    (NSArchiver serialization of NSMutableAttributedString).  The string
    content is stored after the first ``NSString`` class marker followed
    by a 5-byte header (``\x01 <byte> \x84 \x01 +``) and a
    variable-length integer encoding the byte length of the UTF-8 text.

    Length encoding (first byte after the header):
        < 0x80  — the byte *is* the length.
        0x81    — next 2 bytes (little-endian) are the length.
        0x82    — next 3 bytes (little-endian) are the length.
        0x83    — next 4 bytes (little-endian) are the length.
    """
    if attributed_body is None:
        return None

    # Locate the first NSString class reference in the blob.
    marker = b"NSString"
    idx = attributed_body.find(marker)
    if idx < 0:
        return None

    # Skip past: NSString (8) + \x01 + <byte> + \x84 + \x01 + '+' = 5 bytes
    pos = idx + len(marker) + 5

    if pos >= len(attributed_body):
        return None

    # Read the variable-length integer for the text byte count.
    length_byte = attributed_body[pos]
    pos += 1

    if length_byte < 0x80:
        text_length = length_byte
    elif length_byte == 0x81:
        if pos + 2 > len(attributed_body):
            return None
        text_length = attributed_body[pos] | (attributed_body[pos + 1] << 8)
        pos += 2
    elif length_byte == 0x82:
        if pos + 3 > len(attributed_body):
            return None
        text_length = (
            attributed_body[pos]
            | (attributed_body[pos + 1] << 8)
            | (attributed_body[pos + 2] << 16)
        )
        pos += 3
    elif length_byte == 0x83:
        if pos + 4 > len(attributed_body):
            return None
        text_length = (
            attributed_body[pos]
            | (attributed_body[pos + 1] << 8)
            | (attributed_body[pos + 2] << 16)
            | (attributed_body[pos + 3] << 24)
        )
        pos += 4
    else:
        return None

    if pos + text_length > len(attributed_body):
        return None

    return attributed_body[pos : pos + text_length].decode(
        "utf-8",
        errors="replace",
    )


def _is_attachment_placeholder_body(body: str | None) -> bool:
    """Return True when a decoded body is only U+FFFD replacement characters.

    Attachment/button messages store no readable string in text or
    attributedBody; the typedstream decode yields replacement chars that are
    truthy but carry no content. Render those as [attachment] instead.
    """
    if not body:
        return False
    stripped = body.strip()
    return bool(stripped) and all(ch == "\ufffd" for ch in stripped)


def get_messages_db_path() -> str:
    """Get the path to the Messages database."""
    # Resolve through os.path.expanduser rather than Path("~").expanduser():
    # pathlib only routes bare "~" through os.path from 3.12 on; on 3.10/3.11
    # it reads $HOME itself, so the documented expanduser seam (and any HOME
    # override hook) has no effect.
    return str(Path(os.path.expanduser("~")) / "Library/Messages/chat.db")


def query_messages_db(query: str, params: tuple = ()) -> list[dict[str, Any]]:
    """Query the Messages database and return results as a list of dictionaries."""
    db_path = get_messages_db_path()

    # Check if the database file exists and is accessible
    if not Path(db_path).exists():
        return [{"error": f"Messages database not found at {db_path}"}]

    # Try to connect to the database
    try:
        conn = _connect_sqlite_readonly(db_path)
    except (sqlite3.Error, OSError) as e:
        return [
            {
                "error": (
                    "Cannot access Messages database. Please grant Full Disk "
                    "Access permission to your terminal application in System "
                    "Preferences > Security & Privacy > Privacy > Full Disk "
                    f"Access. Error: {e!s} {_FULL_DISK_ACCESS_HINT}"
                ),
            },
        ]

    try:
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        cursor.execute(query, params)
        results = [dict(row) for row in cursor.fetchall()]
    except (sqlite3.Error, ValueError, TypeError) as e:
        return [{"error": str(e)}]
    conn.close()
    return results


def normalize_phone_number(phone: str) -> str:
    """Normalize a phone number by removing all non-digit characters."""
    return digits_only(phone)


def _format_phone_for_messages(phone: str) -> str:
    """Return the phone number format Messages resolves most reliably.

    National-format numbers are expanded using the region this Mac is
    configured for, so ``06 39 98 00 01`` becomes ``+33639980001`` in France
    and ``(555) 555-0142`` becomes ``+15555550142`` in the United States.
    Returns an empty string when the input is not a usable phone number.

    Numbers that are only dialable from inside their own local area, a
    seven-digit NANP local among them, are refused rather than expanded, so a
    half-typed number is reported back to the caller instead of being handed
    to Messages.app. That test comes from the numbering plan, not from a digit
    count, which is why an eight-digit Norwegian number is accepted.
    """
    return to_dialable_e164(phone) or ""


def _looks_like_phone_input(value: str) -> bool:
    """Return True when the input is a phone number, not a contact name.

    Accepts the separators people actually type, including the dots used in
    French national notation (``05.39.98.00.03``).
    """
    return bool(value) and all(c.isdigit() or c in "+-. ()" for c in value)


# Global cache for contacts map
_CONTACTS_CACHE = None
_LAST_CACHE_UPDATE = 0
_CACHE_TTL_S = 300  # 5 minutes in seconds

# Inclusive (start, end) code-point ranges for characters stripped as emoji.
# Kept as ordinal comparisons so CodeQL py/overly-large-range does not treat
# supplementary-plane regex ranges as overlapping U+FFFD, and so the old
# catch-all U+24C2-U+1F251 span cannot swallow CJK and other non-emoji text.
_EMOJI_ORDINAL_RANGES = (
    (0x1F600, 0x1F64F),  # emoticons
    (0x1F300, 0x1F5FF),  # symbols & pictographs
    (0x1F680, 0x1F6FF),  # transport & map symbols
    (0x1F700, 0x1F77F),  # alchemical symbols
    (0x1F780, 0x1F7FF),  # geometric shapes extended
    (0x1F800, 0x1F8FF),  # supplemental arrows-C
    (0x1F900, 0x1F9FF),  # supplemental symbols and pictographs
    (0x1FA00, 0x1FA6F),  # chess symbols
    (0x1FA70, 0x1FAFF),  # symbols and pictographs extended-A
    (0x2702, 0x27B0),  # dingbats
    (0x2600, 0x26FF),  # miscellaneous symbols (☀, ⚡, ♥, …)
    (0x24C2, 0x24C2),  # circled M
    (0x1F170, 0x1F251),  # enclosed alphanumeric supplement through 🉑
)


def _is_emoji_codepoint(codepoint: int) -> bool:
    return any(start <= codepoint <= end for start, end in _EMOJI_ORDINAL_RANGES)


def _strip_emoji(text: str) -> str:
    return "".join(ch for ch in text if not _is_emoji_codepoint(ord(ch)))


_MAX_MESSAGE_BODY_CHARS = 4_000

# Upper bound for one paginated read. Bounds how much an agent can pull into
# context in a single call; callers page further back with `offset`.
_MAX_MESSAGE_LIMIT = 1_000

# Apple's `message.associated_message_type` codes -> tapback names. The 2000
# range adds a reaction to the referenced message; the 3000 range removes one.
_TAPBACK_LABELS: dict[int, str] = {
    2000: "loved",
    2001: "liked",
    2002: "disliked",
    2003: "laughed",
    2004: "emphasized",
    2005: "questioned",
    3000: "removed loved",
    3001: "removed liked",
    3002: "removed disliked",
    3003: "removed laughed",
    3004: "removed emphasized",
    3005: "removed questioned",
}


def _parse_iso_date(value: str) -> datetime | None:
    """Parse an inclusive "YYYY-MM-DD" UTC day, or return None."""
    try:
        return datetime.strptime(value, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _date_range_clauses(
    start_date: str | None,
    end_date: str | None,
) -> tuple[list[str], list[str], str | None]:
    """Build Apple-ns date-range SQL clauses for a message query.

    Returns ``(clauses, params, error)``. Both bounds are inclusive UTC days
    written "YYYY-MM-DD"; the end bound is exclusive at the following midnight.
    Timestamps are string-bound so a seconds-format row cannot overflow SQLite's
    integer comparison.
    """
    clauses: list[str] = []
    params: list[str] = []
    if start_date:
        parsed = _parse_iso_date(start_date)
        if parsed is None:
            return (
                [],
                [],
                f"Error: start_date must be YYYY-MM-DD, got '{start_date}'.",
            )
        clauses.append("CAST(m.date AS TEXT) >= ?")
        params.append(str(_to_apple_ns(parsed)))
    if end_date:
        parsed = _parse_iso_date(end_date)
        if parsed is None:
            return (
                [],
                [],
                f"Error: end_date must be YYYY-MM-DD, got '{end_date}'.",
            )
        clauses.append("CAST(m.date AS TEXT) < ?")
        params.append(str(_to_apple_ns(parsed + timedelta(days=1))))
    return clauses, params, None


def _message_metadata_tags(row: dict[str, Any]) -> str:
    """Compact per-message annotations: service, read state, tapback, reply.

    Only keys present in ``row`` are rendered, so a row from an older chat.db
    schema (or a fixture that predates these columns) renders exactly as it did
    before: no tag, no change.
    """
    tags: list[str] = []
    service = row.get("service")
    if service:
        tags.append(neutralize_untrusted_text(str(service)))
    if row.get("is_from_me"):
        if row.get("is_sent") and row.get("is_delivered") is not None:
            if not row.get("is_delivered"):
                tags.append("not delivered")
    elif row.get("is_read") is not None and not row.get("is_read"):
        tags.append("unread")
    associated = row.get("associated_message_type")
    if associated:
        try:
            label = _TAPBACK_LABELS.get(int(associated), f"reaction {associated}")
        except (TypeError, ValueError):
            label = f"reaction {associated}"
        tags.append(f"tapback: {neutralize_untrusted_text(label)}")
    if row.get("thread_originator_guid"):
        tags.append("reply")
    if not tags:
        return ""
    return " [" + "] [".join(tags) + "]"


def _clean_text(text: str, *, strip_punctuation: bool = False) -> str:
    """Remove emoji and normalise whitespace.

    Args:
        text: The string to clean.
        strip_punctuation: If True, also remove all characters that are not
            alphanumeric, whitespace, apostrophes, or hyphens (used for
            contact-name matching).

    """
    text = _strip_emoji(text)
    if strip_punctuation:
        text = re.sub(r"[^\w\s\'\-]", "", text, flags=re.UNICODE)
    return re.sub(r"\s+", " ", text).strip()


def _sanitize_message_body(text: str, max_chars: int = _MAX_MESSAGE_BODY_CHARS) -> str:
    """Defense-in-depth field sanitizer for message bodies.

    The MCP security boundary is ``present_untrusted_output`` /
    ``bound_untrusted_output``. This helper still serializes a single body so
    a missed interpolation is less likely to introduce a structural line.
    """
    return neutralize_untrusted_text(text, max_chars=max_chars)


def clean_name(name: str) -> str:
    """Clean a name by removing emojis, punctuation, and extra whitespace."""
    return _clean_text(name, strip_punctuation=True)


def fuzzy_match(
    query: str,
    candidates: list[tuple[str, Any]],
    threshold: float = 0.6,
) -> list[tuple[str, Any, float]]:
    """Find fuzzy matches between query and a list of candidates.

    Matches use token-based scoring to properly handle first name searches:
    - Exact token match (e.g., "alex" matches first name "Alex") scores 0.95
    - Query as prefix of token scores 0.85
    - Token as prefix of query scores 0.80
    - Fuzzy match on individual tokens uses best token score

    Args:
        query: The search string
        candidates: List of (name, value) tuples to search through
        threshold: Minimum similarity score (0-1) to consider a match

    Returns:
        List of (name, value, score) tuples for matches, sorted by score

    """
    query = clean_name(query).lower()
    if not query:
        return []

    results: list[tuple[str, Any, float]] = []

    for name, value in candidates:
        clean_candidate = clean_name(name).lower()

        # Try exact full match first (case insensitive)
        if query == clean_candidate:
            results.append((name, value, 1.0))
            continue

        # Token-based matching: split candidate into words/tokens
        tokens = clean_candidate.split()
        best_token_score = 0.0

        for token in tokens:
            # Exact token match (e.g., query "alex" matches token "alex")
            if query == token:
                best_token_score = max(best_token_score, 0.95)
            # Query is prefix of token (e.g., "ale" matches "alex")
            elif token.startswith(query):
                # Score based on how much of the token is matched
                prefix_score = 0.85 * (len(query) / len(token))
                best_token_score = max(best_token_score, prefix_score)
            # Token is prefix of query (e.g., "alex" when searching "alexis")
            elif query.startswith(token):
                prefix_score = 0.80 * (len(token) / len(query))
                best_token_score = max(best_token_score, prefix_score)
            else:
                # Fuzzy match on individual token
                token_score = difflib.SequenceMatcher(None, query, token).ratio()
                best_token_score = max(best_token_score, token_score)

        # Also try matching query against full name for multi-word queries
        if " " in query or best_token_score < threshold:
            full_score = difflib.SequenceMatcher(None, query, clean_candidate).ratio()
            best_token_score = max(best_token_score, full_score)

        if best_token_score >= threshold:
            results.append((name, value, best_token_score))

    # Sort results by score (highest first)
    return sorted(results, key=operator.itemgetter(2), reverse=True)


def _query_one_addressbook_db(
    db_path: str,
    query: str,
    params: tuple,
) -> list[dict[str, Any]] | None:
    """Run query against one AddressBook copy, or None when it is unreadable."""
    try:
        conn = _connect_sqlite_readonly(db_path)
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        cursor.execute(query, params)
        results = [dict(row) for row in cursor.fetchall()]
    except (sqlite3.Error, ValueError, TypeError) as e:
        # If we can't access this one, try the next database
        logger.warning("Cannot access %s: %s", db_path, e)
        return None
    conn.close()
    return results


def _addressbook_db_paths() -> tuple[list[str], str]:
    """Return AddressBook database paths plus the sources glob for messages.

    Checks both the top-level DB and source-specific DBs (iCloud, Google,
    Exchange, etc.).
    """
    home_dir = Path("~").expanduser()
    sources_dir = home_dir / "Library/Application Support/AddressBook/Sources"
    toplevel_path = (
        home_dir / "Library/Application Support/AddressBook/AddressBook-v22.abcddb"
    )
    db_paths = [str(path) for path in sources_dir.glob("*/AddressBook-v22.abcddb")]
    if toplevel_path.exists():
        db_paths.append(str(toplevel_path))
    return db_paths, f"{sources_dir}/*/AddressBook-v22.abcddb"


def query_addressbook_db(query: str, params: tuple = ()) -> list[dict[str, Any]]:
    """Query the AddressBook database and return results as a list of dictionaries."""
    # Find the AddressBook database paths.
    db_paths, sources_pattern = _addressbook_db_paths()
    if not db_paths:
        return [
            {
                "error": (
                    "AddressBook database not found at "
                    f"{sources_pattern} {_FULL_DISK_ACCESS_HINT}"
                ),
            },
        ]

    # Try each database path until one works
    all_results: list[dict[str, Any]] = []
    for source_index, db_path in enumerate(db_paths):
        results = _query_one_addressbook_db(db_path, query, params)
        if results is not None:
            # Record ids (Z_PK) are only unique inside one AddressBook copy, so
            # remember which copy a row came from.
            for row in results:
                row.setdefault("_source", source_index)
            all_results.extend(results)

    if not all_results:
        return [
            {
                "error": (
                    "Could not access any AddressBook databases. Please grant "
                    f"Full Disk Access permission. {_FULL_DISK_ACCESS_HINT}"
                ),
            },
        ]

    return all_results


def get_addressbook_contacts() -> dict[str, str]:
    """Query the macOS AddressBook for contacts and their phone numbers.

    Returns a dictionary mapping normalized phone numbers to contact names.
    """
    try:
        return _load_addressbook_contacts()
    except (OSError, sqlite3.Error, ValueError):
        logger.exception("Error getting AddressBook contacts")
        return {}


def _load_addressbook_contacts() -> dict[str, str]:
    """Read phone- and email-based contacts out of the AddressBook.

    With USE_TEST_DATA=true a single fixture contact is returned instead of
    reading the database, for hosts without Full Disk Access.
    """
    # Contact names, nicknames, and phone numbers
    phone_query = """
    SELECT
        ZABCDRECORD.Z_PK as record_id,
        ZABCDRECORD.ZFIRSTNAME as first_name,
        ZABCDRECORD.ZLASTNAME as last_name,
        ZABCDRECORD.ZNICKNAME as nickname,
        ZABCDPHONENUMBER.ZFULLNUMBER as phone
    FROM
        ZABCDRECORD
        LEFT JOIN ZABCDPHONENUMBER ON ZABCDRECORD.Z_PK = ZABCDPHONENUMBER.ZOWNER
    WHERE
        ZABCDPHONENUMBER.ZFULLNUMBER IS NOT NULL
    ORDER BY
        ZABCDRECORD.ZLASTNAME,
        ZABCDRECORD.ZFIRSTNAME,
        ZABCDPHONENUMBER.ZORDERINGINDEX ASC
    """

    # Query for email-based contacts (used by iMessage when handle is an email)
    email_query = """
    SELECT
        ZABCDRECORD.Z_PK as record_id,
        ZABCDRECORD.ZFIRSTNAME as first_name,
        ZABCDRECORD.ZLASTNAME as last_name,
        ZABCDRECORD.ZNICKNAME as nickname,
        ZABCDEMAILADDRESS.ZADDRESS as email
    FROM
        ZABCDRECORD
        LEFT JOIN ZABCDEMAILADDRESS ON ZABCDRECORD.Z_PK = ZABCDEMAILADDRESS.ZOWNER
    WHERE
        ZABCDEMAILADDRESS.ZADDRESS IS NOT NULL
    ORDER BY
        ZABCDRECORD.ZLASTNAME,
        ZABCDRECORD.ZFIRSTNAME
    """

    # For testing/fallback, parse the user-provided examples in cases where
    # direct DB access fails. This is a temporary workaround until full disk
    # access is granted.
    if os.environ.get("USE_TEST_DATA", "").lower() == "true":
        contacts = [
            {"first_name": "TEST", "last_name": "TEST", "phone": "+11111111111"},
        ]
        return process_contacts(contacts)

    # Try to query database directly
    results = query_addressbook_db(phone_query)

    if results and "error" in results[0]:
        logger.error("Error getting AddressBook contacts: %s", results[0]["error"])
        return {}

    # Also query email addresses for email-based iMessage handles
    email_results = query_addressbook_db(email_query)
    if email_results and "error" not in email_results[0]:
        results.extend(email_results)

    return process_contacts(results)


def process_contacts(contacts: list[dict[str, Any]]) -> dict[str, str]:
    """Process contact records into a normalized phone -> name map."""
    contacts_map: dict[str, str] = {}
    # Stores first_name, last_name, nickname for fuzzy matching
    phone_to_details: dict[str, dict[str, str]] = {}
    # (record ref, key) pairs in address book order, for the person index
    record_keys: list[tuple[str, str]] = []
    record_names: dict[str, str] = {}

    for contact in contacts:
        try:
            record = _parse_contact_row(contact)
        except (AttributeError, KeyError, TypeError, ValueError) as e:
            # Skip individual entries that fail to process
            logger.warning("Error processing contact: %s", e)
            continue
        if record is None:
            continue
        key, full_name, details = record
        contacts_map[key] = full_name
        phone_to_details[key] = details
        record_ref = details.get("record")
        if record_ref:
            record_keys.append((record_ref, key))
            record_names[record_ref] = clean_name(full_name).lower()

    # Publish the detailed phone map for fuzzy matching
    global _PHONE_TO_DETAILS_MAP, _KEY_TO_PERSON, _PERSON_KEYS
    _PHONE_TO_DETAILS_MAP = phone_to_details
    _KEY_TO_PERSON, _PERSON_KEYS = _build_person_index(
        record_keys,
        record_names,
        phone_to_details,
    )

    return contacts_map


def _build_person_index(
    record_keys: list[tuple[str, str]],
    record_names: dict[str, str],
    key_details: dict[str, dict[str, str]],
) -> tuple[dict[str, str], dict[str, list[str]]]:
    """Group contact keys (phones and emails) by the person they belong to.

    One address book record is one person, so its phone numbers and email
    addresses belong together. The same person is often saved twice, once per
    account (iCloud, Google, ...); two records are treated as one person only
    when they carry the same name *and* share an address. A shared address
    alone is not enough (a household landline listed on two relatives), and
    neither is a shared name alone (two different people called John Smith).

    Returns ``(key -> person id, person id -> keys in address book order)``.
    Every key belongs to exactly one person: the record that names it in the
    contacts map.
    """
    parent: dict[str, str] = {}

    def find(ref: str) -> str:
        parent.setdefault(ref, ref)
        while parent[ref] != ref:
            parent[ref] = parent[parent[ref]]
            ref = parent[ref]
        return ref

    records_by_key: dict[str, list[str]] = {}
    for record_ref, key in record_keys:
        find(record_ref)
        holders = records_by_key.setdefault(key, [])
        if record_ref not in holders:
            holders.append(record_ref)

    for holders in records_by_key.values():
        first_by_name: dict[str, str] = {}
        for record_ref in holders:
            name = record_names.get(record_ref, "")
            if name in first_by_name:
                parent[find(record_ref)] = find(first_by_name[name])
            else:
                first_by_name[name] = record_ref

    key_to_person: dict[str, str] = {}
    person_keys: dict[str, list[str]] = {}
    for _record_ref, key in record_keys:
        if key in key_to_person:
            continue
        owner = key_details.get(key, {}).get("record")
        if not owner:
            continue
        person = find(owner)
        key_to_person[key] = person
        person_keys.setdefault(person, []).append(key)
    return key_to_person, person_keys


def _parse_contact_row(
    contact: dict[str, Any],
) -> tuple[str, str, dict[str, str]] | None:
    """Reduce one AddressBook row to (lookup key, full name, details).

    Returns None for rows without a usable name and for phone entries the
    parser cannot read. Email-only rows key on the lowercased address.
    """
    first_name = contact.get("first_name", "") or ""
    last_name = contact.get("last_name", "") or ""
    nickname = contact.get("nickname", "") or ""
    phone = contact.get("phone", "")
    email = contact.get("email", "")

    # Create full name
    full_name = " ".join(filter(None, [first_name, last_name]))
    if not full_name.strip():
        return None

    details = {
        "first_name": first_name.strip(),
        "last_name": last_name.strip(),
        "nickname": nickname.strip(),
        "full_name": full_name,
    }
    record_id = contact.get("record_id")
    if record_id is not None:
        # Identifies the address book record, so one person's phone numbers
        # and email addresses can be read as a single conversation.
        details["record"] = f"{contact.get('_source', 0)}:{record_id}"

    # Handle email-based contacts (iMessage handles can be email addresses)
    if email and not phone:
        return email.strip().lower(), full_name, details

    # Skip entries without phone numbers
    if not phone:
        return None

    # Clean up phone number and remove any image metadata
    if "X-IMAGETYPE" in phone:
        phone = phone.split("X-IMAGETYPE")[0]

    # Key the map on the canonical (E.164) form so a number stored as
    # "06 39 98 00 01" in the address book matches the "+33639980001"
    # handle the Messages database recorded for the same person.
    # Short codes and entries the parser cannot read keep a digits-only
    # key rather than being dropped from the map entirely.
    normalized_phone = contact_key(phone)
    if not normalized_phone:
        return None
    return normalized_phone, full_name, details


# phone -> {first_name, last_name, nickname, full_name}
_PHONE_TO_DETAILS_MAP: dict[str, dict[str, str]] = {}

# Person index built alongside the contacts map: contact key -> person id, and
# person id -> that person's contact keys. Keys with no address book record
# (test fixtures, USE_TEST_DATA) are absent and stand for themselves.
_KEY_TO_PERSON: dict[str, str] = {}
_PERSON_KEYS: dict[str, list[str]] = {}


def get_cached_contacts() -> dict[str, str]:
    """Get cached contacts map or refresh if needed."""
    global _CONTACTS_CACHE, _LAST_CACHE_UPDATE

    current_time = time.time()
    if _CONTACTS_CACHE is None or (current_time - _LAST_CACHE_UPDATE) > _CACHE_TTL_S:
        _CONTACTS_CACHE = get_addressbook_contacts()
        _LAST_CACHE_UPDATE = current_time

    return _CONTACTS_CACHE


def find_contact_by_name(name: str) -> list[dict[str, Any]]:
    """Find contacts by name or nickname using fuzzy matching.

    Searches against:
    - Full name (first + last)
    - Nickname

    Args:
        name: The name or nickname to search for

    Returns:
        List of matching contacts (may be multiple if ambiguous)

    """
    contacts = get_cached_contacts()
    global _PHONE_TO_DETAILS_MAP

    # Build candidates: search both full name and nickname
    candidates: list[tuple[str, str]] = []
    for phone, contact_name in contacts.items():
        # Add full name as searchable
        candidates.append((contact_name, phone))

        # Add nickname as searchable (if exists)
        details = _PHONE_TO_DETAILS_MAP.get(phone, {})
        nickname = details.get("nickname", "")
        if nickname:
            candidates.append((nickname, phone))

    # Perform fuzzy matching
    matches = fuzzy_match(name, candidates)

    # Deduplicate by phone number, keeping highest score for each
    seen_phones: dict[str, dict[str, Any]] = {}
    for matched_name, phone, score in matches:
        if phone not in seen_phones or score > seen_phones[phone]["score"]:
            # Get the display name (full name, not nickname)
            display_name = contacts.get(phone, matched_name)
            display_phone = (
                phone if "@" in phone else (_format_phone_for_messages(phone) or phone)
            )
            seen_phones[phone] = {
                "name": display_name,
                "phone": display_phone,
                "score": score,
                "matched_on": matched_name,  # What actually matched (name or nickname)
                "key": phone,  # contacts-map key, for grouping by person
            }

    # Convert to sorted list
    return sorted(seen_phones.values(), key=operator.itemgetter("score"), reverse=True)


# Shared disambiguation store for `contact:N` selectors.
# Previously each consumer kept its own function-attribute cache
# (`send_message.recent_matches`, `get_recent_messages.recent_matches`) and
# `tool_find_contact` wrote to neither, so a selector printed by one tool
# could never resolve in another. One module-level list, capped to the
# entries actually shown to the user (<=10).
_recent_contact_matches: list[dict[str, Any]] = []


def set_recent_contact_matches(matches: list[dict[str, Any]]) -> None:
    """Record the disambiguation list shown to the user."""
    global _recent_contact_matches
    _recent_contact_matches = matches[:10].copy()


def get_recent_contact_matches() -> list[dict[str, Any]]:
    """Return the last disambiguation list shown to the user."""
    return _recent_contact_matches


def _display_address(key: str) -> str:
    """Render a contacts-map key the way a handle is written for Messages."""
    if is_email_handle(key):
        return key
    return _format_phone_for_messages(key) or key


def _contact_keys_for_handle(handle: str) -> list[str]:
    """Contacts-map keys a raw handle id may be stored under."""
    if is_email_handle(handle):
        return [handle.strip().lower()]
    return lookup_keys(handle)


def _person_for_handle(handle: str) -> tuple[str, str | None]:
    """Return ``(person id, contact name)`` for a raw handle id.

    Handles that belong to the same saved contact share a person id, so their
    separate chats (phone and email, iMessage and SMS) can be read as one
    conversation. A handle with no saved contact is its own person and has no
    name.
    """
    contacts = get_cached_contacts()
    for key in _contact_keys_for_handle(handle):
        if key in contacts:
            return _KEY_TO_PERSON.get(key) or f"key:{key}", contacts[key]
    canonical = canonical_handle(handle) or handle.strip().lower()
    return f"handle:{canonical}", None


def _name_for_handle(handle: str) -> str:
    """Contact name for a raw handle id, or the handle itself when unsaved."""
    return _person_for_handle(handle)[1] or handle


def _addresses_for_address(address: str) -> tuple[list[str], str | None]:
    """Widen one phone number or email to every address of the same contact.

    Returns ``(addresses, contact name)``; the given address always comes
    first, and an address with no saved contact is returned alone.
    """
    contacts = get_cached_contacts()
    for key in _contact_keys_for_handle(address):
        if key not in contacts:
            continue
        person = _KEY_TO_PERSON.get(key)
        others = [k for k in _PERSON_KEYS.get(person or "", []) if k != key]
        return [address, *(_display_address(k) for k in others)], contacts[key]
    return [address], None


def find_people_by_name(name: str) -> list[dict[str, Any]]:
    """Find contacts by name, one entry per person rather than per address.

    ``find_contact_by_name`` returns one match for every phone number and
    email, so a person saved with two numbers looks like two contacts. Reading
    a conversation is about the person, so this groups those matches and
    attaches every address the person has under ``handles``. ``phone`` stays
    the best-matching address for callers that need a single one.
    """
    return _group_matches_by_person(find_contact_by_name(name))


def _group_matches_by_person(matches: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Collapse per-address contact matches into one entry per person."""
    people: dict[str, dict[str, Any]] = {}
    for match in matches:
        key = str(match.get("key") or match.get("phone") or "")
        person = _KEY_TO_PERSON.get(key) or f"key:{key}"
        entry = people.get(person)
        if entry is None:
            entry = {**match, "person": person, "handles": [], "keys": []}
            people[person] = entry
        if key not in entry["keys"]:
            entry["keys"].append(key)
            entry["handles"].append(str(match.get("phone") or key))
    for person, entry in people.items():
        for key in _PERSON_KEYS.get(person, []):
            if key not in entry["keys"]:
                entry["keys"].append(key)
                entry["handles"].append(_display_address(key))
    return sorted(people.values(), key=operator.itemgetter("score"), reverse=True)


def _handle_rowids_for_addresses(addresses: Sequence[str]) -> list[int]:
    """Return every ``handle`` row for these phone numbers and emails."""
    rowids: list[int] = []
    for address in addresses:
        found: list[int] = []
        if is_email_handle(address):
            # Fold the case on both sides: handle.id compares case-sensitively,
            # and the canonical form is lowercased.
            rows = query_messages_db(
                "SELECT ROWID FROM handle WHERE id = ? COLLATE NOCASE",
                (canonical_handle(address) or address.strip(),),
            )
            if rows and "error" not in rows[0]:
                found = [row["ROWID"] for row in rows if "ROWID" in row]
        else:
            # Returns all handles for multi-protocol (iMessage, SMS, RCS)
            found = find_handles_by_phone(address) or []
        for rowid in found:
            if rowid not in rowids:
                rowids.append(rowid)
    return rowids


def _int_or_none(value: Any) -> int | None:
    """Coerce a database value to int, or None when it is not a number."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _direct_chat_rowids(handle_rowids: Sequence[int]) -> list[int]:
    """Return the one-to-one chats (never group chats) these handles belong to.

    A person usually has several: one per address and one per service. Reading
    through the chats rather than through ``message.handle_id`` is what keeps
    the user's own replies in the result, because a sent row does not reliably
    carry the recipient's handle.
    """
    if not handle_rowids:
        return []
    placeholders = ", ".join("?" for _ in handle_rowids)
    rows = query_messages_db(
        f"""
        SELECT DISTINCT c.ROWID AS chat_row_id
        FROM chat c
        WHERE IFNULL(c.style, 45) != 43
          AND (
            c.ROWID IN (
                SELECT chat_id FROM chat_handle_join
                WHERE handle_id IN ({placeholders})
            )
            OR c.chat_identifier IN (
                SELECT id FROM handle WHERE ROWID IN ({placeholders})
            )
          )
        ORDER BY c.ROWID
        """,
        (*handle_rowids, *handle_rowids),
    )
    if not rows or "error" in rows[0]:
        return []
    found = [_int_or_none(row.get("chat_row_id")) for row in rows]
    return [rowid for rowid in found if rowid is not None]


def _sibling_chat_rowids(chat: dict[str, Any]) -> list[int]:
    """Return a chat's row id plus any other chat rows with its identifier.

    Messages keeps one chat row per service, so a thread that moved between
    iMessage and SMS is split across rows that share ``chat_identifier``.
    """
    rowids = [chat["ROWID"]]
    identifier = chat.get("chat_identifier")
    if not identifier:
        return rowids
    rows = query_messages_db(
        "SELECT ROWID AS chat_row_id FROM chat WHERE chat_identifier = ? "
        "ORDER BY ROWID",
        (identifier,),
    )
    if rows and "error" not in rows[0]:
        for row in rows:
            rowid = _int_or_none(row.get("chat_row_id"))
            if rowid is not None and rowid not in rowids:
                rowids.append(rowid)
    return rowids


def _last_message_date_in_chats(chat_rowids: Sequence[int]) -> str | None:
    """Local date of the newest message in these chats, or None."""
    if not chat_rowids:
        return None
    placeholders = ", ".join("?" for _ in chat_rowids)
    rows = query_messages_db(
        f"""
        SELECT MAX(m.date) AS last_date
        FROM chat_message_join cmj
        JOIN message m ON m.ROWID = cmj.message_id
        WHERE cmj.chat_id IN ({placeholders})
        """,
        tuple(chat_rowids),
    )
    if not rows or "error" in rows[0]:
        return None
    last = _int_or_none(rows[0].get("last_date"))
    if not last:
        return None
    try:
        return _from_apple_ns(last).astimezone().strftime("%Y-%m-%d")
    except (ValueError, OverflowError):
        return None


def send_message(
    recipient: str,
    message: str,
    *,
    group_chat: bool = False,
    attachment_paths: Sequence[str] | None = None,
) -> str:
    """Send a message using the Messages app with improved contact resolution.

    Args:
        recipient: Phone number, email, contact name, or special format for
            contact selection. Use "contact:N" to select the Nth contact from a
            previous ambiguous match. For group chats, use the chat ID from
            tool_get_chats (e.g., "chat123456789").
        message: Message text to send. May be empty when attachments are given.
        group_chat: Whether this is a group chat (uses chat ID instead of buddy)
        attachment_paths: Local files to send as attachments. Refused for group
            chats; a file transfer has no SMS/RCS fallback.

    Returns:
        Success or error message

    """
    if is_read_only():
        return "Error: server is read-only; sending messages is disabled."

    # Convert to string to ensure phone numbers work properly
    recipient = str(recipient).strip()

    resolved_attachments, attachment_error = _prepare_attachment_paths(
        attachment_paths,
    )
    if attachment_error is not None:
        return attachment_error
    if not message.strip() and not resolved_attachments:
        return "Error: provide message text or at least one attachment."
    if group_chat and resolved_attachments:
        return (
            "Error: attachments can only be sent to an individual recipient; "
            "Messages automation cannot attach files to a group chat."
        )

    # For group chats, skip contact lookup and use the chat ID directly
    if group_chat:
        # Use the recipient directly as the chat ID
        return _send_message_to_recipient(
            recipient,
            message,
            group_chat=True,
            attachment_paths=resolved_attachments,
        )

    # Handle contact selection format (contact:N)
    if recipient.lower().startswith("contact:"):
        try:
            # Get the selected index (1-based)
            index = int(recipient.split(":", 1)[1].strip()) - 1

            # Get the most recent contact matches from the shared store
            # (populated by tool_find_contact, send_message, get_recent_messages)
            recent_matches = get_recent_contact_matches()
            if not recent_matches:
                return (
                    "No recent contact matches available. Please search for a "
                    "contact first."
                )

            if index < 0 or index >= len(recent_matches):
                return (
                    "Invalid selection. Please choose a number between 1 and "
                    f"{len(recent_matches)}."
                )

            # Get the selected contact
            contact = recent_matches[index]
            return _send_message_to_recipient(
                contact["phone"],
                message,
                contact["name"],
                group_chat=False,
                attachment_paths=resolved_attachments,
            )
        except (ValueError, IndexError) as e:
            return f"Error selecting contact: {e!s}"

    # Check if recipient is directly a phone number.
    if _looks_like_phone_input(recipient):
        formatted_number = _format_phone_for_messages(recipient)
        if not formatted_number:
            return (
                f"Error: '{recipient}' is not a usable phone number for region "
                f"{get_default_region()}. Use an E.164 number such as "
                "+14155551234, or set MAC_MESSAGES_REGION if your national "
                "numbers belong to another region."
            )
        return _send_message_to_recipient(
            formatted_number,
            message,
            group_chat=False,
            attachment_paths=resolved_attachments,
        )

    # Check if recipient is an email address
    if "@" in recipient:
        return _send_message_to_recipient(
            recipient,
            message,
            group_chat=False,
            attachment_paths=resolved_attachments,
        )

    # Try to find the contact by name
    contacts = find_contact_by_name(recipient)

    if not contacts:
        return f"Error: Could not find any contact matching '{recipient}'"

    if len(contacts) == 1:
        # Single match, use it
        contact = contacts[0]
        return _send_message_to_recipient(
            contact["phone"],
            message,
            contact["name"],
            group_chat=False,
            attachment_paths=resolved_attachments,
        )
    # Store the matches for later selection (shared contact:N store)
    set_recent_contact_matches(contacts)

    # Multiple matches, return them all
    contact_list = "\n".join(
        [
            f"{i + 1}. {neutralize_untrusted_text(c['name'])} "
            f"({neutralize_untrusted_text(c['phone'])})"
            for i, c in enumerate(contacts[:10])
        ],
    )
    return (
        f"Multiple contacts found matching "
        f"'{neutralize_untrusted_text(recipient)}'. Please specify which one "
        f"using 'contact:N' where N is the number:\n{contact_list}"
    )


def create_contact(name: str, phone: str, *, label: str = "mobile") -> str:
    """Create one Contacts.app entry holding a single phone number.

    This writes through Contacts.app automation, not the read-only AddressBook
    SQLite path, so it needs Automation permission for Contacts and is a
    privileged side effect the MCP client must gate like a send. It never merges
    with an existing card: calling it twice for the same person creates two
    entries.
    """
    if is_read_only():
        return "Error: server is read-only; creating contacts is disabled."
    name = str(name).strip()
    if not name:
        return "Error: name cannot be empty."
    phone = str(phone).strip()
    if not phone:
        return "Error: phone cannot be empty."

    dialable = to_dialable_e164(phone)
    stored_phone = dialable or phone
    parts = name.split()
    safe_first = escape_applescript(parts[0])
    safe_last = escape_applescript(" ".join(parts[1:]))
    safe_label = escape_applescript(str(label or "mobile"))
    safe_phone = escape_applescript(stored_phone)

    # The Contacts record literal needs doubled braces inside the f-string.
    script = f"""
    tell application "Contacts"
        set newPerson to make new person with properties {{first name:"{safe_first}", last name:"{safe_last}"}}
        make new phone at end of phones of newPerson with properties {{label:"{safe_label}", value:"{safe_phone}"}}
        save
        return "success"
    end tell
    """

    try:
        result = run_applescript(script)
    except (OSError, subprocess.SubprocessError) as e:
        return f"Error creating contact: {e!s}"

    if result.startswith("Error:"):
        return f"Error creating contact: {result[6:].strip()}"
    if result.strip() != "success":
        return f"Unknown Contacts result: {result}"

    return (
        f"Created contact {neutralize_untrusted_text(name)} with "
        f"{neutralize_untrusted_text(str(label or 'mobile'))} number "
        f"{neutralize_untrusted_text(stored_phone)}"
    )


APPLE_EPOCH_OFFSET = 978307200  # seconds between the unix epoch and 2001-01-01


def _candidate_handles(recipient: str) -> list[str]:
    """Build the handle ids the Messages database might have recorded.

    Email handles are used as-is; phone numbers get every format the
    Messages database could have stored them under.
    """
    return handle_variants(recipient)


def _row_text(row: dict[str, Any]) -> str | None:
    """Best-effort plain text for a message row (`text` column, else attributedBody)."""
    text = row.get("text")
    if text:
        return text
    return extract_body_from_attributed(row.get("attributedBody"))


def _verify_send_in_db(
    recipient: str,
    sent_after_unix: float,
    message_text: str | None = None,
    timeout_s: float = 6.0,
) -> dict[str, Any] | None:
    """Poll the Messages database for this call's outbound message.

    Looks for the message to `recipient` recorded after `sent_after_unix`.

    The AppleScript `send` command returns without error even when the
    message later fails (e.g. error 22 for an unroutable handle, or a
    recipient who deregistered from iMessage), so the AppleScript result
    alone cannot confirm a send. The authoritative outcome lives in
    chat.db's message.error / message.is_sent columns, which are populated
    within a second or two of the attempt.

    `sent_after_unix` alone is not a reliable correlation key: two sends to
    the same handle close together (e.g. rapid-fire tool calls) can both be
    "the latest row after time X" from either call's point of view, so a
    plain `ORDER BY date DESC LIMIT 1` can report the outcome of the wrong
    message. When `message_text` is given, matching rows are additionally
    filtered by exact body match (decoding attributedBody when `text` is
    NULL) so each call correlates to *its own* send rather than whichever
    row happens to be newest. If nothing matches the body (e.g. Messages
    re-encoded the text, or the row only has an attachment), we fall back to
    the plain latest-row behavior rather than reporting a false negative.

    Returns the row (guid, error, is_sent, is_delivered, service), or None
    if no row could be read before the timeout (e.g. no Full Disk Access).
    """
    apple_ns = int((sent_after_unix - APPLE_EPOCH_OFFSET - 1) * 1_000_000_000)

    def _matching_rows(handles: list[str]) -> list[dict[str, Any]]:
        placeholders = ", ".join("?" for _ in handles)
        # m.error is aliased to send_error so a real row can't be mistaken
        # for query_messages_db's {"error": ...} failure dict.
        query = f"""
            SELECT m.guid, m.error AS send_error, m.is_sent, m.is_delivered,
                   m.service, m.text, m.attributedBody
            FROM message m
            JOIN handle h ON m.handle_id = h.ROWID
            WHERE m.is_from_me = 1
              AND h.id IN ({placeholders})
              AND m.date >= ?
            ORDER BY m.date DESC
            LIMIT 10
        """
        results = query_messages_db(query, (*tuple(handles), apple_ns))
        if results and "guid" in results[0]:
            return results
        return []

    def _best_row(handles: list[str]) -> dict[str, Any] | None:
        rows = _matching_rows(handles)
        if not rows:
            return None
        if message_text is not None:
            for row in rows:
                if _row_text(row) == message_text:
                    return row
            # No row's body matched this send -- fall back to the newest row
            # rather than reporting nothing (e.g. attachment-only messages,
            # or Messages normalizing the text on write).
        return rows[0]

    exact = [recipient.strip()]
    variants = _candidate_handles(recipient)
    deadline = time.time() + timeout_s
    row = None
    while time.time() < deadline:
        # Prefer the exact handle the send targeted; only widen to format
        # variants when the exact handle has no row (Messages sometimes
        # records the handle in a different format than it was given).
        row = _best_row(exact) or _best_row(variants)
        # Stop polling once the row resolves: an error code appears, or
        # the message is marked sent. Otherwise keep waiting.
        if row is not None and (row.get("send_error") or row.get("is_sent")):
            return row
        time.sleep(0.5)
    return row


def _report_send_outcome(
    recipient: str,
    display_name: str,
    service: str,
    sent_after_unix: float,
    message_text: str | None = None,
) -> str:
    """Render the database verification result as the string returned to the caller.

    Never claims success for a message the database says failed.
    """
    display_name = neutralize_untrusted_text(display_name)
    row = _verify_send_in_db(recipient, sent_after_unix, message_text)
    if row is None:
        # Could not read the database (or the row never appeared); report
        # honestly instead of claiming success.
        return (
            f"Message to {display_name} was handed to Messages.app via {service}, "
            f"but delivery could not be verified in the Messages database."
        )
    actual_service = row.get("service") or service
    if row.get("send_error"):
        return (
            f"Error: message to {display_name} failed to send "
            f"(Messages error code {row['send_error']}, service {actual_service}). "
            f"The recipient may not be reachable via {actual_service}."
        )
    status = "delivered" if row.get("is_delivered") else "sent"
    return f"Message {status} successfully via {actual_service} to {display_name}"


def _write_message_file(message: str) -> str:
    """Write the message body to an owner-only temp file and return its path."""
    # Owner-only temp file (mkstemp is 0o600). NamedTemporaryFile is
    # world-readable on some systems and is flagged as CWE-377.
    fd, file_path = tempfile.mkstemp(prefix="mac-messages-", suffix=".txt")
    try:
        os.write(fd, message.encode("utf-8"))
    finally:
        os.close(fd)
    return file_path


def _send_via_temp_file(
    recipient: str,
    message: str,
    file_path: str,
    contact_name: str | None,
    *,
    group_chat: bool,
) -> str:
    """Run the file-based AppleScript send and report the database outcome."""
    safe_recipient = escape_applescript(recipient)
    safe_file_path = escape_applescript(file_path)

    # Adjust the AppleScript command based on whether this is a group chat
    if not group_chat:
        command = (
            'tell application "Messages" to send (read (POSIX file '
            f'"{safe_file_path}") as «class utf8») to participant '
            f'"{safe_recipient}" of (1st service whose service type = iMessage)'
        )
    else:
        # Group chats are addressed by their full chat id.
        # The Messages dictionary requires `chat id "…"`, NOT `chat "…"`:
        # the latter looks up by the chat's display name and fails for guid-style
        # identifiers (raises -1728 "Can't get chat …").
        command = (
            'tell application "Messages" to send (read (POSIX file '
            f'"{safe_file_path}") as «class utf8») to chat id "{safe_recipient}"'
        )

    sent_at = time.time()

    # Run the AppleScript
    result = run_applescript(command)

    # Check result
    if result.startswith("Error:"):
        # Try fallback to direct method
        return _send_message_direct(
            recipient,
            message,
            contact_name,
            group_chat=group_chat,
        )

    # AppleScript accepted the send; confirm the outcome in the database
    display_name = neutralize_untrusted_text(
        contact_name or recipient,
    )
    if group_chat:
        # Group chat ids can't be verified against a single handle
        return f"Message sent successfully to {display_name}"
    return _report_send_outcome(
        recipient,
        display_name,
        "iMessage",
        sent_at,
        message,
    )


def _prepare_attachment_paths(
    attachment_paths: Sequence[str] | None,
) -> tuple[list[str], str | None]:
    """Validate and resolve local files to send as attachments.

    Attachments are disabled unless ``MAC_MESSAGES_ATTACHMENT_DIRS`` lists one
    or more allowed directories. Paths are checked after ``realpath`` against
    the allowlist, and hidden paths plus ``~/.ssh`` and ``~/Library`` are always
    denied so received attachments cannot be forwarded and local secrets cannot
    be exfiltrated. Returns ``(paths, error)``. Every path is checked before the
    first byte is sent, so an invalid path cannot leave a partially-delivered
    message behind.
    """
    if not attachment_paths:
        return [], None
    roots = _allowed_attachment_roots()
    if not roots:
        return [], (
            "Error: attachment not allowed: attachments are disabled by default; "
            f"set {ATTACHMENT_DIRS_ENV} to one or more allowed directories."
        )
    home = Path.home()
    resolved: list[str] = []
    for raw in attachment_paths:
        path = Path(str(raw)).expanduser()
        raw_abs = Path(os.path.abspath(str(path)))
        try:
            resolved_path = path.resolve(strict=True)
        except (OSError, RuntimeError):
            return [], f"Error: attachment not found: {raw}"
        denied = _attachment_denied_reason(raw_abs, resolved_path, home)
        if denied is not None:
            return [], f"Error: attachment not allowed: {raw} ({denied})"
        matched_root = next(
            (
                root
                for root in roots
                if resolved_path == root or resolved_path.is_relative_to(root)
            ),
            None,
        )
        if matched_root is None:
            return [], (
                f"Error: attachment not allowed: {raw} is outside "
                f"{ATTACHMENT_DIRS_ENV}."
            )
        if _has_hidden_relative_component(
            raw_abs,
            matched_root,
        ) or _has_hidden_relative_component(resolved_path, matched_root):
            return [], (
                f"Error: attachment not allowed: {raw} (hidden files and "
                "directories (dotfiles) are never allowed)"
            )
        if not resolved_path.is_file():
            return [], f"Error: attachment is not a regular file: {raw}"
        resolved.append(str(resolved_path))
    return resolved, None


def _send_attachment_file(recipient: str, file_path: str) -> str:
    """Hand one local file to Messages.app over iMessage.

    A file transfer has no SMS/RCS path, so this never falls back: an
    unreachable iMessage recipient fails rather than silently dropping the file.
    """
    safe_recipient = escape_applescript(recipient)
    # Messages' sandbox cannot ingest arbitrary source paths. Stage a private
    # copy inside its existing data directory. Keep the copy: AppleScript
    # returning does not mean asynchronous ingestion has finished.
    try:
        staging = Path(
            tempfile.mkdtemp(
                prefix="mcp-send-",
                dir=Path.home() / "Library" / "Messages",
            )
        )
        staged_file = staging / Path(file_path).name
        with open(file_path, "rb") as source, staged_file.open("xb") as target:
            os.chmod(staged_file, 0o600)
            shutil.copyfileobj(source, target)
    except OSError as exc:
        return f"Error: could not stage attachment for Messages: {exc}"
    safe_path = escape_applescript(str(staged_file))
    command = (
        'tell application "Messages" to send (POSIX file '
        f'"{safe_path}") to participant "{safe_recipient}" of '
        "(1st service whose service type = iMessage)"
    )
    return run_applescript(command)


def _send_message_to_recipient(
    recipient: str,
    message: str,
    contact_name: str | None = None,
    *,
    group_chat: bool = False,
    attachment_paths: Sequence[str] = (),
) -> str:
    """Send a message to a specific recipient using a file-based approach.

    Args:
        recipient: Phone number or email
        message: Message text to send
        contact_name: Optional contact name for the success message
        group_chat: Whether this is a group chat
        attachment_paths: Resolved local files to send first (direct
            recipients only).

    Returns:
        Success or error message

    """
    if group_chat and attachment_paths:
        return (
            "Error: attachments can only be sent to an individual recipient; "
            "Messages automation cannot attach files to a group chat."
        )

    attachment_notes: list[str] = []
    attachment_failures = 0
    for path in attachment_paths:
        result = _send_attachment_file(recipient, path)
        label = neutralize_untrusted_text(Path(path).name)
        if result.startswith("Error:"):
            attachment_failures += 1
            attachment_notes.append(f"{label} failed ({result[6:].strip()})")
        else:
            attachment_notes.append(f"{label} submitted (delivery not verified)")

    if not message.strip():
        target = neutralize_untrusted_text(contact_name or recipient)
        if not attachment_notes:
            return "Error: provide message text or at least one attachment."
        if attachment_failures:
            return (
                f"Error: {attachment_failures} of {len(attachment_notes)} "
                f"attachment(s) failed for {target}: "
                + "; ".join(attachment_notes)
                + ". Check Messages before retrying; do not resend successful files."
            )
        return (
            f"Submitted {len(attachment_notes)} attachment(s) to Messages for "
            f"{target}: " + "; ".join(attachment_notes)
        )

    file_path: str | None = None
    try:
        file_path = _write_message_file(message)
        result = _send_via_temp_file(
            recipient,
            message,
            file_path,
            contact_name,
            group_chat=group_chat,
        )
    except (OSError, sqlite3.Error, subprocess.SubprocessError):
        # Try fallback method
        result = _send_message_direct(
            recipient,
            message,
            contact_name,
            group_chat=group_chat,
        )
    finally:
        # Clean up the temporary file
        if file_path:
            with suppress(OSError):
                Path(file_path).unlink()

    if attachment_notes:
        result += " Attachments: " + "; ".join(attachment_notes)
    return result


def get_contact_name(handle_id: int | None) -> str:
    """Get contact name from handle_id with improved contact lookup."""
    if handle_id is None:
        return "Unknown"

    # First, get the phone number or email
    handle_query = """
    SELECT id FROM handle WHERE ROWID = ?
    """
    handles = query_messages_db(handle_query, (handle_id,))

    if not handles or "error" in handles[0]:
        return "Unknown"

    handle_id_value = handles[0]["id"]

    # Try to match with AddressBook contacts
    contacts = get_cached_contacts()

    # Both sides of this comparison are canonical, so a handle recorded as
    # "+33639980001" matches an address book entry written "06 39 98 00 01"
    # without having to enumerate country-code variations by hand. The extra
    # keys cover the address book entries that could not be canonicalized and
    # so are stored under their digits.
    for key in lookup_keys(handle_id_value):
        if key in contacts:
            return contacts[key]

    # If no match found in AddressBook, fall back to display name from chat
    contact_query = """
    SELECT
        c.display_name
    FROM
        handle h
    JOIN
        chat_handle_join chj ON h.ROWID = chj.handle_id
    JOIN
        chat c ON chj.chat_id = c.ROWID
    WHERE
        h.id = ?
    LIMIT 1
    """

    contacts = query_messages_db(contact_query, (handle_id_value,))

    if (
        contacts
        and len(contacts) > 0
        and "display_name" in contacts[0]
        and contacts[0]["display_name"]
    ):
        return contacts[0]["display_name"]

    # If no contact name found, return the phone number or email
    return handle_id_value


def _find_chat_by_identifier(chat_id: str) -> dict[str, Any] | None:
    """Find a Messages chat row by chat_identifier or room_name."""
    chat_id = str(chat_id).strip()
    if not chat_id:
        return None

    variants = {chat_id}
    if chat_id.startswith("chat"):
        variants.add(f"iMessage;-;{chat_id}")
        variants.add(f"iMessage;+;{chat_id}")
    elif chat_id.startswith("iMessage;"):
        short_id = chat_id.rsplit(";", 1)[-1]
        if short_id.startswith("chat"):
            variants.add(short_id)

    placeholders = ", ".join(["?" for _ in variants])
    query = f"""
    SELECT ROWID, display_name, chat_identifier, room_name, style
    FROM chat
    WHERE chat_identifier IN ({placeholders})
       OR room_name IN ({placeholders})
    LIMIT 1
    """
    params = tuple(variants) + tuple(variants)
    rows = query_messages_db(query, params)
    if not rows or "error" in rows[0]:
        return None
    return rows[0]


def _find_chat_by_display_name(
    name: str,
) -> dict[str, Any] | list[dict[str, Any]] | None:
    """Find Messages chat rows by display name (groups and 1:1/business chats).

    Returns the single matching row, a list when the name is ambiguous, or
    None when nothing matches. Exact case-insensitive match.
    """
    name = str(name).strip()
    if not name:
        return None
    rows = query_messages_db(
        "SELECT ROWID, display_name, chat_identifier, style FROM chat "
        "WHERE display_name = ? COLLATE NOCASE LIMIT 2",
        (name,),
    )
    if not rows or "error" in rows[0]:
        return None
    if len(rows) == 1:
        return rows[0]
    return rows


# AddressBook matches below this score are fuzzy-floor noise, outranked by an
# exact chat display-name match. Genuine hits score 0.80+ (exact token 0.95,
# prefix 0.80-0.85); see fuzzy_match.
_WEAK_MATCH_CEILING = 0.70


def _all_weak_matches(matches: list[dict[str, Any]]) -> bool:
    """Return True when every AddressBook match scores at or below the noise ceiling."""
    return bool(matches) and all(
        m.get("score", 0) <= _WEAK_MATCH_CEILING for m in matches
    )


def _check_selection_index(index: int) -> str | None:
    """Return an error message when a contact:N index is invalid, else None."""
    if index < 0:
        return "Error: Contact selection must be a positive number (starting from 1)."
    return None


def _chat_context_for_message_ids(
    message_ids: Sequence[int],
) -> dict[int, dict[str, Any]]:
    """Map message ROWIDs to the chat each one belongs to.

    This is what lets a read say who a sent message went to: the ``message``
    row alone does not carry its conversation.
    """
    contexts: dict[int, dict[str, Any]] = {}
    ids = list(message_ids)
    for start in range(0, len(ids), 500):
        chunk = ids[start : start + 500]
        placeholders = ", ".join("?" for _ in chunk)
        rows = query_messages_db(
            f"""
            SELECT
                cmj.message_id AS message_id,
                c.ROWID AS chat_row_id,
                c.chat_identifier AS chat_identifier,
                c.display_name AS chat_display_name,
                c.style AS chat_style
            FROM chat_message_join cmj
            JOIN chat c ON c.ROWID = cmj.chat_id
            WHERE cmj.message_id IN ({placeholders})
            """,
            tuple(chunk),
        )
        if not rows or "error" in rows[0]:
            continue
        for row in rows:
            message_id = _int_or_none(row.get("message_id"))
            if message_id is None or _int_or_none(row.get("chat_row_id")) is None:
                continue
            contexts.setdefault(message_id, row)
    return contexts


def _group_participants(chat_rowids: Sequence[int]) -> dict[int, list[str]]:
    """Map group chat row ids to their participants' handle ids."""
    participants: dict[int, list[str]] = {}
    if not chat_rowids:
        return participants
    placeholders = ", ".join("?" for _ in chat_rowids)
    rows = query_messages_db(
        f"""
        SELECT chj.chat_id AS chat_row_id, h.id AS handle
        FROM chat_handle_join chj
        JOIN handle h ON h.ROWID = chj.handle_id
        WHERE chj.chat_id IN ({placeholders})
        ORDER BY chj.chat_id, h.ROWID
        """,
        tuple(chat_rowids),
    )
    if not rows or "error" in rows[0]:
        return participants
    for row in rows:
        chat_row_id = _int_or_none(row.get("chat_row_id"))
        handle = row.get("handle")
        if chat_row_id is None or not handle:
            continue
        participants.setdefault(chat_row_id, []).append(str(handle))
    return participants


_GROUP_LABEL_MAX_NAMES = 4


def _unnamed_group_label(handles: Sequence[str]) -> str:
    """Name a group chat that has no title after the people in it."""
    names: list[str] = []
    for handle in handles:
        name = _name_for_handle(handle)
        if name not in names:
            names.append(name)
    if not names:
        return "Group chat"
    shown = ", ".join(names[:_GROUP_LABEL_MAX_NAMES])
    extra = len(names) - _GROUP_LABEL_MAX_NAMES
    return f"Group: {shown}" + (f" +{extra}" if extra > 0 else "")


def _chat_labels(contexts: dict[int, dict[str, Any]]) -> dict[int, dict[str, Any]]:
    """Describe each chat that appears in ``contexts``.

    Returns chat row id -> ``{"name", "is_group", "identifier"}``. A group is
    named by its title, or by its participants when it has none; a one-to-one
    chat is named after the other person.
    """
    chats: dict[int, dict[str, Any]] = {}
    for context in contexts.values():
        chat_row_id = _int_or_none(context.get("chat_row_id"))
        if chat_row_id is not None:
            chats.setdefault(chat_row_id, context)

    unnamed_groups = [
        chat_row_id
        for chat_row_id, chat in chats.items()
        if chat.get("chat_style") == 43 and not chat.get("chat_display_name")
    ]
    participants = _group_participants(unnamed_groups)

    labels: dict[int, dict[str, Any]] = {}
    for chat_row_id, chat in chats.items():
        identifier = str(chat.get("chat_identifier") or "")
        display_name = chat.get("chat_display_name")
        is_group = chat.get("chat_style") == 43
        if is_group:
            name = display_name or _unnamed_group_label(
                participants.get(chat_row_id, []),
            )
        else:
            name = _name_for_handle(identifier) if identifier else ""
            if not name or name == identifier:
                # Business chats carry their name on the chat, not in Contacts.
                name = display_name or identifier or "unknown"
        labels[chat_row_id] = {
            "name": neutralize_untrusted_text(str(name)),
            "is_group": is_group,
            "identifier": neutralize_untrusted_text(identifier),
        }
    return labels


def _chat_legend(labels: Sequence[dict[str, Any]]) -> list[str]:
    """List each conversation in a result once, with the chat ID to reach it."""
    entries: list[str] = []
    for label in labels:
        shown = f"[{label['name']}]" if label["is_group"] else label["name"]
        entry = f"- {shown}: chat ID {label['identifier']}"
        if entry not in entries:
            entries.append(entry)
    if not entries:
        return []
    return ["Conversations in this result:", *entries]


@dataclass
class _MessageScope:
    """Which messages a contact/chat filter selects.

    ``chat_row_ids`` selects whole chats through ``chat_message_join``;
    ``handle_ids`` selects rows a handle sent, wherever they were sent. With
    neither set there is no filter. ``error`` is a user-facing message when the
    filter could not be resolved.
    """

    chat_row_ids: list[int] | None = None
    handle_ids: list[int] | None = None
    chat_display_name: str | None = None
    chat_is_group: bool = False
    note: str | None = None
    error: str | None = None

    def where(self) -> tuple[str | None, list[Any]]:
        """Return the SQL condition on ``message m`` and its parameters."""
        parts: list[str] = []
        params: list[Any] = []
        if self.chat_row_ids:
            placeholders = ", ".join("?" for _ in self.chat_row_ids)
            parts.append(
                "m.ROWID IN (SELECT message_id FROM chat_message_join "
                f"WHERE chat_id IN ({placeholders}))",
            )
            params.extend(self.chat_row_ids)
        if self.handle_ids:
            placeholders = ", ".join("?" for _ in self.handle_ids)
            parts.append(f"m.handle_id IN ({placeholders})")
            params.extend(self.handle_ids)
        if not parts:
            return None, []
        if len(parts) == 1:
            return parts[0], params
        return "(" + " OR ".join(parts) + ")", params


# "chat123456789", optionally written as a guid such as "iMessage;+;chat123".
# "chat123..." for iMessage groups; 32 hex characters for RCS/MMS groups.
_CHAT_ID_RE = re.compile(r"^(?:[A-Za-z]+;[-+];)?(?:chat\d+|[0-9a-f]{32})$")
# The service prefix of a one-to-one chat guid, e.g. "SMS;-;+15551234567".
_GUID_PREFIX_RE = re.compile(r"^[A-Za-z]+;[-+];")


def _scope_error(message: str) -> _MessageScope:
    return _MessageScope(error=message)


def _select_recent_contact(selector: str) -> tuple[dict[str, Any] | None, str | None]:
    """Resolve a ``contact:N`` selector against the last match list shown."""
    contact_parts = selector.split(":", 1)
    if len(contact_parts) < 2 or not contact_parts[1].strip():
        return None, (
            "Error: Invalid contact selection format. Use 'contact:N' "
            "where N is a positive number."
        )

    # Get the selected index (1-based)
    try:
        index = int(contact_parts[1].strip()) - 1
    except ValueError:
        return None, (
            "Error: Contact selection must be a number. Use 'contact:N' "
            "where N is a positive number."
        )

    selection_error = _check_selection_index(index)
    if selection_error is not None:
        return None, selection_error

    recent_matches = get_recent_contact_matches()
    if not recent_matches:
        return None, (
            "No recent contact matches available. Please search for a " "contact first."
        )

    if index >= len(recent_matches):
        return None, (
            "Invalid selection. Please choose a number between 1 and "
            f"{len(recent_matches)}."
        )
    return recent_matches[index], None


def _describe_people_choices(people: list[dict[str, Any]]) -> str:
    """Number ambiguous people with their addresses and last message date."""
    lines: list[str] = []
    for i, person in enumerate(people[:10]):
        handles = [str(h) for h in person.get("handles") or [person["phone"]]]
        last = _last_message_date_in_chats(
            _direct_chat_rowids(_handle_rowids_for_addresses(handles)),
        )
        activity = f"last message {last}" if last else "no one-to-one messages"
        lines.append(
            f"{i + 1}. {person['name']} ({', '.join(handles)}) - {activity}",
        )
    return "\n".join(lines)


def _resolve_name_scope(
    name: str,
) -> tuple[list[str] | None, str | None, _MessageScope | None]:
    """Resolve a contact name to ``(addresses, label, finished scope)``.

    Exactly one of ``addresses`` and the finished scope is set: a name either
    identifies a person (whose addresses still need looking up) or it settles
    the scope outright, as a chat matched by display name or as an error.
    """
    matches = find_contact_by_name(name)

    # An exact chat display-name match outranks weak AddressBook noise:
    # genuine name hits score 0.80+ (exact token 0.95, prefix 0.80+),
    # so AddressBook hits all near the 0.60 floor alongside an exact
    # chat match (e.g. "Poke" vs two unrelated humans) mean the chat.
    chat_match = None
    if not matches or _all_weak_matches(matches):
        chat_match = _find_chat_by_display_name(name)

    if chat_match is not None and not isinstance(chat_match, list):
        return (
            None,
            None,
            _MessageScope(
                chat_row_ids=_sibling_chat_rowids(chat_match),
                chat_display_name=chat_match.get("display_name") or name,
                chat_is_group=chat_match.get("style") == 43,
            ),
        )
    if chat_match is not None and not matches:
        chat_list = "\n".join(
            [
                f"{i + 1}. {c['display_name']} (chat ID: {c['chat_identifier']})"
                for i, c in enumerate(chat_match)
            ],
        )
        return (
            None,
            None,
            _scope_error(
                f"Multiple chats found matching '{name}'. Please specify "
                f"which one using 'chat_id' from tool_get_chats:\n{chat_list}",
            ),
        )
    if not matches:
        return None, None, _scope_error(f"No contacts found matching '{name}'.")

    # One entry per person: someone saved with two numbers is one contact.
    people = _group_matches_by_person(matches)
    # An exact full-name (or nickname) match wins over partial matches, so
    # "John Smith" is not held up by "John Smithson".
    exact = [person for person in people if person.get("score", 0) >= 1.0]
    if exact:
        people = exact
    if len(people) == 1:
        handles = [str(h) for h in people[0].get("handles") or [people[0]["phone"]]]
        return handles, str(people[0]["name"]), None

    # Store the matches for later selection (shared contact:N store)
    set_recent_contact_matches(people)
    return (
        None,
        None,
        _scope_error(
            f"Multiple contacts found matching '{name}'. Please "
            "specify which one using 'contact:N' where N is the "
            f"number:\n{_describe_people_choices(people)}",
        ),
    )


def _resolve_message_scope(
    contact: str | None,
    chat_id: str | None,
    *,
    include_group_chats: bool = False,
) -> _MessageScope:
    """Resolve an optional contact/chat filter into message-table scope.

    A contact means the one-to-one conversation with that person: every chat
    row for any of their addresses, on any service, so both sides of the
    thread are returned. With ``include_group_chats`` the person's messages in
    group chats are added. Shared by the recent-message read and the fuzzy
    search so both accept the same filters, including the ``contact:N``
    selector and a chat identifier passed as ``contact``.
    """
    if contact and chat_id:
        return _scope_error("Error: Provide either contact or chat_id, not both.")

    if contact:
        # Convert to string to ensure phone numbers work properly
        contact = str(contact).strip()
        # A chat identifier is accepted anywhere a contact is.
        if _CHAT_ID_RE.match(contact):
            chat_id, contact = contact, None

    if chat_id:
        chat_id = str(chat_id).strip()
        if not chat_id:
            return _scope_error("Error: chat_id cannot be empty.")
        chat = _find_chat_by_identifier(chat_id)
        if not chat:
            return _scope_error(
                f"No group chat found with chat_id '{chat_id}'. "
                "Use tool_get_chats to list available group chats.",
            )
        return _MessageScope(
            chat_row_ids=_sibling_chat_rowids(chat),
            chat_display_name=chat.get("display_name") or chat_id,
            # Only group chats (style 43) get the "[Name]" prefix; 1:1 and
            # business chats (style 45) would misattribute the thread.
            chat_is_group=chat.get("style") == 43,
        )

    if not contact:
        return _MessageScope()

    addresses: list[str] | None
    label: str | None = None
    if contact.lower().startswith("contact:"):
        # Handle contact selection format (contact:N)
        selected, selection_error = _select_recent_contact(contact)
        if selected is None:
            return _scope_error(selection_error or "Error: Invalid selection.")
        addresses = [str(h) for h in selected.get("handles") or [selected["phone"]]]
        label = selected.get("name")
    else:
        # "SMS;-;+15551234567" names the same person as "+15551234567".
        contact = _GUID_PREFIX_RE.sub("", contact)
        # Check if contact might be a name rather than a phone number or email
        # If any character is NOT a phone/email character, treat as a name.
        # An address is named explicitly: it carries letters, so it would
        # otherwise be sent to fuzzy name matching, which returns "No contacts
        # found" for anyone whose address is not in the address book and never
        # reaches the handle lookup below.
        if not is_email_handle(contact) and not all(
            c.isdigit() or c in "+- ()@." for c in contact
        ):
            addresses, label, finished = _resolve_name_scope(contact)
            if finished is not None:
                return finished
        else:
            # A phone number or email of a saved contact reads that person's
            # whole thread, across their other addresses too.
            addresses, label = _addresses_for_address(contact)

    addresses = addresses or [contact]
    shown = label or addresses[0]
    handle_ids = _handle_rowids_for_addresses(addresses)
    if not handle_ids:
        # Try a direct search in message table to see if any messages exist.
        # Match on the digits of the canonical number so that a national
        # input still finds a handle stored in international format.
        normalized = digits_only(canonical_handle(addresses[0]) or addresses[0])
        query = """
        SELECT COUNT(*) as count
        FROM message m
        JOIN handle h ON m.handle_id = h.ROWID
        WHERE h.id LIKE ?
        """
        results = query_messages_db(query, (f"%{normalized}%",))

        if results and "error" not in results[0] and results[0].get("count", 0) == 0:
            # No messages found but the query was valid
            return _scope_error(f"No message history found with '{shown}'.")
        # Could not find the handle at all
        return _scope_error(
            f"Could not find any messages with contact '{shown}'. "
            "Verify the phone number or email is correct.",
        )

    chat_row_ids = _direct_chat_rowids(handle_ids)
    if chat_row_ids:
        return _MessageScope(
            chat_row_ids=chat_row_ids,
            handle_ids=handle_ids if include_group_chats else None,
        )
    # No one-to-one chat: all there is to show is what they wrote in groups.
    note = None
    if not include_group_chats:
        note = (
            f"(No one-to-one conversation with {shown} was found; showing "
            "their messages in group chats.)"
        )
    return _MessageScope(handle_ids=handle_ids, note=note)


def _label_for_message(
    msg: dict[str, Any],
    chat_contexts: dict[int, dict[str, Any]],
    chat_labels: dict[int, dict[str, Any]],
) -> dict[str, Any] | None:
    """Return the label of the chat a message row belongs to, if known."""
    message_id = _int_or_none(msg.get("ROWID"))
    if message_id is None:
        return None
    context = chat_contexts.get(message_id)
    if context is None:
        return None
    chat_row_id = _int_or_none(context.get("chat_row_id"))
    return chat_labels.get(chat_row_id) if chat_row_id is not None else None


def _message_direction(msg: dict[str, Any], chat_label: dict[str, Any] | None) -> str:
    """Name the sender, and for a sent one-to-one message the recipient too."""
    if not msg["is_from_me"]:
        return get_contact_name(msg["handle_id"])
    if chat_label is not None and not chat_label["is_group"]:
        return f"You -> {chat_label['name']}"
    # In a group the "[Group]" prefix already says where it went.
    return "You"


@bound_untrusted_output
def get_recent_messages(
    hours: int = 24,
    contact: str | None = None,
    chat_id: str | None = None,
    *,
    limit: int = 100,
    offset: int = 0,
    start_date: str | None = None,
    end_date: str | None = None,
    unread_only: bool = False,
    since_rowid: int | None = None,
    include_group_chats: bool = False,
) -> str:
    """Get recent messages from the Messages app using attributedBody for content.

    Args:
        hours: Number of hours to look back (default: 24). Ignored when
            ``start_date`` or ``end_date`` is given.
        contact: Filter by contact name, phone number, or email (optional)
                Use "contact:N" to select a specific contact from previous matches
        chat_id: Filter by group chat identifier from tool_get_chats (optional)
        limit: Maximum number of messages to return (default: 100, max 1000).
        offset: Number of newest messages to skip, for paging older history.
        start_date: Inclusive ISO date "YYYY-MM-DD" (UTC). Optional.
        end_date: Inclusive ISO date "YYYY-MM-DD" (UTC). Optional.
        unread_only: Return only inbound messages still marked unread.
        since_rowid: Return only messages newer than this message ROWID, in
            ascending order — the cursor form used for incremental reads.
        include_group_chats: With ``contact``, also return what that person
            wrote in group chats. By default a contact means the one-to-one
            conversation only, with both sides of it.

    Returns:
        Formatted string with recent messages

    """
    # Input validation
    if hours < 0:
        return "Error: Hours cannot be negative. Please provide a positive number."

    # Prevent integer overflow - limit to reasonable maximum (10 years)
    max_hours = 10 * 365 * 24  # 87,600 hours
    if hours > max_hours:
        return (
            "Error: Hours value too large. Maximum allowed is "
            f"{max_hours} hours (10 years)."
        )
    if limit <= 0:
        return "Error: limit must be positive."
    if limit > _MAX_MESSAGE_LIMIT:
        return f"Error: limit must be at most {_MAX_MESSAGE_LIMIT}."
    if offset < 0:
        return "Error: offset cannot be negative."
    if since_rowid is not None and since_rowid < 0:
        return "Error: since_rowid cannot be negative."
    scope = _resolve_message_scope(
        contact,
        chat_id,
        include_group_chats=include_group_chats,
    )
    if scope.error is not None:
        return scope.error
    chat_display_name, chat_is_group = scope.chat_display_name, scope.chat_is_group

    # Time window: explicit dates win over the rolling `hours` window.
    window_clauses, window_params, date_error = _date_range_clauses(
        start_date,
        end_date,
    )
    if date_error is not None:
        return date_error
    if window_clauses:
        where_clauses = list(window_clauses)
        params: list[Any] = [*window_params]
    elif since_rowid is not None:
        # A cursor read means "everything after this row", independent of the
        # rolling hours window.
        where_clauses = []
        params = []
    else:
        # Calculate the timestamp for X hours ago.
        # String-bind the Apple-ns timestamp to avoid SQLite integer overflow.
        hours_ago = datetime.now(timezone.utc) - timedelta(hours=hours)
        where_clauses = ["CAST(m.date AS TEXT) > ?"]
        params = [str(_to_apple_ns(hours_ago))]

    # A contact selects that person's one-to-one chats (every address and
    # service), a chat_id selects that chat; both go through
    # chat_message_join so the user's own replies are part of the result.
    scope_clause, scope_params = scope.where()
    if scope_clause:
        where_clauses.append(scope_clause)
        params.extend(scope_params)

    if unread_only:
        where_clauses.append(_UNREAD_MESSAGE_SQL)

    if since_rowid is not None:
        where_clauses.append("m.ROWID > ?")
        params.append(since_rowid)

    # A cursor read streams forward in time; the default read shows the newest
    # messages first.
    order = "ASC" if since_rowid is not None else "DESC"
    where_sql = " AND ".join(where_clauses)

    # Build the SQL query - use attributedBody field and text. The metadata
    # columns (service, read/delivery flags, tapback, reply) are rendered only
    # when the row carries them, so an older chat.db schema degrades to the
    # original line format rather than failing.
    query = f"""
    SELECT
        m.ROWID,
        m.date,
        m.text,
        m.attributedBody,
        m.is_from_me,
        m.handle_id,
        m.cache_roomnames,
        m.service,
        m.is_read,
        m.is_sent,
        m.is_delivered,
        m.associated_message_type,
        m.thread_originator_guid
    FROM
        message m
    WHERE
        {where_sql}
    ORDER BY m.date {order}
    LIMIT ? OFFSET ?
    """
    params.extend([limit, offset])

    # Execute the query
    messages = query_messages_db(query, tuple(params))

    # Format the results
    if not messages:
        if since_rowid is not None:
            return f"No new messages since ROWID {since_rowid}."
        return "No messages found in the specified time period."

    if "error" in messages[0]:
        return f"Error accessing messages: {messages[0]['error']}"

    # Get chat mapping for group chat names
    chat_mapping = get_chat_mapping()

    # Bulk-fetch attachments for all message ROWIDs in one query (Tier 1
    # progressive disclosure).
    visible_ids: list[int] = [
        msg["ROWID"] for msg in messages if msg.get("ROWID") is not None
    ]
    attachments_by_msg = _attachments_for_message_ids(visible_ids)
    # Which conversation each message belongs to, so a sent message can say
    # who it went to and a group message can name its group.
    chat_contexts = _chat_context_for_message_ids(visible_ids)
    chat_labels = _chat_labels(chat_contexts)
    shown_labels: list[dict[str, Any]] = []

    formatted_messages: list[str] = []
    for msg in messages:
        # Get the message content from text or attributedBody
        body = msg.get("text")
        if not body and msg.get("attributedBody"):
            body = extract_body_from_attributed(msg["attributedBody"])
        if not body:
            if msg.get("associated_message_type"):
                # A tapback row carries no body of its own: the reaction is
                # the content, and the metadata tag below names it.
                body = "(reaction)"
            else:
                # Skip messages with no content
                continue
        if _is_attachment_placeholder_body(body):
            body = "[attachment]"

        # Convert Apple timestamp to readable date
        try:
            date_val = _from_apple_ns(int(msg["date"]))
            date_str = date_val.astimezone().strftime("%Y-%m-%d %H:%M:%S")
        except (ValueError, TypeError, OverflowError) as e:
            # If conversion fails, use a placeholder
            date_str = "Unknown date"
            logger.warning(
                "Date conversion error: %s for timestamp %s",
                e,
                msg["date"],
            )

        chat_label = _label_for_message(msg, chat_contexts, chat_labels)
        if chat_label is not None and chat_label not in shown_labels:
            shown_labels.append(chat_label)
        direction = _message_direction(msg, chat_label)
        metadata = _message_metadata_tags(msg)

        # Check if this is a group chat
        roomnames = msg.get("cache_roomnames")
        group_chat_name = chat_mapping.get(roomnames) if roomnames else None
        if not group_chat_name and chat_display_name and chat_is_group:
            group_chat_name = chat_display_name
        if not group_chat_name and chat_label is not None and chat_label["is_group"]:
            # Covers untitled groups, which the chat mapping cannot name.
            group_chat_name = chat_label["name"]

        message_prefix = f"[{date_str}]"
        if group_chat_name:
            message_prefix += f" [{group_chat_name}]"

        message_rowid = msg.get("ROWID")
        attachment_summary = _format_attachment_summary(
            attachments_by_msg.get(message_rowid, []) if message_rowid else [],
        )
        body = _sanitize_message_body(body)
        formatted_messages.append(
            f"{message_prefix} {direction}{metadata}: {body}{attachment_summary}",
        )

    if not formatted_messages:
        if since_rowid is not None:
            return f"No new messages since ROWID {since_rowid}."
        return "No messages found in the specified time period."

    if len(messages) >= limit:
        formatted_messages.append(
            f"(Showing {len(messages)} message(s) from offset {offset}; older "
            f"messages may exist - call again with offset={offset + limit}.)",
        )

    header = _chat_legend(shown_labels)
    if scope.note:
        header.insert(0, scope.note)
    return "\n".join([*header, *formatted_messages])


# Upper bound for one tool_wait_for_new_messages call. The MCP stdio transport
# has no server push, so waiting is a bounded poll; a client that needs a longer
# horizon calls this tool repeatedly.
_MAX_WAIT_SECONDS = 300
_WAIT_BATCH_LIMIT = 50

# chat.style: 43 is a group chat, 45 a one-to-one chat. Apple Business Chat
# threads are one-to-one chats whose identifier is a "urn:biz:" address.
_GROUP_CHAT_STYLE = 43
_BUSINESS_CHAT_PREFIX = "urn:biz:"

# message.associated_message_type: 2000-2999 adds a tapback to another message
# and 3000-3999 removes one. A non-zero item_type is a system row (a group was
# renamed, someone joined or left). None of these is a message in its own right.
_REAL_MESSAGE_SQL = (
    "(IFNULL(m.associated_message_type, 0) NOT BETWEEN 2000 AND 3999 "
    "AND IFNULL(m.item_type, 0) = 0)"
)
# What Messages itself counts as unread: these are the conditions of its own
# unread queries. Incoming rows it leaves out (system rows, unfinished and
# system messages) can sit at is_read = 0 in a conversation that shows as read.
_UNREAD_MESSAGE_SQL = (
    "(m.is_from_me = 0 AND m.is_read = 0 "
    "AND IFNULL(m.item_type, 0) = 0 "
    "AND IFNULL(m.is_finished, 1) = 1 "
    "AND IFNULL(m.is_system_message, 0) = 0)"
)
# How a tapback reads in "you ___ their last message".
_REACTION_VERBS: dict[int, str] = {
    2000: "loved",
    2001: "liked",
    2002: "disliked",
    2003: "laughed at",
    2004: "emphasized",
    2005: "questioned",
}
_REACTION_ADDED_SQL = "m.associated_message_type BETWEEN 2000 AND 2999"

# North American toll-free area codes: overwhelmingly automated senders.
_TOLL_FREE_PREFIXES = tuple(
    f"+1{code}" for code in ("800", "833", "844", "855", "866", "877", "888")
)
# RCS Business Messaging agents ("name_agent@rbm.goog"): brands, banks, codes.
_RCS_BUSINESS_SUFFIX = "@rbm.goog"
_SHORT_CODE_MAX_DIGITS = 6
_PREVIEW_CHARS = 160
_LAST_FROM_CHOICES = ("anyone", "me", "them")
_KIND_CHOICES = ("all", "direct", "group")


def _conversation_kind(style: Any, identifier: str | None = None) -> str:
    """Label a chat as group, business, or direct (one-to-one)."""
    if _int_or_none(style) == _GROUP_CHAT_STYLE:
        return "group"
    if identifier and str(identifier).lower().startswith(_BUSINESS_CHAT_PREFIX):
        return "business"
    return "direct"


def _automated_sender_reason(identifier: str) -> str | None:
    """Say why a one-to-one sender looks automated, or None for a person.

    Only structural signs count: a short code, a sender name instead of a
    number, a business chat, or a toll-free number. An unknown ordinary number
    is treated as a person; a stranger texting for the first time is exactly
    who should not be hidden.
    """
    ident = identifier.strip()
    if not ident:
        return None
    if ident.lower().startswith(_BUSINESS_CHAT_PREFIX):
        return "business chat"
    if ident.lower().endswith(_RCS_BUSINESS_SUFFIX):
        return "business sender"
    if is_email_handle(ident):
        return None
    if any(ch.isalpha() for ch in ident):
        return "sender name"
    digits = digits_only(ident)
    if digits and len(digits) <= _SHORT_CODE_MAX_DIGITS:
        return "short code"
    canonical = canonical_handle(ident) or ident
    if canonical.startswith(_TOLL_FREE_PREFIXES):
        return "toll-free number"
    return None


def _format_local_time(apple_ts: Any) -> str:
    """Render an Apple timestamp in local time, or "unknown"."""
    value = _int_or_none(apple_ts)
    if not value:
        return "unknown"
    try:
        return _from_apple_ns(value).astimezone().strftime("%Y-%m-%d %H:%M:%S")
    except (ValueError, OverflowError):
        return "unknown"


def _message_preview(row: dict[str, Any] | None) -> str:
    """One-line preview of a message row for a conversation listing."""
    if row is None:
        return ""
    body = row.get("text")
    if not body and row.get("attributedBody"):
        body = extract_body_from_attributed(row["attributedBody"])
    if not body:
        return "(no text)"
    if _is_attachment_placeholder_body(body):
        return "[attachment]"
    # Messages stands in one U+FFFC for each attachment in a message's text.
    stripped = str(body).strip()
    if stripped and all(ch in "\ufffc\ufffd" or ch.isspace() for ch in stripped):
        count = stripped.count("\ufffc")
        return f"[{count} attachments]" if count > 1 else "[attachment]"
    return neutralize_untrusted_text(" ".join(str(body).split()), _PREVIEW_CHARS)


def _max_or_none(*values: Any) -> int | None:
    """Largest of the given timestamps, ignoring missing ones."""
    present = [v for v in (_int_or_none(value) for value in values) if v is not None]
    return max(present) if present else None


def _load_conversations() -> tuple[list[dict[str, Any]] | None, str | None]:
    """Build one entry per conversation from every chat row.

    Returns ``(conversations, error)``. Messages keeps a separate chat row per
    service and per address, so a single person is often spread over several:
    chat rows for the same saved contact (or, for an unsaved sender, the same
    address) are merged into one conversation. Group chats are merged only
    with other rows of the same chat identifier.
    """
    chats = query_messages_db(
        "SELECT c.ROWID AS chat_row_id, c.chat_identifier AS chat_identifier, "
        "c.display_name AS display_name, c.style AS style FROM chat c",
    )
    if chats and "error" in chats[0]:
        return None, f"Error accessing chats: {chats[0]['error']}"

    stats = query_messages_db(
        f"""
        SELECT
            cmj.chat_id AS chat_row_id,
            COUNT(*) AS message_count,
            SUM(CASE WHEN {_UNREAD_MESSAGE_SQL} THEN 1 ELSE 0 END) AS unread_count,
            MAX(m.date) AS last_any,
            MAX(CASE WHEN {_REAL_MESSAGE_SQL} THEN m.date END) AS last_real,
            MAX(CASE WHEN {_REAL_MESSAGE_SQL} AND m.is_from_me = 1 THEN m.date END)
                AS last_me,
            MAX(CASE WHEN {_REAL_MESSAGE_SQL} AND m.is_from_me = 0 THEN m.date END)
                AS last_them,
            MAX(CASE WHEN {_REACTION_ADDED_SQL} AND m.is_from_me = 1 THEN m.date END)
                AS reacted_me,
            MAX(CASE WHEN {_REACTION_ADDED_SQL} AND m.is_from_me = 0 THEN m.date END)
                AS reacted_them
        FROM chat_message_join cmj
        JOIN message m ON m.ROWID = cmj.message_id
        GROUP BY cmj.chat_id
        """,
    )
    if stats and "error" in stats[0]:
        return None, f"Error accessing chats: {stats[0]['error']}"
    stats_by_chat = {
        chat_row_id: row
        for row in stats
        if (chat_row_id := _int_or_none(row.get("chat_row_id"))) is not None
    }

    members = query_messages_db(
        "SELECT chj.chat_id AS chat_row_id, h.id AS handle "
        "FROM chat_handle_join chj JOIN handle h ON h.ROWID = chj.handle_id "
        "ORDER BY chj.chat_id, h.ROWID",
    )
    handles_by_chat: dict[int, list[str]] = {}
    if members and "error" not in members[0]:
        for row in members:
            chat_row_id = _int_or_none(row.get("chat_row_id"))
            if chat_row_id is not None and row.get("handle"):
                handles_by_chat.setdefault(chat_row_id, []).append(str(row["handle"]))

    conversations: dict[tuple[str, str], dict[str, Any]] = {}
    for chat in chats:
        chat_row_id = _int_or_none(chat.get("chat_row_id"))
        if chat_row_id is None:
            continue
        chat_stats = stats_by_chat.get(chat_row_id)
        if chat_stats is None:
            continue  # a chat row with no messages is not a conversation
        identifier = str(chat.get("chat_identifier") or "")
        kind = _conversation_kind(chat.get("style"), identifier)
        handles = handles_by_chat.get(chat_row_id, [])

        name: str | None
        if kind == "group":
            key = ("group", identifier or str(chat_row_id))
            name = chat.get("display_name") or None
        else:
            address = handles[0] if handles else identifier
            person, name = _person_for_handle(address)
            key = ("person", person)
            if not name:
                # Business chats carry their name on the chat, not in Contacts.
                name = chat.get("display_name") or None

        conversation = conversations.get(key)
        if conversation is None:
            conversation = {
                "kind": kind,
                "name": name,
                "chat_row_ids": [],
                "chat_ids": [],
                "handles": [],
                "message_count": 0,
                "unread_count": 0,
                "last_any": None,
                "last_real": None,
                "last_me": None,
                "last_them": None,
                "reacted_me": None,
                "reacted_them": None,
            }
            conversations[key] = conversation
        conversation["name"] = conversation["name"] or name
        conversation["chat_row_ids"].append(chat_row_id)
        if identifier and identifier not in conversation["chat_ids"]:
            conversation["chat_ids"].append(identifier)
        for handle in handles:
            if handle not in conversation["handles"]:
                conversation["handles"].append(handle)
        conversation["message_count"] += (
            _int_or_none(chat_stats.get("message_count")) or 0
        )
        conversation["unread_count"] += (
            _int_or_none(chat_stats.get("unread_count")) or 0
        )
        for field in (
            "last_any",
            "last_real",
            "last_me",
            "last_them",
            "reacted_me",
            "reacted_them",
        ):
            conversation[field] = _max_or_none(
                conversation[field], chat_stats.get(field)
            )

    result = list(conversations.values())
    for conversation in result:
        last_me, last_them = conversation["last_me"], conversation["last_them"]
        if last_me is None and last_them is None:
            conversation["last_from"] = None
        elif last_them is None or (last_me is not None and last_me >= last_them):
            conversation["last_from"] = "me"
        else:
            conversation["last_from"] = "them"
        if conversation["kind"] == "group":
            conversation["automated"] = None
            if not conversation["name"]:
                conversation["name"] = _unnamed_group_label(conversation["handles"])
        else:
            addresses = conversation["handles"] or conversation["chat_ids"]
            reasons = [_automated_sender_reason(address) for address in addresses]
            conversation["automated"] = reasons[0] if reasons and all(reasons) else None
            if not conversation["name"]:
                conversation["name"] = addresses[0] if addresses else "unknown"
    return result, None


def _rows_by_chat_and_date(
    wanted: Sequence[tuple[Sequence[int], int]],
) -> dict[tuple[int, int], dict[str, Any]]:
    """Fetch message rows by ``(chat row id, date)`` for the dates in ``wanted``."""
    dates = sorted({date for _chat_row_ids, date in wanted})
    found: dict[tuple[int, int], dict[str, Any]] = {}
    for start in range(0, len(dates), 400):
        chunk = dates[start : start + 400]
        placeholders = ", ".join("?" for _ in chunk)
        rows = query_messages_db(
            f"""
            SELECT
                cmj.chat_id AS chat_row_id,
                m.ROWID AS message_row_id,
                m.guid AS guid,
                m.date AS date,
                m.text AS text,
                m.attributedBody AS attributedBody,
                m.is_from_me AS is_from_me,
                m.handle_id AS handle_id,
                m.associated_message_type AS associated_message_type,
                m.associated_message_guid AS associated_message_guid
            FROM message m
            JOIN chat_message_join cmj ON cmj.message_id = m.ROWID
            WHERE m.date IN ({placeholders})
            """,
            tuple(chunk),
        )
        if not rows or "error" in rows[0]:
            continue
        for row in rows:
            chat_row_id = _int_or_none(row.get("chat_row_id"))
            date = _int_or_none(row.get("date"))
            if chat_row_id is not None and date is not None:
                found.setdefault((chat_row_id, date), row)
    return found


def _count_waiting_messages(chat_row_ids: Sequence[int], since: int | None) -> int:
    """Count real messages from the other side newer than ``since``."""
    placeholders = ", ".join("?" for _ in chat_row_ids)
    rows = query_messages_db(
        f"""
        SELECT COUNT(*) AS waiting
        FROM chat_message_join cmj
        JOIN message m ON m.ROWID = cmj.message_id
        WHERE cmj.chat_id IN ({placeholders})
          AND m.is_from_me = 0
          AND {_REAL_MESSAGE_SQL}
          AND m.date > ?
        """,
        (*chat_row_ids, since or 0),
    )
    if not rows or "error" in rows[0]:
        return 0
    return _int_or_none(rows[0].get("waiting")) or 0


def _describe_conversation(
    position: int,
    conversation: dict[str, Any],
    rows: dict[tuple[int, int], dict[str, Any]],
) -> list[str]:
    """Render one conversation as a headline plus indented detail lines."""

    def row_at(date: int | None) -> dict[str, Any] | None:
        if date is None:
            return None
        for chat_row_id in conversation["chat_row_ids"]:
            row = rows.get((chat_row_id, date))
            if row is not None:
                return row
        return None

    is_group = conversation["kind"] == "group"
    last_real, last_from = conversation["last_real"], conversation["last_from"]
    last_me, last_them = conversation["last_me"], conversation["last_them"]
    last_row = row_at(last_real)
    name = neutralize_untrusted_text(str(conversation["name"]))
    shown_name = f"[{name}]" if is_group else name

    if last_from == "me":
        sender = "you"
    elif is_group and last_row is not None:
        sender = neutralize_untrusted_text(get_contact_name(last_row.get("handle_id")))
    else:
        sender = "them"
    if last_real is None:
        headline = "reactions only, no messages"
    else:
        headline = (
            f"last message {_format_local_time(last_real)} from {sender}: "
            f'"{_message_preview(last_row)}"'
        )
    lines = [f"{position}. {shown_name} [{conversation['kind']}] - {headline}"]

    chat_ids = ", ".join(neutralize_untrusted_text(c) for c in conversation["chat_ids"])
    details = [f"chat ID: {chat_ids or 'unknown'}"]
    if is_group:
        details.append(f"{len(conversation['handles'])} other participant(s)")
    elif conversation["handles"] != conversation["chat_ids"]:
        handles = ", ".join(
            neutralize_untrusted_text(h) for h in conversation["handles"]
        )
        details.append(f"handles: {handles}")
    details.append(
        f"{conversation['message_count']} message(s), "
        f"{conversation['unread_count']} unread",
    )
    if conversation["automated"]:
        details.append(f"automated sender ({conversation['automated']})")
    lines.append("   " + " | ".join(details))

    other_side = "them" if not is_group else "others"
    # In a group nobody is owed an answer in particular, so only one-to-one
    # threads are described as awaiting a reply.
    lead = "others wrote last" if is_group else "awaiting your reply"
    if last_from == "them":
        waiting = _count_waiting_messages(conversation["chat_row_ids"], last_me)
        if last_me is None:
            lines.append(
                f"   {lead}: {waiting} message(s) from {other_side}; "
                "you have never written in this conversation",
            )
        else:
            lines.append(
                f"   {lead}: {waiting} message(s) from {other_side} "
                f"since your last on {_format_local_time(last_me)}: "
                f'"{_message_preview(row_at(last_me))}"',
            )
        reaction = _reaction_note(
            row_at(conversation["reacted_me"]),
            last_row,
            who="you",
            whose="their",
        )
    elif last_from == "me":
        if last_them is None:
            lines.append(f"   you wrote last; no messages from {other_side} yet")
        else:
            lines.append(
                f"   you wrote last; their last was {_format_local_time(last_them)}: "
                f'"{_message_preview(row_at(last_them))}"',
            )
        reaction = _reaction_note(
            row_at(conversation["reacted_them"]),
            last_row,
            who="they",
            whose="your",
        )
    else:
        reaction = None
    if reaction:
        lines.append(f"   {reaction}")
    return lines


def _reaction_note(
    reaction_row: dict[str, Any] | None,
    last_row: dict[str, Any] | None,
    *,
    who: str,
    whose: str,
) -> str | None:
    """Describe a tapback left after the last real message, if there is one.

    A tapback is not a reply, but it does show the message was seen, which is
    worth knowing when judging whether a conversation is waiting on someone.
    """
    if reaction_row is None or last_row is None:
        return None
    reacted_at = _int_or_none(reaction_row.get("date"))
    last_at = _int_or_none(last_row.get("date"))
    if reacted_at is None or last_at is None or reacted_at <= last_at:
        return None
    code = _int_or_none(reaction_row.get("associated_message_type")) or 0
    label = _REACTION_VERBS.get(code, "reacted to")
    target = str(reaction_row.get("associated_message_guid") or "")
    last_guid = str(last_row.get("guid") or "")
    if last_guid and target.endswith(last_guid):
        return f"{who} {label} {whose} last message (a tapback, not a reply)"
    return f"{who} {label} an earlier message afterwards (a tapback, not a reply)"


@bound_untrusted_output
def list_conversations(
    limit: int = 50,
    unread_only: bool = False,
    *,
    offset: int = 0,
    kind: str = "all",
    last_from: str = "anyone",
    include_automated: bool = False,
    start_date: str | None = None,
    end_date: str | None = None,
) -> str:
    """List conversations, most recent activity first, one per person or group.

    Unlike ``get_chat_mapping`` (named group chats only), this covers 1:1,
    business, and group threads. Each entry names the other person or group,
    says who wrote last and what, and gives the chat ID to read the thread with
    ``get_recent_messages``. One person's separate chat rows (phone and email,
    iMessage and SMS) are merged into a single entry.

    ``last_from`` is how to ask who is waiting on whom: ``"them"`` lists the
    conversations where the other side wrote last (waiting on a reply from the
    user) and ``"me"`` the ones where the user wrote last. Tapbacks are not
    messages, so they never change who wrote last; they are noted on the
    entry. Nothing is judged beyond that: a thread ending in "thanks!" is
    still listed, and deciding whether it needs an answer is left to the
    reader.

    Args:
        limit: Maximum number of conversations to return (default 50).
        unread_only: Return only conversations with at least one unread message.
        offset: Number of conversations to skip, for paging.
        kind: "all", "direct" (one-to-one and business), or "group".
        last_from: "anyone", "me", or "them" - who sent the last message.
        include_automated: Include short codes, sender names, business chats
            and toll-free numbers, which are hidden by default.
        start_date: Inclusive ISO date "YYYY-MM-DD" (UTC). Keeps conversations
            whose last message is on or after it. Optional.
        end_date: Inclusive ISO date "YYYY-MM-DD" (UTC). Keeps conversations
            whose last message is on or before it. Optional.

    """
    if limit <= 0:
        return "Error: limit must be positive."
    if limit > _MAX_MESSAGE_LIMIT:
        return f"Error: limit must be at most {_MAX_MESSAGE_LIMIT}."
    if offset < 0:
        return "Error: offset cannot be negative."
    if kind not in _KIND_CHOICES:
        return f"Error: kind must be one of {', '.join(_KIND_CHOICES)}."
    if last_from not in _LAST_FROM_CHOICES:
        return f"Error: last_from must be one of {', '.join(_LAST_FROM_CHOICES)}."
    start_ns: int | None = None
    end_ns: int | None = None
    if start_date:
        parsed = _parse_iso_date(start_date)
        if parsed is None:
            return f"Error: start_date must be YYYY-MM-DD, got '{start_date}'."
        start_ns = _to_apple_ns(parsed)
    if end_date:
        parsed = _parse_iso_date(end_date)
        if parsed is None:
            return f"Error: end_date must be YYYY-MM-DD, got '{end_date}'."
        end_ns = _to_apple_ns(parsed + timedelta(days=1))

    conversations, error = _load_conversations()
    if conversations is None:
        return error or "Error accessing chats."
    if not conversations:
        return "No conversations found."

    hidden_automated = 0
    matching: list[dict[str, Any]] = []
    for conversation in conversations:
        activity = conversation["last_real"] or conversation["last_any"] or 0
        conversation["activity"] = activity
        if kind == "direct" and conversation["kind"] == "group":
            continue
        if kind == "group" and conversation["kind"] != "group":
            continue
        if unread_only and not conversation["unread_count"]:
            continue
        if last_from != "anyone" and conversation["last_from"] != last_from:
            continue
        if start_ns is not None and activity < start_ns:
            continue
        if end_ns is not None and activity >= end_ns:
            continue
        if conversation["automated"] and not include_automated:
            hidden_automated += 1
            continue
        matching.append(conversation)

    hidden_note = (
        f"({hidden_automated} automated conversation(s) hidden - short codes, "
        "sender names, business chats, toll-free numbers; pass "
        "include_automated=true to list them.)"
        if hidden_automated
        else ""
    )
    if not matching:
        empty = "No conversations match these filters."
        if unread_only:
            empty = "No conversations with unread messages found."
        return f"{empty}\n{hidden_note}".strip()

    matching.sort(key=operator.itemgetter("activity"), reverse=True)
    page = matching[offset : offset + limit]
    if not page:
        return (
            f"No conversations at offset {offset}; {len(matching)} match these "
            "filters."
        )

    wanted: list[tuple[Sequence[int], int]] = [
        (conversation["chat_row_ids"], date)
        for conversation in page
        for date in (
            conversation["last_real"],
            conversation["last_me"],
            conversation["last_them"],
            conversation["reacted_me"],
            conversation["reacted_them"],
        )
        if date is not None
    ]
    rows = _rows_by_chat_and_date(wanted)

    newest = _max_or_none(*(c["last_any"] for c in conversations))
    lines = [
        f"Conversations {offset + 1}-{offset + len(page)} of {len(matching)}, most "
        f"recent first. Newest message in the database: {_format_local_time(newest)} "
        "(a reply sent from another device shows up only once it has synced "
        "to this Mac).",
    ]
    for index, conversation in enumerate(page):
        lines.extend(_describe_conversation(offset + index + 1, conversation, rows))
    remaining = len(matching) - (offset + len(page))
    if remaining > 0:
        lines.append(
            f"({remaining} more conversation(s) match - call again with "
            f"offset={offset + len(page)}.)",
        )
    if hidden_note:
        lines.append(hidden_note)
    return "\n".join(lines)


def wait_for_new_messages(
    since_rowid: int = 0,
    timeout_seconds: float = 30.0,
    poll_interval: float = 1.0,
    contact: str | None = None,
    chat_id: str | None = None,
) -> str:
    """Block until a message newer than ``since_rowid`` exists, or time out.

    An MCP stdio server cannot push, so this is a bounded poll: it returns the
    new messages as soon as any appear, or a timeout notice. Call it in a loop,
    passing the highest ROWID returned last time as the next ``since_rowid``.

    Args:
        since_rowid: Cursor; only messages with a greater ROWID are returned.
        timeout_seconds: How long to wait before giving up (max 300).
        poll_interval: Seconds between database polls.
        contact: Optional contact filter, as in ``get_recent_messages``.
        chat_id: Optional conversation filter, as in ``get_recent_messages``.

    """
    if since_rowid < 0:
        return "Error: since_rowid cannot be negative."
    if timeout_seconds <= 0 or timeout_seconds > _MAX_WAIT_SECONDS:
        return f"Error: timeout_seconds must be between 0 and {_MAX_WAIT_SECONDS}."
    if poll_interval <= 0:
        return "Error: poll_interval must be positive."

    deadline = time.monotonic() + timeout_seconds
    while True:
        rows = query_messages_db(
            "SELECT COALESCE(MAX(m.ROWID), 0) AS max_rowid FROM message m "
            "WHERE m.ROWID > ?",
            (since_rowid,),
        )
        max_rowid = 0
        if rows and "error" not in rows[0]:
            try:
                max_rowid = int(rows[0].get("max_rowid") or 0)
            except (TypeError, ValueError):
                max_rowid = 0
        if max_rowid > since_rowid:
            return get_recent_messages(
                since_rowid=since_rowid,
                contact=contact,
                chat_id=chat_id,
                limit=_WAIT_BATCH_LIMIT,
            )

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return (
                f"No new messages arrived within {timeout_seconds:g} seconds "
                f"(cursor ROWID {since_rowid})."
            )
        time.sleep(min(poll_interval, remaining))


# ---------------------------------------------------------------------------
# Read state: mark a conversation read or unread
# ---------------------------------------------------------------------------
# Messages has no scripting command and no Shortcuts action for read state, and
# chat.db is never written. What is left is the app's own window: open the
# conversation with the link formats Messages itself uses, then press
# Conversation > Mark as Unread / Mark as Read by name. That needs
# Accessibility permission, puts Messages in front for a few seconds, and
# marking a conversation read can send a read receipt, so the tool exists only
# when MARK_READ_ENV is set.

_READ_STATE_PHONE_RE = re.compile(r"^\+?\d{3,20}$")
_READ_STATE_EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")
_READ_STATE_GROUP_ID_RE = re.compile(r"^[A-Za-z0-9]{6,64}$")
_READ_STATE_SCRIPT_TIMEOUT_SECONDS = 45
# How long to wait for chat.db to show what Messages just did.
_READ_STATE_CONFIRM_TRIES = 8
_READ_STATE_CONFIRM_DELAY_SECONDS = 0.5

# The script starts from a blank new message so that a link Messages cannot
# resolve leaves that blank window on screen rather than whichever
# conversation was selected before; the window title changing is the proof
# that the wanted conversation opened. The Conversation menu names the action
# that is possible ("Mark as Read" on an unread conversation), which is how
# the state is read and how the result is checked. The window is closed
# afterwards: a conversation left on screen has its new messages marked read.
_READ_STATE_SCRIPT = """
on currentState()
	-- Messages renames the item while this runs; a read that lands in the
	-- middle of that fails and counts as "unknown", and the caller asks again.
	try
		tell application "System Events" to tell process "Messages"
			set conversationMenu to menu 1 of menu bar item "Conversation" of menu bar 1
			if exists menu item "Mark as Read" of conversationMenu then return "unread"
			if exists menu item "Mark as Unread" of conversationMenu then
				if enabled of menu item "Mark as Unread" of conversationMenu then return "read"
			end if
		end tell
	end try
	return "unknown"
end currentState

on waitForState(wantedState, tries)
	repeat tries times
		if my currentState() is wantedState then return true
		delay 0.1
	end repeat
	return false
end waitForState

on pressConversationItem(itemName)
	-- If the item is gone the state already changed; the check after decides.
	try
		tell application "System Events" to tell process "Messages"
			click menu item itemName of menu 1 of menu bar item "Conversation" of menu bar 1
		end tell
	end try
end pressConversationItem

on tidyUp(frontBefore)
	try
		tell application "System Events" to tell process "Messages"
			if (count of windows) > 0 then click menu item "Close" of menu 1 of menu bar item "File" of menu bar 1
		end tell
	end try
	try
		if frontBefore is not "" and frontBefore is not "Messages" then
			tell application "System Events" to set frontmost of (first application process whose name is frontBefore) to true
		end if
	end try
end tidyUp

on run
	set theLink to "@@LINK@@"
	set wanted to "@@STATE@@"
	set frontBefore to ""
	try
		with timeout of 30 seconds
			tell application "System Events"
				try
					set frontBefore to name of first application process whose frontmost is true
				end try
			end tell
			tell application "Messages" to activate
			set blankTitle to ""
			tell application "System Events" to tell process "Messages"
				-- Messages may only just have been launched.
				repeat 80 times
					if exists menu bar item "File" of menu bar 1 then exit repeat
					delay 0.1
				end repeat
				click menu item "New Message" of menu 1 of menu bar item "File" of menu bar 1
				repeat 40 times
					if (count of windows) > 0 then exit repeat
					delay 0.1
				end repeat
				if (count of windows) is 0 then
					my tidyUp(frontBefore)
					return "error|no-window|"
				end if
				delay 0.3
				set blankTitle to name of window 1
				if blankTitle is missing value then set blankTitle to ""
			end tell
			open location theLink
			set shownTitle to ""
			set opened to false
			tell application "System Events" to tell process "Messages"
				repeat 40 times
					delay 0.1
					if (count of windows) > 0 then
						set shownTitle to name of window 1
						if shownTitle is missing value then set shownTitle to ""
						if shownTitle is not "" and shownTitle is not blankTitle then
							set opened to true
							exit repeat
						end if
					end if
				end repeat
			end tell
			if not opened then
				my tidyUp(frontBefore)
				return "error|not-opened|"
			end if
			-- Showing a conversation marks it read; let that settle before acting.
			delay 1.0
			set startState to "unknown"
			repeat 30 times
				set startState to my currentState()
				if startState is not "unknown" then exit repeat
				delay 0.1
			end repeat
			set outcome to ""
			if startState is "unknown" then
				set outcome to "no-menu"
			else if wanted is "unread" then
				if startState is "unread" then
					set outcome to "already"
				else
					my pressConversationItem("Mark as Unread")
					if my waitForState("unread", 30) then
						set outcome to "changed"
					else
						set outcome to "no-effect"
					end if
				end if
			else
				if startState is "unread" then my pressConversationItem("Mark as Read")
				if my waitForState("read", 30) then
					set outcome to "changed"
				else
					set outcome to "no-effect"
				end if
			end if
			my tidyUp(frontBefore)
			if outcome is "no-menu" then return "error|no-menu|" & shownTitle
			return "ok|" & outcome & "|" & shownTitle
		end timeout
	on error errorText number errorNumber
		my tidyUp(frontBefore)
		return "error|script|" & errorNumber & ": " & errorText
	end try
end run
"""


def _conversation_link(identifier: str | None, is_group: bool) -> str | None:
    """Return the Messages link that opens one conversation, or None.

    Only identifiers made of characters that are safe in a URL and in an
    AppleScript string are accepted, so nothing read from the database is
    interpolated unchecked. Business chats and other unusual identifiers have
    no known link and are refused.
    """
    ident = str(identifier or "").strip()
    if is_group:
        if _READ_STATE_GROUP_ID_RE.match(ident):
            return f"sms://open?groupid={ident}"
        return None
    if _READ_STATE_PHONE_RE.match(ident) or _READ_STATE_EMAIL_RE.match(ident):
        return "messages://open?addresses=" + urllib.parse.quote(ident, safe="@.")
    return None


def _read_state_chats(chat_row_ids: Sequence[int], state: str) -> list[dict[str, Any]]:
    """Chat rows of one conversation, the one to open first.

    One person can have several chat rows (phone and email, iMessage and SMS).
    To mark read, a row that holds unread messages comes first; to mark
    unread, a row that has incoming messages at all. Ties go to the row used
    most recently.
    """
    placeholders = ", ".join("?" for _ in chat_row_ids)
    in_chat = (
        "SELECT COUNT(*) FROM chat_message_join cmj "
        "JOIN message m ON m.ROWID = cmj.message_id "
        "WHERE cmj.chat_id = c.ROWID AND "
    )
    rows = query_messages_db(
        f"""
        SELECT
            c.ROWID AS chat_row_id,
            c.chat_identifier AS chat_identifier,
            c.style AS style,
            (
                SELECT MAX(m.date)
                FROM chat_message_join cmj
                JOIN message m ON m.ROWID = cmj.message_id
                WHERE cmj.chat_id = c.ROWID
            ) AS last_date,
            ({in_chat} m.is_from_me = 0) AS inbound_count,
            ({in_chat} {_UNREAD_MESSAGE_SQL}) AS unread_count
        FROM chat c
        WHERE c.ROWID IN ({placeholders})
        """,
        tuple(chat_row_ids),
    )
    if not rows or "error" in rows[0]:
        return []
    relevant = "unread_count" if state == "read" else "inbound_count"
    return sorted(
        rows,
        key=lambda row: (
            bool(_int_or_none(row.get(relevant))),
            _int_or_none(row.get("last_date")) or 0,
        ),
        reverse=True,
    )


def _unread_count_in_chats(chat_row_ids: Sequence[int]) -> int | None:
    """Unread inbound messages across one conversation's chats (None on error)."""
    placeholders = ", ".join("?" for _ in chat_row_ids)
    rows = query_messages_db(
        f"""
        SELECT COUNT(*) AS unread
        FROM message m
        JOIN chat_message_join cmj ON cmj.message_id = m.ROWID
        WHERE cmj.chat_id IN ({placeholders})
          AND {_UNREAD_MESSAGE_SQL}
        """,
        tuple(chat_row_ids),
    )
    if not rows or "error" in rows[0]:
        return None
    return _int_or_none(rows[0].get("unread")) or 0


def _drive_read_state(link: str, state: str) -> tuple[str, str, str]:
    """Run the Messages window script. Returns (status, detail, window title)."""
    script = _READ_STATE_SCRIPT.replace("@@LINK@@", escape_applescript(link)).replace(
        "@@STATE@@",
        "unread" if state == "unread" else "read",
    )
    raw = run_applescript(script, timeout=_READ_STATE_SCRIPT_TIMEOUT_SECONDS)
    if raw.startswith("Error:"):
        return "error", "script|" + raw[len("Error:") :].strip(), ""
    status, _, rest = raw.partition("|")
    detail, _, title = rest.partition("|")
    if status == "error" and detail == "script":
        return "error", "script|" + title, ""
    if status not in {"ok", "error"}:
        return "error", "script|unexpected reply from the Messages script", ""
    return status, detail, title


def _read_state_failure(detail: str) -> str:
    """Turn a script failure into what the person has to do about it."""
    kind, _, text = detail.partition("|")
    lowered = text.lower()
    nothing = "Nothing was changed."
    if kind == "not-opened":
        return (
            "Error: Messages did not open this conversation from its link, so "
            f"its read state was left alone. {nothing}"
        )
    if kind == "no-window":
        return (
            "Error: Messages did not open a window (is the Mac logged in and "
            f"unlocked?). {nothing}"
        )
    if kind == "no-menu":
        return (
            "Error: Messages showed the conversation but its Conversation menu "
            "offered neither Mark as Unread nor Mark as Read. This relies on "
            f"the English menu names. {nothing}"
        )
    if "assistive" in lowered or "-25211" in text or "-1719" in text:
        return (
            "Error: macOS blocked control of the Messages window. Allow the "
            "app or program that runs this server under System Settings > "
            f"Privacy & Security > Accessibility, then try again. {nothing}"
        )
    if "not authorized" in lowered or "-1743" in text:
        return (
            "Error: macOS blocked the automation. Allow the app or program "
            "that runs this server to control System Events and Messages "
            "under System Settings > Privacy & Security > Automation, then "
            f"try again. {nothing}"
        )
    if "-1728" in text or "can’t get menu" in lowered or "can't get menu" in lowered:
        return (
            "Error: Messages' menus were not as expected. This relies on the "
            "English menu names File > New Message and Conversation > Mark as "
            "Unread / Mark as Read. The read state may not have changed."
        )
    if "timed out" in lowered:
        return (
            "Error: Messages did not respond in time (a macOS permission "
            "prompt may be waiting on screen). The read state may not have "
            "changed."
        )
    shown = neutralize_untrusted_text(text, max_chars=200)
    return f"Error: could not change the read state: {shown}"


def _confirmed_unread_count(
    chat_row_ids: Sequence[int],
    state: str,
) -> int | None:
    """Unread count once chat.db shows the wanted state, else the last seen."""
    count: int | None = None
    for attempt in range(_READ_STATE_CONFIRM_TRIES):
        count = _unread_count_in_chats(chat_row_ids)
        if count is None:
            return None
        if (state == "read" and count == 0) or (state == "unread" and count > 0):
            return count
        if attempt + 1 < _READ_STATE_CONFIRM_TRIES:
            time.sleep(_READ_STATE_CONFIRM_DELAY_SECONDS)
    return count


def set_conversation_read_state(
    state: str,
    contact: str | None = None,
    chat_id: str | None = None,
) -> str:
    """Mark one conversation read or unread through the Messages window.

    Off unless ``MARK_READ_ENV`` is set, and always off in read-only mode.
    The conversation is named the same way as for reading: a contact name,
    phone number or email for a one-to-one conversation, or a chat ID. The
    result is checked against chat.db, which this never writes.
    """
    if is_read_only():
        return "Error: read-only mode is on; the read state was left alone."
    if not mark_read_allowed():
        return (
            "Error: marking conversations read or unread is switched off. "
            "Start the server with --allow-mark-read, or set "
            f"{MARK_READ_ENV}=1, to turn it on."
        )
    wanted = str(state or "").strip().lower()
    if wanted not in {"read", "unread"}:
        return 'Error: state must be "read" or "unread".'
    if not (contact and str(contact).strip()) and not (
        chat_id and str(chat_id).strip()
    ):
        return "Error: name the conversation with contact or chat_id."

    scope = _resolve_message_scope(contact, chat_id)
    if scope.error:
        return scope.error
    label = neutralize_untrusted_text(
        str(scope.chat_display_name or contact or chat_id),
        max_chars=120,
    )
    if not scope.chat_row_ids:
        return f"Error: no conversation found for '{label}'. Nothing was changed."

    link = None
    for chat in _read_state_chats(scope.chat_row_ids, wanted):
        link = _conversation_link(
            chat.get("chat_identifier"),
            _int_or_none(chat.get("style")) == _GROUP_CHAT_STYLE,
        )
        if link:
            break
    if not link:
        return (
            f"Error: Messages has no link that opens the conversation '{label}' "
            "(business chats cannot be opened this way). Nothing was changed."
        )

    before = _unread_count_in_chats(scope.chat_row_ids)
    notes = f" {scope.note}" if scope.note else ""
    if wanted == "read" and before == 0:
        return f"'{label}' has no unread messages; nothing to do.{notes}"
    if wanted == "unread" and before:
        return f"'{label}' is already unread ({before} unread); nothing to do.{notes}"

    status, detail, title = _drive_read_state(link, wanted)
    if status != "ok":
        return _read_state_failure(detail if "|" in detail else f"{detail}|")
    shown = neutralize_untrusted_text(title, max_chars=120)
    after = _confirmed_unread_count(scope.chat_row_ids, wanted)

    if wanted == "unread":
        if detail == "no-effect":
            return (
                f"Messages did not mark '{label}' unread. A conversation with "
                f"no incoming messages cannot be unread.{notes}"
            )
        if after:
            return (
                f"Marked '{label}' unread (Messages showed \"{shown}\"; the "
                f"database now lists {after} unread).{notes}"
            )
        return (
            f"Messages accepted Mark as Unread for '{label}' (it showed "
            f'"{shown}"), but the database does not show it as unread yet.{notes}'
        )

    was = f"{before} unread before" if before else "unread count unknown before"
    if detail == "no-effect" or (after is not None and after > 0):
        still = f"{after} unread" if after else "it still shows as unread"
        return (
            f"Messages showed '{label}' (as \"{shown}\") but it is not marked "
            f"read: {still}.{notes}"
        )
    return (
        f"Marked '{label}' read ({was}; Messages showed \"{shown}\"). If read "
        f"receipts are on for this conversation, the sender now sees it as "
        f"read.{notes}"
    )


# Maximum number of messages returned by a single fuzzy search query.
# A soft cap — if hit, the user is told results were truncated.
_FUZZY_SEARCH_SOFT_CAP = 10_000


def _escape_like(term: str) -> str:
    """Escape SQL LIKE wildcards so the term is matched literally."""
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


@bound_untrusted_output
def fuzzy_search_messages(
    search_term: str,
    hours: int = 720,
    threshold: float = 0.6,  # Default threshold adjusted for thefuzz
    *,
    contact: str | None = None,
    chat_id: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    limit: int = 100,
    include_group_chats: bool = False,
) -> str:
    """Fuzzy search for messages containing the search_term within the last N hours.

    Args:
        search_term: The string to search for in message content.
        hours: Number of hours to look back (default: 720, i.e. 30 days).
               Use 0 to search all messages with no time limit. Ignored when
               ``start_date`` or ``end_date`` is given.
        threshold: Minimum similarity score (0.0-1.0) to consider a match
            (default: 0.6 for WRatio). A lower threshold allows for more
            lenient matching.
        contact: Restrict the search to one contact, phone number, email, or
            "contact:N" selector.
        chat_id: Restrict the search to one conversation from tool_get_chats.
        start_date: Inclusive ISO date "YYYY-MM-DD" (UTC). Optional.
        end_date: Inclusive ISO date "YYYY-MM-DD" (UTC). Optional.
        limit: Maximum number of ranked matches to return (default: 100).
        include_group_chats: With ``contact``, also search what that person
            wrote in group chats, not only the one-to-one conversation.

    Returns:
        Formatted string with matching messages and scores, or an error
        message when there are no results.

    """
    # Input validation
    if not search_term or not search_term.strip():
        return "Error: Search term cannot be empty."

    if hours < 0:
        return "Error: Hours cannot be negative. Please provide a positive number."

    # Prevent integer overflow - limit to reasonable maximum (10 years)
    max_hours = 10 * 365 * 24  # 87,600 hours
    if hours > max_hours:
        return (
            "Error: Hours value too large. Maximum allowed is "
            f"{max_hours} hours (10 years)."
        )
    if not 0.0 <= threshold <= 1.0:
        return "Error: Threshold must be between 0.0 and 1.0."
    if limit <= 0:
        return "Error: limit must be positive."

    scope = _resolve_message_scope(
        contact,
        chat_id,
        include_group_chats=include_group_chats,
    )
    if scope.error is not None:
        return scope.error

    # Build the SQL query — use a LIKE pre-filter on the text column to let
    # SQLite do the heavy lifting for exact substring matches.  Messages
    # stored only in attributedBody (binary blob) cannot be LIKE-searched,
    # so we also fetch those and filter in Python.
    escaped_term = _escape_like(search_term)
    like_param = f"%{escaped_term}%"

    like_clause = (
        "(m.text LIKE ? ESCAPE '\\' OR "
        "(m.text IS NULL AND m.attributedBody IS NOT NULL))"
    )
    # Time window: explicit dates replace the rolling `hours` window.
    time_clauses, time_params, date_error = _date_range_clauses(
        start_date,
        end_date,
    )
    if date_error is not None:
        return date_error
    if time_clauses:
        time_desc = f"{start_date or 'the beginning'} to {end_date or 'now'}"
    elif hours == 0:
        time_desc = "all time"
    else:
        hours_ago_dt = datetime.now(timezone.utc) - timedelta(hours=hours)
        # String-bind the Apple-ns timestamp to avoid SQLite integer overflow.
        time_clauses = ["CAST(m.date AS TEXT) > ?"]
        time_params = [str(_to_apple_ns(hours_ago_dt))]
        time_desc = f"the last {hours} hours"

    where_clauses = [*time_clauses, like_clause]
    params_list: list[Any] = [*time_params, like_param]

    scope_clause, scope_params = scope.where()
    if scope_clause:
        where_clauses.append(scope_clause)
        params_list.extend(scope_params)

    # Ranking happens in Python, so fetch a multiple of the requested page and
    # keep the existing soft cap as the ceiling on one query's cost.
    fetch_limit = min(_FUZZY_SEARCH_SOFT_CAP, max(limit * 10, 500))
    params_list.append(fetch_limit)
    where_sql = " AND ".join(where_clauses)
    query = f"""
    SELECT
        m.ROWID,
        m.date,
        m.text,
        m.attributedBody,
        m.is_from_me,
        m.handle_id,
        m.cache_roomnames,
        m.service,
        m.is_read,
        m.is_sent,
        m.is_delivered,
        m.associated_message_type,
        m.thread_originator_guid
    FROM
        message m
    WHERE
        {where_sql}
    ORDER BY m.date DESC
    LIMIT ?
    """
    params = tuple(params_list)

    raw_messages = query_messages_db(query, params)

    if not raw_messages:
        return f"No messages found in {time_desc} to search."
    if "error" in raw_messages[0]:
        return f"Error accessing messages: {raw_messages[0]['error']}"

    message_candidates: list[tuple[str, dict[str, Any]]] = []
    for msg_dict in raw_messages:
        body = msg_dict.get("text") or extract_body_from_attributed(
            msg_dict.get("attributedBody"),
        )
        if body and body.strip():
            message_candidates.append((body, msg_dict))

    if not message_candidates:
        return f"No message content found to search in {time_desc}."

    # --- Two-pass matching: exact substring first, then fuzzy ---
    cleaned_search_term = _clean_text(search_term).lower()
    # thefuzz scores are 0-100. Scale the input threshold (0.0-1.0).
    scaled_threshold = threshold * 100

    matched_messages_with_scores: list[tuple[str, dict[str, Any], float]] = []
    for original_message_text, msg_dict_value in message_candidates:
        cleaned_candidate_text = _clean_text(original_message_text).lower()

        # Pass 1: exact substring match gets a perfect score
        if cleaned_search_term in cleaned_candidate_text:
            score_normalised = 1.0
        else:
            # Pass 2: fuzzy match via WRatio
            score_from_thefuzz = fuzz.WRatio(
                cleaned_search_term,
                cleaned_candidate_text,
            )
            if score_from_thefuzz < scaled_threshold:
                continue
            score_normalised = score_from_thefuzz / 100.0

        matched_messages_with_scores.append(
            (original_message_text, msg_dict_value, score_normalised),
        )

    matched_messages_with_scores.sort(
        key=operator.itemgetter(2),
        reverse=True,
    )  # Sort by score desc

    if not matched_messages_with_scores:
        return (
            f"No messages found matching '{search_term}' with a threshold "
            f"of {threshold} in {time_desc}."
        )

    fetch_truncated = len(raw_messages) >= fetch_limit
    results_truncated = len(matched_messages_with_scores) > limit
    matched_messages_with_scores = matched_messages_with_scores[:limit]

    chat_mapping = get_chat_mapping()

    # Bulk-fetch attachments for all matched message ROWIDs in one query
    # (Tier 1 progressive disclosure).
    matched_ids: list[int] = [
        m[1]["ROWID"]
        for m in matched_messages_with_scores
        if m[1].get("ROWID") is not None
    ]
    attachments_by_msg = _attachments_for_message_ids(matched_ids)
    chat_contexts = _chat_context_for_message_ids(matched_ids)
    chat_labels = _chat_labels(chat_contexts)
    shown_labels: list[dict[str, Any]] = []

    formatted_results: list[str] = []
    for _matched_text, msg_dict, score in matched_messages_with_scores:
        original_body = (
            msg_dict.get("text")
            or extract_body_from_attributed(msg_dict.get("attributedBody"))
            or "[No displayable content]"
        )
        if _is_attachment_placeholder_body(original_body):
            original_body = "[attachment]"
        date_val = _from_apple_ns(int(msg_dict["date"]))
        date_str = date_val.astimezone().strftime("%Y-%m-%d %H:%M:%S")

        chat_label = _label_for_message(msg_dict, chat_contexts, chat_labels)
        if chat_label is not None and chat_label not in shown_labels:
            shown_labels.append(chat_label)
        direction = _message_direction(msg_dict, chat_label)
        metadata = _message_metadata_tags(msg_dict)
        cache_roomnames = msg_dict.get("cache_roomnames")
        group_chat_name = chat_mapping.get(cache_roomnames) if cache_roomnames else None
        if not group_chat_name and chat_label is not None and chat_label["is_group"]:
            group_chat_name = chat_label["name"]
        message_prefix = f"[{date_str}] (Score: {score:.2f})" + (
            f" [{group_chat_name}]" if group_chat_name else ""
        )
        message_rowid = msg_dict.get("ROWID")
        attachment_summary = _format_attachment_summary(
            attachments_by_msg.get(message_rowid, []) if message_rowid else [],
        )
        original_body = _sanitize_message_body(original_body)
        formatted_results.append(
            f"{message_prefix} {direction}{metadata}: {original_body}"
            f"{attachment_summary}",
        )

    header = (
        f"Found {len(matched_messages_with_scores)} messages "
        f"matching '{search_term}':\n"
    )
    if fetch_truncated:
        header += (
            f"(Search stopped after {fetch_limit} candidate messages — try a "
            "shorter time window for more precise results.)\n"
        )
    if results_truncated:
        header += (
            f"(Showing the {limit} best matches; raise 'limit' or narrow the "
            "time window for more.)\n"
        )
    if scope.note:
        header += scope.note + "\n"
    legend = _chat_legend(shown_labels)
    if legend:
        header += "\n".join(legend) + "\n"
    return header + "\n".join(formatted_results)


def _check_imessage_availability(recipient: str) -> bool:
    """Check if recipient has iMessage available by querying the messages database.

    Args:
        recipient: Phone number or email to check

    Returns:
        True if iMessage is available, False otherwise

    """
    if is_email_handle(recipient):
        # handle.id has no declared collation, so it compares case-sensitively
        # while the canonical form is lowercased. Fold both sides instead of
        # only the input, or an address stored in mixed case stops matching the
        # mixed-case spelling that used to find it.
        query_params = (canonical_handle(recipient) or recipient.strip(),)
        where_clause = "h.id = ? COLLATE NOCASE"
    else:
        # Resolve through the same canonical matching the message lookup uses,
        # so a number that has iMessage history is not reported as SMS-only
        # just because it is written differently from the stored handle.
        handle_rowids = find_handles_by_phone(recipient)

        if not handle_rowids:
            return False

        query_params = tuple(handle_rowids)
        placeholders = ", ".join(["?" for _ in query_params])
        where_clause = f"h.ROWID IN ({placeholders})"

    query = f"""
        SELECT
            h.ROWID,
            h.service,
            COUNT(m.guid) as text_count,
            COUNT(CASE WHEN m.error != 0 then 1 END) as errors
        FROM handle h
        LEFT JOIN message m ON h.ROWID = m.handle_id
        WHERE {where_clause}
        GROUP BY
            h.ROWID,
            h.service
        """

    result = query_messages_db(query, query_params)

    if not result or "error" in result[0]:
        return False

    for row in result:
        service_type = row.get("service", "")
        text_count = row.get("text_count", 0)
        num_errors = row.get("errors", 0)
        # Only iMessage counts when some messages went through without errors.
        if num_errors < text_count and service_type in {"iMessage", "iMessageLite"}:
            return True

    return False


def _send_message_sms(
    recipient: str,
    message: str,
    contact_name: str | None = None,
) -> str:
    """Send message via SMS/RCS using AppleScript.

    Args:
        recipient: Phone number to send to
        message: Message content
        contact_name: Optional contact name for display

    Returns:
        Success or error message

    """
    safe_message = escape_applescript(message)
    safe_recipient = escape_applescript(recipient)

    script = f"""
    tell application "Messages"
        try
            -- Try to find SMS service
            set smsService to first account whose service type = SMS and enabled is true

            -- Send message via SMS
            send "{safe_message}" to participant "{safe_recipient}" of smsService

            -- Wait briefly to check for immediate errors
            delay 1

            return "success"
        on error errMsg
            return "error:" & errMsg
        end try
    end tell
    """

    try:
        sent_at = time.time()
        result = run_applescript(script)
    except (OSError, sqlite3.Error, subprocess.SubprocessError) as e:
        return f"Error sending SMS: {e!s}"
    if result.startswith("error:"):
        return f"Error sending SMS: {result[6:]}"
    if result.strip() == "success":
        display_name = contact_name or recipient
        return _report_send_outcome(
            recipient,
            display_name,
            "SMS",
            sent_at,
            message,
        )
    return f"Unknown SMS result: {result}"


def _digit_check_lines(safe_recipient: str) -> str:
    """Build AppleScript lines setting digitFound when the recipient has a digit."""
    contains = [f'"{safe_recipient}" contains "{digit}"' for digit in range(10)]
    return f"set digitFound to ({' or '.join(contains)})"


def _send_message_direct(
    recipient: str,
    message: str,
    contact_name: str | None = None,
    *,
    group_chat: bool = False,
) -> str:
    """Enhanced direct AppleScript method for sending messages with SMS/RCS fallback.

    This function implements automatic fallback from iMessage to SMS/RCS when:
    1. Recipient doesn't have iMessage
    2. iMessage delivery fails
    3. iMessage service is unavailable

    Args:
        recipient: Phone number or email
        message: Message content
        contact_name: Optional contact name for display
        group_chat: Whether this is a group chat

    Returns:
        Success or error message with service type used

    """
    # Clean the inputs for AppleScript using the central helper, which also
    # handles newlines, tabs, and Unicode line/paragraph separators.
    safe_message = escape_applescript(message)
    safe_recipient = escape_applescript(recipient)
    digit_check = _digit_check_lines(safe_recipient)

    # For group chats, stick to iMessage only (SMS doesn't support group chats)
    if group_chat:
        script = f"""
        tell application "Messages"
            try
                -- Try to get the existing chat by its full id.
                -- `chat id "…"` looks up by guid; plain `chat "…"` looks up
                -- name and fails on guid-style identifiers with -1728 "Can't get chat".
                set targetChat to chat id "{safe_recipient}"

                -- Send the message
                send "{safe_message}" to targetChat

                -- Wait briefly to check for immediate errors
                delay 1

                -- Return success
                return "success"
            on error errMsg
                -- Chat method failed
                return "error:" & errMsg
            end try
        end tell
        """

        try:
            result = run_applescript(script)
        except (OSError, subprocess.SubprocessError) as e:
            return f"Error sending group message: {e!s}"
        if result.startswith("error:"):
            return f"Error sending group message: {result[6:]}"
        if result.strip() == "success":
            display_name = neutralize_untrusted_text(
                contact_name or recipient,
            )
            return f"Group message sent successfully to {display_name}"
        return f"Unknown group message result: {result}"
    # For individual messages, try iMessage first with automatic SMS fallback
    # Enhanced AppleScript with built-in fallback logic
    script = f"""
    tell application "Messages"
        try
            -- First, try iMessage
            set targetService to 1st service whose service type = iMessage

            try
                -- Try to get the existing participant if possible
                set targetBuddy to participant "{safe_recipient}" of targetService

                -- Send the message via iMessage
                send "{safe_message}" to targetBuddy

                -- Wait briefly to check for immediate errors
                delay 2

                -- Return success with service type
                return "success:iMessage"
            on error iMessageErr
                -- iMessage failed, try SMS fallback if recipient looks like
                -- a phone number
                try
                    -- Check if recipient has any digit in it
                    {digit_check}
                    -- Try SMS service
                    if digitFound then
                        set smsService to first account whose service type = SMS
                        send "{safe_message}" to participant
                            "{safe_recipient}" of smsService

                        -- Wait briefly to check for immediate errors
                        delay 2

                        return "success:SMS"
                    else
                        -- Not a phone number, can't use SMS
                        return "error:iMessage failed and SMS unavailable - "
                            & iMessageErr
                    end if
                on error smsErr
                    -- Both iMessage and SMS failed
                    return "error:Both iMessage and SMS failed - iMessage: "
                        & iMessageErr & " SMS: " & smsErr
                end try
            end try
        on error generalErr
            return "error:" & generalErr
        end try
    end tell
    """
    try:
        sent_at = time.time()
        result = run_applescript(script)
    except (OSError, sqlite3.Error, subprocess.SubprocessError) as e:
        return f"Error sending message: {e!s}"

    display_name = contact_name or recipient

    if result.startswith("error:"):
        return f"Error sending message: {result[6:]}"
    status = result.strip()
    if status in {"success:iMessage", "success"}:
        return _report_send_outcome(
            recipient,
            display_name,
            "iMessage",
            sent_at,
            message,
        )
    if status == "success:SMS":
        return _report_send_outcome(
            recipient,
            display_name,
            "SMS",
            sent_at,
            message,
        )
    return f"Unknown result: {result}"


def _unreadable_file_error(db_path: str) -> str | None:
    """Return an error message when db_path cannot be read, else None."""
    try:
        with Path(db_path).open("rb") as f:
            # Just try to read a byte to confirm access
            f.read(1)
    except PermissionError:
        return (
            f"ERROR: Permission denied when trying to read {db_path}. "
            "Please grant Full Disk Access permission to your terminal "
            f"application. {_FULL_DISK_ACCESS_HINT}"
        )
    except OSError as e:
        return f"ERROR: Unknown error reading file: {e!s} {_FULL_DISK_ACCESS_HINT}"
    return None


def _describe_messages_schema(db_path: str) -> list[str]:
    """Connect to db_path and report the table counts the access check shows."""
    conn = _connect_sqlite_readonly(db_path)
    lines = ["Successfully connected to database"]
    cursor = conn.cursor()
    cursor.execute("SELECT count(*) FROM sqlite_master")
    lines.append(f"Database contains {cursor.fetchone()[0]} tables")
    cursor.execute(
        "SELECT name FROM sqlite_master WHERE type='table' "
        "AND name IN ('message', 'handle', 'chat')",
    )
    tables = [row[0] for row in cursor.fetchall()]
    if "message" in tables and "handle" in tables:
        lines.append("Required tables (message, handle) are present")
    else:
        lines.append(
            f"WARNING: Some required tables are missing. Found: {', '.join(tables)}",
        )
    conn.close()
    return lines


def check_messages_db_access() -> str:
    """Check if the Messages database is accessible and return detailed information."""
    db_path = get_messages_db_path()

    # Check if the file exists
    if not Path(db_path).exists():
        return (
            f"ERROR: Messages database not found at {db_path} "
            f"{_FULL_DISK_ACCESS_HINT}"
        )

    status = [f"Database file exists at: {db_path}"]

    # Check file permissions
    read_error = _unreadable_file_error(db_path)
    if read_error is not None:
        return read_error
    status.append("File is readable")

    # Try to connect to the database
    try:
        status.extend(_describe_messages_schema(db_path))
    except sqlite3.Error as e:
        return f"ERROR: Database connection error: {e!s} {_FULL_DISK_ACCESS_HINT}"

    return "\n".join(status)


def _get_phone_formats(recipient: str) -> list[str]:
    """Get the handle id formats a phone recipient may be stored under.

    Args:
        recipient: Phone recipient, in any format

    Returns:
        List of phone recipients in various formats, most canonical first.
        National-format numbers are expanded against the region this Mac is
        configured for rather than assumed to be North American.

    """
    return handle_variants(recipient)


def find_handle_by_phone(phone: str) -> int | None:
    """Find a handle ID by phone number, trying various formats.

    Prioritizes direct message handles over group chat handles.

    Args:
        phone: Phone number in any format

    Returns:
        handle_id if found, None otherwise

    """
    handles = find_handles_by_phone(phone)
    if handles:
        return handles[0]
    return None


def find_handles_by_phone(phone: str) -> list[int] | None:
    """Find all handle IDs by phone number, trying various formats.

    Returns all handles for multi-protocol support (iMessage, SMS, RCS).

    Args:
        phone: Phone number in any format

    Returns:
        List of handle_id's if found, None otherwise

    """
    formats_to_try = _get_phone_formats(phone)
    if not formats_to_try:
        return None

    placeholders = ", ".join(["?" for _ in formats_to_try])

    # Finds all handle_id's associated with the number
    query = f"""
    SELECT
    ROWID
    FROM handle
    WHERE id IN ({placeholders})
    """

    results = query_messages_db(query, tuple(formats_to_try))

    if results and "error" not in results[0]:
        rowids = [row["ROWID"] for row in results]
        if rowids:
            return rowids

    # Nothing matched one of the shapes we can predict, so fall back to
    # comparing every handle on its canonical form. This catches numbers
    # Messages stored in a spelling the variant list does not anticipate.
    return _find_handles_by_canonical_form(phone)


def _find_handles_by_canonical_form(phone: str) -> list[int] | None:
    """Find handles holding the same number as `phone` in another format.

    Args:
        phone: Phone number in any format

    Returns:
        List of handle_id's if any handle reduces to the same E.164 number,
        None otherwise.

    Notes:
        Scans the whole handle table, which holds a few thousand rows at most,
        so this stays well under a millisecond per call once the canonical
        forms are cached. Only reached when the indexed lookup found nothing.

    """
    target = canonical_handle(phone)
    if not target:
        return None

    rows = query_messages_db("SELECT ROWID, id FROM handle")
    if not rows or "error" in rows[0]:
        return None

    rowids = [
        row["ROWID"] for row in rows if canonical_handle(row.get("id", "")) == target
    ]
    return rowids or None


def _describe_addressbook_schema(db_path: str) -> list[str]:
    """List one AddressBook copy's table and contact counts."""
    conn = _connect_sqlite_readonly(db_path)
    lines = [f"Successfully connected to database: {db_path}"]
    cursor = conn.cursor()
    cursor.execute("SELECT count(*) FROM sqlite_master")
    lines.append(f"Database contains {cursor.fetchone()[0]} tables")
    cursor.execute(
        "SELECT name FROM sqlite_master WHERE type='table' "
        "AND name IN ('ZABCDRECORD', 'ZABCDPHONENUMBER')",
    )
    tables = [row[0] for row in cursor.fetchall()]
    if "ZABCDRECORD" in tables and "ZABCDPHONENUMBER" in tables:
        lines.append("Required tables (ZABCDRECORD, ZABCDPHONENUMBER) are present")
    else:
        lines.append(
            f"WARNING: Some required tables are missing. Found: {', '.join(tables)}",
        )
    try:
        cursor.execute("SELECT COUNT(*) FROM ZABCDRECORD")
    except sqlite3.OperationalError:
        lines.append(f"Could not query contact count {_FULL_DISK_ACCESS_HINT}")
    else:
        lines.append(f"Database contains {cursor.fetchone()[0]} contacts")
    conn.close()
    return lines


def _describe_addressbook_db(db_path: str) -> list[str]:
    """Check one AddressBook copy's readability and schema for the report."""
    read_error = _unreadable_file_error(db_path)
    if read_error is not None:
        message = read_error.replace(
            "when trying to read ",
            f"when trying to read {db_path}: ",
        )
        return [message]
    lines = [f"File is readable: {db_path}"]

    # Try to connect to the database
    try:
        lines.extend(_describe_addressbook_schema(db_path))
    except sqlite3.Error as e:
        lines.append(
            f"ERROR: Database connection error for {db_path}: {e!s} "
            f"{_FULL_DISK_ACCESS_HINT}",
        )
    return lines


def check_addressbook_access() -> str:
    """Check whether the AddressBook database is accessible, with details."""
    home_dir = Path("~").expanduser()
    sources_dir = home_dir / "Library/Application Support/AddressBook/Sources"

    # Check if the directory exists
    if not sources_dir.exists():
        return (
            f"ERROR: AddressBook Sources directory not found at {sources_dir} "
            f"{_FULL_DISK_ACCESS_HINT}"
        )

    status = [f"AddressBook Sources directory exists at: {sources_dir}"]

    # Find database files
    db_paths = [str(path) for path in sources_dir.glob("*/AddressBook-v22.abcddb")]

    if not db_paths:
        return (
            f"ERROR: No AddressBook database files found in {sources_dir} "
            f"{_FULL_DISK_ACCESS_HINT}"
        )

    status.append(f"Found {len(db_paths)} AddressBook database files:")
    status.extend(f" - {path}" for path in db_paths)

    # Check file permissions and schemas for each database
    for db_path in db_paths:
        status.extend(_describe_addressbook_db(db_path))

    # Try to get actual contacts
    contacts = get_addressbook_contacts()
    if contacts:
        status.append(
            f"Successfully retrieved {len(contacts)} contacts with phone numbers",
        )
    else:
        status.append(
            f"WARNING: No contacts with phone numbers found. "
            f"{_FULL_DISK_ACCESS_HINT}",
        )

    return "\n".join(status)


# ---------------------------------------------------------------------------
# Attachments
# ---------------------------------------------------------------------------

# UTI prefix that flags the iMessage app extension "balloon" payload format.
# These are container blobs (Apple Pay, polls, link previews, etc.) — not
# user-visible files, and parsing them is out of scope.
_PLUGIN_PAYLOAD_UTI_PREFIX = "com.apple.messages.MSMessageExtensionBalloonPlugin"

# Image types every MCP client can display, returned byte-for-byte when small.
# Anything else (HEIC, TIFF, oversize files) is re-encoded by the decoder.
_PASSTHROUGH_IMAGE_MIMES = {
    "image/jpeg",
    "image/jpg",
    "image/png",
    "image/gif",
    "image/webp",
}

_IMAGE_SUFFIXES = {
    "jpg",
    "jpeg",
    "png",
    "gif",
    "webp",
    "heic",
    "heif",
    "tif",
    "tiff",
    "bmp",
    "avif",
}

# Default cap on the bytes of one image returned inline.
_DEFAULT_MAX_INLINE_BYTES = 5_000_000

# Images above this are downscaled before being returned. A model reads a
# 2048-pixel copy as well as the original, and it costs a fraction of the
# transfer; phone photos are routinely several megabytes.
_REENCODE_IMAGE_BYTES = 1_500_000
_INLINE_IMAGE_MAX_EDGE = 2048

# PDF pages returned as images in one call, and their combined size.
_PDF_MAX_PAGE_IMAGES = 4
_PDF_PAGE_IMAGE_BYTES = 700_000
_PDF_IMAGE_BUDGET = 2_500_000
_PDF_PAGE_MAX_EDGE = 2000

# Document text returned in one call. The ceiling leaves room under the
# untrusted-output cap for the characters neutralizing adds.
_DEFAULT_MAX_TEXT_CHARS = 40_000
_MAX_TEXT_CHARS = 90_000
_MAX_TEXT_FILE_BYTES = 16_000_000

_OFFICE_FORMATS = {
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "docx",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": "xlsx",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": (
        "pptx"
    ),
}
_OFFICE_LABELS = {
    "docx": "Word document",
    "xlsx": "Excel workbook",
    "pptx": "PowerPoint presentation",
}

# Text-like types that are not under ``text/``.
_TEXT_MIMES = {
    "application/json",
    "application/x-ndjson",
    "application/xml",
    "application/yaml",
    "application/x-yaml",
    "application/csv",
    "image/svg+xml",
}
_TEXT_SUFFIXES = {
    "txt",
    "md",
    "csv",
    "tsv",
    "json",
    "log",
    "xml",
    "html",
    "htm",
    "yaml",
    "yml",
    "srt",
    "vtt",
    "vcf",
    "ics",
    "svg",
}

# MIME values that say nothing about the file, so the extension decides.
_GENERIC_MIMES = {"", "application/octet-stream", "application/zip"}

_DECODE_FAILURES = {
    "too_large": "the file is too large to decode",
    "timeout": "decoding took too long",
    "crashed": "the decoder stopped unexpectedly",
    "encrypted": "it is password protected",
    "unreadable": "the file is damaged or not in the expected format",
    "unsupported": "this format is not supported",
}

_APPLE_EPOCH = datetime(2001, 1, 1, tzinfo=timezone.utc)


def _to_apple_ns(dt: datetime) -> int:
    """Convert a UTC datetime to Apple's nanoseconds-since-2001 format."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int((dt - _APPLE_EPOCH).total_seconds() * 1_000_000_000)


def _from_apple_ns(ts: int) -> datetime:
    """Convert an Apple-epoch ``message.date`` value to a UTC datetime.

    Older chat.db rows store seconds-since-2001 (10 or fewer digits in the
    integer); newer macOS versions store nanoseconds (more than 10 digits).
    Both are handled here so callers don't repeat the heuristic.
    """
    seconds = ts / 1_000_000_000 if len(str(ts)) > 10 else ts
    return _APPLE_EPOCH + timedelta(seconds=seconds)


def _resolve_attachment_path(filename: str | None) -> str | None:
    """Expand ~ and return an absolute path. Returns None for empty input."""
    if not filename:
        return None
    return str(Path(filename).expanduser())


def _filter_excluded_attachments(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Drop stickers and plugin-payload rows. Keeps everything else."""
    kept = []
    for row in rows:
        if row.get("is_sticker"):
            continue
        uti = row.get("uti") or ""
        if uti.startswith(_PLUGIN_PAYLOAD_UTI_PREFIX):
            continue
        transfer_name = row.get("transfer_name") or ""
        if transfer_name.endswith(".pluginPayloadAttachment"):
            continue
        kept.append(row)
    return kept


def _shape_attachment(row: dict[str, Any]) -> dict[str, Any]:
    """Convert a raw join row into the public metadata shape.

    chat.db's ``total_bytes`` is unreliable — many rows store a stale or
    rounded value (e.g. 1048576 for files that are actually 8MB). When the
    file is on disk we trust ``os.path.getsize`` instead.
    """
    path = _resolve_attachment_path(row.get("filename"))
    if path is None:
        size_bytes = row.get("total_bytes") or 0
        return {
            "id": row["attachment_id"],
            "message_id": row["message_id"],
            "filename": row.get("transfer_name"),
            "path": None,
            "mime_type": row.get("mime_type"),
            "uti": row.get("uti"),
            "size_bytes": size_bytes,
            "exists": False,
        }
    exists = Path(path).exists()
    if exists:
        try:
            size_bytes = Path(path).stat().st_size
        except OSError:
            size_bytes = row.get("total_bytes") or 0
    else:
        size_bytes = row.get("total_bytes") or 0
    return {
        "id": row["attachment_id"],
        "message_id": row["message_id"],
        "filename": row.get("transfer_name") or Path(path).name,
        "path": path,
        "mime_type": row.get("mime_type"),
        "uti": row.get("uti"),
        "size_bytes": size_bytes,
        "exists": exists,
    }


_ATTACHMENT_SELECT_COLS = """
    a.ROWID AS attachment_id,
    maj.message_id AS message_id,
    a.filename AS filename,
    a.transfer_name AS transfer_name,
    a.mime_type AS mime_type,
    a.uti AS uti,
    a.total_bytes AS total_bytes,
    a.is_sticker AS is_sticker,
    a.hide_attachment AS hide_attachment,
    a.created_date AS created_date
"""


def _format_attachment_summary(attachments: list[dict[str, Any]]) -> str:
    """Compact one-line summary of a message's attachments — Tier 1 disclosure.

    Returns "" when the list is empty so callers can unconditionally append.
    The format keeps tokens low: id + mime_type per item, with the original
    filename only when distinct enough to be useful (small filenames help the
    agent disambiguate; we drop them past 3 attachments to cap the line).
    """
    if not attachments:
        return ""
    parts = []
    for att in attachments:
        mime = neutralize_untrusted_text(att.get("mime_type") or "?")
        # Filename helps when an agent is choosing between several attachments
        # on the same message; cap at 3 to keep the line short.
        if len(attachments) <= 3 and att.get("filename"):
            filename = neutralize_untrusted_text(att["filename"])
            parts.append(f"#{att['id']} {mime} ({filename})")
        else:
            parts.append(f"#{att['id']} {mime}")
    return f" [attachments: {', '.join(parts)}]"


def _format_attachment_line(
    shaped: dict[str, Any],
    date_str: str,
    sender: str,
) -> str:
    """Format one search_attachments row as a single summary line."""
    size_kb = (shaped["size_bytes"] or 0) / 1024
    marker = "" if shaped["exists"] else " [missing on disk]"
    return (
        f"- id={shaped['id']} msg={shaped['message_id']} "
        f"[{date_str}] from {sender} | "
        f"{shaped['mime_type'] or 'unknown'} | "
        f"{shaped['filename'] or '(no name)'} | "
        f"{size_kb:.1f} KB{marker}"
    )


def _attachments_for_message_ids(
    message_ids: list[int],
) -> dict[int, list[dict[str, Any]]]:
    """For a list of message ROWIDs, return attachment metadata per message.

    Messages with no surviving (post-filter) attachments are absent from
    the returned dict.
    """
    if not message_ids:
        return {}

    placeholders = ",".join(["?"] * len(message_ids))
    query = f"""
        SELECT
            {_ATTACHMENT_SELECT_COLS},
            m.is_from_me AS is_from_me,
            m.handle_id AS handle_id
        FROM message_attachment_join maj
        JOIN attachment a ON a.ROWID = maj.attachment_id
        JOIN message m ON m.ROWID = maj.message_id
        WHERE maj.message_id IN ({placeholders})
        ORDER BY a.ROWID ASC
    """
    rows = query_messages_db(query, tuple(message_ids))
    if rows and "error" in rows[0]:
        return {}

    # Drop rows that don't look like attachment-join rows. Two reasons to
    # keep this guard: (1) in tests where a single query_messages_db mock
    # serves multiple queries, foreign rows would crash _shape_attachment;
    # (2) in production, a future schema change that adds an extra column
    # or strips one would degrade gracefully rather than break the tool.
    rows = [r for r in rows if "attachment_id" in r and "message_id" in r]
    rows = _filter_excluded_attachments(rows)

    grouped: dict[int, list[dict[str, Any]]] = {}
    for row in rows:
        shaped = _shape_attachment(row)
        grouped.setdefault(row["message_id"], []).append(shaped)
    return grouped


@bound_untrusted_output
def search_attachments(
    start_date: str | None = None,
    end_date: str | None = None,
    contact: str | None = None,
    mime_type: str | None = None,
    limit: int = 50,
) -> str:
    """Search attachments across all messages by date range, contact, and MIME type.

    Returns metadata only — no file bytes. Use ``get_attachment(id)`` to fetch
    a specific file.

    Args:
        start_date: Inclusive ISO date "YYYY-MM-DD" (UTC). Optional.
        end_date: Inclusive ISO date "YYYY-MM-DD" (UTC). Optional.
        contact: Phone number, email, or contact name. Optional.
        mime_type: Prefix match e.g. "image/" or "application/pdf". Optional.
        limit: Maximum results to return (default 50).

    """
    if limit <= 0:
        return "Error: limit must be positive."

    where_clauses: list[str] = []
    params: list[Any] = []

    if start_date:
        try:
            dt = datetime.strptime(start_date, "%Y-%m-%d").replace(
                tzinfo=timezone.utc,
            )
        except ValueError:
            return f"Error: start_date must be YYYY-MM-DD, got '{start_date}'."
        where_clauses.append("CAST(m.date AS INTEGER) >= ?")
        params.append(_to_apple_ns(dt))

    if end_date:
        try:
            dt = datetime.strptime(end_date, "%Y-%m-%d").replace(
                tzinfo=timezone.utc,
            )
        except ValueError:
            return f"Error: end_date must be YYYY-MM-DD, got '{end_date}'."
        # Inclusive: end of day
        dt_end = dt + timedelta(days=1)
        where_clauses.append("CAST(m.date AS INTEGER) < ?")
        params.append(_to_apple_ns(dt_end))

    if mime_type:
        # Caller can pass "image/" (prefix) or "image/jpeg" (exact). LIKE handles both.
        like_pattern = mime_type if "%" in mime_type else f"{mime_type}%"
        where_clauses.append("a.mime_type LIKE ?")
        params.append(like_pattern)

    handle_ids: list[int] | None = None
    if contact:
        contact = str(contact).strip()
        # Reuse the same resolution logic the existing tools use, minus the
        # interactive contact:N selection (this is a non-interactive search tool).
        if "@" in contact:
            # Same case folding as the message lookup, see the note there.
            results = query_messages_db(
                "SELECT ROWID FROM handle WHERE id = ? COLLATE NOCASE",
                (canonical_handle(contact) or contact.strip(),),
            )
            if results and "error" not in results[0]:
                handle_ids = [r["ROWID"] for r in results]
        elif any(c.isdigit() for c in contact):
            handle_ids = find_handles_by_phone(contact)
        else:
            matches = find_contact_by_name(contact)
            if matches:
                resolved_handles: list[int] = []
                for m in matches:
                    h = find_handles_by_phone(m["phone"]) or []
                    resolved_handles.extend(h)
                handle_ids = resolved_handles or None
        if not handle_ids:
            return f"No handles found for contact '{contact}'."
        placeholders = ",".join(["?"] * len(handle_ids))
        where_clauses.append(f"m.handle_id IN ({placeholders})")
        params.extend(handle_ids)

    where_sql = "WHERE " + " AND ".join(where_clauses) if where_clauses else ""

    query = f"""
        SELECT
            {_ATTACHMENT_SELECT_COLS},
            m.date AS message_date,
            m.is_from_me AS is_from_me,
            m.handle_id AS handle_id
        FROM message_attachment_join maj
        JOIN attachment a ON a.ROWID = maj.attachment_id
        JOIN message m ON m.ROWID = maj.message_id
        {where_sql}
        ORDER BY m.date DESC
        LIMIT ?
    """
    # Pull a few extra rows so post-filter we can still hit `limit` cleanly.
    fetch_limit = limit * 3
    rows = query_messages_db(query, (*params, fetch_limit))

    if rows and "error" in rows[0]:
        return f"Error querying attachments: {rows[0]['error']}"

    rows = _filter_excluded_attachments(rows)
    rows = rows[:limit]

    if not rows:
        return "No attachments found matching the given filters."

    lines = [f"Found {len(rows)} attachment(s):"]
    for row in rows:
        shaped = _shape_attachment(row)
        try:
            date_str = (
                _from_apple_ns(int(row["message_date"]))
                .astimezone()
                .strftime("%Y-%m-%d %H:%M:%S")
            )
        except (ValueError, TypeError, OverflowError):
            date_str = "Unknown date"
        sender = (
            "You" if row.get("is_from_me") else get_contact_name(row.get("handle_id"))
        )
        lines.append(_format_attachment_line(shaped, date_str, sender))

    lines.extend(
        (
            "",
            "Use tool_get_attachment(attachment_id=<id>) to fetch a specific file.",
        ),
    )
    return "\n".join(lines)


def _load_attachment_row(attachment_id: int) -> tuple[dict[str, Any] | None, str]:
    """Return ``(shaped_row, error_message)`` for one attachment ROWID.

    ``shaped_row`` is None when the query fails or the ROWID is absent, in
    which case ``error_message`` explains the failure; otherwise
    ``error_message`` is empty.
    """
    rows = query_messages_db(
        f"""
        SELECT
            {_ATTACHMENT_SELECT_COLS},
            m.is_from_me AS is_from_me,
            m.handle_id AS handle_id,
            h.id AS sender_handle
        FROM message_attachment_join maj
        JOIN attachment a ON a.ROWID = maj.attachment_id
        JOIN message m ON m.ROWID = maj.message_id
        LEFT JOIN handle h ON h.ROWID = m.handle_id
        WHERE a.ROWID = ?
        LIMIT 1
        """,
        (attachment_id,),
    )

    if rows and "error" in rows[0]:
        return None, f"Error querying attachment: {rows[0]['error']}"
    if not rows:
        return None, f"Attachment {attachment_id} not found."
    shaped = _shape_attachment(rows[0])
    # Who sent it decides whether the file may be decoded; see
    # _sender_needing_approval.
    shaped["is_from_me"] = bool(rows[0].get("is_from_me"))
    shaped["sender_handle"] = rows[0].get("sender_handle")
    return shaped, ""


def _format_attachment_metadata(
    attachment_id: int,
    shaped: dict[str, Any],
) -> tuple[str, str | None]:
    """Return ``(summary_line, resolved_path)`` for a shaped attachment row.

    ``resolved_path`` is None when the row records no filename or the file is
    missing on disk, in which case ``summary_line`` explains why.
    """
    path = shaped["path"]
    mime = (shaped["mime_type"] or "").lower()

    if not path:
        return f"Attachment {attachment_id}: no filename recorded in database.", None

    if not Path(path).exists():
        return (
            f"Attachment {attachment_id} ({shaped['filename']}, {mime or 'unknown'}): "
            f"missing on disk at {path}",
            None,
        )

    size_kb = (shaped["size_bytes"] or Path(path).stat().st_size) / 1024
    return (
        f"Attachment {attachment_id}: {mime or 'unknown'} | "
        f"{shaped['filename']} | {size_kb:.1f} KB | path: {path}",
        path,
    )


def _describe_attachment(attachment_id: int) -> tuple[str, str | None]:
    """Summarize one attachment without reading its bytes.

    Returns ``(summary_line, resolved_path)``. ``resolved_path`` is None when
    the row is absent, records no filename, or the file is missing on disk;
    ``summary_line`` then carries the status or access error. Used by the
    terminal CLI, which prints the summary and may copy the file, without
    materializing inline image payloads.

    """
    shaped, error = _load_attachment_row(attachment_id)
    if shaped is None:
        return error, None
    return _format_attachment_metadata(attachment_id, shaped)


def _attachment_kind(mime: str, path: str) -> tuple[str, str | None]:
    """Classify how an attachment's contents can be returned.

    Returns ``(kind, office_format)`` where ``kind`` is ``image``, ``pdf``,
    ``office``, ``text``, or ``other``. The MIME type decides; the file
    extension is consulted only when chat.db recorded no useful type.
    """
    suffix = Path(path).suffix.lstrip(".").lower()
    generic = mime in _GENERIC_MIMES
    if mime == "application/pdf" or (generic and suffix == "pdf"):
        return "pdf", None
    if mime in _OFFICE_FORMATS:
        return "office", _OFFICE_FORMATS[mime]
    if generic and suffix in _OFFICE_LABELS:
        return "office", suffix
    if mime.startswith("text/") or mime in _TEXT_MIMES:
        return "text", None
    if mime.startswith("image/") or (generic and suffix in _IMAGE_SUFFIXES):
        return "image", None
    if generic and suffix in _TEXT_SUFFIXES:
        return "text", None
    return "other", None


def _sender_needing_approval(shaped: dict[str, Any]) -> tuple[str, str] | None:
    """Return ``(who, why)`` when this sender's files need the user's approval.

    Anyone who has the user's number can send a file, and a decoder bug is how
    such a file would attack the Mac. So a file is decoded without asking only
    when the user sent it, or when its sender's address is on the operator's
    trusted-contacts list. Returns None for those. Otherwise ``who`` labels the
    sender and ``why`` is ``unidentified`` or ``not_trusted``. Being saved in
    Contacts is not enough: the list is matched on the exact address.
    """
    if shaped.get("is_from_me"):
        return None
    handle = shaped.get("sender_handle")
    if not handle:
        return "an unidentified sender", "unidentified"
    handle = str(handle)
    if is_trusted_contact(handle):
        return None
    name = _person_for_handle(handle)[1]
    return (f"{name} ({handle})" if name else handle), "not_trusted"


def _describe_unapproved_sender(sender: tuple[str, str], *, to_user: bool) -> str:
    """Phrase who sent a file and why it was not opened without asking."""
    who, why = sender
    if why == "not_trusted":
        your = "your" if to_user else "the server's"
        return f"{who}, who is not on {your} trusted-contacts list"
    return who


def _decode_attachment(
    request: dict[str, Any],
    path: str,
    unapproved_sender: tuple[str, str] | None,
) -> dict[str, Any]:
    """Decode an attachment out of process, sandboxed unless the user opted out.

    ``unapproved_sender`` describes a sender whose file the user has not
    approved for decoding; the file is then left untouched.
    """
    if unapproved_sender is not None:
        return {
            "ok": False,
            "error": "unapproved_sender",
            "detail": _describe_unapproved_sender(unapproved_sender, to_user=False),
        }
    return decoder.decode(
        request,
        path,
        allow_unsandboxed=attachment_parsing_allowed(),
    )


def _decode_failure(reply: dict[str, Any]) -> str:
    """Explain a failed decoder reply as a sentence fragment."""
    error = str(reply.get("error") or "unreadable")
    if error == "unapproved_sender":
        how = (
            "ask the user, then call tool_approve_attachment with this "
            "attachment's id, file name, and sender address, which the user "
            "confirms in their app"
            if approval_mode() == APPROVAL_CLIENT
            else "the user has to approve the attachment when asked"
        )
        return (
            f"it is from {reply.get('detail')}. Files are opened without asking "
            "only when the user sent them or the sender is on the server's "
            f"trusted-contacts list; otherwise {how}"
        )
    if error == "unavailable":
        return (
            "the sandboxed decoder is not available on this machine; set "
            f"{ATTACHMENT_PARSING_ENV}=1 to decode without the sandbox"
        )
    if error == "missing_dependency":
        package = neutralize_untrusted_text(reply.get("detail") or "decoding", 40)
        return f"the {package} package is not installed"
    return _DECODE_FAILURES.get(error, _DECODE_FAILURES["unreadable"])


def _reply_image(entry: Any) -> Image | None:
    """Turn one image entry of a decoder reply into an MCP image, if valid."""
    if not isinstance(entry, dict):
        return None
    try:
        data = base64.b64decode(entry["data"], validate=True)
    except (KeyError, TypeError, ValueError):
        return None
    return Image(data=data, format="jpeg") if data else None


def _image_format(mime: str) -> str:
    fmt = mime.split("/", 1)[1] if "/" in mime else "png"
    if fmt == "jpg":
        fmt = "jpeg"
    return fmt if fmt in {"jpeg", "png", "gif", "webp"} else "png"


def _inline_image(
    metadata_text: str,
    path: str,
    mime: str,
    max_bytes: int,
    unapproved_sender: tuple[str, str] | None,
) -> Any:
    """Return an image inline, re-encoding it when it is large or not web-safe.

    A small JPEG, PNG, GIF, or WebP is returned byte-for-byte. Larger files and
    every other format (HEIC above all) go through the decoder and come back as
    a downscaled JPEG.
    """
    actual_size = Path(path).stat().st_size
    passthrough = mime in _PASSTHROUGH_IMAGE_MIMES
    inline_limit = min(max_bytes, _REENCODE_IMAGE_BYTES)

    if passthrough and actual_size <= inline_limit:
        raw = Path(path).read_bytes()
        return [metadata_text, Image(data=raw, format=_image_format(mime))]

    reply = _decode_attachment(
        {
            "kind": "image",
            "max_bytes": inline_limit,
            "max_edge": _INLINE_IMAGE_MAX_EDGE,
        },
        path,
        unapproved_sender,
    )
    image = _reply_image(reply) if reply.get("ok") else None
    if image is not None:
        try:
            note = (
                f"Shown as a {int(reply['width'])}x{int(reply['height'])} JPEG "
                f"copy; the original is {int(reply['original_width'])}x"
                f"{int(reply['original_height'])}."
            )
        except (KeyError, TypeError, ValueError):
            note = "Shown as a downscaled JPEG copy."
        return [f"{metadata_text}\n{note}", image]

    # No decoded copy, but a displayable image that fits the caller's limit
    # can still go out untouched: that runs no decoder here.
    if passthrough and actual_size <= max_bytes:
        raw = Path(path).read_bytes()
        return [metadata_text, Image(data=raw, format=_image_format(mime))]

    if passthrough:
        problem = (
            f"Image of {actual_size / 1024:.0f} KB exceeds max_bytes={max_bytes} "
            "and was not downscaled"
        )
    else:
        problem = (
            f"This image ({mime or 'unknown type'}) has to be converted before "
            "it can be shown inline, and was not"
        )
    return (
        f"{metadata_text}\n{problem}: {_decode_failure(reply)}. "
        "The original is on the Mac at the path above."
    )


_PAGE_SPEC_ERROR = (
    'Error: pages must look like "3", "1-5", "2,4-6", or "7-" '
    "(pages are numbered from 1)."
)
_PAGE_SPEC_PART_RE = re.compile(r"(\d{1,6})(?:\s*(-)\s*(\d{1,6})?)?")


def _parse_page_spec(
    spec: str | None,
) -> tuple[list[list[int | None]] | None, str | None]:
    """Parse ``"3"``, ``"1-5"``, ``"2,4-6"``, or ``"7-"`` into page ranges.

    Returns ``(ranges, error)``. ``ranges`` is None when no pages were named,
    which means "from the first page"; an open end is stored as None.
    """
    if spec is None or not str(spec).strip():
        return None, None
    ranges: list[list[int | None]] = []
    for part in str(spec).split(","):
        match = _PAGE_SPEC_PART_RE.fullmatch(part.strip())
        if match is None:
            return None, _PAGE_SPEC_ERROR
        start = int(match.group(1))
        end: int | None = start
        if match.group(2):
            end = int(match.group(3)) if match.group(3) else None
        if start < 1 or (end is not None and end < start):
            return None, _PAGE_SPEC_ERROR
        ranges.append([start, end])
    if len(ranges) > 50:
        return None, _PAGE_SPEC_ERROR
    return ranges, None


def _format_page_list(numbers: list[int]) -> str:
    """Render page numbers compactly, e.g. ``[1, 2, 3, 7]`` as ``1-3, 7``."""
    parts: list[str] = []
    index = 0
    while index < len(numbers):
        end = index
        while end + 1 < len(numbers) and numbers[end + 1] == numbers[end] + 1:
            end += 1
        first, last = numbers[index], numbers[end]
        parts.append(str(first) if first == last else f"{first}-{last}")
        index = end + 1
    return ", ".join(parts)


def _plural(numbers: list[int], singular: str, plural: str) -> str:
    return singular if len(numbers) == 1 else plural


def _inline_pdf(
    metadata_text: str,
    path: str,
    pages: str | None,
    as_images: bool,
    max_chars: int,
    max_bytes: int,
    unapproved_sender: tuple[str, str] | None,
) -> Any:
    """Return a PDF's page text, with page images where the text is not enough.

    A page with no text layer (a scan, a photo of a document) is attached as
    an image automatically; ``as_images`` attaches every requested page. Long
    documents come back a few pages at a time, and the header says which
    ``pages`` value fetches the rest.
    """
    ranges, error = _parse_page_spec(pages)
    if error is not None:
        return f"{metadata_text}\n{error}"

    reply = _decode_attachment(
        {
            "kind": "pdf",
            "ranges": ranges,
            "max_chars": max_chars,
            "render": "all" if as_images else "auto",
            "max_images": _PDF_MAX_PAGE_IMAGES,
            "max_image_bytes": _PDF_PAGE_IMAGE_BYTES,
            "image_budget": min(max_bytes, _PDF_IMAGE_BUDGET),
            "max_edge": _PDF_PAGE_MAX_EDGE,
        },
        path,
        unapproved_sender,
    )
    if not reply.get("ok"):
        return (
            f"{metadata_text}\nThis PDF was not read: {_decode_failure(reply)}. "
            "The file is on the Mac at the path above."
        )

    try:
        page_count = int(reply.get("page_count") or 0)
        next_page = int(reply["next_page"]) if reply.get("next_page") else None
    except (TypeError, ValueError):
        page_count, next_page = 0, None
    entries = [e for e in (reply.get("pages") or []) if isinstance(e, dict)]

    sections: list[str] = []
    images: list[Image] = []
    shown: list[int] = []
    image_pages: list[int] = []
    cut_page: int | None = None
    budget = _MAX_TEXT_CHARS

    for index, entry in enumerate(entries):
        try:
            number = int(entry.get("page") or 0)
        except (TypeError, ValueError):
            continue
        text = str(entry.get("text") or "")
        image = _reply_image(entry.get("image"))
        if entry.get("error"):
            body = "(this page could not be read)"
        elif text:
            body = text
        elif image is not None:
            body = "(no text on this page; it is attached as an image)"
        else:
            body = "(no text on this page)"

        section = f"[Page {number}]\n{body}"
        fitted = fit_untrusted_text(section, budget)
        if len(fitted) < len(section):
            if sections:
                # Out of room: this page starts the next call.
                next_page = number
                break
            # A single page larger than the whole budget: send what fits.
            section, cut_page = fitted, number
            following = entries[index + 1 :]
            if following:
                with suppress(TypeError, ValueError):
                    next_page = int(following[0].get("page") or 0) or next_page
        if entry.get("truncated"):
            cut_page = number
        budget -= len(neutralize_untrusted_text(section)) + 4
        sections.append(section)
        shown.append(number)
        if image is not None:
            images.append(image)
            image_pages.append(number)
        if cut_page == number:
            break

    notes = [f"PDF with {page_count} page{'' if page_count == 1 else 's'}."]
    if shown:
        notes.append(
            f"The text of {_plural(shown, 'page', 'pages')} "
            f"{_format_page_list(shown)} follows.",
        )
    else:
        notes.append("No pages in the requested range.")
    if image_pages:
        label = (
            f"{_plural(image_pages, 'Page', 'Pages')} "
            f"{_format_page_list(image_pages)}"
        )
        if as_images:
            verb = _plural(image_pages, "is attached as an image", "are attached")
            notes.append(f"{label} {verb} as well.")
        else:
            notes.append(
                f"{label} "
                + _plural(
                    image_pages,
                    "has little or no text (likely a scan), so it is attached as an "
                    "image.",
                    "have little or no text (likely scans), so they are attached as "
                    "images.",
                ),
            )
    if cut_page is not None:
        notes.append(
            f"Page {cut_page} was cut off at the size limit; raise max_chars "
            "to read all of it.",
        )
    if next_page is not None:
        last = page_count
        if ranges is not None and all(end is not None for _, end in ranges):
            last = min(page_count, max(int(end or 0) for _, end in ranges))
        more = f"{next_page}-{last}" if last > next_page else str(next_page)
        notes.append(f'More pages remain: call again with pages="{more}".')
    if reply.get("has_forms") and not as_images:
        notes.append(
            "This PDF has fillable form fields; filled-in values may only show "
            "in page images (call again with as_images=true).",
        )

    header = f"{metadata_text}\n{' '.join(notes)}"
    if not sections:
        return header
    return [header, "\n\n".join(sections), *images]


def _inline_text_window(
    metadata_text: str,
    label: str,
    text: str,
    offset: int,
    total_chars: int,
) -> Any:
    """Return one window of a document's text and how to fetch the next one."""
    if total_chars <= 0:
        return f"{metadata_text}\n{label} with no readable text."
    chunk = fit_untrusted_text(text, _MAX_TEXT_CHARS)
    if not chunk:
        return (
            f"{metadata_text}\n{label} with {total_chars} characters of text; "
            f"offset {offset} is past the end."
        )
    end = offset + len(chunk)
    note = (
        f"{label} with {total_chars} characters of text. "
        f"Characters {offset}-{end} follow."
    )
    if end < total_chars:
        note += f" Call again with offset={end} to continue."
    return [f"{metadata_text}\n{note}", chunk]


def _inline_office(
    metadata_text: str,
    path: str,
    office_format: str,
    offset: int,
    max_chars: int,
    unapproved_sender: tuple[str, str] | None,
) -> Any:
    """Return the text of a Word, Excel, or PowerPoint attachment."""
    label = _OFFICE_LABELS[office_format]
    reply = _decode_attachment(
        {
            "kind": "office",
            "format": office_format,
            "offset": offset,
            "max_chars": max_chars,
        },
        path,
        unapproved_sender,
    )
    if not reply.get("ok"):
        return (
            f"{metadata_text}\nThis {label} was not read: "
            f"{_decode_failure(reply)}. The file is on the Mac at the path above."
        )
    try:
        total_chars = int(reply.get("total_chars") or 0)
    except (TypeError, ValueError):
        total_chars = 0
    return _inline_text_window(
        metadata_text,
        label,
        str(reply.get("text") or ""),
        offset,
        total_chars,
    )


def _read_text_attachment(path: str) -> str | None:
    """Decode a text-like file, or return None when it is really binary.

    Reading bytes and decoding them as text runs no file-format parser, so
    this stays in process.
    """
    with open(path, "rb") as handle:
        raw = handle.read(_MAX_TEXT_FILE_BYTES)
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        text = raw.decode("utf-16", errors="replace")
    elif b"\x00" in raw[:4096]:
        return None
    else:
        text = raw.decode("utf-8-sig", errors="replace")
    return text.replace("\r\n", "\n").replace("\r", "\n")


_NOT_INLINE_NOTE = (
    "The contents of this file type cannot be returned inline: audio, video, "
    "and other binary formats are not decoded. The file is on the Mac at the "
    "path above."
)


def _inline_text(metadata_text: str, path: str, offset: int, max_chars: int) -> Any:
    """Return the contents of a plain-text attachment (txt, csv, vcf, ...)."""
    try:
        text = _read_text_attachment(path)
    except OSError:
        return f"{metadata_text}\nCould not read this file from disk."
    if text is None:
        return f"{metadata_text}\n{_NOT_INLINE_NOTE}"
    return _inline_text_window(
        metadata_text,
        "Text file",
        text[offset : offset + max_chars],
        offset,
        len(text),
    )


@bound_untrusted_output
def get_attachment(
    attachment_id: int,
    max_bytes: int = _DEFAULT_MAX_INLINE_BYTES,
    pages: str | None = None,
    as_images: bool = False,
    max_chars: int = _DEFAULT_MAX_TEXT_CHARS,
    offset: int = 0,
    sender_approved: bool = False,
) -> Any:
    """Fetch a specific attachment by its ROWID and return its contents.

    The first item is always a metadata line with the resolved filesystem
    path, so a human (or an agent with filesystem tools) can act on the file
    directly. What follows depends on the type:

    - Images: the image itself. Small JPEG/PNG/GIF/WebP files are returned as
      they are; larger ones, and HEIC/TIFF/BMP/AVIF, as a downscaled JPEG.
    - PDFs: the text of each page, plus a page image for pages with no text
      layer (or for every page when ``as_images`` is true). ``pages`` selects
      pages; the header says how to fetch the rest of a long document.
    - Word, Excel, PowerPoint: the document text, ``max_chars`` at a time from
      ``offset``.
    - Text-like files (txt, csv, json, vcf, ics, ...): the text, likewise.
    - Audio, video, and anything else: the metadata line only.

    PDFs, Office files, and re-encoded images are decoded in a separate
    sandboxed process (see ``decoder``), never in this one, and only when the
    user sent the file or the sender is a saved contact the user has messaged
    in the past week. For anyone else the file is left undecoded unless
    ``sender_approved`` is true, which the caller sets once the user has
    approved that attachment.

    Returns:
        A ``str`` when only metadata or an error is available, otherwise a
        list of the metadata text followed by document text and/or ``Image``
        items.

    """
    shaped, error = _load_attachment_row(attachment_id)
    if shaped is None:
        return error

    metadata_text, path = _format_attachment_metadata(attachment_id, shaped)
    if path is None:
        return metadata_text
    mime = (shaped["mime_type"] or "").lower()
    max_chars = max(1, min(int(max_chars), _MAX_TEXT_CHARS))
    offset = max(0, int(offset))

    unapproved_sender = None if sender_approved else _sender_needing_approval(shaped)

    kind, office_format = _attachment_kind(mime, path)
    if kind == "image":
        return _inline_image(metadata_text, path, mime, max_bytes, unapproved_sender)
    if kind == "pdf":
        return _inline_pdf(
            metadata_text,
            path,
            pages,
            as_images,
            max_chars,
            max_bytes,
            unapproved_sender,
        )
    if kind == "office" and office_format is not None:
        return _inline_office(
            metadata_text,
            path,
            office_format,
            offset,
            max_chars,
            unapproved_sender,
        )
    if kind == "text":
        return _inline_text(metadata_text, path, offset, max_chars)
    return f"{metadata_text}\n{_NOT_INLINE_NOTE}"


def attachment_decode_gate(
    attachment_id: int,
    max_bytes: int = _DEFAULT_MAX_INLINE_BYTES,
) -> str | None:
    """Describe the approval needed before this attachment may be decoded.

    Returns None when no approval is needed: the attachment is missing, its
    contents are returned without decoding (a small JPEG, a text file), or it
    comes from the user or from an address on the trusted-contacts list.
    Otherwise returns a short question to put to the user, naming the sender
    and the file.
    """
    shaped, _ = _load_attachment_row(attachment_id)
    if shaped is None:
        return None
    path = shaped["path"]
    if not path or not Path(path).exists():
        return None
    sender = _sender_needing_approval(shaped)
    if sender is None:
        return None

    mime = (shaped["mime_type"] or "").lower()
    kind, _ = _attachment_kind(mime, path)
    if kind not in {"image", "pdf", "office"}:
        return None
    size = shaped["size_bytes"] or 0
    if kind == "image" and mime in _PASSTHROUGH_IMAGE_MIMES and size <= max_bytes:
        return None

    filename = neutralize_untrusted_text(shaped["filename"] or "(no name)", 120)
    who = neutralize_untrusted_text(
        _describe_unapproved_sender(sender, to_user=True),
        200,
    )
    return (
        "Open this attachment?\n\n"
        f"\"{filename}\" ({neutralize_untrusted_text(mime or 'unknown', 80)}, "
        f"{size / 1024:.0f} KB) is from {who}. Opening it decodes the file in "
        "a sandboxed process on this Mac."
    )


def attachment_approval_request(attachment_id: int) -> dict[str, str] | None:
    """Describe an attachment whose decoding the user has to approve.

    Returns None when there is nothing to approve: the attachment is missing,
    is not a kind that gets decoded, or comes from the user or a trusted
    address. Otherwise returns the ``filename`` and ``sender`` address as
    stored, which an approval must name exactly, and ``who``, a label for the
    sender. Size is ignored, so an image small enough to pass through today
    can still be approved for a later, smaller ``max_bytes``.
    """
    shaped, _ = _load_attachment_row(attachment_id)
    if shaped is None:
        return None
    path = shaped["path"]
    if not path or not Path(path).exists():
        return None
    sender = _sender_needing_approval(shaped)
    if sender is None:
        return None
    kind, _ = _attachment_kind((shaped["mime_type"] or "").lower(), path)
    if kind not in {"image", "pdf", "office"}:
        return None
    return {
        "filename": str(shaped["filename"] or ""),
        "sender": str(shaped.get("sender_handle") or ""),
        "who": _describe_unapproved_sender(sender, to_user=True),
    }
