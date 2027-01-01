"""An account made under a removed user's id starts empty.

Every table with a user column is archived, deleted or named below as kept,
and what stays for somebody else, or for the install, no longer carries the id.
"""

import re
import sqlite3

import pytest

from istota import db, user_profiles
from istota.config import EmailConfig, UserConfig
from istota.mail import aliases
from istota.maintenance import removal_archive
from istota.outbound import evidence
from istota.relay import relays
from istota.wallet import purchases

GONE = db.REMOVED_USER


@pytest.fixture
def config(make_config, tmp_path):
    (tmp_path / "state").mkdir()
    cfg = make_config(
        db_path=tmp_path / "state" / "istota.db", workspace_mount_path=None,
        users={"alice": UserConfig(), "bob": UserConfig(display_name="Bob")},
    )
    db.init_db(cfg.db_path)
    for user in ("alice", "bob"):
        user_profiles.ensure_profile(cfg.db_path, user)
    return cfg


def _remove(config, *, recreate=True):
    report = removal_archive.remove_user(config, "alice")
    assert report.complete, report.problems
    if recreate:
        user_profiles.ensure_profile(config.db_path, "alice")
    return report


def _archived(report, table):
    conn = sqlite3.connect(report.archive / removal_archive.ROWS_FILE)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(row) for row in conn.execute(f'SELECT * FROM "{table}"')]
    finally:
        conn.close()


# --- every user column in the schema ----------------------------------------

#: A column whose value may be a user's id.
_USER_COLUMN = re.compile(
    r"user_id$|_by$|^actor$|actor_id|owner|requester|^person$|admin_id|^holder_id$|^tag$|surface_ref$|^user")

#: Matches the pattern and never holds a user's id.
_NOT_A_USER = {
    ("credential_audit", "actor"),        # how, not who: web, cli, task
    ("secrets_history", "actor"),         # the same
    ("assignment_events", "actor"),       # user, assignment or system
    ("assignment_wakes", "fired_by"),     # time, inbox, deadline or manual
    ("forge_accounts", "owner_kind"),     # user or group
    ("knowledge_facts", "superseded_by"),  # another fact
    ("notifications", "resolved_by"),     # user or system
    ("room_bindings", "surface_ref"),     # the surface's conversation
    ("task_traffic", "named_by"),         # user, content or model
    ("tasks", "locked_by"),               # the worker
    ("whatsapp_user_bindings", "username"),  # WhatsApp's name for them
}

#: Kept under the id on purpose, with why an account made later gets nothing by it.
_KEPT = {
    ("rooms", "user_id"): "who made a room others were in; access is the roster",
    ("messages", "author_user_id"): "who wrote a turn in a room others were in",
    ("web_chat_messages", "user_id"): "a store nothing reads, deleted with its room",
    ("message_deletions", "deleted_by"): "who deleted a message there",
    ("talk_messages", "actor_id"): "the Talk server's own record of a room",
    ("room_vetoes", "person"): "who switched the bot off in a room others are in",
    ("room_epochs", "person"): "who joined or left a room others are in",
    ("room_policy", "veto_on_by"): "who switched the bot on again there",
    ("room_policy", "vetoed_by"): "who switched it off there",
    ("room_participants", "surface_ref"): "the surface's handle, still on its roster",
    ("task_steers", "user_id"): "a note given to somebody else's task",
    ("groups", "created_by"): "a group's history",
    ("group_members", "user_id"): "an ended membership; a new one is a new row",
    ("group_members", "added_by"): "a group's history",
    ("group_members", "ended_by"): "a group's history",
    ("group_events", "actor_id"): "a group's history",
    ("group_events", "subject_user_id"): "a group's history",
    ("group_room_requests", "actor_id"): "a group's history",
    ("group_kv", "written_by"): "who wrote a group's value",
    ("shared_kv", "written_by"): "who wrote a value everybody reads",
    ("group_briefing_configs", "created_by"): "a group's briefing",
    ("group_briefing_configs", "updated_by"): "a group's briefing",
    ("group_briefing_configs", "deleted_by"): "a group's briefing",
    ("group_briefing_configs", "admin_hold_by"): "a group's briefing",
    ("group_briefing_source_grants", "owner_id"): "revoked, and tied to the ended membership",
    ("group_briefing_recipients", "user_id"): "tied to the ended membership",
    ("briefing_configs", "admin_hold_by"): "which admin holds somebody else's briefing",
    ("i18n_strings", "reviewed_by"): "which admin reviewed a translation",
    ("config_change_requests", "admin_id"): "which admin changed the configuration",
    ("network_requests", "decided_by"): "which admin decided somebody else's request",
    ("site_rules", "set_by"): "which admin allowed or blocked a site for the others",
    ("traffic_findings", "closed_by"): "which admin closed a finding about somebody else",
    ("whatsapp_runtime", "pairing_requested_by"): "which admin asked for the pairing",
    ("permissions", "granted_by"): "which admin gave somebody else the permission",
    ("forge_accounts", "updated_by"): "who last changed another owner's Git account",
    ("web_auth_retired_epochs", "user_id"): "keeps the old session cookies refused",
    ("web_auth_tokens", "created_by"): "who made somebody else's sign-in link",
}

