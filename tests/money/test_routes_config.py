"""Tests for the new /money/config/* CRUD + import/export routes."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from istota.money import config_store
from istota.money.cli import UserContext
from istota.money.routes import get_user_config, require_auth, router


@pytest.fixture
def ctx(tmp_path: Path) -> UserContext:
    data_dir = tmp_path / "money"
    db_path = data_dir / "data" / "money.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    config_store.init_db(db_path)
    return UserContext(data_dir=data_dir, ledgers=[], db_path=db_path)


@pytest.fixture
def client(ctx: UserContext) -> TestClient:
    app = FastAPI()
    app.include_router(router, prefix="/istota/api/money")
    app.dependency_overrides[require_auth] = lambda: {"username": "alice"}
    app.dependency_overrides[get_user_config] = lambda: ctx
    return TestClient(app)


# =============================================================================
# Invoicing — settings + collections
# =============================================================================


class TestInvoicingScalars:
    def test_get_defaults(self, client):
        resp = client.get("/istota/api/money/config/invoicing")
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "ok"
        assert data["settings"]["currency"] == "USD"

    def test_put_updates(self, ctx, client):
        resp = client.put(
            "/istota/api/money/config/invoicing",
            json={"next_invoice_number": 42, "currency": "EUR"},
        )
        assert resp.status_code == 200
        cfg = config_store.load_invoicing(ctx.db_path)
        assert cfg.next_invoice_number == 42
        assert cfg.currency == "EUR"

    def test_put_rejects_unknown(self, client):
        resp = client.put(
            "/istota/api/money/config/invoicing",
            json={"unknown_key": 1},
        )
        assert resp.status_code == 400

    @pytest.mark.parametrize("value", ["/srv/elsewhere", "../elsewhere"])
    def test_put_rejects_an_invoice_output_outside_the_money_folder(self, ctx, client, value):
        before = config_store.load_invoicing(ctx.db_path).invoice_output
        resp = client.put("/istota/api/money/config/invoicing", json={"invoice_output": value})
        assert resp.status_code == 400
        assert "invoice_output" in resp.json()["error"]
        assert config_store.load_invoicing(ctx.db_path).invoice_output == before


class TestCompanies:
    def test_create_list_delete(self, ctx, client):
        resp = client.post(
            "/istota/api/money/config/companies",
            json={"key": "ochotona", "name": "Ochotona LLC"},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["state"] == "created"

        resp = client.get("/istota/api/money/config/companies")
        assert resp.json()["companies"][0]["key"] == "ochotona"

        resp = client.put(
            "/istota/api/money/config/companies/ochotona",
            json={"address": "1 St"},
        )
        assert resp.json()["state"] == "updated"

        resp = client.delete("/istota/api/money/config/companies/ochotona")
        assert resp.json()["removed"] is True


class TestClients:
    def test_create_update(self, client):
        resp = client.post(
            "/istota/api/money/config/clients",
            json={"key": "acme", "name": "Acme Corp"},
        )
        assert resp.json()["state"] == "created"
        resp = client.put(
            "/istota/api/money/config/clients/acme",
            json={"terms": "NET 15"},
        )
        body = resp.json()
        assert body["state"] == "updated"
        assert body["client"]["terms"] == "NET 15"


class TestServices:
    def test_create(self, client):
        resp = client.post(
            "/istota/api/money/config/services",
            json={"key": "consulting", "display_name": "Consulting", "rate": 150},
        )
        assert resp.json()["state"] == "created"


# =============================================================================
# Tax
# =============================================================================


class TestTaxScalars:
    def test_put_get(self, ctx, client):
        resp = client.put(
            "/istota/api/money/config/tax",
            json={
                "tax_year": 2026,
                "you": {"wages": 90000},
                "spouse": {"wages": 40000, "se_income_ytd": 5000},
            },
        )
        assert resp.status_code == 200
        body = client.get("/istota/api/money/config/tax").json()
        assert body["tax"]["you"]["wages"] == 90000
        assert body["tax"]["spouse"]["wages"] == 40000
        assert body["tax"]["spouse"]["se_income_ytd"] == 5000

    def test_the_flat_w2_keys_are_refused(self, ctx, client):
        resp = client.put(
            "/istota/api/money/config/tax", json={"w2_income": 90000},
        )
        assert resp.status_code == 400
        assert "w2_income" in resp.json()["error"]


class TestTaxYears:
    """The year table carries the payroll scalars only.

    Brackets and standard deductions moved to `tax_schedules`, which has the
    filing-status dimension they actually need.
    """

    def test_upsert(self, ctx, client):
        resp = client.put(
            "/istota/api/money/config/tax/years/2026",
            json={"ss_wage_base": 184500, "ss_rate": 0.124},
        )
        assert resp.json()["state"] == "created"
        years = client.get("/istota/api/money/config/tax/years").json()["years"]
        assert years[0]["tax_year"] == 2026
        assert years[0]["ss_wage_base"] == 184500

    def test_unknown_field_rejected(self, client):
        resp = client.put(
            "/istota/api/money/config/tax/years/2026",
            json={"unknown": 1},
        )
        assert resp.status_code == 400

    def test_moved_bracket_field_rejected_with_a_pointer(self, client):
        resp = client.put(
            "/istota/api/money/config/tax/years/2026",
            json={"federal_standard_deduction": 30000},
        )
        assert resp.status_code == 400
        assert "schedules" in resp.json()["error"]


class TestTaxPatterns:
    def test_replace_all(self, ctx, client):
        resp = client.put(
            "/istota/api/money/config/tax/patterns",
            json={"se_income": ["Income:Side"], "se_expense": ["Expenses:Biz"]},
        )
        assert resp.status_code == 200
        body = client.get("/istota/api/money/config/tax/patterns").json()
        assert body["patterns"]["se_income"] == ["Income:Side"]
        assert body["patterns"]["se_expense"] == ["Expenses:Biz"]


# =============================================================================
# Monarch
# =============================================================================


class TestMonarchProfiles:
    def test_create_then_account_map(self, ctx, client):
        resp = client.post(
            "/istota/api/money/config/monarch/profiles",
            json={"name": "acme", "ledger": "acme"},
        )
        assert resp.json()["state"] == "created"

        resp = client.put(
            "/istota/api/money/config/monarch/account-map?profile=acme",
            json={"Acme Visa": "Liabilities:Visa"},
        )
        assert resp.status_code == 200
        body = client.get(
            "/istota/api/money/config/monarch/account-map?profile=acme",
        ).json()
        assert body["mapping"] == {"Acme Visa": "Liabilities:Visa"}

    def test_account_map_by_display_name_is_409_in_store_mode(self, ctx, client):
        client.post(
            "/istota/api/money/config/monarch/profiles",
            json={"name": "acme", "ledger": "acme"},
        )
        with config_store._connect(ctx.db_path) as conn:
            config_store._kv_set(conn, "monarch_settings", "intake_mode", "store")
        resp = client.put(
            "/istota/api/money/config/monarch/account-map?profile=acme",
            json={"Acme Visa": "Liabilities:Visa"},
        )
        assert resp.status_code == 409
        assert "Import accounts" in resp.json()["error"]

    def test_rule_test_with_a_name_two_accounts_had_is_400(self, ctx, client):
        for account_id in ("100000000000000001", "100000000000000002"):
            config_store.create_import_account(
                ctx.db_path, source="monarch-api", source_account=account_id,
                label="Shared Card", ledgers={"household": "Liabilities:Card"},
            )
        with config_store._connect(ctx.db_path) as conn:
            config_store._kv_set(conn, "monarch_settings", "intake_mode", "store")
        resp = client.post(
            "/istota/api/money/config/transaction-rules/test",
            json={"ledger": "household", "source": "monarch-api",
                  "account": "Shared Card", "amount": "-1"},
        )
        assert resp.status_code == 400
        assert resp.json()["field"] == "account"

    def test_create_without_ledger_400(self, client):
        resp = client.post(
            "/istota/api/money/config/monarch/profiles",
            json={"name": "x"},
        )
        assert resp.status_code == 400

    def test_create_refuses_a_taken_name(self, ctx, client):
        client.post(
            "/istota/api/money/config/monarch/profiles",
            json={"name": "acme", "ledger": "acme"},
        )
        resp = client.post(
            "/istota/api/money/config/monarch/profiles",
            json={"name": "acme", "ledger": "other"},
        )
        assert resp.status_code == 409
        assert resp.json()["field"] == "name"
        assert config_store.list_monarch_profiles(ctx.db_path)[0]["ledger"] == "acme"

    @pytest.mark.parametrize("name", ["__global__", "global", "Global", "has space"])
    def test_create_refuses_a_reserved_or_malformed_name(self, ctx, client, name):
        resp = client.post(
            "/istota/api/money/config/monarch/profiles",
            json={"name": name, "ledger": "acme"},
        )
        assert resp.status_code == 400
        assert resp.json()["field"] == "name"
        assert config_store.list_monarch_profiles(ctx.db_path) == []
        with config_store._connect(ctx.db_path) as conn:
            row = conn.execute(
                "SELECT ledger FROM monarch_profiles WHERE id = ?",
                (config_store.GLOBAL_PROFILE_ID,),
            ).fetchone()
        assert row["ledger"] == ""

    def test_delete_removes_the_profile(self, ctx, client):
        client.post(
            "/istota/api/money/config/monarch/profiles",
            json={"name": "acme", "ledger": "acme"},
        )
        resp = client.delete("/istota/api/money/config/monarch/profiles/acme")
        assert resp.json()["removed"] is True
        assert client.get("/istota/api/money/config/monarch/profiles").json()["profiles"] == []

    def test_global_scope(self, client):
        resp = client.put(
            "/istota/api/money/config/monarch/account-map?profile=global",
            json={"Bank": "Assets:Bank"},
        )
        assert resp.status_code == 200
        body = client.get(
            "/istota/api/money/config/monarch/account-map?profile=global",
        ).json()
        assert body["mapping"] == {"Bank": "Assets:Bank"}

    def test_rejects_unparseable_account(self, client):
        resp = client.put(
            "/istota/api/money/config/monarch/category-map?profile=global",
            json={
                "Internet Services (Reimbursed)":
                    "Expenses:Uncategorized:InternetServices(Reimbursed)",
            },
        )
        assert resp.status_code == 400
        body = client.get(
            "/istota/api/money/config/monarch/category-map?profile=global",
        ).json()
        assert body["mapping"] == {}


class TestMonarchProfileRecategorizedCount:
    """The profiles card shows how many synced rows each profile recategorized."""

    def test_each_profile_carries_its_own_count(self, ctx, client):
        from istota.money.db import (
            get_db, init_db, mark_monarch_transaction_recategorized,
            track_monarch_transactions_batch,
        )

        for name in ("acme", "home"):
            client.post(
                "/istota/api/money/config/monarch/profiles",
                json={"name": name, "ledger": name},
            )
        init_db(ctx.db_path)
        with get_db(ctx.db_path) as conn:
            track_monarch_transactions_batch(conn, [
                {"id": "a", "amount": -1, "merchant": "A", "txn_date": "2026-07-01"},
                {"id": "b", "amount": -2, "merchant": "B", "txn_date": "2026-07-02"},
                {"id": "c", "amount": -3, "merchant": "C", "txn_date": "2026-07-03"},
            ], profile="acme")
            mark_monarch_transaction_recategorized(conn, "a", profile="acme")
            mark_monarch_transaction_recategorized(conn, "b", profile="acme")

        body = client.get("/istota/api/money/config/monarch/profiles").json()
        counts = {p["name"]: p["recategorized"] for p in body["profiles"]}
        assert counts == {"acme": 2, "home": 0}


class TestMonarchTagFilters:
    def test_replace(self, ctx, client):
        client.post(
            "/istota/api/money/config/monarch/profiles",
            json={"name": "acme", "ledger": "acme"},
        )
        resp = client.put(
            "/istota/api/money/config/monarch/tag-filters?profile=acme",
            json={"include": ["Biz"], "exclude": ["Hide"]},
        )
        assert resp.status_code == 200
        body = client.get(
            "/istota/api/money/config/monarch/tag-filters?profile=acme",
        ).json()
        assert body["tags"]["include"] == ["Biz"]
        assert body["tags"]["exclude"] == ["Hide"]


# =============================================================================
# Import / export
# =============================================================================


class TestExport:
    def test_section_invoicing(self, client):
        client.post(
            "/istota/api/money/config/clients",
            json={"key": "acme", "name": "Acme"},
        )
        resp = client.get("/istota/api/money/config/export?section=invoicing")
        assert resp.status_code == 200
        assert "[clients.acme]" in resp.text
        assert "Acme" in resp.text

    def test_combined(self, client):
        client.post(
            "/istota/api/money/config/clients",
            json={"key": "acme", "name": "Acme"},
        )
        client.put(
            "/istota/api/money/config/tax", json={"tax_year": 2026},
        )
        resp = client.get("/istota/api/money/config/export")
        assert resp.status_code == 200
        # The combined dump nests both [invoicing.*] and [tax].
        assert "tax_year" in resp.text


class TestImport:
    def test_dry_run(self, ctx, client):
        toml_text = '[clients.foo]\nname = "Foo"\n'
        resp = client.post(
            "/istota/api/money/config/import?section=invoicing&dry_run=1",
            json={"text": toml_text},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["dry_run"] is True
        assert body["sections"][0]["section"] == "invoicing"
        # Database not touched.
        cfg = config_store.load_invoicing(ctx.db_path)
        assert "foo" not in cfg.clients

    def test_apply(self, ctx, client):
        resp = client.post(
            "/istota/api/money/config/import?section=invoicing",
            json={"text": '[clients.foo]\nname = "Foo"\n'},
        )
        assert resp.status_code == 200
        cfg = config_store.load_invoicing(ctx.db_path)
        assert "foo" in cfg.clients

    def test_unparseable(self, client):
        resp = client.post(
            "/istota/api/money/config/import?section=invoicing",
            json={"text": "this is not toml = "},
        )
        assert resp.status_code == 400

    def test_multipart_upload_applies(self, ctx, client):
        resp = client.post(
            "/istota/api/money/config/import?section=invoicing",
            files={"file": ("money.toml", b'[clients.foo]\nname = "Foo"\n', "text/plain")},
        )
        assert resp.status_code == 200, resp.text
        assert "foo" in config_store.load_invoicing(ctx.db_path).clients

    def test_multipart_declared_over_the_cap_is_refused_unread(self, client):
        # ISSUE-1259: the multipart branch read the form with no bound.
        from istota.money import routes

        resp = client.post(
            "/istota/api/money/config/import?section=invoicing",
            content=b"--b\r\n" + b"x" * 16,
            headers={
                "content-type": "multipart/form-data; boundary=b",
                "content-length": str(routes.CONFIG_IMPORT_MAX_BYTES * 2),
            },
        )
        assert resp.status_code == 413, resp.text
        assert resp.json()["status"] == "error"

    def test_json_body_over_the_cap_is_refused(self, client):
        from istota.money import routes

        big = b'{"text": "' + b"x" * (routes.CONFIG_IMPORT_MAX_BYTES + 1) + b'"}'
        resp = client.post(
            "/istota/api/money/config/import?section=invoicing",
            content=big,
            headers={"content-type": "application/json"},
        )
        assert resp.status_code == 413, resp.text
        assert resp.json()["status"] == "error"


# =============================================================================
# Collection CRUD hardening (money-config-editing spec, Stage 2)
#
# The /config/* routes were written as a thin passthrough for a trusted CLI
# caller. These cover the four sharp edges that only matter once a browser
# form is driving them.
# =============================================================================


API = "/istota/api/money"


def _seed_business(client) -> None:
    client.post(f"{API}/config/companies", json={"key": "main", "name": "Main LLC"})
    client.post(f"{API}/config/clients", json={"key": "acme", "name": "Acme Corp"})
    client.post(
        f"{API}/config/services",
        json={"key": "dev", "display_name": "Development", "rate": 150},
    )


class TestCreateMeansCreate:
    def test_duplicate_client_conflicts(self, ctx, client):
        client.post(f"{API}/config/clients", json={"key": "acme", "name": "Acme Corp"})
        resp = client.post(
            f"{API}/config/clients", json={"key": "acme", "name": "Acme Holdings"},
        )
        assert resp.status_code == 409
        assert "acme" in resp.json()["error"]
        # The existing record is untouched — the whole point of the guard.
        assert config_store.load_invoicing(ctx.db_path).clients["acme"].name == "Acme Corp"

    def test_duplicate_company_conflicts(self, client):
        client.post(f"{API}/config/companies", json={"key": "main", "name": "Main"})
        resp = client.post(f"{API}/config/companies", json={"key": "main", "name": "Other"})
        assert resp.status_code == 409

    def test_duplicate_service_conflicts(self, client):
        client.post(f"{API}/config/services", json={"key": "dev", "rate": 150})
        resp = client.post(f"{API}/config/services", json={"key": "dev", "rate": 200})
        assert resp.status_code == 409

    def test_put_still_upserts(self, client):
        """`ensure`-style idempotence stays available to CLI/agent callers."""
        resp = client.put(f"{API}/config/clients/fresh", json={"name": "Fresh"})
        assert resp.status_code == 200
        assert resp.json()["state"] == "created"

    def test_missing_key_rejected(self, client):
        assert client.post(f"{API}/config/clients", json={"name": "No key"}).status_code == 400

    def test_bad_key_rejected(self, client):
        resp = client.post(f"{API}/config/clients", json={"key": "has space", "name": "X"})
        assert resp.status_code == 400
        assert "key" in resp.json()["error"]


class TestFieldValidation:
    def test_unknown_key_named_in_error(self, client):
        resp = client.post(
            f"{API}/config/clients", json={"key": "acme", "nmae": "Acme"},
        )
        assert resp.status_code == 400
        assert "nmae" in resp.json()["error"]

    def test_unknown_key_on_put(self, client):
        client.post(f"{API}/config/clients", json={"key": "acme", "name": "Acme"})
        resp = client.put(f"{API}/config/clients/acme", json={"bogus": 1})
        assert resp.status_code == 400

    def test_store_rule_surfaces_as_400(self, client):
        # "hourly" is the plausible typo; the store rejects it and the route
        # passes the message through rather than 500ing.
        resp = client.post(
            f"{API}/config/services", json={"key": "dev", "type": "hourly"},
        )
        assert resp.status_code == 400
        assert "type" in resp.json()["error"]

    def test_non_numeric_rate_is_a_400_not_a_500(self, client):
        resp = client.post(f"{API}/config/services", json={"key": "dev", "rate": "abc"})
        assert resp.status_code == 400

    def test_wrong_json_type_rejected(self, client):
        resp = client.post(f"{API}/config/clients", json={"key": "acme", "name": 42})
        assert resp.status_code == 400
        resp = client.post(
            f"{API}/config/clients", json={"key": "acme", "schedule_day": True},
        )
        assert resp.status_code == 400

    def test_control_characters_rejected(self, client):
        resp = client.post(
            f"{API}/config/clients", json={"key": "acme", "name": "Acme\rCorp"},
        )
        assert resp.status_code == 400

    def test_newlines_allowed_in_prose_fields(self, client):
        """Address and payment instructions are genuinely multi-line."""
        resp = client.post(
            f"{API}/config/companies",
            json={"key": "main", "name": "Main", "address": "1 St\nCity",
                  "payment_instructions": "Wire to\nIBAN DE00"},
        )
        assert resp.status_code == 200
        assert resp.json()["company"]["address"] == "1 St\nCity"

    def test_empty_string_clears_an_optional_field(self, client):
        client.post(
            f"{API}/config/clients",
            json={"key": "acme", "name": "Acme", "entity": "main"},
        )
        resp = client.put(f"{API}/config/clients/acme", json={"entity": ""})
        assert resp.status_code == 200
        assert resp.json()["client"]["entity"] == ""

    def test_bundles_and_separate_round_trip(self, client):
        resp = client.post(
            f"{API}/config/clients",
            json={"key": "acme", "name": "Acme", "separate": ["dev"],
                  "bundles": [{"name": "Bundle", "services": ["dev"]}]},
        )
        assert resp.status_code == 200
        assert resp.json()["client"]["separate"] == ["dev"]
        # Omitting them preserves what's stored — the reason the forms can
        # leave them out without a nested-list editor.
        client.put(f"{API}/config/clients/acme", json={"name": "Acme Corp"})
        body = client.get(f"{API}/config/clients").json()["clients"][0]
        assert body["separate"] == ["dev"]
        assert body["bundles"] == [{"name": "Bundle", "services": ["dev"]}]


class TestDeleteMissing:
    def test_client_404(self, client):
        assert client.delete(f"{API}/config/clients/nope").status_code == 404

    def test_company_404(self, client):
        assert client.delete(f"{API}/config/companies/nope").status_code == 404

    def test_service_404(self, client):
        assert client.delete(f"{API}/config/services/nope").status_code == 404


class TestDeleteGuards:
    """Each collection's guard matches how badly its absence corrupts things."""

    def test_service_referenced_by_work_is_refused(self, ctx, client):
        from istota.money.work import add_work_entry, assign_invoice_number

        _seed_business(client)
        add_work_entry(ctx.data_dir, "2026-03-01", "acme", "dev", qty=3)
        add_work_entry(ctx.data_dir, "2026-03-02", "acme", "dev", qty=4)
        assign_invoice_number(ctx.data_dir, [1], "INV-000001")

        resp = client.delete(f"{API}/config/services/dev")
        assert resp.status_code == 409
        body = resp.json()
        assert body["references"]["work_entries"] == 2
        assert body["references"]["invoices"] == 1
        assert "dev" in config_store.load_invoicing(ctx.db_path).services

    def test_unreferenced_service_deletes(self, ctx, client):
        _seed_business(client)
        resp = client.delete(f"{API}/config/services/dev")
        assert resp.status_code == 200
        assert "dev" not in config_store.load_invoicing(ctx.db_path).services

    def test_entity_referenced_by_client_is_refused(self, ctx, client):
        _seed_business(client)
        client.put(f"{API}/config/clients/acme", json={"entity": "main"})
        resp = client.delete(f"{API}/config/companies/main")
        assert resp.status_code == 409
        assert resp.json()["references"]["clients"] == ["acme"]

    def test_default_entity_is_refused(self, ctx, client):
        _seed_business(client)
        client.post(f"{API}/config/companies", json={"key": "spare", "name": "Spare"})
        client.put(f"{API}/config/invoicing", json={"default_entity": "spare"})
        resp = client.delete(f"{API}/config/companies/spare")
        assert resp.status_code == 409
        assert resp.json()["references"]["default_entity"] is True

    def test_entity_clients_fall_back_to_is_refused(self, ctx, client):
        """A blank `entity` on a client means "bill under the default".

        Reading only the *stored* scalar isn't enough: with no default pinned,
        `load_invoicing` derives one from the first company, so deleting it
        would silently repoint every such client at whichever company happens
        to be next — the exact wrong-legal-entity-on-the-PDF failure.
        """
        _seed_business(client)
        client.post(f"{API}/config/companies", json={"key": "spare", "name": "Spare"})
        # acme has no explicit entity, so it bills under whatever the default is.
        resp = client.delete(f"{API}/config/companies/main")
        assert resp.status_code == 409
        assert resp.json()["references"]["default_for_clients"] == 1

    def test_unreferenced_entity_deletes(self, ctx, client):
        """A sole entity nobody points at is deletable — the bootstrap path.

        `load_invoicing` *derives* a default_entity when none is stored, so
        the guard has to read the stored scalar (and count who actually falls
        back to it) or a fresh user could never undo their first entity.
        """
        client.post(f"{API}/config/companies", json={"key": "main", "name": "Main LLC"})
        resp = client.delete(f"{API}/config/companies/main")
        assert resp.status_code == 200
        assert "main" not in config_store.load_invoicing(ctx.db_path).companies

    def test_client_delete_is_soft(self, ctx, client):
        from istota.money.work import add_work_entry

        _seed_business(client)
        add_work_entry(ctx.data_dir, "2026-03-01", "acme", "dev", qty=3)
        resp = client.delete(f"{API}/config/clients/acme")
        assert resp.status_code == 200
        assert resp.json()["references"]["work_entries"] == 1
        assert "acme" not in config_store.load_invoicing(ctx.db_path).clients

    def test_empty_data_dir_counts_as_zero_references(self, ctx, client):
        _seed_business(client)
        assert not (ctx.data_dir / "invoices").exists()
        assert client.delete(f"{API}/config/services/dev").status_code == 200

    def test_unreadable_work_store_refuses_rather_than_deleting_blind(
        self, ctx, client, monkeypatch,
    ):
        """If we can't count references, we can't know the delete is safe."""
        _seed_business(client)

        def boom(*a, **kw):
            raise OSError("work store unreadable")

        monkeypatch.setattr("istota.money.work.load_work_entries", boom)
        resp = client.delete(f"{API}/config/services/dev")
        assert resp.status_code == 500
        assert resp.json()["status"] == "error"
        assert "dev" in config_store.load_invoicing(ctx.db_path).services


