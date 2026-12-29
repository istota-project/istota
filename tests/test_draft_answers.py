"""The held mail offer (#1316, stage 4).

`open_offer` says whether the newest held mail notice in a private room is a
single offer a reply may still answer. The classifier that reads the reply,
its audit row and the ambiguity listing are `rooms.offers`, tested in
tests/test_reply_offers.py since #1333 put parked questions on them too.
"""

from __future__ import annotations

import logging
import sqlite3
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from istota import db
from istota.config import load_config
from istota.mail import draft_answers, drafts
from istota.mail.draft_answers import Offer
from istota.rooms import private_replies
from istota.webui import secret_links

from .support import i18n_polish
from .support.rooms import plain_talk_room
from .test_draft_link_notes import _roomless, _route_alerts
from .test_draft_notices import _hold, _talk_config, _task, wa_config as _wa_config_fixture
from .test_private_replies import _phone_room

wa_config = _wa_config_fixture
BASE = "https://istota.example.test"
#: The Talk id a delivered notice is stamped with; replies in the Talk tests come after it.
NOTICE_TALK_ID = 900


def _delivered(config, delivery, *, talk_id=NOTICE_TALK_ID, status="sent"):
    """Record a note's push as `send_private` records one that reached the member:
    the Talk id stamped on the row, or the WhatsApp ledger row under its key."""
    with db.get_db(config.db_path) as conn:
        if delivery.dest.talk_ref:
            db.set_message_external_id(conn, delivery.message_id, "talk", str(talk_id))
            return
        conn.execute(
            "INSERT INTO sent_whatsapp (logical_key, user_id, send_kind, status, body_chars, "
            "body_sha256, created_at, updated_at) VALUES (?, ?, 'service', ?, 1, 'h', "
            "datetime('now'), datetime('now'))",
            (private_replies.ledger_key(delivery.message_id, delivery.delivery_reference),
             delivery.user_id, status),
        )


