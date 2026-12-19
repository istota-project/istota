"""Dates in a user's language through Babel, and `local_clock` delegating to it
(i18n-catalog spec, Stage 2).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from istota import db, user_profiles
from istota.config import Config
from istota.i18n import dates
from istota.webui import secret_links

INSTANT = datetime(2026, 12, 19, 10, 59, tzinfo=timezone.utc)


def _strftime(when):
    """The text `local_clock` wrote before it went through Babel."""
    return f"{when:%a} {when.day} {when:%b}, {when:%H:%M}"


class TestEnglish:
    def test_the_date_is_todays_exact_text(self):
        assert dates.clock(INSTANT, "", "en", with_date=True) == "Sat 19 Dec, 10:59 UTC"
        assert dates.clock(INSTANT, "Europe/London", "en", with_date=True) == "Sat 19 Dec, 10:59"

    @pytest.mark.parametrize("month", range(1, 13))
    def test_every_weekday_and_month_matches_the_old_strftime_text(self, month):
        for day in range(1, 8):
            when = datetime(2026, month, day, 7, 5, tzinfo=timezone.utc)
            assert dates.clock(when, "", "en", with_date=True) == f"{_strftime(when)} UTC"

    def test_the_time_alone_is_unchanged(self):
        assert dates.clock(INSTANT, "", "en") == "10:59 UTC"


class TestPolish:
    def test_the_date_has_polish_abbreviations(self):
        text = dates.clock(INSTANT, "Europe/Warsaw", "pl", with_date=True)
        assert "gru" in text and "sob" in text and "Dec" not in text
        assert text.endswith("11:59")

    def test_no_zone_keeps_the_utc_suffix(self):
        assert dates.clock(INSTANT, "", "pl", with_date=True).endswith("10:59 UTC")
        assert dates.clock(INSTANT, "", "pl") == "10:59 UTC"

    def test_the_time_alone_is_the_same_in_every_language(self):
        assert dates.clock(INSTANT, "Europe/Warsaw", "pl") == dates.clock(INSTANT, "Europe/Warsaw", "en") == "11:59"


class TestZones:
    def test_the_users_zone_moves_the_day(self):
        assert dates.clock(INSTANT, "Pacific/Kiritimati", "en", with_date=True) == "Sun 20 Dec, 00:59"

    def test_an_unknown_zone_reads_as_utc(self):
        assert dates.clock(INSTANT, "Mars/Olympus", "en", with_date=True) == "Sat 19 Dec, 10:59 UTC"


class TestLocalClock:
    @pytest.fixture
    def config(self, tmp_path):
        database = tmp_path / "framework.db"
        db.init_db(database)
        user_profiles.ensure_profile(database, "alice")
        return Config(db_path=database)

    def test_no_language_is_english(self, config):
        assert secret_links.local_clock(config, "alice", INSTANT, with_date=True) == "Sat 19 Dec, 10:59 UTC"

    def test_the_language_reaches_the_date(self, config):
        user_profiles.update_profile(config.db_path, "alice", timezone="Europe/Warsaw")
        later = INSTANT + timedelta(days=1)
        text = secret_links.local_clock(config, "alice", later, with_date=True, language="pl")
        assert text == dates.clock(later, "Europe/Warsaw", "pl", with_date=True)
        assert "gru" in text and "UTC" not in text
