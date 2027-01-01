"""Tests for the invoice action routes: mark-paid, mark-pending, PDF download.

These operate on the file-based work-entry store (``data_dir``) and the
generated-PDF directory, so they don't need a seeded invoicing config.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from istota.money import db as money_db
from istota.money.cli import UserContext
from istota.money.routes import get_user_config, require_auth, router, verify_origin
from istota.money.work import (
    add_work_entry,
    assign_invoice_number,
    get_entries_for_invoice,
    mark_paid,
)


@pytest.fixture
def make_client(tmp_path: Path):
    def _factory(invoicing_config_path: Path | None = None) -> TestClient:
        ctx = UserContext(
            data_dir=tmp_path,
            ledgers=[],
            db_path=tmp_path / "data" / "money.db",
            invoicing_config_path=invoicing_config_path,
            user_root=tmp_path,
        )
        return _app_client(ctx)
    return _factory


def _app_client(ctx: UserContext) -> TestClient:
    ctx.db_path.parent.mkdir(parents=True, exist_ok=True)
    money_db.init_db(ctx.db_path)
    app = FastAPI()
    app.include_router(router, prefix="/api/money")
    app.dependency_overrides[require_auth] = lambda: {"username": "alice"}
    app.dependency_overrides[get_user_config] = lambda: ctx
    app.dependency_overrides[verify_origin] = lambda: None
    return TestClient(app)


def _write_invoicing_config(data_dir: Path, invoice_output: str) -> Path:
    cfg = data_dir / "invoicing.toml"
    cfg.write_text(
        'accounting_path = "."\n'
        'next_invoice_number = 1\n'
        f'invoice_output = "{invoice_output}"\n\n'
        '[company]\nname = "My Co"\naddress = "123 Main"\n\n'
        '[clients.acme]\nname = "Acme Corp"\nterms = 30\n\n'
        '[services.dev]\ndisplay_name = "Dev"\nrate = 150\n'
    )
    return cfg


def _seed_invoice(data_dir: Path, number: str = "INV-000001") -> None:
    add_work_entry(data_dir, "2026-03-01", "acme", "dev", qty=8)
    add_work_entry(data_dir, "2026-03-02", "acme", "dev", qty=4)
    assign_invoice_number(data_dir, [1, 2], number)


class TestInvoiceListDate:
    """ISSUE-256: the `date` column is the invoice's date, not its first work.

    It used to be the *earliest* work billed, which on a month invoiced in
    arrears is weeks off and is not the invoice's date under any reading.
    """

    def test_shows_the_stored_issue_date(self, make_client, tmp_path):
        add_work_entry(tmp_path, "2026-03-01", "acme", "dev", qty=8)
        add_work_entry(tmp_path, "2026-03-20", "acme", "dev", qty=4)
        assign_invoice_number(tmp_path, [1, 2], "INV-000001", date(2026, 4, 1))

        client = make_client(_write_invoicing_config(tmp_path, "invoices"))
        resp = client.get("/api/money/invoices")
        assert resp.status_code == 200
        invoices = resp.json()["invoices"]
        assert invoices[0]["date"] == "2026-04-01"

    def test_a_legacy_invoice_shows_its_latest_work(self, make_client, tmp_path):
        """An invoice imported with no stored date was issued no earlier than
        its latest work; the earliest work is the wrong guess."""
        work_dir = tmp_path / "invoices" / "work"
        work_dir.mkdir(parents=True)
        (work_dir / "2026.toml").write_text(
            '[[entries]]\nuid = "a"\ndate = 2026-03-01\nclient = "acme"\n'
            'service = "dev"\nqty = 8\ninvoice = "INV-000001"\n\n'
            '[[entries]]\nuid = "b"\ndate = 2026-03-20\nclient = "acme"\n'
            'service = "dev"\nqty = 4\ninvoice = "INV-000001"\n'
        )

        client = make_client(_write_invoicing_config(tmp_path, "invoices"))
        invoices = client.get("/api/money/invoices").json()["invoices"]
        assert invoices[0]["date"] == "2026-03-20"


class TestMarkPaid:
    def test_mark_paid_sets_paid_date(self, make_client, tmp_path):
        _seed_invoice(tmp_path)
        client = make_client()
        resp = client.post("/api/money/invoices/INV-000001/mark-paid", json={})
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "ok"
        assert data["count"] == 2
        entries = get_entries_for_invoice(tmp_path, "INV-000001")
        assert all(e.paid_date is not None for e in entries)

    def test_mark_paid_with_explicit_date(self, make_client, tmp_path):
        _seed_invoice(tmp_path)
        client = make_client()
        resp = client.post(
            "/api/money/invoices/INV-000001/mark-paid",
            json={"paid_date": "2026-04-15"},
        )
        assert resp.status_code == 200
        assert resp.json()["paid_date"] == "2026-04-15"
        entries = get_entries_for_invoice(tmp_path, "INV-000001")
        assert all(e.paid_date == date(2026, 4, 15) for e in entries)

    def test_mark_paid_unknown_invoice_404(self, make_client, tmp_path):
        _seed_invoice(tmp_path)
        client = make_client()
        resp = client.post("/api/money/invoices/INV-999999/mark-paid", json={})
        assert resp.status_code == 404


class TestMarkPending:
    def test_mark_pending_clears_paid_date_keeps_invoice(self, make_client, tmp_path):
        _seed_invoice(tmp_path)
        mark_paid(tmp_path, "INV-000001", "2026-04-15")
        client = make_client()
        resp = client.post("/api/money/invoices/INV-000001/mark-pending", json={})
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "ok"
        assert data["count"] == 2
        entries = get_entries_for_invoice(tmp_path, "INV-000001")
        assert len(entries) == 2
        assert all(e.paid_date is None for e in entries)
        assert all(e.invoice == "INV-000001" for e in entries)

    def test_mark_pending_unknown_invoice_404(self, make_client, tmp_path):
        _seed_invoice(tmp_path)
        client = make_client()
        resp = client.post("/api/money/invoices/INV-999999/mark-pending", json={})
        assert resp.status_code == 404


class TestInvoicePdf:
    def _make_pdf(self, data_dir: Path) -> Path:
        year_dir = data_dir / "invoices" / "generated" / "2026"
        year_dir.mkdir(parents=True)
        pdf = year_dir / "Invoice-000001-04_15_2026.pdf"
        pdf.write_bytes(b"%PDF-1.4 fake")
        return pdf

    def test_download_existing_pdf(self, make_client, tmp_path):
        self._make_pdf(tmp_path)
        client = make_client()
        resp = client.get("/api/money/invoices/INV-000001/pdf")
        assert resp.status_code == 200
        assert resp.headers["content-type"] == "application/pdf"
        assert resp.content.startswith(b"%PDF")

    def test_download_missing_pdf_404(self, make_client, tmp_path):
        client = make_client()
        resp = client.get("/api/money/invoices/INV-000099/pdf")
        assert resp.status_code == 404

    def test_download_honors_config_invoice_output(self, make_client, tmp_path):
        # A non-default invoice_output (relative) must resolve under data_dir,
        # not the hardcoded "invoices/generated" fallback.
        cfg = _write_invoicing_config(tmp_path, "invoices/custom-pdfs")
        year_dir = tmp_path / "invoices" / "custom-pdfs" / "2026"
        year_dir.mkdir(parents=True)
        (year_dir / "Invoice-000001-04_15_2026.pdf").write_bytes(b"%PDF-1.4 fake")

        client = make_client(invoicing_config_path=cfg)
        resp = client.get("/api/money/invoices/INV-000001/pdf")
        assert resp.status_code == 200
        assert resp.headers["content-type"] == "application/pdf"
        assert resp.content.startswith(b"%PDF")

    def test_download_serves_the_bytes_and_headers(self, make_client, tmp_path):
        pdf = self._make_pdf(tmp_path)
        resp = make_client().get("/api/money/invoices/INV-000001/pdf")
        assert resp.status_code == 200
        assert resp.content == b"%PDF-1.4 fake"
        assert resp.headers["content-type"] == "application/pdf"
        assert resp.headers["content-length"] == str(len(b"%PDF-1.4 fake"))
        assert resp.headers["content-disposition"] == f'attachment; filename="{pdf.name}"'
        assert resp.headers["last-modified"]
        assert resp.headers["etag"]


class TestInvoicePdfConfinement:
    """The PDF route opens the file below ``data_dir`` and follows no link.

    The output tree is in the user's workspace, which a task can write, so a
    link planted there would otherwise hand the web process's own files to
    the browser.
    """

    SECRET = b"outside-sentinel-not-an-invoice"

    @pytest.fixture
    def outside(self, tmp_path_factory) -> Path:
        out = tmp_path_factory.mktemp("outside")
        (out / "secret").write_bytes(self.SECRET)
        year = out / "2026"
        year.mkdir()
        (year / "Invoice-000001-04_15_2026.pdf").write_bytes(self.SECRET)
        return out

    def _refused(self, client: TestClient) -> None:
        resp = client.get("/api/money/invoices/INV-000001/pdf")
        assert resp.status_code == 404
        assert self.SECRET not in resp.content

    def test_symlink_leaf_is_refused(self, make_client, tmp_path, outside):
        year_dir = tmp_path / "invoices" / "generated" / "2026"
        year_dir.mkdir(parents=True)
        (year_dir / "Invoice-000001-04_15_2026.pdf").symlink_to(outside / "secret")
        self._refused(make_client())

    def test_symlinked_year_directory_is_refused(self, make_client, tmp_path, outside):
        output = tmp_path / "invoices" / "generated"
        output.mkdir(parents=True)
        (output / "2026").symlink_to(outside / "2026", target_is_directory=True)
        self._refused(make_client())

    def test_symlinked_output_directory_is_refused(self, make_client, tmp_path, outside):
        (tmp_path / "invoices").mkdir()
        (tmp_path / "invoices" / "generated").symlink_to(outside, target_is_directory=True)
        self._refused(make_client())

    def test_absolute_invoice_output_is_refused(self, make_client, tmp_path, outside):
        cfg = _write_invoicing_config(tmp_path, str(outside))
        self._refused(make_client(invoicing_config_path=cfg))

    def test_parent_escape_in_invoice_output_is_refused(self, make_client, tmp_path, outside):
        # tmp_path and `outside` share pytest's base temp dir.
        assert outside.parent == tmp_path.parent
        cfg = _write_invoicing_config(tmp_path, f"../{outside.name}")
        self._refused(make_client(invoicing_config_path=cfg))

    def test_a_real_pdf_beside_a_link_still_downloads(self, make_client, tmp_path, outside):
        year_dir = tmp_path / "invoices" / "generated" / "2026"
        year_dir.mkdir(parents=True)
        (year_dir / "Invoice-000001-01_01_2026.pdf").symlink_to(outside / "secret")
        (year_dir / "Invoice-000001-04_15_2026.pdf").write_bytes(b"%PDF-1.4 real")
        resp = make_client().get("/api/money/invoices/INV-000001/pdf")
        assert resp.status_code == 200
        assert resp.content == b"%PDF-1.4 real"

    def test_money_folder_swapped_for_a_link_is_refused(self, tmp_path, monkeypatch):
        """The walk starts at the user root, not at ``data_dir``.

        ``data_dir`` is checked when the context is built, and a task can swap
        ``money`` for a link between that check and the read.
        """
        from istota.money import routes

        user_root = tmp_path / "Users" / "alice"
        data_dir = user_root / "Istota" / "money"
        data_dir.mkdir(parents=True)
        victim_year = tmp_path / "Users" / "bob" / "Istota" / "money" / "invoices" / "generated" / "2026"
        victim_year.mkdir(parents=True)
        (victim_year / "Invoice-000001-04_15_2026.pdf").write_bytes(self.SECRET)

        ctx = UserContext(
            data_dir=data_dir, ledgers=[], db_path=tmp_path / "db" / "money.db",
            user_root=user_root,
        )
        client = _app_client(ctx)

        def swap(_user_ctx):
            data_dir.rename(data_dir.with_name("money.real"))
            data_dir.symlink_to(victim_year.parents[2], target_is_directory=True)
            return None

        monkeypatch.setattr(routes, "_load_invoicing_config", swap)
        self._refused(client)


class TestInvoiceListConfinement:
    """``has_pdf`` answers from the same no-follow walk as the download."""

    @pytest.fixture
    def outside(self, tmp_path_factory) -> Path:
        out = tmp_path_factory.mktemp("outside")
        year = out / "2026"
        year.mkdir()
        (year / "Invoice-000001-04_15_2026.pdf").write_bytes(b"%PDF outside")
        return out

    def _has_pdf(self, client: TestClient) -> bool:
        rows = client.get("/api/money/invoices").json()["invoices"]
        return {r["invoice_number"]: r["has_pdf"] for r in rows}["INV-000001"]

    def test_linked_year_folder_is_no_pdf(self, make_client, tmp_path, outside):
        _seed_invoice(tmp_path)
        output = tmp_path / "invoices" / "generated"
        output.mkdir(parents=True)
        (output / "2026").symlink_to(outside / "2026", target_is_directory=True)
        client = make_client(_write_invoicing_config(tmp_path, "invoices/generated"))
        assert self._has_pdf(client) is False

    def test_absolute_invoice_output_is_no_pdf(self, make_client, tmp_path, outside):
        _seed_invoice(tmp_path)
        client = make_client(_write_invoicing_config(tmp_path, str(outside)))
        assert self._has_pdf(client) is False

    def test_a_real_pdf_is_listed(self, make_client, tmp_path):
        _seed_invoice(tmp_path)
        year = tmp_path / "invoices" / "generated" / "2026"
        year.mkdir(parents=True)
        (year / "Invoice-000001-04_15_2026.pdf").write_bytes(b"%PDF")
        client = make_client(_write_invoicing_config(tmp_path, "invoices/generated"))
        assert self._has_pdf(client) is True


class TestInvoicePaymentMatches:
    def test_lists_live_reviews_and_sync_dates_with_one_match_read(self, make_client, tmp_path, monkeypatch):
        config = _write_invoicing_config(tmp_path, "invoices")
        for index in range(1, 5):
            add_work_entry(tmp_path, "2026-03-01", "acme", "dev", qty=8)
            assign_invoice_number(tmp_path, [index], f"INV-{index:06d}", date(2026, 3, 2))
        for index in range(2, 5):
            mark_paid(tmp_path, f"INV-{index:06d}", "2026-04-15")
        client = make_client(config)
        with money_db.get_db(tmp_path / "data" / "money.db") as conn:
            # The config is a TOML file the store does not read, so a hand
            # assignment stored no total; matching reads the stored one.
            conn.execute("UPDATE invoices SET total = 1200")
            for index, status, decided_by in [(2, "settled", "auto"), (3, "settled", "user"), (4, "reverted", "auto")]:
                money_db.record_payment_match(
                    conn, ledger_txn_id=str(index) * 32, txn_date="2026-04-15",
                    amount=1200, status=status, decided_by=decided_by,
                    invoice_number=f"INV-{index:06d}",
                )
            for index, candidates in [(5, ["INV-000001", "INV-000002"]), (6, ["INV-000002"])]:
                money_db.record_payment_match(
                    conn, ledger_txn_id=str(index) * 32, txn_date="2026-04-15",
                    amount=1200, status="review", payee="Acme payment",
                    account="Assets:Bank:Checking", candidates=candidates,
                )
        reads = []
        original = money_db.list_payment_matches

        def counted(conn, **kwargs):
            reads.append(kwargs)
            return original(conn, **kwargs)

        monkeypatch.setattr(money_db, "list_payment_matches", counted)
        response = client.get("/api/money/invoices?show_all=true")
        assert response.status_code == 200
        data = response.json()
        assert data["payment_reviews"][0]["ledger_txn_id"] == "5" * 32
        assert len(data["payment_reviews"]) == 1
        assert data["payment_reviews"][0]["candidate_details"] == [
            {"invoice_number": "INV-000001", "client": "acme", "total": 1200, "currency": "USD"},
        ]
        assert data["payment_reviews"][0]["currency"] == "USD"
        invoices = {row["invoice_number"]: row for row in data["invoices"]}
        assert invoices["INV-000002"]["paid_by_sync_date"] == "2026-04-15"
        for number in ["INV-000001", "INV-000003", "INV-000004"]:
            assert "paid_by_sync_date" not in invoices[number]
        assert reads == [{"status": None}]

    @pytest.mark.parametrize("action", ["settle", "dismiss"])
    def test_list_review_actions_update_the_same_record(self, make_client, tmp_path, action):
        from istota import db
        from istota.config import Config

        _seed_invoice(tmp_path)
        client = make_client(_write_invoicing_config(tmp_path, "invoices"))
        framework = tmp_path / "framework.db"
        db.init_db(framework)
        client.app.state.istota_config = Config(db_path=framework)
        ident = "a" * 32
        with money_db.get_db(tmp_path / "data" / "money.db") as conn:
            money_db.record_payment_match(
                conn, ledger_txn_id=ident, txn_date="2026-04-15", amount=1800,
                status="review", account="Assets:Bank:Checking", candidates=["INV-000001"],
            )
        reviews = client.get("/api/money/invoices").json()["payment_reviews"]
        assert len(reviews) == 1
        response = client.post(
            f"/api/money/invoices/review/{reviews[0]['ledger_txn_id']}/{action}",
            json={"invoice_number": reviews[0]["candidate_details"][0]["invoice_number"]},
        )
        assert response.status_code == 200
        data = client.get("/api/money/invoices?show_all=true").json()
        assert data["payment_reviews"] == []
        assert "paid_by_sync_date" not in data["invoices"][0]
        assert data["invoices"][0]["status"] == ("paid" if action == "settle" else "outstanding")

    def test_no_config_has_no_reviews(self, make_client):
        assert make_client().get("/api/money/invoices").json()["payment_reviews"] == []


class TestInvoiceRowFields:
    """#755: GET /invoices carries the void record and whether a PDF exists."""

    def _issue(self, data_dir: Path, number: str, total: float, *, pdf: bool = True) -> str:
        from istota.money.work import create_invoice, load_work_entries, write_transaction

        add_work_entry(data_dir, "2026-03-01", "acme", "dev", qty=1, description=number)
        uid = next(e.uid for e in load_work_entries(data_dir) if e.description == number)
        pdf_path = ""
        if pdf:
            year_dir = data_dir / "invoices" / "2026"
            year_dir.mkdir(parents=True, exist_ok=True)
            path = year_dir / f"Invoice-{number[4:]}-03_02_2026.pdf"
            path.write_bytes(b"%PDF-1.4")
            pdf_path = str(path)
        with write_transaction(data_dir) as conn:
            create_invoice(
                conn, number=number, client="acme", entity="", group_name="",
                issue_date=date(2026, 3, 2), total=total, entry_uids=[uid], pdf_path=pdf_path,
            )
        return pdf_path

    def _client(self, make_client, tmp_path):
        from istota.money.core.invoicing import void_invoice_with_cleanup

        self._issue(tmp_path, "INV-000001", 2300.0)
        self._issue(tmp_path, "INV-000002", 1200.0)
        self._issue(tmp_path, "INV-000003", 1100.0, pdf=False)
        void_invoice_with_cleanup(
            tmp_path, "INV-000001", invoice_output_dir=tmp_path / "invoices",
            reason="two jobs", replaced_by=["INV-000002", "INV-000003"],
        )
        return make_client(_write_invoicing_config(tmp_path, "invoices"))

    def test_rows_carry_status_void_record_and_has_pdf(self, make_client, tmp_path):
        client = self._client(make_client, tmp_path)
        data = client.get("/api/money/invoices").json()
        rows = {row["invoice_number"]: row for row in data["invoices"]}

        voided = rows["INV-000001"]
        assert voided["status"] == "voided"
        assert voided["voided_at"]
        assert voided["void_reason"] == "two jobs"
        assert voided["replaced_by"] == ["INV-000002", "INV-000003"]
        assert voided["total"] == 2300.0
        # The renamed VOID copy is still the invoice's PDF.
        assert voided["has_pdf"] is True

        assert rows["INV-000002"]["status"] == "outstanding"
        assert rows["INV-000002"]["has_pdf"] is True
        assert rows["INV-000002"]["voided_at"] is None
        assert rows["INV-000002"]["void_reason"] == ""
        assert rows["INV-000002"]["replaced_by"] == []
        assert rows["INV-000003"]["has_pdf"] is False

        assert data["invoice_count"] == 3
        assert data["outstanding_count"] == 2

    def test_totals_are_the_stored_snapshot(self, make_client, tmp_path):
        client = self._client(make_client, tmp_path)
        rows = {r["invoice_number"]: r for r in client.get("/api/money/invoices").json()["invoices"]}
        # One hour of dev at the config's 150 would be 150; the invoice billed 1200.
        assert rows["INV-000002"]["total"] == 1200.0

    def test_has_pdf_reads_stored_paths_and_lists_the_tree_once(
        self, make_client, tmp_path, monkeypatch,
    ):
        from istota.money import routes
        from istota.money.core import invoicing

        self._issue(tmp_path, "INV-000001", 100.0)
        stored = Path(self._issue(tmp_path, "INV-000002", 100.0))
        stored.unlink()
        self._issue(tmp_path, "INV-000003", 100.0, pdf=False)
        self._issue(tmp_path, "INV-000004", 100.0, pdf=False)
        # A PDF on disk for a row that recorded none, as an import before the
        # path was stored would leave.
        (tmp_path / "invoices" / "2026" / "Invoice-000004-03_02_2026.pdf").write_bytes(b"%PDF")
        client = make_client(_write_invoicing_config(tmp_path, "invoices"))

        def no_glob(*args, **kwargs):
            raise AssertionError("has_pdf globbed per invoice")

        listings = []
        real_names = routes._invoice_pdf_names

        def counting(output_dir):
            listings.append(output_dir)
            return real_names(output_dir)

        monkeypatch.setattr(invoicing, "find_invoice_pdf", no_glob)
        monkeypatch.setattr(routes, "_invoice_pdf_names", counting)
        rows = {
            r["invoice_number"]: r["has_pdf"]
            for r in client.get("/api/money/invoices").json()["invoices"]
        }

        assert rows == {
            "INV-000001": True, "INV-000002": False,
            "INV-000003": False, "INV-000004": True,
        }
        assert len(listings) == 1

    def test_include_voided_false_filters_them_out(self, make_client, tmp_path):
        client = self._client(make_client, tmp_path)
        data = client.get("/api/money/invoices?include_voided=false").json()
        assert [row["invoice_number"] for row in data["invoices"]] == ["INV-000002", "INV-000003"]
        assert data["outstanding_count"] == 2

    def test_a_voided_invoice_cannot_be_marked_paid(self, make_client, tmp_path):
        client = self._client(make_client, tmp_path)
        resp = client.post("/api/money/invoices/INV-000001/mark-paid", json={})
        assert resp.status_code == 404

    def test_the_voided_pdf_still_downloads(self, make_client, tmp_path):
        client = self._client(make_client, tmp_path)
        resp = client.get("/api/money/invoices/INV-000001/pdf")
        assert resp.status_code == 200
        assert "VOID" in resp.headers["content-disposition"]