class TestEmptyConfigBootstrap:
    def test_business_settings_defaults_is_null_when_unconfigured(self, client):
        body = client.get(f"{API}/business-settings").json()
        assert body["defaults"] is None
        assert body["entities"] == []
        assert body["services"] == []

    def test_defaults_present_once_configured(self, client):
        _seed_business(client)
        body = client.get(f"{API}/business-settings").json()
        assert body["defaults"]["currency"] == "USD"


# =============================================================================
# Delete guards — the fail-open cases
# =============================================================================


def _seed_work(ctx, **kwargs):
    from istota.money.work import add_work_entry

    defaults = dict(entry_date="2026-03-01", client="acme", service="dev", qty=3)
    defaults.update(kwargs)
    return add_work_entry(ctx.data_dir, **defaults)


def _quarantine_year(ctx, year: int = 2026) -> None:
    """Write a year file whose second row the loader can't model.

    The work-log import refuses such a file, so the work store stays blocked
    and a reference count over it cannot be taken.
    """
    work_dir = ctx.data_dir / "invoices" / "work"
    work_dir.mkdir(parents=True, exist_ok=True)
    (work_dir / f"{year}.toml").write_text(
        "[[entries]]\n"
        'date = 2026-03-01\nclient = "acme"\nservice = "dev"\nqty = 1\n\n'
        "[[entries]]\n"
        'date = 2026-03-02\nclient = "acme"\n'  # no service — unreadable
    )


class TestEntityGuardCountsWorkEntries:
    """`resolve_entity` checks `entry.entity` *before* the client's, so an
    entry pinned to an entity re-bills under a different one if it vanishes."""

    def test_pinned_entry_blocks_delete(self, ctx, client):
        config_store.upsert_company(ctx.db_path, "oldco", name="Old Co")
        config_store.upsert_company(ctx.db_path, "newco", name="New Co")
        _seed_work(ctx, entity="oldco")

        resp = client.delete("/istota/api/money/config/companies/oldco")
        assert resp.status_code == 409
        assert "pinned" in resp.json()["error"]
        assert resp.json()["references"]["work_entries"] == 1
        assert "oldco" in config_store.load_invoicing(ctx.db_path).companies

    def test_unpinned_entity_still_deletable(self, ctx, client):
        config_store.upsert_company(ctx.db_path, "first", name="First")
        config_store.upsert_company(ctx.db_path, "spare", name="Spare")
        _seed_work(ctx, entity="first")

        resp = client.delete("/istota/api/money/config/companies/spare")
        assert resp.status_code == 200


class TestEntityGuardUsesTheRealDefault:
    """A stored `default_entity` naming no company is an ordinary outcome of
    migrating a TOML with clients but no `[companies]` block. `load_invoicing`
    then falls back to the *first* company, so that is the entity blank-entity
    clients really bill under — trusting the stale scalar let it be deleted."""

    def test_dangling_stored_default_still_protects_the_real_fallback(self, ctx, client):
        config_store.upsert_company(ctx.db_path, "acme", name="Acme LLC")
        config_store.upsert_client(ctx.db_path, "globex", name="Globex", entity="")
        cfg = config_store.load_invoicing(ctx.db_path)
        cfg.default_entity = "nonexistent"
        config_store.save_invoicing(ctx.db_path, cfg, replace_collections=False)

        # Precondition: the config still resolves invoices to `acme`.
        assert config_store.load_invoicing(ctx.db_path).company.key == "acme"

        resp = client.delete("/istota/api/money/config/companies/acme")
        assert resp.status_code == 409
        assert resp.json()["references"]["default_for_clients"] == 1
        assert "acme" in config_store.load_invoicing(ctx.db_path).companies

    def test_a_fresh_users_only_entity_is_still_deletable(self, ctx, client):
        """No clients means nothing falls back to it — bootstrapping works."""
        config_store.upsert_company(ctx.db_path, "main", name="Main")
        resp = client.delete("/istota/api/money/config/companies/main")
        assert resp.status_code == 200


class TestGuardsFailClosedOnABlockedWorkStore:
    """A year file the import refuses leaves the work store unreadable, so a
    count would be a guess. The strict deletes refuse; the soft client delete
    doesn't."""

    def test_service_delete_refused(self, ctx, client):
        config_store.upsert_service(ctx.db_path, "consulting", display_name="Consulting")
        _quarantine_year(ctx)

        resp = client.delete("/istota/api/money/config/services/consulting")
        assert resp.status_code == 500
        assert "work log migration blocked" in resp.json()["error"]
        assert "consulting" in config_store.load_invoicing(ctx.db_path).services

    def test_entity_delete_refused(self, ctx, client):
        config_store.upsert_company(ctx.db_path, "spare", name="Spare")
        config_store.upsert_company(ctx.db_path, "main", name="Main")
        _quarantine_year(ctx)

        resp = client.delete("/istota/api/money/config/companies/spare")
        assert resp.status_code == 500
        assert "work log migration blocked" in resp.json()["error"]

    def test_client_delete_still_allowed(self, ctx, client):
        """It destroys nothing, so refusing would strand the user."""
        config_store.upsert_client(ctx.db_path, "acme", name="Acme")
        _quarantine_year(ctx)

        resp = client.delete("/istota/api/money/config/clients/acme")
        assert resp.status_code == 200
        assert "acme" not in config_store.load_invoicing(ctx.db_path).clients

    def test_a_clean_store_deletes_an_unused_service(self, ctx, client):
        config_store.upsert_service(ctx.db_path, "design", display_name="Design")
        _seed_work(ctx, service="dev")

        resp = client.delete("/istota/api/money/config/services/design")
        assert resp.status_code == 200
        assert resp.json()["references"] == {"work_entries": 0, "invoices": 0}


class TestClientReferenceCountIsCaseInsensitive:
    def test_legacy_mixed_case_key_counts_its_entries(self, ctx, client):
        config_store.init_db(ctx.db_path)
        with config_store._connect(ctx.db_path) as conn:
            conn.execute(
                "INSERT INTO invoicing_clients(key, name) VALUES (?, ?)", ("Acme", "Acme"),
            )
        _seed_work(ctx, client="acme")

        resp = client.delete("/istota/api/money/config/clients/Acme")
        assert resp.status_code == 200
        assert resp.json()["references"]["work_entries"] == 1


class TestClientKeyCaseOnCreate:
    def test_mixed_case_key_is_a_400(self, client):
        resp = client.post(
            "/istota/api/money/config/clients", json={"key": "Acme", "name": "Acme"},
        )
        assert resp.status_code == 400
        assert "lowercase" in resp.json()["error"]

    def test_lowercase_key_accepted(self, client):
        resp = client.post(
            "/istota/api/money/config/clients", json={"key": "acme", "name": "Acme"},
        )
        assert resp.status_code == 200