def _notice(config, task_id, *, deliver=True):
    """The task's hold notice, written and pushed as `scheduler._write_draft_notices` does."""
    with db.get_db(config.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        task = db.get_task(conn, task_id)
        written = draft_answers.record_notice(conn, config, task, base_url=BASE)
    assert written is not None
    if deliver:
        _delivered(config, written[0])
    return written[0].message_id


def _nag_note(config, draft_id):
    with db.get_db(config.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        note = draft_answers.record_link_note(
            conn, config, drafts.get(conn, draft_id), origin="nag", base_url=BASE)
    assert note is not None and note.delivery is not None
    _delivered(config, note.delivery)
    return note.delivery


def _held(config, room, *, subject="Re: Invite", to="stranger@example.invalid",
          source_type="whatsapp"):
    task_id = _task(config, room, source_type=source_type)
    with db.get_db(config.db_path) as conn:
        draft_id = _hold(conn, task_id, room, subject=subject, to=to)
    return task_id, draft_id


def _offer(config, room, user="alice"):
    with db.get_db(config.db_path) as conn:
        return draft_answers.open_offer(conn, user_id=user, room_token=room)


def _say(config, room, role="user", body="something else"):
    with db.get_db(config.db_path) as conn:
        return db.add_message(conn, room, role=role, body=body, origin_surface="whatsapp",
                              author_user_id="alice" if role == "user" else None)


@pytest.fixture
def wa_room(wa_config):
    with db.get_db(wa_config.db_path) as conn:
        return _phone_room(conn)


# ---------------------------------------------------------------------------
# The offer
# ---------------------------------------------------------------------------


class TestOpenOffer:
    def test_a_single_notice_is_an_open_offer(self, wa_config, wa_room):
        _say(wa_config, wa_room, body="write to the stranger")
        task_id, draft_id = _held(wa_config, wa_room)
        notice_id = _notice(wa_config, task_id)

        offer = _offer(wa_config, wa_room)

        assert isinstance(offer, Offer)
        assert (offer.draft_id, offer.notice_message_id) == (draft_id, notice_id)
        left = offer.expires_at - datetime.now(timezone.utc)
        assert timedelta(hours=23) < left <= timedelta(days=1)

    def test_a_private_talk_room_has_an_offer_too(self, db_path, tmp_path):
        config = _talk_config(db_path, tmp_path)
        with db.get_db(db_path) as conn:
            shape = plain_talk_room(conn, "alice")
        task_id, draft_id = _held(config, shape.canonical, source_type="talk")
        _notice(config, task_id)

        assert _offer(config, shape.canonical).draft_id == draft_id
        assert _offer(config, shape.talk_ref).draft_id == draft_id, "a Talk ref names the room"

    def test_a_user_row_after_the_notice_closes_it(self, wa_config, wa_room):
        task_id, _ = _held(wa_config, wa_room)
        _notice(wa_config, task_id)
        assert _offer(wa_config, wa_room) is not None

        _say(wa_config, wa_room, body="can you change the subject first?")

        assert _offer(wa_config, wa_room) is None

    @pytest.mark.parametrize("role, body", [
        ("assistant", "Here is your weather for today."),
        ("system", "Heads up: the backup finished."),
    ])
    def test_any_row_after_the_notice_closes_it(self, wa_config, wa_room, role, body):
        # A later answer, cron result, mirrored notification or command reply
        # is the newest thing the bot said, so a "yes" answers it, not the mail.
        task_id, _ = _held(wa_config, wa_room)
        _notice(wa_config, task_id)

        _say(wa_config, wa_room, role=role, body=body)

        assert _offer(wa_config, wa_room) is None

    def test_a_notice_whose_push_failed_is_no_offer(self, wa_config, wa_room):
        task_id, _ = _held(wa_config, wa_room)
        _notice(wa_config, task_id, deliver=False)

        assert _offer(wa_config, wa_room) is None

    @pytest.mark.parametrize("status", ["failed", "unknown", "opted_out"])
    def test_a_whatsapp_send_the_provider_did_not_take_is_no_offer(
            self, wa_config, wa_room, status):
        task_id, _ = _held(wa_config, wa_room)
        with db.get_db(wa_config.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            delivery, _body, *_rest = draft_answers.record_notice(
                conn, wa_config, db.get_task(conn, task_id), base_url=BASE)
        _delivered(wa_config, delivery, status=status)

        assert _offer(wa_config, wa_room) is None

    def test_an_unposted_talk_notice_is_no_offer(self, db_path, tmp_path):
        config = _talk_config(db_path, tmp_path)
        with db.get_db(db_path) as conn:
            shape = plain_talk_room(conn, "alice")
        task_id, _ = _held(config, shape.canonical, source_type="talk")
        _notice(config, task_id, deliver=False)

        assert _offer(config, shape.canonical) is None

    def test_a_talk_reply_older_than_the_notices_post_answers_nothing(self, db_path, tmp_path):
        config = _talk_config(db_path, tmp_path)
        with db.get_db(db_path) as conn:
            shape = plain_talk_room(conn, "alice")
        task_id, draft_id = _held(config, shape.canonical, source_type="talk")
        _notice(config, task_id)

        with db.get_db(db_path) as conn:
            typed_before = draft_answers.open_offer(
                conn, user_id="alice", room_token=shape.canonical,
                reply_talk_id=NOTICE_TALK_ID - 1)
            typed_after = draft_answers.open_offer(
                conn, user_id="alice", room_token=shape.canonical,
                reply_talk_id=NOTICE_TALK_ID + 1)

        assert typed_before is None
        assert typed_after is not None and typed_after.draft_id == draft_id

    def test_a_talk_post_after_the_notice_closes_it(self, db_path, tmp_path):
        # A `!command` is consumed before `record_inbound` and never becomes a
        # room row; the poll's Talk cache is what saw it.
        config = _talk_config(db_path, tmp_path)
        with db.get_db(db_path) as conn:
            shape = plain_talk_room(conn, "alice")
        task_id, _ = _held(config, shape.canonical, source_type="talk")
        _notice(config, task_id)
        with db.get_db(db_path) as conn:
            db.upsert_talk_messages(conn, shape.talk_ref, [
                {"id": NOTICE_TALK_ID, "actorId": "istota", "actorType": "users",
                 "message": "Held for your approval", "messageType": "comment"},
                {"id": NOTICE_TALK_ID + 3, "actorId": "alice", "actorType": "users",
                 "message": "reacted", "messageType": "system"},
            ])
        assert _offer(config, shape.canonical) is not None, "the notice's echo and a system event"

        with db.get_db(db_path) as conn:
            db.upsert_talk_messages(conn, shape.talk_ref, [
                {"id": NOTICE_TALK_ID + 5, "actorId": "alice", "actorType": "users",
                 "message": "!drafts", "messageType": "comment"},
            ])
            closed = draft_answers.open_offer(
                conn, user_id="alice", room_token=shape.canonical,
                reply_talk_id=NOTICE_TALK_ID + 9)

        assert closed is None

    def test_a_spent_link_closes_it(self, wa_config, wa_room):
        task_id, _ = _held(wa_config, wa_room)
        _notice(wa_config, task_id)
        with db.get_db(wa_config.db_path) as conn:
            (link_id,) = [r[0] for r in conn.execute("SELECT id FROM secret_links")]
            assert secret_links.spend(conn, link_id, "sent")

        assert _offer(wa_config, wa_room) is None

    def test_an_expired_link_closes_it(self, wa_config, wa_room):
        task_id, _ = _held(wa_config, wa_room)
        _notice(wa_config, task_id)
        with db.get_db(wa_config.db_path) as conn:
            conn.execute("UPDATE secret_links SET expires_at = '2000-01-01 00:00:00.000000'")

        assert _offer(wa_config, wa_room) is None

    def test_a_resolved_draft_closes_it(self, wa_config, wa_room):
        task_id, draft_id = _held(wa_config, wa_room)
        _notice(wa_config, task_id)
        with db.get_db(wa_config.db_path) as conn:
            drafts.discard(conn, draft_id, by="web")

        assert _offer(wa_config, wa_room) is None

    def test_a_multi_notice_is_not_an_offer(self, wa_config, wa_room):
        task_id, _ = _held(wa_config, wa_room)
        with db.get_db(wa_config.db_path) as conn:
            _hold(conn, task_id, wa_room, subject="Second")
        notice_id = _notice(wa_config, task_id)
        with db.get_db(wa_config.db_path) as conn:
            reference = conn.execute("SELECT delivery_reference FROM messages WHERE id = ?",
                                     (notice_id,)).fetchone()[0]
        assert reference == f"private-draft_review:{task_id}:multi"

        assert _offer(wa_config, wa_room) is None

    def test_a_link_only_note_is_not_an_offer(self, wa_config, wa_room):
        _route_alerts(wa_config, "whatsapp")
        task_id, draft_id = _roomless(wa_config)
        delivery = _nag_note(wa_config, draft_id)
        assert delivery.delivery_reference == f"private-draft_review:{task_id}-nag-{draft_id}:link"
        assert delivery.dest.room_token == wa_room

        assert _offer(wa_config, wa_room) is None

    def test_a_nags_new_offer_is_answerable(self, wa_config, wa_room):
        task_id, draft_id = _held(wa_config, wa_room)
        _notice(wa_config, task_id)
        _say(wa_config, wa_room, body="later")
        assert _offer(wa_config, wa_room) is None

        delivery = _nag_note(wa_config, draft_id)

        assert delivery.delivery_reference == f"private-draft_review:{task_id}-nag:{draft_id}"
        offer = _offer(wa_config, wa_room)
        assert (offer.draft_id, offer.notice_message_id) == (draft_id, delivery.message_id)

    def test_a_newer_notice_supersedes_an_older_one(self, wa_config, wa_room):
        first_task, first_draft = _held(wa_config, wa_room)
        _notice(wa_config, first_task)
        second_task, second_draft = _held(wa_config, wa_room, subject="Another")
        _notice(wa_config, second_task)

        assert _offer(wa_config, wa_room).draft_id == second_draft
        with db.get_db(wa_config.db_path) as conn:
            drafts.discard(conn, second_draft, by="web")
        assert _offer(wa_config, wa_room) is None, "the older offer does not come back"
        with db.get_db(wa_config.db_path) as conn:
            assert drafts.get(conn, first_draft).status == "pending"

    def test_a_newer_multi_notice_closes_an_older_single_one(self, wa_config, wa_room):
        first_task, _ = _held(wa_config, wa_room)
        _notice(wa_config, first_task)
        second_task, _ = _held(wa_config, wa_room, subject="One")
        with db.get_db(wa_config.db_path) as conn:
            _hold(conn, second_task, wa_room, subject="Two")
        _notice(wa_config, second_task)

        assert _offer(wa_config, wa_room) is None

    def test_another_users_offer_is_not_theirs(self, wa_config, wa_room):
        task_id, _ = _held(wa_config, wa_room)
        _notice(wa_config, task_id)

        assert _offer(wa_config, wa_room, user="bob") is None

    def test_no_notice_no_offer(self, wa_config, wa_room):
        _say(wa_config, wa_room)
        assert _offer(wa_config, wa_room) is None
        assert _offer(wa_config, "no-such-room") is None

    def test_a_database_error_is_no_offer(self, wa_config, wa_room, caplog):
        conn = sqlite3.connect(wa_config.db_path)
        conn.close()
        with caplog.at_level(logging.WARNING, logger="istota.mail.draft_answers"):
            assert draft_answers.open_offer(conn, user_id="alice", room_token=wa_room) is None
        assert "Held mail offer lookup failed (ProgrammingError)" in caplog.text

    def test_an_unreadable_draft_is_no_offer(self, wa_config, wa_room, caplog):
        task_id, draft_id = _held(wa_config, wa_room)
        _notice(wa_config, task_id)
        with db.get_db(wa_config.db_path) as conn:
            conn.execute("UPDATE outbound_drafts SET to_addrs = 'not json' WHERE id = ?",
                         (draft_id,))

        with caplog.at_level(logging.WARNING, logger="istota.mail.draft_answers"):
            assert _offer(wa_config, wa_room) is None
        assert "Held mail offer lookup failed (DraftCorrupt)" in caplog.text

    def test_the_notice_lookup_reads_the_room_index(self, wa_config, wa_room):
        with db.get_db(wa_config.db_path) as conn:
            plan = " ".join(r["detail"] for r in conn.execute(
                "EXPLAIN QUERY PLAN " + draft_answers._NEWEST_ROW_SQL, (wa_room,)))
        assert "idx_messages_room" in plan and "SCAN messages" not in plan

    @pytest.mark.parametrize("reference, expected", [
        ("private-draft_review:12:41", 41),
        ("private-draft_review:12-nag:41", 41),
        ("private-draft_review:12:multi", None),
        ("private-draft_review:12-nag-41:link", None),
        ("private-draft_review:12-alert-41:link", None),
        ("private-draft_review:41", None),
        ("private-draft_review::41", None),
        ("private-draft_review:12:0", None),
        ("private-draft_review:12:٤١", None),
        ("private-secret_link:12:41", None),
        (None, None),
    ])
    def test_the_last_field_decides_the_kind(self, reference, expected):
        assert draft_answers.offer_draft_id(reference) == expected


# ---------------------------------------------------------------------------
# The discard ack (the classifier, its audit row and the listing are in
# tests/test_reply_offers.py)
# ---------------------------------------------------------------------------


def _draft(**fields):
    base = dict(id=41, to_addrs=["bob@example.com"], cc_addrs=["carol@example.com"],
                bcc_addrs=["x@example.com"], subject="Dinner", from_line=None, from_addr=None)
    return SimpleNamespace(**{**base, **fields})


class TestListings:
    def test_the_discard_ack(self):
        assert draft_answers.discard_ack(_draft()) == (
            "Discarded #41. Nothing was sent to bob@example.com, carol@example.com (+1 bcc).")


# ---------------------------------------------------------------------------
# The draft text in the user's language (i18n-catalog spec, Stage 4)
# ---------------------------------------------------------------------------


@pytest.fixture
def polish(db_path):
    """A database holding Polish rows for every `draft.*` template."""
    with db.get_db(db_path) as conn:
        i18n_polish.seed(conn)
    return db_path


def _in_polish(db_path, render):
    with db.get_db(db_path) as conn:
        return render(conn)


class TestTheBodiesInPolish:
    def test_the_single_notice_keeps_the_code_filled_values(self, polish):
        # A subject holding a placeholder's name is inserted as written, never filled.
        draft = _draft(subject="Dinner {link}")
        body = _in_polish(polish, lambda conn: draft_answers.single_notice_body(
            draft, f"{BASE}/istota/secret?token=abc", "10:59", conn=conn, language="pl"))
        assert body == (
            'Czeka na Twoją zgodę: e-mail do bob@example.com, carol@example.com (+1 UDW), '
            '"Dinner {link}". Odpowiedz tutaj, aby go wysłać lub odrzucić, albo najpierw go '
            f"przejrzyj: {BASE}/istota/secret?token=abc (działa raz, do 10:59).")

    def test_the_link_note(self, polish):
        body = _in_polish(polish, lambda conn: draft_answers.link_only_body(
            _draft(cc_addrs=[], bcc_addrs=[]), "https://r.example/x", "08:00",
            conn=conn, language="pl"))
        assert body == ('Czeka na Twoją zgodę: e-mail do bob@example.com, "Dinner". '
                        "Przejrzyj go, aby wysłać lub odrzucić: https://r.example/x "
                        "(działa raz, do 08:00).")

    def test_the_multi_notice(self, polish):
        linked = [(_draft(id=41), "https://r.example/41"),
                  (_draft(id=42, subject="", to_addrs=[], cc_addrs=[], bcc_addrs=[]),
                   "https://r.example/42")]
        body = _in_polish(polish, lambda conn: draft_answers.multi_notice_body(
            linked, "09:15", conn=conn, language="pl"))
        assert body.split("\n") == [
            "E-maile czekające na Twoją zgodę: 2. Przejrzyj każdy, aby go wysłać lub odrzucić:",
            '#41 do bob@example.com, carol@example.com (+1 UDW), "Dinner": https://r.example/41',
            '#42 do (brak odbiorców), "(bez tematu)": https://r.example/42',
            "Linki działają raz, do 09:15.",
        ]

    def test_the_discard_and_not_waiting_acks(self, polish):
        assert _in_polish(polish, lambda conn: draft_answers.discard_ack(
            _draft(), conn=conn, language="pl")) == (
            "Odrzucono #41. Nic nie zostało wysłane do bob@example.com, carol@example.com (+1 UDW).")
        assert _in_polish(polish, lambda conn: draft_answers.not_waiting_ack(
            _draft(), conn=conn, language="pl")) == "Szkic #41 już nie czeka."

    def test_english_reads_no_database(self):
        assert draft_answers.not_waiting_ack(_draft()) == "Draft #41 isn't waiting any more."
        assert draft_answers.multi_notice_body([(_draft(), "L")], "09:15").split("\n") == [
            "Emails held for your approval: 1. Review each one to send or discard it:",
            '#41 to bob@example.com, carol@example.com (+1 bcc), "Dinner": L',
            "Links work once, until 09:15.",
        ]

    def test_drafts_listings_keep_english_recipients(self, polish):
        from istota.commands import _visible_recipients

        assert _visible_recipients(_draft()) == "bob@example.com, carol@example.com (+1 bcc)"
        assert _visible_recipients(_draft(to_addrs=[], cc_addrs=[], bcc_addrs=[])) == (
            "(no recipients)")


_OUTCOMES = {
    "sent": (lambda *a, **k: "<m@x.invalid>",
             "Sent #41 to bob@example.com (`<m@x.invalid>`).",
             "Wysłano #41 do bob@example.com (`<m@x.invalid>`)."),
    "unrecorded": (drafts.DraftSentButUnrecorded("<m@x.invalid>", OSError("disk full")),
                   "#41 **was sent** to bob@example.com (`<m@x.invalid>`), but recording it "
                   "failed: disk full. Do not resend it. A reply on this thread may not route "
                   "back to this conversation.",
                   "#41 **został wysłany** do bob@example.com (`<m@x.invalid>`), ale nie udało "
                   "się tego zapisać: disk full. Nie wysyłaj go ponownie. Odpowiedź w tym "
                   "wątku może nie wrócić do tej rozmowy."),
    "refused": (drafts.DraftError("draft 41 is not pending"),
                "Couldn't send #41: draft 41 is not pending",
                "Nie udało się wysłać #41: draft 41 is not pending"),
    "failed": (OSError("connection refused"),
               "Sending #41 failed: connection refused. The draft is still waiting — "
               "try `!drafts send 41` again.",
               "Wysyłanie #41 nie powiodło się: connection refused. Szkic nadal czeka — "
               "spróbuj ponownie `!drafts send 41`."),
}


class TestTheReleaseReport:
    @pytest.mark.parametrize("outcome", list(_OUTCOMES))
    @pytest.mark.parametrize("language", ["en", "pl"])
    def test_each_outcome(self, polish, monkeypatch, outcome, language):
        from istota.commands import release_draft_reply
        from istota.config import Config

        release, english, polish_text = _OUTCOMES[outcome]
        if isinstance(release, BaseException):
            def release(*args, _exc=release, **kwargs):
                raise _exc
        monkeypatch.setattr(drafts, "release", release)

        report = release_draft_reply(Config(db_path=polish), 41, "bob@example.com",
                                     by="talk", language=language)

        assert report == (english if language == "en" else polish_text)

    def test_an_unopenable_database_reports_in_english(self, tmp_path, monkeypatch):
        from istota.commands import release_draft_reply
        from istota.config import Config

        monkeypatch.setattr(drafts, "release", lambda *a, **k: "<m@x.invalid>")
        config = Config(db_path=tmp_path / "missing" / "istota.db")

        assert release_draft_reply(config, 41, "bob@example.com", by="talk", language="pl") == (
            "Sent #41 to bob@example.com (`<m@x.invalid>`).")


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------


class TestConfig:
    def test_defaults(self):
        from istota.config import Config

        email = Config().email
        assert (email.draft_reply_answers, email.draft_reply_model,
                email.draft_reply_timeout_seconds,
                email.draft_reply_decision_retention_days) == (True, "classifier", 8.0, 30)

    def test_the_keys_load_and_the_timeout_is_floored(self, tmp_path):
        path = tmp_path / "config.toml"
        path.write_text(
            "[email]\ndraft_reply_answers = false\ndraft_reply_model = \"haiku\"\n"
            "draft_reply_timeout_seconds = 0.2\ndraft_reply_decision_retention_days = 0\n")
        email = load_config(path).email
        assert (email.draft_reply_answers, email.draft_reply_model,
                email.draft_reply_timeout_seconds,
                email.draft_reply_decision_retention_days) == (False, "haiku", 1.0, 0)
