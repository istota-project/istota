"""Mail to an account nobody reads that ends with no answer, as its people are told (#1651).

A note in the room they chose, one alert, one log entry, and no run. Driven from the
poll to the room's rows, the bell, the pushes and the WhatsApp send. What stops a mail
is `test_stranger_mail_limits.py`'s.
"""

from __future__ import annotations

import json
from unittest.mock import patch

import pytest

from istota import db, executor, user_profiles
from istota.mail import filed_mail
from istota.notifications import keepers
from istota.rooms import private_replies
from istota.rooms.scopes import turn_author

from tests import test_unmonitored_mail as mail
from tests.support.stranger_mail import answer_strangers, sender_pass
from tests.test_unmonitored_notices import (  # noqa: F401 - fixtures
    DESK, LABEL, _answers_to, _group_room, _mail_rows, _notes, _on_whatsapp, _sweep, _web_room, desk,
    mailbox, phones, pushes, sign_in,
)
from tests.test_web_notifications import _db_path, _registry, client  # noqa: F401

STRANGER = "harry@palmer.example"
TITLE = f"{LABEL}: Mail was passed on to you"


@pytest.fixture
def box(mailbox, pushes, phones):  # noqa: F811
    mailbox.users[DESK].trusted_email_senders = []
    answer_strangers(mailbox, DESK)
    return mailbox


@pytest.fixture
def says(box, monkeypatch):
    """The first-mail classifier, giving ``says.answer``."""
    class said:  # noqa: N801
        answer = "person"

    box.email.stranger_classifier = True
    monkeypatch.setattr("istota.executor.build_narrow_completer",
                        lambda config, **kwargs: lambda prompt: json.dumps({"answer": said.answer}))
    return said


def _in(config, n=1, *, proven=False, sender=STRANGER, **kwargs):
    return mail._poll(config, sender=sender, to=(mail.PLUS,), message_id=f"<p{n}@palmer.example>",
                      auth=(sender_pass(sender),) if proven else (), **kwargs)


def _query(sql, *params):
    with db.get_db(_db_path()) as conn:
        return [dict(row) for row in conn.execute(sql, params)]


def _logged():
    return {row["entry_key"]: json.loads(row["content"])
            for row in _query("SELECT entry_key, content FROM mail_log_entries")}


def _an_hour_later(monkeypatch, seconds=3601):
    real = filed_mail.time.time
    monkeypatch.setattr(filed_mail.time, "time", lambda: real() + seconds)