# =============================================================================
# Body handling + PUT semantics
# =============================================================================


class TestMalformedBody:
    """Reading an unparseable body as `{}` turned a broken request into a
    silent write that created a defaults-only record and answered 200."""

    def test_put_rejects_non_json(self, ctx, client):
        resp = client.put(
            "/istota/api/money/config/clients/ghost",
            content="not json",
            headers={"Content-Type": "application/json"},
        )
        assert resp.status_code == 400
        assert "ghost" not in config_store.load_invoicing(ctx.db_path).clients

    def test_put_rejects_a_json_array(self, client):
        resp = client.put("/istota/api/money/config/clients/ghost", json=[1, 2])
        assert resp.status_code == 400

    def test_post_rejects_non_json(self, client):
        resp = client.post(
            "/istota/api/money/config/services",
            content="{oops",
            headers={"Content-Type": "application/json"},
        )
        assert resp.status_code == 400

    def test_invoicing_put_rejects_non_json(self, client):
        resp = client.put(
            "/istota/api/money/config/invoicing",
            content="not json",
            headers={"Content-Type": "application/json"},
        )
        assert resp.status_code == 400

    def test_an_empty_body_is_a_noop_update(self, ctx, client):
        config_store.upsert_client(ctx.db_path, "acme", name="Acme")
        resp = client.put("/istota/api/money/config/clients/acme", content="")
        assert resp.status_code == 200
        assert config_store.load_invoicing(ctx.db_path).clients["acme"].name == "Acme"


class TestPutCreateFalse:
    """The forms only ever PUT a record they loaded; a key another tab deleted
    should 404 rather than resurrect as a partial record."""

    def test_missing_key_404s(self, ctx, client):
        resp = client.put(
            "/istota/api/money/config/clients/ghost?create=false", json={"name": "Ghost"},
        )
        assert resp.status_code == 404
        assert "ghost" not in config_store.load_invoicing(ctx.db_path).clients

    def test_entity_and_service_honour_it_too(self, client):
        assert client.put(
            "/istota/api/money/config/companies/ghost?create=false", json={"name": "G"},
        ).status_code == 404
        assert client.put(
            "/istota/api/money/config/services/ghost?create=false", json={"display_name": "G"},
        ).status_code == 404

    def test_default_still_upserts_for_ensure_callers(self, ctx, client):
        resp = client.put("/istota/api/money/config/clients/fresh", json={"name": "Fresh"})
        assert resp.status_code == 200
        assert "fresh" in config_store.load_invoicing(ctx.db_path).clients


class TestPutSurfacesStoreErrors:
    """The `except ValueError` blocks on the PUT handlers were untested."""

    def test_service_type(self, ctx, client):
        config_store.upsert_service(ctx.db_path, "dev", display_name="Dev")
        resp = client.put("/istota/api/money/config/services/dev", json={"type": "hourly"})
        assert resp.status_code == 400
        assert "hourly" in resp.json()["error"]

    def test_client_schedule(self, ctx, client):
        config_store.upsert_client(ctx.db_path, "acme", name="Acme")
        resp = client.put("/istota/api/money/config/clients/acme", json={"schedule": "weekly"})
        assert resp.status_code == 400

    def test_company_account(self, ctx, client):
        config_store.upsert_company(ctx.db_path, "main", name="Main")
        resp = client.put(
            "/istota/api/money/config/companies/main", json={"ar_account": "assets ar"},
        )
        assert resp.status_code == 400

    def test_company_logo_escape(self, ctx, client):
        config_store.upsert_company(ctx.db_path, "main", name="Main")
        resp = client.put(
            "/istota/api/money/config/companies/main", json={"logo": "/etc/passwd"},
        )
        assert resp.status_code == 400
        assert config_store.load_invoicing(ctx.db_path).companies["main"].logo == ""


class TestUnknownKeysNamedPerCollection:
    def test_entity(self, client):
        resp = client.post(
            "/istota/api/money/config/companies", json={"key": "main", "nmae": "Main"},
        )
        assert resp.status_code == 400
        assert "nmae" in resp.json()["error"]

    def test_service(self, client):
        resp = client.post(
            "/istota/api/money/config/services", json={"key": "dev", "raet": 1},
        )
        assert resp.status_code == 400
        assert "raet" in resp.json()["error"]


class TestInvoicingScalarHardening:
    def test_non_integer_invoice_number_refused(self, ctx, client):
        resp = client.put(
            "/istota/api/money/config/invoicing", json={"next_invoice_number": "lots"},
        )
        assert resp.status_code == 400
        assert config_store.load_invoicing(ctx.db_path).next_invoice_number == 1

    def test_unknown_default_entity_refused(self, ctx, client):
        resp = client.put(
            "/istota/api/money/config/invoicing", json={"default_entity": "nope"},
        )
        assert resp.status_code == 400

    def test_known_default_entity_accepted(self, ctx, client):
        config_store.upsert_company(ctx.db_path, "main", name="Main")
        resp = client.put(
            "/istota/api/money/config/invoicing", json={"default_entity": "main"},
        )
        assert resp.status_code == 200
        assert config_store.load_invoicing(ctx.db_path).default_entity == "main"

    def test_malformed_default_account_refused(self, client):
        resp = client.put(
            "/istota/api/money/config/invoicing", json={"default_ar_account": "assets ar"},
        )
        assert resp.status_code == 400

    def test_zero_invoice_number_refused(self, client):
        resp = client.put(
            "/istota/api/money/config/invoicing", json={"next_invoice_number": 0},
        )
        assert resp.status_code == 400


class TestMonarchSyncSettings:
    def test_rejects_unparseable_default_account(self, client):
        resp = client.put(
            "/istota/api/money/config/monarch",
            json={"default_account": "Assets:Bank (Checking)"},
        )
        assert resp.status_code == 400
        body = client.get("/istota/api/money/config/monarch").json()
        assert body["sync"]["default_account"] == "Assets:Bank:Checking"

    def test_accepts_a_valid_default_account(self, client):
        resp = client.put(
            "/istota/api/money/config/monarch",
            json={"default_account": "Assets:Bank:Savings"},
        )
        assert resp.status_code == 200
        body = client.get("/istota/api/money/config/monarch").json()
        assert body["sync"]["default_account"] == "Assets:Bank:Savings"

    def test_an_unrelated_bad_row_does_not_block_the_edit(self, ctx, client):
        with config_store._connect(ctx.db_path) as conn:
            config_store._insert_rule_v2(conn, {
                "name": "", "source": "monarch-api", "priority": 200,
                "enabled": True, "origin": "user", "note": "",
                "conditions": [{"field": "category", "op": "iexact", "value": "Fees"}],
                "actions": [config_store._v2_map_action(
                    "", "posting_account", "Expenses:Fees (Bank)",
                )],
            })
        resp = client.put(
            "/istota/api/money/config/monarch", json={"lookback_days": 30},
        )
        assert resp.status_code == 200
        assert client.get("/istota/api/money/config/monarch").json()[
            "sync"
        ]["lookback_days"] == 30

    def test_rejects_an_empty_default_account(self, client):
        resp = client.put(
            "/istota/api/money/config/monarch", json={"default_account": ""},
        )
        assert resp.status_code == 400


# =============================================================================
# Transaction rules
# =============================================================================

RULES = "/istota/api/money/config/transaction-rules"

SOFTWARE_RULE = {
    "source": "monarch-api",
    "conditions": [{"field": "category", "op": "iexact", "value": "Software"}],
    "actions": [{
        "type": "book", "ledger": "personal", "slot": "posting",
        "account": "Expenses:Biz:Software",
    }],
}


def _rule(client, **fields):
    """Create one rule through the API and hand back the stored rule."""
    resp = client.post(RULES, json={**SOFTWARE_RULE, **fields})
    assert resp.status_code == 200, resp.text
    return resp.json()["rule"]


def _when(field, op, value):
    return [{"field": field, "op": op, "value": value}]


def _unmigrate(ctx):
    """Put the database in a failed v2 migration's state: v1 still in force."""
    import sqlite3

    with sqlite3.connect(ctx.db_path) as conn:
        conn.execute(
            "DELETE FROM schema_meta WHERE key = ?",
            (config_store._RULES_V2_MIGRATION_SENTINEL,),
        )
        conn.commit()


class TestTransactionRulesList:
    def test_every_rule_in_evaluation_order(self, client):
        late = _rule(client, priority=300)
        early = _rule(client, priority=5, conditions=_when("payee", "contains", "Cafe"))
        body = client.get(RULES).json()
        assert body["status"] == "ok"
        ids = [r["id"] for r in body["rules"]]
        assert ids.index(early["id"]) < ids.index(late["id"])
        assert body["rules"][0]["conditions"] == _when("payee", "contains", "Cafe")

    def test_the_filters(self, client):
        mine = _rule(client, name="Hosting bills")
        listed = client.get(f"{RULES}?source=monarch-api&origin=user").json()["rules"]
        assert [r["id"] for r in listed] == [mine["id"]]
        assert [r["id"] for r in client.get(f"{RULES}?q=hosting").json()["rules"]] == [
            mine["id"],
        ]
        seeds = client.get(f"{RULES}?source=&origin=seed").json()["rules"]
        assert seeds and all(r["origin"] == "seed" for r in seeds)

    def test_disabled_rules_are_listed_unless_asked_not_to(self, client):
        off = _rule(client, enabled=False)
        assert off["id"] in [r["id"] for r in client.get(RULES).json()["rules"]]
        assert off["id"] not in [
            r["id"] for r in client.get(f"{RULES}?include_disabled=false").json()["rules"]
        ]

    def test_before_the_migration_the_list_is_refused(self, ctx, client):
        _unmigrate(ctx)
        resp = client.get(RULES)
        assert resp.status_code == 409
        assert resp.json()["error"] == "transaction rules are not migrated yet"


class TestTransactionRuleCreate:
    def test_creates_and_returns_the_stored_rule(self, ctx, client):
        rule = _rule(client, name="Software")
        assert rule["origin"] == "user"
        assert rule["actions"] == SOFTWARE_RULE["actions"]
        assert config_store.get_transaction_rule(ctx.db_path, rule["id"]) == rule

    def test_source_must_be_sent_explicitly(self, ctx, client):
        body = {k: v for k, v in SOFTWARE_RULE.items() if k != "source"}
        resp = client.post(RULES, json=body)
        assert resp.status_code == 400
        assert resp.json()["field"] == "source"
        assert not [
            r for r in config_store.list_transaction_rules(ctx.db_path, origin="user")
        ]

    def test_an_empty_source_is_legal_when_it_is_sent(self, client):
        assert _rule(client, source="")["source"] == ""

    @pytest.mark.parametrize("change,field", [
        ({"conditions": []}, "conditions"),
        ({"conditions": _when("amount", "between", {"min": "9", "max": "1"})},
         "conditions[0].value"),
        ({"conditions": _when("colour", "is", "red")}, "conditions[0].field"),
        ({"actions": [{"type": "book", "slot": "posting", "account": "expenses:nope"}]},
         "actions[0].account"),
        ({"actions": [{"type": "category", "category_id": 99999}]},
         "actions[0].category_id"),
        ({"priority": -1}, "priority"),
    ])
    def test_a_bad_field_is_a_400_naming_its_path(self, client, change, field):
        resp = client.post(RULES, json={**SOFTWARE_RULE, **change})
        assert resp.status_code == 400
        assert resp.json()["field"] == field

    def test_the_refusal_does_not_echo_a_value(self, client):
        resp = client.post(RULES, json={
            **SOFTWARE_RULE,
            "conditions": _when("payee", "contains", "Zq7" * 100),
            "actions": [{"type": "book", "slot": "posting", "account": "nope:Zq9"}],
        })
        assert resp.status_code == 400
        assert "Zq7" not in resp.text and "Zq9" not in resp.text

    def test_the_same_conditions_are_a_400_naming_the_rule(self, client):
        first = _rule(client)
        resp = client.post(RULES, json={
            **SOFTWARE_RULE, "actions": [{"type": "rename", "payee": "Vendor"}],
        })
        assert resp.status_code == 400
        assert f"(id {first['id']})" in resp.json()["error"]
        assert resp.json()["field"] == "conditions"
        assert "Software" not in resp.text

    def test_a_body_that_is_not_an_object_is_a_400(self, client):
        assert client.post(RULES, json=["x"]).status_code == 400

    @pytest.mark.parametrize("key", ["colour", "origin", "id", "db_path"])
    def test_an_unknown_or_store_owned_field_is_a_400(self, client, key):
        resp = client.post(RULES, json={**SOFTWARE_RULE, key: "seed"})
        assert resp.status_code == 400
        assert key in resp.json()["error"]

    def test_before_the_migration_writes_are_a_409(self, ctx, client):
        _unmigrate(ctx)
        resp = client.post(RULES, json=SOFTWARE_RULE)
        assert resp.status_code == 409
        assert resp.json()["error"] == "transaction rules are not migrated yet"


class TestTransactionRuleUpdate:
    def test_replaces_the_whole_rule(self, client):
        rule = _rule(client, name="Software", note="kept?")
        resp = client.put(f"{RULES}/{rule['id']}", json={**SOFTWARE_RULE, "priority": 7})
        assert resp.status_code == 200, resp.text
        updated = resp.json()["rule"]
        assert updated["priority"] == 7
        assert (updated["name"], updated["note"]) == ("", "")

    def test_a_missing_rule_is_a_404(self, client):
        assert client.put(f"{RULES}/99999", json=SOFTWARE_RULE).status_code == 404

    def test_a_bad_field_is_a_400_naming_its_path(self, client):
        rule = _rule(client)
        resp = client.put(f"{RULES}/{rule['id']}", json={**SOFTWARE_RULE, "actions": []})
        assert resp.status_code == 400
        assert resp.json()["field"] == "actions"

    def test_an_update_onto_another_rules_conditions_is_a_400(self, client):
        first = _rule(client)
        second = _rule(client, conditions=_when("payee", "contains", "Cafe"))
        resp = client.put(f"{RULES}/{second['id']}", json=SOFTWARE_RULE)
        assert resp.status_code == 400
        assert f"id {first['id']}" in resp.json()["error"]

    def test_before_the_migration_it_is_a_409(self, ctx, client):
        rule = _rule(client)
        _unmigrate(ctx)
        assert client.put(f"{RULES}/{rule['id']}", json=SOFTWARE_RULE).status_code == 409


class TestTransactionRuleDelete:
    def test_removes_the_rule(self, ctx, client):
        rule = _rule(client)
        body = client.delete(f"{RULES}/{rule['id']}").json()
        assert body == {"status": "ok", "removed": True}
        assert config_store.get_transaction_rule(ctx.db_path, rule["id"]) is None

    def test_a_missing_rule_is_ok_and_not_removed(self, client):
        assert client.delete(f"{RULES}/99999").json()["removed"] is False

    def test_before_the_migration_it_is_a_409(self, ctx, client):
        rule = _rule(client)
        _unmigrate(ctx)
        assert client.delete(f"{RULES}/{rule['id']}").status_code == 409


