"""Exchange rates: NBP and ECB parsing, the store, the price file and the include.

No test reaches the network: httpx is mocked with `httpx.MockTransport`, and
lookups read rates inserted straight into `money_fx_rates`.
"""

import io
import json
import logging
import zipfile
from datetime import date
from decimal import Decimal
from unittest.mock import patch

import httpx
import pytest
from click.testing import CliRunner

from istota.money import config_store, db
from istota.money.cli import cli
from istota.money.core import fx
from istota.money.core.fx import FxFetchError, FxRate, FxRateUnavailable
from istota.money.core.tax import TaxConfig, query_se_income

# NBP's table A answer for USD, 2026-12-10..18 (12th and 13th are a weekend).
NBP_USD_RATES = [
    ("240/A/NBP/2026", "2026-12-10", "3.6402"),
    ("241/A/NBP/2026", "2026-12-11", "3.6378"),
    ("242/A/NBP/2026", "2026-12-14", "3.6291"),
    ("243/A/NBP/2026", "2026-12-15", "3.6250"),
    ("244/A/NBP/2026", "2026-12-16", "3.6310"),
    ("245/A/NBP/2026", "2026-12-17", "3.6205"),
    ("246/A/NBP/2026", "2026-12-18", "3.6120"),
]


def _nbp_text(code="USD", rates=NBP_USD_RATES):
    """The answer as NBP writes it, `mid` as bare JSON digits."""
    body = ",".join(
        f'{{"no":"{no}","effectiveDate":"{day}","mid":{mid}}}' for no, day, mid in rates
    )
    return f'{{"table":"A","currency":"dolar amerykański","code":"{code}","rates":[{body}]}}'


NBP_USD = json.loads(_nbp_text(), parse_float=Decimal)

# The ECB's history file: a column per currency, a row per day, newest first,
# `N/A` for a day a currency has no rate, and a trailing comma on every line.
ECB_CSV = (
    "Date,USD,CHF,PLN,BGN,\n"
    "2026-12-18,1.0704,0.9293,4.4383,N/A,\n"
    "2026-12-17,1.0711,0.9302,4.4565,N/A,\n"
    "2026-12-16,1.0704,0.9326,4.4683,N/A,\n"
)


def _ecb_zip(text=ECB_CSV, name="eurofxref-hist.csv"):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(name, text)
    return out.getvalue()


def _both_handler(calls=None, *, ecb=None, nbp=None):
    """The ECB's file on its own host, NBP's API on the other."""
    def handler(request):
        if request.url.host == "www.ecb.europa.eu":
            if calls is not None:
                calls.append(str(request.url))
            return ecb(request) if ecb else httpx.Response(200, content=_ecb_zip())
        return (nbp or _nbp_handler(calls))(request)
    return handler


