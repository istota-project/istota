"""The markets source follows the NYSE session, not the reader's clock (ISSUE-1308)."""

from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

import pytest

from istota.briefings.sources import SourceContext
from istota.config import BrowserConfig, Config, UserConfig
from istota.skills.markets import MarketQuote
from istota.skills.markets.session import last_settlement, nyse_holidays, session_at


WARSAW = ZoneInfo("Europe/Warsaw")
LA = ZoneInfo("America/Los_Angeles")


def _at(zone, *args):
    return datetime(*args, tzinfo=zone)


class TestTheCalendar:
    def test_2026_holidays(self):
        assert nyse_holidays(2026) == {
            date(2026, 1, 1), date(2026, 1, 19), date(2026, 2, 16), date(2026, 4, 3),
            date(2026, 5, 25), date(2026, 6, 19), date(2026, 7, 3), date(2026, 9, 7),
            date(2026, 11, 26), date(2026, 12, 25),
        }

    def test_a_weekend_holiday_moves_to_the_nearest_weekday(self):
        days = nyse_holidays(2027)
        assert date(2027, 6, 18) in days  # Juneteenth on a Saturday
        assert date(2027, 7, 5) in days  # Independence Day on a Sunday
        assert date(2027, 12, 24) in days  # Christmas on a Saturday

    def test_new_year_on_a_saturday_is_not_observed_on_the_friday(self):
        assert date(2021, 12, 31) not in nyse_holidays(2021)
        assert date(2022, 1, 1) not in nyse_holidays(2022)


class TestThePhase:
    @pytest.mark.parametrize("instant, phase, last_close", [
        # Warsaw 06:00 Tue is 00:00 ET: before the open, Monday's close is the last.
        (_at(WARSAW, 2026, 12, 15, 6, 0), "pre_open", date(2026, 12, 14)),
        # Warsaw 18:00 Mon is 12:00 ET: the session is open.
        (_at(WARSAW, 2026, 12, 14, 18, 0), "open", date(2026, 12, 11)),
        # LA 06:00 Mon is 09:00 ET: before the open, Friday's close is the last.
        (_at(LA, 2026, 12, 14, 6, 0), "pre_open", date(2026, 12, 11)),
        # LA 18:00 Mon is 21:00 ET: after the close.
        (_at(LA, 2026, 12, 14, 18, 0), "closed", date(2026, 12, 14)),
        # 14:30 UTC is 09:30 ET, the open.
        (_at(timezone.utc, 2026, 12, 14, 14, 30), "open", date(2026, 12, 11)),
        # Saturday 06:00 Warsaw is Saturday 00:00 ET: Friday's close.
        (_at(WARSAW, 2026, 12, 19, 6, 0), "closed", date(2026, 12, 18)),
        # Christmas: closed all day, the last session is Christmas Eve.
        (_at(timezone.utc, 2026, 12, 25, 17, 0), "closed", date(2026, 12, 24)),
        # Christmas Eve closes at 13:00 ET.
        (_at(timezone.utc, 2026, 12, 24, 19, 0), "closed", date(2026, 12, 24)),
        (_at(timezone.utc, 2026, 12, 24, 17, 0), "open", date(2026, 12, 23)),
    ])
    def test_the_nyse_clock_decides(self, instant, phase, last_close):
        session = session_at(instant)
        assert (session.phase, session.last_close) == (phase, last_close)

    def test_globex_is_shut_from_friday_evening_to_sunday_evening(self):
        assert session_at(_at(WARSAW, 2026, 12, 19, 6, 0)).futures_open is False
        assert session_at(_at(timezone.utc, 2026, 12, 20, 23, 30)).futures_open is True
        # The daily halt, 17:00 to 18:00 ET.
        assert session_at(_at(timezone.utc, 2026, 12, 14, 22, 30)).futures_open is False


class TestTheSettlement:
    @pytest.mark.parametrize("instant, settled", [
        # Tuesday 00:00 ET: Monday's settlement.
        (_at(WARSAW, 2026, 12, 15, 6, 0), "2026-12-14T16:00:00-05:00"),
        # 16:30 ET: the settlement half an hour ago.
        (_at(timezone.utc, 2026, 12, 14, 21, 30), "2026-12-14T16:00:00-05:00"),
        # Sunday evening and Monday before the open: Friday's.
        (_at(timezone.utc, 2026, 12, 20, 23, 30), "2026-12-18T16:00:00-05:00"),
        (_at(timezone.utc, 2026, 12, 21, 13, 0), "2026-12-18T16:00:00-05:00"),
    ])
    def test_the_last_weekday_four_pm(self, instant, settled):
        assert last_settlement(instant).isoformat() == settled