#: What the generic row below gets wrong for a table.
_VALUES = {
    "assignments": {"budget": "{}", "state": "abandoned"},
    "assignment_wakes": {"fired_by": "time"},
    "location_share_grants": {"duration_seconds": 300, "state": "active"},
    "whatsapp_runtime": {"singleton": 1},
    "signup_tags": {"user_id": "alice"},  # a tag is `<its user>+<slug>`
    "signup_emails": {"user_id": "alice"},
    "outbound_drafts": {"status": "discarded"},
    "message_relays": {"state": "answered"},
    "site_rules": {"rule": "block"},  # an allow names no user
    "whatsapp_skill_requests": {"kind": "room_post", "state": "sent"},
}
_ROOM_COLUMNS = {"room_token", "conversation_token", "token"}


def _fill(conn, table, column, value, room, n):
    sql = conn.execute("SELECT sql FROM sqlite_master WHERE name = ?", (table,)).fetchone()[0]
    info = conn.execute(f'PRAGMA table_info("{table}")').fetchall()
    fixed = _VALUES.get(table, {})
    row = {}
    for _cid, name, kind, notnull, default, pk in info:
        numeric = any(t in kind.upper() for t in ("INT", "REAL", "NUM"))
        if name == column:
            row[name] = value
        elif name in fixed:
            row[name] = fixed[name]
        elif not (notnull or pk) or default is not None:
            continue
        elif numeric:
            row[name] = 9000 + n
        elif name in _ROOM_COLUMNS and table != "web_chat_rooms":
            row[name] = room
        else:
            choice = re.search(rf"\b{name}\b[^,]*?IN\s*\(\s*'([^']+)'", sql, re.S)
            row[name] = choice.group(1) if choice else f"{name}-{n}"
    names = ", ".join(f'"{name}"' for name in row)
    try:
        conn.execute(f'INSERT INTO "{table}" ({names}) VALUES ({", ".join("?" * len(row))})',
                     list(row.values()))
    except sqlite3.IntegrityError as exc:
        # One row per room, or per install: it is there already.
        if "UNIQUE" not in str(exc):
            raise
        conn.execute(f'UPDATE "{table}" SET "{column}" = ?', (value,))


def _user_columns(conn):
    for (table,) in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE '%_fts%'").fetchall():
        for info in conn.execute(f'PRAGMA table_info("{table}")').fetchall():
            if _USER_COLUMN.search(info[1]) and (table, info[1]) not in _NOT_A_USER:
                yield table, info[1]


def _naming(conn, value="alice"):
    """Every live table and column with a row that names the user."""
    found = set()
    for (table,) in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE '%_fts%'").fetchall():
        for info in conn.execute(f'PRAGMA table_info("{table}")').fetchall():
            if conn.execute(
                f'SELECT 1 FROM "{table}" WHERE "{info[1]}" IN (?, ?) OR "{info[1]}" LIKE ? LIMIT 1',
                (value, f"u:{value}", f"{value}+%"),
            ).fetchone():
                found.add((table, info[1]))
    return found


def test_every_user_column_is_archived_deleted_or_named_as_kept(config):
    """A new table with a user column has to be handled by the removal, or
    named in `_KEPT` with why an account made later gets nothing by it."""
    with db.get_db(config.db_path) as conn:
        shared = db.create_web_chat_room(conn, "alice", "Trip").token
        db.add_room_member(conn, shared, "bob", acknowledged=True)
    conn = sqlite3.connect(config.db_path)
    conn.execute("PRAGMA foreign_keys = OFF")
    columns = list(_user_columns(conn))
    already = _naming(conn)
    for n, (table, column) in enumerate(columns):
        if (table, column) in already:
            continue
        value = {"person": "u:alice", "tag": "alice+shop"}.get(column, "alice")
        _fill(conn, table, column, value, shared, n)
    conn.commit()
    assert set(columns) <= _naming(conn), "the test did not write a row for these"
    conn.close()

    _remove(config, recreate=False)

    with db.get_db(config.db_path) as conn:
        left = _naming(conn)
        assert left - set(_KEPT) == set()
        # Named as kept, and gone by now: a stale entry.
        assert set(_KEPT) - left == set()