class TestTransactionRuleTest:
    BODY = {"ledger": "personal", "source": "monarch-api"}

    def _test(self, client, **fields):
        resp = client.post(f"{RULES}/test", json={**self.BODY, **fields})
        assert resp.status_code == 200, resp.text
        return resp.json()

    def test_classifies_and_books_for_the_ledger(self, client):
        rule = _rule(client, conditions=_when("description", "contains", "GITHUB"), actions=[
            {"type": "rename", "payee": "GitHub"},
            {"type": "tags", "add": ["business"]},
            {"type": "book", "ledger": "personal", "slot": "posting",
             "account": "Expenses:Biz:Software"},
        ])
        body = self._test(client, description="GITHUB INC 123", payee="x", amount="-12.50")
        cls = body["classification"]
        assert (cls["payee"], cls["tags"]) == ("GitHub", ["business"])
        assert body["booking"] == {
            "posting": "Expenses:Biz:Software", "contra": None,
            "contra_source": "import_default",
        }
        (line,) = [t for t in body["trace"] if t["rule_id"] == rule["id"]]
        assert line["outcome"] == "applied"
        assert [s["outcome"] for s in line["slots"]] == ["applied"] * 3

    def test_a_ledger_account_condition_reads_the_ledger_account_field(self, client):
        rule = _rule(
            client, source="",
            conditions=_when("ledger_account", "starts_with", "Assets:Example-Bank:"),
            actions=[{"type": "tags", "add": ["business"]}],
        )
        hit = self._test(client, ledger_account="Assets:Example-Bank:Checking")
        assert [h["rule_id"] for h in hit["classification"]["hits"]] == [rule["id"]]
        miss = self._test(client, account="Assets:Example-Bank:Checking")
        assert rule["id"] not in [h["rule_id"] for h in miss["classification"]["hits"]]

    def test_a_seeded_category_books_its_account(self, client):
        body = self._test(client, category="Groceries")
        assert body["classification"]["category_label"] == "Food › Groceries"
        assert body["booking"]["posting"] == "Expenses:Food:Groceries"

    def test_the_trace_names_the_rule_that_shadowed_an_action(self, client):
        winner = _rule(client, priority=10, conditions=_when("payee", "contains", "Git"),
                       actions=[{"type": "rename", "payee": "First"}])
        loser = _rule(client, priority=20, conditions=_when("payee", "exact", "GitHub"),
                      actions=[{"type": "rename", "payee": "Second"},
                               {"type": "notes", "notes": "hosting"}])
        trace = {t["rule_id"]: t for t in self._test(client, payee="GitHub")["trace"]}
        assert trace[winner["id"]]["outcome"] == "applied"
        assert trace[loser["id"]]["outcome"] == "partly_applied"
        assert trace[loser["id"]]["slots"] == [
            {"slot": "payee", "outcome": "shadowed", "shadowed_by": winner["id"]},
            {"slot": "notes", "outcome": "applied", "shadowed_by": None},
        ]

    def test_a_global_book_shadows_a_later_ledger_book(self, client):
        wide = _rule(client, priority=10, conditions=_when("payee", "contains", "Git"),
                     actions=[{"type": "book", "slot": "posting", "account": "Expenses:Wide"}])
        narrow = _rule(client, priority=20, conditions=_when("payee", "exact", "GitHub"))
        body = self._test(client, payee="GitHub")
        assert body["booking"]["posting"] == "Expenses:Wide"
        line = next(t for t in body["trace"] if t["rule_id"] == narrow["id"])
        assert line["slots"][0]["shadowed_by"] == wide["id"]

    def test_a_skip_ends_the_pass(self, client):
        before = _rule(client, priority=5, conditions=_when("payee", "contains", "Git"),
                       actions=[{"type": "rename", "payee": "Early"}])
        skip = _rule(client, priority=10, conditions=_when("tag", "iexact", "Personal"),
                     actions=[{"type": "skip"}])
        after = _rule(client, priority=20, conditions=_when("payee", "exact", "GitHub"))
        body = self._test(client, payee="GitHub", tags=["personal"])
        assert body["classification"]["skip"] is True
        assert body["booking"] is None
        trace = {t["rule_id"]: t["outcome"] for t in body["trace"]}
        assert trace[before["id"]] == "superseded_by_skip"
        assert trace[skip["id"]] == "applied"
        assert trace[after["id"]] == "not_evaluated"

    def test_a_ledger_skip_keeps_only_that_ledger_out(self, client):
        _rule(client, conditions=_when("payee", "exact", "GitHub"),
              actions=[{"type": "skip", "ledger": "personal"}])
        assert self._test(client, payee="GitHub")["booking"] is None
        other = self._test(client, payee="GitHub", ledger="business")
        assert other["booking"]["posting"] == "Expenses:Uncategorized"

    def test_a_rule_that_did_not_match_says_so(self, client):
        rule = _rule(client)
        trace = self._test(client, category="Rent")["trace"]
        assert next(t for t in trace if t["rule_id"] == rule["id"])["outcome"] == "no_match"

    def test_disabled_rules_are_not_in_the_trace(self, client):
        rule = _rule(client, enabled=False)
        assert rule["id"] not in [t["rule_id"] for t in self._test(client)["trace"]]

    def test_ledger_and_source_must_be_sent(self, client):
        resp = client.post(f"{RULES}/test", json={"ledger": "personal"})
        assert resp.status_code == 400
        assert "source" in resp.json()["error"]

    @pytest.mark.parametrize("change,field", [
        ({"payee": 3}, "payee"),
        ({"tags": "business"}, "tags"),
        ({"amount": "1.234"}, "amount"),
        ({"amount": True}, "amount"),
    ])
    def test_a_bad_input_is_a_400_naming_it(self, client, change, field):
        resp = client.post(f"{RULES}/test", json={**self.BODY, **change})
        assert resp.status_code == 400
        assert resp.json()["field"] == field

    def test_an_amount_condition_reads_the_amount(self, client):
        rule = _rule(client, conditions=_when("amount", "gt", "20"),
                     actions=[{"type": "notes", "notes": "big"}])
        assert self._test(client, amount=-25)["classification"]["notes"] == "big"
        line = next(
            t for t in self._test(client, amount="19.99")["trace"] if t["rule_id"] == rule["id"]
        )
        assert line["outcome"] == "no_match"

    def test_an_uncompilable_row_is_reported_as_dropped(self, ctx, client):
        import sqlite3

        rule = _rule(client)
        with sqlite3.connect(ctx.db_path) as conn:
            conn.execute(
                "UPDATE transaction_rules_v2 SET actions_json = '[{\"type\": \"x\"}]' "
                "WHERE id = ?", (rule["id"],),
            )
            conn.commit()
        body = self._test(client, category="Software")
        assert body["dropped"] == [rule["id"]]
        assert rule["id"] not in [t["rule_id"] for t in body["trace"]]

    def test_before_the_migration_it_is_a_409(self, ctx, client):
        _unmigrate(ctx)
        resp = client.post(f"{RULES}/test", json={**self.BODY, "category": "Software"})
        assert resp.status_code == 409
        assert resp.json()["error"] == "transaction rules are not migrated yet"


class TestTransactionRuleCoverage:
    def _seed(self, ctx):
        from istota.money.db import get_db, init_db, track_monarch_transactions_batch

        init_db(ctx.db_path)
        with get_db(ctx.db_path) as conn:
            track_monarch_transactions_batch(conn, [
                {"id": "a", "amount": -1, "merchant": "A", "txn_date": "2026-07-01",
                 "src_category": "Software", "src_account": "Chase",
                 "posted_account": "Expenses:Biz:Software"},
                {"id": "b", "amount": -2, "merchant": "B", "txn_date": "2026-07-02",
                 "src_category": "Software", "src_account": "Chase",
                 "posted_account": "Expenses:Biz:Software"},
                {"id": "c", "amount": -3, "merchant": "C", "txn_date": "2026-07-03",
                 "src_category": "Widgets",
                 "posted_account": "Expenses:Uncategorized:Widgets"},
                {"id": "d", "amount": -4, "merchant": "D", "txn_date": "2026-06-01",
                 "posted_account": "Expenses:Old"},
            ], profile="biz")

    def test_returns_values_counts_and_the_posted_account(self, ctx, client):
        self._seed(ctx)
        body = client.get(f"{RULES}/coverage?field=category").json()
        assert body["status"] == "ok"
        by_value = {v["value"]: v for v in body["values"]}
        assert by_value["Software"]["count"] == 2
        assert by_value["Software"]["last_seen"] == "2026-07-02"
        assert by_value["Widgets"]["posted_account"] == "Expenses:Uncategorized:Widgets"

    def test_untraced_rows_are_a_separate_count(self, ctx, client):
        self._seed(ctx)
        body = client.get(f"{RULES}/coverage?field=category").json()
        assert body["untraced"] == 1

    def test_the_untraced_count_is_absent_for_the_account_field(self, ctx, client):
        """It counts rows with no ``src_category``, which says nothing about
        the account column — a row can carry a category and no account."""
        self._seed(ctx)
        resp = client.get(f"{RULES}/coverage?field=account")
        assert resp.status_code == 200
        body = resp.json()
        assert "untraced" not in body
        assert [v["value"] for v in body["values"]] == ["Chase"]

    def test_the_profile_scopes_the_read(self, ctx, client):
        self._seed(ctx)
        assert client.get(
            f"{RULES}/coverage?field=category&profile=biz",
        ).json()["values"]
        assert client.get(
            f"{RULES}/coverage?field=category&profile=other",
        ).json()["values"] == []

    def test_an_unknown_field_is_a_400(self, ctx, client):
        self._seed(ctx)
        assert client.get(f"{RULES}/coverage?field=payee").status_code == 400

    def test_it_answers_what_the_skill_and_cli_answer(self, ctx, client):
        from istota.money.core.transactions import rule_coverage

        self._seed(ctx)
        for query, kwargs in (
            ("field=category", {}),
            ("field=account&limit=1&profile=biz", {"field": "account", "limit": 1,
                                                    "profile": "biz"}),
        ):
            body = client.get(f"{RULES}/coverage?{query}").json()
            assert body == {"status": "ok", **rule_coverage(ctx.db_path, **kwargs)}

    def test_a_value_booked_through_a_category_names_it(self, ctx, client):
        from istota.money import config_store
        from istota.money.db import get_db, init_db, track_monarch_transactions_batch

        category = config_store.create_category(
            ctx.db_path, name="Tools", group_name="Business", kind="expense",
            account="Expenses:Business:Tools",
        )
        init_db(ctx.db_path)
        with get_db(ctx.db_path) as conn:
            track_monarch_transactions_batch(conn, [
                {"id": "a", "amount": -1, "merchant": "A", "txn_date": "2026-07-01",
                 "src_category": "Software", "category_id": category["id"],
                 "posted_account": "Expenses:Business:Tools"},
                {"id": "b", "amount": -2, "merchant": "B", "txn_date": "2026-07-02",
                 "src_category": "Widgets", "posted_account": "Expenses:W"},
                {"id": "c", "amount": -3, "merchant": "C", "txn_date": "2026-07-03",
                 "src_category": "Gone", "category_id": 99999,
                 "posted_account": "Expenses:Uncategorized:Gone"},
            ])
        body = client.get(f"{RULES}/coverage?field=category").json()
        by_value = {v["value"]: v for v in body["values"]}
        assert by_value["Software"]["category_label"] == "Business › Tools"
        assert by_value["Widgets"]["category_label"] is None
        assert by_value["Gone"]["category_label"] is None

    def test_an_empty_table_is_an_empty_list(self, ctx, client):
        from istota.money.db import init_db

        init_db(ctx.db_path)
        body = client.get(f"{RULES}/coverage?field=category").json()
        assert body["values"] == []
        assert body["untraced"] == 0

    def test_a_db_that_never_saw_the_tracking_schema_is_not_a_500(self, client):
        """Every other money route reaches its table through a `config_store`
        accessor, each of which calls `init_db`; this one goes to `money_db`
        directly, whose `get_db` creates an empty file and no tables. The
        `ctx` fixture runs only `config_store.init_db`, so this test's DB has
        the rule tables and not `monarch_synced_transactions` — the state a
        user lands in by opening the rules page before any other money
        endpoint."""
        resp = client.get(f"{RULES}/coverage?field=category")
        assert resp.status_code == 200
        assert resp.json()["values"] == []

    def test_a_pre_migration_db_is_not_a_500(self, ctx, client):
        """`profile` arrives with `_migrate_monarch_synced_columns`, so on a
        table predating it the new query's own filter is what breaks: `no
        such column: profile`, an `OperationalError` the route's `except
        ValueError` does not catch."""
        import sqlite3

        with sqlite3.connect(ctx.db_path) as conn:
            conn.execute(
                "CREATE TABLE monarch_synced_transactions ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "monarch_transaction_id TEXT NOT NULL, "
                "posted_account TEXT, txn_date TEXT, recategorized_at TEXT)",
            )
        resp = client.get(f"{RULES}/coverage?field=category&profile=biz")
        assert resp.status_code == 200


def _seed_synced(ctx) -> None:
    from istota.money.db import get_db, init_db, track_monarch_transactions_batch

    init_db(ctx.db_path)
    with get_db(ctx.db_path) as conn:
        track_monarch_transactions_batch(conn, [
            {"id": "a", "amount": -29.99, "merchant": "ACME CLOUD INC",
             "txn_date": "2026-07-01", "src_category": "Software",
             "src_account": "Visa", "src_source": "monarch-api",
             "posted_account": "Expenses:Uncategorized:Software"},
            {"id": "b", "amount": -650.0, "merchant": "Acme Cloud Enterprise",
             "txn_date": "2026-07-03", "src_category": "Software",
             "src_account": "Checking", "src_source": "monarch-api",
             "posted_account": "Expenses:Software"},
            {"id": "c", "amount": -12.0, "merchant": "Corner Cafe",
             "txn_date": "2026-07-04", "src_category": "Restaurants",
             "src_account": "Visa", "src_source": "monarch-api",
             "posted_account": "Expenses:Food"},
            # Untraced, so never scanned.
            {"id": "d", "amount": -5.0, "merchant": "ACME CLOUD OLD",
             "txn_date": "2026-06-01", "posted_account": "Expenses:Old"},
        ])


def _synced_counts(ctx) -> tuple[int, int]:
    import sqlite3

    conn = sqlite3.connect(ctx.db_path)
    try:
        synced = conn.execute("SELECT COUNT(*) FROM monarch_synced_transactions").fetchone()[0]
        meta = conn.execute("SELECT COUNT(*) FROM schema_meta").fetchone()[0]
    finally:
        conn.close()
    return synced, meta


