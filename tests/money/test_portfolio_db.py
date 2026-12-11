"""Tests for the portfolio storage module (schema, snapshots, analytics)."""

from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path

import pytest

from istota.lib import sqlite_util
from istota.money import portfolio
from istota.money.portfolio_autoclass import (
    auto_classify_snapshot,
    candidates_from_positions,
)
from istota.money.core.importers import IMPORT_SOURCES, detect_source, parse_positions_file
from istota.money.core.importers.positions_base import (
    ParsedSnapshot,
    PositionRow,
    is_cash_row,
)

from ..support.sqlite_race import RacingConnection

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture
def conn(tmp_path):
    conn = sqlite3.connect(str(tmp_path / "money.db"))
    conn.row_factory = sqlite3.Row
    portfolio.ensure_schema(conn)
    yield conn
    conn.close()


def make_row(**kw) -> PositionRow:
    defaults = dict(
        account_number="X1",
        account_name="Taxable Brokerage",
        symbol="VTI",
        description="VANGUARD TOTAL STK",
        row_type="position",
        quantity=10.0,
        price=100.0,
        value=1000.0,
        cost_basis=900.0,
        avg_cost_basis=90.0,
        day_gain=None,
        day_gain_pct=None,
        total_gain=None,
        total_gain_pct=None,
        pct_of_account=None,
        security_type="Cash",
    )
    defaults.update(kw)
    return PositionRow(**defaults)


def make_snapshot(rows, exported_at=None, **kw) -> ParsedSnapshot:
    defaults = dict(
        exported_at=exported_at or datetime(2026, 1, 15, 10, 0),
        exported_at_estimated=False,
        rows=rows,
        source="fidelity-positions-csv",
        warnings=[],
    )
    defaults.update(kw)
    return ParsedSnapshot(**defaults)