# --- what the next account and the other person see ---------------------------


def _relay(conn, ident, asker, recipient, *, state="answered", answer="Half past four",
           return_state="delivered"):
    conn.execute(
        "INSERT INTO whatsapp_skill_requests (id, requester_user_id, request_key, kind, "
        "recipient_user_id, relay_id, text, content_hash, service_body, service_hash, provider, "
        "binding_fingerprint, state) VALUES (?, ?, 'k', 'relay_question', ?, ?, 'When?', 'h', "
        "'body', 'h', 'room', 'f', ?)",
        (f"q-{ident}", asker, recipient, ident, "sent" if state == "answered" else "sending"),
    )
    conn.execute(
        "INSERT INTO message_relays (id, asker_user_id, recipient_user_id, surface, request_id, "
        "question, asker_display, origin, audience, provider, binding_fingerprint, state, "
        "answer_text, return_state, return_reference, destination, content_expires_at) "
        "VALUES (?, ?, ?, 'room', ?, 'When?', ?, '{\"surface\": \"web\"}', '[]', 'room', 'f', ?, ?, ?, "
        "?, '{\"kind\": \"room\", \"room_token\": \"rm_x\", \"label\": \"private room\"}', "
        "datetime('now', '+1 day'))",
        (ident, asker, recipient, f"q-{ident}", asker.title(), state,
         answer if state == "answered" else None, return_state, f"relay-return:{ident}"),
    )


def _rows(conn, sql, *params):
    return [dict(row) for row in conn.execute(sql, params)]


def test_purchases_and_signup_mail_are_archived(config):
    with db.get_db(config.db_path) as conn:
        conn.execute(
            "INSERT INTO wallet_purchases (user_id, task_id, card_label, card_last_four, "
            "merchant_host, amount_cents, currency, description, state) "
            "VALUES ('alice', 1, 'Visa', '4242', 'shop.example.com', 900, 'EUR', 'A present', 'completed')")
        assert db.reserve_signup_tag(conn, "alice", "shop")
        db.activate_signup_tag(conn, "alice", "shop")
        db.file_signup_email(conn, "alice+shop", sender="shop@example.com", subject="Welcome",
                             body="Code 123456", window_minutes=0)
    report = _remove(config)
    with db.get_db(config.db_path) as conn:
        assert purchases.list_purchases(conn, "alice") == []
        assert db.signup_inbox(conn, "alice", "shop") is None
        assert db.signup_tag(conn, "alice+shop") is None
        # The new account can sign up at the same site.
        assert db.reserve_signup_tag(conn, "alice", "shop")
    assert _archived(report, "wallet_purchases")[0]["description"] == "A present"
    assert _archived(report, "signup_emails")[0]["body"] == "Code 123456"
    assert _archived(report, "signup_tags")[0]["closed_at"]


def test_mail_aliases_are_revoked_and_archived_with_their_mail(config):
    config.email = EmailConfig(enabled=True, bot_email="istota@bot.example.com", catchall_domain=True)
    with db.get_db(config.db_path) as conn:
        alias = aliases.mint_alias(conn, config, "alice", "acme")
        aliases.file_message(conn, config, alias, sender="shop@acme.example", subject="Reset",
                             body="Code 123456")
        bobs = aliases.mint_alias(conn, config, "bob", "acme")
        aliases.file_message(conn, config, bobs, sender="shop@acme.example", subject="Hi", body="Hi")
    report = _remove(config)
    with db.get_db(config.db_path) as conn:
        assert aliases.list_aliases(conn, "alice") == []
        assert aliases.get_alias_by_address(conn, alias.alias) is None
        assert aliases.list_messages(conn, "alice", alias.id) == []
        assert [a.status for a in aliases.list_aliases(conn, "bob")] == ["live"]
        assert len(aliases.list_messages(conn, "bob", bobs.id)) == 1
    archived, = _archived(report, "email_aliases")
    assert (archived["alias"], archived["status"]) == (alias.alias, "revoked") and archived["revoked_at"]
    assert _archived(report, "alias_messages")[0]["body"] == "Code 123456"