class TestTransactionRulePreview:
    def test_counts_the_matches_over_stored_rows_and_lists_examples(self, ctx, client):
        _seed_synced(ctx)
        resp = client.post(f"{RULES}/preview", json={
            "source": "",
            "conditions": [{"field": "description", "op": "contains", "value": "acme cloud"}],
            "actions": [{"type": "rename", "payee": "Acme Cloud"}],
        })
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "ok"
        assert body["scanned"] == 3
        assert body["matched"] == 2
        assert [e["payee"] for e in body["examples"]] == [
            "Acme Cloud Enterprise", "ACME CLOUD INC",
        ]
        assert body["examples"][0] == {
            "date": "2026-07-03", "payee": "Acme Cloud Enterprise", "amount": -650.0,
            "posted_account": "Expenses:Software",
        }

    def test_every_condition_must_match(self, ctx, client):
        _seed_synced(ctx)
        body = client.post(f"{RULES}/preview", json={
            "source": "",
            "conditions": [
                {"field": "description", "op": "contains", "value": "acme cloud"},
                {"field": "amount", "op": "gt", "value": "500"},
                {"field": "direction", "op": "is", "value": "debit"},
            ],
        }).json()
        assert body["matched"] == 1
        assert [e["payee"] for e in body["examples"]] == ["Acme Cloud Enterprise"]

    def test_a_rule_scoped_to_another_source_matches_nothing(self, ctx, client):
        _seed_synced(ctx)
        body = client.post(f"{RULES}/preview", json={
            "source": "monarch-csv",
            "conditions": [{"field": "category", "op": "iexact", "value": "software"}],
        }).json()
        assert (body["matched"], body["scanned"]) == (0, 3)

    def test_actions_are_not_needed_while_the_rule_is_being_written(self, ctx, client):
        """The editor previews as the keyword is typed, before any action."""
        _seed_synced(ctx)
        body = client.post(f"{RULES}/preview", json={
            "conditions": [{"field": "account", "op": "exact", "value": "Visa"}],
        }).json()
        assert body["matched"] == 2

    def test_examples_are_capped_at_ten(self, ctx, client):
        from istota.money.db import get_db, init_db, track_monarch_transactions_batch

        init_db(ctx.db_path)
        with get_db(ctx.db_path) as conn:
            track_monarch_transactions_batch(conn, [
                {"id": f"t{i}", "amount": -1.0, "merchant": "Shop",
                 "txn_date": f"2026-07-{i + 1:02d}", "src_category": "Misc"}
                for i in range(12)
            ])
        body = client.post(f"{RULES}/preview", json={
            "conditions": [{"field": "payee", "op": "exact", "value": "Shop"}],
        }).json()
        assert body["matched"] == 12
        assert len(body["examples"]) == 10
        assert body["examples"][0]["date"] == "2026-07-12"

    def test_a_fresh_deployment_scans_nothing(self, client):
        body = client.post(f"{RULES}/preview", json={
            "conditions": [{"field": "payee", "op": "exact", "value": "Shop"}],
        }).json()
        assert (body["status"], body["matched"], body["scanned"], body["examples"]) == (
            "ok", 0, 0, [],
        )

    def test_it_writes_nothing(self, ctx, client):
        _seed_synced(ctx)
        before = _synced_counts(ctx)
        client.post(f"{RULES}/preview", json={
            "conditions": [{"field": "payee", "op": "contains", "value": "acme"}],
        })
        assert _synced_counts(ctx) == before

    @pytest.mark.parametrize("conditions, field", [
        ([], "conditions"),
        ([{"field": "amount", "op": "between", "value": {"min": "9", "max": "1"}}],
         "conditions[0].value"),
        ([{"field": "payee", "op": "exact", "value": "x"},
          {"field": "nope", "op": "exact", "value": "x"}], "conditions[1].field"),
    ])
    def test_a_bad_condition_is_a_400_naming_its_path(self, client, conditions, field):
        resp = client.post(f"{RULES}/preview", json={"conditions": conditions})
        assert resp.status_code == 400
        assert resp.json()["field"] == field

    def test_an_unknown_key_or_a_bad_source_is_a_400(self, client):
        conditions = [{"field": "payee", "op": "exact", "value": "x"}]
        assert client.post(f"{RULES}/preview", json={
            "conditions": conditions, "ledger": "personal",
        }).status_code == 400
        resp = client.post(f"{RULES}/preview", json={"conditions": conditions, "source": 3})
        assert resp.status_code == 400
        assert resp.json()["field"] == "source"

    def test_the_error_never_echoes_a_value(self, client):
        resp = client.post(f"{RULES}/preview", json={
            "conditions": [{"field": "amount", "op": "eq", "value": "Zq7"}],
        })
        assert resp.status_code == 400
        assert "Zq7" not in resp.text

    def test_it_answers_what_the_skill_and_cli_answer(self, ctx, client):
        from istota.money.core.transactions import rule_preview

        _seed_synced(ctx)
        conditions = [{"field": "description", "op": "contains", "value": "acme cloud"}]
        body = client.post(f"{RULES}/preview", json={
            "source": "monarch-api", "conditions": conditions,
        }).json()
        assert body == {"status": "ok", **rule_preview(
            ctx.db_path, source="monarch-api", conditions=conditions, sample=True,
        )}
        assert body["sample"] is True

    def test_full_reads_every_row_and_the_query_pages(self, ctx, client):
        """ISSUE-1292: the editor's sample is labelled; full=true and paging reach the rest."""
        from istota.money.core.transactions import rule_preview

        _seed_synced(ctx)
        conditions = [{"field": "description", "op": "contains", "value": "acme cloud"}]
        body = client.post(f"{RULES}/preview?full=true&limit=1&offset=1", json={
            "source": "", "conditions": conditions,
        }).json()
        assert body == {"status": "ok", **rule_preview(
            ctx.db_path, source="", conditions=conditions, limit=1, offset=1,
        )}
        assert (body["sample"], body["limit"], body["offset"]) == (False, 1, 1)
        assert len(body["examples"]) == min(1, max(0, body["total"] - 1))
        resp = client.post(f"{RULES}/preview?limit=501", json={
            "source": "", "conditions": conditions,
        })
        assert resp.status_code == 422


class TestTransactionRuleVocabulary:
    def test_it_mirrors_the_engines_vocabularies(self, client):
        from istota.money.core import categories, rules

        body = client.get(f"{RULES}/vocabulary").json()
        assert body["status"] == "ok"
        assert body["fields"] == list(rules.FIELDS_V2)
        assert body["string_ops"] == list(rules.STRING_OPS)
        assert body["amount_ops"] == list(rules.AMOUNT_OPS)
        assert body["actions"] == list(rules.ACTION_TYPES)
        assert body["kinds"] == list(categories.KINDS)
        assert body["ops_by_field"]["type"] == ["exact", "iexact"]
        assert body["ops_by_field"]["direction"] == ["is"]
        assert body["directions"] == ["debit", "credit"]
        assert body["book_slots"] == ["posting", "contra"]


class TestTransactionRuleMutationsRequireCsrf:
    """Every mutation carries ``verify_origin``; the reads do not."""

    def _client(self, ctx) -> TestClient:
        from fastapi import HTTPException

        from istota.money.routes import verify_origin

        app = FastAPI()
        app.include_router(router, prefix="/istota/api/money")
        app.dependency_overrides[require_auth] = lambda: {"username": "alice"}
        app.dependency_overrides[get_user_config] = lambda: ctx

        def _reject():
            raise HTTPException(403, "bad origin")

        app.dependency_overrides[verify_origin] = _reject
        return TestClient(app, raise_server_exceptions=False)

    def test_create_blocked(self, ctx, client):
        blocked = self._client(ctx)
        assert blocked.post(RULES, json=SOFTWARE_RULE).status_code == 403
        assert config_store.list_transaction_rules(ctx.db_path, origin="user") == []

    def test_update_blocked(self, ctx, client):
        rule = _rule(client)
        assert self._client(ctx).put(
            f"{RULES}/{rule['id']}", json={**SOFTWARE_RULE, "priority": 1},
        ).status_code == 403
        assert config_store.get_transaction_rule(ctx.db_path, rule["id"]) == rule

    def test_delete_blocked(self, ctx, client):
        rule = _rule(client)
        assert self._client(ctx).delete(
            f"{RULES}/{rule['id']}",
        ).status_code == 403
        assert config_store.get_transaction_rule(ctx.db_path, rule["id"]) is not None

    def test_the_preview_is_a_mutation_shaped_read_and_is_guarded(self, ctx):
        """A POST from another origin must not become a rule oracle."""
        assert self._client(ctx).post(f"{RULES}/test", json={
            "ledger": "personal", "source": "monarch-api", "category": "Groceries",
        }).status_code == 403

    def test_the_rule_preview_is_guarded(self, ctx):
        assert self._client(ctx).post(f"{RULES}/preview", json={
            "conditions": [{"field": "payee", "op": "exact", "value": "x"}],
        }).status_code == 403

    def test_the_reads_are_not_blocked(self, ctx):
        blocked = self._client(ctx)
        assert blocked.get(f"{RULES}?source=").status_code == 200
        assert blocked.get(f"{RULES}/vocabulary").status_code == 200


@pytest.fixture
def detection_ledger(ctx, tmp_path):
    path = tmp_path / "business.beancount"
    path.write_text(
        "2000-01-01 open Assets:Bank:Checking USD\n"
        "2000-01-01 open Income:Consulting USD\n"
        "2000-01-01 open Income:Other USD\n"
    )
    ctx.ledgers = [{"name": "Business", "path": path}]
    return path


class TestPaymentDetectionSettings:
    def test_defaults_and_save_reload(self, ctx, client, detection_ledger):
        response = client.post(f"{API}/config/companies", json={"key": "acme"})
        assert response.status_code == 200
        company = response.json()["company"]
        assert company["payment_detection_enabled"] is False
        assert company["payment_detection_ledger"] == ""
        assert company["payment_detection_income_account"] == ""
        settings = {
            "payment_detection_enabled": True,
            "payment_detection_ledger": "business",
            "payment_detection_income_account": "Income:Consulting",
        }
        response = client.put(f"{API}/config/companies/acme", json=settings)
        assert response.status_code == 200, response.text
        settings["payment_detection_ledger"] = "Business"
        response = client.put(f"{API}/config/companies/acme", json={"name": "Acme"})
        assert response.status_code == 200
        for company in (
            response.json()["company"],
            client.get(f"{API}/config/companies").json()["companies"][0],
            client.get(f"{API}/business-settings").json()["entities"][0],
        ):
            assert {field: company[field] for field in settings} == settings
            assert company["bank_account"] == ""
        response = client.put(
            f"{API}/config/companies/acme",
            json={"payment_detection_income_account": "Income:Other"},
        )
        assert response.status_code == 200
        assert response.json()["company"]["payment_detection_ledger"] == "Business"

    @pytest.mark.parametrize("settings", [
        {"payment_detection_enabled": True},
        {"payment_detection_enabled": True, "payment_detection_ledger": "Business"},
        {"payment_detection_enabled": 1},
        {"payment_detection_enabled": "false"},
        {"payment_detection_enabled": None},
        {"payment_detection_ledger": "OtherUsersLedger", "payment_detection_income_account": "Income:Consulting"},
        {"payment_detection_ledger": "Business", "payment_detection_income_account": "Income:Missing"},
        {"payment_detection_ledger": "Business", "payment_detection_income_account": "income:Consulting"},
        {"payment_detection_ledger": "Business", "payment_detection_income_account": "Assets:Bank:Checking"},
        {"payment_detection_income_account": "Income:Consulting"},
    ])
    def test_invalid_selection_rejected(self, ctx, client, detection_ledger, settings):
        response = client.post(f"{API}/config/companies", json={"key": "acme", **settings})
        assert response.status_code == 400, response.text
        assert "acme" not in config_store.load_invoicing(ctx.db_path).companies

    def test_merged_enabled_pair_must_stay_valid(self, ctx, client, detection_ledger):
        response = client.post(f"{API}/config/companies", json={
            "key": "acme", "payment_detection_enabled": True,
            "payment_detection_ledger": "Business",
            "payment_detection_income_account": "Income:Consulting",
        })
        assert response.status_code == 200, response.text
        for field in ("payment_detection_ledger", "payment_detection_income_account"):
            response = client.put(f"{API}/config/companies/acme", json={field: ""})
            assert response.status_code == 400
        ctx.ledgers = []
        response = client.put(f"{API}/config/companies/acme", json={"name": "Acme"})
        assert response.status_code == 400
        response = client.put(f"{API}/config/companies/acme", json={
            "payment_detection_enabled": False,
            "payment_detection_ledger": "Business",
            "payment_detection_income_account": "Income:Consulting",
        })
        assert response.status_code == 200, response.text
        assert response.json()["company"]["payment_detection_ledger"] == "Business"
        assert client.put(f"{API}/config/companies/acme", json={"name": "Acme"}).status_code == 200
        assert client.put(f"{API}/config/companies/acme", json={"payment_detection_enabled": True}).status_code == 400

    def test_parse_errors_rejected(self, client, detection_ledger):
        with detection_ledger.open("a") as stream:
            stream.write("not valid beancount\n")
        response = client.post(f"{API}/config/companies", json={
            "key": "acme", "payment_detection_enabled": True,
            "payment_detection_ledger": "Business",
            "payment_detection_income_account": "Income:Consulting",
        })
        assert response.status_code == 400
        assert "ledger" in response.json()["error"].lower()


@pytest.mark.parametrize("dry_run", [0, 1])
@pytest.mark.parametrize("value", ["/srv/elsewhere", "../elsewhere"])
def test_import_rejects_an_invoice_output_outside_the_money_folder(client, ctx, dry_run, value):
    """ISSUE-775: the import applies the settings page's rule for the folder."""
    before = config_store.load_invoicing(ctx.db_path).invoice_output
    response = client.post(
        f"/istota/api/money/config/import?section=invoicing&dry_run={dry_run}",
        json={"text": f'invoice_output = "{value}"\n'},
    )
    assert response.status_code == 400
    assert "invoice_output" in response.json()["error"]
    assert config_store.load_invoicing(ctx.db_path).invoice_output == before


@pytest.mark.parametrize("dry_run", [0, 1])
def test_import_rejects_invalid_detection_pair(client, ctx, dry_run):
    response = client.post(
        f"/istota/api/money/config/import?section=invoicing&dry_run={dry_run}",
        json={"text": '[companies.acme]\npayment_detection_enabled = true\n'
                      'payment_detection_ledger = "other-users-ledger"\n'
                      'payment_detection_income_account = "Income:Consulting"\n'},
    )
    assert response.status_code == 400
    assert config_store.load_invoicing(ctx.db_path).companies == {}


# =============================================================================
# Categories and tags
# =============================================================================

CATEGORIES = f"{API}/config/categories"
TAGS = f"{API}/config/tags"
SOFTWARE = {
    "name": "Software", "group_name": "Business", "kind": "expense",
    "account": "Expenses:Business:Software",
}


@pytest.fixture
def bare_seed(ctx):
    """The shipped categories, rules and tag taken out: these tests count rows."""
    import sqlite3

    with sqlite3.connect(ctx.db_path) as conn:
        conn.execute("DELETE FROM transaction_rules_v2 WHERE origin = 'seed'")
        conn.execute("DELETE FROM money_categories")
        conn.execute("DELETE FROM money_tags")
        conn.commit()


def _reference_category_and_tag(ctx, category_id: int, tag: str) -> int:
    """A v2 rule naming both, written straight into the table the v2 store owns."""
    import json
    import sqlite3

    with sqlite3.connect(ctx.db_path) as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS transaction_rules_v2 ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL DEFAULT '', "
            "source TEXT NOT NULL DEFAULT '', priority INTEGER NOT NULL DEFAULT 100, "
            "enabled INTEGER NOT NULL DEFAULT 1, origin TEXT NOT NULL DEFAULT 'user', "
            "note TEXT NOT NULL DEFAULT '', conditions_json TEXT NOT NULL, "
            "conditions_key TEXT NOT NULL, actions_json TEXT NOT NULL, "
            "created_at TEXT NOT NULL, updated_at TEXT NOT NULL)",
        )
        cur = conn.execute(
            "INSERT INTO transaction_rules_v2(conditions_json, conditions_key, "
            "actions_json, created_at, updated_at) VALUES ('[]', 'k', ?, '', '')",
            (json.dumps([
                {"type": "category", "category_id": category_id},
                {"type": "tags", "add": [tag]},
            ]),),
        )
        return cur.lastrowid


