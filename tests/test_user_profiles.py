"""Tests for the user_profiles store (Phase 6)."""

from __future__ import annotations

import sqlite3

import pytest

from istota import user_profiles
from istota.config import UserConfig
from istota.user_profiles import UserProfile


class TestEnsureAndGet:
    def test_ensure_creates_row(self, db_path):
        profile = user_profiles.ensure_profile(db_path, "alice", display_name="Alice", timezone="UTC")
        assert profile.user_id == "alice"
        assert profile.display_name == "Alice"
        assert profile.timezone == "UTC"

    def test_ensure_is_idempotent(self, db_path):
        a = user_profiles.ensure_profile(db_path, "alice", display_name="Alice")
        b = user_profiles.ensure_profile(db_path, "alice", display_name="Bob")
        # Existing display_name preserved on second call
        assert a.display_name == "Alice"
        assert b.display_name == "Alice"

    def test_get_missing_returns_none(self, db_path):
        assert user_profiles.get_profile(db_path, "ghost") is None

    def test_seed_defaults_when_unspecified(self, db_path):
        profile = user_profiles.ensure_profile(db_path, "alice")
        assert profile.display_name == "alice"
        assert profile.timezone == ""
        assert profile.email_addresses == []
        assert profile.disabled_skills == []
        assert profile.max_foreground_workers == 0


class TestAZoneNeverChosen:
    """#978: '' in the column is a user who never chose a zone, told apart from
    one who chose UTC, so `ISTOTA_USER_TZ` can stay unset for the first."""

    @staticmethod
    def _stored(db_path, user_id):
        with sqlite3.connect(db_path) as conn:
            return conn.execute(
                "SELECT timezone FROM user_profiles WHERE user_id = ?", (user_id,),
            ).fetchone()[0]

    def test_a_seeded_profile_with_no_zone_stores_empty(self, db_path):
        user_profiles.ensure_profile(db_path, "alice")
        assert self._stored(db_path, "alice") == ""

    def test_a_seeded_utc_stores_utc(self, db_path):
        user_profiles.ensure_profile(db_path, "alice", timezone="UTC")
        assert self._stored(db_path, "alice") == "UTC"
        assert user_profiles.get_profile(db_path, "alice").timezone == "UTC"

    def test_the_config_import_stores_empty_for_a_user_with_no_zone(self, db_path):
        user_profiles.import_from_user_configs(db_path, {"alice": UserConfig(display_name="Alice")})
        assert self._stored(db_path, "alice") == ""

    def test_the_overlay_still_hands_on_utc(self, db_path):
        user_profiles.ensure_profile(db_path, "alice")
        uc = UserConfig(display_name="Alice")
        user_profiles.merge_into_user_config(user_profiles.get_profile(db_path, "alice"), uc)
        assert uc.timezone == "UTC"

    def test_a_native_web_identity_creates_a_profile_with_no_zone(self, db_path):
        from istota.webui import auth

        auth.upsert_identity(db_path, "alice", "alice@example.test", create_profile=True)
        assert self._stored(db_path, "alice") == ""