class TestSchema:
    def test_ensure_schema_idempotent(self, conn):
        portfolio.ensure_schema(conn)
        portfolio.ensure_schema(conn)
        tables = {
            r["name"]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert {
            "portfolio_snapshots",
            "portfolio_accounts",
            "portfolio_positions",
            "portfolio_classifications",
            "schema_meta",
        } <= tables

    def test_owner_column_migrates_to_account_group(self, tmp_path):
        """A DB created before the rename carries ``owner``; ensure_schema
        renames it in place and the stored labels survive."""
        db = sqlite3.connect(str(tmp_path / "money.db"))
        db.execute(
            "CREATE TABLE portfolio_accounts ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "account_name TEXT NOT NULL UNIQUE, "
            "account_number TEXT NOT NULL DEFAULT '', "
            "owner TEXT NOT NULL DEFAULT '', "
            "account_type TEXT NOT NULL DEFAULT '', "
            "excluded INTEGER NOT NULL DEFAULT 0, "
            "first_seen_at TEXT NOT NULL, last_seen_at TEXT NOT NULL)"
        )
        db.execute(
            "INSERT INTO portfolio_accounts "
            "(account_name, owner, first_seen_at, last_seen_at) "
            "VALUES ('Taxable Brokerage', 'Alice', '2026-01-01', '2026-01-01')"
        )
        db.commit()
        portfolio.ensure_schema(db)
        cols = {r[1] for r in db.execute("PRAGMA table_info(portfolio_accounts)")}
        assert "account_group" in cols
        assert "owner" not in cols
        accounts = portfolio.list_accounts(db)
        assert accounts[0].group == "Alice"
        # Idempotent on a second run.
        portfolio.ensure_schema(db)
        db.close()

    def test_init_db_creates_portfolio_tables(self, tmp_path):
        from istota.money.db import get_db, init_db

        db_path = tmp_path / "money.db"
        init_db(db_path)
        with get_db(db_path) as c:
            rows = c.execute(
                "SELECT name FROM sqlite_master WHERE name='portfolio_snapshots'"
            ).fetchall()
            assert rows


class TestNormalizeSymbol:
    def test_strips_trailing_stars_and_uppercases(self):
        assert portfolio.normalize_symbol("SPAXX**") == "SPAXX"
        assert portfolio.normalize_symbol("USD***") == "USD"
        assert portfolio.normalize_symbol("nwax.u") == "NWAX.U"
        assert portfolio.normalize_symbol("**") == ""
        assert portfolio.normalize_symbol("") == ""


class TestInsertAndDedup:
    def test_insert_returns_summary(self, conn):
        result = portfolio.insert_snapshot(conn, make_snapshot([make_row()]))
        assert result["status"] == "ok"
        assert result["snapshot_id"] >= 1
        assert result["position_count"] == 1
        assert result["total_value"] == 1000.0
        assert result["new_accounts"] == ["Taxable Brokerage"]

    def test_reimport_is_duplicate(self, conn):
        first = portfolio.insert_snapshot(conn, make_snapshot([make_row()]))
        second = portfolio.insert_snapshot(conn, make_snapshot([make_row()]))
        assert second["status"] == "duplicate"
        assert second["snapshot_id"] == first["snapshot_id"]
        count = conn.execute("SELECT COUNT(*) c FROM portfolio_snapshots").fetchone()["c"]
        assert count == 1

    def test_hash_excludes_exported_at(self, conn):
        portfolio.insert_snapshot(
            conn, make_snapshot([make_row()], exported_at=datetime(2026, 1, 1))
        )
        second = portfolio.insert_snapshot(
            conn, make_snapshot([make_row()], exported_at=datetime(2026, 2, 1))
        )
        assert second["status"] == "duplicate"

    def test_different_content_is_new_snapshot(self, conn):
        portfolio.insert_snapshot(conn, make_snapshot([make_row()]))
        second = portfolio.insert_snapshot(
            conn, make_snapshot([make_row(quantity=11.0, value=1100.0)])
        )
        assert second["status"] == "ok"
        count = conn.execute("SELECT COUNT(*) c FROM portfolio_snapshots").fetchone()["c"]
        assert count == 2

    def test_unique_race_loser_gets_duplicate(self, conn, tmp_path):
        # Simulate the race by pre-inserting the same hash directly.
        snap = make_snapshot([make_row()])
        first = portfolio.insert_snapshot(conn, snap)
        # a second connection importing the same content
        conn2 = sqlite3.connect(str(tmp_path / "money.db"))
        conn2.row_factory = sqlite3.Row
        result = portfolio.insert_snapshot(conn2, snap)
        conn2.close()
        assert result["status"] == "duplicate"
        assert result["snapshot_id"] == first["snapshot_id"]

    def test_unclassified_symbols_reported(self, conn):
        result = portfolio.insert_snapshot(
            conn,
            make_snapshot([
                make_row(),  # VTI — seeded classification
                make_row(symbol="ZZZT", description="MYSTERY CORP", value=50.0),
            ]),
        )
        assert result["unclassified_symbols"] == ["ZZZT"]


class TestAccountRegistry:
    def test_types_guessed_on_first_sight(self, conn):
        portfolio.insert_snapshot(
            conn,
            make_snapshot([
                make_row(account_name="Roth IRA A"),
                make_row(account_name="Active Trading (IBKR)", symbol="GOOG"),
                make_row(account_name="Tax Reserve", symbol="CORE**", row_type="cash"),
                make_row(account_name="Joint Brokerage", symbol="VOO"),
            ]),
        )
        accounts = {a.account_name: a for a in portfolio.list_accounts(conn)}
        assert accounts["Roth IRA A"].account_type == "retirement"
        assert accounts["Active Trading (IBKR)"].account_type == "trading"
        assert accounts["Tax Reserve"].account_type == "cash"
        assert accounts["Joint Brokerage"].account_type == "taxable"
        assert all(a.group == "" for a in accounts.values())
        assert all(a.excluded is False for a in accounts.values())

    def test_never_reguessed_and_last_seen_advances(self, conn):
        portfolio.insert_snapshot(
            conn, make_snapshot([make_row(account_name="Roth IRA A")])
        )
        (acct,) = portfolio.list_accounts(conn)
        portfolio.update_account(conn, acct.id, account_type="custom-type", group="Alice")
        conn.execute(
            "UPDATE portfolio_accounts SET last_seen_at = '2000-01-01T00:00:00'"
        )
        portfolio.insert_snapshot(
            conn,
            make_snapshot([make_row(account_name="Roth IRA A", quantity=99.0)]),
        )
        (acct2,) = portfolio.list_accounts(conn)
        assert acct2.account_type == "custom-type"
        assert acct2.group == "Alice"
        assert acct2.last_seen_at > "2000-01-01"

    def test_group_hints_fill_blank_only(self, conn):
        portfolio.insert_snapshot(
            conn,
            make_snapshot(
                [make_row(account_name="Taxable Brokerage")],
                group_hints={"Taxable Brokerage": "Alice"},
            ),
        )
        (acct,) = portfolio.list_accounts(conn)
        assert acct.group == "Alice"
        portfolio.update_account(conn, acct.id, group="Somebody Else")
        portfolio.insert_snapshot(
            conn,
            make_snapshot(
                [make_row(account_name="Taxable Brokerage", quantity=1.0)],
                group_hints={"Taxable Brokerage": "Alice"},
            ),
        )
        (acct2,) = portfolio.list_accounts(conn)
        assert acct2.group == "Somebody Else"

    def test_update_account_validates_id(self, conn):
        assert portfolio.update_account(conn, 999, group="X") is False


class TestClassifications:
    def test_seeded_once(self, conn):
        rows = portfolio.list_classifications(conn)
        by_symbol = {c.symbol_norm: c for c in rows}
        assert by_symbol["VTI"].asset_class == "Stocks"
        assert by_symbol["SPAXX"].asset_class == "Cash & Equivalents"
        assert len(rows) >= 25

    def test_user_delete_survives_reseed(self, conn):
        assert portfolio.delete_classification(conn, "VTI") is True
        portfolio.ensure_schema(conn)  # re-init must not resurrect
        assert "VTI" not in {c.symbol_norm for c in portfolio.list_classifications(conn)}

    def test_set_classification_normalizes(self, conn):
        portfolio.set_classification(
            conn, "zzzt**", asset_class="Stocks", sub_class="Small Cap", geography="US"
        )
        by_symbol = {c.symbol_norm: c for c in portfolio.list_classifications(conn)}
        assert by_symbol["ZZZT"].sub_class == "Small Cap"

    def test_fallback_chain(self, conn):
        # cash by symbol/description patterns
        assert portfolio.resolve_classification(conn, "FDRXX", "GOVT MONEY MARKET", "", "position")[0] == "Cash & Equivalents"
        assert portfolio.resolve_classification(conn, "", "", "", "cash")[0] == "Cash & Equivalents"
        # options by security_type and by description shape
        cls = portfolio.resolve_classification(conn, "MU", "MU 18JUL25 120 C", "", "position")
        assert cls[0] == "Options"
        assert cls[1] == "Call Options"
        cls = portfolio.resolve_classification(conn, "MU", "MU 18JUL25 120 P", "Option", "position")
        assert cls[1] == "Put Options"
        # unknown
        assert portfolio.resolve_classification(conn, "ZZZQ", "MYSTERY", "", "position")[0] == "Unclassified"

    def test_explicit_row_wins_over_fallback(self, conn):
        portfolio.set_classification(conn, "FDRXX", asset_class="Fixed Income")
        assert portfolio.resolve_classification(conn, "FDRXX", "GOVT MONEY MARKET", "", "position")[0] == "Fixed Income"

    def test_seed_rows_carry_seed_source(self, conn):
        by_symbol = {c.symbol_norm: c for c in portfolio.list_classifications(conn)}
        assert by_symbol["VTI"].source == "seed"

    def test_set_classification_defaults_to_user_source(self, conn):
        portfolio.set_classification(conn, "ZZZT", asset_class="Stocks")
        by_symbol = {c.symbol_norm: c for c in portfolio.list_classifications(conn)}
        assert by_symbol["ZZZT"].source == "user"

    def test_set_classification_accepts_explicit_source(self, conn):
        portfolio.set_classification(
            conn, "ZZZT", asset_class="Stocks", source="auto"
        )
        by_symbol = {c.symbol_norm: c for c in portfolio.list_classifications(conn)}
        assert by_symbol["ZZZT"].source == "auto"

    def test_source_column_migrates_in_place(self, tmp_path):
        """A DB created before the source column gets it via ALTER; existing
        rows read back with the empty-string default."""
        db = tmp_path / "money.db"
        conn = sqlite3.connect(str(db))
        conn.executescript(
            """
            CREATE TABLE portfolio_classifications (
                symbol_norm TEXT PRIMARY KEY,
                asset_class TEXT NOT NULL,
                sub_class TEXT NOT NULL DEFAULT '',
                geography TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL
            );
            INSERT INTO portfolio_classifications VALUES
                ('ZZZT', 'Stocks', 'Large Cap', 'US', '2026-01-01T00:00:00');
            """
        )
        conn.commit()
        portfolio.ensure_schema(conn)
        by_symbol = {c.symbol_norm: c for c in portfolio.list_classifications(conn)}
        assert by_symbol["ZZZT"].source == ""
        assert by_symbol["ZZZT"].asset_class == "Stocks"
        conn.close()

    def test_concurrent_migration_does_not_raise(self, tmp_path):
        """ensure_schema runs on every money web request, scheduler cron and
        skill invocation, so the first post-upgrade moment is routinely
        several connections at once. Check-then-ALTER let both see the column
        absent, and the loser raised `duplicate column name` — a schema
        error, so busy_timeout does not help.

        The interleave is forced rather than raced: the rival lands the column
        between this connection's read and its own ALTER, which is the loser's
        exact sequence. Staged through `RacingConnection` rather than through a
        patched column reader, so the test does not have to name the helper's
        internals — the pre-Stage-3 version patched `portfolio._table_columns`,
        which `_migrate_classification_source` no longer calls.
        """
        db = tmp_path / "money.db"
        setup = sqlite3.connect(str(db))
        setup.executescript(
            """
            CREATE TABLE portfolio_classifications (
                symbol_norm TEXT PRIMARY KEY,
                asset_class TEXT NOT NULL,
                sub_class TEXT NOT NULL DEFAULT '',
                geography TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL
            );
            """
        )
        setup.commit()
        setup.close()

        winner = sqlite3.connect(str(db))
        loser = sqlite3.connect(str(db))
        racing = RacingConnection(loser, winner)
        try:
            portfolio._migrate_classification_source(racing)
            assert racing.raced, "the harness did not interleave; the test is vacuous"
            cols = portfolio._table_columns(loser, "portfolio_classifications")
            assert "source" in cols
        finally:
            winner.close()
            loser.close()

    def test_migration_reraises_a_real_alter_failure(self, tmp_path):
        """The guard tolerates losing the race, not an ALTER that genuinely
        failed — otherwise a broken migration is silent.

        Against `sqlite_util.add_columns` directly, since this asserts the
        helper's contract rather than the migration's; the migration cannot
        reach it, because its own column adds cleanly.
        """
        db = tmp_path / "money.db"
        conn = sqlite3.connect(str(db))
        conn.executescript("CREATE TABLE t (a TEXT);")
        conn.commit()
        try:
            with pytest.raises(sqlite3.OperationalError):
                sqlite_util.add_columns(conn, "t", {"b": "TEXT UNIQUE"})
        finally:
            conn.close()

    def test_migration_skips_a_missing_table(self, tmp_path):
        """PRAGMA table_info on a missing table returns no rows, which reads
        as "column absent" and would point the ALTER at nothing."""
        conn = sqlite3.connect(str(tmp_path / "empty.db"))
        try:
            portfolio._migrate_classification_source(conn)
            portfolio._migrate_owner_to_group(conn)
        finally:
            conn.close()


class TestSummaryAndExclusion:
    def _seed(self, conn):
        return portfolio.insert_snapshot(
            conn,
            make_snapshot([
                make_row(account_name="Taxable Brokerage", symbol="VTI", value=6000.0, cost_basis=5000.0),
                make_row(account_name="Taxable Brokerage", symbol="SPAXX**", row_type="cash",
                         value=1000.0, cost_basis=None, quantity=None),
                make_row(account_name="Tax Reserve", symbol="CORE**", row_type="cash",
                         value=3000.0, cost_basis=None, quantity=None),
                make_row(account_name="Joint Brokerage", symbol="VTI", value=2000.0, cost_basis=1500.0),
            ], group_hints={"Taxable Brokerage": "Alice", "Tax Reserve": "Alice",
                            "Joint Brokerage": "Bob"}),
        )

    def test_summary_totals_and_groups(self, conn):
        result = self._seed(conn)
        summary = portfolio.snapshot_summary(conn, result["snapshot_id"])
        assert summary["total_value"] == 12000.0
        by_class = {g["key"]: g["value"] for g in summary["by_asset_class"]}
        assert by_class["Stocks"] == 8000.0
        assert by_class["Cash & Equivalents"] == 4000.0
        by_group = {g["key"]: g["value"] for g in summary["by_group"]}
        assert by_group["Alice"] == 10000.0
        assert by_group["Bob"] == 2000.0

    def test_holdings_aggregate_and_cash_collapse(self, conn):
        result = self._seed(conn)
        summary = portfolio.snapshot_summary(conn, result["snapshot_id"])
        holdings = {h["symbol"]: h for h in summary["holdings"]}
        assert holdings["VTI"]["value"] == 8000.0
        assert holdings["VTI"]["quantity"] == 20.0
        assert holdings["VTI"]["cost_basis"] == 6500.0
        assert holdings["VTI"]["gain"] == pytest.approx(1500.0)
        assert holdings["VTI"]["accounts"] == 2
        assert holdings["CASH"]["value"] == 4000.0
        # sorted by value descending
        assert summary["holdings"][0]["symbol"] == "VTI"

    def test_holdings_gain_complete_when_every_row_has_a_basis(self, conn):
        result = self._seed(conn)
        summary = portfolio.snapshot_summary(conn, result["snapshot_id"])
        holdings = {h["symbol"]: h for h in summary["holdings"]}
        assert holdings["VTI"]["gain_partial"] is False
        assert holdings["VTI"]["basis_value"] == 8000.0
        assert holdings["CASH"]["gain"] is None
        assert holdings["CASH"]["gain_partial"] is False

    def test_holding_gain_counts_only_rows_with_a_cost_basis(self, conn):
        """ISSUE-1050: VTI in a brokerage (value 6,000, cost 5,000) and an HSA
        reporting no cost basis (value 10,000). The gain is 1,000 (+20%) on
        the part with a known cost, not 11,000 (+220%) across both."""
        result = portfolio.insert_snapshot(
            conn,
            make_snapshot([
                make_row(account_name="Taxable Brokerage", symbol="VTI",
                         value=6000.0, cost_basis=5000.0),
                make_row(account_name="Health Savings Account", symbol="VTI",
                         value=10000.0, cost_basis=None),
            ]),
        )
        summary = portfolio.snapshot_summary(conn, result["snapshot_id"])
        vti = summary["holdings"][0]
        assert vti["symbol"] == "VTI"
        assert vti["value"] == 16000.0
        assert vti["cost_basis"] == 5000.0
        assert vti["gain"] == pytest.approx(1000.0)
        assert vti["gain_pct"] == pytest.approx(0.2)
        assert vti["basis_value"] == 6000.0
        assert vti["gain_partial"] is True

    def test_holding_with_no_basis_anywhere_has_no_gain(self, conn):
        result = portfolio.insert_snapshot(
            conn,
            make_snapshot([
                make_row(account_name="Health Savings Account", symbol="VTI",
                         value=10000.0, cost_basis=None),
            ]),
        )
        summary = portfolio.snapshot_summary(conn, result["snapshot_id"])
        vti = summary["holdings"][0]
        assert vti["cost_basis"] is None
        assert vti["basis_value"] is None
        assert vti["gain"] is None
        assert vti["gain_pct"] is None
        assert vti["gain_partial"] is False

    def test_excluded_account_filtered_everywhere(self, conn):
        result = self._seed(conn)
        accounts = {a.account_name: a for a in portfolio.list_accounts(conn)}
        portfolio.update_account(conn, accounts["Tax Reserve"].id, excluded=True)
        summary = portfolio.snapshot_summary(conn, result["snapshot_id"])
        assert summary["total_value"] == 9000.0
        assert "Tax Reserve" not in {g["key"] for g in summary["by_account"]}
        series = portfolio.history_series(conn)
        assert series["series"][0]["total"] == 9000.0
        snaps = portfolio.list_snapshots(conn)
        assert snaps[0]["total_value"] == 9000.0
        # stored raw total keeps the full number
        raw = conn.execute("SELECT total_value FROM portfolio_snapshots").fetchone()[0]
        assert raw == 12000.0

    def test_group_filter(self, conn):
        result = self._seed(conn)
        summary = portfolio.snapshot_summary(conn, result["snapshot_id"], group="Bob")
        assert summary["total_value"] == 2000.0

    def test_pending_rows_count_in_totals(self, conn):
        result = portfolio.insert_snapshot(
            conn,
            make_snapshot([
                make_row(value=1000.0),
                make_row(symbol="", description="Pending Activity", row_type="pending",
                         value=-100.0, quantity=None, cost_basis=None),
            ]),
        )
        summary = portfolio.snapshot_summary(conn, result["snapshot_id"])
        assert summary["total_value"] == 900.0


class TestHistoryAndDiff:
    def _two_snapshots(self, conn):
        r1 = portfolio.insert_snapshot(
            conn,
            make_snapshot([
                make_row(symbol="VTI", quantity=10.0, value=1000.0),
                make_row(symbol="TMF", quantity=5.0, value=500.0),
            ], exported_at=datetime(2026, 1, 1)),
        )
        r2 = portfolio.insert_snapshot(
            conn,
            make_snapshot([
                make_row(symbol="VTI", quantity=20.0, value=2100.0),
                make_row(symbol="SGOV", quantity=3.0, value=300.0),
            ], exported_at=datetime(2026, 2, 1)),
        )
        return r1["snapshot_id"], r2["snapshot_id"]

    def test_history_series_total_and_grouped(self, conn):
        self._two_snapshots(conn)
        series = portfolio.history_series(conn)
        assert [p["total"] for p in series["series"]] == [1500.0, 2400.0]
        grouped = portfolio.history_series(conn, group_by="asset_class")
        assert grouped["series"][0]["groups"]["Stocks"] == 1000.0
        assert grouped["series"][0]["groups"]["Fixed Income"] == 500.0

    def test_symbol_history(self, conn):
        self._two_snapshots(conn)
        hist = portfolio.symbol_history(conn, "vti")
        assert hist["symbol"] == "VTI"
        assert [p["quantity"] for p in hist["points"]] == [10.0, 20.0]
        assert [p["value"] for p in hist["points"]] == [1000.0, 2100.0]

    def test_snapshot_diff(self, conn):
        older, newer = self._two_snapshots(conn)
        diff = portfolio.snapshot_diff(conn, older, newer)
        opened = {d["symbol"] for d in diff["opened"]}
        closed = {d["symbol"] for d in diff["closed"]}
        changed = {d["symbol"]: d for d in diff["changed"]}
        assert opened == {"SGOV"}
        assert closed == {"TMF"}
        assert "VTI" in changed
        assert changed["VTI"]["quantity_from"] == 10.0
        assert changed["VTI"]["quantity_to"] == 20.0

    def test_diff_ignores_noise(self, conn):
        r1 = portfolio.insert_snapshot(
            conn,
            make_snapshot([make_row(value=1000.0)], exported_at=datetime(2026, 1, 1)),
        )
        r2 = portfolio.insert_snapshot(
            conn,
            make_snapshot([make_row(value=1000.005)], exported_at=datetime(2026, 2, 1)),
        )
        diff = portfolio.snapshot_diff(conn, r1["snapshot_id"], r2["snapshot_id"])
        assert diff["changed"] == []

    def test_list_snapshots_newest_first(self, conn):
        self._two_snapshots(conn)
        snaps = portfolio.list_snapshots(conn)
        assert len(snaps) == 2
        assert snaps[0]["exported_at"] > snaps[1]["exported_at"]
        assert snaps[0]["position_count"] == 2


class TestDelete:
    def test_delete_cascades_without_pragma(self, conn):
        result = portfolio.insert_snapshot(conn, make_snapshot([make_row()]))
        assert portfolio.delete_snapshot(conn, result["snapshot_id"]) is True
        assert conn.execute("SELECT COUNT(*) c FROM portfolio_positions").fetchone()["c"] == 0
        assert conn.execute("SELECT COUNT(*) c FROM portfolio_snapshots").fetchone()["c"] == 0

    def test_delete_missing_returns_false(self, conn):
        assert portfolio.delete_snapshot(conn, 42) is False

    def test_delete_frees_hash_for_reimport(self, conn):
        snap = make_snapshot([make_row()])
        r1 = portfolio.insert_snapshot(conn, snap)
        portfolio.delete_snapshot(conn, r1["snapshot_id"])
        r2 = portfolio.insert_snapshot(conn, snap)
        assert r2["status"] == "ok"


class TestImporterRegistry:
    def test_kind_axis(self):
        assert IMPORT_SOURCES["monarch-csv"].kind == "transactions"
        assert IMPORT_SOURCES["fidelity-positions-csv"].kind == "positions"
        assert IMPORT_SOURCES["fina-history-csv"].kind == "positions"

    def test_detect_source_routes_positions(self):
        assert detect_source(FIXTURES / "fidelity_positions_2025.csv") == "fidelity-positions-csv"
        assert detect_source(FIXTURES / "fidelity_positions_2026.csv") == "fidelity-positions-csv"
        assert detect_source(FIXTURES / "fina_history_small.csv") == "fina-history-csv"

    def test_parse_positions_file_auto_detects(self):
        from istota.money.core.importers import parse_positions_file

        snapshots = parse_positions_file(FIXTURES / "fidelity_positions_2025.csv")
        assert len(snapshots) == 1
        snapshots = parse_positions_file(FIXTURES / "fina_history_small.csv")
        assert len(snapshots) == 3

    def test_parse_positions_file_rejects_transactions_source(self):
        from istota.money.core.importers import parse_positions_file
        from istota.money.core.importers.positions_base import PositionParseError

        with pytest.raises(PositionParseError, match="import-csv"):
            parse_positions_file(
                FIXTURES / "fidelity_positions_2025.csv", "monarch-csv"
            )

    def test_parse_positions_file_unknown_source(self, tmp_path):
        from istota.money.core.importers import parse_positions_file
        from istota.money.core.importers.positions_base import PositionParseError

        with pytest.raises(PositionParseError, match="Unknown"):
            parse_positions_file(FIXTURES / "fidelity_positions_2025.csv", "nope")

    def test_parse_positions_file_undetectable(self, tmp_path):
        from istota.money.core.importers import parse_positions_file
        from istota.money.core.importers.positions_base import PositionParseError

        bogus = tmp_path / "bogus.csv"
        bogus.write_text("a,b,c\n1,2,3\n")
        with pytest.raises(PositionParseError, match="detect"):
            parse_positions_file(bogus)


class TestFixtureRoundTrip:
    """End-to-end: parse the real fixtures and store them."""

    def test_fidelity_2025_round_trip(self, conn):
        from istota.money.core.importers.fidelity_positions import (
            parse_fidelity_positions_csv,
        )

        (snap,) = parse_fidelity_positions_csv(FIXTURES / "fidelity_positions_2025.csv")
        result = portfolio.insert_snapshot(conn, snap)
        assert result["status"] == "ok"
        assert result["position_count"] == 45
        accounts = portfolio.list_accounts(conn)
        assert len(accounts) == 12
        summary = portfolio.snapshot_summary(conn, result["snapshot_id"])
        assert summary["total_value"] == pytest.approx(
            sum(r.value for r in snap.rows if r.value is not None)
        )

    def test_fina_history_round_trip(self, conn):
        from istota.money.core.importers.fina_history import parse_fina_history_csv

        snapshots = parse_fina_history_csv(FIXTURES / "fina_history_small.csv")
        results = [portfolio.insert_snapshot(conn, s) for s in snapshots]
        assert [r["status"] for r in results] == ["ok", "ok", "ok"]
        # re-running the whole import is a no-op
        again = [portfolio.insert_snapshot(conn, s) for s in snapshots]
        assert [r["status"] for r in again] == ["duplicate"] * 3
        accounts = {a.account_name: a for a in portfolio.list_accounts(conn)}
        assert accounts["Taxable Brokerage"].group == "Alice"
        assert accounts["Joint Brokerage"].group == "Bob"


def _fidelity_csv(tmp_path, *rows: str) -> Path:
    header = (FIXTURES / "fidelity_positions_2026.csv").read_text().splitlines()[0]
    path = tmp_path / "positions.csv"
    path.write_text("\n".join([
        header, *rows, "", '"Date exported Aug-01-2026 2:04 p.m ET"',
    ]) + "\n")
    return path


class TestCashIsNotAWordInAName:
    """ISSUE-1048: "cash" anywhere in a description made the row cash, so an
    ETF named for it was folded into the CASH holding and never classified."""

    @pytest.mark.parametrize("symbol, description", [
        ("COWZ", "PACER US CASH COWS 100 ETF"),
        ("CSH", "CASH AMERICA INTL INC"),
        ("ZZZC", "CASHFLOW KINGS ETF"),
        ("ZZZD", "PETTY CASH"),
    ])
    def test_a_name_holding_the_word_is_not_cash(self, symbol, description):
        assert is_cash_row(symbol, description) is False

    @pytest.mark.parametrize("symbol, description", [
        ("SPAXX**", "HELD IN MONEY MARKET"),
        ("FDRXX", "GOVT MONEY MARKET"),
        ("ZZZM", "INSTITUTIONAL MONEY MARKETS FUND"),
        ("FDRXX", "FIDELITY GOVERNMENT CASH RESERVES"),
        ("ZZZR", "FIDELITY CASH RESERVE"),
        ("", "FDIC-INSURED DEPOSIT SWEEP"),
        ("", "CASH"),
        ("", "Held in cash"),
        ("", "HELD IN FCASH"),
        ("", "HELD IN CASH (MARGIN)"),
        ("", "BROKERAGE CASH"),
        ("", "CASH SWEEP"),
    ])
    def test_cash_descriptions_stay_cash(self, symbol, description):
        assert is_cash_row(symbol, description) is True

    def test_fidelity_import_keeps_the_fund_as_a_holding(self, conn, tmp_path):
        path = _fidelity_csv(
            tmp_path,
            "X1,Taxable Brokerage,SPAXX**,HELD IN MONEY MARKET,,,,$1000.00,,,,,15.38%,,,Cash,",
            "X1,Taxable Brokerage,COWZ,PACER US CASH COWS 100 ETF,100,$55.00,--,"
            "$5500.00,--,--,+$500.00,+10.00%,84.62%,$5000.00,$50.00,Margin,",
        )
        (parsed,) = parse_positions_file(path)
        result = portfolio.insert_snapshot(conn, parsed)
        assert result["unclassified_symbols"] == ["COWZ"]

        summary = portfolio.snapshot_summary(conn, result["snapshot_id"])
        holdings = {h["symbol"]: h for h in summary["holdings"]}
        assert holdings["COWZ"]["value"] == 5500.0
        assert holdings["COWZ"]["quantity"] == 100.0
        assert holdings["COWZ"]["cost_basis"] == 5000.0
        assert holdings["CASH"]["value"] == 1000.0
        assert holdings["CASH"]["cost_basis"] is None

    def test_rows_stored_as_cash_before_the_fix_are_repaired(self, tmp_path):
        conn = sqlite3.connect(str(tmp_path / "money.db"))
        conn.executescript(portfolio.PORTFOLIO_SCHEMA)
        stored = portfolio.insert_snapshot(conn, make_snapshot([
            make_row(symbol="SPAXX**", description="HELD IN MONEY MARKET",
                     row_type="cash", quantity=None, value=1000.0, cost_basis=None),
            make_row(symbol="COWZ", description="PACER US CASH COWS 100 ETF",
                     row_type="cash", quantity=100.0, value=5500.0, cost_basis=5000.0),
            make_row(symbol="", description="BROKERAGE CASH", row_type="cash",
                     quantity=None, value=200.0, cost_basis=None),
            make_row(symbol="", description="Pending Activity", row_type="pending",
                     quantity=None, value=-40.0, cost_basis=None),
        ]))
        try:
            portfolio.ensure_schema(conn)
            types = dict(conn.execute(
                "SELECT description, row_type FROM portfolio_positions"
            ).fetchall())
            assert types == {
                "HELD IN MONEY MARKET": "cash",
                "PACER US CASH COWS 100 ETF": "position",
                "BROKERAGE CASH": "cash",
                "Pending Activity": "pending",
            }
            summary = portfolio.snapshot_summary(conn, stored["snapshot_id"])
            holdings = {h["symbol"]: h for h in summary["holdings"]}
            assert holdings["COWZ"]["quantity"] == 100.0
            assert holdings["CASH"]["value"] == 1160.0
        finally:
            conn.close()


def _dump_money_db(path: Path) -> dict[str, list[tuple]]:
    """Every row of every table in a money.db, by table, in rowid order."""
    conn = sqlite3.connect(str(path))
    try:
        tables = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' "
            "AND name NOT LIKE 'sqlite_%' ORDER BY name"
        )]
        return {
            t: conn.execute(f'SELECT * FROM "{t}" ORDER BY rowid').fetchall()
            for t in tables
        }
    finally:
        conn.close()