@pytest.mark.usefixtures("bare_seed")
class TestCategoryRoutes:
    def test_create_list_update_delete(self, client):
        resp = client.post(CATEGORIES, json=SOFTWARE)
        assert resp.status_code == 200, resp.text
        category = resp.json()["category"]
        assert category["label"] == "Business › Software"

        listed = client.get(CATEGORIES).json()
        assert listed["status"] == "ok"
        assert [c["id"] for c in listed["categories"]] == [category["id"]]

        resp = client.put(f"{CATEGORIES}/{category['id']}", json={
            "account": "Expenses:Software",
            "ledger_accounts": {"Business": "Expenses:Biz:Software"},
        })
        assert resp.status_code == 200, resp.text
        assert resp.json()["category"]["account"] == "Expenses:Software"
        assert resp.json()["category"]["ledger_accounts"] == {
            "business": "Expenses:Biz:Software",
        }

        resp = client.delete(f"{CATEGORIES}/{category['id']}")
        assert resp.json() == {"status": "ok", "removed": True}
        assert client.delete(f"{CATEGORIES}/{category['id']}").json()["removed"] is False

    def test_archived_are_listed_unless_asked_not_to(self, client):
        category = client.post(CATEGORIES, json=SOFTWARE).json()["category"]
        client.put(f"{CATEGORIES}/{category['id']}", json={"archived": True})
        assert len(client.get(CATEGORIES).json()["categories"]) == 1
        assert client.get(f"{CATEGORIES}?include_archived=false").json()["categories"] == []

    @pytest.mark.parametrize("body,field", [
        ({**SOFTWARE, "kind": "asset"}, "kind"),
        ({**SOFTWARE, "account": "not an account"}, "account"),
        ({**SOFTWARE, "ledger_accounts": {"biz": "nope"}}, "ledger_accounts.biz"),
        ({**SOFTWARE, "name": ""}, "name"),
    ])
    def test_a_bad_field_is_a_400_naming_it(self, ctx, client, body, field):
        resp = client.post(CATEGORIES, json=body)
        assert resp.status_code == 400
        assert resp.json()["status"] == "error"
        assert resp.json()["field"] == field
        assert "not an account" not in resp.json()["error"]
        assert config_store.list_categories(ctx.db_path) == []

    def test_a_duplicate_is_a_400_on_the_name_naming_the_id(self, client):
        first = client.post(CATEGORIES, json=SOFTWARE).json()["category"]
        resp = client.post(CATEGORIES, json={**SOFTWARE, "name": "software"})
        assert resp.status_code == 400
        assert resp.json()["field"] == "name"
        assert f"id {first['id']}" in resp.json()["error"]

    def test_a_malformed_body_and_an_unknown_id(self, client):
        assert client.post(CATEGORIES, content=b"[1]").status_code == 400
        assert client.put(f"{CATEGORIES}/999", json={"note": "x"}).status_code == 404

    def test_a_referenced_category_delete_is_a_409_naming_the_rules(self, ctx, client):
        category = client.post(CATEGORIES, json=SOFTWARE).json()["category"]
        rule_id = _reference_category_and_tag(ctx, category["id"], "business")
        resp = client.delete(f"{CATEGORIES}/{category['id']}")
        assert resp.status_code == 409
        assert resp.json() == {
            "status": "error", "error": "used by 1 rule", "rule_ids": [rule_id],
        }
        assert config_store.get_category(ctx.db_path, category["id"]) is not None


@pytest.fixture
def chart_ledger(ctx, tmp_path):
    path = tmp_path / "household.beancount"
    path.write_text(
        "2000-01-01 open Assets:Bank:Checking USD\n"
        "2000-01-01 open Expenses:Food:Groceries USD\n"
        "2000-01-01 open Expenses:Shopping USD\n"
        "2000-01-01 open Income:Salary USD\n"
    )
    ctx.ledgers = [{"name": "Household", "path": path}]
    return path


@pytest.mark.usefixtures("bare_seed")
class TestCategoryImportFromAccounts:
    URL = f"{CATEGORIES}/import-accounts"

    def test_each_account_becomes_a_derived_category(self, ctx, client, chart_ledger):
        resp = client.post(self.URL, json={
            "ledger": "household",
            "accounts": ["Expenses:Food:Groceries", "Expenses:Shopping", "Income:Salary"],
        })
        assert resp.status_code == 200, resp.text
        created = resp.json()["created"]
        assert [(c["group_name"], c["name"], c["kind"], c["account"]) for c in created] == [
            ("Food", "Groceries", "expense", "Expenses:Food:Groceries"),
            ("", "Shopping", "expense", "Expenses:Shopping"),
            ("", "Salary", "income", "Income:Salary"),
        ]
        assert resp.json()["skipped"] == []

    def test_an_account_a_category_already_uses_is_skipped(self, ctx, client, chart_ledger):
        existing = client.post(CATEGORIES, json={
            "name": "Shops", "kind": "expense", "account": "Expenses:Shopping",
        }).json()["category"]
        resp = client.post(self.URL, json={
            "ledger": "Household", "accounts": ["Expenses:Shopping"],
        })
        assert resp.status_code == 200
        assert resp.json()["created"] == []
        assert resp.json()["skipped"] == [{
            "account": "Expenses:Shopping", "reason": "used", "category_id": existing["id"],
        }]

    def test_an_account_the_ledger_has_not_opened_is_refused(self, ctx, client, chart_ledger):
        resp = client.post(self.URL, json={
            "ledger": "household", "accounts": ["Expenses:Shopping", "Expenses:Nowhere"],
        })
        assert resp.status_code == 400
        assert resp.json()["field"] == "accounts[1]"
        assert config_store.list_categories(ctx.db_path) == []

    def test_an_unknown_ledger_is_a_404(self, client, chart_ledger):
        resp = client.post(self.URL, json={"ledger": "elsewhere", "accounts": []})
        assert resp.status_code == 404

    def test_the_ledger_must_be_named(self, client, chart_ledger):
        resp = client.post(self.URL, json={"accounts": ["Expenses:Shopping"]})
        assert resp.status_code == 400
        assert resp.json()["field"] == "ledger"


@pytest.mark.usefixtures("bare_seed")
class TestTagRoutes:
    def test_create_list_update_delete(self, client):
        resp = client.post(TAGS, json={"name": "Business", "color": "info"})
        assert resp.status_code == 200, resp.text
        tag = resp.json()["tag"]
        assert tag["name"] == "business"
        assert [t["id"] for t in client.get(TAGS).json()["tags"]] == [tag["id"]]
        resp = client.put(f"{TAGS}/{tag['id']}", json={"description": "consulting"})
        assert resp.json()["tag"]["description"] == "consulting"
        assert client.delete(f"{TAGS}/{tag['id']}").json() == {
            "status": "ok", "removed": True,
        }

    def test_a_key_the_store_does_not_take_is_a_400_not_a_500(self, client):
        """The store is called as f(db_path, **body)."""
        assert client.post(TAGS, json={"name": "a", "db_path": "x"}).status_code == 400
        tag = client.post(TAGS, json={"name": "b"}).json()["tag"]
        assert client.put(f"{TAGS}/{tag['id']}", json={"tag_id": 3}).status_code == 400
        assert client.post(CATEGORIES, json={**SOFTWARE, "db_path": "x"}).status_code == 400
        category = client.post(CATEGORIES, json=SOFTWARE).json()["category"]
        resp = client.put(f"{CATEGORIES}/{category['id']}", json={"category_id": 3})
        assert resp.status_code == 400

    def test_a_bad_name_is_a_400_naming_the_field(self, client):
        resp = client.post(TAGS, json={"name": "two words"})
        assert resp.status_code == 400
        assert resp.json()["field"] == "name"

    def test_an_unknown_id_is_a_404(self, client):
        assert client.put(f"{TAGS}/77", json={"color": "info"}).status_code == 404

    def test_a_referenced_tag_delete_is_a_409(self, ctx, client):
        category = client.post(CATEGORIES, json=SOFTWARE).json()["category"]
        tag = client.post(TAGS, json={"name": "business"}).json()["tag"]
        rule_id = _reference_category_and_tag(ctx, category["id"], "business")
        resp = client.delete(f"{TAGS}/{tag['id']}")
        assert resp.status_code == 409
        assert resp.json()["rule_ids"] == [rule_id]

    def test_a_referenced_tag_renames_with_its_rule(self, ctx, client):
        category = client.post(CATEGORIES, json=SOFTWARE).json()["category"]
        tag = client.post(TAGS, json={"name": "business"}).json()["tag"]
        _reference_category_and_tag(ctx, category["id"], "business")
        resp = client.put(f"{TAGS}/{tag['id']}", json={"name": "biz"})
        assert resp.status_code == 200, resp.text
        assert resp.json()["tag"]["rule_count"] == 1
        assert resp.json()["booking"] is None


@pytest.mark.usefixtures("bare_seed")
class TestCategoryAndTagMutationsRequireCsrf:
    def _blocked(self, ctx) -> TestClient:
        from fastapi import HTTPException

        from istota.money.routes import verify_origin

        app = FastAPI()
        app.include_router(router, prefix="/istota/api/money")
        app.dependency_overrides[require_auth] = lambda: {"username": "alice"}
        app.dependency_overrides[get_user_config] = lambda: ctx

        def _reject():
            raise HTTPException(403, "bad origin")

        app.dependency_overrides[verify_origin] = _reject
        return TestClient(app, raise_server_exceptions=False)

    def test_every_mutation_is_guarded_and_the_reads_are_not(self, ctx, client, chart_ledger):
        category = client.post(CATEGORIES, json=SOFTWARE).json()["category"]
        tag = client.post(TAGS, json={"name": "business"}).json()["tag"]
        blocked = self._blocked(ctx)
        assert blocked.post(CATEGORIES, json={**SOFTWARE, "name": "X"}).status_code == 403
        assert blocked.put(
            f"{CATEGORIES}/{category['id']}", json={"note": "x"},
        ).status_code == 403
        assert blocked.delete(f"{CATEGORIES}/{category['id']}").status_code == 403
        assert blocked.post(f"{CATEGORIES}/import-accounts", json={
            "ledger": "household", "accounts": ["Expenses:Shopping"],
        }).status_code == 403
        assert blocked.post(TAGS, json={"name": "travel"}).status_code == 403
        assert blocked.put(f"{TAGS}/{tag['id']}", json={"color": "info"}).status_code == 403
        assert blocked.delete(f"{TAGS}/{tag['id']}").status_code == 403
        assert [c["note"] for c in config_store.list_categories(ctx.db_path)] == [""]
        assert [t["name"] for t in config_store.list_tags(ctx.db_path)] == ["business"]
        assert blocked.get(CATEGORIES).status_code == 200
        assert blocked.get(TAGS).status_code == 200


# =============================================================================
# Ledger routes and import accounts
# =============================================================================


LEDGER_ROUTES = f"{API}/config/ledger-routes"
IMPORT_ACCOUNTS = f"{API}/config/import-accounts"
STUDIO_ROUTE = {
    "ledger": "Studio", "takes": "tagged", "tag": "business",
    "default_contra": "Equity:Owner-Contributions",
}
EVERYDAY = {
    "source": "fidelity-fullview-csv",
    "source_account": "Everyday Card (Example Bank)",
    "label": "Everyday card",
    "starts_on": "2026-12-01",
    "monarch_account": "Everyday Card",
    "ledgers": {"Household": "Liabilities:Example:Everyday"},
}


@pytest.fixture
def two_ledgers(ctx, tmp_path):
    ctx.ledgers = [
        {"name": "Household", "path": tmp_path / "household.beancount"},
        {"name": "Studio", "path": tmp_path / "studio.beancount"},
    ]
    return ctx.ledgers


@pytest.mark.usefixtures("two_ledgers")
class TestLedgerRouteRoutes:
    def test_no_routes_shows_the_first_ledger_taking_everything(self, client):
        body = client.get(LEDGER_ROUTES).json()
        assert body["status"] == "ok"
        assert body["routes"] == []
        assert body["default_route"] == {
            "ledger": "household", "takes": "all", "tag": "",
            "default_contra": "", "hold_model_routing": True, "books_from": None,
        }

    def test_a_ledger_taking_nothing_leaves_the_first_ledger_taking_everything(self, client):
        body = client.put(LEDGER_ROUTES, json={"routes": [
            {"ledger": "Household", "takes": "none"},
        ]}).json()
        assert body["routes"] == []
        assert body["default_route"]["ledger"] == "household"

    def test_put_replaces_the_list_and_answers_as_the_get_does(self, ctx, client):
        resp = client.put(LEDGER_ROUTES, json={"routes": [
            {"ledger": "Household", "takes": "all"}, STUDIO_ROUTE,
        ]})
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body == client.get(LEDGER_ROUTES).json()
        assert body["default_route"] is None
        assert [(r["ledger"], r["missing"], r["tag_archived"]) for r in body["routes"]] == [
            ("household", False, False), ("studio", False, False),
        ]
        assert [r["ledger"] for r in config_store.list_ledger_routes(ctx.db_path)] == [
            "household", "studio",
        ]

    def test_a_route_for_a_ledger_that_went_away_is_listed_as_missing(self, ctx, client):
        config_store.replace_ledger_routes(ctx.db_path, [
            {"ledger": "household", "takes": "all"},
            {**STUDIO_ROUTE, "ledger": "oldbiz"},
        ])
        routes = client.get(LEDGER_ROUTES).json()["routes"]
        assert [(r["ledger"], r["missing"]) for r in routes] == [
            ("household", False), ("oldbiz", True),
        ]

    def test_an_archived_routing_tag_is_marked(self, ctx, client):
        client.put(LEDGER_ROUTES, json={"routes": [STUDIO_ROUTE]})
        business = next(
            t for t in config_store.list_tags(ctx.db_path) if t["name"] == "business"
        )
        config_store.update_tag(ctx.db_path, business["id"], archived=True)
        assert client.get(LEDGER_ROUTES).json()["routes"][0]["tag_archived"] is True

    @pytest.mark.parametrize("body, field", [
        ({"routes": [{**STUDIO_ROUTE, "default_contra": ""}]}, "routes[0].default_contra"),
        ({"routes": [{**STUDIO_ROUTE, "ledger": "nosuch"}]}, "routes[0].ledger"),
        ({"routes": "household"}, "routes"),
        ({}, "routes"),
    ])
    def test_a_bad_list_is_a_400_naming_the_field(self, ctx, client, body, field):
        resp = client.put(LEDGER_ROUTES, json=body)
        assert resp.status_code == 400
        assert resp.json()["field"] == field
        assert config_store.list_ledger_routes(ctx.db_path) == []

    def test_unknown_keys_and_a_broken_body_are_refused(self, client):
        assert client.put(LEDGER_ROUTES, json={"routes": [], "x": 1}).status_code == 400
        assert client.put(
            LEDGER_ROUTES, content=b"not json", headers={"content-type": "application/json"},
        ).status_code == 400

    def test_a_tag_a_route_names_cannot_be_deleted(self, ctx, client):
        client.put(LEDGER_ROUTES, json={"routes": [STUDIO_ROUTE]})
        business = next(
            t for t in config_store.list_tags(ctx.db_path) if t["name"] == "business"
        )
        resp = client.delete(f"{TAGS}/{business['id']}")
        assert resp.status_code == 409
        assert resp.json()["ledgers"] == ["studio"]