class TestUpdate:
    def test_partial_update(self, db_path):
        user_profiles.ensure_profile(db_path, "alice", display_name="Alice")
        updated = user_profiles.update_profile(db_path, "alice", timezone="America/Los_Angeles")
        assert updated.timezone == "America/Los_Angeles"
        assert updated.display_name == "Alice"  # untouched

    def test_update_lists(self, db_path):
        user_profiles.ensure_profile(db_path, "alice")
        user_profiles.update_profile(
            db_path, "alice",
            email_addresses=["a@x.com", "b@x.com"],
            trusted_email_senders=["*@trusted.org"],
            disabled_skills=["bookmarks"],
            disabled_modules=["feeds"],
        )
        p = user_profiles.get_profile(db_path, "alice")
        assert p.email_addresses == ["a@x.com", "b@x.com"]
        assert p.trusted_email_senders == ["*@trusted.org"]
        assert p.disabled_skills == ["bookmarks"]
        assert p.disabled_modules == ["feeds"]

    def test_update_unknown_field_raises(self, db_path):
        user_profiles.ensure_profile(db_path, "alice")
        with pytest.raises(ValueError, match="unknown profile field"):
            user_profiles.update_profile(db_path, "alice", evil="🪤")

    def test_update_missing_user_raises(self, db_path):
        with pytest.raises(ValueError, match="no user_profile row"):
            user_profiles.update_profile(db_path, "ghost", timezone="UTC")

    def test_updated_at_bumps(self, db_path):
        user_profiles.ensure_profile(db_path, "alice")
        with sqlite3.connect(db_path) as conn:
            t1 = conn.execute("SELECT updated_at FROM user_profiles WHERE user_id='alice'").fetchone()[0]
        user_profiles.update_profile(db_path, "alice", timezone="Europe/London")
        with sqlite3.connect(db_path) as conn:
            t2 = conn.execute("SELECT updated_at FROM user_profiles WHERE user_id='alice'").fetchone()[0]
        assert t1 is not None and t2 is not None  # both populated


class TestUpsert:
    def test_upsert_overwrites_all_fields(self, db_path):
        user_profiles.ensure_profile(db_path, "alice", display_name="Alice")
        user_profiles.upsert_profile(db_path, UserProfile(
            user_id="alice",
            display_name="Alice the Second",
            timezone="UTC",
            email_addresses=["alice@x.com"],
            log_channel="abc123",
        ))
        p = user_profiles.get_profile(db_path, "alice")
        assert p.display_name == "Alice the Second"
        assert p.email_addresses == ["alice@x.com"]
        assert p.log_channel == "abc123"


class TestDelete:
    def test_delete_existing(self, db_path):
        user_profiles.ensure_profile(db_path, "alice")
        assert user_profiles.delete_profile(db_path, "alice") is True
        assert user_profiles.get_profile(db_path, "alice") is None

    def test_delete_missing(self, db_path):
        assert user_profiles.delete_profile(db_path, "ghost") is False


class TestList:
    def test_list_empty(self, db_path):
        assert user_profiles.list_profiles(db_path) == {}

    def test_list_multiple(self, db_path):
        user_profiles.ensure_profile(db_path, "alice")
        user_profiles.ensure_profile(db_path, "bob")
        rows = user_profiles.list_profiles(db_path)
        assert set(rows) == {"alice", "bob"}


class TestImportFromUserConfigs:
    def test_imports_missing_rows(self, db_path):
        user_configs = {
            "alice": UserConfig(
                display_name="Alice",
                email_addresses=["alice@x.com"],
                timezone="America/New_York",
                trusted_email_senders=["*@trusted.org"],
                log_channel="LOG", alerts_channel="ALR",
            ),
        }
        written = user_profiles.import_from_user_configs(db_path, user_configs)
        assert written == 1
        p = user_profiles.get_profile(db_path, "alice")
        assert p.display_name == "Alice"
        assert p.email_addresses == ["alice@x.com"]
        assert p.timezone == "America/New_York"
        assert p.trusted_email_senders == ["*@trusted.org"]
        assert p.log_channel == "LOG"
        assert p.alerts_channel == "ALR"

    def test_does_not_overwrite_existing(self, db_path):
        # User already has a row from web UI edit
        user_profiles.ensure_profile(db_path, "alice", display_name="Alice DB", timezone="UTC")
        user_profiles.update_profile(db_path, "alice", display_name="Alice From Web")

        # TOML re-import should NOT clobber the web UI value
        user_configs = {"alice": UserConfig(display_name="Alice TOML", timezone="UTC")}
        written = user_profiles.import_from_user_configs(db_path, user_configs)
        assert written == 0
        assert user_profiles.get_profile(db_path, "alice").display_name == "Alice From Web"

    def test_idempotent(self, db_path):
        user_configs = {"alice": UserConfig(display_name="Alice")}
        first = user_profiles.import_from_user_configs(db_path, user_configs)
        second = user_profiles.import_from_user_configs(db_path, user_configs)
        assert first == 1
        assert second == 0


