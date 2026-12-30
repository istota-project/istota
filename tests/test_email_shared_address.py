"""The shared address: the one address whose mail every user can read.

Mail to the bot's own address that belongs to nobody is the admins'. Both are
asked through the raw mailbox of `test_email_alias_routing`, so that the poll,
the skill's verbs and the briefing source each parse the headers themselves.
"""

import argparse
import json
from dataclasses import replace

import pytest

from istota import db, doctor
from istota.briefings import db as briefings_db
from istota.briefings import ensure_initialised, resolve_for_user
from istota.briefings.generate import assemble_briefing_input
from istota.briefings.shared_blocks import SYSTEM_IDENTITY
from istota.config import BriefingSharedBlock, EmailConfig, config_from_document
from istota.config import load_config as _load  # before the fixture replaces it
from istota.mail import aliases
from istota.mail.ownership import (
    SHARED, SHARED_OWNER, classify_recipient, resolve_email_owner, shared_mail_address,
    user_id_refusal,
)
from istota.mail.support import get_email_config
from istota.settings_plan import profiles as _profiles  # noqa: F401 - binds load_config, so before the fixture
from istota.skills import email as skill
from istota.transport.email import inbound
from istota.transport.email.inbound import poll_emails

from .test_email_alias_routing import (  # noqa: F401 - fixtures among them
    ALICE, BOB, BOT_MAIL, BOX, DOMAIN, READER, _briefing, _ledger, _listed, _reads, _tasks,
    alias, box, config, no_failures_counted, seen,
)

SHARED_BOX = f"shared@{DOMAIN}"
PLUS_BOX = f"istota+shared@{DOMAIN}"
EVERYBODY = {
    "briefing", "admin's briefing",
    ("alice", "shared"), ("alice", "all"), ("bob", "shared"), ("bob", "all"),
}


def _alices(found):
    return found == {("alice", "mine"), ("alice", "all")}


@pytest.fixture(params=[True, False], ids=["catch-all", "plus"])
def address(request, config):  # noqa: F811
    """The shared address, in each mode."""
    config.email = replace(
        config.email, catchall_domain=request.param, shared_address="shared",
    )
    return shared_mail_address(config.email)


def _run(monkeypatch, capsys, user, *argv):
    monkeypatch.setenv("ISTOTA_USER_ID", user)
    try:
        skill.main(list(argv))
    except SystemExit:
        pass
    return json.loads(capsys.readouterr().out)


class TestWhoReads:
    def test_the_address_follows_the_mode(self, config, address):  # noqa: F811
        assert address == (SHARED_BOX if config.email.catchall_domain else PLUS_BOX)

    def test_a_strangers_mail_there_is_everybodys(self, box, seen, address):  # noqa: F811
        assert seen(box.put(("To", address), subject="Digest", sender=READER), "Digest") == EVERYBODY

    def test_a_strangers_mail_to_the_bot_is_the_admins(self, box, seen, address):  # noqa: F811
        assert seen(box.put(("To", BOX), subject="Digest", sender=READER), "Digest") == BOT_MAIL

    @pytest.mark.parametrize("sender", [READER, ALICE])
    def test_it_starts_no_task_and_stays_everybodys(
        self, config, box, seen, address, sender,  # noqa: F811
    ):
        config.talk.enabled = False
        uid = box.put(("To", address), subject="Digest", sender=sender)
        assert poll_emails(config) == []
        assert _tasks(config) == []
        assert _ledger(config, uid)["routing_method"] == "shared"
        assert seen(uid, "Digest") == EVERYBODY

    def test_only_the_servers_header_names_it(self, config, box, seen):  # noqa: F811
        config.email.shared_address = "shared"
        uid = box.put(("Delivered-To", SHARED_BOX), ("To", "list@reader.example"),
                      subject="Digest", sender=READER)
        assert seen(uid, "Digest") == EVERYBODY
        poll_emails(config)
        assert _ledger(config, uid)["routing_method"] == "shared"

    def test_a_users_address_beside_it_wins(self, config, box, seen, address):  # noqa: F811
        uid = box.put(("To", address), ("Cc", f"istota+alice@{DOMAIN}"), subject="Mine")
        assert _alices(seen(uid, "Mine"))

    def test_an_alias_beside_it_wins(self, config, box, seen, alias):  # noqa: F811
        config.email.shared_address = "shared"
        assert seen(box.put(("To", f"{SHARED_BOX}, {alias}"), subject="Order"), "Order") == set()

    def test_somebodys_thread_beside_it_wins(self, config, box, seen, address):  # noqa: F811
        with db.get_db(config.db_path) as conn:
            db.record_sent_email(conn, user_id="alice", message_id="<sent@bot.example.com>",
                                 to_addr=READER, subject="Plan")
        uid = box.put(("To", address), ("In-Reply-To", "<sent@bot.example.com>"),
                      sender=READER, subject="Re: Plan")
        assert _alices(seen(uid, "Re: Plan"))

    def test_a_delivery_report_there_is_nobodys(self, box, seen, address):  # noqa: F811
        uid = box.put(("To", address), ("Return-Path", "<>"),
                      sender="MAILER-DAEMON@mail.example", subject="Undeliverable")
        assert seen(uid, "Undeliverable") == set()

    def test_removing_the_setting_closes_what_was_shared(self, config, box, seen, address):  # noqa: F811
        filed = box.put(("To", address), subject="Digest", sender=READER)
        poll_emails(config)
        config.email.shared_address = ""
        later = box.put(("To", address), subject="Later", sender=READER)
        assert (seen(filed, "Digest"), seen(later, "Later")) == (set(), set())

    def test_the_bots_own_mail_there_is_private(self, config, box, seen, address):  # noqa: F811
        assert seen(box.put(("To", address), sender=BOX, subject="Copy"), "Copy") == set()