# =============================================================================
# #756: generate, void and create from the web
# =============================================================================


@pytest.fixture
def fake_pdf(monkeypatch):
    """Render PDFs as a few bytes on disk, recording each path written."""
    from istota.money.core import invoicing as invoicing_mod

    written: list[Path] = []

    def _fake(html, output_path, **kwargs):
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_bytes(b"%PDF-1.4")
        written.append(output_path)

    monkeypatch.setattr(invoicing_mod, "generate_invoice_pdf", _fake)
    return written


def _invoices_in_db(data_dir: Path) -> list[str]:
    from istota.money.work import list_invoices

    return [r.number for r in list_invoices(data_dir)]


def _entry(data_dir: Path, description: str):
    from istota.money.work import load_work_entries

    return next(e for e in load_work_entries(data_dir) if e.description == description)


def _add(data_dir: Path, description: str, *, day: str = "2026-03-01", qty: float = 8):
    add_work_entry(data_dir, day, "acme", "dev", qty=qty, description=description)
    return _entry(data_dir, description)


class TestGenerateRoute:
    URL = "/api/money/invoices/generate"

    def _client(self, make_client, tmp_path):
        return make_client(_write_invoicing_config(tmp_path, "invoices"))

    def test_dry_run_previews_and_writes_nothing(self, make_client, tmp_path, fake_pdf):
        first = _add(tmp_path, "first")
        second = _add(tmp_path, "second", qty=4)
        client = self._client(make_client, tmp_path)

        resp = client.post(self.URL, json={"dry_run": True})

        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "ok"
        assert data["dry_run"] is True
        assert data["notifications"] == "none"
        [invoice] = data["invoices"]
        assert invoice["invoice_number"] == "INV-000001"
        assert invoice["total"] == 1800.0
        assert invoice["entry_uids"] == [first.uid, second.uid]
        assert invoice["entry_descriptions"] == ["first", "second"]
        assert "file" not in invoice
        assert data["refused"] == []
        assert fake_pdf == []
        assert _invoices_in_db(tmp_path) == []
        assert not _entry(tmp_path, "first").invoice

    def test_commit_issues_the_previewed_invoice(self, make_client, tmp_path, fake_pdf):
        _add(tmp_path, "first")
        _add(tmp_path, "second", qty=4)
        client = self._client(make_client, tmp_path)
        preview = client.post(self.URL, json={"dry_run": True}).json()

        resp = client.post(self.URL, json={"dry_run": False})

        assert resp.status_code == 200
        data = resp.json()
        assert data["dry_run"] is False
        assert [i["total"] for i in data["invoices"]] == [i["total"] for i in preview["invoices"]]
        assert _invoices_in_db(tmp_path) == ["INV-000001"]
        assert _entry(tmp_path, "first").invoice == "INV-000001"
        assert len(fake_pdf) == 1 and fake_pdf[0].is_file()
        listed = client.get("/api/money/invoices").json()["invoices"]
        assert listed[0]["has_pdf"] is True

    def test_named_entry_with_current_etag_bills_only_that_entry(
        self, make_client, tmp_path, fake_pdf,
    ):
        from istota.money.work import entry_etag

        chosen = _add(tmp_path, "chosen")
        _add(tmp_path, "other", day="2026-02-01")
        client = self._client(make_client, tmp_path)

        resp = client.post(self.URL, json={
            "entry_uids": [chosen.uid], "etags": {chosen.uid: entry_etag(chosen)},
            "dry_run": False,
        })

        assert resp.status_code == 200
        assert resp.json()["invoices"][0]["entry_uids"] == [chosen.uid]
        assert _entry(tmp_path, "chosen").invoice == "INV-000001"
        assert not _entry(tmp_path, "other").invoice

    @pytest.mark.parametrize("dry_run", [True, False])
    def test_stale_etag_is_409_and_generates_nothing(
        self, make_client, tmp_path, fake_pdf, dry_run,
    ):
        from istota.money.work import entry_etag, update_work_entry_by_uid

        entry = _add(tmp_path, "edited")
        stale = entry_etag(entry)
        update_work_entry_by_uid(tmp_path, entry.uid, qty=9)
        client = self._client(make_client, tmp_path)

        resp = client.post(self.URL, json={
            "entry_uids": [entry.uid], "etags": {entry.uid: stale, "gone": "abc"},
            "dry_run": dry_run,
        })

        assert resp.status_code == 409
        assert sorted(resp.json()["stale"]) == sorted([entry.uid, "gone"])
        assert fake_pdf == []
        assert _invoices_in_db(tmp_path) == []

    def test_unknown_entry_is_404(self, make_client, tmp_path, fake_pdf):
        _add(tmp_path, "real")
        client = self._client(make_client, tmp_path)
        resp = client.post(self.URL, json={"entry_uids": ["nope"], "dry_run": False})
        assert resp.status_code == 404
        assert "nope" in resp.json()["error"]
        assert _invoices_in_db(tmp_path) == []

    def test_already_invoiced_entry_is_409(self, make_client, tmp_path, fake_pdf):
        entry = _add(tmp_path, "billed")
        client = self._client(make_client, tmp_path)
        assert client.post(self.URL, json={"dry_run": False}).status_code == 200

        resp = client.post(self.URL, json={"entry_uids": [entry.uid], "dry_run": False})

        assert resp.status_code == 409
        assert "already invoiced" in resp.json()["error"]
        assert _invoices_in_db(tmp_path) == ["INV-000001"]

    def test_nothing_to_bill_is_an_empty_list(self, make_client, tmp_path, fake_pdf):
        client = self._client(make_client, tmp_path)
        resp = client.post(self.URL, json={"dry_run": True})
        assert resp.status_code == 200
        assert resp.json()["invoices"] == []

    @pytest.mark.parametrize("body", [
        {},
        {"dry_run": "yes"},
        {"dry_run": False, "entry_uids": []},
        {"dry_run": False, "entry_uids": "u1"},
        {"dry_run": False, "entry_uids": [1]},
        {"dry_run": False, "period": "2026-13"},
        {"dry_run": False, "period": 202603},
        {"dry_run": False, "client": 3},
        {"dry_run": False, "etags": ["u1"]},
        {"dry_run": False, "etags": {"u1": 5}},
        ["dry_run"],
    ])
    def test_invalid_body_is_400(self, make_client, tmp_path, fake_pdf, body):
        _add(tmp_path, "work")
        client = self._client(make_client, tmp_path)
        resp = client.post(self.URL, json=body)
        assert resp.status_code == 400
        assert fake_pdf == []
        assert _invoices_in_db(tmp_path) == []

    def test_no_invoicing_config_is_400(self, make_client, tmp_path, fake_pdf):
        _add(tmp_path, "work")
        resp = make_client().post(self.URL, json={"dry_run": False})
        assert resp.status_code == 400
        assert _invoices_in_db(tmp_path) == []

    def test_a_linked_year_folder_gets_no_pdf(
        self, make_client, tmp_path, tmp_path_factory, monkeypatch,
    ):
        """ISSUE-775: generation passes the user root, so the PDF goes through
        the no-follow walk even when the output folder is outside ``accounting_path``."""
        from tests.support import weasyprint_stub

        weasyprint_stub.install(monkeypatch)
        outside = tmp_path_factory.mktemp("outside")
        cfg = _write_invoicing_config(tmp_path, "invoices/generated")
        cfg.write_text(cfg.read_text().replace('accounting_path = "."', 'accounting_path = "books"'))
        (tmp_path / "books").mkdir()
        output = tmp_path / "invoices" / "generated"
        output.mkdir(parents=True)
        (output / str(date.today().year)).symlink_to(outside, target_is_directory=True)
        _add(tmp_path, "work", day=date.today().isoformat())

        resp = make_client(cfg).post(self.URL, json={"dry_run": False})
        assert resp.status_code == 500
        assert list(outside.iterdir()) == []
        assert _invoices_in_db(tmp_path) == []

    @pytest.mark.parametrize("output", ["/elsewhere/invoices", "../elsewhere"])
    def test_invoice_output_outside_the_money_folder_is_400(
        self, make_client, tmp_path, fake_pdf, output,
    ):
        _add(tmp_path, "work")
        client = make_client(_write_invoicing_config(tmp_path, output))
        resp = client.post(self.URL, json={"dry_run": False})
        assert resp.status_code == 400
        assert "inside the money folder" in resp.json()["error"]
        assert fake_pdf == []
        assert _invoices_in_db(tmp_path) == []