def test_a_relay_stays_for_the_other_person_without_the_id(config):
    with db.get_db(config.db_path) as conn:
        _relay(conn, "asked", "alice", "bob", return_state="pending")
        conn.execute("UPDATE message_relays SET asker_display = 'alice'")
        _relay(conn, "answered", "bob", "alice")
    report = _remove(config)
    with db.get_db(config.db_path) as conn:
        assert relays.list_relays(conn, actor_user_id="alice") == []
        bobs = {row["id"]: row for row in relays.list_relays(conn, actor_user_id="bob")}
        assert bobs["asked"]["question"] == bobs["answered"]["question"] == "When?"
        assert bobs["answered"]["answer_text"] == "Half past four"
        assert bobs["asked"]["asker_user_id"] == bobs["answered"]["recipient_user_id"] == GONE
        asked, = _rows(conn, "SELECT * FROM message_relays WHERE id = 'asked'")
        # Nothing is returned to an account that is gone, or to the next one.
        assert (asked["origin"], asked["return_state"]) == (None, "expired")
        assert asked["asker_display"] == "a removed user"
        request, = _rows(conn, "SELECT * FROM whatsapp_skill_requests WHERE id = 'q-asked'")
        assert (request["requester_user_id"], request["text"]) == (GONE, None)
        # Bob's own request keeps its text.
        request, = _rows(conn, "SELECT * FROM whatsapp_skill_requests WHERE id = 'q-answered'")
        assert (request["requester_user_id"], request["recipient_user_id"], request["text"]) == (
            "bob", GONE, "When?")
    assert relays._return_rows(config, 10) == []
    assert {row["id"] for row in _archived(report, "message_relays")} == {"asked", "answered"}


def test_an_answer_still_on_its_way_reaches_the_asker(config):
    with db.get_db(config.db_path) as conn:
        room = db.create_web_chat_room(conn, "bob", "Bob's").token
        _relay(conn, "r", "bob", "alice", return_state="pending")
        origin = relays.private_origin(conn, config, actor_user_id="bob", surface="web",
                                       conversation_token=room)
        import json
        conn.execute("UPDATE message_relays SET origin = ?", (json.dumps(origin),))
    _remove(config)
    import asyncio
    assert asyncio.run(relays.deliver_returns(config)) == 1
    with db.get_db(config.db_path) as conn:
        body, = [r["body"] for r in _rows(conn, "SELECT body FROM messages WHERE room_token = ?", room)]
        assert conn.execute("SELECT return_state FROM message_relays").fetchone()[0] == "delivered"
    assert "Half past four" in body and GONE not in body


@pytest.mark.parametrize("asker, recipient", [("alice", "bob"), ("bob", "alice")])
def test_an_open_relay_is_closed_and_its_asker_told(config, asker, recipient):
    with db.get_db(config.db_path) as conn:
        _relay(conn, "r", asker, recipient, state="waiting", return_state="none")
    report = _remove(config)
    with db.get_db(config.db_path) as conn:
        assert conn.execute("SELECT state FROM message_relays").fetchone()[0] == "cancelled"
        told = [r["user_id"] for r in _rows(conn, "SELECT user_id FROM notifications")]
        # A late receipt for it changes nothing and notifies nobody.
        relays.reconcile_question_delivery(conn, logical_key="relay-question:r", status="failed")
        assert len(_rows(conn, "SELECT id FROM notifications")) == len(told)
    assert told == (["bob"] if asker == "bob" else [])
    assert _archived(report, "message_relays")[0]["state"] == "cancelled"


def test_a_relay_between_two_removed_people_goes(config):
    with db.get_db(config.db_path) as conn:
        _relay(conn, "r1", "alice", "bob")
        _relay(conn, "r2", "bob", "alice")
        _relay(conn, "r3", "carla", "bob")
    _remove(config, recreate=False)
    # A second run finds nothing: what stays is nobody's.
    assert removal_archive.remove_user(config, "alice").found is False
    assert removal_archive.remove_user(config, "bob").complete
    with db.get_db(config.db_path) as conn:
        assert [r["id"] for r in _rows(conn, "SELECT id FROM message_relays")] == ["r3"]
        assert [r["id"] for r in _rows(conn, "SELECT id FROM whatsapp_skill_requests")] == ["q-r3"]