class TestMergeIntoUserConfig:
    def test_db_wins_for_scalars(self):
        uc = UserConfig(display_name="Alice TOML", timezone="UTC", log_channel="OLD")
        profile = UserProfile(
            user_id="alice", display_name="Alice DB",
            timezone="Europe/London", log_channel="NEW",
        )
        user_profiles.merge_into_user_config(profile, uc)
        assert uc.display_name == "Alice DB"
        assert uc.timezone == "Europe/London"
        assert uc.log_channel == "NEW"

    def test_empty_db_lists_replace_toml_lists(self):
        # Mulder P0 fix: once a row exists, the DB owns the list fields,
        # period. Empty DB list = user explicitly cleared it. The
        # ensure_profile path seeds TOML lists into the row at creation
        # time, so an empty DB list always means "intentionally empty".
        uc = UserConfig(email_addresses=["a@x.com"], disabled_skills=["foo"])
        profile = UserProfile(user_id="alice")  # all empty defaults
        user_profiles.merge_into_user_config(profile, uc)
        assert uc.email_addresses == []
        assert uc.disabled_skills == []

    def test_db_lists_replace_toml_when_set(self):
        uc = UserConfig(email_addresses=["a@x.com"])
        profile = UserProfile(user_id="alice", email_addresses=["b@x.com", "c@x.com"])
        user_profiles.merge_into_user_config(profile, uc)
        assert uc.email_addresses == ["b@x.com", "c@x.com"]


class TestEnsureSeedFromTomlConfig:
    """Mulder P0/P1 fix: ensure_profile must seed list fields from the
    full TOML UserConfig when a row is created via auto-seed (web callback),
    so an empty DB list later means 'user cleared it' rather than 'row
    not yet populated'."""

    def test_auto_seed_carries_full_toml_payload(self, db_path):
        toml_uc = UserConfig(
            display_name="Alice TOML",
            email_addresses=["a@x.com", "b@x.com"],
            trusted_email_senders=["*@trust.org"],
            timezone="Europe/Berlin",
            log_channel="LOG-T",
            disabled_skills=["bookmarks"],
            max_foreground_workers=4,
        )
        profile = user_profiles.ensure_profile(
            db_path, "alice",
            display_name="Alice from NC",  # different from TOML
            seed_from=toml_uc,
        )
        # display_name uses the explicit param (NC display name)
        assert profile.display_name == "Alice from NC"
        # but every other list/scalar field comes from TOML
        assert profile.email_addresses == ["a@x.com", "b@x.com"]
        assert profile.trusted_email_senders == ["*@trust.org"]
        assert profile.timezone == "Europe/Berlin"
        assert profile.log_channel == "LOG-T"
        assert profile.disabled_skills == ["bookmarks"]
        assert profile.max_foreground_workers == 4

    def test_existing_row_not_reseeded(self, db_path):
        # Pre-existing row with a deliberately-cleared email list
        user_profiles.ensure_profile(db_path, "alice", display_name="Alice")
        user_profiles.update_profile(db_path, "alice", email_addresses=[])

        # Subsequent auto-seed pass with TOML emails must NOT reseed
        toml_uc = UserConfig(email_addresses=["should-not-appear@x.com"])
        profile = user_profiles.ensure_profile(
            db_path, "alice", display_name="Alice", seed_from=toml_uc,
        )
        assert profile.email_addresses == []

    def test_status_returns_created_flag(self, db_path):
        _, created_first = user_profiles.ensure_profile_with_status(
            db_path, "alice", display_name="Alice",
        )
        assert created_first is True
        _, created_second = user_profiles.ensure_profile_with_status(
            db_path, "alice", display_name="Alice Again",
        )
        assert created_second is False


