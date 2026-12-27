from istota.credentials import kdbx_import as credential_read
import json

import pytest

from istota import db
from istota.credentials import store, names as vault
from tests.test_kdbx_import import PASSPHRASE, kdbx
from tests.test_web_credentials_local import app, client, config, signed_client  # noqa: F401

BASE = "/istota/api/settings/credentials/import"
ORIGIN = {"Origin": "https://example.com"}


@pytest.fixture(autouse=True)
def import_window(monkeypatch):
    """A fresh per-user budget for each test."""
    import istota.webui.app as mod
    from istota.lib.rate_limit import SlidingWindow

    window = SlidingWindow(mod._CREDENTIAL_IMPORT_WINDOW_SECONDS, mod._CREDENTIAL_IMPORT_MAX_PER_USER)
    monkeypatch.setattr(mod, "_credential_import_window", window)
    return window


def upload(data, keyfile=None):
    parts = [("file", ("fixture.kdbx", data))]
    if keyfile is not None:
        parts.append(("keyfile", ("fixture.key", keyfile)))
    return parts


async def test_preview_apply_with_keyfile(signed_client, config, caplog):  # noqa: F811
    key = b"k" * 32
    data = kdbx([{"title": "portal"}], keyfile=key)
    fields = {"passphrase": PASSPHRASE}
    response = await signed_client.post(BASE + "/preview", files=upload(data, key), data=fields, headers=ORIGIN)
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    preview = response.json()
    assert preview["items"][0]["name"] == "portal"
    response = await signed_client.post(BASE, files=upload(data, key), data={
        **fields, "selected": json.dumps(["portal"]), "digest": preview["digest"]}, headers=ORIGIN)
    assert response.status_code == 200, response.text
    assert response.json()["imported"] == ["portal"]
    assert store.get_secret(config.db_path, "alice", "vault_entries", "portal") == "fixture-value"
    with db.get_db(config.db_path) as conn:
        assert PASSPHRASE not in "\n".join(conn.iterdump())
    assert PASSPHRASE not in response.text + caplog.text


@pytest.mark.parametrize("suffix", ["", "/preview"])
async def test_auth_origin_isolation_and_bounds(signed_client, config, monkeypatch, suffix):  # noqa: F811
    data = kdbx([{"title": "portal"}])
    fields = {"passphrase": PASSPHRASE, "selected": '["portal"]', "digest": "0" * 64}
    if suffix:
        fields = {"passphrase": PASSPHRASE}
    assert (await signed_client.post(BASE + suffix, files=upload(data), data=fields)).status_code == 403
    monkeypatch.setattr(vault, "vault_isolation_refusal", lambda *a, **k: "isolation-required")
    r = await signed_client.post(BASE + suffix, files=upload(data), data=fields, headers=ORIGIN)
    assert r.status_code == 403
    monkeypatch.setattr(vault, "vault_isolation_refusal", lambda *a, **k: None)
    r = await signed_client.post(BASE + suffix, files=upload(b"x" * (credential_read.VAULT_READ_CAP_BYTES + 1)),
                                 data=fields, headers=ORIGIN)
    assert r.status_code == 413
    signed_client.cookies.clear()
    assert (await signed_client.post(BASE + suffix, files=upload(data), data=fields, headers=ORIGIN)).status_code == 401


@pytest.mark.parametrize("keyfile", [None, b"x" * 32])
async def test_wrong_or_missing_keyfile_is_safe(signed_client, keyfile, caplog):  # noqa: F811 -- shared fixture
    data = kdbx([{"title": "portal"}], keyfile=b"k" * 32)
    r = await signed_client.post(BASE + "/preview", files=upload(data, keyfile),
                                 data={"passphrase": PASSPHRASE}, headers=ORIGIN)
    assert r.status_code == 400
    assert r.json()["field"] == "passphrase"
    assert PASSPHRASE not in r.text + caplog.text


async def test_multipart_rejects_duplicates_unknown_fields_and_extra_files(signed_client):  # noqa: F811 -- shared fixture
    data = kdbx([{"title": "portal"}])
    for parts in [upload(data) * 2, upload(data) + [("other", ("x", b"x"))],
                  upload(data) + [("keyfile", ("k", b"x"))] * 2]:
        r = await signed_client.post(BASE + "/preview", files=parts,
                                     data={"passphrase": PASSPHRASE}, headers=ORIGIN)
        assert r.status_code == 400
    r = await signed_client.post(BASE + "/preview", files=upload(data),
                                 data={"passphrase": PASSPHRASE, "unknown": PASSPHRASE}, headers=ORIGIN)
    assert r.status_code == 400
    assert PASSPHRASE not in r.text


async def test_upload_never_rolls_to_disk(signed_client, monkeypatch):  # noqa: F811 -- shared fixture
    from tempfile import SpooledTemporaryFile
    def refuse_rollover(self):
        pytest.fail("credential upload spilled to disk")
    monkeypatch.setattr(SpooledTemporaryFile, "rollover", refuse_rollover)
    r = await signed_client.post(BASE + "/preview", files=upload(b"x" * (2 * 1024 * 1024)),
                                 data={"passphrase": PASSPHRASE}, headers=ORIGIN)
    assert r.status_code == 400


async def test_missing_store_key_is_unavailable(signed_client, monkeypatch):  # noqa: F811 -- shared fixture
    monkeypatch.delenv("ISTOTA_SECRET_KEY")
    data = kdbx([{"title": "portal"}])
    r = await signed_client.post(BASE + "/preview", files=upload(data),
                                 data={"passphrase": PASSPHRASE}, headers=ORIGIN)
    assert r.status_code == 503


