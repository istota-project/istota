"""Every health upload route reads its body under `[health] max_document_bytes` (ISSUE-1213).

`POST /documents` applied the cap only after FastAPI had parsed the whole body,
and the panel upload, the two import routes and the CSV import applied none:
a panel source was stored at any size, and an import was staged whole on the
tmpfs temp dir before the daemon refused to keep it. The cap is now the read's
bound, so an oversized upload is answered 413 with nothing written.
"""

from __future__ import annotations

import pytest

from tests.support.health_extract import PREFIX, handoff_app, handoff_config

CAP = 1024
BIG = b"%PDF-1.4 " + b"x" * 4096
SMALL = b"%PDF-1.4 " + b"x" * 64


@pytest.fixture
def setup(make_config):
    config = handoff_config(make_config)
    config.health.max_document_bytes = CAP
    client, ctx = handoff_app(config)
    return config, client, ctx


def _stored(ctx):
    return [p for p in ctx.uploads_dir.rglob("*") if p.is_file()]


@pytest.mark.parametrize("path", ["/encounters/extract", "/immunizations/extract"])
def test_an_import_over_the_document_cap_is_refused_before_staging(setup, path):
    config, client, _ = setup
    resp = client.post(PREFIX + path, files={"file": ("visit.pdf", BIG, "application/pdf")})
    staged = list((config.temp_dir / ".health-extract").glob("*"))
    assert resp.status_code == 413, resp.text
    assert staged == []
    assert f"exceeds {CAP} bytes" in resp.json()["error"]


@pytest.mark.parametrize("path", ["/encounters/extract", "/immunizations/extract"])
def test_an_import_under_the_cap_is_still_staged(setup, path):
    config, client, _ = setup
    resp = client.post(PREFIX + path, files={"file": ("visit.pdf", SMALL, "application/pdf")})
    assert resp.status_code == 202, resp.text
    assert len(list((config.temp_dir / ".health-extract").glob("upload-*"))) == 1


def test_a_panel_upload_over_the_document_cap_is_refused(setup):
    _, client, ctx = setup
    resp = client.post(
        PREFIX + "/panels/upload",
        files={"file": ("report.pdf", BIG, "application/pdf")},
        data={"drawn_at": "2026-05-08"},
    )
    assert resp.status_code == 413, resp.text
    assert _stored(ctx) == []


def test_a_panel_upload_under_the_cap_keeps_its_form_fields(setup):
    _, client, ctx = setup
    resp = client.post(
        PREFIX + "/panels/upload",
        files={"file": ("report.pdf", SMALL, "application/pdf")},
        data={"drawn_at": "2026-05-08", "lab_name": "Example Lab", "specimen": "urine"},
    )
    assert resp.status_code == 200, resp.text
    panel = client.get(f"{PREFIX}/panels/{resp.json()['id']}").json()["panel"]
    assert (panel["drawn_at"], panel["lab_name"], panel["specimen"]) == (
        "2026-05-08", "Example Lab", "urine",
    )
    assert [p.read_bytes() for p in _stored(ctx)] == [SMALL]


def test_a_csv_import_over_the_cap_is_refused(setup):
    _, client, _ = setup
    csv = b"Date,Lab,Glucose (mg/dL)\n" + b"2026-03-01,Example Lab,92\n" * 200
    resp = client.post(PREFIX + "/csv/import", files={"file": ("labs.csv", csv, "text/csv")})
    assert resp.status_code == 413, resp.text
    assert client.get(f"{PREFIX}/panels").json()["panels"] == []


def test_a_document_over_the_cap_is_refused(setup):
    _, client, ctx = setup
    resp = client.post(PREFIX + "/documents", files={"file": ("a.pdf", BIG, "application/pdf")})
    assert resp.status_code == 413, resp.text
    assert _stored(ctx) == []


def test_a_declared_length_over_the_cap_is_refused_unread(setup):
    _, client, _ = setup
    body = b"--b\r\n" + b"x" * 16
    resp = client.post(
        PREFIX + "/encounters/extract",
        content=body,
        headers={
            "content-type": "multipart/form-data; boundary=b",
            "content-length": str(CAP * 1024),
        },
    )
    assert resp.status_code == 413


def test_a_zero_cap_is_no_cap(setup):
    config, client, _ = setup
    config.health.max_document_bytes = 0
    resp = client.post(
        PREFIX + "/encounters/extract",
        files={"file": ("visit.pdf", BIG, "application/pdf")},
    )
    assert resp.status_code == 202, resp.text


def test_an_upload_with_no_file_part_is_400(setup):
    _, client, _ = setup
    resp = client.post(PREFIX + "/csv/import", data={"other": "x"})
    assert resp.status_code == 400, resp.text
    assert "error" in resp.json()


def test_an_unexpected_field_is_refused_by_name(setup):
    _, client, ctx = setup
    resp = client.post(
        PREFIX + "/documents",
        files={"file": ("a.pdf", SMALL, "application/pdf")},
        data={"other": "x"},
    )
    assert resp.status_code == 400, resp.text
    assert "other" in resp.json()["error"]
    assert _stored(ctx) == []


def test_a_chunked_document_is_stored_without_a_declared_length(setup):
    _, client, ctx = setup

    def chunked():
        yield b'--b\r\nContent-Disposition: form-data; name="file"; filename="a.pdf"\r\n'
        yield b"Content-Type: application/pdf\r\n\r\n" + SMALL + b"\r\n--b--\r\n"

    resp = client.post(
        PREFIX + "/documents", content=chunked(),
        headers={"content-type": "multipart/form-data; boundary=b"},
    )
    assert resp.status_code == 200, resp.text
    assert len(_stored(ctx)) == 1