class TestWhatThePollMade:
    def test_a_mail_it_could_not_read_stays_everybodys(self, config, box, seen, address, monkeypatch):  # noqa: F811
        def down(*_args, **_kwargs):
            raise RuntimeError("socket dropped")

        uid = box.put(("To", address), subject="Digest", sender=READER)
        with monkeypatch.context() as patched:
            patched.setattr(inbound, "read_email", down)
            for _ in range(6):
                poll_emails(config)
        assert _ledger(config, uid)["routing_method"] == "read_error"
        assert seen(uid, "Digest") == EVERYBODY

    @pytest.mark.parametrize("sender", [READER, ALICE])
    def test_a_plus_address_in_a_header_alone_takes_nothing_from_it(self, config, box, seen, address, sender):  # noqa: F811
        uid = box.put(("Delivered-To", f"istota+bob@{DOMAIN}"), ("To", address), subject="Digest", sender=sender)
        assert seen(uid, "Digest") == EVERYBODY
        poll_emails(config)
        assert _ledger(config, uid)["routing_method"] == "shared" and not _tasks(config)
        assert seen(uid, "Digest") == EVERYBODY


class TestWhoIsAnAdmin:
    def test_several_users_and_no_admins_file(self, config, box, seen):  # noqa: F811
        config.admin_users = set()
        uid = box.put(("To", BOX), subject="Digest", sender=READER)
        assert seen(uid, "Digest") == {"admin's briefing"}  # what the caller claims, never worked out

    def test_one_user_and_no_admins_file(self, config, box, seen):  # noqa: F811
        config.admin_users = set()
        del config.users["bob"]
        uid = box.put(("To", BOX), subject="Digest", sender=READER)
        assert seen(uid, "Digest") == BOT_MAIL

    def test_a_user_the_config_did_not_load_still_counts(
        self, config, box, monkeypatch, capsys,  # noqa: F811
    ):
        config.admin_users = set()
        del config.users["bob"]
        with db.get_db(config.db_path) as conn:
            conn.execute("INSERT INTO user_profiles (user_id) VALUES ('bob')")
        uid = box.put(("To", BOX), subject="Digest", sender=READER)
        assert not _reads(config, monkeypatch, capsys, "alice", "all", uid)