def _client(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


def _no_network(request):
    raise AssertionError(f"unexpected request to {request.url}")


def _nbp_handler(calls=None):
    def handler(request):
        if calls is not None:
            calls.append(str(request.url))
        parts = request.url.path.strip("/").split("/")
        code = parts[4].upper()
        start, end = date.fromisoformat(parts[5]), date.fromisoformat(parts[6])
        if code != "USD":
            return httpx.Response(404, text="404 NotFound - Not Found - Brak danych")
        rates = [r for r in NBP_USD_RATES if start <= date.fromisoformat(r[1]) <= end]
        if not rates:
            return httpx.Response(404, text="404 NotFound - Not Found - Brak danych")
        return httpx.Response(200, text=_nbp_text(rates=rates),
                              headers={"content-type": "application/json"})
    return handler


@pytest.fixture
def conn(tmp_path):
    path = tmp_path / "money.db"
    db.init_db(path)
    with db.get_db(path) as connection:
        yield connection


def _insert(conn, source, base, quote, day, rate, ref="x"):
    conn.execute(
        "INSERT INTO money_fx_rates (source, base, quote, rate_date, rate, ref, fetched_at) "
        "VALUES (?, ?, ?, ?, ?, ?, '2026-12-19T00:00:00Z')",
        (source, base, quote, day, rate, ref),
    )


class TestParsers:
    def test_nbp_keeps_the_published_digits_and_table_numbers(self):
        rates = fx.parse_nbp(NBP_USD, "USD")
        assert len(rates) == 7
        assert rates[-1] == FxRate("NBP", "USD", "PLN", date(2026, 12, 18),
                                   Decimal("3.6120"), "246/A/NBP/2026")
        assert str(rates[-1].rate) == "3.6120"

    def test_nbp_refuses_an_answer_for_another_currency(self):
        with pytest.raises(FxFetchError, match="another currency"):
            fx.parse_nbp(NBP_USD, "EUR")

    def test_nbp_refuses_a_rate_without_a_table_number(self):
        bad = {**NBP_USD, "rates": [{"no": "", "effectiveDate": "2026-12-10", "mid": Decimal("3.6")}]}
        with pytest.raises(FxFetchError, match="table A number"):
            fx.parse_nbp(bad, "USD")

    def test_ecb_is_stored_as_published_foreign_units_per_euro(self):
        rates = fx.parse_ecb(_ecb_zip(), ["CHF"])
        assert rates[-1] == FxRate("ECB", "EUR", "CHF", date(2026, 12, 18), Decimal("0.9293"),
                                   "ECB EXR D.CHF.EUR.SP00.A")
        assert [r.rate_date.day for r in rates] == [16, 17, 18]

    def test_ecb_leaves_out_a_day_or_a_currency_with_no_rate(self):
        assert fx.parse_ecb(_ecb_zip(), ["BGN", "TWD"]) == []

    @pytest.mark.parametrize("data", [
        b"<html>not a zip</html>",
        _ecb_zip("a,b\n1,2\n"),
        _ecb_zip("Date,USD,\n2026-12-18,abc,\n"),
        _ecb_zip("Date,USD,\nsoon,1.07,\n"),
        _ecb_zip(name="other.csv"),
    ], ids=["not-a-zip", "no-date-column", "bad-rate", "bad-day", "no-history-file"])
    def test_ecb_refuses_a_file_that_is_not_its_history(self, data):
        with pytest.raises(FxFetchError):
            fx.parse_ecb(data, ["USD"])

    def test_ecb_refuses_a_file_that_unpacks_too_large(self, monkeypatch):
        monkeypatch.setattr(fx, "_MAX_ECB_CSV_BYTES", 50)
        with pytest.raises(FxFetchError, match="too large"):
            fx.parse_ecb(_ecb_zip(), ["USD"])


class TestFetch:
    def test_nbp_through_the_api(self):
        rates = fx.fetch_rates("NBP", ["USD"], date(2026, 12, 10), date(2026, 12, 18),
                               client=_client(_nbp_handler()))
        assert [r.rate_date.day for r in rates] == [10, 11, 14, 15, 16, 17, 18]

    def test_a_404_is_an_empty_range_not_an_error(self):
        assert fx.fetch_rates("NBP", ["CHF"], date(2026, 12, 10), date(2026, 12, 18),
                              client=_client(_nbp_handler())) == []

    def test_nbp_asks_at_most_93_days_a_request(self):
        calls: list[str] = []
        fx.fetch_rates("NBP", ["USD"], date(2026, 1, 1), date(2026, 6, 30),
                       client=_client(_nbp_handler(calls)))
        assert len(calls) == 2
        assert "/2026-01-01/2026-04-03/" in calls[0]
        assert "/2026-04-04/2026-06-30/" in calls[1]

    def test_ecb_is_one_request_naming_no_currency(self):
        calls = []
        rates = fx.fetch_rates("ECB", ["CHF", "USD"], date(2026, 12, 17), date(2026, 12, 18),
                               client=_client(_both_handler(calls)))
        assert calls == ["https://www.ecb.europa.eu/stats/eurofxref/eurofxref-hist.zip"]
        assert sorted((r.quote, r.rate_date.day) for r in rates) == [
            ("CHF", 17), ("CHF", 18), ("USD", 17), ("USD", 18),
        ]

    def test_a_missing_ecb_file_is_an_error_not_an_empty_range(self):
        with pytest.raises(FxFetchError, match="404"):
            fx.fetch_rates("ECB", ["USD"], date(2026, 12, 17), date(2026, 12, 18),
                           client=_client(lambda request: httpx.Response(404)))

    @pytest.mark.parametrize("response", [
        httpx.Response(500, text="down"),
        httpx.Response(200, text="<html>not json</html>"),
    ])
    def test_a_failed_or_malformed_answer_raises(self, response):
        with pytest.raises(FxFetchError):
            fx.fetch_rates("NBP", ["USD"], date(2026, 12, 10), date(2026, 12, 18),
                           client=_client(lambda request: response))

    def test_a_timeout_raises_a_fetch_error(self):
        def handler(request):
            raise httpx.ConnectTimeout("slow", request=request)

        with pytest.raises(FxFetchError, match="ConnectTimeout"):
            fx.fetch_rates("NBP", ["USD"], date(2026, 12, 10), date(2026, 12, 18),
                           client=_client(handler))


class TestLookups:
    def test_a_monday_gets_fridays_table(self, conn):
        for day, rate in (("2026-12-10", "3.6402"), ("2026-12-11", "3.6378"),
                          ("2026-12-14", "3.6291")):
            _insert(conn, "NBP", "USD", "PLN", day, rate)
        found = fx.rate_before(conn, "NBP", "USD", "PLN", date(2026, 12, 14),
                               client=_client(_no_network))
        assert found.rate_date == date(2026, 12, 11)
        assert found.rate == Decimal("3.6378")
        on = fx.rate_on_or_before(conn, "NBP", "USD", "PLN", date(2026, 12, 14))
        assert on.rate_date == date(2026, 12, 14)

    def test_the_second_of_january_gets_decembers_last_table(self, conn):
        _insert(conn, "NBP", "USD", "PLN", "2026-12-30", "3.70")
        _insert(conn, "NBP", "USD", "PLN", "2026-12-31", "3.71")
        _insert(conn, "NBP", "USD", "PLN", "2027-01-04", "3.72")
        found = fx.rate_before(conn, "NBP", "USD", "PLN", date(2027, 1, 2),
                               client=_client(_no_network))
        assert found.rate_date == date(2026, 12, 31)

    def test_an_empty_window_is_fetched_and_stored_first(self, conn):
        found = fx.rate_before(conn, "NBP", "USD", "PLN", date(2026, 12, 14),
                               client=_client(_nbp_handler()))
        assert found.rate_date == date(2026, 12, 11)
        stored = fx.stored_rates(conn, source="NBP")
        assert [r.rate_date.day for r in stored] == [10, 11]

    def test_a_window_with_no_rate_after_the_fetch_is_unavailable(self, conn):
        with pytest.raises(FxRateUnavailable, match="table B"):
            fx.rate_before(conn, "NBP", "XAU", "PLN", date(2026, 12, 14),
                           client=_client(_nbp_handler()))

    def test_without_fetching_an_old_rate_is_answered_as_it_is(self, conn):
        _insert(conn, "NBP", "USD", "PLN", "2026-10-01", "3.80")
        found = fx.rate_before(conn, "NBP", "USD", "PLN", date(2026, 12, 14), fetch=False)
        assert found.rate_date == date(2026, 10, 1)

    def test_a_newer_table_than_the_stored_one_is_fetched(self, conn):
        """Art. 31a: the last working day before, not the last one stored."""
        _insert(conn, "NBP", "USD", "PLN", "2026-12-14", "3.6291")
        calls: list[str] = []
        found = fx.rate_before(conn, "NBP", "USD", "PLN", date(2026, 12, 18),
                               client=_client(_nbp_handler(calls)))
        assert found.rate_date == date(2026, 12, 17)
        assert found.ref == "245/A/NBP/2026"
        assert len(calls) == 1 and "/2026-12-15/2026-12-17/" in calls[0]

    def test_a_monday_with_fridays_table_stored_asks_for_nothing(self, conn):
        _insert(conn, "NBP", "USD", "PLN", "2026-12-11", "3.6378")
        found = fx.rate_before(conn, "NBP", "USD", "PLN", date(2026, 12, 14),
                               client=_client(_no_network))
        assert found.rate_date == date(2026, 12, 11)

    def test_a_source_with_nothing_newer_leaves_the_stored_rate(self, conn):
        _insert(conn, "NBP", "USD", "PLN", "2026-12-14", "3.6291")
        found = fx.rate_before(conn, "NBP", "USD", "PLN", date(2026, 12, 18),
                               client=_client(lambda request: httpx.Response(404)))
        assert found.rate_date == date(2026, 12, 14)

    def test_a_failed_fetch_for_a_newer_table_is_unavailable(self, conn):
        """Whether a newer table exists is unknown, so the stored one is not assumed."""
        _insert(conn, "NBP", "USD", "PLN", "2026-12-14", "3.6291")
        with pytest.raises(FxRateUnavailable, match="HTTP 503"):
            fx.rate_before(conn, "NBP", "USD", "PLN", date(2026, 12, 18),
                           client=_client(lambda request: httpx.Response(503)))


    def test_a_holiday_a_sync_has_asked_about_hides_no_newer_table(self, conn):
        """A weekday with no table: only a sync that covered it says so."""
        _insert(conn, "NBP", "USD", "PLN", "2026-12-23", "3.6291")
        day = date(2026, 12, 28)
        assert fx.stored_rate_before(conn, "NBP", "USD", "PLN", day) is None
        conn.execute(
            "INSERT INTO money_fx_coverage VALUES ('NBP', 'USD', 'PLN', '2026-12-01', '2026-12-28')"
        )
        assert fx.stored_rate_before(conn, "NBP", "USD", "PLN", day).rate_date == date(2026, 12, 23)


class TestStore:
    def test_a_conflicting_refetch_is_logged_and_the_stored_rate_stays(self, conn, caplog):
        first = FxRate("NBP", "USD", "PLN", date(2026, 12, 18), Decimal("3.6120"), "246/A/NBP/2026")
        assert fx.store_rates(conn, [first]) == ([first], [])
        changed = FxRate("NBP", "USD", "PLN", date(2026, 12, 18), Decimal("3.7000"), "246/A/NBP/2026")
        with caplog.at_level(logging.WARNING, logger="istota.money.core.fx"):
            inserted, conflicts = fx.store_rates(conn, [changed])
        assert inserted == []
        assert conflicts[0]["stored"] == "3.6120"
        assert "fx_rate_conflict" in caplog.text
        assert fx.stored_rates(conn)[0].rate == Decimal("3.6120")

    def test_sync_reports_a_failure_and_goes_on(self, conn):
        def handler(request):
            if "/chf/" in request.url.path:
                return httpx.Response(503, text="busy")
            return _nbp_handler()(request)

        result = fx.sync_rates(conn, {"NBP": ["CHF", "USD"]}, date(2026, 12, 18),
                               client=_client(handler))
        assert [e["currency"] for e in result.errors] == ["CHF"]
        assert "HTTP 503" in result.errors[0]["error"]
        assert len(result.stored) == 7

    def test_a_second_sync_asks_only_for_the_days_after_the_newest(self, conn):
        fx.sync_rates(conn, {"NBP": ["USD"]}, date(2026, 12, 18), client=_client(_nbp_handler()))
        calls: list[str] = []
        result = fx.sync_rates(conn, {"NBP": ["USD"]}, date(2026, 12, 18),
                               client=_client(_nbp_handler(calls)))
        assert calls == [] and result.stored == []


    def test_an_ecb_sync_is_one_request_whatever_the_currencies(self, conn):
        calls = []
        result = fx.sync_rates(conn, {"ECB": ["CHF", "PLN", "USD"]}, date(2026, 12, 18),
                               client=_client(_both_handler(calls)))
        assert len(calls) == 1 and len(result.stored) == 9 and result.errors == []
        fx.sync_rates(conn, {"ECB": ["CHF", "PLN", "USD"]}, date(2026, 12, 18),
                      client=_client(_both_handler(calls)))
        assert len(calls) == 1

    def test_a_failed_ecb_request_names_each_currency_it_cost(self, conn):
        result = fx.sync_rates(conn, {"ECB": ["CHF", "USD"]}, date(2026, 12, 18),
                               client=_client(lambda request: httpx.Response(503)))
        assert [e["currency"] for e in result.errors] == ["CHF", "USD"]
        assert fx.stored_rates(conn) == []


def _daily_handler(calls=None, *, quiet_from=date(2027, 1, 1)):
    """NBP answering every weekday: the month times 100 plus the day, as a rate."""
    from datetime import timedelta

    def handler(request):
        parts = request.url.path.strip("/").split("/")
        start, end = date.fromisoformat(parts[5]), date.fromisoformat(parts[6])
        if calls is not None:
            calls.append((parts[4].upper(), start, end))
        rates, day = [], start
        while day <= min(end, quiet_from - timedelta(days=1)):
            if day.weekday() < 5:
                number = day.timetuple().tm_yday
                rates.append((f"{number}/A/NBP/{day.year}", day.isoformat(),
                              f"{day.month}.{day.day:02d}"))
            day += timedelta(days=1)
        if not rates:
            return httpx.Response(404)
        return httpx.Response(200, text=_nbp_text(code=parts[4].upper(), rates=rates))
    return handler


def _missing_weekdays(conn, start, end):
    from datetime import timedelta

    stored = {r.rate_date for r in fx.stored_rates(conn, source="NBP")}
    days = [start + timedelta(days=n) for n in range((end - start).days + 1)]
    return [day for day in days if day.weekday() < 5 and day not in stored]


class TestSyncLeavesNoGap:
    """ISSUE-1346: stored rates alone do not say which days were fetched."""

    TODAY = date(2026, 12, 18)

    def _sync(self, conn, today=TODAY, calls=None, **kwargs):
        return fx.sync_rates(conn, {"NBP": ["USD"]}, today,
                             client=_client(_daily_handler(calls)), **kwargs)

    def test_an_explicit_backfill_fetches_older_days_than_the_stored_ones(self, conn):
        self._sync(conn)
        self._sync(conn, backfill_days=120)
        assert _missing_weekdays(conn, date(2026, 8, 20), self.TODAY) == []

    def test_a_short_backfill_after_a_lapse_leaves_no_gap(self, conn):
        self._sync(conn, today=date(2026, 11, 2))
        self._sync(conn, backfill_days=3)
        assert _missing_weekdays(conn, date(2026, 11, 2), self.TODAY) == []

    def test_an_invoice_for_older_work_does_not_leave_the_months_after_it_empty(self, conn):
        self._sync(conn)
        fx.rate_before(conn, "NBP", "USD", "PLN", date(2026, 3, 20),
                       client=_client(_daily_handler()))
        assert _missing_weekdays(conn, date(2026, 3, 20), self.TODAY)
        self._sync(conn)
        assert _missing_weekdays(conn, date(2026, 3, 20), self.TODAY) == []
        calls = []
        self._sync(conn, calls=calls)
        assert calls == []

    def test_a_lapse_before_an_invoice_is_filled(self, conn):
        self._sync(conn, today=date(2026, 11, 18))
        fx.rate_before(conn, "NBP", "USD", "PLN", self.TODAY, client=_client(_daily_handler()))
        assert _missing_weekdays(conn, date(2026, 11, 18), self.TODAY)
        self._sync(conn)
        assert _missing_weekdays(conn, date(2026, 11, 18), self.TODAY) == []

    def test_rates_stored_before_the_range_was_recorded_are_fetched_again(self, conn):
        for day in ("2026-10-01", "2026-12-17"):
            _insert(conn, "NBP", "USD", "PLN", day, f"{int(day[5:7])}.{day[8:]}")
        assert self._sync(conn).conflicts == []
        assert _missing_weekdays(conn, date(2026, 10, 1), self.TODAY) == []

    def test_a_day_with_no_table_yet_is_asked_for_again(self, conn):
        fx.sync_rates(conn, {"NBP": ["USD"]}, self.TODAY,
                      client=_client(_daily_handler(quiet_from=self.TODAY)))
        calls = []
        self._sync(conn, calls=calls)
        assert calls == [("USD", self.TODAY, self.TODAY)]

    def test_a_failed_fetch_is_not_recorded_as_covered(self, conn):
        self._sync(conn, today=date(2026, 11, 18))
        fx.sync_rates(conn, {"NBP": ["USD"]}, self.TODAY,
                      client=_client(lambda request: httpx.Response(503)))
        self._sync(conn)
        assert _missing_weekdays(conn, date(2026, 11, 18), self.TODAY) == []

    def test_the_range_reaches_back_a_year_at_most(self, conn):
        calls = []
        self._sync(conn, calls=calls, needed_from={"USD": date(2020, 1, 1)})
        assert calls[0][1] == date(2025, 12, 17)
        calls.clear()
        self._sync(conn, calls=calls, needed_from={"USD": date(2020, 1, 1)})
        assert calls == []

    def test_no_request_is_made_with_the_database_locked(self, conn, tmp_path):
        """ISSUE-1347: a slow source held the write lock across the next request."""
        import sqlite3

        answer = _daily_handler()

        def handler(request):
            other = sqlite3.connect(tmp_path / "money.db", timeout=0)
            other.execute("BEGIN IMMEDIATE")
            other.close()
            return answer(request)

        result = fx.sync_rates(conn, {"NBP": ["CHF", "USD"]}, self.TODAY, client=_client(handler))
        assert {r.base for r in result.stored} == {"CHF", "USD"}


class TestWhichSource:
    BOTH = ["ECB", "NBP"]

    @pytest.mark.parametrize("needs, source", [
        ([("USD", {"EUR"})], "ECB"),
        ([("USD", {"CAD", "PLN"})], "ECB"),
        ([("PLN", {"USD"})], "NBP"),
        # One price file serves the folder, so one zloty ledger decides for all.
        ([("USD", {"CAD"}), ("PLN", {"USD"})], "NBP"),
        # NBP publishes the hryvnia and the ECB does not.
        ([("USD", {"CAD", "UAH"})], "NBP"),
        # Neither does this one, so nothing is gained by leaving the ECB.
        ([("USD", {"TWD"})], "ECB"),
        # A zloty ledger holding only zloty converts nothing.
        ([("USD", {"CAD"}), ("PLN", set())], "ECB"),
    ])
    def test_with_both_named(self, needs, source):
        needs = [(operating, frozenset(held)) for operating, held in needs]
        assert fx.ledger_source(self.BOTH, needs) == source
        assert fx.ledger_source(["NBP", "ECB"], needs) == source

    def test_one_named_serves_everything(self):
        assert fx.ledger_source(["NBP"], [("USD", frozenset({"EUR"}))]) == "NBP"
        assert fx.ledger_source(["ECB"], [("PLN", frozenset({"USD"}))]) == "ECB"
        assert fx.ledger_source([], [("USD", frozenset({"EUR"}))]) is None


class TestWhichCurrencies:
    def test_each_ledger_takes_its_folders_source(self):
        assert fx.currencies_to_fetch(["NBP", "ECB"], [
            ("NBP", "PLN", frozenset({"EUR"})), ("ECB", "USD", frozenset({"CHF"})),
        ]) == {"NBP": ["EUR"], "ECB": ["CHF", "USD"]}

    def test_a_single_currency_ledger_and_an_empty_setting_need_nothing(self):
        assert fx.currencies_to_fetch(["NBP"], [("NBP", "USD", frozenset())]) == {}
        assert fx.currencies_to_fetch([], [(None, "USD", frozenset({"PLN"}))]) == {}


USD_LEDGER_WITH_PLN = """option "operating_currency" "USD"

2026-01-01 open Assets:PKO PLN
2026-01-01 open Income:Consulting

2026-12-15 * "Client" "Invoice"
  Assets:PKO          3612.00 PLN
  Income:Consulting  -3612.00 PLN
"""

TICKER_LEDGER = """option "operating_currency" "USD"

2026-01-01 open Assets:Brokerage
2026-01-01 open Assets:Cash USD

2026-03-02 * "Buy"
  Assets:Brokerage  10 VTI {200 USD}
  Assets:Cash      -2000 USD
"""


class TestLedgerCurrencies:
    def test_the_operating_currency_and_held_iso_codes(self, tmp_path):
        ledger = tmp_path / "main.beancount"
        ledger.write_text(USD_LEDGER_WITH_PLN)
        from istota.money.core.ledger import foreign_currencies, ledger_currencies

        assert ledger_currencies(ledger) == ("USD", frozenset({"PLN"}))
        assert foreign_currencies(ledger) == frozenset({"PLN"})

    def test_a_ticker_is_not_a_foreign_currency(self, tmp_path):
        ledger = tmp_path / "main.beancount"
        ledger.write_text(TICKER_LEDGER)
        from istota.money.core.ledger import foreign_currencies

        assert foreign_currencies(ledger) == frozenset()


class TestPriceFile:
    def _rates(self):
        return fx.parse_nbp(NBP_USD, "USD")

    def test_written_once_per_rate_and_idempotent(self, tmp_path):
        rates = self._rates()
        assert fx.write_price_file(tmp_path, rates[:3]) == {"written": 3, "prices": 3}
        assert fx.write_price_file(tmp_path, rates) == {"written": 4, "prices": 7}
        text = (tmp_path / fx.PRICE_FILE_NAME).read_text()
        assert fx.write_price_file(tmp_path, rates) == {"written": 0, "prices": 7}
        assert (tmp_path / fx.PRICE_FILE_NAME).read_text() == text
        assert text.count("price USD") == 7
        assert '2026-12-18 price USD 3.6120 PLN\n  source: "NBP"\n  ref: "246/A/NBP/2026"' in text

    def test_ecb_rows_are_written_per_euro(self, tmp_path):
        fx.write_price_file(tmp_path, fx.parse_ecb(_ecb_zip(), ["CHF"]))
        assert "2026-12-17 price EUR 0.9302 CHF" in (tmp_path / fx.PRICE_FILE_NAME).read_text()

    def test_no_file_without_a_rate(self, tmp_path):
        assert fx.write_price_file(tmp_path, []) == {"written": 0, "prices": 0}
        assert not (tmp_path / fx.PRICE_FILE_NAME).exists()

    def test_a_link_at_the_price_files_name_is_refused(self, tmp_path):
        outside = tmp_path / "outside.txt"
        outside.write_text("")
        folder = tmp_path / "ledgers"
        folder.mkdir()
        (folder / fx.PRICE_FILE_NAME).symlink_to(outside)
        with pytest.raises(OSError):
            fx.write_price_file(folder, self._rates())
        assert outside.read_text() == ""

    def test_the_include_waits_for_a_price(self, tmp_path):
        ledger = tmp_path / "main.beancount"
        ledger.write_text(USD_LEDGER_WITH_PLN)
        assert fx.add_include(ledger)["added"] is False
        assert fx.INCLUDE_LINE not in ledger.read_text()

    def test_the_include_is_added_once(self, tmp_path):
        ledger = tmp_path / "main.beancount"
        ledger.write_text(USD_LEDGER_WITH_PLN)
        fx.write_price_file(tmp_path, self._rates())
        assert fx.add_include(ledger) == {"added": True}
        assert fx.add_include(ledger) == {"added": False}
        assert ledger.read_text().count(fx.INCLUDE_LINE) == 1


USD_LEDGER_WITH_CHF = """option "operating_currency" "USD"

2026-01-01 open Assets:Wise
2026-01-01 open Equity:Opening

2026-12-01 * "Opening"
  Assets:Wise       1000.00 CHF
  Equity:Opening   -1000.00 CHF
"""


class TestCrossRates:
    def _nbp(self):
        return [
            FxRate("NBP", "CHF", "PLN", date(2026, 12, 18), Decimal("4.0471"), "246/A/NBP/2026"),
            FxRate("NBP", "USD", "PLN", date(2026, 12, 18), Decimal("3.6120"), "246/A/NBP/2026"),
            FxRate("NBP", "CHF", "PLN", date(2026, 12, 17), Decimal("4.0500"), "245/A/NBP/2026"),
        ]

    def test_chf_in_usd_is_chf_pln_over_usd_pln_from_one_table(self, tmp_path):
        fx.write_price_file(tmp_path, self._nbp(), pairs={("CHF", "USD")})
        text = (tmp_path / fx.PRICE_FILE_NAME).read_text()
        expected = (Decimal("4.0471") / Decimal("3.6120")).quantize(Decimal("0.000001"))
        assert expected == Decimal("1.120460")
        assert (
            f'2026-12-18 price CHF {expected} USD\n'
            '  source: "NBP cross"\n'
            '  ref: "CHF 246/A/NBP/2026; USD 246/A/NBP/2026"'
        ) in text
        # The 17th has no USD rate, so no cross rate for it.
        assert text.count('source: "NBP cross"') == 1

    def test_rounding_is_half_up_at_six_places(self):
        rates = [
            FxRate("NBP", "AAA", "PLN", date(2026, 12, 18), Decimal("1.0000005"), "t"),
            FxRate("NBP", "BBB", "PLN", date(2026, 12, 18), Decimal("1"), "t"),
        ]
        derived = fx.cross_rates(rates, {("AAA", "BBB")})
        assert [r.rate for r in derived] == [Decimal("1.000001")]

    def test_a_pair_with_the_home_currency_needs_no_derived_rate(self):
        assert fx.cross_rates(self._nbp(), {("USD", "PLN"), ("PLN", "USD")}) == []

    def test_ecb_crosses_through_the_euro(self):
        rates = [
            FxRate("ECB", "EUR", "CHF", date(2026, 12, 18), Decimal("0.9398"), "ECB EXR D.CHF.EUR.SP00.A"),
            FxRate("ECB", "EUR", "USD", date(2026, 12, 18), Decimal("1.0512"), "ECB EXR D.USD.EUR.SP00.A"),
        ]
        [derived] = fx.cross_rates(rates, {("CHF", "USD")})
        assert derived.source == "ECB cross"
        assert derived.rate == (Decimal("1.0512") / Decimal("0.9398")).quantize(Decimal("0.000001"))

    def test_the_price_file_stays_idempotent_with_cross_rates(self, tmp_path):
        assert fx.write_price_file(tmp_path, self._nbp(), pairs={("CHF", "USD")})["written"] == 4
        assert fx.write_price_file(tmp_path, self._nbp(), pairs={("CHF", "USD")})["written"] == 0

    def test_run_sync_writes_the_cross_rate_a_usd_ledger_holding_chf_needs(self, conn, tmp_path):
        ledger = tmp_path / "main.beancount"
        ledger.write_text(USD_LEDGER_WITH_CHF)
        for rate in self._nbp():
            _insert(conn, rate.source, rate.base, rate.quote, rate.rate_date.isoformat(),
                    str(rate.rate), rate.ref)
        out = fx.run_sync(conn, ledgers=[{"name": "main", "path": ledger}], fx_sources=("NBP",),
                          import_accounts=[], today=date(2026, 12, 18),
                          client=_client(lambda request: httpx.Response(404)))
        assert out["includes"] == [{"ledger": "main", "added": True}]
        assert "price CHF 1.120460 USD" in (tmp_path / fx.PRICE_FILE_NAME).read_text()


class TestSwitchingSource:
    """The price file moves to one source, and never holds two for a day."""

    PAIRS = {("CHF", "USD")}

    def _nbp(self, days=(15, 16, 17, 18)):
        return [
            FxRate("NBP", code, "PLN", date(2026, 12, day), Decimal(rate), f"{day}/A/NBP/2026")
            for day in days for code, rate in (("CHF", "4.0471"), ("USD", "3.6120"))
        ]

    def _ecb(self, codes=("CHF", "USD")):
        return fx.parse_ecb(_ecb_zip(), list(codes))

    def _entries(self, folder):
        text = (folder / fx.PRICE_FILE_NAME).read_text()
        return {(day, source.split()[0]) for day, _b, _q, source in fx._price_keys(text)}

    def test_the_new_source_replaces_the_old_from_its_first_day(self, tmp_path):
        fx.write_price_file(tmp_path, self._nbp(), pairs=self.PAIRS)
        path = tmp_path / fx.PRICE_FILE_NAME
        path.write_text(path.read_text() + "\n; a note of mine\n2026-12-17 price VTI 200 USD\n")
        out = fx.write_price_file(tmp_path, self._ecb(), pairs=self.PAIRS)
        assert out["replaced"] == 9
        # The ECB's first stored day is the 16th, so the 15th keeps NBP's rate.
        assert self._entries(tmp_path) == {
            ("2026-12-15", "NBP"), ("2026-12-16", "ECB"), ("2026-12-17", "ECB"),
            ("2026-12-18", "ECB"),
        }
        text = path.read_text()
        assert "; a note of mine" in text and "2026-12-17 price VTI 200 USD" in text
        assert fx.write_price_file(tmp_path, self._ecb(), pairs=self.PAIRS)["written"] == 0
        assert path.read_text() == text

    def test_nothing_moves_until_the_new_source_serves_every_pair(self, tmp_path):
        fx.write_price_file(tmp_path, self._nbp(), pairs=self.PAIRS)
        before = (tmp_path / fx.PRICE_FILE_NAME).read_text()
        for rates in ([], self._ecb(["USD"])):
            assert fx.write_price_file(tmp_path, rates, pairs=self.PAIRS)["written"] == 0
            assert (tmp_path / fx.PRICE_FILE_NAME).read_text() == before

    def test_a_currency_the_ecb_never_publishes_does_not_hold_the_rest_back(self, tmp_path):
        """`fx_sources = ["ECB"]` over a file NBP wrote for a ledger holding UAH too."""
        pairs = self.PAIRS | {("UAH", "USD")}
        uah = [FxRate("NBP", "UAH", "PLN", date(2026, 12, 18), Decimal("0.0851"), "t")]
        fx.write_price_file(tmp_path, self._nbp() + uah, pairs=pairs)
        assert fx.write_price_file(tmp_path, self._ecb(), pairs=pairs)["written"] > 0
        assert ("2026-12-18", "NBP") not in self._entries(tmp_path)

    def test_a_usd_ledger_moves_from_nbp_to_the_ecb(self, conn, tmp_path):
        from istota.money.core.ledger import run_bean_check, run_bean_query

        ledger = tmp_path / "main.beancount"
        ledger.write_text(USD_LEDGER_WITH_PLN.replace("2026-12-15 *", "2026-12-17 *"))
        ledgers = [{"name": "main", "path": ledger}]

        def sync(sources):
            return fx.run_sync(conn, ledgers=ledgers, fx_sources=sources, import_accounts=[],
                               today=date(2026, 12, 18), client=_client(_both_handler()))

        assert sync(("NBP",))["currencies"] == {"NBP": ["USD"]}
        assert sync(("ECB", "NBP"))["currencies"] == {"ECB": ["PLN", "USD"]}
        rows = run_bean_query(
            ledger, "SELECT convert(position, 'USD', date) AS usd WHERE account = 'Assets:PKO'",
        )
        # 3612 PLN at the ECB's 1.0711 / 4.4565; NBP's 3.6205 would give 997.65.
        assert "868.1" in str(rows), rows
        ok, errors = run_bean_check(ledger)
        assert ok, errors
        # NBP's rates stay in the store.
        assert fx.stored_rates(conn, source="NBP")

    def test_a_link_at_the_name_is_refused_on_a_switch_too(self, tmp_path):
        real = tmp_path / "elsewhere"
        real.mkdir()
        fx.write_price_file(real, self._nbp(), pairs=self.PAIRS)
        folder = tmp_path / "ledgers"
        folder.mkdir()
        (folder / fx.PRICE_FILE_NAME).symlink_to(real / fx.PRICE_FILE_NAME)
        with pytest.raises(OSError):
            fx.write_price_file(folder, self._ecb(), pairs=self.PAIRS)
        assert self._entries(real) == {(f"2026-12-{d}", "NBP") for d in (15, 16, 17, 18)}


class TestInversePrice:
    def test_a_usd_ledger_converts_pln_through_price_usd_in_pln(self, tmp_path):
        """Only `price USD x PLN` lines; beancount's price map serves PLN -> USD."""
        ledger = tmp_path / "main.beancount"
        ledger.write_text(USD_LEDGER_WITH_PLN)
        fx.write_price_file(tmp_path, [
            FxRate("NBP", "USD", "PLN", date(2026, 12, 14), Decimal("3.6120"), "242/A/NBP/2026"),
        ])
        assert fx.add_include(ledger)["added"] is True
        config = TaxConfig(tax_year=2026, se_income_accounts=["Income:Consulting"],
                           se_expense_accounts=[])
        assert query_se_income(ledger, config, 12) == pytest.approx(1000.0)


class TestRunSync:
    def test_fetches_writes_and_includes_for_a_ledger_holding_pln(self, conn, tmp_path):
        ledger = tmp_path / "main.beancount"
        ledger.write_text(USD_LEDGER_WITH_PLN)
        ledgers = [{"name": "main", "path": ledger}]
        out = fx.run_sync(conn, ledgers=ledgers, fx_sources=("NBP",), import_accounts=[],
                          today=date(2026, 12, 18), client=_client(_nbp_handler()))
        assert out["currencies"] == {"NBP": ["USD"]}
        assert out["stored"] == 7
        assert out["includes"] == [{"ledger": "main", "added": True}]
        again = fx.run_sync(conn, ledgers=ledgers, fx_sources=("NBP",), import_accounts=[],
                            today=date(2026, 12, 18), client=_client(_nbp_handler()))
        assert again["stored"] == 0 and again["includes"] == []
        assert again["price_files"][0]["written"] == 0
        assert ledger.read_text().count(fx.INCLUDE_LINE) == 1

    def test_an_older_posting_converts_at_its_own_dates_rate(self, conn, tmp_path):
        """ISSUE-1346: imported after the first sync, with an invoice's stray March rates."""
        ledger = tmp_path / "main.beancount"
        ledger.write_text(USD_LEDGER_WITH_PLN)

        def sync():
            return fx.run_sync(
                conn, ledgers=[{"name": "main", "path": ledger}], fx_sources=("NBP",),
                import_accounts=[], today=date(2026, 12, 18), client=_client(_daily_handler()),
            )

        sync()
        fx.rate_before(conn, "NBP", "USD", "PLN", date(2026, 3, 20),
                       client=_client(_daily_handler()))
        ledger.write_text(ledger.read_text() + (
            '\n2026-10-05 * "Shop"\n  Assets:PKO  -1005.00 PLN\n  Income:Consulting\n'
        ))
        sync()

        from istota.money.core.ledger import run_bean_query

        rows = run_bean_query(
            ledger, "SELECT convert(position, 'USD', date) AS usd WHERE date = 2026-10-05 "
                    "AND account = 'Assets:PKO'",
        )
        # 5 October's own rate is 10.05.
        assert "-100.0" in str(rows) and "USD" in str(rows), rows

    def test_the_first_sync_reaches_the_oldest_foreign_posting(self, conn, tmp_path):
        ledger = tmp_path / "main.beancount"
        ledger.write_text(
            USD_LEDGER_WITH_PLN.replace("2026-12-15 *", "2026-10-05 *")
            + '\n2026-02-02 * "Dollars only"\n  Income:Consulting  -5 USD\n  Income:Consulting\n'
        )
        calls = []
        fx.run_sync(conn, ledgers=[{"name": "main", "path": ledger}], fx_sources=("NBP",),
                    import_accounts=[], today=date(2026, 12, 18),
                    client=_client(_daily_handler(calls)))
        assert calls == [("USD", date(2026, 9, 25), date(2026, 12, 18))]

    def test_no_include_while_no_rate_came_back(self, conn, tmp_path):
        ledger = tmp_path / "main.beancount"
        ledger.write_text(USD_LEDGER_WITH_PLN)
        out = fx.run_sync(conn, ledgers=[{"name": "main", "path": ledger}], fx_sources=("NBP",),
                          import_accounts=[], today=date(2026, 12, 18),
                          client=_client(lambda request: httpx.Response(404)))
        assert out["includes"] == []
        assert not (tmp_path / fx.PRICE_FILE_NAME).exists()
        assert fx.INCLUDE_LINE not in ledger.read_text()

    def test_a_ledger_with_only_tickers_gets_nothing(self, conn, tmp_path):
        ledger = tmp_path / "main.beancount"
        ledger.write_text(TICKER_LEDGER)
        out = fx.run_sync(conn, ledgers=[{"name": "main", "path": ledger}], fx_sources=("NBP",),
                          import_accounts=[], today=date(2026, 12, 18), client=_client(_no_network))
        assert out["currencies"] == {} and out["includes"] == []
        assert not (tmp_path / fx.PRICE_FILE_NAME).exists()
        assert fx.INCLUDE_LINE not in ledger.read_text()

    @pytest.mark.parametrize("parent, child", [
        ("main", "main-2026"),  # the including ledger is discovered first
        ("books", "a-2026"),    # the included one is
    ])
    def test_a_ledger_and_the_ledger_it_includes_load_the_prices_once(
        self, conn, tmp_path, parent, child,
    ):
        from istota.money.core.ledger import run_bean_check

        (tmp_path / f"{child}.beancount").write_text(
            'option "operating_currency" "USD"\n\n'
            "2026-01-01 open Assets:Wise\n2026-01-01 open Equity:Opening\n\n"
            '2026-12-01 * "Opening"\n  Assets:Wise  100.00 EUR\n  Equity:Opening\n'
        )
        (tmp_path / f"{parent}.beancount").write_text(
            f'option "operating_currency" "USD"\ninclude "{child}.beancount"\n\n'
            '2026-12-02 * "Top-up"\n  Assets:Wise  50.00 EUR\n  Equity:Opening\n'
        )
        _insert(conn, "NBP", "USD", "PLN", "2026-12-18", "3.6120", "246/A/NBP/2026")
        _insert(conn, "NBP", "EUR", "PLN", "2026-12-18", "4.2200", "246/A/NBP/2026")
        ledgers = [{"name": name, "path": tmp_path / f"{name}.beancount"}
                   for name in sorted((parent, child))]

        out = fx.run_sync(conn, ledgers=ledgers, fx_sources=("NBP",), import_accounts=[],
                          today=date(2026, 12, 18), client=_client(lambda request: httpx.Response(404)))

        assert not any(entry.get("errors") for entry in out["includes"]), out["includes"]
        for name in (parent, child):
            ok, errors = run_bean_check(tmp_path / f"{name}.beancount")
            assert ok, errors
        again = fx.run_sync(conn, ledgers=ledgers, fx_sources=("NBP",), import_accounts=[],
                            today=date(2026, 12, 18), client=_client(lambda request: httpx.Response(404)))
        assert not any(entry.get("errors") for entry in again["includes"]), again["includes"]

    def test_a_ledger_included_by_one_that_loads_the_prices_is_left_alone(self, conn, tmp_path):
        """A new year file included by a ledger that already has the include."""
        from istota.money.core.ledger import run_bean_check

        child = tmp_path / "main-2027.beancount"
        child.write_text(
            'option "operating_currency" "USD"\n\n'
            "2026-01-01 open Assets:Wise\n2026-01-01 open Equity:Opening\n\n"
            '2026-12-01 * "Opening"\n  Assets:Wise  100.00 EUR\n  Equity:Opening\n'
        )
        parent = tmp_path / "main.beancount"
        parent.write_text(
            f'option "operating_currency" "USD"\n{fx.INCLUDE_LINE}\n'
            'include "main-2027.beancount"\n'
        )
        _insert(conn, "NBP", "USD", "PLN", "2026-12-18", "3.6120", "246/A/NBP/2026")
        _insert(conn, "NBP", "EUR", "PLN", "2026-12-18", "4.2200", "246/A/NBP/2026")
        ledgers = [{"name": "main", "path": parent}, {"name": "main-2027", "path": child}]

        out = fx.run_sync(conn, ledgers=ledgers, fx_sources=("NBP",), import_accounts=[],
                          today=date(2026, 12, 18), client=_client(lambda request: httpx.Response(404)))

        assert not any(entry.get("errors") for entry in out["includes"]), out["includes"]
        assert fx.INCLUDE_LINE not in child.read_text()
        ok, errors = run_bean_check(parent)
        assert ok, errors

    def test_an_import_account_in_pln_makes_its_ledger_need_rates(self, conn, tmp_path):
        ledger = tmp_path / "household.beancount"
        ledger.write_text('option "operating_currency" "USD"\n2026-01-01 open Assets:PKO\n')
        account = {"currency": "PLN", "enabled": True, "ledgers": {"household": "Assets:PKO"}}
        out = fx.run_sync(conn, ledgers=[{"name": "Household", "path": ledger}],
                          fx_sources=("NBP",), import_accounts=[account],
                          today=date(2026, 12, 18), client=_client(_nbp_handler()))
        assert out["currencies"] == {"NBP": ["USD"]}
        assert out["includes"] == [{"ledger": "Household", "added": True}]


_PL_INVOICING = (
    'accounting_path = "."\ninvoice_output = "invoices"\nnext_invoice_number = 1\n'
    'default_entity = "jdg"\n\n'
    '[companies.jdg]\nname = "JDG"\njurisdiction = "PL"\ncurrency = "PLN"\n\n'
    '[companies.llc]\nname = "LLC"\ncurrency = "USD"\n\n'
    '[clients.alpine]\nname = "Foundation"\ncurrency = "USD"\n\n'
    '[clients.home]\nname = "Home"\n\n'
    '[clients.swiss]\nname = "Swiss"\nentity = "llc"\ncurrency = "CHF"\n\n'
    '[services.dev]\ndisplay_name = "Development"\nrate = 150.0\n'
)

SINGLE_CURRENCY_LEDGER = 'option "operating_currency" "USD"\n2026-01-01 open Assets:Cash USD\n'


class TestPolishEntityCurrencies:
    def _config(self):
        import tomllib

        return config_store.invoicing_config_from_toml_dict(tomllib.loads(_PL_INVOICING))

    def test_a_pl_entity_needs_its_clients_and_import_accounts_currencies(self):
        accounts = [
            {"currency": "EUR", "enabled": True},
            {"currency": "GBP", "enabled": False},
            {"currency": "PLN", "enabled": True},
            {"currency": "", "enabled": True},
        ]
        # alpine bills USD; home falls back to the entity's PLN, which needs no
        # rate; swiss belongs to the entity with no jurisdiction.
        assert fx.pl_billing_currencies(self._config(), accounts) == frozenset({"EUR", "USD"})

    def test_no_pl_entity_needs_nothing(self):
        config = self._config()
        config.companies["jdg"].jurisdiction = ""
        assert fx.pl_billing_currencies(config, [{"currency": "EUR", "enabled": True}]) == frozenset()
        assert fx.pl_billing_currencies(None, []) == frozenset()

    def test_run_sync_fetches_them_from_nbp_with_no_ledger_needing_rates(self, conn, tmp_path):
        ledger = tmp_path / "main.beancount"
        ledger.write_text(SINGLE_CURRENCY_LEDGER)
        out = fx.run_sync(conn, ledgers=[{"name": "main", "path": ledger}], fx_sources=("NBP",),
                          import_accounts=[], today=date(2026, 12, 18),
                          entity_currencies=frozenset({"USD"}), client=_client(_nbp_handler()))
        assert out["currencies"] == {"NBP": ["USD"]}
        assert out["stored"] == 7
        assert out["includes"] == [] and out["price_files"] == []
        assert fx.INCLUDE_LINE not in ledger.read_text()

    def test_they_join_the_ledgers_own_nbp_currencies(self):
        sources = fx.currencies_to_fetch(["NBP"], [("NBP", "USD", frozenset({"PLN"}))],
                                         entity_currencies=frozenset({"CHF"}))
        assert sources == {"NBP": ["CHF", "USD"]}

    def test_a_dollar_ledger_beside_a_pl_entity_still_takes_the_ecb(self, conn, tmp_path):
        ledger = tmp_path / "main.beancount"
        ledger.write_text(USD_LEDGER_WITH_CHF)
        out = fx.run_sync(conn, ledgers=[{"name": "main", "path": ledger}],
                          fx_sources=("ECB", "NBP"), import_accounts=[], today=date(2026, 12, 18),
                          entity_currencies=frozenset({"USD"}), client=_client(_both_handler()))
        assert out["currencies"] == {"ECB": ["CHF", "USD"], "NBP": ["USD"]}
        assert "NBP" not in (tmp_path / fx.PRICE_FILE_NAME).read_text()

    def test_nothing_is_fetched_from_nbp_unless_the_operator_names_it(self):
        assert fx.currencies_to_fetch(["ECB"], [], entity_currencies=frozenset({"USD"})) == {}

    def test_fx_sync_reads_them_from_the_invoicing_config(self, tmp_path, monkeypatch):
        from tests.money.test_cli import _make_context, _seed_invoicing

        ledger = tmp_path / "main.beancount"
        ledger.write_text(SINGLE_CURRENCY_LEDGER)
        obj = _make_context(tmp_path, ledgers=[{"name": "default", "path": ledger}])
        obj.users["default"].fx_sources = ("NBP",)
        _seed_invoicing(obj.db_path, _PL_INVOICING)
        db.init_db(obj.db_path)
        monkeypatch.setattr(fx, "_client", lambda: _client(_nbp_handler()))
        result = CliRunner().invoke(cli, ["-u", "default", "fx", "sync"], obj=obj)
        assert result.exit_code == 0, result.output
        assert json.loads(result.output)["currencies"] == {"NBP": ["USD"]}


class TestPriceFileIsNotALedger:
    def test_discovery_skips_it(self, tmp_path):
        from istota.money.workspace import _discover_ledgers

        (tmp_path / "main.beancount").write_text("")
        (tmp_path / fx.PRICE_FILE_NAME).write_text("")
        assert [entry["name"] for entry in _discover_ledgers(tmp_path)] == ["main"]

    def test_no_ledger_may_take_its_name(self):
        from istota.money.ledger_files import validate_ledger_name

        with pytest.raises(ValueError, match="exchange-rate"):
            validate_ledger_name("fx-prices", [])


class TestConfig:
    def _load(self, tmp_path, body):
        from istota.config import load_config

        path = tmp_path / "config.toml"
        path.write_text(body)
        return load_config(path, apply_db_overlays=False)

    def test_both_by_default(self, tmp_path):
        assert self._load(tmp_path, "").money.fx_sources == ["ECB", "NBP"]

    def test_names_are_upper_cased_and_unknown_ones_dropped(self, tmp_path):
        config = self._load(tmp_path, '[money]\nfx_sources = ["ecb", "XYZ", "NBP", "ECB"]\n')
        assert config.money.fx_sources == ["ECB", "NBP"]

    def test_empty_turns_the_fetch_off(self, tmp_path):
        assert self._load(tmp_path, "[money]\nfx_sources = []\n").money.fx_sources == []


class TestJobSeeding:
    def test_a_non_usd_import_account_seeds_the_daily_job(self, tmp_path):
        from istota.money.cli import UserContext
        from istota.money.jobs import jobs_for_user

        db_path = tmp_path / "money.db"
        uctx = UserContext(data_dir=tmp_path, db_path=db_path)
        assert jobs_for_user(uctx, "alice") == []
        config_store.create_import_account(
            db_path, source="standard-csv", source_account="PKO", label="PKO",
            ledgers={"household": "Assets:PKO"}, currency="PLN",
        )
        assert [j["name"] for j in jobs_for_user(uctx, "alice")] == ["_module.money.run_scheduled"]

    def test_a_ledger_holding_a_foreign_currency_seeds_the_daily_job(self, tmp_path):
        from istota.money.cli import UserContext
        from istota.money.jobs import jobs_for_user

        ledger = tmp_path / "main.beancount"
        ledger.write_text(USD_LEDGER_WITH_CHF)
        ledgers = [{"name": "main", "path": ledger}]
        uctx = UserContext(data_dir=tmp_path, db_path=tmp_path / "money.db", ledgers=ledgers,
                           fx_sources=("NBP",))
        assert [j["name"] for j in jobs_for_user(uctx, "alice")] == ["_module.money.run_scheduled"]
        # With no source to fetch from, the job has nothing to do for it.
        off = UserContext(data_dir=tmp_path, db_path=tmp_path / "money.db", ledgers=ledgers)
        assert jobs_for_user(off, "alice") == []

    def test_a_ledger_holding_only_tickers_seeds_nothing(self, tmp_path):
        from istota.money.cli import UserContext
        from istota.money.jobs import jobs_for_user

        ledger = tmp_path / "main.beancount"
        ledger.write_text(TICKER_LEDGER)
        uctx = UserContext(data_dir=tmp_path, db_path=tmp_path / "money.db",
                           ledgers=[{"name": "main", "path": ledger}], fx_sources=("NBP",))
        assert jobs_for_user(uctx, "alice") == []


_INVOICING = (
    'accounting_path = "."\ninvoice_output = "invoices"\nnext_invoice_number = 1\n\n'
    '[company]\nname = "Test Co"\n\n'
    '[clients.acme]\nname = "Acme Corp"\nterms = 30\n\n'
    '[services.dev]\ndisplay_name = "Development"\nrate = 150.0\ntype = "hours"\n'
    'income_account = "Income:Dev"\n'
)


class TestRunScheduled:
    @pytest.fixture
    def ctx(self, tmp_path):
        from tests.money.test_cli import _make_context, _seed_invoicing

        ledger = tmp_path / "main.beancount"
        ledger.write_text(USD_LEDGER_WITH_PLN)
        obj = _make_context(tmp_path, ledgers=[{"name": "default", "path": ledger}])
        obj.users["default"].fx_sources = ("NBP",)
        _seed_invoicing(obj.db_path, _INVOICING)
        cfg = config_store.load_invoicing(obj.db_path)
        cfg.clients["acme"].schedule = "monthly"
        cfg.clients["acme"].schedule_day = 1
        config_store.save_invoicing(obj.db_path, cfg)
        db.init_db(obj.db_path)
        return obj

    def _invoke(self, ctx, *args):
        return CliRunner().invoke(cli, ["-u", "default", *args], obj=ctx)

    @patch("istota.money.core.invoicing.generate_invoice_pdf")
    def test_a_failed_fetch_still_generates_invoices(self, _pdf, ctx, monkeypatch):
        added = self._invoke(ctx, "work", "add", "-d", date.today().isoformat(),
                             "-c", "acme", "-s", "dev", "-q", "8")
        assert added.exit_code == 0, added.output
        monkeypatch.setattr(fx, "_client", lambda: _client(lambda request: httpx.Response(500)))
        published = []
        monkeypatch.setattr(
            "istota.notifications.resolvers.money_fx.publish",
            lambda *a, **kw: published.append(kw) or True,
        )
        result = self._invoke(ctx, "run-scheduled")
        assert result.exit_code == 0, result.output
        out = json.loads(result.output)
        assert out["invoice_count"] == 1
        assert out["fx"]["status"] == "partial_error"
        assert out["fx"]["errors"][0]["currency"] == "USD"
        assert out["status"] == "partial_error"
        assert published and published[0]["errors"][0]["source"] == "NBP"

    def test_skip_fx_fetches_nothing(self, ctx, monkeypatch):
        monkeypatch.setattr(fx, "_client", lambda: _client(_no_network))
        result = self._invoke(ctx, "run-scheduled", "--skip-fx")
        assert result.exit_code == 0, result.output
        assert "fx" not in json.loads(result.output)

    def test_fx_show_reads_the_store(self, ctx):
        with db.get_db(ctx.db_path) as connection:
            _insert(connection, "NBP", "USD", "PLN", "2026-12-11", "3.6378", "241/A/NBP/2026")
            _insert(connection, "NBP", "USD", "PLN", "2026-12-14", "3.6291", "242/A/NBP/2026")
        result = self._invoke(ctx, "fx", "show", "--source", "nbp", "--currency", "usd",
                              "--date", "2026-12-14")
        assert result.exit_code == 0, result.output
        rate = json.loads(result.output)["rates"][0]
        assert rate["on_or_before"]["ref"] == "242/A/NBP/2026"
        assert rate["before"]["ref"] == "241/A/NBP/2026"


class TestBell:
    def test_one_row_per_source_per_day(self, tmp_path):
        from istota import db as framework_db
        from istota.config import Config
        from istota.notifications import sources
        from istota.notifications.resolvers import money_fx

        config = Config(db_path=tmp_path / "framework.db")
        framework_db.init_db(config.db_path)
        errors = [
            {"source": "NBP", "currency": "USD", "start": "2026-12-10",
             "end": "2026-12-18", "error": "NBP USD: HTTP 500"},
            {"source": "NBP", "currency": "CHF", "start": "2026-12-10",
             "end": "2026-12-18", "error": "NBP CHF: HTTP 500"},
        ]
        assert money_fx.publish(config, config.db_path, "alice", errors=errors, day="2026-12-18")
        assert money_fx.publish(config, config.db_path, "alice", errors=errors, day="2026-12-18")
        with framework_db.get_db(config.db_path) as connection:
            rows = connection.execute(
                "SELECT dedup_key, title, body FROM notifications WHERE source = 'money_fx'"
            ).fetchall()
        assert [r["dedup_key"] for r in rows] == ["fetch:NBP:2026-12-18"]
        assert "USD" in rows[0]["body"] and "CHF" in rows[0]["body"]
        sources.reset_registry()
        assert sources.get_resolver("money_fx") is not None