async def test_wrong_passphrase_is_safe(signed_client, caplog):  # noqa: F811 -- shared fixture
    r = await signed_client.post(BASE + "/preview", files=upload(kdbx([{"title": "portal"}])),
                                 data={"passphrase": "SENTINEL-wrong-passphrase"}, headers=ORIGIN)
    assert r.status_code == 400
    assert r.json()["field"] == "passphrase"
    assert "SENTINEL" not in r.text + caplog.text


@pytest.mark.parametrize("suffix", ["", "/preview"])
async def test_an_installation_backup_points_at_the_admin_page(signed_client, config, monkeypatch, suffix):  # noqa: F811
    import hashlib

    from istota.config_editor import backup
    from istota.credentials import kdbx_export

    bundle = backup.Bundle(config_toml=backup.CONFIG_PREAMBLE, file_credentials=[
        backup.FileCredential("istota_email_imap_password", "file", "installation-value-41"),
    ])
    data = backup.build_installation_kdbx(
        bundle, password=PASSPHRASE, keyfile=None, options=kdbx_export.ExportOptions(64, 1, 1),
    )
    fields = {"passphrase": PASSPHRASE}
    if not suffix:
        fields = {**fields, "selected": '["email_imap_password"]', "digest": hashlib.sha256(data).hexdigest()}
    r = await signed_client.post(BASE + suffix, files=upload(data), data=fields, headers=ORIGIN)
    assert r.status_code == 400
    assert r.json()["detail"] == credential_read.INSTALLATION_BACKUP_REFUSAL
    assert "installation-value-41" not in r.text
    assert store.get_secret(config.db_path, "alice", "vault_entries", "email_imap_password") is None


async def test_a_twofish_file_says_what_to_do(signed_client):  # noqa: F811
    from tests.support import kdbx_file

    r = await signed_client.post(BASE + "/preview", files=upload(kdbx_file.kdbx4("", cipher="twofish")),
                                 data={"passphrase": kdbx_file.PASSWORD}, headers=ORIGIN)
    assert (r.status_code, r.json()) == (400, {"detail": credential_read.TWOFISH_REFUSAL})
    assert "Twofish" in r.text and "AES or ChaCha20" in r.text


@pytest.mark.parametrize("suffix", ["", "/preview"])
async def test_the_file_is_never_opened_in_the_web_process(signed_client, monkeypatch, suffix):  # noqa: F811
    import hashlib

    def refuse(*args, **kwargs):
        pytest.fail("the web process opened an uploaded file")

    monkeypatch.setattr(credential_read, "open_database", refuse)
    monkeypatch.setattr(credential_read, "parse_vault", refuse)
    data = kdbx([{"title": "portal"}])
    fields = {"passphrase": PASSPHRASE}
    if not suffix:
        fields |= {"selected": '["portal"]', "digest": hashlib.sha256(data).hexdigest()}
    r = await signed_client.post(BASE + suffix, files=upload(data), data=fields, headers=ORIGIN)
    assert r.status_code == 200, r.text


async def test_a_file_that_outlasts_the_worker_is_refused_while_the_app_answers(
        signed_client, monkeypatch, tmp_path):  # noqa: F811
    """The child is killed at its deadline, and other requests are answered while it runs."""
    import asyncio
    import sys

    from istota.credentials import kdbx_worker

    marker = tmp_path / "started"
    monkeypatch.setattr(kdbx_worker, "VAULT_TIMEOUT_SECONDS", 3.0)
    monkeypatch.setattr(kdbx_worker, "default_command", lambda timeout=0: [
        sys.executable, "-c", f"import time; open({str(marker)!r}, 'w').close(); time.sleep(60)"])
    data = kdbx([{"title": "portal"}])
    task = asyncio.create_task(signed_client.post(
        BASE + "/preview", files=upload(data), data={"passphrase": PASSPHRASE}, headers=ORIGIN))
    for _ in range(200):
        if marker.exists():
            break
        await asyncio.sleep(0.02)
    assert marker.exists()
    assert (await signed_client.get("/istota/api/me")).status_code == 200
    # One file is open for the whole installation; a second is refused at once.
    second = await signed_client.post(BASE + "/preview", files=upload(data),
                                      data={"passphrase": PASSPHRASE}, headers=ORIGIN)
    assert second.status_code == 503
    assert not task.done()
    r = await task
    assert r.status_code == 400
    assert "too much" in r.json()["detail"]
    assert r.headers["cache-control"] == "no-store"


async def test_attempts_are_limited_per_user(signed_client, import_window):  # noqa: F811
    import time

    for _ in range(import_window.max_hits):
        assert import_window.admit("alice", time.monotonic())
    for suffix in ("", "/preview"):
        r = await signed_client.post(BASE + suffix, files=upload(b"x"),
                                     data={"passphrase": PASSPHRASE}, headers=ORIGIN)
        assert r.status_code == 429
    assert import_window.admit("bob", time.monotonic())


async def test_both_routes_spend_the_budget(signed_client, import_window):  # noqa: F811
    for suffix in ("", "/preview"):
        await signed_client.post(BASE + suffix, files=upload(b"x"), data={"passphrase": "wrong"}, headers=ORIGIN)
    assert len(import_window._hits["alice"]) == 2