@pytest.mark.usefixtures("two_ledgers")
class TestImportAccountRoutes:
    @pytest.fixture(autouse=True)
    def _store(self, ctx):
        # A save rebooks stored rows waiting on the account, so the store's
        # tables must exist, as `ensure_initialised` makes them in production.
        from istota.money.db import init_db

        init_db(ctx.db_path)

    def test_create_list_update_delete(self, ctx, client):
        resp = client.post(IMPORT_ACCOUNTS, json=EVERYDAY)
        assert resp.status_code == 200, resp.text
        account = resp.json()["import_account"]
        assert account["ledgers"] == {"household": "Liabilities:Example:Everyday"}
        assert account["missing_ledgers"] == []
        assert resp.json()["rebook"] == {"status": "ok", "booked": 0, "skipped": {}, "booking": None}

        listed = client.get(IMPORT_ACCOUNTS).json()["import_accounts"]
        assert listed == [account]
        assert client.get(
            f"{IMPORT_ACCOUNTS}?source=monarch-csv",
        ).json()["import_accounts"] == []

        resp = client.put(f"{IMPORT_ACCOUNTS}/{account['id']}", json={"enabled": False})
        assert resp.status_code == 200, resp.text
        assert resp.json()["import_account"]["enabled"] is False
        assert config_store.monarch_cutovers(ctx.db_path) == {}

        resp = client.delete(f"{IMPORT_ACCOUNTS}/{account['id']}")
        assert resp.json() == {"status": "ok", "removed": True}
        assert client.delete(
            f"{IMPORT_ACCOUNTS}/{account['id']}",
        ).json()["removed"] is False

    def test_replaces_tags_and_the_overlap_notice(self, ctx, client):
        monarch = client.post(IMPORT_ACCOUNTS, json={
            "source": "monarch-api", "source_account": "160000000000000101",
            "label": "Everyday Card", "ledgers": {"Household": "Liabilities:Example:Everyday"},
        }).json()["import_account"]
        fidelity = {**EVERYDAY, "monarch_account": "", "starts_on": None, "tags": ["business"]}
        resp = client.post(IMPORT_ACCOUNTS, json=fidelity)
        assert resp.status_code == 200, resp.text
        created = resp.json()["import_account"]
        assert created["tags"] == ["business"]
        listed = client.get(IMPORT_ACCOUNTS).json()
        (notice,) = listed["overlaps"]
        assert [side["id"] for side in notice["import_accounts"]] == [monarch["id"], created["id"]]
        # The notice covers every source even when the list is filtered.
        filtered = client.get(f"{IMPORT_ACCOUNTS}?source=monarch-api").json()
        assert [a["id"] for a in filtered["import_accounts"]] == [monarch["id"]]
        assert filtered["overlaps"] == listed["overlaps"]

        resp = client.put(f"{IMPORT_ACCOUNTS}/{created['id']}", json={
            "starts_on": "2026-06-01", "replaces": monarch["id"],
        })
        assert resp.status_code == 200, resp.text
        assert config_store.get_import_account(ctx.db_path, monarch["id"])["ends_on"] == "2026-06-01"
        assert client.get(IMPORT_ACCOUNTS).json()["overlaps"] == []

        resp = client.put(f"{IMPORT_ACCOUNTS}/{created['id']}", json={"replaces": 999})
        assert resp.status_code == 400
        assert resp.json()["field"] == "replaces"

    def test_a_standard_csv_account_carries_its_currency(self, ctx, client):
        resp = client.post(IMPORT_ACCOUNTS, json={
            "source": "standard-csv", "source_account": "PKO 0042",
            "ledgers": {"Household": "Assets:PKO"}, "currency": "pln",
        })
        assert resp.status_code == 200, resp.text
        account = resp.json()["import_account"]
        assert account["currency"] == "PLN"
        assert client.get(IMPORT_ACCOUNTS).json()["import_accounts"][0]["currency"] == "PLN"

        resp = client.put(f"{IMPORT_ACCOUNTS}/{account['id']}", json={"label": "PKO"})
        assert resp.json()["import_account"]["currency"] == "PLN"
        resp = client.put(f"{IMPORT_ACCOUNTS}/{account['id']}", json={"currency": "EUR"})
        assert resp.json()["import_account"]["currency"] == "EUR"
        resp = client.put(f"{IMPORT_ACCOUNTS}/{account['id']}", json={"currency": ""})
        assert config_store.get_import_account(ctx.db_path, account["id"])["currency"] == ""
        # Every other source is USD.
        assert client.post(IMPORT_ACCOUNTS, json=EVERYDAY).json()["import_account"]["currency"] == ""

    @pytest.mark.parametrize("body", [
        {**EVERYDAY, "currency": "EUR"},
        {"source": "standard-csv", "source_account": "PKO 0042", "currency": "ZL"},
        {"source": "standard-csv", "source_account": "PKO 0042", "currency": 985},
    ])
    def test_a_currency_off_a_standard_csv_or_not_a_code_is_a_400(self, ctx, client, body):
        resp = client.post(IMPORT_ACCOUNTS, json=body)
        assert resp.status_code == 400
        assert resp.json()["field"] == "currency"
        assert config_store.list_import_accounts(ctx.db_path) == []

    def test_a_ledger_that_went_away_is_listed(self, ctx, client):
        config_store.create_import_account(
            ctx.db_path, **{**EVERYDAY, "ledgers": {"oldbiz": "Equity:Owner"}},
        )
        (account,) = client.get(IMPORT_ACCOUNTS).json()["import_accounts"]
        assert account["missing_ledgers"] == ["oldbiz"]

    @pytest.mark.parametrize("body, field", [
        ({**EVERYDAY, "starts_on": "Dec-01-2026"}, "starts_on"),
        ({**EVERYDAY, "ledgers": {"Elsewhere": "Assets:Bank"}}, "ledgers.elsewhere"),
        ({**EVERYDAY, "ledgers": {"Household": "nope"}}, "ledgers.household"),
        ({**EVERYDAY, "source": "fidelity-positions-csv"}, "source"),
    ])
    def test_a_bad_field_is_a_400_naming_it(self, ctx, client, body, field):
        resp = client.post(IMPORT_ACCOUNTS, json=body)
        assert resp.status_code == 400
        assert resp.json()["field"] == field
        assert config_store.list_import_accounts(ctx.db_path) == []

    def test_a_duplicate_is_a_400_on_the_source_account(self, client):
        client.post(IMPORT_ACCOUNTS, json=EVERYDAY)
        resp = client.post(IMPORT_ACCOUNTS, json={**EVERYDAY, "monarch_account": ""})
        assert resp.status_code == 400
        assert resp.json()["field"] == "source_account"

    def test_unknown_keys_a_broken_body_and_a_missing_id(self, client):
        assert client.post(IMPORT_ACCOUNTS, json={**EVERYDAY, "db_path": "x"}).status_code == 400
        assert client.post(
            IMPORT_ACCOUNTS, content=b"[1]", headers={"content-type": "application/json"},
        ).status_code == 400
        assert client.put(f"{IMPORT_ACCOUNTS}/99", json={"label": "x"}).status_code == 404


class TestLedgerRouteAndImportAccountMutationsRequireCsrf:
    @pytest.fixture(autouse=True)
    def _store(self, ctx):
        # A save rebooks stored rows waiting on the account, so the store's
        # tables must exist, as `ensure_initialised` makes them in production.
        from istota.money.db import init_db

        init_db(ctx.db_path)

    def _blocked(self, ctx) -> TestClient:
        from fastapi import HTTPException

        from istota.money.routes import verify_origin

        app = FastAPI()
        app.include_router(router, prefix="/istota/api/money")
        app.dependency_overrides[require_auth] = lambda: {"username": "alice"}
        app.dependency_overrides[get_user_config] = lambda: ctx

        def _reject():
            raise HTTPException(403, "bad origin")

        app.dependency_overrides[verify_origin] = _reject
        return TestClient(app, raise_server_exceptions=False)

    def test_every_mutation_is_guarded_and_the_reads_are_not(self, ctx, client, two_ledgers):
        account = client.post(IMPORT_ACCOUNTS, json=EVERYDAY).json()["import_account"]
        blocked = self._blocked(ctx)
        assert blocked.put(LEDGER_ROUTES, json={"routes": [STUDIO_ROUTE]}).status_code == 403
        assert blocked.post(
            IMPORT_ACCOUNTS, json={**EVERYDAY, "source_account": "Other (Bank)",
                                   "monarch_account": ""},
        ).status_code == 403
        assert blocked.put(
            f"{IMPORT_ACCOUNTS}/{account['id']}", json={"label": "x"},
        ).status_code == 403
        assert blocked.delete(f"{IMPORT_ACCOUNTS}/{account['id']}").status_code == 403
        assert config_store.list_ledger_routes(ctx.db_path) == []
        assert [a["label"] for a in config_store.list_import_accounts(ctx.db_path)] == [
            "Everyday card",
        ]
        assert blocked.get(LEDGER_ROUTES).status_code == 200
        assert blocked.get(IMPORT_ACCOUNTS).status_code == 200


# =============================================================================
# Ledgers (Stage 3b)
# =============================================================================


LEDGERS = f"{API}/config/ledgers"
LEDGER_FILE = 'option "title" "T"\noption "operating_currency" "USD"\n'


@pytest.fixture
def real_ledgers(ctx):
    """Household and studio as real files in the context's ledgers folder."""
    folder = ctx.data_dir / "ledgers"
    folder.mkdir(parents=True, exist_ok=True)
    ctx.ledgers = []
    for name in ("household", "studio"):
        path = folder / f"{name}.beancount"
        path.write_text(LEDGER_FILE)
        ctx.ledgers.append({"name": name, "path": path})
    return ctx.ledgers


def _rows(client):
    resp = client.get(LEDGERS)
    assert resp.status_code == 200, resp.text
    return resp.json()["ledgers"]


@pytest.mark.usefixtures("real_ledgers")
class TestLedgersList:
    def test_one_row_per_ledger_with_the_default_and_what_it_takes(self, client):
        rows = _rows(client)
        assert [(r["name"], r["file"], r["default"], r["takes"], r["archived_at"])
                for r in rows] == [
            ("household", "household.beancount", True, "all", None),
            ("studio", "studio.beancount", False, "none", None),
        ]
        assert rows[0]["counts"] == {
            "monarch_profiles": 0, "import_accounts": 0, "category_overrides": 0,
            "bookings": {"booked": 0, "held": 0, "removed": 0, "diverged": 0,
                         "legacy": 0, "excluded": 0},
        }

    def test_routes_order_and_archive_show(self, ctx, client):
        known = ["household", "studio"]
        config_store.replace_ledger_routes(
            ctx.db_path, [{"ledger": "household", "takes": "all"}, STUDIO_ROUTE],
            known_ledgers=known,
        )
        config_store.set_ledger_order(ctx.db_path, ["studio", "household"], known_ledgers=known)
        rows = _rows(client)
        assert [(r["name"], r["default"], r["takes"], r["tag"]) for r in rows] == [
            ("studio", True, "tagged", "business"), ("household", False, "all", ""),
        ]
        assert rows[0]["default_contra"] == "Equity:Owner-Contributions"
        assert rows[0]["hold_model_routing"] is True
        config_store.archive_ledger(ctx.db_path, "studio", known_ledgers=known)
        rows = _rows(client)
        assert [(r["name"], r["default"], bool(r["archived_at"])) for r in rows] == [
            ("household", True, False), ("studio", False, True),
        ]


@pytest.mark.usefixtures("real_ledgers")
class TestLedgersCreate:
    def test_create_writes_the_file_and_places_it_last(self, ctx, client):
        resp = client.post(LEDGERS, json={
            "name": "Aside", "title": "Aside", "currency": "EUR", "starter": False,
        })
        assert resp.status_code == 200, resp.text
        assert resp.json()["ledger"] == {"name": "aside", "file": "aside.beancount"}
        path = ctx.data_dir / "ledgers" / "aside.beancount"
        assert 'option "operating_currency" "EUR"' in path.read_text()
        ctx.ledgers.insert(0, {"name": "aside", "path": path})
        assert [r["name"] for r in _rows(client)] == ["household", "studio", "aside"]

    def test_the_starter_chart(self, ctx, client):
        resp = client.post(LEDGERS, json={"name": "aside", "starter": True})
        assert resp.status_code == 200, resp.text
        assert "Equity:Opening-Balances" in (
            ctx.data_dir / "ledgers" / "aside.beancount"
        ).read_text()

    @pytest.mark.parametrize("body, field", [
        ({"name": "bad name"}, "name"),
        ({"name": "Studio"}, "name"),
        ({}, "name"),
        ({"name": "aside", "currency": "us dollars"}, "currency"),
        ({"name": "aside", "starter": "yes"}, "starter"),
    ])
    def test_a_bad_field_is_a_400_naming_it(self, ctx, client, body, field):
        resp = client.post(LEDGERS, json=body)
        assert resp.status_code == 400
        assert resp.json()["field"] == field
        assert not (ctx.data_dir / "ledgers" / "aside.beancount").exists()

    def test_something_at_the_name_is_a_409(self, ctx, client):
        (ctx.data_dir / "ledgers" / "aside.beancount").mkdir()
        assert client.post(LEDGERS, json={"name": "aside"}).status_code == 409

    def test_unknown_keys_and_a_broken_body_are_refused(self, client):
        assert client.post(LEDGERS, json={"name": "aside", "path": "/x"}).status_code == 400
        assert client.post(
            LEDGERS, content=b"[]", headers={"content-type": "application/json"},
        ).status_code == 400


@pytest.mark.usefixtures("real_ledgers")
class TestLedgersOrder:
    def test_put_order_and_the_list_follows(self, client):
        resp = client.put(f"{LEDGERS}/order", json={"ledgers": ["studio", "household"]})
        assert resp.status_code == 200, resp.text
        assert [r["name"] for r in resp.json()["ledgers"]] == ["studio", "household"]
        assert [r["name"] for r in _rows(client)] == ["studio", "household"]

    @pytest.mark.parametrize("body, field", [
        ({"ledgers": ["studio"]}, "ledgers"),
        ({"ledgers": ["studio", "household", "studio"]}, "ledgers[2]"),
        ({"ledgers": ["studio", "household", "nosuch"]}, "ledgers[2]"),
        ({}, "ledgers"),
    ])
    def test_a_list_that_misses_or_repeats_a_ledger_is_refused(self, ctx, client, body, field):
        resp = client.put(f"{LEDGERS}/order", json=body)
        assert resp.status_code == 400
        assert resp.json()["field"] == field
        assert config_store.list_ledger_settings(ctx.db_path) == []


@pytest.mark.usefixtures("real_ledgers")
class TestLedgersArchive:
    def test_archive_hides_it_from_the_header_but_it_still_resolves_by_name(
        self, ctx, client,
    ):
        resp = client.post(f"{LEDGERS}/studio/archive")
        assert resp.status_code == 200, resp.text
        assert resp.json()["ledger"]["archived_at"]
        assert client.get(f"{API}/ledgers").json() == {"ledgers": ["household"]}
        assert client.get(f"{API}/check", params={"ledger": "studio"}).status_code == 200

        resp = client.post(f"{LEDGERS}/studio/unarchive")
        assert resp.status_code == 200, resp.text
        assert resp.json()["ledger"]["archived_at"] is None
        assert client.get(f"{API}/ledgers").json() == {"ledgers": ["household", "studio"]}

    def test_an_archived_default_hands_the_default_on(self, client):
        client.post(f"{LEDGERS}/household/archive")
        assert client.get(f"{API}/ledgers").json() == {"ledgers": ["studio"]}
        assert [(r["name"], r["default"]) for r in _rows(client)] == [
            ("studio", True), ("household", False),
        ]

    def test_refused_with_its_references(self, ctx, client):
        import sqlite3

        with sqlite3.connect(ctx.db_path) as conn:
            conn.execute("INSERT INTO monarch_profiles(name, ledger) VALUES ('biz', 'studio')")
        resp = client.post(f"{LEDGERS}/studio/archive")
        assert resp.status_code == 409
        assert resp.json()["references"] == [{"kind": "monarch_profile", "name": "biz"}]
        assert config_store.archived_ledgers(ctx.db_path) == set()

    def test_the_last_ledger_cannot_be_archived(self, client):
        assert client.post(f"{LEDGERS}/studio/archive").status_code == 200
        resp = client.post(f"{LEDGERS}/household/archive")
        assert resp.status_code == 409
        assert resp.json()["references"] == [{"kind": "only_ledger"}]

    def test_an_unknown_ledger_is_a_404(self, client):
        assert client.post(f"{LEDGERS}/nosuch/archive").status_code == 404
        assert client.post(f"{LEDGERS}/nosuch/unarchive").status_code == 404


def test_every_ledger_mutation_requires_the_origin_check(ctx, real_ledgers):
    blocked = TestLedgerRouteAndImportAccountMutationsRequireCsrf._blocked(None, ctx)
    assert blocked.post(LEDGERS, json={"name": "aside"}).status_code == 403
    assert blocked.put(
        f"{LEDGERS}/order", json={"ledgers": ["studio", "household"]},
    ).status_code == 403
    assert blocked.post(f"{LEDGERS}/studio/archive").status_code == 403
    assert blocked.post(f"{LEDGERS}/studio/unarchive").status_code == 403
    assert not (ctx.data_dir / "ledgers" / "aside.beancount").exists()
    assert config_store.list_ledger_settings(ctx.db_path) == []
    assert blocked.get(LEDGERS).status_code == 200