def _issue(client, *, qty: float = 8) -> str:
    resp = client.post("/api/money/invoices", json={
        "client": "acme", "items": [{"service": "dev", "qty": qty, "description": "work"}],
    })
    assert resp.status_code == 200, resp.text
    return resp.json()["invoice"]["invoice_number"]


class TestVoidRoute:
    def _client(self, make_client, tmp_path):
        return make_client(_write_invoicing_config(tmp_path, "invoices"))

    def test_void_open_invoice(self, make_client, tmp_path, fake_pdf):
        client = self._client(make_client, tmp_path)
        number = _issue(client)
        replacement = _issue(client, qty=4)

        resp = client.post(f"/api/money/invoices/{number}/void", json={
            "reason": "wrong hours", "replaced_by": [replacement],
        })

        assert resp.status_code == 200
        invoice = resp.json()["invoice"]
        assert invoice["invoice_number"] == number
        assert invoice["status"] == "voided"
        assert invoice["voided_at"]
        assert invoice["void_reason"] == "wrong hours"
        assert invoice["replaced_by"] == [replacement]
        assert invoice["total"] == 1200.0
        assert invoice["has_pdf"] is True
        assert not fake_pdf[0].exists()
        assert fake_pdf[0].with_name(f"{fake_pdf[0].stem}-VOID.pdf").is_file()
        assert resp.json()["entries_released"] == 1

    def test_void_with_no_body(self, make_client, tmp_path, fake_pdf):
        client = self._client(make_client, tmp_path)
        number = _issue(client)
        resp = client.post(f"/api/money/invoices/{number}/void")
        assert resp.status_code == 200
        assert resp.json()["invoice"]["status"] == "voided"

    def test_delete_pdf(self, make_client, tmp_path, fake_pdf):
        client = self._client(make_client, tmp_path)
        number = _issue(client)
        resp = client.post(f"/api/money/invoices/{number}/void", json={"delete_pdf": True})
        assert resp.status_code == 200
        assert resp.json()["invoice"]["has_pdf"] is False
        assert list((tmp_path / "invoices").rglob("*.pdf")) == []

    def _linked_invoice(self, tmp_path, outside: Path, *, stored: bool) -> Path:
        """INV-000001 whose year folder is a link to ``outside``."""
        from istota.money.work import create_invoice, load_work_entries, write_transaction

        year_out = outside / "2026"
        year_out.mkdir()
        victim = year_out / "Invoice-000001-03_02_2026.pdf"
        victim.write_bytes(b"%PDF outside")
        (tmp_path / "invoices").mkdir()
        (tmp_path / "invoices" / "2026").symlink_to(year_out, target_is_directory=True)
        add_work_entry(tmp_path, "2026-03-01", "acme", "dev", qty=1, description="x")
        uid = next(e.uid for e in load_work_entries(tmp_path) if e.description == "x")
        pdf_path = str(tmp_path / "invoices" / "2026" / victim.name) if stored else ""
        with write_transaction(tmp_path) as conn:
            create_invoice(
                conn, number="INV-000001", client="acme", entity="", group_name="",
                issue_date=date(2026, 3, 2), total=150.0, entry_uids=[uid], pdf_path=pdf_path,
            )
        return victim

    @pytest.mark.parametrize("stored", [False, True])
    @pytest.mark.parametrize("delete_pdf", [False, True])
    def test_a_pdf_through_a_linked_year_folder_is_left_alone(
        self, make_client, tmp_path, tmp_path_factory, stored, delete_pdf,
    ):
        victim = self._linked_invoice(tmp_path, tmp_path_factory.mktemp("outside"), stored=stored)
        client = self._client(make_client, tmp_path)
        resp = client.post("/api/money/invoices/INV-000001/void", json={"delete_pdf": delete_pdf})
        assert resp.status_code == 200
        assert resp.json()["invoice"]["status"] == "voided"
        assert victim.read_bytes() == b"%PDF outside"
        assert sorted(p.name for p in victim.parent.iterdir()) == [victim.name]

    def test_paid_without_force_is_409(self, make_client, tmp_path, fake_pdf):
        client = self._client(make_client, tmp_path)
        number = _issue(client)
        mark_paid(tmp_path, number, "2026-04-15")

        resp = client.post(f"/api/money/invoices/{number}/void", json={})

        assert resp.status_code == 409
        assert resp.json()["code"] == "paid"
        rows = client.get("/api/money/invoices?show_all=true").json()["invoices"]
        assert rows[0]["status"] == "paid"
        assert fake_pdf[0].is_file()

    def test_paid_with_force(self, make_client, tmp_path, fake_pdf):
        client = self._client(make_client, tmp_path)
        number = _issue(client)
        mark_paid(tmp_path, number, "2026-04-15")

        resp = client.post(f"/api/money/invoices/{number}/void", json={"force": True})

        assert resp.status_code == 200
        assert resp.json()["invoice"]["status"] == "voided"
        assert resp.json()["invoice"]["was_paid"] is True

    def test_already_voided_is_409(self, make_client, tmp_path, fake_pdf):
        client = self._client(make_client, tmp_path)
        number = _issue(client)
        assert client.post(f"/api/money/invoices/{number}/void", json={}).status_code == 200

        resp = client.post(f"/api/money/invoices/{number}/void", json={})

        assert resp.status_code == 409
        assert resp.json()["code"] == "already_voided"
        assert "already voided on" in resp.json()["error"]

    def test_unknown_invoice_is_404(self, make_client, tmp_path, fake_pdf):
        client = self._client(make_client, tmp_path)
        resp = client.post("/api/money/invoices/INV-999999/void", json={})
        assert resp.status_code == 404
        assert resp.json()["code"] == "not_found"

    def test_unknown_replacement_is_400(self, make_client, tmp_path, fake_pdf):
        client = self._client(make_client, tmp_path)
        number = _issue(client)
        resp = client.post(
            f"/api/money/invoices/{number}/void", json={"replaced_by": ["INV-999999"]},
        )
        assert resp.status_code == 400
        assert resp.json()["code"] == "unknown_replacement"
        assert client.get("/api/money/invoices").json()["invoices"][0]["status"] == "outstanding"

    @pytest.mark.parametrize("body", [
        {"reason": 5},
        {"replaced_by": "INV-000002"},
        {"replaced_by": [2]},
        {"force": "yes"},
        {"delete_pdf": 1},
        ["force"],
    ])
    def test_invalid_body_is_400(self, make_client, tmp_path, fake_pdf, body):
        client = self._client(make_client, tmp_path)
        number = _issue(client)
        resp = client.post(f"/api/money/invoices/{number}/void", json=body)
        assert resp.status_code == 400
        assert client.get("/api/money/invoices").json()["invoices"][0]["status"] == "outstanding"

    def test_malformed_json_is_400(self, make_client, tmp_path, fake_pdf):
        client = self._client(make_client, tmp_path)
        number = _issue(client)
        resp = client.post(
            f"/api/money/invoices/{number}/void", content=b"{not json",
            headers={"content-type": "application/json"},
        )
        assert resp.status_code == 400


