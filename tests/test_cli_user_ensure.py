"""Tests for ``istota user ensure --disabled-module`` flag.

The Phase 1 modules / connected services refactor added a
``disabled_modules`` JSON column to ``user_profiles``. The CLI needs a
flag so Ansible can provision per-user module opt-outs without going
through the web UI.

Mirrors the existing ``--disabled-skill`` flag: repeatable, validated
against ``modules.MODULE_NAMES``, and writing the flag at all replaces
the existing list (consistent with how ``user_profiles.update_profile``
treats list-shaped columns).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from istota import db, user_profiles


class _FakeArgs:
    """Match the argparse defaults so omitted flags are ``None``."""

    def __init__(self, **kwargs):
        defaults = {
            "config": None,
            "name": None,
            "display_name": None,
            "tz": None,
            "email": None,
            "trusted_sender": None,
            "quiet_sender": None,
            "log_channel": None,
            "alerts_channel": None,
            "max_foreground_workers": None,
            "max_background_workers": None,
            "disabled_skill": None,
            "disabled_module": None,
            "default_destination": None,
            "default_room": None,
            "route": None,
            "outbound_approval": None,
            "external_turn_display": None,
            "default_briefings": None,
        }
        defaults.update(kwargs)
        self.__dict__.update(defaults)


@pytest.fixture
def cfg_with_db(tmp_path: Path, monkeypatch):
    """Minimal config TOML pointing at a fresh, initialized DB."""
    db_path = tmp_path / "test.db"
    db.init_db(db_path)
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        f'db_path = "{db_path}"\n'
        f'temp_dir = "{tmp_path / "tmp"}"\n'
        "\n[users.alice]\n"
        'display_name = "Alice"\n'
    )
    monkeypatch.delenv("ISTOTA_ADMINS_FILE", raising=False)
    return cfg, db_path


class TestUserEnsureQuietSender:
    def test_quiet_senders_persist(self, cfg_with_db):
        from istota.cli import cmd_user_ensure

        cfg, db_path = cfg_with_db
        cmd_user_ensure(_FakeArgs(
            config=str(cfg), name="alice",
            quiet_sender=["*@stratechery.com", "news@x.com"],
        ))
        profile = user_profiles.get_profile(db_path, "alice")
        assert profile is not None
        assert profile.quiet_email_senders == ["*@stratechery.com", "news@x.com"]


class TestUserEnsureDisabledModule:
    def test_single_module_persists(self, cfg_with_db):
        from istota.cli import cmd_user_ensure

        cfg, db_path = cfg_with_db
        cmd_user_ensure(_FakeArgs(
            config=str(cfg), name="alice", disabled_module=["feeds"],
        ))
        profile = user_profiles.get_profile(db_path, "alice")
        assert profile is not None
        assert profile.disabled_modules == ["feeds"]

    def test_multiple_modules_persist(self, cfg_with_db):
        from istota.cli import cmd_user_ensure

        cfg, db_path = cfg_with_db
        cmd_user_ensure(_FakeArgs(
            config=str(cfg), name="alice",
            disabled_module=["feeds", "money"],
        ))
        profile = user_profiles.get_profile(db_path, "alice")
        assert sorted(profile.disabled_modules) == ["feeds", "money"]

    def test_omitted_flag_preserves_existing_list(self, cfg_with_db):
        # Ansible may run `user ensure` for the same user multiple times across
        # plays. A run that doesn't touch --disabled-module must not wipe the
        # list — same partial-update contract as --disabled-skill.
        from istota.cli import cmd_user_ensure

        cfg, db_path = cfg_with_db
        cmd_user_ensure(_FakeArgs(
            config=str(cfg), name="alice", disabled_module=["feeds"],
        ))
        cmd_user_ensure(_FakeArgs(
            config=str(cfg), name="alice", display_name="Alice K",
        ))
        profile = user_profiles.get_profile(db_path, "alice")
        assert profile.disabled_modules == ["feeds"]
        assert profile.display_name == "Alice K"

    def test_passing_empty_list_clears(self, cfg_with_db):
        # An operator who wants to clear an opt-out re-runs the play without
        # the flag and expects the list to stay; clearing requires the
        # explicit empty form. argparse gives us [] when flag is passed zero
        # times via the action="append" default of None, so the way to clear
        # is `--disabled-module ""` — which we treat as "set to empty".
        from istota.cli import cmd_user_ensure

        cfg, db_path = cfg_with_db
        cmd_user_ensure(_FakeArgs(
            config=str(cfg), name="alice", disabled_module=["feeds"],
        ))
        cmd_user_ensure(_FakeArgs(
            config=str(cfg), name="alice", disabled_module=[""],
        ))
        profile = user_profiles.get_profile(db_path, "alice")
        assert profile.disabled_modules == []

    def test_unknown_module_is_rejected(self, cfg_with_db, capsys):
        # Validate against MODULE_NAMES so a typo doesn't silently disable
        # nothing — Ansible should fail loud.
        from istota.cli import cmd_user_ensure

        cfg, _ = cfg_with_db
        with pytest.raises(SystemExit) as excinfo:
            cmd_user_ensure(_FakeArgs(
                config=str(cfg), name="alice",
                disabled_module=["feeeds"],
            ))
        assert excinfo.value.code == 1
        err = capsys.readouterr().err
        assert "unknown module" in err.lower()
        assert "feeeds" in err

    def test_replaces_existing_list_when_passed(self, cfg_with_db):
        # Mirrors update_profile semantics: passing the flag replaces the
        # whole list rather than appending.
        from istota.cli import cmd_user_ensure

        cfg, db_path = cfg_with_db
        cmd_user_ensure(_FakeArgs(
            config=str(cfg), name="alice",
            disabled_module=["feeds", "money"],
        ))
        cmd_user_ensure(_FakeArgs(
            config=str(cfg), name="alice", disabled_module=["location"],
        ))
        profile = user_profiles.get_profile(db_path, "alice")
        assert profile.disabled_modules == ["location"]


class TestUserEnsureRouting:
    def test_route_and_default_destination_persist(self, cfg_with_db):
        from istota.cli import cmd_user_ensure

        cfg, db_path = cfg_with_db
        cmd_user_ensure(_FakeArgs(
            config=str(cfg), name="alice",
            route=["alert=email", "briefing=talk:room"],
            default_destination="both",
        ))
        profile = user_profiles.get_profile(db_path, "alice")
        assert profile.routing == {"alert": "email", "briefing": "talk:room"}
        assert profile.default_destination == "both"

    def test_route_empty_descriptor_clears_purpose(self, cfg_with_db):
        from istota.cli import cmd_user_ensure

        cfg, db_path = cfg_with_db
        cmd_user_ensure(_FakeArgs(
            config=str(cfg), name="alice", route=["alert="],
        ))
        profile = user_profiles.get_profile(db_path, "alice")
        assert profile.routing == {}

    def test_route_without_equals_exits(self, cfg_with_db):
        from istota.cli import cmd_user_ensure

        cfg, db_path = cfg_with_db
        with pytest.raises(SystemExit):
            cmd_user_ensure(_FakeArgs(
                config=str(cfg), name="alice", route=["alert"],
            ))


class TestUserEnsureDefaultBriefings:
    def test_default_is_on(self, cfg_with_db):
        from istota.cli import cmd_user_ensure

        cfg, db_path = cfg_with_db
        cmd_user_ensure(_FakeArgs(config=str(cfg), name="alice"))
        profile = user_profiles.get_profile(db_path, "alice")
        assert profile.default_briefings is True

    @pytest.mark.parametrize("enabled", [True, False])
    def test_legacy_flag_refuses_with_migration_diagnostic(self, cfg_with_db, capsys, enabled):
        from istota.cli import cmd_user_ensure

        cfg, db_path = cfg_with_db
        with pytest.raises(SystemExit) as error:
            cmd_user_ensure(_FakeArgs(config=str(cfg), name="alice", default_briefings=enabled))
        assert error.value.code == 1
        assert "migration input" in capsys.readouterr().err
        assert user_profiles.get_profile(db_path, "alice") is None

    def test_omitted_flag_preserves_legacy_optout(self, cfg_with_db):
        from istota.cli import cmd_user_ensure

        cfg, db_path = cfg_with_db
        cmd_user_ensure(_FakeArgs(config=str(cfg), name="alice"))
        with db.get_db(db_path) as conn:
            conn.execute("UPDATE user_profiles SET default_briefings=0 WHERE user_id='alice'")
        cmd_user_ensure(_FakeArgs(config=str(cfg), name="alice", display_name="Alice K"))
        profile = user_profiles.get_profile(db_path, "alice")
        assert profile.default_briefings is False
        assert profile.display_name == "Alice K"


class TestUserEnsureOutboundApproval:
    """`istota user ensure --outbound-approval` — the per-user half of the
    outbound email approval gate, and the flag Ansible threads.

    The column carries a three-state policy plus a fourth state that is not one
    of the three: `''` means *unset*, i.e. follow the operator's
    `[email] outbound_approval_floor`. That distinction is the whole reason the
    flag validates by hand instead of using argparse `choices` — "" has to be
    accepted and named in the error.
    """

    def test_unset_by_default(self, cfg_with_db):
        from istota.cli import cmd_user_ensure

        cfg, db_path = cfg_with_db
        cmd_user_ensure(_FakeArgs(config=str(cfg), name="alice"))
        profile = user_profiles.get_profile(db_path, "alice")
        # Not "off": a user who never chose follows the floor, which is what
        # lets an operator raise it and reach everyone.
        assert profile.outbound_approval == ""

    def test_a_full_name_persists_and_an_omitted_flag_keeps_it(self, cfg_with_db, capsys):
        from istota.cli import cmd_user_ensure

        cfg, db_path = cfg_with_db
        cmd_user_ensure(_FakeArgs(config=str(cfg), name="alice", full_name="Alice Example"))
        assert "full_name: Alice Example" in capsys.readouterr().out
        cmd_user_ensure(_FakeArgs(config=str(cfg), name="alice", display_name="Al"))
        assert user_profiles.get_profile(db_path, "alice").full_name == "Alice Example"

    @pytest.mark.parametrize("policy", ["off", "outside_threads", "untrusted", "all"])
    def test_each_policy_persists(self, cfg_with_db, policy):
        from istota.cli import cmd_user_ensure

        cfg, db_path = cfg_with_db
        cmd_user_ensure(_FakeArgs(
            config=str(cfg), name="alice", outbound_approval=policy,
        ))
        profile = user_profiles.get_profile(db_path, "alice")
        assert profile.outbound_approval == policy

    def test_empty_value_clears_back_to_following_the_floor(self, cfg_with_db):
        from istota.cli import cmd_user_ensure

        cfg, db_path = cfg_with_db
        cmd_user_ensure(_FakeArgs(
            config=str(cfg), name="alice", outbound_approval="all",
        ))
        cmd_user_ensure(_FakeArgs(
            config=str(cfg), name="alice", outbound_approval="",
        ))
        profile = user_profiles.get_profile(db_path, "alice")
        assert profile.outbound_approval == ""

    def test_omitted_flag_preserves_existing(self, cfg_with_db):
        from istota.cli import cmd_user_ensure

        cfg, db_path = cfg_with_db
        cmd_user_ensure(_FakeArgs(
            config=str(cfg), name="alice", outbound_approval="all",
        ))
        # A redeploy that does not mention the policy must not reset it —
        # the same non-clobber rule timezone has.
        cmd_user_ensure(_FakeArgs(
            config=str(cfg), name="alice", display_name="Alice K",
        ))
        profile = user_profiles.get_profile(db_path, "alice")
        assert profile.outbound_approval == "all"

    def test_unknown_policy_exits(self, cfg_with_db):
        from istota.cli import cmd_user_ensure

        cfg, _ = cfg_with_db
        with pytest.raises(SystemExit):
            cmd_user_ensure(_FakeArgs(
                config=str(cfg), name="alice", outbound_approval="none",
            ))

    def test_a_rejected_value_writes_nothing(self, cfg_with_db):
        """A typo must not half-apply: the row keeps whatever it had.

        This is a security floor, so silently landing on a *weaker* value than
        the operator typed is the failure worth pinning.
        """
        from istota.cli import cmd_user_ensure

        cfg, db_path = cfg_with_db
        cmd_user_ensure(_FakeArgs(
            config=str(cfg), name="alice", outbound_approval="all",
        ))
        with pytest.raises(SystemExit):
            cmd_user_ensure(_FakeArgs(
                config=str(cfg), name="alice", outbound_approval="offf",
            ))
        profile = user_profiles.get_profile(db_path, "alice")
        assert profile.outbound_approval == "all"


class TestUserEnsureCorrespondence:
    """`--answer-unknown-senders` and `--correspondent-user-md`: tri-state like
    `--outbound-approval`, `''` meaning follow the default."""

    FLAGS = ("answer_unknown_senders", "correspondent_user_md")

    @pytest.mark.parametrize("flag", FLAGS)
    def test_set_then_cleared(self, cfg_with_db, flag):
        from istota.cli import cmd_user_ensure

        cfg, db_path = cfg_with_db
        cmd_user_ensure(_FakeArgs(config=str(cfg), name="alice", **{flag: "on"}))
        assert getattr(user_profiles.get_profile(db_path, "alice"), flag) == "on"
        cmd_user_ensure(_FakeArgs(config=str(cfg), name="alice", display_name="Alice K"))
        assert getattr(user_profiles.get_profile(db_path, "alice"), flag) == "on"
        cmd_user_ensure(_FakeArgs(config=str(cfg), name="alice", **{flag: ""}))
        assert getattr(user_profiles.get_profile(db_path, "alice"), flag) == ""

    @pytest.mark.parametrize("flag", FLAGS)
    def test_another_value_exits_and_writes_nothing(self, cfg_with_db, flag):
        from istota.cli import cmd_user_ensure

        cfg, db_path = cfg_with_db
        cmd_user_ensure(_FakeArgs(config=str(cfg), name="alice", **{flag: "off"}))
        with pytest.raises(SystemExit):
            cmd_user_ensure(_FakeArgs(config=str(cfg), name="alice", **{flag: "true"}))
        assert getattr(user_profiles.get_profile(db_path, "alice"), flag) == "off"

    def test_the_real_parser_takes_both_flags(self, cfg_with_db, monkeypatch):
        import sys

        import istota.cli as cli

        cfg, db_path = cfg_with_db
        monkeypatch.setattr(sys, "argv", [
            "istota", "-c", str(cfg), "user", "ensure", "--name", "alice",
            "--answer-unknown-senders", "on", "--correspondent-user-md", "off",
        ])
        try:
            cli.main()
        except SystemExit as exc:
            assert exc.code in (0, None)
        profile = user_profiles.get_profile(db_path, "alice")
        assert (profile.answer_unknown_senders, profile.correspondent_user_md) == ("on", "off")

    def test_show_prints_a_chosen_value(self, cfg_with_db, capsys):
        from istota.cli import cmd_user_ensure

        cfg, _ = cfg_with_db
        cmd_user_ensure(_FakeArgs(
            config=str(cfg), name="alice",
            answer_unknown_senders="on", correspondent_user_md="off",
        ))
        out = capsys.readouterr().out
        assert "answer_unknown_senders: on" in out
        assert "correspondent_user_md: off" in out


class TestUserEnsureMailModel:
    """`--mail-model`, through the real parser."""

    def _run(self, monkeypatch, cfg, *flags):
        import istota.cli as cli

        monkeypatch.setattr("sys.argv", ["istota", "-c", str(cfg), "user", "ensure", "--name", "alice", *flags])
        try:
            cli.main()
        except SystemExit as exc:
            return exc.code or 0
        return 0

    def test_set_kept_and_cleared(self, cfg_with_db, monkeypatch, capsys):
        cfg, db_path = cfg_with_db
        assert self._run(monkeypatch, cfg, "--mail-model", "fast:low") == 0
        assert "mail_model: fast:low" in capsys.readouterr().out
        assert self._run(monkeypatch, cfg, "--display-name", "Alice K") == 0
        assert user_profiles.get_profile(db_path, "alice").mail_model == "fast:low"
        assert self._run(monkeypatch, cfg, "--mail-model", "") == 0
        assert user_profiles.get_profile(db_path, "alice").mail_model == ""

    def test_a_model_nobody_has_exits_and_writes_nothing(self, cfg_with_db, monkeypatch, capsys):
        cfg, db_path = cfg_with_db
        self._run(monkeypatch, cfg, "--mail-model", "fast")
        assert self._run(monkeypatch, cfg, "--mail-model", "no-such-model") == 1
        assert "no-such-model" in capsys.readouterr().err
        assert user_profiles.get_profile(db_path, "alice").mail_model == "fast"


class TestUserEnsureAnswersTo:
    """`--answers-to` and `--answers-to-room`; the refusals themselves are in
    `test_unmonitored_keepers.py`."""

    @pytest.fixture
    def desk(self, cfg_with_db, tmp_path, monkeypatch):
        cfg, db_path = cfg_with_db
        monkeypatch.setenv("ISTOTA_ADMINS_FILE", str(tmp_path / "admins"))
        (tmp_path / "admins").write_text("dana\n")
        user_profiles.ensure_profile(db_path, "alice")
        return cfg, db_path

    def _run(self, monkeypatch, cfg, *flags, name="frontdesk"):
        import istota.cli as cli

        monkeypatch.setattr("sys.argv", ["istota", "-c", str(cfg), "user", *flags, "--name", name])
        try:
            cli.main()
        except SystemExit as exc:
            return exc.code or 0
        return 0

    def test_set_shown_kept_and_cleared(self, desk, monkeypatch, capsys):
        cfg, db_path = desk
        assert self._run(monkeypatch, cfg, "ensure", "--answers-to", "user:alice", "--send-from-own-address") == 0
        out = capsys.readouterr().out
        assert "answers_to: user:alice" in out and "send_from_own_address: on" in out
        assert self._run(monkeypatch, cfg, "ensure", "--display-name", "Front desk") == 0
        capsys.readouterr()
        assert self._run(monkeypatch, cfg, "show") == 0
        shown = json.loads(capsys.readouterr().out)
        assert (shown["answers_to"], shown["answers_to_room"]) == ("user:alice", "")
        assert shown["send_from_own_address"] is True
        assert self._run(monkeypatch, cfg, "ensure", "--answers-to", "", "--no-send-from-own-address") == 0
        profile = user_profiles.get_profile(db_path, "frontdesk")
        assert (profile.answers_to, profile.send_from_own_address) == ("", False)

    @pytest.mark.parametrize(("name", "flags", "field"), [
        ("frontdesk", ("--answers-to", "alice"), "answers_to"),
        ("frontdesk", ("--answers-to", "user:nobody"), "answers_to"),
        ("frontdesk", ("--answers-to", "user:alice", "--answers-to-room", "tok"), "answers_to_room"),
        ("dana", ("--answers-to", "user:alice"), "answers_to"),
    ])
    def test_a_refusal_names_the_flag_and_writes_nothing(self, desk, monkeypatch, capsys, name, flags, field):
        cfg, db_path = desk
        assert self._run(monkeypatch, cfg, "ensure", *flags, name=name) == 1
        assert field in capsys.readouterr().err
        assert user_profiles.get_profile(db_path, name) is None

    def test_a_seed_does_not_judge_what_it_will_not_write(self, desk, monkeypatch):
        cfg, db_path = desk
        user_profiles.ensure_profile(db_path, "frontdesk")
        assert self._run(monkeypatch, cfg, "ensure", "--seed", "--answers-to", "user:nobody") == 0
        assert user_profiles.get_profile(db_path, "frontdesk").answers_to == ""


class TestUserEnsureExternalTurnDisplay:
    def test_default_is_collapsed(self, cfg_with_db):
        from istota.cli import cmd_user_ensure

        cfg, db_path = cfg_with_db
        cmd_user_ensure(_FakeArgs(config=str(cfg), name="alice"))
        profile = user_profiles.get_profile(db_path, "alice")
        assert profile.external_turn_display == "collapsed"

    @pytest.mark.parametrize("value", ["full", "collapsed", "hidden"])
    def test_each_value_persists(self, cfg_with_db, value):
        from istota.cli import cmd_user_ensure

        cfg, db_path = cfg_with_db
        cmd_user_ensure(_FakeArgs(
            config=str(cfg), name="alice", external_turn_display=value,
        ))
        profile = user_profiles.get_profile(db_path, "alice")
        assert profile.external_turn_display == value

    def test_unknown_value_exits(self, cfg_with_db):
        from istota.cli import cmd_user_ensure

        cfg, _ = cfg_with_db
        with pytest.raises(SystemExit):
            cmd_user_ensure(_FakeArgs(
                config=str(cfg), name="alice", external_turn_display="collapse",
            ))

    def test_cli_and_web_validate_against_one_list(self):
        """The CLI, the web profile PUT and the column default must agree.

        Three surfaces write this column; a second hand-maintained tuple is the
        one that drifts, and the symptom would be a value the CLI accepts and
        the pane cannot render.
        """
        from istota import user_profiles as up
        from istota.webui.app import _PROFILE_EDITABLE_FIELDS

        assert (
            _PROFILE_EDITABLE_FIELDS["external_turn_display"]["values"]
            is up.EXTERNAL_TURN_DISPLAY_VALUES
        )


class TestUserEnsureDefaultRoom:
    """ISSUE-477. The room a destination naming no room lands in, on either
    surface. Ansible provisions it the same way it provisions a route."""

    def _room(self, db_path, token="room-alerts", owner="alice"):
        # `register_room` records the registering user as a member, so a room
        # alice is not in has to be registered by somebody else.
        with db.get_db(db_path) as conn:
            db.register_room(conn, token, owner, origin="web", name="alerts")

    def test_it_persists(self, cfg_with_db):
        from istota.cli import cmd_user_ensure

        cfg, db_path = cfg_with_db
        self._room(db_path)
        cmd_user_ensure(_FakeArgs(
            config=str(cfg), name="alice", default_room="room-alerts",
        ))
        assert user_profiles.get_profile(db_path, "alice").default_room == "room-alerts"

    def test_a_room_the_user_is_not_in_is_refused(self, cfg_with_db, capsys):
        # `db.configured_default_room` requires membership, so writing one would
        # be a value every lookup discards — inert and silent at both ends.
        from istota.cli import cmd_user_ensure

        cfg, db_path = cfg_with_db
        self._room(db_path, token="room-theirs", owner="bob")
        with pytest.raises(SystemExit):
            cmd_user_ensure(_FakeArgs(
                config=str(cfg), name="alice", default_room="room-theirs",
            ))
        assert "not a member" in capsys.readouterr().err

    def test_a_token_no_room_carries_is_refused(self, cfg_with_db, capsys):
        # A typo would otherwise leave the setting silently inert — the resolver
        # would fall straight back to the heuristic and never say why.
        from istota.cli import cmd_user_ensure

        cfg, db_path = cfg_with_db
        with pytest.raises(SystemExit):
            cmd_user_ensure(_FakeArgs(
                config=str(cfg), name="alice", default_room="room-typo",
            ))
        assert "room-typo" in capsys.readouterr().err

    def test_empty_clears_it(self, cfg_with_db):
        from istota.cli import cmd_user_ensure

        cfg, db_path = cfg_with_db
        self._room(db_path)
        cmd_user_ensure(_FakeArgs(
            config=str(cfg), name="alice", default_room="room-alerts",
        ))
        cmd_user_ensure(_FakeArgs(config=str(cfg), name="alice", default_room=""))
        assert user_profiles.get_profile(db_path, "alice").default_room == ""

    def test_omitted_flag_preserves_it(self, cfg_with_db):
        from istota.cli import cmd_user_ensure

        cfg, db_path = cfg_with_db
        self._room(db_path)
        cmd_user_ensure(_FakeArgs(
            config=str(cfg), name="alice", default_room="room-alerts",
        ))
        cmd_user_ensure(_FakeArgs(config=str(cfg), name="alice", display_name="Alice K"))
        profile = user_profiles.get_profile(db_path, "alice")
        assert profile.default_room == "room-alerts"
        assert profile.display_name == "Alice K"


class TestUserEnsureIdentityUniqueness:
    """An inventory collision fails the play rather than creating an ambiguous
    route: `find_user_by_email` returns the first holder of an address."""

    def _seed_bob(self, db_path):
        user_profiles.ensure_profile(db_path, "bob")
        user_profiles.update_profile(
            db_path, "bob",
            email_addresses=["bob@example.com"],
            sms_phone_number="+15550100001",
        )
        with db.get_db(db_path) as conn:
            db.set_whatsapp_binding(
                conn, "bob", bootstrap_phone_number="+15550100002",
            )

    def test_another_users_address_exits_1_naming_the_holder(
        self, cfg_with_db, capsys
    ):
        from istota.cli import cmd_user_ensure

        cfg, db_path = cfg_with_db
        self._seed_bob(db_path)
        with pytest.raises(SystemExit) as excinfo:
            cmd_user_ensure(_FakeArgs(
                config=str(cfg), name="alice",
                email=["alice@example.com", "Bob@Example.com"],
            ))
        assert excinfo.value.code == 1
        err = capsys.readouterr().err
        assert "Bob@Example.com" in err
        assert "'bob'" in err
        # Nothing was written: the check runs before the profile row moves.
        assert user_profiles.get_profile(db_path, "alice") is None

    def test_another_users_sms_number_exits_1_masked(self, cfg_with_db, capsys):
        from istota.cli import cmd_user_ensure

        cfg, db_path = cfg_with_db
        self._seed_bob(db_path)
        with pytest.raises(SystemExit) as excinfo:
            cmd_user_ensure(_FakeArgs(
                config=str(cfg), name="alice", sms_number="+15550100001",
            ))
        assert excinfo.value.code == 1
        err = capsys.readouterr().err
        assert "'bob'" in err
        assert "+15550100001" not in err

    def test_another_users_whatsapp_number_exits_1(self, cfg_with_db, capsys):
        from istota.cli import cmd_user_ensure

        cfg, db_path = cfg_with_db
        self._seed_bob(db_path)
        user_profiles.ensure_profile(db_path, "alice")
        with pytest.raises(SystemExit) as excinfo:
            cmd_user_ensure(_FakeArgs(
                config=str(cfg), name="alice", display_name="Alice K",
                whatsapp_number="+15550100002",
            ))
        assert excinfo.value.code == 1
        assert "'bob'" in capsys.readouterr().err
        # Refused before the profile write, so the display name is untouched.
        assert user_profiles.get_profile(db_path, "alice").display_name != "Alice K"

    def test_an_already_stored_duplicate_is_reasserted(self, cfg_with_db):
        # Every deploy re-runs `user ensure` with the same inventory, so a
        # duplicate stored before the rule must not start failing the play.
        from istota.cli import cmd_user_ensure

        cfg, db_path = cfg_with_db
        self._seed_bob(db_path)
        user_profiles.ensure_profile(db_path, "alice")
        user_profiles.update_profile(
            db_path, "alice", email_addresses=["bob@example.com"],
        )
        cmd_user_ensure(_FakeArgs(
            config=str(cfg), name="alice", email=["bob@example.com"],
        ))

    def test_the_holder_reasserting_their_own_values_passes(self, cfg_with_db):
        from istota.cli import cmd_user_ensure

        cfg, db_path = cfg_with_db
        self._seed_bob(db_path)
        cmd_user_ensure(_FakeArgs(
            config=str(cfg), name="bob", email=["bob@example.com"],
            sms_number="+15550100001", whatsapp_number="+15550100002",
        ))


class TestUserEnsureIsSafeToReassert:
    """A management role re-runs the same `user ensure` on every converge, and
    keys `changed_when` off the CLI's `STATE:` line (`ansible/tasks/main.yml`)."""

    def test_a_web_set_timezone_survives_a_second_ensure(self, cfg_with_db):
        """No `--tz` in the invocation, so the user's own choice stands."""
        from istota.cli import cmd_user_ensure

        cfg, db_path = cfg_with_db
        cmd_user_ensure(_FakeArgs(config=str(cfg), name="alice", display_name="Alice"))
        user_profiles.update_profile(db_path, "alice", timezone="Europe/Lisbon")

        cmd_user_ensure(_FakeArgs(config=str(cfg), name="alice", display_name="Alice"))

        profile = user_profiles.get_profile(db_path, "alice")
        assert profile is not None
        assert profile.timezone == "Europe/Lisbon"

    def test_the_state_line_says_created_then_noop(self, tmp_path, capsys):
        """A reworded line would report `changed` on every converge."""
        from istota.cli import cmd_user_ensure

        db_path = tmp_path / "test.db"
        db.init_db(db_path)
        cfg = tmp_path / "config.toml"
        cfg.write_text(f'db_path = "{db_path}"\ntemp_dir = "{tmp_path / "tmp"}"\n')

        cmd_user_ensure(_FakeArgs(config=str(cfg), name="alice", display_name="Alice"))
        assert "STATE: created" in capsys.readouterr().out

        cmd_user_ensure(_FakeArgs(config=str(cfg), name="alice", display_name="Alice"))
        assert "STATE: noop" in capsys.readouterr().out
