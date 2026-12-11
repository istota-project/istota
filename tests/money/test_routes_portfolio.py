"""Tests for the /money/portfolio/* web routes."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from istota.money import portfolio
from istota.money.cli import UserContext
from istota.money.db import init_db
from istota.money.routes import get_user_config, require_auth, router

FIXTURES = Path(__file__).parent / "fixtures"
CSV_2025 = FIXTURES / "fidelity_positions_2025.csv"
CSV_2026 = FIXTURES / "fidelity_positions_2026.csv"
CSV_FINA = FIXTURES / "fina_history_small.csv"


@pytest.fixture
def client(tmp_path):
    db_path = tmp_path / "data" / "money.db"
    db_path.parent.mkdir(parents=True)
    init_db(db_path)
    ctx = UserContext(data_dir=tmp_path, ledgers=[], db_path=db_path)
    app = FastAPI()
    app.include_router(router, prefix="/api/money")
    app.dependency_overrides[require_auth] = lambda: {"username": "alice"}
    app.dependency_overrides[get_user_config] = lambda: ctx
    tc = TestClient(app)
    tc.db_path = db_path
    return tc


def _upload(client, path: Path, **params):
    with open(path, "rb") as fh:
        return client.post(
            "/api/money/portfolio/import",
            params=params,
            files={"file": (path.name, fh, "text/csv")},
        )


class TestImportRoute:
    def test_happy_path(self, client):
        resp = _upload(client, CSV_2025)
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "ok"
        assert body["position_count"] == 45
        assert body["source_file"] == CSV_2025.name

    def test_dry_run_writes_nothing(self, client):
        resp = _upload(client, CSV_2025, dry_run=1)
        assert resp.status_code == 200
        body = resp.json()
        assert body["dry_run"] is True
        assert body["snapshots"][0]["position_count"] == 45
        snaps = client.get("/api/money/portfolio/snapshots").json()
        assert snaps["snapshots"] == []

    def test_duplicate_409(self, client):
        first = _upload(client, CSV_2025).json()
        resp = _upload(client, CSV_2025)
        assert resp.status_code == 409
        assert resp.json()["snapshot_id"] == first["snapshot_id"]

    def test_same_date_collision_and_replace(self, client, tmp_path):
        first = _upload(client, CSV_2025).json()
        # same calendar date, different content
        variant = tmp_path / "variant.csv"
        text = CSV_2025.read_text(encoding="utf-8-sig")
        variant.write_text(text.replace("500", "501"), encoding="utf-8")
        resp = _upload(client, variant)
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "date_collision"
        assert body["existing"]["id"] == first["snapshot_id"]
        # replace resolves it
        resp = _upload(client, variant, replace=first["snapshot_id"])
        assert resp.json()["status"] == "ok"
        snaps = client.get("/api/money/portfolio/snapshots").json()["snapshots"]
        assert len(snaps) == 1

    def test_same_date_force_keeps_both(self, client, tmp_path):
        _upload(client, CSV_2025)
        variant = tmp_path / "variant.csv"
        text = CSV_2025.read_text(encoding="utf-8-sig")
        variant.write_text(text.replace("500", "501"), encoding="utf-8")
        resp = _upload(client, variant, force=1)
        assert resp.json()["status"] == "ok"
        snaps = client.get("/api/money/portfolio/snapshots").json()["snapshots"]
        assert len(snaps) == 2

    def test_fina_history_bulk(self, client):
        resp = _upload(client, CSV_FINA)
        assert resp.status_code == 200
        body = resp.json()
        assert body["imported"] == 3

    def test_bad_file_400(self, client, tmp_path):
        bogus = tmp_path / "bogus.csv"
        bogus.write_text("a,b,c\n1,2,3\n")
        resp = _upload(client, bogus)
        assert resp.status_code == 400
        assert resp.json()["status"] == "error"

    def test_explicit_source(self, client):
        resp = _upload(client, CSV_2025, source="fidelity-positions-csv")
        assert resp.status_code == 200
        assert resp.json()["status"] == "ok"

    def test_explicit_source_mismatched_file_400(self, client):
        # A fina file declared as a Fidelity export must error, not fall back
        # to detection — the picker's declared intent wins.
        resp = _upload(client, CSV_FINA, source="fidelity-positions-csv")
        assert resp.status_code == 400
        assert "Fidelity" in resp.json()["error"]

    def test_unknown_source_400(self, client):
        resp = _upload(client, CSV_2025, source="nope")
        assert resp.status_code == 400
        assert "Unknown import source" in resp.json()["error"]


class TestImportSizeLimit:
    """The import reads its body under a byte cap (ISSUE-1259).

    It used to take ``UploadFile`` and apply no limit, so any size was read
    and parsed before anything could refuse it.
    """

    def test_declared_length_over_the_cap_is_refused_unread(self, client):
        from istota.money import routes

        resp = client.post(
            "/api/money/portfolio/import",
            content=b"--b\r\n" + b"x" * 16,
            headers={
                "content-type": "multipart/form-data; boundary=b",
                "content-length": str(routes.PORTFOLIO_IMPORT_MAX_BYTES * 2),
            },
        )
        assert resp.status_code == 413, resp.text
        assert resp.json()["status"] == "error"

    def test_upload_over_a_lowered_cap_writes_nothing(self, client, monkeypatch):
        from istota.money import routes

        monkeypatch.setattr(routes, "PORTFOLIO_IMPORT_MAX_BYTES", 256)
        resp = _upload(client, CSV_2025)
        assert resp.status_code == 413, resp.text
        assert "256 bytes" in resp.json()["error"]
        snaps = client.get("/api/money/portfolio/snapshots").json()["snapshots"]
        assert snaps == []

    def test_a_part_not_named_file_is_400(self, client):
        resp = client.post(
            "/api/money/portfolio/import",
            files={"attachment": ("positions.csv", b"a,b\n", "text/csv")},
        )
        assert resp.status_code == 400, resp.text
        assert "attachment" in resp.json()["error"]


class TestReadRoutes:
    def test_snapshots_and_detail(self, client):
        _upload(client, CSV_2025)
        snaps = client.get("/api/money/portfolio/snapshots").json()["snapshots"]
        assert len(snaps) == 1
        detail = client.get(f"/api/money/portfolio/snapshots/{snaps[0]['id']}")
        assert detail.status_code == 200
        assert detail.json()["summary"]["total_value"] > 0

    def test_snapshot_detail_404(self, client):
        assert client.get("/api/money/portfolio/snapshots/99").status_code == 404

    def test_summary_latest_and_empty(self, client):
        resp = client.get("/api/money/portfolio/summary")
        assert resp.status_code == 200
        assert resp.json()["summary"] is None
        _upload(client, CSV_2025)
        resp = client.get("/api/money/portfolio/summary")
        summary = resp.json()["summary"]
        assert summary["total_value"] > 0
        assert summary["by_asset_class"]
        assert summary["holdings"][0]["symbol"]

    def test_summary_gain_skips_accounts_without_a_cost_basis(self, client, tmp_path):
        """ISSUE-1050, through the importer: Fidelity writes `--` for an
        account that reports no cost basis, and that account's value stays
        out of the holding's gain."""
        header = CSV_2025.read_text(encoding="utf-8-sig").splitlines()[0]
        csv = tmp_path / "Portfolio_Positions_Mixed_Basis.csv"
        csv.write_text(
            "\n".join([
                header,
                'X11110000,Taxable Brokerage,VTI,VANGUARD TOTAL STK,20,$300.00 ,$1.00 ,'
                '"$6,000.00 ",$20.00 ,0.33%,"$1,000.00 ",20.00%,50.00%,"$5,000.00 ",$250.00 ,Cash',
                'X22220000,Health Savings,VTI,VANGUARD TOTAL STK,33.333,$300.00 ,$1.00 ,'
                '"$10,000.00 ",$33.33 ,0.33%,--,--,100.00%,--,--,Cash',
                ",,,,,,,,,,,,,,,",
                "Date downloaded Apr-09-2025 6:30 p.m ET,,,,,,,,,,,,,,,",
            ]) + "\n",
            encoding="utf-8",
        )
        assert _upload(client, csv).status_code == 200
        summary = client.get("/api/money/portfolio/summary").json()["summary"]
        vti = next(h for h in summary["holdings"] if h["symbol"] == "VTI")
        assert vti["value"] == 16000.0
        assert vti["gain"] == pytest.approx(1000.0)
        assert vti["gain_pct"] == pytest.approx(0.2)
        assert vti["gain_partial"] is True

    def test_history(self, client):
        _upload(client, CSV_FINA)
        resp = client.get("/api/money/portfolio/history?group_by=asset_class")
        body = resp.json()
        assert len(body["series"]) == 3
        assert "groups" in body["series"][0]

    def test_history_bad_group_by(self, client):
        assert client.get("/api/money/portfolio/history?group_by=zzz").status_code == 400

    def test_diff(self, client):
        _upload(client, CSV_FINA)
        snaps = client.get("/api/money/portfolio/snapshots").json()["snapshots"]
        resp = client.get(
            f"/api/money/portfolio/diff?older={snaps[-1]['id']}&newer={snaps[0]['id']}"
        )
        assert resp.status_code == 200
        assert "changed" in resp.json()["diff"]

    def test_diff_unknown_ids(self, client):
        assert client.get("/api/money/portfolio/diff?older=1&newer=2").status_code == 404

    def test_symbol_history(self, client):
        _upload(client, CSV_FINA)
        resp = client.get("/api/money/portfolio/symbols/vti/history")
        body = resp.json()
        assert body["history"]["symbol"] == "VTI"
        assert len(body["history"]["points"]) == 3