class TestInvoiceDetails:
    URL = "/api/money/invoice-details"

    def _client(self, make_client, tmp_path):
        return make_client(_write_invoicing_config(tmp_path, "invoices"))

    def test_open_invoice_lists_its_lines(self, make_client, tmp_path):
        _seed_invoice(tmp_path)
        client = self._client(make_client, tmp_path)

        resp = client.get(self.URL, params={"invoice_number": "INV-000001"})

        assert resp.status_code == 200
        items = resp.json()["items"]
        assert [i["quantity"] for i in items] == [8, 4]
        assert sum(i["amount"] for i in items) == 1800.0

    def test_voided_invoice_still_lists_the_work_it_billed(
        self, make_client, tmp_path, fake_pdf,
    ):
        client = self._client(make_client, tmp_path)
        number = _issue(client, qty=6)
        assert client.post(f"/api/money/invoices/{number}/void", json={}).status_code == 200

        resp = client.get(self.URL, params={"invoice_number": number})

        assert resp.status_code == 200
        [item] = resp.json()["items"]
        assert item["quantity"] == 6
        assert item["amount"] == 900.0

    def test_unknown_invoice_is_404(self, make_client, tmp_path):
        client = self._client(make_client, tmp_path)
        resp = client.get(self.URL, params={"invoice_number": "INV-999999"})
        assert resp.status_code == 404

    # ISSUE-1230: an issued invoice's lines are what it billed, not today's rates.

    @staticmethod
    def _raise_rate(cfg: Path) -> None:
        cfg.write_text(cfg.read_text().replace("rate = 150", "rate = 175"))

    def _listed_total(self, client, number: str) -> float:
        return next(
            i for i in client.get("/api/money/invoices").json()["invoices"]
            if i["invoice_number"] == number
        )["total"]

    def test_created_invoice_lines_match_its_total_after_a_rate_change(
        self, make_client, tmp_path, fake_pdf,
    ):
        cfg = _write_invoicing_config(tmp_path, "invoices")
        client = make_client(cfg)
        number = _issue(client, qty=8)
        self._raise_rate(cfg)

        data = client.get(self.URL, params={"invoice_number": number}).json()

        assert self._listed_total(client, number) == 1200.0
        assert [(i["quantity"], i["rate"], i["amount"]) for i in data["items"]] == [(8, 150, 1200.0)]
        assert data["lines_at_current_rates"] is False

    def test_generated_invoice_lines_match_its_total_after_a_rate_change(
        self, make_client, tmp_path, fake_pdf,
    ):
        _add(tmp_path, "first")
        _add(tmp_path, "second", qty=4)
        cfg = _write_invoicing_config(tmp_path, "invoices")
        client = make_client(cfg)
        assert client.post("/api/money/invoices/generate", json={"dry_run": False}).status_code == 200
        self._raise_rate(cfg)

        data = client.get(self.URL, params={"invoice_number": "INV-000001"}).json()

        assert [i["amount"] for i in data["items"]] == [1200.0, 600.0]
        assert sum(i["amount"] for i in data["items"]) == self._listed_total(client, "INV-000001")

    def test_hand_assigned_lines_are_stored_with_the_total(self, make_client, tmp_path):
        from istota.money import config_store
        from istota.money.core.invoicing import parse_invoicing_config
        from istota.money.work import db_path_for

        cfg = _write_invoicing_config(tmp_path, "invoices")
        client = make_client(cfg)
        db = db_path_for(tmp_path)
        config_store.save_invoicing(db, parse_invoicing_config(cfg))
        _seed_invoice(tmp_path)
        self._raise_rate(cfg)
        config_store.save_invoicing(db, parse_invoicing_config(cfg))

        data = client.get(self.URL, params={"invoice_number": "INV-000001"}).json()

        assert [i["rate"] for i in data["items"]] == [150, 150]
        assert sum(i["amount"] for i in data["items"]) == self._listed_total(client, "INV-000001")
        assert data["lines_at_current_rates"] is False

    def test_the_work_page_shows_what_an_invoiced_entry_billed(
        self, make_client, tmp_path, fake_pdf,
    ):
        cfg = _write_invoicing_config(tmp_path, "invoices")
        client = make_client(cfg)
        number = _issue(client, qty=8)
        add_work_entry(tmp_path, "2026-03-05", "acme", "dev", qty=1, description="later")
        self._raise_rate(cfg)

        rows = {r["description"]: r for r in client.get("/api/money/work").json()["entries"]}

        assert rows["work"]["invoice"] == number
        assert rows["work"]["computed_amount"] == 1200.0
        assert rows["work"]["amount_as_billed"] is True
        assert rows["later"]["computed_amount"] == 175.0
        assert rows["later"]["amount_as_billed"] is False

    def test_a_line_whose_service_was_removed_is_still_listed(
        self, make_client, tmp_path, fake_pdf,
    ):
        cfg = _write_invoicing_config(tmp_path, "invoices")
        client = make_client(cfg)
        number = _issue(client, qty=2)
        cfg.write_text(
            cfg.read_text().replace('[services.dev]\ndisplay_name = "Dev"\nrate = 150\n',
                                    '[services.ops]\ndisplay_name = "Ops"\nrate = 90\n')
        )

        data = client.get(self.URL, params={"invoice_number": number}).json()

        assert [(i["description"], i["amount"]) for i in data["items"]] == [("Dev", 300.0)]

    def test_an_invoice_from_before_line_snapshots_is_marked(self, make_client, tmp_path):
        from istota.money.work import create_invoice, load_work_entries, write_transaction

        add_work_entry(tmp_path, "2026-03-01", "acme", "dev", qty=8, description="old")
        uid = next(e.uid for e in load_work_entries(tmp_path) if e.description == "old")
        cfg = _write_invoicing_config(tmp_path, "invoices")
        client = make_client(cfg)
        with write_transaction(tmp_path) as conn:
            create_invoice(
                conn, number="INV-000001", client="acme", entity="", group_name="",
                issue_date=date(2026, 3, 2), total=1200.0, entry_uids=[uid], pdf_path="",
            )
        self._raise_rate(cfg)

        data = client.get(self.URL, params={"invoice_number": "INV-000001"}).json()

        assert [i["amount"] for i in data["items"]] == [1400.0]
        assert data["lines_at_current_rates"] is True
        [row] = client.get("/api/money/work").json()["entries"]
        assert (row["computed_amount"], row["amount_as_billed"]) == (1400.0, False)

    def test_an_older_line_whose_service_was_removed_is_still_marked(
        self, make_client, tmp_path,
    ):
        from istota.money.work import create_invoice, load_work_entries, write_transaction

        add_work_entry(tmp_path, "2026-03-01", "acme", "dev", qty=8, description="old")
        uid = next(e.uid for e in load_work_entries(tmp_path) if e.description == "old")
        cfg = _write_invoicing_config(tmp_path, "invoices")
        client = make_client(cfg)
        with write_transaction(tmp_path) as conn:
            create_invoice(
                conn, number="INV-000001", client="acme", entity="", group_name="",
                issue_date=date(2026, 3, 2), total=1200.0, entry_uids=[uid], pdf_path="",
            )
        cfg.write_text(cfg.read_text().replace("[services.dev]", "[services.ops]"))

        data = client.get(self.URL, params={"invoice_number": "INV-000001"}).json()

        assert data["items"] == []
        assert data["lines_at_current_rates"] is True

    def test_hand_assignment_reprices_the_lines_with_the_total(
        self, make_client, tmp_path, fake_pdf,
    ):
        from istota.money import config_store
        from istota.money.core.invoicing import parse_invoicing_config
        from istota.money.work import assign_invoice_number_by_uids, db_path_for

        _add(tmp_path, "first")
        cfg = _write_invoicing_config(tmp_path, "invoices")
        client = make_client(cfg)
        db = db_path_for(tmp_path)
        config_store.save_invoicing(db, parse_invoicing_config(cfg))
        assert client.post("/api/money/invoices/generate", json={"dry_run": False}).status_code == 200
        self._raise_rate(cfg)
        config_store.save_invoicing(db, parse_invoicing_config(cfg))
        later = _add(tmp_path, "later", qty=1)
        assign_invoice_number_by_uids(tmp_path, [later.uid], "INV-000001")

        data = client.get(self.URL, params={"invoice_number": "INV-000001"}).json()

        assert [i["amount"] for i in data["items"]] == [1400.0, 175.0]
        assert sum(i["amount"] for i in data["items"]) == self._listed_total(client, "INV-000001")
        assert data["lines_at_current_rates"] is False