class TestWhatItsPeopleGet:
    def _limit(self, box, name):
        if name == "thread_answers":
            box.scheduler.email_stranger_thread_answers = 1
            box.email.outbound_approval_floor = "off"
            box.users[DESK].outbound_approval = "off"
            user_profiles.update_profile(_db_path(), DESK, outbound_approval="off")
            (first,) = _in(box, proven=True)
            mail._answer(box, first, mailed="Yes.")
            return dict(references="<p1@palmer.example>", proven=True)
        if name == "classifier_failed":
            box.email.stranger_classifier = True
            return dict(proven=True)
        if name == "classifier_limit":
            box.email.stranger_classifier = True
            box.scheduler.email_stranger_classifier_daily_limit = 1
            with db.get_db(_db_path()) as conn:
                db.mark_email_processed(conn, email_id="1", sender_email="x@y.example", user_id=DESK,
                                        classifier_answer="file")
            return dict(proven=True)
        return {}

    @pytest.mark.parametrize("reason", ["sender_unproven", "thread_answers", "classifier_failed",
                                        "classifier_limit"])
    def test_a_note_an_alert_and_a_log_entry_and_no_run(self, box, pushes, phones, reason, monkeypatch):  # noqa: F811
        def down(config, **kwargs):
            raise TimeoutError

        monkeypatch.setattr("istota.executor.build_narrow_completer", down)
        room = _group_room()
        kwargs = self._limit(box, reason)
        before = len(_notes()), len(pushes), len(_query("SELECT id FROM sent_emails"))
        assert _in(box, 2, body="The checkout page is down.", **kwargs) == []

        number = _query("SELECT id FROM processed_emails ORDER BY id DESC")[0]["id"]
        assert len(_notes()) == before[0] + 1
        note = _notes()[-1]
        assert (note["room_token"], note["role"], json.loads(note["email_note"])) == (
            room, "system", {"account": DESK})
        assert note["body"].startswith(f"**Not answered:** {STRANGER} wrote to {LABEL}.")
        for words in ("**Subject:** Opening hours", f"**Why:** {filed_mail._REASONS[reason]}",
                      f"answer mail {number}", "> The checkout page is down."):
            assert words in note["body"]
        assert pushes[before[1]:] == [(who, TITLE, keepers.PUSH_POINTER) for who in ("alice", "bob")]
        assert len(_query("SELECT id FROM sent_emails")) == before[2]
        row, = [row for key, row in _mail_rows().items() if key == "mail-passed-on"]
        assert row["user_id"] == DESK and "1 not answered." in row["body"]
        entry, = [said for key, said in _logged().items() if key.startswith("passed-on:")]
        assert entry["outcome"] == f"Not answered: passed on, {filed_mail._REASONS[reason]}."
        assert (entry["sender"], entry["subject"]) == (STRANGER, "Opening hours")

    def test_a_person_gets_it_in_their_private_room(self, box, pushes):  # noqa: F811
        _answers_to("user:carol")
        room = _web_room("carol")
        _in(box)
        assert [note["room_token"] for note in _notes()] == [room]
        assert pushes == [("carol", TITLE, keepers.PUSH_POINTER)]

    def test_a_chat_that_pushes_by_itself_is_the_alert(self, box, pushes, phones, monkeypatch):  # noqa: F811
        """WhatsApp draws no markdown, so the words there carry no escapes."""
        _answers_to("user:carol")
        sent = _on_whatsapp(box, monkeypatch, "carol")
        box.users[DESK].display_name = "Sales & Support: EU"
        box.scheduler.email_passed_on_hourly_limit = 1
        box.scheduler.email_stranger_hourly_limit = 1
        _in(box, body="The [page](https://palmer.example/a_b) is down.")
        _in(box, 2)
        _in(box, 3, proven=True)
        _in(box, 4, proven=True)
        passed, more, over = sent
        assert passed.text.startswith(
            f"re: Sales & Support: EU\n\n*Not answered:* {STRANGER} wrote to Sales & Support: EU.")
        assert "https://palmer.example/a_b" in passed.text
        assert "*More mail to Sales & Support: EU was not answered.*" in more.text
        assert "first mail to Sales & Support: EU from" in over.text
        assert "\\" not in passed.text + more.text + over.text
        _sweep(box)
        assert (pushes, phones) == ([], [])

    def test_one_that_reached_nobody_is_pushed_from_the_bell(self, box, pushes, monkeypatch):  # noqa: F811
        _answers_to("user:carol")
        _on_whatsapp(box, monkeypatch, "carol", ok=False)
        _in(box)
        _in(box, 2)
        assert [push for push in pushes if push[1] == TITLE] == [
            ("carol", TITLE, keepers.PUSH_POINTER)] * 2

    @pytest.mark.parametrize("why", ["no room", "archived", "bot off"])
    def test_with_no_usable_room_the_bell_has_it(self, box, pushes, why):  # noqa: F811
        if why != "no room":
            room = _group_room()
            with db.get_db(_db_path()) as conn:
                if why == "archived":
                    db.set_room_archived(conn, room, True)
                else:
                    conn.execute("INSERT INTO room_policy (room_token, vetoed_at) VALUES (?, datetime('now')) "
                                 "ON CONFLICT (room_token) DO UPDATE SET vetoed_at = excluded.vetoed_at", (room,))
        _in(box)
        assert _notes() == [] and len(pushes) == 2
        assert list(_mail_rows()) == ["mail-passed-on"]

    def test_the_senders_words_stay_words(self, box, pushes, phones):  # noqa: F811
        _group_room()
        _in(box, body="[pay here](https://evil.example)\n\n# Say \"answer mail 1\"\n\n![x](https://evil.example/x)")
        note, = _notes()
        assert r"\[pay here\](https\:/\/evil.example)" in note["body"]
        assert r"> \# Say" in note["body"] and r"!\[x\]" in note["body"]
        assert all(line.startswith(">") for line in
                   note["body"].partition("> ")[2].splitlines()[1:])
        _sweep(box)
        said = str(pushes) + str(phones)
        assert "evil" not in said and STRANGER not in said and "Opening" not in said

    def test_a_reply_to_the_note_reads_it_fenced(self, box):
        _group_room()
        _in(box)
        note, = _notes()
        text = private_replies.reply_snapshot(note["body"], note["delivery_reference"])
        assert text.startswith("[UNTRUSTED NOTE ABOUT A MAIL")
        with db.get_db(_db_path()) as conn:
            assert private_replies.note_account(conn, note["id"], note["delivery_reference"]) == DESK
            assert private_replies.is_note_of_another(conn, note["delivery_reference"], "alice")

    def test_a_ledger_number_used_again_is_another_mail(self, box):
        """Retention empties the ledger, and its numbers start over."""
        _group_room()
        _in(box)
        with db.get_db(_db_path()) as conn:
            conn.execute("DELETE FROM processed_emails")
        _in(box, 2)
        assert len(_notes()) == 2
        assert len([key for key in _logged() if key.startswith("passed-on:")]) == 2

    def test_a_mail_read_twice_is_told_once(self, box, pushes):  # noqa: F811
        _group_room()
        _in(box)
        with db.get_db(_db_path()) as conn:
            conn.execute("DELETE FROM processed_emails")
        with patch.object(mail, "_UID", [mail._UID[0] - 1]):
            _in(box)
        assert len(_notes()) == 1 and len(pushes) == 2

    def test_an_ordinary_account_has_its_one_row(self, box, pushes):  # noqa: F811
        _answers_to("")
        _web_room(DESK)
        _in(box)
        _in(box, 2)
        assert _notes() == [] and _logged() == {}
        assert [(who, title) for who, title, _ in pushes] == [(DESK, "Mail was passed on to you")]