def test_a_location_share_and_a_message_waiting_to_be_sent_are_stopped(config):
    with db.get_db(config.db_path) as conn:
        room = db.create_web_chat_room(conn, "bob", "Trip").token
        conn.execute(
            "INSERT INTO location_share_grants (id, owner_user_id, room_token, request_key, precision, "
            "duration_seconds, audience_json, binding_fingerprint, room_epoch, state) "
            "VALUES ('g', 'alice', ?, 'k', 'exact', 3600, '[]', 'f', 0, 'active')", (room,))
        conn.execute(
            "INSERT INTO whatsapp_skill_requests (id, requester_user_id, request_key, kind, "
            "recipient_user_id, text, content_hash, service_hash, provider, binding_fingerprint, state) "
            "VALUES ('s', 'alice', 'k', 'self_send', 'alice', 'note', 'h', 'h', 'p', 'f', 'queued')")
    report = _remove(config)
    with db.get_db(config.db_path) as conn:
        assert _rows(conn, "SELECT * FROM location_share_grants") == []
        assert _rows(conn, "SELECT * FROM whatsapp_skill_requests") == []
    assert _archived(report, "location_share_grants")[0]["state"] == "revoked"
    assert _archived(report, "whatsapp_skill_requests")[0]["state"] == "cancelled"


def test_a_card_of_somebody_elses_position_is_not_copied(config):
    with db.get_db(config.db_path) as conn:
        for owner, actor in (("alice", "bob"), ("bob", "alice")):
            _fill(conn, "location_share_cards", "owner_user_id", owner, "rm_x", len(owner))
            conn.execute("UPDATE location_share_cards SET actor_user_id = ? WHERE owner_user_id = ?",
                         (actor, owner))
    report = _remove(config)
    with db.get_db(config.db_path) as conn:
        assert [(r["owner_user_id"], r["actor_user_id"]) for r in _rows(
            conn, "SELECT * FROM location_share_cards")] == [("bob", GONE)]
    assert [r["owner_user_id"] for r in _archived(report, "location_share_cards")] == ["alice"]


def test_a_group_briefing_no_longer_excludes_the_id(config):
    with db.get_db(config.db_path) as conn:
        _fill(conn, "group_briefing_configs", "created_by", "bob", "rm_x", 1)
        conn.execute("""UPDATE group_briefing_configs SET excluded_user_ids_json = '["alice","bob"]'""")
    _remove(config)
    with db.get_db(config.db_path) as conn:
        assert conn.execute("SELECT excluded_user_ids_json FROM group_briefing_configs"
                            ).fetchone()[0] == '["bob"]'


def test_the_header_of_a_removed_users_answer_fits_where_the_first_one_did():
    kept = relays.answer_body({"recipient_user_id": GONE}, "Yes")
    assert len(kept) <= len(relays.answer_body({"recipient_user_id": "a"}, "Yes"))


def test_ledgers_and_totals_keep_working_without_the_id(config):
    now = "2026-01-02 03:04:05"
    with db.get_db(config.db_path) as conn:
        conn.execute("INSERT INTO processed_whatsapp (message_id, user_id, disposition, message_type, "
                     "received_at) VALUES ('wamid', 'alice', 'task', 'text', ?)", (now,))
        conn.execute("INSERT INTO sent_whatsapp (logical_key, meta_message_id, user_id, send_kind, status, "
                     "body_chars, body_sha256, created_at, updated_at) "
                     "VALUES ('key', 'out', 'alice', 'service', 'accepted', 1, 'h', ?, ?)", (now, now))
        for user in ("alice", "bob"):
            conn.execute("INSERT INTO task_usage (user_id, brain_kind, has_totals, output_tokens) "
                         "VALUES (?, 'native', 1, 100)", (user,))
    report = _remove(config)
    with db.get_db(config.db_path) as conn:
        assert conn.execute("SELECT user_id FROM processed_whatsapp WHERE message_id = 'wamid'"
                            ).fetchone()[0] == GONE
        assert conn.execute("SELECT user_id FROM sent_whatsapp WHERE logical_key = 'key'"
                            ).fetchone()[0] == GONE
        assert conn.execute("SELECT SUM(output_tokens) FROM task_usage").fetchone()[0] == 200
        assert db.query_usage(conn, user_id="alice") == []
    assert [r["user_id"] for r in _archived(report, "task_usage")] == ["alice"]