class TestCreateRoute:
    URL = "/api/money/invoices"

    def test_manual_create(self, make_client, tmp_path, fake_pdf):
        client = make_client(_write_invoicing_config(tmp_path, "invoices"))

        resp = client.post(self.URL, json={
            "client": "acme",
            "items": [
                {"service": "dev", "qty": 2, "description": "setup"},
                {"description": "Hardware", "amount": 99.5},
            ],
        })

        assert resp.status_code == 200
        invoice = resp.json()["invoice"]
        assert invoice["invoice_number"] == "INV-000001"
        assert invoice["status"] == "outstanding"
        assert invoice["total"] == 399.5
        assert invoice["has_pdf"] is True
        listed = client.get("/api/money/invoices").json()
        assert [i["invoice_number"] for i in listed["invoices"]] == ["INV-000001"]
        assert listed["outstanding_count"] == 1

    def test_unknown_client_is_400(self, make_client, tmp_path, fake_pdf):
        client = make_client(_write_invoicing_config(tmp_path, "invoices"))
        resp = client.post(self.URL, json={
            "client": "nobody", "items": [{"description": "x", "amount": 1}],
        })
        assert resp.status_code == 400
        assert fake_pdf == []
        assert _invoices_in_db(tmp_path) == []

    @pytest.mark.parametrize("body", [
        {"items": [{"description": "x", "amount": 1}]},
        {"client": "", "items": [{"description": "x", "amount": 1}]},
        {"client": "acme"},
        {"client": "acme", "items": []},
        {"client": "acme", "items": {"description": "x"}},
        {"client": "acme", "items": ["x"]},
        {"client": "acme", "items": [{"description": "x", "amount": "lots"}]},
        {"client": "acme", "items": [{"service": "nope", "qty": 1}]},
        {"client": "acme", "entity": 3, "items": [{"description": "x", "amount": 1}]},
        ["acme"],
    ])
    def test_invalid_body_is_400(self, make_client, tmp_path, fake_pdf, body):
        client = make_client(_write_invoicing_config(tmp_path, "invoices"))
        resp = client.post(self.URL, json=body)
        assert resp.status_code == 400
        assert fake_pdf == []
        assert _invoices_in_db(tmp_path) == []

    def test_no_invoicing_config_is_400(self, make_client, tmp_path, fake_pdf):
        resp = make_client().post(self.URL, json={
            "client": "acme", "items": [{"description": "x", "amount": 1}],
        })
        assert resp.status_code == 400

    @pytest.mark.parametrize("output", ["/elsewhere/invoices", "../elsewhere"])
    def test_invoice_output_outside_the_money_folder_is_400(
        self, make_client, tmp_path, fake_pdf, output,
    ):
        client = make_client(_write_invoicing_config(tmp_path, output))
        resp = client.post(self.URL, json={
            "client": "acme", "items": [{"description": "x", "amount": 1}],
        })
        assert resp.status_code == 400
        assert "inside the money folder" in resp.json()["error"]
        assert fake_pdf == []
        assert _invoices_in_db(tmp_path) == []

    def test_a_linked_year_folder_gets_no_pdf(
        self, make_client, tmp_path, tmp_path_factory, monkeypatch,
    ):
        """ISSUE-775: the PDF is published through a no-follow walk from the
        user root, even when the output folder is outside ``accounting_path``."""
        from tests.support import weasyprint_stub

        weasyprint_stub.install(monkeypatch)
        outside = tmp_path_factory.mktemp("outside")
        cfg = _write_invoicing_config(tmp_path, "invoices/generated")
        cfg.write_text(cfg.read_text().replace('accounting_path = "."', 'accounting_path = "books"'))
        (tmp_path / "books").mkdir()
        output = tmp_path / "invoices" / "generated"
        output.mkdir(parents=True)
        (output / str(date.today().year)).symlink_to(outside, target_is_directory=True)

        resp = make_client(cfg).post(self.URL, json={
            "client": "acme", "items": [{"description": "x", "amount": 1}],
        })
        assert resp.status_code == 500
        assert list(outside.iterdir()) == []
        assert _invoices_in_db(tmp_path) == []