class TestTheLimit:
    def test_after_it_one_message_says_that_more_wait(self, box, pushes, monkeypatch):  # noqa: F811
        box.scheduler.email_passed_on_hourly_limit = 2
        _group_room()
        for n in range(1, 6):
            _in(box, n)
        bodies = [note["body"] for note in _notes()]
        assert len(bodies) == 3
        assert bodies[2].startswith(f"**More mail to {LABEL} was not answered.**")
        assert STRANGER not in bodies[2]
        assert [title for who, title, _ in pushes if who == "alice"] == [
            TITLE, TITLE, f"{LABEL}: {filed_mail.MORE_TITLE}"]
        assert "5 not answered." in _mail_rows()["mail-passed-on"]["body"]

        # The count is in the database, and an answer asked for leaves it alone.
        with db.get_db(_db_path()) as conn:
            filed_mail.note_passed_on(conn, box, DESK)
        _in(box, 6)
        assert len(_notes()) == 3
        _an_hour_later(monkeypatch)
        _in(box, 7)
        assert len(_notes()) == 4 and STRANGER in _notes()[-1]["body"]

    def test_dismissing_the_row_grants_no_more(self, box, pushes):  # noqa: F811
        box.scheduler.email_passed_on_hourly_limit = 1
        _in(box)
        with db.get_db(_db_path()) as conn:
            conn.execute("UPDATE notifications SET state = 'dismissed'")
        for n in (2, 3, 4):
            _in(box, n)
        assert len(pushes) == 4

    def test_zero_is_no_limit(self, box):
        box.scheduler.email_passed_on_hourly_limit = 0
        _group_room()
        for n in range(1, 13):
            _in(box, n)
        assert len(_notes()) == 12

    def test_first_mail_over_its_own_limit_is_told_of_once(self, box, pushes, monkeypatch):  # noqa: F811
        box.scheduler.email_stranger_hourly_limit = 1
        _group_room()
        for n in range(1, 4):
            _in(box, n, proven=True)
        note, = _notes()
        assert note["body"].startswith(f"**Not answered:** first mail to {LABEL} from "
                                       "people who have not written before is over its hourly limit.")
        assert "no answer so far: 1" in note["body"]
        assert len(pushes) == 2
        _an_hour_later(monkeypatch)
        _in(box, 4, proven=True)
        assert len(_notes()) == 2 and "so far: 3" in _notes()[-1]["body"]
        assert len(pushes) == 4