class TestTheVerbs:
    def test_scope_shared_says_that_there_is_no_address(self, config, box, monkeypatch, capsys):  # noqa: F811
        answer = _run(monkeypatch, capsys, "alice", "newsletters", "--scope", "shared", "--sources", "*@x.example")
        assert (answer["status"], answer["reason"]) == ("error", "no_shared_address")

    def test_scope_bot_is_refused_with_a_reason(
        self, config, box, monkeypatch, capsys, tmp_path,  # noqa: F811
    ):
        uid = box.put(("To", BOX), subject="Digest", sender=READER)
        listed = _run(monkeypatch, capsys, "bob", "list", "--scope", "bot")
        assert (listed["status"], listed["reason"]) == ("error", "admin_only")
        assert _run(monkeypatch, capsys, "bob", "read", uid)["status"] == "not_found"
        monkeypatch.setattr(skill, "download_attachments", lambda *a, **k: [])
        asked = argparse.Namespace(id=uid, dest=str(tmp_path), scope=None, account=None, folder=None)
        answers = {}
        for user in ("bob", "alice"):
            monkeypatch.setenv("ISTOTA_USER_ID", user)
            answers[user] = skill.cmd_attachments(asked)["status"]
        assert answers == {"bob": "not_found", "alice": "ok"}

    def test_only_an_admin_deletes_what_everybody_reads(
        self, config, box, monkeypatch, capsys, address,  # noqa: F811
    ):
        deleted = []
        monkeypatch.setattr(skill, "delete_email", lambda uid, **_: deleted.append(uid) or True)
        monkeypatch.setattr(skill, "mark_email", lambda *a, **k: None)
        shared = box.put(("To", address), subject="Digest", sender=READER)
        bobs = box.put(("To", f"istota+bob@{DOMAIN}"), subject="Mine")

        refused = _run(monkeypatch, capsys, "bob", "delete", shared, "--confirmed")
        assert (refused["status"], refused["reason"], deleted) == ("error", "admin_only", [])
        assert _run(monkeypatch, capsys, "bob", "mark", shared, "read", "--confirmed")["status"] == "ok"
        assert _run(monkeypatch, capsys, "bob", "delete", bobs, "--confirmed")["status"] == "ok"
        assert _run(monkeypatch, capsys, "alice", "delete", shared, "--confirmed")["status"] == "ok"
        assert deleted == [bobs, shared]

    def test_a_small_limit_still_finds_shared_mail(self, config, box, monkeypatch, capsys, address):  # noqa: F811
        box.put(("To", address), subject="Digest", sender=READER)
        for n in range(5):
            box.put(("To", BOX), subject=f"Other {n}", sender=READER)
        found = _run(monkeypatch, capsys, "bob", "list", "--scope", "shared", "--limit", "2")
        assert [e["subject"] for e in found["emails"]] == ["Digest"]


class TestBriefings:
    @pytest.mark.parametrize("reader", ["bob", SYSTEM_IDENTITY])
    def test_no_shared_address_reads_nothing(self, config, box, reader):  # noqa: F811
        config.admin_users = set()
        del config.users["bob"]
        box.put(("To", BOX), subject="Digest", sender=READER)
        assert _briefing(config, reader) == set()

    def test_a_personal_briefing_reads_what_its_owner_may(self, config, box):  # noqa: F811
        """Through the generator, which is what says who may read the bot's mail."""
        config.email.shared_address = "shared"
        box.put(("To", BOX), subject="Private", sender=READER)
        box.put(("To", SHARED_BOX), subject="Digest", sender=READER)
        found = {}
        for user in ("alice", "bob"):
            ctx = resolve_for_user(user, config)
            ensure_initialised(ctx, app_config=config)
            with briefings_db.connect(ctx.db_path) as conn:
                block = briefings_db.add_block(conn, briefing_name="daily", title="News")
                briefings_db.add_source(
                    conn, block_id=block, kind="email", config={"mode": "shared"})
                conn.commit()
            with db.get_db(config.db_path) as conn:
                prompt = assemble_briefing_input(ctx, "daily", app_config=config, conn=conn).prompt
            found[user] = {word for word in ("Private", "Digest") if f"The body of {word}" in prompt}
        assert found == {"alice": {"Private", "Digest"}, "bob": {"Digest"}}

    def test_a_shared_block_never_reads_the_bots_mail(self, config, box):  # noqa: F811
        from istota.briefings.shared_blocks import _gather_shared

        config.admin_users = set()
        del config.users["bob"]
        config.email.shared_address = "shared"
        box.put(("To", BOX), subject="Private", sender=READER)
        box.put(("To", SHARED_BOX), subject="Digest", sender=READER)
        [source] = _gather_shared(config, [{"kind": "email", "config": {}}], None)
        assert [item["subject"] for item in source.items] == ["Digest"]