class TestTheCashRepairOnAStoredMoneyDb:
    """ISSUE-1048's one-time repair, through the open every money.db gets
    (`money.db.init_db`), on a file seeded the way the old importer left it.
    The upgrade tier does not populate a per-user money.db, so this is the
    witness that the repair moves one class of row and nothing else."""

    SENTINEL = "portfolio_cash_rows_rechecked_at"

    def _seed_pre_fix_db(self, path: Path) -> int:
        from istota.money import db as money_db

        money_db.init_db(path)
        conn = sqlite3.connect(str(path))
        try:
            # As a database written before the fix: no sentinel yet.
            conn.execute("DELETE FROM schema_meta WHERE key = ?", (self.SENTINEL,))
            stored = portfolio.insert_snapshot(conn, make_snapshot([
                make_row(symbol="COWZ", description="PACER US CASH COWS 100 ETF",
                         row_type="cash", quantity=100.0, value=5500.0,
                         cost_basis=5000.0),
                make_row(symbol="FDRXX", description="FIDELITY GOVERNMENT CASH RESERVES",
                         row_type="cash", quantity=None, value=800.0, cost_basis=None),
                make_row(symbol="", description="BROKERAGE CASH", row_type="cash",
                         quantity=None, value=200.0, cost_basis=None),
                make_row(symbol="VTI", description="VANGUARD TOTAL STK",
                         row_type="position", security_type="Margin"),
            ]))
            conn.commit()
        finally:
            conn.close()
        return stored["snapshot_id"]

    def _row_types(self, path: Path) -> dict[str, str]:
        conn = sqlite3.connect(str(path))
        try:
            return dict(conn.execute(
                "SELECT description, row_type FROM portfolio_positions"
            ).fetchall())
        finally:
            conn.close()

    def test_only_the_named_holding_moves(self, tmp_path):
        from istota.money import db as money_db

        path = tmp_path / "money.db"
        self._seed_pre_fix_db(path)
        before = _dump_money_db(path)

        money_db.init_db(path)

        assert self._row_types(path) == {
            "PACER US CASH COWS 100 ETF": "position",
            "FIDELITY GOVERNMENT CASH RESERVES": "cash",
            "BROKERAGE CASH": "cash",
            "VANGUARD TOTAL STK": "position",
        }
        after = _dump_money_db(path)
        assert set(after) == set(before)
        changed_tables = {t for t in before if t != "schema_meta" and after[t] != before[t]}
        assert changed_tables == {"portfolio_positions"}
        # Exactly one cell differs in the positions table: COWZ's row_type.
        diffs = [
            (b, a) for b, a in zip(before["portfolio_positions"], after["portfolio_positions"])
            if b != a
        ]
        assert len(diffs) == 1
        old, new = diffs[0]
        assert [i for i, (x, y) in enumerate(zip(old, new)) if x != y] == [
            next(i for i, v in enumerate(old) if v == "cash")
        ]
        # The only schema_meta change is the sentinel being written.
        added = set(after["schema_meta"]) - set(before["schema_meta"])
        assert [row[0] for row in added] == [self.SENTINEL]

    def test_a_second_open_changes_nothing(self, tmp_path):
        from istota.money import db as money_db

        path = tmp_path / "money.db"
        self._seed_pre_fix_db(path)
        money_db.init_db(path)
        once = _dump_money_db(path)

        # A row stored wrongly after the repair ran stays as it is: the
        # sentinel, not the rows, decides whether the repair runs.
        conn = sqlite3.connect(str(path))
        try:
            conn.execute(
                "UPDATE portfolio_positions SET row_type = 'cash' "
                "WHERE description = 'VANGUARD TOTAL STK'"
            )
            conn.commit()
        finally:
            conn.close()
        planted = _dump_money_db(path)

        money_db.init_db(path)

        assert _dump_money_db(path) == planted
        assert planted != once
        assert self._row_types(path)["VANGUARD TOTAL STK"] == "cash"