class TestMergeOwnsListsAfterRowExists:
    """Once a DB row exists, an empty list means the user cleared it.
    The merge must not resurrect TOML lists in that case."""

    def test_empty_db_list_overrides_toml_list(self):
        uc = UserConfig(email_addresses=["should-not-appear@x.com"])
        # Row exists with cleared lists (representing user explicitly clearing).
        profile = UserProfile(user_id="alice", email_addresses=[])
        user_profiles.merge_into_user_config(profile, uc)
        assert uc.email_addresses == []


class TestJsonDecodeResilience:
    def test_corrupt_json_falls_back_to_empty(self, db_path):
        user_profiles.ensure_profile(db_path, "alice")
        # Write garbage directly into the email_addresses column.
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "UPDATE user_profiles SET email_addresses = 'not-json' WHERE user_id = 'alice'"
            )
        p = user_profiles.get_profile(db_path, "alice")
        assert p is not None
        assert p.email_addresses == []  # decoded as empty rather than raising


class TestRoutingFields:
    """routing (dict) + default_destination (scalar) round-trip and merge."""

    def test_defaults_on_fresh_row(self, db_path):
        p = user_profiles.ensure_profile(db_path, "alice")
        assert p.routing == {}
        assert p.default_destination == "talk"

    def test_routing_dict_round_trip(self, db_path):
        user_profiles.ensure_profile(db_path, "alice")
        p = user_profiles.update_profile(
            db_path, "alice",
            routing={"alert": "email", "briefing": "talk:room"},
            default_destination="both",
        )
        assert p.routing == {"alert": "email", "briefing": "talk:room"}
        assert p.default_destination == "both"
        # re-read from disk
        again = user_profiles.get_profile(db_path, "alice")
        assert again.routing == {"alert": "email", "briefing": "talk:room"}
        assert again.default_destination == "both"

    def test_routing_noop_detection(self, db_path):
        user_profiles.update_profile_with_status(
            db_path, "alice", routing={"alert": "email"},
        )
        _, state = user_profiles.update_profile_with_status(
            db_path, "alice", routing={"alert": "email"},
        )
        assert state == "noop"

    def test_default_destination_empty_coerces_to_talk(self, db_path):
        user_profiles.ensure_profile(db_path, "alice")
        p = user_profiles.update_profile(db_path, "alice", default_destination="")
        assert p.default_destination == "talk"

    def test_merge_routing_db_owns_it(self):
        uc = UserConfig(routing={"alert": "talk"}, default_destination="talk")
        profile = UserProfile(
            user_id="alice", routing={"briefing": "email"}, default_destination="both",
        )
        user_profiles.merge_into_user_config(profile, uc)
        assert uc.routing == {"briefing": "email"}
        assert uc.default_destination == "both"


class TestEmailReplyRoutingIsDropped:
    """The column went with the origin reply routing it chose between."""

    def test_an_upgraded_table_matches_a_fresh_one(self, tmp_path, db_path):
        from pathlib import Path

        from istota import db

        schema = (Path(__file__).parents[1] / "schema.sql").read_text()
        anchor = "    default_room TEXT NOT NULL DEFAULT '',"
        assert anchor in schema
        old_schema = schema.replace(anchor, anchor + "\n    email_reply_routing "
                                    "TEXT NOT NULL DEFAULT 'origin+thread',")
        old = tmp_path / "old.db"
        with sqlite3.connect(old) as conn:
            conn.executescript(old_schema)
            conn.execute(
                "INSERT INTO user_profiles (user_id, display_name, email_reply_routing) "
                "VALUES ('alice', 'Alice', 'thread')"
            )
        db.init_db(old)
        db.init_db(old)

        def columns(path):
            with db.get_db(path) as conn:
                return {r[1]: tuple(r)[2:5] for r in conn.execute(
                    "PRAGMA table_info(user_profiles)")}

        assert "email_reply_routing" not in columns(old)
        assert columns(old) == columns(db_path)
        assert user_profiles.get_profile(old, "alice").display_name == "Alice"