# Fabricated, checksum-valid NIP.
_PL_INVOICING = (
    'accounting_path = "."\n'
    'next_invoice_number = 1\n'
    'invoice_output = "invoices"\n'
    'default_entity = "jdg"\n\n'
    '[companies.jdg]\nname = "Jan Testowy Consulting"\ncurrency = "PLN"\n'
    'jurisdiction = "PL"\ntax_id = "5260000005"\nvat_status = "exempt_subjective"\n\n'
    '[clients.acme]\nname = "Acme Corp"\nterms = 30\ncountry = "DE"\n\n'
    '[services.dev]\ndisplay_name = "Dev"\nrate = 150\n'
)


class TestTaxRefusalRoutes:
    """An issue-time tax refusal answers 422 ``{"error": code, "detail": message}``."""

    def _client(self, make_client, tmp_path):
        cfg = tmp_path / "invoicing.toml"
        cfg.write_text(_PL_INVOICING)
        return make_client(cfg)

    def test_generate(self, make_client, tmp_path, fake_pdf):
        _add(tmp_path, "first")
        resp = self._client(make_client, tmp_path).post(
            "/api/money/invoices/generate", json={"dry_run": False},
        )
        assert resp.status_code == 422
        body = resp.json()
        assert body["error"] == "seller_vat_id_missing"
        assert "VAT-UE" in body["detail"]
        assert body["invoices"] == []
        assert fake_pdf == []
        assert _invoices_in_db(tmp_path) == []

    def test_a_partly_refused_run_matches_payments_for_what_it_issued(
        self, make_client, tmp_path, fake_pdf, monkeypatch,
    ):
        """ISSUE-1347"""
        from istota.money import invoice_review

        calls = []

        def match(config, data_dir, db_path, ledgers, **kwargs):
            calls.append(_invoices_in_db(data_dir))
            return {"matched": [{"invoice_number": "INV-000001"}]}

        monkeypatch.setattr(invoice_review, "match_open_invoices", match)
        cfg = tmp_path / "invoicing.toml"
        cfg.write_text(_PL_INVOICING + (
            '\n[companies.llc]\nname = "Plain LLC"\n\n'
            '[clients.beta]\nname = "Beta Corp"\nentity = "llc"\n'
        ))
        client = make_client(cfg)
        _add(tmp_path, "first")
        url = "/api/money/invoices/generate"

        refused_only = client.post(url, json={"dry_run": False})
        assert refused_only.status_code == 422
        assert calls == [] and "invoice_matching" not in refused_only.json()

        add_work_entry(tmp_path, "2026-03-01", "beta", "dev", qty=8)
        body = client.post(url, json={"dry_run": False}).json()
        assert [r["entity"] for r in body["refused"]] == ["jdg"]
        assert len(body["invoices"]) == 1
        assert calls == [["INV-000001"]]
        assert body["invoice_matching"] == {"matched": [{"invoice_number": "INV-000001"}]}

    def test_the_preview_reports_the_refusal_beside_its_client(
        self, make_client, tmp_path, fake_pdf,
    ):
        _add(tmp_path, "first")
        client = self._client(make_client, tmp_path)

        resp = client.post("/api/money/invoices/generate", json={"dry_run": True})

        assert resp.status_code == 200
        body = resp.json()
        assert body["invoices"] == []
        assert body["invoice_count"] == 0
        [refusal] = body["refused"]
        assert refusal["client_key"] == "acme"
        assert refusal["error"] == "seller_vat_id_missing"
        assert "VAT-UE" in refusal["detail"]
        assert fake_pdf == []
        assert _invoices_in_db(tmp_path) == []
        # Issuing still refuses exactly as before.
        assert client.post(
            "/api/money/invoices/generate", json={"dry_run": False},
        ).status_code == 422

    def test_create(self, make_client, tmp_path, fake_pdf):
        resp = self._client(make_client, tmp_path).post("/api/money/invoices", json={
            "client": "acme", "items": [{"description": "x", "amount": 1}],
        })
        assert resp.status_code == 422
        assert resp.json()["error"] == "seller_vat_id_missing"
        assert fake_pdf == []
        assert _invoices_in_db(tmp_path) == []