class TestOptionsAreNotAWordInAName:
    """ISSUE-1049: "CALL" or "PUT" anywhere in a description made the row an
    option, so SUPER MICRO COMPUTER was a put and never reached autoclass."""

    @pytest.mark.parametrize("symbol, description", [
        ("SMCI", "SUPER MICRO COMPUTER INC"),
        ("MODG", "TOPGOLF CALLAWAY BRANDS CORP"),
        ("QYLD", "GLOBAL X NASDAQ 100 COVERED CALL ETF"),
        ("PUTW", "WISDOMTREE PUTWRITE STRATEGY FUND"),
    ])
    def test_a_name_holding_the_word_is_unclassified(self, conn, symbol, description):
        assert portfolio.resolve_classification(
            conn, symbol, description, "", "position"
        ) == ("Unclassified", "Unclassified", "Unclassified")

    @pytest.mark.parametrize("description, security_type, sub_class", [
        ("MU 18JUL25 120 C", "", "Call Options"),
        ("MU 18JUL25 120 P", "", "Put Options"),
        ("MU 18JUL25 120.5 P", "", "Put Options"),
        ("PUT (MU) MICRON TECHNOLOGY JUL 18 25 $120", "", "Put Options"),
        ("CALL (MU) MICRON TECHNOLOGY JUL 18 25 $120", "Margin", "Call Options"),
        ("MU 18JUL25 120 P", "Option", "Put Options"),
    ])
    def test_option_shapes_stay_options(self, conn, description, security_type, sub_class):
        cls = portfolio.resolve_classification(conn, "MU", description, security_type, "position")
        assert cls[:2] == ("Options", sub_class)

    def test_fidelity_import_reports_them_unclassified(self, conn, tmp_path):
        path = _fidelity_csv(
            tmp_path,
            "X1,Taxable Brokerage,SMCI,SUPER MICRO COMPUTER INC,10,$40.00,--,"
            "$400.00,--,--,--,--,50.00%,$300.00,$30.00,Margin,",
            "X1,Taxable Brokerage,MODG,TOPGOLF CALLAWAY BRANDS CORP,40,$10.00,--,"
            "$400.00,--,--,--,--,50.00%,$500.00,$12.50,Margin,",
        )
        (parsed,) = parse_positions_file(path)
        result = portfolio.insert_snapshot(conn, parsed)
        assert result["unclassified_symbols"] == ["MODG", "SMCI"]

        summary = portfolio.snapshot_summary(conn, result["snapshot_id"])
        assert {g["key"] for g in summary["by_asset_class"]} == {"Unclassified"}

        calls = []

        def fetch(symbol):
            calls.append(symbol)
            return None

        auto_classify_snapshot(conn, parsed, fetch=fetch)
        assert sorted(calls) == ["MODG", "SMCI"]