class TestDeleteRoute:
    def test_delete(self, client):
        first = _upload(client, CSV_2025).json()
        resp = client.delete(f"/api/money/portfolio/snapshots/{first['snapshot_id']}")
        assert resp.status_code == 200
        assert client.get("/api/money/portfolio/snapshots").json()["snapshots"] == []

    def test_delete_404(self, client):
        assert client.delete("/api/money/portfolio/snapshots/99").status_code == 404


class TestAccountRoutes:
    def test_list_and_patch(self, client):
        _upload(client, CSV_2026)
        accounts = client.get("/api/money/portfolio/accounts").json()["accounts"]
        acct = next(a for a in accounts if a["account_name"] == "Taxable Brokerage")
        resp = client.patch(
            f"/api/money/portfolio/accounts/{acct['id']}",
            json={"group": "Alice", "account_type": "brokerage", "excluded": True},
        )
        assert resp.status_code == 200
        updated = resp.json()["account"]
        assert updated["group"] == "Alice"
        assert updated["account_type"] == "brokerage"
        assert updated["excluded"] is True

    def test_patch_unknown_key_400(self, client):
        _upload(client, CSV_2026)
        accounts = client.get("/api/money/portfolio/accounts").json()["accounts"]
        resp = client.patch(
            f"/api/money/portfolio/accounts/{accounts[0]['id']}",
            json={"nope": 1},
        )
        assert resp.status_code == 400

    def test_patch_bad_types_400(self, client):
        _upload(client, CSV_2026)
        accounts = client.get("/api/money/portfolio/accounts").json()["accounts"]
        resp = client.patch(
            f"/api/money/portfolio/accounts/{accounts[0]['id']}",
            json={"excluded": "yes"},
        )
        assert resp.status_code == 400

    def test_patch_missing_404(self, client):
        resp = client.patch("/api/money/portfolio/accounts/99", json={"group": "X"})
        assert resp.status_code == 404


