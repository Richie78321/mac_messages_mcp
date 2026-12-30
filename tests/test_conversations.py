# Copyright (c) 2023 Carter Lasalle
"""Reads by conversation, on a synthetic chat.db.

Unlike the mocked read tests, these run the real SQL against a temporary
SQLite database shaped like chat.db, because what they pin is how rows relate:
a reply whose ``handle_id`` is 0, one person spread over several chat rows, a
tapback as the newest row. Every name, number and message here is invented.
"""

import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

import mac_messages_mcp.messages as messages
from mac_messages_mcp.messages import (
    _automated_sender_reason,
    _conversation_kind,
    _to_apple_ns,
    find_people_by_name,
    fuzzy_search_messages,
    get_recent_messages,
    list_conversations,
    process_contacts,
)

ALICE = "+14155550101"
ALICE_EMAIL = "alice@example.com"
BOB = "+14155550102"
CAROL = "+14155550103"
STRANGER = "+14155550104"
JOHN_A = "+14155550105"
JOHN_B = "+14155550106"
SHORT_CODE = "72345"
TOLL_FREE = "+18005550199"
SKI_TRIP = "chat100200300"
UNTITLED = "chat400500600"

# Oldest first; each message is one minute after the previous one.
_START = datetime.now(timezone.utc) - timedelta(days=3)

_SCHEMA = """
CREATE TABLE handle (ROWID INTEGER PRIMARY KEY, id TEXT, service TEXT);
CREATE TABLE chat (
    ROWID INTEGER PRIMARY KEY, guid TEXT, chat_identifier TEXT,
    display_name TEXT, style INTEGER, room_name TEXT, service_name TEXT
);
CREATE TABLE chat_handle_join (chat_id INTEGER, handle_id INTEGER);
CREATE TABLE message (
    ROWID INTEGER PRIMARY KEY, guid TEXT, text TEXT, attributedBody BLOB,
    handle_id INTEGER DEFAULT 0, date INTEGER, is_from_me INTEGER DEFAULT 0,
    is_read INTEGER DEFAULT 1, is_sent INTEGER, is_delivered INTEGER,
    service TEXT, cache_roomnames TEXT, associated_message_type INTEGER DEFAULT 0,
    associated_message_guid TEXT, thread_originator_guid TEXT,
    error INTEGER DEFAULT 0, item_type INTEGER DEFAULT 0,
    is_finished INTEGER DEFAULT 1, is_system_message INTEGER DEFAULT 0
);
CREATE TABLE chat_message_join (chat_id INTEGER, message_id INTEGER);
CREATE TABLE attachment (
    ROWID INTEGER PRIMARY KEY, filename TEXT, transfer_name TEXT, mime_type TEXT,
    uti TEXT, total_bytes INTEGER, is_sticker INTEGER, hide_attachment INTEGER,
    created_date INTEGER
);
CREATE TABLE message_attachment_join (message_id INTEGER, attachment_id INTEGER);
"""

# (rowid, id, service)
_HANDLES = [
    (1, ALICE, "iMessage"),
    (2, ALICE, "SMS"),
    (3, ALICE_EMAIL, "iMessage"),
    (4, BOB, "iMessage"),
    (5, CAROL, "iMessage"),
    (6, SHORT_CODE, "SMS"),
    (7, STRANGER, "iMessage"),
    (8, JOHN_A, "iMessage"),
    (9, JOHN_B, "iMessage"),
    (10, TOLL_FREE, "SMS"),
]

# (rowid, service, identifier, display_name, style, member handle rowids)
_CHATS = [
    (1, "iMessage", ALICE, None, 45, [1]),
    (2, "SMS", ALICE, None, 45, [2]),
    (3, "iMessage", ALICE_EMAIL, None, 45, [3]),
    (4, "iMessage", BOB, None, 45, [4]),
    (5, "iMessage", SKI_TRIP, "Ski Trip", 43, [1, 4, 5]),
    (6, "iMessage", UNTITLED, None, 43, [4, 5]),
    (7, "SMS", SHORT_CODE, None, 45, [6]),
    (8, "iMessage", STRANGER, None, 45, [7]),
    (9, "SMS", TOLL_FREE, None, 45, [10]),
    (10, "iMessage", JOHN_A, None, 45, [8]),
    (11, "iMessage", JOHN_B, None, 45, [9]),
]