class TestAnOptionIsNotItsUnderlying:
    """ISSUE-1190: the Fidelity parser stores an options row under its
    underlying's ticker, so a held stock's classification, holding, diff and
    history swallowed the option. An option's identity is its description."""

    CALL = "MU 18JUL25 120 C"

    def _stock(self, **kw):
        return make_row(symbol="MU", description="MICRON TECHNOLOGY INC",
                        quantity=100.0, value=12_000.0, cost_basis=10_000.0, **kw)

    def _call(self, **kw):
        # What the Fidelity parser stores for an options row.
        return make_row(symbol="MU", description=self.CALL, quantity=2.0,
                        value=500.0, cost_basis=400.0, security_type="Margin", **kw)

    def test_option_row_is_not_folded_into_its_underlying(self, conn):
        result = portfolio.insert_snapshot(conn, make_snapshot([self._stock(), self._call()]))
        portfolio.set_classification(conn, "MU", asset_class="Equity", sub_class="Large Cap")
        summary = portfolio.snapshot_summary(conn, result["snapshot_id"])
        by_class = {g["key"]: g["value"] for g in summary["by_asset_class"]}
        assert by_class == {"Equity": 12_000.0, "Options": 500.0}
        holdings = {h["symbol"]: h for h in summary["holdings"]}
        assert set(holdings) == {"MU", self.CALL}
        assert holdings["MU"]["quantity"] == 100.0
        assert holdings["MU"]["asset_class"] == "Equity"
        assert holdings[self.CALL]["quantity"] == 2.0
        assert holdings[self.CALL]["gain"] == 100.0
        assert holdings[self.CALL]["asset_class"] == "Options"

    def test_underlying_geography_still_reaches_the_option(self, conn):
        portfolio.set_classification(conn, "MU", asset_class="Equity", geography="Asia")
        cls = portfolio.resolve_classification(conn, "MU", self.CALL, "", "position")
        assert cls == ("Options", "Call Options", "Asia")

    @pytest.mark.parametrize("symbol, description", [
        # An option exported with its own contract symbol.
        ("-MU250718P120", "PUT (MU) MICRON TECHNOLOGY JUL 18 25 $120"),
        # A fund whose name only ends like a strike.
        ("FAFRX", "FA FREEDOM 2030 C"),
    ])
    def test_a_row_with_its_own_symbol_keeps_its_classification(self, conn, symbol, description):
        portfolio.set_classification(conn, symbol, asset_class="Hedge")
        assert portfolio.position_identity(symbol, description, "Margin") == symbol
        cls = portfolio.resolve_classification(conn, symbol, description, "Margin", "position")
        assert cls[0] == "Hedge"

    def test_a_classification_set_for_the_contract_applies(self, conn):
        portfolio.set_classification(conn, "mu 18jul25  120 c", asset_class="Speculation")
        cls = portfolio.resolve_classification(conn, "MU", "MU 18JUL25  120 C", "", "position")
        assert cls[0] == "Speculation"

    def test_expiring_option_closes_rather_than_changing_the_stock(self, conn):
        older = portfolio.insert_snapshot(
            conn, make_snapshot([self._stock(), self._call()], exported_at=datetime(2026, 1, 1)),
        )["snapshot_id"]
        newer = portfolio.insert_snapshot(
            conn, make_snapshot([self._stock()], exported_at=datetime(2026, 2, 1)),
        )["snapshot_id"]
        diff = portfolio.snapshot_diff(conn, older, newer)
        assert [d["symbol"] for d in diff["closed"]] == [self.CALL]
        assert diff["changed"] == []
        assert diff["opened"] == []

    def test_symbol_history_keeps_the_two_apart(self, conn):
        portfolio.insert_snapshot(conn, make_snapshot([self._stock(), self._call()]))
        stock = portfolio.symbol_history(conn, "mu")
        assert [(p["quantity"], p["value"]) for p in stock["points"]] == [(100.0, 12_000.0)]
        option = portfolio.symbol_history(conn, self.CALL.lower())
        assert option["symbol"] == self.CALL
        assert [(p["quantity"], p["value"]) for p in option["points"]] == [(2.0, 500.0)]

    def test_backfill_candidates_carry_both(self, conn):
        portfolio.insert_snapshot(conn, make_snapshot([self._stock(), self._call()]))
        candidates = candidates_from_positions(conn)
        assert sorted(portfolio.position_identity(*c) for c in candidates) == ["MU", self.CALL]

    def test_fidelity_import_classifies_the_stock_beside_its_option(self, conn, tmp_path):
        path = _fidelity_csv(
            tmp_path,
            "X1,Taxable Brokerage,,BABA 18SEP26 120 C,2,$2.685,--,"
            "$537.00,--,--,--,--,0.87%,$430.90,--,Margin,",
            "X1,Taxable Brokerage,BABA,ALIBABA GROUP HOLDING LTD,100,$120.00,--,"
            "$12000.00,--,--,--,--,50.00%,$10000.00,$100.00,Margin,",
        )
        (parsed,) = parse_positions_file(path)
        result = portfolio.insert_snapshot(conn, parsed)
        assert result["unclassified_symbols"] == ["BABA"]

        calls = []

        def fetch(symbol):
            calls.append(symbol)
            return None

        auto_classify_snapshot(conn, parsed, fetch=fetch)
        assert calls == ["BABA"]

        portfolio.set_classification(conn, "BABA", asset_class="Equity")
        summary = portfolio.snapshot_summary(conn, result["snapshot_id"])
        by_class = {g["key"]: g["value"] for g in summary["by_asset_class"]}
        assert by_class == {"Equity": 12_000.0, "Options": 537.0}
        assert len(summary["holdings"]) == 2