def test_a_removal_that_fails_partway_deletes_nothing_and_resumes(config, monkeypatch):
    with db.get_db(config.db_path) as conn:
        _relay(conn, "r", "bob", "alice")
        conn.execute("INSERT INTO briefing_state (user_id, briefing_name) VALUES ('alice', 'morning')")

    def stop(*args):
        raise RuntimeError("stopped")

    with monkeypatch.context() as m:
        m.setattr(removal_archive, "archive_tasks", stop)
        with pytest.raises(RuntimeError):
            removal_archive.remove_user(config, "alice")
    with db.get_db(config.db_path) as conn:
        assert len(relays.list_relays(conn, actor_user_id="alice")) == 1
        assert len(_rows(conn, "SELECT * FROM briefing_state WHERE user_id = 'alice'")) == 1

    report = _remove(config)
    with db.get_db(config.db_path) as conn:
        assert relays.list_relays(conn, actor_user_id="alice") == []
    assert len(_archived(report, "message_relays")) == len(_archived(report, "briefing_state")) == 1


# --- the temp directories ------------------------------------------------------


def _temp(config, *parts, text="x"):
    path = config.temp_dir.joinpath(*parts)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def test_the_temp_directories_are_deleted(config, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("x")
    _temp(config, "alice", "statement.pdf")
    (config.temp_dir / "alice" / "link").symlink_to(outside)
    _temp(config, ".control", "alice", "task_1", "prompt.txt")
    _temp(config, ".restricted", "alice", "room-task-1", "a.txt")
    bobs = [_temp(config, "bob", "b.txt"), _temp(config, ".control", "bob", "task_2", "prompt.txt")]
    report = _remove(config)
    assert len(report.deleted) == 3
    for root in ("", ".control", ".restricted"):
        assert not (config.temp_dir / root / "alice").exists(), root
    assert all(path.exists() for path in bobs) and (outside / "keep.txt").exists()


def test_a_temp_name_that_is_a_link_is_left_and_named(config):
    bobs = _temp(config, "bob", "b.txt")
    (config.temp_dir / "alice").symlink_to(config.temp_dir / "bob")
    report = removal_archive.remove_user(config, "alice")
    assert bobs.exists() and (config.temp_dir / "alice").is_symlink()
    assert report.complete is False
    assert any(str(config.temp_dir / "alice") in problem for problem in report.problems)


def test_no_temp_directory_goes_for_an_id_nothing_is_under(config):
    other = _temp(config, "attachments_12ab", "a.txt")
    assert removal_archive.remove_user(config, "attachments_12ab").found is False
    assert other.exists()


def test_a_running_tasks_temp_directory_waits_for_the_rerun(config):
    path = _temp(config, "alice", "a.txt")
    with db.get_db(config.db_path) as conn:
        task = db.create_task(conn, prompt="p", user_id="alice", source_type="cli")
        conn.execute("UPDATE tasks SET status = 'running' WHERE id = ?", (task,))
    assert removal_archive.remove_user(config, "alice").complete is False
    assert path.exists()
    with db.get_db(config.db_path) as conn:
        conn.execute("UPDATE tasks SET status = 'cancelled' WHERE id = ?", (task,))
    _remove(config)
    assert not path.exists()


# --- the transcripts a traffic finding kept --------------------------------------


def _evidence(config, user):
    path = evidence.root(config) / user / "task-1-1-1.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{}\n")
    with db.get_db(config.db_path) as conn:
        conn.execute(
            "INSERT INTO traffic_evidence (task_id, user_id, attempt, format, source, file, bytes, "
            "created_at) VALUES (1, ?, 1, 'native', ?, ?, 3, 't')", (user, user, path.name))
    return path


def test_kept_transcripts_are_deleted_and_not_archived(config):
    alices, bobs = _evidence(config, "alice"), _evidence(config, "bob")
    report = _remove(config)
    assert not alices.parent.exists() and bobs.exists()
    assert any("transcripts" in line for line in report.deleted)
    assert not [path for path in report.archive.rglob("*") if path.name == alices.name]
    with db.get_db(config.db_path) as conn:
        assert [row["user_id"] for row in _rows(conn, "SELECT user_id FROM traffic_evidence")] == ["bob"]


def test_kept_transcripts_that_cannot_be_deleted_are_named(config, monkeypatch):
    path = _evidence(config, "alice")

    def refuse(_config, _user_id):
        raise PermissionError(13, "no")

    with monkeypatch.context() as patched:
        patched.setattr(evidence, "delete_user", refuse)
        report = removal_archive.remove_user(config, "alice")
    assert report.complete is False and any("transcripts" in line for line in report.problems)
    _remove(config)
    assert not path.exists()