class TestTheNameIsTaken:
    def _loaded(self, **email):
        return config_from_document({"email": {
            "enabled": True, "bot_email": BOX, "catchall_domain": True, **email,
        }})

    def test_it_is_off_by_default(self):
        assert shared_mail_address(EmailConfig(enabled=True, bot_email=BOX)) is None

    @pytest.mark.parametrize("name", ["istota", "postmaster", "a+b", "a@b", "two words", 7])
    def test_a_name_that_cannot_be_used_is_dropped(self, name, caplog):
        assert self._loaded(shared_address=name).email.shared_address == ""
        assert "there is no shared address" in caplog.text

    def test_a_name_is_folded(self):
        assert self._loaded(shared_address=" Shared ").email.shared_address == "shared"

    def test_no_user_is_made_with_it(self, config, address):  # noqa: F811
        assert user_id_refusal(config.email, "Shared")

    def test_no_alias_is_made_with_it(self, config, monkeypatch):  # noqa: F811
        config.email.shared_address = "shared"
        drawn = iter(["shared", "k3x9q2"])
        monkeypatch.setattr(aliases, "generate_local_part", lambda length: next(drawn))
        with db.get_db(config.db_path) as conn:
            assert aliases.mint_alias(conn, config, "alice", "acme").alias == f"k3x9q2@{DOMAIN}"

    @pytest.mark.parametrize("holder", ["user", "alias"])
    def test_a_name_somebody_has_is_dropped_at_load(self, config, alias, holder, tmp_path, caplog):  # noqa: F811
        if holder == "user":
            with db.get_db(config.db_path) as conn:
                conn.execute("INSERT INTO user_profiles (user_id) VALUES ('News')")
        name = "news" if holder == "user" else alias.split("@")[0]
        path = tmp_path / "config.toml"
        path.write_text(
            f'db_path = "{config.db_path}"\n[email]\nenabled = true\nbot_email = "{BOX}"\n'
            f'catchall_domain = true\nshared_address = "{name}"\n'
        )
        assert _load(path).email.shared_address == ""
        assert "there is no shared address" in caplog.text

    def test_the_poll_and_the_reads_class_it_alike(self, config, box, address):  # noqa: F811
        uid = box.put(("To", address), sender=ALICE)
        mail = skill.read_email(uid, config=get_email_config(config))
        with db.get_db(config.db_path) as conn:
            assert classify_recipient(config, conn, mail).kind == SHARED
            assert resolve_email_owner(config, conn, mail) == SHARED_OWNER


class TestTheDoctorCheck:
    @pytest.fixture
    def check(self, config):  # noqa: F811
        def check():
            (result,) = doctor.run_checks(config, probe=False, only=["email.shared_address"])
            return result
        return check

    def _a_group_briefing(self, config, *, enabled=1):  # noqa: F811
        generation = {"version": 1, "prompt": "Sum up.", "inputs": [{"id": "n", "kind": "email", "config": {}}]}
        with db.get_db(config.db_path) as conn:
            db.create_group(conn, "team", kind="group", display_name="Team", created_by="alice")
            conn.execute(
                "INSERT INTO group_briefing_configs (group_id, name, cron, timezone, channel, "
                "generation_mode, generation_json, created_by, updated_by, enabled) VALUES ('team', 'daily', "
                "'0 7 * * *', 'UTC', 'in_app', 'prompt', ?, 'alice', 'alice', ?)", (json.dumps(generation), enabled))

    def test_nothing_needs_one(self, check):
        assert check().status == doctor.OK

    def test_it_names_what_reads_mail_for_others(self, config, check):  # noqa: F811
        config.briefings.shared_blocks = [
            BriefingSharedBlock(name="press", cron="0 6 * * *", sources=[{"kind": "email"}]),
            BriefingSharedBlock(name="paused", cron="0 6 * * *", sources=[{"kind": "email"}], enabled=False),
            BriefingSharedBlock(name="shares", cron="0 6 * * *", sources=[{"kind": "markets"}]),
        ]
        self._a_group_briefing(config)
        result = check()
        assert result.status == doctor.WARN
        assert "'press'" in result.detail and "'daily'" in result.detail
        assert "'paused'" not in result.detail and "'shares'" not in result.detail
        config.email.shared_address = "shared"
        assert check().status == doctor.OK and SHARED_BOX in check().detail

    def test_a_paused_group_briefing_needs_none(self, config, check):  # noqa: F811
        self._a_group_briefing(config, enabled=0)
        assert check().status == doctor.OK

    def test_a_dropped_value_is_reported(self, config, check, monkeypatch):  # noqa: F811
        monkeypatch.setattr(
            doctor, "_config_document", lambda _config: {"email": {"shared_address": "postmaster"}})
        assert check().status == doctor.WARN and "'postmaster'" in check().detail