def _attributed(text: str) -> bytes:
    """A message body stored only in attributedBody, as recent macOS does."""
    encoded = text.encode("utf-8")
    return (
        b"prefix"
        + b"NSString"
        + b"\x01\x00\x84\x01+"
        + bytes([len(encoded)])
        + encoded
        + b"trailing"
    )


# (key, chat rowid, handle rowid, from me, text, extras)
_MESSAGES = [
    # Alice, across her iMessage, SMS and email threads.
    ("a1", 1, 1, 0, "Dinner Friday?", {}),
    # The reply carries no handle: the case a handle filter loses.
    ("a2", 1, 0, 1, "Yes, 7pm works", {}),
    ("a3", 2, 2, 0, "Running late", {"service": "SMS"}),
    ("a4", 2, 2, 1, "No problem", {"service": "SMS"}),
    ("a5", 3, 3, 0, None, {"attributedBody": _attributed("Sent you the photos")}),
    ("a6", 1, 1, 0, "thank you!", {"is_read": 0}),
    ("a7", 1, 0, 1, None, {"tapback": (2001, "a6")}),
    # Bob: the user wrote last, Bob only tapbacked.
    ("b1", 4, 4, 0, "Can you send the doc?", {}),
    ("b2", 4, 4, 1, "Sent!", {}),
    ("b3", 4, 4, 0, None, {"tapback": (2000, "b2")}),
    # A titled group.
    ("g1", 5, 5, 0, "Who is driving?", {"room": SKI_TRIP}),
    ("g2", 5, 0, 1, "I can", {"room": SKI_TRIP}),
    ("g3", 5, 1, 0, "Great", {"room": SKI_TRIP}),
    # An untitled group.
    ("u1", 6, 4, 0, "lunch?", {"room": UNTITLED}),
    ("u2", 6, 0, 1, "sure", {"room": UNTITLED}),
    # A system row: Bob renamed nothing worth reading, and it is not a message.
    ("u3", 6, 4, 0, None, {"room": UNTITLED, "item_type": 2}),
    # Automated senders.
    ("s1", 7, 6, 0, "Your code is 493021", {"service": "SMS"}),
    ("t1", 9, 10, 0, "Your appointment is tomorrow", {"service": "SMS"}),
    # Someone not in Contacts, never answered.
    ("k1", 8, 7, 0, "Hi, this is the plumber", {"is_read": 0}),
    # Two different people with the same name.
    ("ja1", 10, 8, 0, "hey", {}),
    ("jb1", 11, 9, 1, "hello", {}),
]

# Address book rows as _load_addressbook_contacts would read them.
_CONTACTS = [
    {
        "_source": 0,
        "record_id": 1,
        "first_name": "Alice",
        "last_name": "Smith",
        "phone": ALICE,
    },
    {
        "_source": 0,
        "record_id": 1,
        "first_name": "Alice",
        "last_name": "Smith",
        "email": ALICE_EMAIL,
    },
    # The same Alice saved again in a second account, number only.
    {
        "_source": 1,
        "record_id": 7,
        "first_name": "Alice",
        "last_name": "Smith",
        "phone": "(415) 555-0101",
    },
    {
        "_source": 0,
        "record_id": 2,
        "first_name": "Bob",
        "last_name": "Jones",
        "phone": BOB,
    },
    {
        "_source": 0,
        "record_id": 3,
        "first_name": "Carol",
        "last_name": "Diaz",
        "phone": CAROL,
    },
    {
        "_source": 0,
        "record_id": 4,
        "first_name": "John",
        "last_name": "Smith",
        "phone": JOHN_A,
    },
    {
        "_source": 0,
        "record_id": 5,
        "first_name": "John",
        "last_name": "Smith",
        "phone": JOHN_B,
    },
    # A longer name that a search for "Alice Smith" also partially matches.
    {
        "_source": 0,
        "record_id": 6,
        "first_name": "Alice",
        "last_name": "Smithson",
        "phone": "+14155550107",
    },
]