CONVERT = "/istota/api/money/config/categories/convert-monarch"
CATEGORY_MAP = "/istota/api/money/config/monarch/category-map?profile=studio"


class TestCategoryConversionRoutes:
    def _rule(self, ctx, name, account):
        return config_store.create_transaction_rule(
            ctx.db_path, source="monarch-api", origin="migrated",
            conditions=[{"field": "category", "op": "iexact", "value": name}],
            actions=[{"type": "book", "ledger": "studio", "slot": "posting",
                      "account": account}],
        )

    @pytest.fixture
    def rule(self, ctx):
        config_store.upsert_monarch_profile(ctx.db_path, "studio", ledger="studio")
        return self._rule(ctx, "Studio Rent", "Expenses:Rent")

    def test_proposal_check_then_apply(self, ctx, client, rule):
        resp = client.get(CONVERT)
        assert resp.status_code == 200
        plan = resp.json()["proposal"]
        assert [e["monarch_names"] for e in plan["entries"]] == [["Studio Rent"]]

        resp = client.post(CONVERT, json={"plan": plan, "check": True})
        assert resp.status_code == 200, resp.json()
        assert resp.json()["result"]["checked"] is True
        assert config_store.get_transaction_rule(ctx.db_path, rule["id"])["actions"] == (
            rule["actions"]
        )

        resp = client.post(CONVERT, json={"plan": plan})
        assert resp.status_code == 200, resp.json()
        assert resp.json()["result"]["converted"] == 1
        assert config_store.get_transaction_rule(
            ctx.db_path, rule["id"],
        )["actions"][0]["type"] == "category"

    def test_a_stale_plan_is_a_409_naming_the_rule(self, ctx, client, rule):
        plan = client.get(CONVERT).json()["proposal"]
        config_store.update_transaction_rule(
            ctx.db_path, rule["id"], source="monarch-api", origin="migrated",
            priority=120, conditions=rule["conditions"], actions=rule["actions"],
        )
        resp = client.post(CONVERT, json={"plan": plan})
        assert resp.status_code == 409
        assert resp.json()["rule_id"] == rule["id"]

    def test_a_refused_check_is_a_400_with_the_cases(self, ctx, client, rule):
        self._rule(ctx, "Studio Rent and Utilities", "Expenses:Utilities")
        plan = client.get(CONVERT).json()["proposal"]
        keep, drop = plan["entries"]
        keep["monarch_names"] += drop["monarch_names"]
        keep["rule_ids"] += drop["rule_ids"]
        plan["entries"] = [keep]
        resp = client.post(CONVERT, json={"plan": plan})
        assert resp.status_code == 400
        assert resp.json()["cases"]
        assert config_store.get_meta(ctx.db_path, config_store._CONVERSION_SENTINEL) is None

    def test_a_bad_plan_is_a_400_with_a_field(self, client, rule):
        plan = client.get(CONVERT).json()["proposal"]
        plan["entries"][0]["account"] = "nope"
        resp = client.post(CONVERT, json={"plan": plan})
        assert resp.status_code == 400
        assert resp.json()["field"].startswith("entries[0]")
        assert client.post(CONVERT, json={"plan": plan, "extra": 1}).status_code == 400
        assert client.post(CONVERT, json={}).status_code == 400

    def test_the_category_map_put_refuses_after_conversion(self, ctx, client, rule):
        assert client.put(CATEGORY_MAP, json={"Hobbies": "Expenses:Hobbies"}).status_code == 200
        plan = client.get(CONVERT).json()["proposal"]
        assert client.post(CONVERT, json={"plan": plan}).status_code == 200
        resp = client.put(CATEGORY_MAP, json={"Crafts": "Expenses:Crafts"})
        assert resp.status_code == 409
        assert "Categories" in resp.json()["error"]
        # Both map rules were converted, so the dict view no longer holds them.
        assert client.get(CATEGORY_MAP).json()["mapping"] == {}

    def test_the_apply_needs_the_origin_check_and_the_proposal_does_not(
        self, ctx, client, rule,
    ):
        blocked = TestLedgerRouteAndImportAccountMutationsRequireCsrf._blocked(None, ctx)
        plan = client.get(CONVERT).json()["proposal"]
        assert blocked.post(CONVERT, json={"plan": plan}).status_code == 403
        assert blocked.get(CONVERT).status_code == 200
        assert config_store.get_transaction_rule(ctx.db_path, rule["id"])["actions"] == (
            rule["actions"]
        )


class TestMonarchIntakeConnected:
    def test_a_fresh_user_is_on_the_store_and_not_connected(self, client):
        body = client.get("/istota/api/money/config/monarch/intake").json()
        assert body["intake_mode"] == "store"
        assert body["connected"] is False

    def test_a_stored_monarch_session_reads_connected(self, ctx, tmp_path):
        import sqlite3
        from types import SimpleNamespace

        from istota import db

        framework_db = tmp_path / "istota.db"
        db.init_db(framework_db)
        with sqlite3.connect(framework_db) as conn:
            conn.execute(
                "INSERT INTO secrets(user_id, service, key, encrypted_value) "
                "VALUES ('alice', 'monarch', 'session_id', x'00')"
            )
        app = FastAPI()
        app.include_router(router, prefix="/istota/api/money")
        app.dependency_overrides[require_auth] = lambda: {"username": "alice"}
        app.dependency_overrides[get_user_config] = lambda: ctx
        app.state.istota_config = SimpleNamespace(db_path=framework_db)
        body = TestClient(app).get("/istota/api/money/config/monarch/intake").json()
        assert body["connected"] is True


SWITCH = "/istota/api/money/config/monarch/switch"
INTAKE = "/istota/api/money/config/monarch/intake"
_FETCH = "istota.money.core.transactions.fetch_monarch_transactions"
_CARD = "160000000000000101"


def _monarch_row(txn_id, account_id=_CARD, account_name="Everyday Card"):
    from datetime import date

    return {
        "id": txn_id, "date": date.today().isoformat(), "amount": -4.5, "pending": False,
        "merchant": {"name": "Riverside Coffee"}, "plaidName": "RIVERSIDE COFFEE",
        "category": {"name": "Coffee Shops"},
        "account": {"id": account_id, "displayName": account_name},
        "notes": "", "tags": [],
    }


class TestMonarchSwitchRoutes:
    @pytest.fixture(autouse=True)
    def ready(self, ctx, tmp_path):
        from istota.money.db import init_db

        init_db(ctx.db_path)
        for name in ("household", "studio"):
            path = tmp_path / f"{name}.beancount"
            path.write_text(f'option "title" "{name}"\noption "operating_currency" "USD"\n')
            ctx.ledgers.append({"name": name, "path": path})
        config_store.upsert_monarch_profile(ctx.db_path, "studio", ledger="studio")
        config_store.create_import_account(
            ctx.db_path, source="monarch-api", source_account=_CARD, label="Everyday Card",
            ledgers={"household": "Liabilities:Example:Everyday"},
        )

    def _post(self, client, body, rows):
        with patch(_FETCH) as fetch:
            fetch.return_value = rows
            return client.post(SWITCH, json=body)

    def test_the_intake_state_reads_profiles_then_store(self, ctx, client):
        body = client.get(INTAKE).json()
        assert body["intake_mode"] == "profiles"
        assert body["connected"] is False
        assert body["conversion"] == {"applied": False, "convertible": 0}
        assert body["backfill_through"] is None
        resp = self._post(client, {}, [_monarch_row("m-1")])
        assert resp.status_code == 200, resp.json()
        assert client.get(INTAKE).json()["intake_mode"] == "store"

    def test_a_dry_run_answers_the_plan(self, ctx, client):
        resp = self._post(client, {"dry_run": True}, [_monarch_row("m-1")])
        assert resp.status_code == 200, resp.json()
        result = resp.json()["result"]
        assert result["dry_run"] is True
        assert result["ready"] is True
        assert config_store.monarch_intake_mode(ctx.db_path) == "profiles"

    def test_an_unfinished_booking_pass_answers_partial(self, ctx, client):
        from istota.money.core import intake

        with patch.object(intake, "sync_rows", side_effect=RuntimeError("disk full")):
            resp = self._post(client, {}, [_monarch_row("m-1")])
        assert resp.status_code == 200, resp.json()
        body = resp.json()
        assert body["status"] == "partial"
        assert "disk full" in body["result"]["error"]
        assert config_store.monarch_intake_mode(ctx.db_path) == "store"

    def test_a_refused_apply_is_a_409_with_the_problems(self, ctx, client):
        resp = self._post(client, {}, [_monarch_row("m-2", "160000000000000202", "Studio Card")])
        assert resp.status_code == 409
        assert [p["precondition"] for p in resp.json()["problems"]] == ["accounts"]
        assert config_store.monarch_intake_mode(ctx.db_path) == "profiles"

    def test_today_is_the_users_date(self, ctx, client):
        """The page defaults the cutover to the browser's date; a user ahead of
        the server's day must be able to switch on it."""
        from datetime import date, timedelta

        from istota.money import routes

        theirs = date.today() + timedelta(days=1)
        with patch.object(routes, "_resolve_today", return_value=theirs):
            resp = self._post(client, {"cutover": theirs.isoformat()}, [_monarch_row("m-1")])
        assert resp.status_code == 200, resp.json()
        assert resp.json()["result"]["cutover"] == theirs.isoformat()

    def test_a_bad_body_is_a_400_with_a_field(self, client):
        assert self._post(client, {"cutover": "2999-01-01"}, []).json()["field"] == "cutover"
        assert self._post(client, {"cutover": "soon"}, []).status_code == 400
        assert self._post(client, {"dry_run": "yes"}, []).json()["field"] == "dry_run"
        assert self._post(client, {"intake_mode": "profiles"}, []).status_code == 400

    def test_a_failed_fetch_is_a_502(self, client):
        with patch(_FETCH, side_effect=RuntimeError("captcha required")):
            resp = client.post(SWITCH, json={"dry_run": True})
        assert resp.status_code == 502
        assert "captcha required" in resp.json()["error"]

    def test_the_switch_needs_the_origin_check_and_the_state_does_not(self, ctx):
        blocked = TestLedgerRouteAndImportAccountMutationsRequireCsrf._blocked(None, ctx)
        with patch(_FETCH) as fetch:
            fetch.return_value = [_monarch_row("m-1")]
            assert blocked.post(SWITCH, json={}).status_code == 403
        assert blocked.get(INTAKE).status_code == 200
        assert config_store.monarch_intake_mode(ctx.db_path) == "profiles"


# =============================================================================
# Tax identity and VAT fields (money-currencies-and-eu-invoice-content, Stage 6)
# =============================================================================


PL_ENTITY = {
    "jurisdiction": "PL", "tax_id": "5260000005", "vat_id": "PL5260000005",
    "vat_status": "exempt_subjective", "exemption_basis": "art. 113 ust. 1 ustawy o VAT",
    "number_pattern": "FV/{seq}/{yyyy}", "bank_iban": "PL00123456780000000000000000",  # fabricated: private-data-ok
    "bank_swift": "ABCDPLPW", "business_start": "2027-06-01",
    "vat_account": "Liabilities:Taxes:VAT",
}
PL_CLIENT = {
    "country": "CH", "tax_id": "CHE-123.456.789", "vat_id": "", "is_business": True,
    "currency": "USD", "vat_treatment": "", "invoice_language": "pl-en",
}
PL_SERVICE = {"vat_rate": "23", "unit": "h", "pkwiu": "62.02.30.0", "ryczalt_rate": "12"}


class TestTaxIdentityRoutes:
    def test_every_field_round_trips_through_the_routes(self, client):
        resp = client.post(f"{API}/config/companies", json={"key": "jdg", "name": "JDG", **PL_ENTITY})
        assert resp.status_code == 200, resp.text
        resp = client.post(f"{API}/config/clients", json={"key": "alpine", "name": "S", **PL_CLIENT})
        assert resp.status_code == 200, resp.text
        resp = client.post(f"{API}/config/services",
                           json={"key": "consulting", "display_name": "C", "rate": 125, **PL_SERVICE})
        assert resp.status_code == 200, resp.text

        for entity in (
            client.get(f"{API}/config/companies").json()["companies"][0],
            client.get(f"{API}/business-settings").json()["entities"][0],
        ):
            assert {k: entity[k] for k in PL_ENTITY} == PL_ENTITY
        alpine = client.get(f"{API}/config/clients").json()["clients"][0]
        assert {k: alpine[k] for k in PL_CLIENT} == PL_CLIENT
        for svc in (
            client.get(f"{API}/config/services").json()["services"][0],
            client.get(f"{API}/business-settings").json()["services"][0],
        ):
            assert {k: svc[k] for k in PL_SERVICE} == PL_SERVICE

    def test_a_put_changes_one_field_and_clears_with_empty(self, client):
        client.post(f"{API}/config/companies", json={"key": "jdg", "name": "JDG", **PL_ENTITY})
        resp = client.put(f"{API}/config/companies/jdg", json={"bank_swift": ""})
        assert resp.json()["company"]["bank_swift"] == ""
        assert resp.json()["company"]["tax_id"] == "5260000005"
        client.post(f"{API}/config/clients", json={"key": "alpine", "name": "S", **PL_CLIENT})
        resp = client.put(f"{API}/config/clients/alpine", json={"is_business": False})
        assert resp.json()["client"]["is_business"] is False

    @pytest.mark.parametrize("path,body,where", [
        ("companies/jdg", {"tax_id": "5260000000", "jurisdiction": "PL"}, "tax_id"),
        ("companies/jdg", {"jurisdiction": "DE"}, "jurisdiction"),
        ("clients/alpine", {"is_business": "yes"}, "is_business"),
        ("clients/alpine", {"invoice_language": "fr"}, "invoice_language"),
        ("services/consulting", {"pkwiu": "62-02"}, "pkwiu"),
        ("services/consulting", {"ryczalt_rate": 12}, "ryczalt_rate"),
    ])
    def test_refusals_answer_400_naming_the_field(self, client, path, body, where):
        resp = client.put(f"{API}/config/{path}", json=body)
        assert resp.status_code == 400, resp.text
        assert where in resp.json()["error"]

    def test_the_toml_export_and_import_carry_the_fields(self, ctx, client):
        client.post(f"{API}/config/companies", json={"key": "jdg", "name": "JDG", **PL_ENTITY})
        client.post(f"{API}/config/clients", json={"key": "alpine", "name": "S", **PL_CLIENT})
        text = client.get(f"{API}/config/export?section=invoicing").text
        assert 'tax_id = "5260000005"' in text
        assert 'invoice_language = "pl-en"' in text
        config_store.delete_company(ctx.db_path, "jdg")
        config_store.delete_client(ctx.db_path, "alpine")
        resp = client.post(f"{API}/config/import?section=invoicing", json={"text": text})
        assert resp.status_code == 200, resp.text
        cfg = config_store.load_invoicing(ctx.db_path)
        assert cfg.companies["jdg"].number_pattern == "FV/{seq}/{yyyy}"
        assert cfg.clients["alpine"].currency == "USD"

    def test_an_import_with_an_invalid_nip_is_refused(self, ctx, client):
        text = '[companies.jdg]\nname = "JDG"\njurisdiction = "PL"\ntax_id = "5260000000"\n'
        resp = client.post(f"{API}/config/import?section=invoicing", json={"text": text})
        assert resp.status_code == 400, resp.text
        assert "jdg" not in config_store.load_invoicing(ctx.db_path).companies