class TestClassificationRoutes:
    def test_list_put_delete(self, client):
        resp = client.get("/api/money/portfolio/classifications")
        seeded = resp.json()["classifications"]
        assert any(c["symbol"] == "VTI" for c in seeded)
        resp = client.put(
            "/api/money/portfolio/classifications/goog",
            json={"asset_class": "Stocks", "sub_class": "Technology", "geography": "US"},
        )
        assert resp.status_code == 200
        assert resp.json()["classification"]["symbol"] == "GOOG"
        resp = client.delete("/api/money/portfolio/classifications/GOOG")
        assert resp.status_code == 200
        resp = client.delete("/api/money/portfolio/classifications/GOOG")
        assert resp.status_code == 404

    def test_put_requires_asset_class(self, client):
        resp = client.put(
            "/api/money/portfolio/classifications/goog",
            json={"sub_class": "Technology"},
        )
        assert resp.status_code == 400

    def test_put_rejects_control_chars(self, client):
        resp = client.put(
            "/api/money/portfolio/classifications/goog",
            json={"asset_class": "Sto\x00cks"},
        )
        assert resp.status_code == 400

    def test_excluded_account_changes_summary(self, client):
        _upload(client, CSV_2026)
        before = client.get("/api/money/portfolio/summary").json()["summary"]["total_value"]
        accounts = client.get("/api/money/portfolio/accounts").json()["accounts"]
        acct = next(a for a in accounts if a["account_name"] == "Reserve")
        client.patch(
            f"/api/money/portfolio/accounts/{acct['id']}", json={"excluded": True}
        )
        after = client.get("/api/money/portfolio/summary").json()["summary"]["total_value"]
        assert after == pytest.approx(before - 1000.37)