class TestBriefingEmailHtml:
    """briefing_email_html bool round-trip + merge (default on)."""

    def test_default_on_fresh_row(self, db_path):
        p = user_profiles.ensure_profile(db_path, "alice")
        assert p.briefing_email_html is True

    def test_round_trip_off(self, db_path):
        user_profiles.ensure_profile(db_path, "alice")
        p = user_profiles.update_profile(db_path, "alice", briefing_email_html=False)
        assert p.briefing_email_html is False
        again = user_profiles.get_profile(db_path, "alice")
        assert again.briefing_email_html is False

    def test_stored_as_integer(self, db_path):
        from istota import db as _db
        user_profiles.ensure_profile(db_path, "alice")
        user_profiles.update_profile(db_path, "alice", briefing_email_html=False)
        with _db.get_db(db_path) as conn:
            row = conn.execute(
                "SELECT briefing_email_html FROM user_profiles WHERE user_id='alice'"
            ).fetchone()
        assert row[0] == 0

    def test_noop_detection(self, db_path):
        user_profiles.update_profile_with_status(
            db_path, "alice", briefing_email_html=False,
        )
        _, state = user_profiles.update_profile_with_status(
            db_path, "alice", briefing_email_html=False,
        )
        assert state == "noop"

    def test_merge_db_owns_it(self):
        uc = UserConfig()
        profile = UserProfile(user_id="alice", briefing_email_html=False)
        user_profiles.merge_into_user_config(profile, uc)
        assert uc.briefing_email_html is False

    def test_import_from_toml_seeds_value(self, db_path):
        uc = UserConfig(briefing_email_html=False)
        n = user_profiles.import_from_user_configs(db_path, {"alice": uc})
        assert n == 1
        p = user_profiles.get_profile(db_path, "alice")
        assert p.briefing_email_html is False


class TestTimezoneFollowLocation:
    """timezone_follow_location bool round-trip + merge (ISSUE-096, default OFF).

    The default is the point: this one rewrites the timezone the user chose, so
    an existing row migrated by the ALTER must come back off, and every path
    that fills a profile must agree.
    """

    def test_default_off_on_fresh_row(self, db_path):
        p = user_profiles.ensure_profile(db_path, "alice")
        assert p.timezone_follow_location is False

    def test_round_trip_on(self, db_path):
        user_profiles.ensure_profile(db_path, "alice")
        p = user_profiles.update_profile(
            db_path, "alice", timezone_follow_location=True,
        )
        assert p.timezone_follow_location is True
        again = user_profiles.get_profile(db_path, "alice")
        assert again.timezone_follow_location is True

    def test_stored_as_integer(self, db_path):
        from istota import db as _db
        user_profiles.ensure_profile(db_path, "alice")
        user_profiles.update_profile(db_path, "alice", timezone_follow_location=True)
        with _db.get_db(db_path) as conn:
            row = conn.execute(
                "SELECT timezone_follow_location FROM user_profiles "
                "WHERE user_id=\'alice\'"
            ).fetchone()
        assert row[0] == 1

    def test_noop_detection(self, db_path):
        user_profiles.update_profile_with_status(
            db_path, "alice", timezone_follow_location=True,
        )
        _, state = user_profiles.update_profile_with_status(
            db_path, "alice", timezone_follow_location=True,
        )
        assert state == "noop"

    def test_an_absent_value_does_not_switch_it_on(self, db_path):
        """The write path used to coerce every bool column with a default of
        True, so forwarding an optional value enabled an opt-in feature."""
        user_profiles.ensure_profile(db_path, "alice")
        p = user_profiles.update_profile(
            db_path, "alice", timezone_follow_location=None,
        )
        assert p.timezone_follow_location is False

    def test_an_absent_value_leaves_an_opt_out_on(self, db_path):
        """The same rule read the other way: the briefing pair are opt-outs and
        must stay on."""
        user_profiles.ensure_profile(db_path, "alice")
        p = user_profiles.update_profile(db_path, "alice", briefing_email_html=None)
        assert p.briefing_email_html is True

    def test_merge_db_owns_it(self):
        uc = UserConfig()
        profile = UserProfile(user_id="alice", timezone_follow_location=True)
        user_profiles.merge_into_user_config(profile, uc)
        assert uc.timezone_follow_location is True

    def test_import_from_toml_seeds_value(self, db_path):
        uc = UserConfig(timezone_follow_location=True)
        n = user_profiles.import_from_user_configs(db_path, {"alice": uc})
        assert n == 1
        p = user_profiles.get_profile(db_path, "alice")
        assert p.timezone_follow_location is True