class TestManualLineVatRate:
    def test_a_manual_line_charges_the_rate_sent_with_it(self, make_client, tmp_path, fake_pdf):
        cfg = tmp_path / "invoicing.toml"
        cfg.write_text(
            _PL_INVOICING.replace('vat_status = "exempt_subjective"', 'vat_status = "registered"')
            + '\n[clients.gamma]\nname = "Gamma Sp. z o.o."\nterms = 14\ncountry = "PL"\n'
            'tax_id = "1234563218"\ncurrency = "PLN"\n'
        )
        resp = make_client(cfg).post("/api/money/invoices", json={
            "client": "gamma",
            "items": [{"description": "Szkolenie", "amount": 1000, "vat_rate": "8"}],
        })
        assert resp.status_code == 200, resp.text
        assert resp.json()["invoice"]["total"] == 1080.0


class TestSeriesNumbers:
    """A series number holds slashes and is looked up by its exact string (section 6)."""

    def _client(self, make_client, tmp_path):
        cfg = tmp_path / "invoicing.toml"
        cfg.write_text(
            'accounting_path = "."\n'
            'next_invoice_number = 1\n'
            'invoice_output = "invoices"\n\n'
            '[company]\nname = "My Co"\nnumber_pattern = "FV/{seq}/{yyyy}"\n\n'
            '[clients.acme]\nname = "Acme Corp"\nterms = 30\n\n'
            '[services.dev]\ndisplay_name = "Dev"\nrate = 150\n'
        )
        return make_client(cfg)

    @staticmethod
    def _url(number: str, action: str) -> str:
        from urllib.parse import quote

        return f"/api/money/invoices/{quote(number, safe='')}/{action}"

    def test_a_manual_invoice_takes_the_series_number(self, make_client, tmp_path, fake_pdf):
        client = self._client(make_client, tmp_path)

        number = _issue(client)

        assert number == f"FV/1/{date.today().year}"
        assert fake_pdf[0].name.startswith(f"Invoice-FV_1_{date.today().year}-")
        assert _issue(client) == f"FV/2/{date.today().year}"

    def test_the_pdf_is_found_by_the_exact_number(self, make_client, tmp_path, fake_pdf):
        client = self._client(make_client, tmp_path)
        number = _issue(client)

        resp = client.get(self._url(number, "pdf"))

        assert resp.status_code == 200
        assert resp.headers["content-type"] == "application/pdf"
        listed = client.get("/api/money/invoices").json()["invoices"]
        assert [(i["invoice_number"], i["has_pdf"]) for i in listed] == [(number, True)]
        assert client.get(self._url(f"{number}0", "pdf")).status_code == 404

    def test_mark_paid_and_void_take_the_exact_number(self, make_client, tmp_path, fake_pdf):
        client = self._client(make_client, tmp_path)
        number = _issue(client)

        paid = client.post(self._url(number, "mark-paid"), json={})
        assert paid.status_code == 200
        assert paid.json()["invoice_number"] == number
        assert client.post(self._url(number, "mark-pending")).status_code == 200

        voided = client.post(self._url(number, "void"), json={"reason": "wrong"})

        assert voided.status_code == 200
        assert voided.json()["invoice"]["status"] == "voided"
        assert fake_pdf[0].with_name(f"{fake_pdf[0].stem}-VOID.pdf").is_file()
        # A voided number stays used.
        assert _issue(client) == f"FV/2/{date.today().year}"


_PL_DOMESTIC = (
    'accounting_path = "."\n'
    'next_invoice_number = 1\n'
    'invoice_output = "invoices"\n'
    'default_entity = "jdg"\n\n'
    '[companies.jdg]\nname = "Jan Testowy Consulting"\ncurrency = "PLN"\n'
    'jurisdiction = "PL"\ntax_id = "5260000005"\nvat_status = "exempt_subjective"\n'
    'number_pattern = "FV/{seq}/{yyyy}"\n\n'
    '[companies.llc]\nname = "Plain LLC"\n\n'
    '[clients.krak]\nname = "Krakowska Pracownia"\nterms = 14\ncountry = "PL"\n'
    'tax_id = "1111111111"\n\n'
    '[services.dev]\ndisplay_name = "Dev"\nrate = 150\n'
)


class TestRevenueRegisterRoute:
    """``GET /revenue-register`` (section 7) and the exemption limit on the issue routes."""

    def _client(self, make_client, tmp_path):
        cfg = tmp_path / "invoicing.toml"
        cfg.write_text(_PL_DOMESTIC)
        return make_client(cfg)

    def _issue(self, client, amount, ryczalt_rate="12"):
        return client.post("/api/money/invoices", json={
            "client": "krak", "entity": "jdg",
            "items": [{"description": "Workshop", "amount": amount,
                       "ryczalt_rate": ryczalt_rate}],
        })

    def test_the_register_lists_an_issued_invoice(self, make_client, tmp_path, fake_pdf):
        client = self._client(make_client, tmp_path)
        assert self._issue(client, 1000).status_code == 200
        year = date.today().year

        body = client.get(f"/api/money/revenue-register?entity=jdg&year={year}").json()

        assert body["status"] == "ok"
        [row] = body["rows"]
        assert row["document"] == f"FV/1/{year}"
        assert row["amount_pln"] == "1000.00"
        assert row["by_rate"] == {"12": "1000.00"}
        assert body["totals"]["total"] == "1000.00"
        assert body["exempt_limit"]["used"] == "1000.00"
        assert body["exempt_limit"]["level"] == "ok"

    def test_the_csv_download(self, make_client, tmp_path, fake_pdf):
        client = self._client(make_client, tmp_path)
        self._issue(client, 1000)
        year = date.today().year

        resp = client.get(f"/api/money/revenue-register?entity=jdg&year={year}&format=csv")

        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("text/csv")
        assert f"revenue-register-jdg-{year}.csv" in resp.headers["content-disposition"]
        lines = resp.text.splitlines()
        assert lines[0].startswith("Lp,data wpisu,data uzyskania przychodu,nr dowodu")
        assert lines[1].endswith(",1000.00,")

    def test_no_year_is_every_year_with_this_years_limit(self, make_client, tmp_path, fake_pdf):
        from istota.money.work import ensure_store
        from tests.money.test_revenue_register import _invoice, _snapshot

        client = self._client(make_client, tmp_path)
        with money_db.get_db(ensure_store(tmp_path)) as conn:
            _invoice(conn, "FV/7/2020", _snapshot(sale_date="2020-03-03", issue="2020-03-03"),
                     client="krak")
        assert self._issue(client, 1000).status_code == 200
        year = date.today().year

        body = client.get("/api/money/revenue-register?entity=jdg").json()
        csv_resp = client.get("/api/money/revenue-register?entity=jdg&format=csv")

        assert [row["document"] for row in body["rows"]] == ["FV/7/2020", f"FV/1/{year}"]
        assert body["year"] is None
        assert body["exempt_limit"]["year"] == year
        assert "revenue-register-jdg-all.csv" in csv_resp.headers["content-disposition"]
        assert len(csv_resp.text.splitlines()) == 3

    def test_a_read_fetches_no_rate(self, make_client, tmp_path, monkeypatch):
        """A GET reads the store: a row with no stored rate says so, nothing is fetched."""
        from istota.money.core import fx
        from istota.money.work import ensure_store
        from tests.money.test_revenue_register import _invoice, _snapshot

        client = self._client(make_client, tmp_path)
        with money_db.get_db(ensure_store(tmp_path)) as conn:
            _invoice(conn, "FV/7/2027", _snapshot(currency="USD", fx_rate="4.1458"),
                     client="krak")
        fetched: list = []
        monkeypatch.setattr(fx, "fetch_rates", lambda *a, **k: fetched.append(a) or [])

        body = client.get("/api/money/revenue-register?entity=jdg&year=2027").json()
        csv_resp = client.get("/api/money/revenue-register?entity=jdg&year=2027&format=csv")

        assert fetched == []
        [row] = body["rows"]
        assert row["amount_pln"] is None
        assert "no NBP rate for USD" in row["note"]
        assert csv_resp.status_code == 200

    def test_refusals(self, make_client, tmp_path):
        client = self._client(make_client, tmp_path)
        assert client.get("/api/money/revenue-register?entity=nope").status_code == 404
        assert client.get("/api/money/revenue-register?entity=llc").status_code == 400
        assert client.get(
            "/api/money/revenue-register?entity=jdg&format=xml",
        ).status_code == 400

    def test_an_invoice_past_the_exemption_limit_is_refused(self, make_client, tmp_path, fake_pdf):
        client = self._client(make_client, tmp_path)
        assert self._issue(client, 200000).status_code == 200
        warned = self._issue(client, 39000)
        assert warned.status_code == 200
        assert warned.json()["exempt_limit"]["level"] == "warning"

        resp = self._issue(client, 1001)

        assert resp.status_code == 422
        assert resp.json()["error"] == "exempt_limit_exceeded"
        assert len(_invoices_in_db(tmp_path)) == 2