def _config(tmp_path, tz="UTC"):
    return Config(
        db_path=tmp_path / "istota.db",
        workspace_path=tmp_path / "mount",
        browser=BrowserConfig(enabled=False, api_url="http://browser:9223"),
        users={"alice": UserConfig(timezone=tz)},
    )


@pytest.fixture
def quotes(monkeypatch):
    """Stand in for yfinance; the real fetch, phase and formatting code runs."""
    import istota.skills.markets as markets

    asked = {"futures": 0, "intraday": 0, "closes": []}

    def futures(symbols=None, *, since, now):
        asked["futures"] += 1
        return [MarketQuote("ES=F", "S&P 500 E-mini", 6000.0, 10.0, 0.17)]

    def intraday(symbols=None):
        asked["intraday"] += 1
        return [MarketQuote("^GSPC", "S&P 500", 6010.0, 5.0, 0.08)]

    def closes(symbols, session_date):
        asked["closes"].append(session_date)
        return [MarketQuote("^GSPC", "S&P 500", 6020.0, 20.0, 0.33, session_date=session_date)]

    monkeypatch.setattr(markets, "get_futures_quotes", futures)
    monkeypatch.setattr(markets, "get_index_quotes", intraday)
    monkeypatch.setattr(markets, "get_session_closes", closes)
    return asked


class TestTheMarketsSource:
    def _run(self, tmp_path, now, *, tz="UTC", user="alice"):
        import istota.briefings.sources.builtins as bi

        ctx = SourceContext(app_config=_config(tmp_path, tz), user_id=user, now=now)
        return bi.resolve_markets({}, ctx)

    @pytest.mark.parametrize("tz, now", [
        ("Europe/Warsaw", _at(WARSAW, 2026, 12, 14, 18, 0)),
        ("UTC", _at(timezone.utc, 2026, 12, 14, 14, 30)),
    ])
    def test_no_close_label_while_the_session_is_open(self, tmp_path, quotes, tz, now):
        gs = self._run(tmp_path, now, tz=tz)
        assert gs.ok
        assert "close" not in gs.text.lower()
        assert "Intraday (as of" in gs.text
        assert quotes["closes"] == []

    def test_a_european_morning_carries_the_previous_close_and_futures(self, tmp_path, quotes):
        gs = self._run(tmp_path, _at(WARSAW, 2026, 12, 15, 6, 0), tz="Europe/Warsaw")
        assert quotes["closes"] == [date(2026, 12, 14)]
        assert "Close (Mon 14 Dec)" in gs.text
        assert "Futures (as of 12:00am ET / 6:00am CET, change since Mon 4:00pm ET)" in gs.text

    def test_a_saturday_morning_in_europe_shows_fridays_close(self, tmp_path, quotes):
        gs = self._run(tmp_path, _at(WARSAW, 2026, 12, 19, 6, 0), tz="Europe/Warsaw")
        assert gs.ok
        assert "weekend" not in gs.provenance
        assert "Close (Fri 18 Dec)" in gs.text
        # Globex is shut on a Saturday, so no futures.
        assert quotes["futures"] == 0

    def test_a_holiday_shows_the_last_session_with_its_date(self, tmp_path, quotes):
        gs = self._run(tmp_path, _at(timezone.utc, 2026, 12, 25, 17, 0))
        assert "Close (Thu 24 Dec)" in gs.text

    def test_a_shared_block_and_a_reader_agree_at_one_instant(self, tmp_path, quotes):
        from istota.briefings.shared_blocks import SYSTEM_IDENTITY

        now = _at(timezone.utc, 2026, 12, 14, 14, 30, 55)
        shared = self._run(tmp_path, now, user=SYSTEM_IDENTITY)
        reader = self._run(tmp_path, now, tz="Europe/Warsaw")
        assert shared.provenance == reader.provenance == "intraday market data"
        assert "Intraday (as of 9:30am ET)" in shared.text
        assert "Intraday (as of 9:30am ET / 3:30pm CET)" in reader.text


def test_the_default_markets_block_never_fires_mid_session():
    """Its two slots (in the default UTC zone) fall before the open and after the close."""
    from croniter import croniter

    from istota.config import DEFAULT_SHARED_BLOCKS

    block = next(b for b in DEFAULT_SHARED_BLOCKS if b["name"] == "markets-summary")
    for start in (datetime(2026, 1, 5, tzinfo=timezone.utc), datetime(2026, 7, 6, tzinfo=timezone.utc)):
        fires = croniter(block["cron"], start)
        phases = {session_at(fires.get_next(datetime)).phase for _ in range(10)}
        assert phases == {"pre_open", "closed"}