class TestFullName:
    def test_it_reaches_the_config_on_one_line_and_clears(self, db_path):
        user_profiles.ensure_profile(db_path, "alice")
        user = UserConfig(display_name="Alice", full_name="From the file")
        for given, stored in (("  Alice\r\n Example ", "Alice Example"), ("", "")):
            user_profiles.update_profile(db_path, "alice", full_name=given)
            profile = user_profiles.get_profile(db_path, "alice")
            assert profile.full_name == stored
            assert user_profiles.merge_into_user_config(profile, user).full_name == stored

    def test_a_first_row_takes_it_from_the_file(self, db_path):
        profile = user_profiles.ensure_profile(
            db_path, "alice", seed_from=UserConfig(full_name="Alice Example"))
        assert profile.full_name == "Alice Example"


class TestRelayDelivery:
    """Where relay questions from other users reach this one ('' is no preference)."""

    def test_default_is_no_preference(self, db_path):
        assert user_profiles.ensure_profile(db_path, "alice").relay_delivery == ""

    def test_round_trip(self, db_path):
        user_profiles.ensure_profile(db_path, "alice")
        user_profiles.update_profile(db_path, "alice", relay_delivery="sms")
        assert user_profiles.get_profile(db_path, "alice").relay_delivery == "sms"
        user_profiles.update_profile(db_path, "alice", relay_delivery="")
        assert user_profiles.get_profile(db_path, "alice").relay_delivery == ""

    def test_an_upsert_carries_it(self, db_path):
        user_profiles.upsert_profile(
            db_path, UserProfile(user_id="alice", relay_delivery="whatsapp"),
        )
        assert user_profiles.get_profile(db_path, "alice").relay_delivery == "whatsapp"

    def test_noop_detection(self, db_path):
        user_profiles.update_profile_with_status(db_path, "alice", relay_delivery="room")
        _, state = user_profiles.update_profile_with_status(
            db_path, "alice", relay_delivery="room",
        )
        assert state == "noop"

    def test_values_are_the_no_preference_and_the_three_kinds(self):
        assert user_profiles.RELAY_DELIVERY_VALUES == ("", "room", "whatsapp", "sms")