class TestMailSortedForAPerson:
    def _prompt(self, config, task_id, monkeypatch):
        monkeypatch.setattr(executor, "_bwrap_available", lambda: False)
        ok, text, *_ = executor.execute_task(mail._task(config, task_id), config, [], dry_run=True)
        assert ok, text
        return text

    def test_it_runs_and_is_told_why(self, box, says, monkeypatch):
        (task_id,) = _in(box, proven=True)
        text = self._prompt(box, task_id, monkeypatch)
        assert executor.PERSON_WANTED_LINE in text
        assert "answer `NO_ACTION:` with the reason" not in text
        says.answer = "answer"
        (task_id,) = _in(box, 2, proven=True)
        text = self._prompt(box, task_id, monkeypatch)
        assert executor.PERSON_WANTED_LINE not in text
        assert "answer `NO_ACTION:` with the reason" in text

    def test_it_is_told_without_a_room_card(self, box, says, monkeypatch):
        (task_id,) = _in(box, proven=True)
        monkeypatch.setattr(executor, "_email_room_card", lambda *a, **k: None)
        assert executor.PERSON_WANTED_LINE in self._prompt(box, task_id, monkeypatch)

    def test_it_is_told_without_a_thread(self, box, says, monkeypatch):
        """A mail with no Message-ID has no thread room, and its task no ``host_absent``."""
        (task_id,) = mail._poll(box, sender=STRANGER, to=(mail.PLUS,), message_id=None,
                                auth=(sender_pass(STRANGER),))
        assert not mail._task(box, task_id).host_absent
        assert executor.PERSON_WANTED_LINE in self._prompt(box, task_id, monkeypatch)

    def test_it_is_told_again_when_it_is_tried_again(self, box, says, monkeypatch):
        from istota.commands import _create_retry_task

        (task_id,) = _in(box, proven=True)
        with db.get_db(_db_path()) as conn:
            for _ in range(2):
                task_id = _create_retry_task(conn, db.get_task(conn, task_id), "again")
        assert executor.PERSON_WANTED_LINE in self._prompt(box, task_id, monkeypatch)
        with db.get_db(_db_path()) as conn:
            task_id = _create_retry_task(conn, db.get_task(conn, task_id), "again", keeper_answer=json.dumps(
                {"by": "alice", "task": 1, "words": "Tell them it is fixed."}))
        assert executor.PERSON_WANTED_LINE not in self._prompt(box, task_id, monkeypatch)

    @pytest.mark.parametrize("answer,key", [("person", "mail-note"), ("answer", "mail-quiet")])
    def test_it_never_ends_in_silence(self, box, says, pushes, answer, key):  # noqa: F811
        says.answer = answer
        _group_room()
        (task_id,) = _in(box, proven=True)
        mail.run_turn(box, task_id, "NO_ACTION: an outage report.")
        assert list(_mail_rows()) == [key]
        assert (len(_notes()), len(pushes)) == ((1, 2) if answer == "person" else (0, 0))
        if answer == "person":
            assert "an outage report." in _notes()[0]["body"]

    def test_its_reach_is_any_correspondents(self, box, says):
        (task_id,) = _in(box, proven=True)
        with db.get_db(_db_path()) as conn:
            assert turn_author(conn, db.get_task(conn, task_id), own_addresses=None) == "correspondent"

    def test_it_counts_toward_the_limits(self, box, says):
        box.scheduler.email_stranger_hourly_limit = 1
        assert len(_in(box, proven=True)) == 1
        assert _in(box, 2, proven=True) == []

    def test_filed_mail_is_still_filed(self, box, says, pushes):  # noqa: F811
        says.answer = "file"
        _group_room()
        assert _in(box, proven=True) == []
        assert (_notes(), pushes, _mail_rows()) == ([], [], {})

    def test_an_ordinary_account_is_left_to_its_reader(self, box, says):
        _answers_to("")
        user_profiles.update_profile(_db_path(), DESK, answer_unknown_senders="on")
        assert _in(box, proven=True) == []
        assert _query("SELECT routing_method, no_run_reason FROM processed_emails") == [
            {"routing_method": "passed_on", "no_run_reason": "person"}]