class TestEnsureInitialisedCreatesPortfolioSchema:
    def test_tables_exist_after_ensure(self, tmp_path):
        from istota.money._migrate import ensure_initialised

        ctx = UserContext(data_dir=tmp_path, ledgers=[])
        ensure_initialised(ctx)
        conn = sqlite3.connect(str(ctx.db_path))
        try:
            rows = conn.execute(
                "SELECT name FROM sqlite_master WHERE name='portfolio_snapshots'"
            ).fetchall()
            assert rows
            # seed ran too
            assert portfolio.list_classifications(conn)
        finally:
            conn.close()


class TestAutoClassification:
    def _variant(self, tmp_path, replacements):
        text = CSV_2025.read_text(encoding="utf-8-sig")
        for old, new in replacements.items():
            text = text.replace(old, new)
        p = tmp_path / "variant.csv"
        p.write_text(text, encoding="utf-8")
        return p

    def test_import_heuristic_classifies_new_fund(self, client, tmp_path):
        # VGIT -> ZZZQ keeps its TREAS description, so the offline
        # heuristic classifies it with no lookup (conftest disables fetch).
        variant = self._variant(tmp_path, {"VGIT": "ZZZQ"})
        body = _upload(client, variant).json()
        assert body["status"] == "ok"
        classified = {c["symbol"]: c for c in body["auto_classified"]}
        assert classified["ZZZQ"]["asset_class"] == "Fixed Income"
        assert classified["ZZZQ"]["method"] == "heuristic"
        assert "ZZZQ" not in body["unclassified_symbols"]
        rows = client.get("/api/money/portfolio/classifications").json()
        row = next(c for c in rows["classifications"] if c["symbol"] == "ZZZQ")
        assert row["source"] == "auto"

    def test_import_lookup_classifies_equity(self, client, tmp_path, monkeypatch):
        from istota.money import portfolio_autoclass

        monkeypatch.setattr(
            portfolio_autoclass, "fetch_symbol_info",
            lambda s: {"quoteType": "EQUITY", "sector": "Energy",
                       "country": "United States"},
        )
        variant = self._variant(tmp_path, {
            "VGIT": "ZZZQ",
            "VANGUARD SCOTTSDALE FDS INTER TERM TREAS": "OPAQUE HOLDINGS CO",
        })
        body = _upload(client, variant).json()
        classified = {c["symbol"]: c for c in body["auto_classified"]}
        assert classified["ZZZQ"]["method"] == "lookup"
        assert classified["ZZZQ"]["sub_class"] == "Energy"

    def test_import_unresolved_stays_unclassified(self, client, tmp_path):
        variant = self._variant(tmp_path, {
            "VGIT": "ZZZQ",
            "VANGUARD SCOTTSDALE FDS INTER TERM TREAS": "OPAQUE HOLDINGS CO",
        })
        body = _upload(client, variant).json()
        assert "ZZZQ" in body["unclassified_symbols"]
        assert body["auto_classified"] == []

    def test_backfill_endpoint(self, client, tmp_path, monkeypatch):
        from istota.money import portfolio_autoclass

        variant = self._variant(tmp_path, {
            "VGIT": "ZZZQ",
            "VANGUARD SCOTTSDALE FDS INTER TERM TREAS": "OPAQUE HOLDINGS CO",
        })
        _upload(client, variant)
        monkeypatch.setattr(
            portfolio_autoclass, "fetch_symbol_info",
            lambda s: {"quoteType": "EQUITY", "sector": "Energy",
                       "country": "Germany"},
        )
        resp = client.post("/api/money/portfolio/classifications/auto")
        assert resp.status_code == 200
        body = resp.json()
        classified = {c["symbol"]: c for c in body["classified"]}
        assert classified["ZZZQ"]["geography"] == "Germany"
        rows = client.get("/api/money/portfolio/classifications").json()
        row = next(c for c in rows["classifications"] if c["symbol"] == "ZZZQ")
        assert row["source"] == "auto"

    def test_backfill_endpoint_empty_portfolio(self, client):
        resp = client.post("/api/money/portfolio/classifications/auto")
        assert resp.status_code == 200
        body = resp.json()
        assert body["classified"] == []
        assert body["unresolved"] == []

    def test_fina_import_classifies_once_across_every_snapshot(
        self, client, tmp_path, monkeypatch,
    ):
        """The fina history file parses into one snapshot per export date, and
        an unresolvable symbol writes no row — so classifying per snapshot
        re-fetched the same symbols on every one of them. This is the
        advertised one-time migration, i.e. the worst case."""
        from istota.money import portfolio_autoclass

        calls = []

        def fetch(symbol, **kwargs):
            calls.append(symbol)
            return None  # never resolvable, so nothing suppresses a re-fetch

        monkeypatch.setattr(portfolio_autoclass, "fetch_symbol_info", fetch)
        text = CSV_FINA.read_text(encoding="utf-8-sig").replace(
            "VANGUARD INDEX FDS TOTAL STK", "OPAQUE HOLDINGS CO",
        ).replace(",VTI,", ",ZZZQ,")
        variant = tmp_path / "fina_variant.csv"
        variant.write_text(text, encoding="utf-8")

        body = _upload(client, variant).json()
        assert body["imported"] == 3
        assert calls == ["ZZZQ"]
        # every ok result still reports its own leftovers
        for r in body["results"]:
            if r["status"] == "ok":
                assert r["unclassified_symbols"] == ["ZZZQ"]
                assert r["auto_classified"] == []

    def test_backfill_refuses_a_concurrent_run(self, client, tmp_path, monkeypatch):
        """Two clients, or the card plus an in-flight import, otherwise pay
        for the same lookups twice."""
        import threading

        from istota.money import portfolio_autoclass

        variant = self._variant(tmp_path, {
            "VGIT": "ZZZQ",
            "VANGUARD SCOTTSDALE FDS INTER TERM TREAS": "OPAQUE HOLDINGS CO",
        })
        _upload(client, variant)
        in_lookup = threading.Event()
        release = threading.Event()

        def fetch(symbol, **kwargs):
            in_lookup.set()
            release.wait(5)
            return None

        monkeypatch.setattr(portfolio_autoclass, "fetch_symbol_info", fetch)
        first: list = []
        worker = threading.Thread(
            target=lambda: first.append(
                client.post("/api/money/portfolio/classifications/auto")
            )
        )
        worker.start()
        try:
            assert in_lookup.wait(5)
            second = client.post("/api/money/portfolio/classifications/auto")
            assert second.status_code == 409
        finally:
            release.set()
            worker.join(10)
        assert first[0].status_code == 200

    def test_backfill_reports_a_dead_lookup_tier(self, client, tmp_path, monkeypatch):
        from istota.money import portfolio_autoclass

        variant = self._variant(tmp_path, {
            "VGIT": "ZZZQ",
            "VANGUARD SCOTTSDALE FDS INTER TERM TREAS": "OPAQUE HOLDINGS CO",
        })
        _upload(client, variant)
        monkeypatch.setattr(
            portfolio_autoclass, "lookup_backend_available", lambda: False
        )
        body = client.post("/api/money/portfolio/classifications/auto").json()
        assert body["unresolved"] == ["ZZZQ"]
        assert body["lookups_available"] is False

    def test_operator_gate_skips_the_third_party_lookup(
        self, tmp_path, monkeypatch,
    ):
        """[money] autoclass_lookup = false keeps held symbols off the wire;
        the offline heuristics still run."""
        from istota.money import portfolio_autoclass

        calls = []
        monkeypatch.setattr(
            portfolio_autoclass, "fetch_symbol_info",
            lambda s, **kw: calls.append(s) or {"quoteType": "EQUITY"},
        )
        db_path = tmp_path / "data" / "money.db"
        db_path.parent.mkdir(parents=True)
        init_db(db_path)
        ctx = UserContext(
            data_dir=tmp_path, ledgers=[], db_path=db_path,
            autoclass_lookup=False,
        )
        app = FastAPI()
        app.include_router(router, prefix="/api/money")
        app.dependency_overrides[require_auth] = lambda: {"username": "alice"}
        app.dependency_overrides[get_user_config] = lambda: ctx
        gated = TestClient(app)
        text = CSV_2025.read_text(encoding="utf-8-sig").replace("VGIT", "ZZZQ")
        variant = tmp_path / "gated.csv"
        variant.write_text(text, encoding="utf-8")
        body = _upload(gated, variant).json()
        assert calls == []
        # ZZZQ keeps its TREAS description, so the offline tier still places it
        assert [c["symbol"] for c in body["auto_classified"]] == ["ZZZQ"]

    def test_classifications_carry_source(self, client):
        rows = client.get("/api/money/portfolio/classifications").json()
        assert all(c["source"] == "seed" for c in rows["classifications"])
        resp = client.put(
            "/api/money/portfolio/classifications/zzzt",
            json={"asset_class": "Stocks"},
        )
        assert resp.json()["classification"]["source"] == "user"