class TestNavUnreadBadges:
    def test_default_and_round_trip(self, db_path):
        assert user_profiles.ensure_profile(db_path, "alice").show_nav_unread_badges is False
        for value in (True, False):
            user_profiles.update_profile(db_path, "alice", show_nav_unread_badges=value)
            assert user_profiles.get_profile(db_path, "alice").show_nav_unread_badges is value

    def test_seed_import_and_db_precedence(self, db_path):
        config = UserConfig(show_nav_unread_badges=True)
        assert user_profiles.ensure_profile(db_path, "alice", seed_from=config).show_nav_unread_badges
        assert user_profiles.import_from_user_configs(db_path, {"bob": config}) == 1
        assert user_profiles.get_profile(db_path, "bob").show_nav_unread_badges
        user_profiles.update_profile(db_path, "alice", show_nav_unread_badges=False)
        assert user_profiles.import_from_user_configs(db_path, {"alice": config}) == 0
        user_profiles.merge_into_user_config(user_profiles.get_profile(db_path, "alice"), config)
        assert config.show_nav_unread_badges is False

    def test_upgrade_preserves_existing_profile(self, db_path):
        from istota import db

        user_profiles.ensure_profile(db_path, "alice", display_name="Alice", timezone="Europe/Paris")
        with db.get_db(db_path) as conn:
            conn.execute("ALTER TABLE user_profiles DROP COLUMN show_nav_unread_badges")
        assert user_profiles.get_profile(db_path, "alice").show_nav_unread_badges is False
        db.init_db(db_path)
        profile = user_profiles.get_profile(db_path, "alice")
        assert profile.show_nav_unread_badges is False
        assert (profile.display_name, profile.timezone) == ("Alice", "Europe/Paris")
        user_profiles.update_profile(db_path, "alice", show_nav_unread_badges=True)
        db.init_db(db_path)
        assert user_profiles.get_profile(db_path, "alice").show_nav_unread_badges is True


class TestChatReadOnView:
    """Default on: every place the default is spelled must say True."""

    def test_default_and_round_trip(self, db_path):
        assert UserProfile("alice").chat_read_on_view is True
        assert user_profiles.ensure_profile(db_path, "alice").chat_read_on_view is True
        assert user_profiles.get_profile(db_path, "alice").chat_read_on_view is True
        for value in (False, True):
            user_profiles.update_profile(db_path, "alice", chat_read_on_view=value)
            assert user_profiles.get_profile(db_path, "alice").chat_read_on_view is value
        assert "chat_read_on_view" in user_profiles.SELF_EDITABLE_FIELDS
        assert "chat_read_on_view" not in user_profiles.ADMIN_EDITABLE_FIELDS

    def test_seed_import_and_db_precedence(self, db_path):
        assert user_profiles.ensure_profile(db_path, "carol", seed_from=UserConfig()).chat_read_on_view
        assert user_profiles.import_from_user_configs(db_path, {"dave": UserConfig()}) == 1
        assert user_profiles.get_profile(db_path, "dave").chat_read_on_view is True

        config = UserConfig(chat_read_on_view=False)
        assert user_profiles.ensure_profile(db_path, "alice", seed_from=config).chat_read_on_view is False
        assert user_profiles.import_from_user_configs(db_path, {"bob": config}) == 1
        assert user_profiles.get_profile(db_path, "bob").chat_read_on_view is False
        user_profiles.update_profile(db_path, "alice", chat_read_on_view=True)
        assert user_profiles.import_from_user_configs(db_path, {"alice": config}) == 0
        user_profiles.merge_into_user_config(user_profiles.get_profile(db_path, "alice"), config)
        assert config.chat_read_on_view is True

    def test_upgrade_adds_the_column_switched_on(self, db_path):
        from istota import db

        user_profiles.ensure_profile(db_path, "alice", display_name="Alice", timezone="Europe/Paris")
        with db.get_db(db_path) as conn:
            conn.execute("ALTER TABLE user_profiles DROP COLUMN chat_read_on_view")
        assert user_profiles.get_profile(db_path, "alice").chat_read_on_view is True
        db.init_db(db_path)
        with db.get_db(db_path) as conn:
            stored = conn.execute(
                "SELECT chat_read_on_view FROM user_profiles WHERE user_id = 'alice'"
            ).fetchone()[0]
        assert stored == 1
        profile = user_profiles.get_profile(db_path, "alice")
        assert profile.chat_read_on_view is True
        assert (profile.display_name, profile.timezone) == ("Alice", "Europe/Paris")
        user_profiles.update_profile(db_path, "alice", chat_read_on_view=False)
        db.init_db(db_path)
        assert user_profiles.get_profile(db_path, "alice").chat_read_on_view is False