class TestInvoiceCurrency:
    """Each invoice's own currency rides its row and its details, through
    ``invoicing.record_currency`` (the stored one, or a legacy row's entity's)."""

    def _config(self, data_dir: Path) -> Path:
        cfg = data_dir / "invoicing.toml"
        cfg.write_text(
            'accounting_path = "."\nnext_invoice_number = 1\ninvoice_output = "invoices"\n'
            'currency = "USD"\ndefault_entity = "us"\n\n'
            '[companies.us]\nname = "US Co"\n\n'
            '[companies.eu]\nname = "EU Co"\ncurrency = "EUR"\n\n'
            '[clients.acme]\nname = "Acme Corp"\nterms = 30\nentity = "eu"\n\n'
            '[services.dev]\ndisplay_name = "Dev"\nrate = 150\n'
        )
        return cfg

    def _issue(self, data_dir: Path, number: str, *, currency: str, entity: str) -> None:
        from istota.money.work import create_invoice, load_work_entries, write_transaction

        add_work_entry(data_dir, "2026-03-01", "acme", "dev", qty=1, description=number)
        uid = next(e.uid for e in load_work_entries(data_dir) if e.description == number)
        with write_transaction(data_dir) as conn:
            create_invoice(
                conn, number=number, client="acme", entity=entity, group_name="",
                issue_date=date(2026, 3, 2), total=900.0, entry_uids=[uid], pdf_path="",
                currency=currency,
            )

    def _rows(self, client) -> dict[str, dict]:
        return {r["invoice_number"]: r for r in client.get("/api/money/invoices").json()["invoices"]}

    def _details(self, client, number: str) -> dict:
        return client.get("/api/money/invoice-details", params={"invoice_number": number}).json()

    def test_the_stored_currency_wins_over_the_entity(self, make_client, tmp_path):
        self._issue(tmp_path, "INV-000001", currency="CHF", entity="eu")
        client = make_client(self._config(tmp_path))

        assert self._rows(client)["INV-000001"]["currency"] == "CHF"
        assert self._details(client, "INV-000001")["currency"] == "CHF"

    def test_a_legacy_row_takes_its_stored_entity_currency(self, make_client, tmp_path):
        self._issue(tmp_path, "INV-000001", currency="", entity="us")
        self._issue(tmp_path, "INV-000002", currency="", entity="eu")
        client = make_client(self._config(tmp_path))

        rows = self._rows(client)
        assert rows["INV-000001"]["currency"] == "USD"
        assert rows["INV-000002"]["currency"] == "EUR"

    def test_a_legacy_row_with_no_entity_resolves_from_its_work(self, make_client, tmp_path):
        # No stored entity: the entity is the first entry's, here the client's
        # `eu`, not the default `us` an empty entry list would give.
        self._issue(tmp_path, "INV-000001", currency="", entity="")
        client = make_client(self._config(tmp_path))

        assert self._rows(client)["INV-000001"]["currency"] == "EUR"
        assert self._details(client, "INV-000001")["currency"] == "EUR"

    def test_a_generated_invoice_carries_its_client_currency(
        self, make_client, tmp_path, fake_pdf,
    ):
        cfg = self._config(tmp_path)
        cfg.write_text(cfg.read_text().replace('entity = "eu"\n', 'entity = "eu"\ncurrency = "CHF"\n'))
        client = make_client(cfg)
        add_work_entry(tmp_path, "2026-03-01", "acme", "dev", qty=2)

        preview = client.post("/api/money/invoices/generate", json={"dry_run": True}).json()
        issued = client.post("/api/money/invoices/generate", json={"dry_run": False}).json()

        assert [i["currency"] for i in preview["invoices"]] == ["CHF"]
        assert [i["currency"] for i in issued["invoices"]] == ["CHF"]
        assert self._rows(client)[issued["invoices"][0]["invoice_number"]]["currency"] == "CHF"

    def test_a_voided_row_keeps_its_currency(self, make_client, tmp_path, fake_pdf):
        self._issue(tmp_path, "INV-000001", currency="CHF", entity="eu")
        client = make_client(self._config(tmp_path))

        resp = client.post("/api/money/invoices/INV-000001/void", json={})

        assert resp.status_code == 200, resp.text
        assert resp.json()["invoice"]["currency"] == "CHF"


class TestPolishRateSources:
    """ISSUE-1397: the page's preview and `[money] fx_sources`."""

    def _client(self, tmp_path, monkeypatch, sources):
        from istota.money.core import fx

        fetched: list = []
        monkeypatch.setattr(fx, "fetch_rates", lambda *a, **k: fetched.append(a) or [])
        cfg = tmp_path / "invoicing.toml"
        cfg.write_text(
            'accounting_path = "."\nnext_invoice_number = 1\ninvoice_output = "invoices"\n\n'
            '[company]\nname = "My Co"\ncurrency = "PLN"\njurisdiction = "PL"\n'
            'tax_id = "1234563218"\nvat_status = "exempt_subjective"\n\n'
            '[clients.alpine]\nname = "Alpine"\nterms = 30\ncountry = "CH"\ncurrency = "USD"\n\n'
            '[services.dev]\ndisplay_name = "Dev"\nrate = 100\n'
        )
        add_work_entry(tmp_path, date.today().isoformat(), "alpine", "dev", qty=3)
        client = _app_client(UserContext(
            data_dir=tmp_path, ledgers=[], db_path=tmp_path / "data" / "money.db",
            invoicing_config_path=cfg, user_root=tmp_path, fx_sources=sources,
        ))
        return client, fetched

    def test_the_preview_counts_an_invoice_whose_rate_issuing_fetches(self, tmp_path, monkeypatch):
        client, fetched = self._client(tmp_path, monkeypatch, ("ECB", "NBP"))
        body = client.post("/api/money/invoices/generate", json={"dry_run": True}).json()
        assert (body["invoice_count"], body["refused"]) == (1, [])
        assert body["invoices"][0]["rate_pending"] is True
        assert fetched == []

    @pytest.mark.parametrize("sources", [(), ("ECB",)])
    def test_without_nbp_neither_the_preview_nor_issuing_asks_for_it(
        self, tmp_path, monkeypatch, sources,
    ):
        client, fetched = self._client(tmp_path, monkeypatch, sources)
        preview = client.post("/api/money/invoices/generate", json={"dry_run": True}).json()
        assert preview["invoice_count"] == 0
        assert "fx_sources" in preview["refused"][0]["detail"]
        issued = client.post("/api/money/invoices/generate", json={"dry_run": False})
        assert (issued.status_code, issued.json()["error"]) == (422, "fx_rate_unavailable")
        manual = client.post("/api/money/invoices", json={
            "client": "alpine", "items": [{"description": "Licence", "amount": 300}],
        })
        assert manual.status_code == 422, manual.text
        assert fetched == []