@pytest.fixture
def chat_db(tmp_path, monkeypatch):
    """A temporary chat.db and address book, wired in for the test."""
    path = tmp_path / "chat.db"
    conn = sqlite3.connect(path)
    conn.executescript(_SCHEMA)
    conn.executemany("INSERT INTO handle VALUES (?, ?, ?)", _HANDLES)
    for rowid, service, identifier, display_name, style, members in _CHATS:
        marker = "+" if style == 43 else "-"
        conn.execute(
            "INSERT INTO chat VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                rowid,
                f"{service};{marker};{identifier}",
                identifier,
                display_name,
                style,
                identifier if style == 43 else None,
                service,
            ),
        )
        conn.executemany(
            "INSERT INTO chat_handle_join VALUES (?, ?)",
            [(rowid, member) for member in members],
        )
    dates = {}
    for index, (key, chat, handle, from_me, text, extra) in enumerate(_MESSAGES):
        rowid = index + 1
        date = _to_apple_ns(_START + timedelta(minutes=index))
        dates[key] = date
        tapback_type, tapback_target = extra.get("tapback", (0, None))
        conn.execute(
            """
            INSERT INTO message (
                ROWID, guid, text, attributedBody, handle_id, date, is_from_me,
                is_read, service, cache_roomnames, associated_message_type,
                associated_message_guid, item_type
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                rowid,
                f"guid-{key}",
                text,
                extra.get("attributedBody"),
                handle,
                date,
                from_me,
                extra.get("is_read", 1),
                extra.get("service", "iMessage"),
                extra.get("room"),
                tapback_type,
                f"p:0/guid-{tapback_target}" if tapback_target else None,
                extra.get("item_type", 0),
            ),
        )
        conn.execute("INSERT INTO chat_message_join VALUES (?, ?)", (chat, rowid))
    conn.commit()
    conn.close()

    monkeypatch.setattr(messages, "get_messages_db_path", lambda: str(path))
    contacts = process_contacts([dict(row) for row in _CONTACTS])
    monkeypatch.setattr(messages, "get_cached_contacts", lambda: contacts)
    return dates


def _lines(result) -> list[str]:
    """Split a tool result into its lines, without the untrusted wrapper."""
    return str(result).split("\n")


def _read(**kwargs) -> list[str]:
    kwargs.setdefault("hours", 24 * 30)
    return _lines(get_recent_messages.__wrapped__(**kwargs))


def _conversations(**kwargs) -> list[str]:
    return _lines(list_conversations.__wrapped__(**kwargs))


def _entry(lines: list[str], name: str) -> list[str]:
    """The headline and detail lines of one listed conversation."""
    start = next(i for i, line in enumerate(lines) if f". {name} [" in line)
    entry = [lines[start]]
    for line in lines[start + 1 :]:
        if not line.startswith("   "):
            break
        entry.append(line)
    return entry


# ---------------------------------------------------------------------------
# Reading one person's conversation
# ---------------------------------------------------------------------------


def test_contact_read_includes_replies_that_carry_no_handle(chat_db):
    text = "\n".join(_read(contact="Alice Smith"))
    # a2 has handle_id 0 and a7 is the user's tapback; both belong to the thread.
    assert "You -> Alice Smith [iMessage]: Yes, 7pm works" in text
    assert "Alice Smith [iMessage]: Dinner Friday?" in text
    assert "[tapback: liked]" in text


def test_contact_read_merges_sms_imessage_and_email_threads(chat_db):
    text = "\n".join(_read(contact="Alice Smith"))
    assert "Running late" in text  # SMS thread
    assert "You -> Alice Smith [SMS]: No problem" in text
    assert "Sent you the photos" in text  # email thread, attributedBody only
    assert "thank you!" in text


def test_contact_read_leaves_group_messages_out_unless_asked(chat_db):
    assert "Great" not in "\n".join(_read(contact="Alice Smith"))
    with_groups = "\n".join(_read(contact="Alice Smith", include_group_chats=True))
    assert "[Ski Trip] Alice Smith [iMessage]: Great" in with_groups
    assert "Yes, 7pm works" in with_groups


def test_exact_name_wins_over_a_partial_match(chat_db):
    # "Alice Smithson" also matches the search; it must not force a choice.
    result = "\n".join(_read(contact="Alice Smith"))
    assert "Multiple contacts" not in result
    assert "Dinner Friday?" in result


def test_phone_number_of_a_contact_reads_the_whole_person(chat_db):
    text = "\n".join(_read(contact="(415) 555-0101"))
    assert "Sent you the photos" in text  # reached through her email thread
    assert "You -> Alice Smith [iMessage]: Yes, 7pm works" in text


def test_chat_id_reads_exactly_that_thread_on_every_service(chat_db):
    email_only = "\n".join(_read(chat_id=ALICE_EMAIL))
    assert "Sent you the photos" in email_only
    assert "Dinner Friday?" not in email_only
    # The phone identifier names two chat rows, iMessage and SMS.
    by_number = "\n".join(_read(chat_id=ALICE))
    assert "Dinner Friday?" in by_number
    assert "Running late" in by_number
    assert "Sent you the photos" not in by_number


def test_chat_id_is_accepted_where_a_contact_is(chat_db):
    text = "\n".join(_read(contact=SKI_TRIP))
    assert "[Ski Trip] You [iMessage]: I can" in text
    assert "[Ski Trip] Carol Diaz [iMessage]: Who is driving?" in text
    assert "Dinner Friday?" not in text


def test_ambiguous_name_lists_each_person_with_handles_and_last_message(chat_db):
    result = "\n".join(_read(contact="John Smith"))
    assert "Multiple contacts found matching 'John Smith'" in result
    today = (_START).astimezone().strftime("%Y-%m-%d")
    assert f"1. John Smith ({JOHN_A}) - last message {today}" in result
    assert f"2. John Smith ({JOHN_B}) - last message {today}" in result
    # The numbered choice then resolves through the shared contact:N store.
    assert "hello" in "\n".join(_read(contact="contact:2"))
    assert "hey" in "\n".join(_read(contact="contact:1"))


def test_person_known_only_from_groups_is_explained_not_empty(chat_db):
    lines = _read(contact="Carol Diaz")
    assert "No one-to-one conversation with Carol Diaz" in lines[0]
    assert any("[Ski Trip] Carol Diaz" in line for line in lines)


def test_fuzzy_search_by_contact_finds_the_users_own_reply(chat_db):
    result = str(
        fuzzy_search_messages.__wrapped__("7pm", hours=24 * 30, contact="Alice Smith"),
    )
    assert "You -> Alice Smith [iMessage]: Yes, 7pm works" in result
    assert f"- Alice Smith: chat ID {ALICE}" in result


# ---------------------------------------------------------------------------
# Saying who a message was to
# ---------------------------------------------------------------------------


def test_unscoped_read_labels_every_message_with_its_conversation(chat_db):
    lines = _read()
    text = "\n".join(lines)
    assert "You -> Bob Jones [iMessage]: Sent!" in text
    assert "[Ski Trip] You [iMessage]: I can" in text
    # An untitled group is named after its participants.
    assert "[Group: Bob Jones, Carol Diaz] You [iMessage]: sure" in text
    assert f"You -> {JOHN_B} [iMessage]: hello" not in text  # saved contact
    assert "You -> John Smith [iMessage]: hello" in text


def test_read_opens_with_the_chat_id_of_each_conversation(chat_db):
    lines = _read()
    assert lines[0] == "Conversations in this result:"
    legend = [line for line in lines if line.startswith("- ")]
    assert f"- Bob Jones: chat ID {BOB}" in legend
    assert f"- [Ski Trip]: chat ID {SKI_TRIP}" in legend
    assert f"- [Group: Bob Jones, Carol Diaz]: chat ID {UNTITLED}" in legend
    assert f"- {STRANGER}: chat ID {STRANGER}" in legend
    assert len(legend) == len(set(legend))


# ---------------------------------------------------------------------------
# Listing conversations
# ---------------------------------------------------------------------------


def test_one_person_is_one_conversation(chat_db):
    lines = _conversations()
    headlines = [line for line in lines if ". Alice Smith [" in line]
    assert len(headlines) == 1
    entry = "\n".join(_entry(lines, "Alice Smith"))
    assert f"chat ID: {ALICE}, {ALICE_EMAIL}" in entry
    # 7 rows across three chat rows; one unread.
    assert "7 message(s), 1 unread" in entry


def test_last_message_names_sender_and_previews_it(chat_db):
    lines = _conversations()
    assert 'from them: "thank you!"' in _entry(lines, "Alice Smith")[0]
    assert 'from you: "Sent!"' in _entry(lines, "Bob Jones")[0]
    assert 'from Alice Smith: "Great"' in _entry(lines, "[Ski Trip]")[0]
    assert "[group]" in _entry(lines, "[Group: Bob Jones, Carol Diaz]")[0]


def test_a_tapback_is_not_a_reply_but_is_noted(chat_db):
    lines = _conversations()
    alice = "\n".join(_entry(lines, "Alice Smith"))
    # The user's tapback is the newest row, yet Alice still wrote last.
    assert "awaiting your reply: 2 message(s) from them" in alice
    assert "since your last on" in alice and '"No problem"' in alice
    assert "you liked their last message (a tapback, not a reply)" in alice
    bob = "\n".join(_entry(lines, "Bob Jones"))
    assert "you wrote last" in bob
    assert "they loved your last message (a tapback, not a reply)" in bob


def test_last_from_them_lists_who_is_waiting_on_the_user(chat_db):
    lines = _conversations(last_from="them", kind="direct")
    text = "\n".join(lines)
    assert ". Alice Smith [direct]" in text
    assert ". John Smith [direct]" in text  # John A wrote "hey"
    assert "Bob Jones" not in text
    assert "Ski Trip" not in text
    stranger = "\n".join(_entry(lines, STRANGER))
    assert "you have never written in this conversation" in stranger
    # A thread ending in thanks is still listed: judging it is the reader's job.
    assert "thank you!" in text


def test_system_rows_do_not_change_who_wrote_last(chat_db):
    # The newest row of the untitled group is a rename event from Bob.
    entry = "\n".join(_entry(_conversations(), "[Group: Bob Jones, Carol Diaz]"))
    assert 'from you: "sure"' in entry
    assert "you wrote last" in entry


def test_group_entries_do_not_claim_a_reply_is_owed(chat_db):
    entry = "\n".join(_entry(_conversations(), "[Ski Trip]"))
    assert "others wrote last: 1 message(s) from others" in entry
    assert "awaiting your reply" not in entry


def test_last_from_me_lists_who_the_user_is_waiting_on(chat_db):
    text = "\n".join(_conversations(last_from="me"))
    assert ". Bob Jones [direct]" in text
    assert "[Group: Bob Jones, Carol Diaz] [group]" in text
    assert "Alice Smith" not in text.replace("from Alice Smith", "")


def test_automated_senders_are_hidden_and_counted(chat_db):
    text = "\n".join(_conversations())
    assert "Your code is" not in text
    assert "appointment" not in text
    assert "(2 automated conversation(s) hidden" in text
    shown = _conversations(include_automated=True)
    assert "automated sender (short code)" in "\n".join(_entry(shown, SHORT_CODE))
    assert "automated sender (toll-free number)" in "\n".join(
        _entry(shown, TOLL_FREE),
    )
    assert "hidden" not in "\n".join(shown)


def test_kind_filter(chat_db):
    groups = "\n".join(_conversations(kind="group"))
    assert "[Ski Trip]" in groups
    assert "Bob Jones [direct]" not in groups
    direct = "\n".join(_conversations(kind="direct"))
    assert "[group]" not in direct


def test_unread_only(chat_db):
    text = "\n".join(_conversations(unread_only=True))
    assert ". Alice Smith [direct]" in text
    assert f". {STRANGER} [direct]" in text
    assert "Bob Jones" not in text


@pytest.mark.parametrize(
    "not_a_message",
    ["item_type = 1", "is_finished = 0", "is_system_message = 1"],
)
def test_unread_counts_only_what_messages_counts(chat_db, not_a_message):
    # Messages leaves these rows out of its own unread count, so a conversation
    # whose only is_read = 0 rows are of this kind shows as read there.
    conn = sqlite3.connect(messages.get_messages_db_path())
    conn.execute("UPDATE message SET is_read = 1")
    conn.execute(
        f"UPDATE message SET is_read = 0, {not_a_message} WHERE guid = 'guid-a6'"
    )
    conn.execute("UPDATE message SET is_read = 0 WHERE guid = 'guid-k1'")
    conn.commit()
    conn.close()

    listed = "\n".join(_conversations(unread_only=True))
    assert f". {STRANGER} [direct]" in listed
    assert "Alice Smith" not in listed

    alice = "\n".join(_entry(_conversations(), "Alice Smith"))
    assert "message(s), 0 unread" in alice

    unread = "\n".join(_read(unread_only=True))
    assert "plumber" in unread
    assert "thank you!" not in unread


def test_paging_covers_every_conversation_exactly_once(chat_db):
    everything = [line for line in _conversations(limit=100) if "] - last" in line]
    paged: list[str] = []
    offset = 0
    while True:
        lines = _conversations(limit=2, offset=offset)
        page = [line for line in lines if "] - last" in line]
        paged.extend(page)
        if not any(f"offset={offset + 2}" in line for line in lines):
            break
        offset += 2

    def names(headlines):
        return [line.split(". ", 1)[1].split(" - last")[0] for line in headlines]

    assert names(paged) == names(everything)
    assert len(everything) == 7  # 9 conversations, 2 automated ones hidden
    assert lines[0].startswith("Conversations 7-7 of 7")


def test_most_recent_conversation_comes_first_and_freshness_is_stated(chat_db):
    lines = _conversations()
    assert "Newest message in the database:" in lines[0]
    # jb1 is the newest row in the fixture.
    assert lines[1].startswith("1. John Smith [direct]")
    assert 'from you: "hello"' in lines[1]


def test_date_filters_apply_to_the_last_message(chat_db):
    tomorrow = (datetime.now(timezone.utc) + timedelta(days=1)).strftime("%Y-%m-%d")
    assert "No conversations match" in "\n".join(_conversations(start_date=tomorrow))
    long_ago = "2001-01-02"
    assert "No conversations match" in "\n".join(_conversations(end_date=long_ago))
    assert ". Alice Smith [" in "\n".join(_conversations(start_date=long_ago))


def test_list_conversations_validates_its_arguments():
    assert "limit must be positive" in list_conversations(limit=0)
    assert "at most 1000" in list_conversations(limit=5000)
    assert "offset cannot be negative" in list_conversations(offset=-1)
    assert "kind must be one of" in list_conversations(kind="people")
    assert "last_from must be one of" in list_conversations(last_from="nobody")
    assert "start_date must be YYYY-MM-DD" in list_conversations(start_date="x")
    assert "end_date must be YYYY-MM-DD" in list_conversations(end_date="x")


def test_list_conversations_surfaces_database_errors(monkeypatch):
    monkeypatch.setattr(
        messages,
        "query_messages_db",
        lambda *_args, **_kwargs: [{"error": "disk error"}],
    )
    assert "Error accessing chats: disk error" in list_conversations()


def test_output_is_wrapped_as_untrusted(chat_db):
    assert str(list_conversations()).startswith("<untrusted-mcp-output>")


# ---------------------------------------------------------------------------
# Small pieces
# ---------------------------------------------------------------------------


def test_style_45_is_a_direct_chat_and_urn_biz_is_business():
    assert _conversation_kind(45, "iMessage;-;+14155550101") == "direct"
    assert _conversation_kind(45, "urn:biz:abc-123") == "business"
    assert _conversation_kind(43, "chat123") == "group"
    assert _conversation_kind(None, None) == "direct"


@pytest.mark.parametrize(
    ("identifier", "reason"),
    [
        ("72345", "short code"),
        ("AMAZON", "sender name"),
        ("urn:biz:abc-123", "business chat"),
        ("+18005550199", "toll-free number"),
        ("+14155550104", None),
        ("someone@example.com", None),
    ],
)
def test_automated_sender_detection_is_structural(identifier, reason):
    assert _automated_sender_reason(identifier) == reason


def test_people_are_grouped_by_address_book_record(chat_db):
    people = find_people_by_name("Alice Smith")
    alice = next(p for p in people if p["name"] == "Alice Smith")
    # Phone and email of one record, plus the duplicate record in a second
    # account, are one person.
    assert sorted(alice["handles"]) == sorted([ALICE, ALICE_EMAIL])
    johns = [p for p in find_people_by_name("John Smith") if p["score"] >= 1.0]
    assert len(johns) == 2  # same name, different people


def test_shared_number_does_not_merge_people_with_different_names():
    landline = "+14155550150"
    process_contacts(
        [
            {
                "_source": 0,
                "record_id": 1,
                "first_name": "Mum",
                "last_name": "Lee",
                "phone": landline,
            },
            {
                "_source": 0,
                "record_id": 1,
                "first_name": "Mum",
                "last_name": "Lee",
                "phone": "+14155550151",
            },
            {
                "_source": 0,
                "record_id": 2,
                "first_name": "Dad",
                "last_name": "Lee",
                "phone": landline,
            },
            {
                "_source": 0,
                "record_id": 2,
                "first_name": "Dad",
                "last_name": "Lee",
                "phone": "+14155550152",
            },
        ],
    )
    mum = messages._KEY_TO_PERSON["+14155550151"]
    dad = messages._KEY_TO_PERSON["+14155550152"]
    assert mum != dad
    # The shared number belongs to exactly one of them, never to both.
    owners = [p for p, keys in messages._PERSON_KEYS.items() if landline in keys]
    assert len(owners) == 1
