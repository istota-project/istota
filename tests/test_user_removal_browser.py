"""Removing a user archives their signed-in browser profile (#1253).

The browser keeps one Chrome profile per user id on its own volume, chosen by
the `X-Istota-User` header alone, so an account re-created under a removed id
opened the previous person's signed-in sites. The removal now asks the
browser API to move the profile out of its reach, into a removal archive on
that volume, rather than reaching into the browser's files.
"""

from pathlib import Path
from unittest.mock import MagicMock

import httpx
import pytest

from istota import db, user_profiles
from istota.config import BrowserConfig, UserConfig
from istota.maintenance import removal_archive

from .test_browser_user_scope import api, post  # noqa: F401 - `api` is a fixture


# --- the browser API --------------------------------------------------------


def _remove(api, user="alice", **body):  # noqa: F811
    selection = {"all": True, "profile": True, "force": True, **body}
    return api.app.test_client().delete("/state", headers={"X-Istota-User": user}, json=selection)


def test_the_api_moves_the_profile_into_a_removal_archive(api, monkeypatch):  # noqa: F811
    sid = post(api, "/browse", url="https://example.com/", keep_session=True).json["session_id"]
    inst = api.pool.instance_for("alice")
    own = Path(inst.profile_dir)
    (own / "Cookies").write_text("signed in")
    other = own.parent / "bob"
    other.mkdir()
    (other / "Cookies").write_text("bob's")
    release = api.pool.release_slot

    def stop(instance, **kwargs):
        instance.proc.poll.return_value = 0
        release(instance, **kwargs)

    monkeypatch.setattr(api.pool, "release_slot", stop)

    response = _remove(api, archive="alice-2026-12-11")

    assert response.status_code == 200, response.json
    assert response.json["profile_archived"] is True
    assert response.json["closed_sessions"] == [sid]
    archived = Path(api.pool.PROFILE_ROOT) / "removed" / "alice-2026-12-11" / "profile"
    assert response.json["archive"] == "removed/alice-2026-12-11/profile"
    assert (archived / "Cookies").read_text() == "signed in"
    assert not own.exists()
    assert (other / "Cookies").read_text() == "bob's"
    assert api.pool.instance_for("alice") is None
    # The next request for the id starts from an empty profile.
    post(api, "/browse", url="https://example.com/")
    assert not (Path(api.pool.instance_for("alice").profile_dir) / "Cookies").exists()


def test_archiving_an_absent_profile_is_a_no_op(api):  # noqa: F811
    response = _remove(api, archive="alice-2026-12-11")
    assert response.status_code == 200
    assert response.json["profile_archived"] is False


@pytest.mark.parametrize("name", ["..", ".", "a/b", "", "/etc", 7, "x" * 300])
def test_an_archive_name_that_is_not_one_plain_component_is_refused(api, name):  # noqa: F811
    profile = Path(api.pool.PROFILE_ROOT) / "users" / "alice"
    profile.mkdir(parents=True)
    response = _remove(api, archive=name)
    assert response.status_code == 400
    assert profile.exists()


@pytest.mark.parametrize("body", [
    {"archive": "alice-1", "force": False},
    {"archive": "alice-1", "profile": False},
])
def test_archive_requires_the_whole_profile_and_force(api, body):  # noqa: F811
    profile = Path(api.pool.PROFILE_ROOT) / "users" / "alice"
    profile.mkdir(parents=True)
    response = api.app.test_client().delete(
        "/state", headers={"X-Istota-User": "alice"}, json={"all": True, "profile": True, "force": True, **body})
    assert response.status_code == 400
    assert profile.exists()


def test_a_rerun_after_the_move_is_answered_as_archived(api):  # noqa: F811
    profile = Path(api.pool.PROFILE_ROOT) / "users" / "alice"
    profile.mkdir(parents=True)
    first = _remove(api, archive="alice-1")
    second = _remove(api, archive="alice-1")
    assert first.json["profile_archived"] is True
    assert (second.status_code, second.json["profile_archived"]) == (200, True)
    assert second.json["archive"] == "removed/alice-1/profile"


def test_the_legacy_park_leaves_the_removal_archive_alone(api):  # noqa: F811
    root = Path(api.pool.PROFILE_ROOT)
    (root / "legacy-profile" / "Default").mkdir(parents=True)
    (root / "removed" / "alice-1" / "profile").mkdir(parents=True)
    api.chrome.migrate_legacy_profile(root)
    assert (root / "removed" / "alice-1" / "profile").is_dir()
    assert not (root / "legacy-profile" / "removed").exists()


def test_an_existing_archive_is_never_overwritten(api):  # noqa: F811
    profile = Path(api.pool.PROFILE_ROOT) / "users" / "alice"
    profile.mkdir(parents=True)
    (profile / "Cookies").write_text("new")
    taken = Path(api.pool.PROFILE_ROOT) / "removed" / "alice-1" / "profile"
    taken.mkdir(parents=True)
    (taken / "Cookies").write_text("old")
    response = _remove(api, archive="alice-1")
    assert response.status_code == 409
    assert (taken / "Cookies").read_text() == "old"
    assert (profile / "Cookies").read_text() == "new"


# --- the removal ------------------------------------------------------------


@pytest.fixture
def config(make_config, tmp_path):
    (tmp_path / "state").mkdir()
    cfg = make_config(
        db_path=tmp_path / "state" / "istota.db",
        workspace_mount_path=None,
        users={"alice": UserConfig()},
        browser=BrowserConfig(enabled=True, api_url="http://browser.invalid:9223"),
    )
    db.init_db(cfg.db_path)
    user_profiles.ensure_profile(cfg.db_path, "alice")
    return cfg


def _answer(status, payload):
    response = MagicMock()
    response.status_code = status
    response.json.return_value = payload
    return response


def test_the_removal_asks_the_browser_to_archive_the_profile(config, monkeypatch):
    calls = []

    def browser(method, url, **kwargs):
        calls.append((method, url, kwargs))
        return _answer(200, {"status": "ok", "profile_archived": True,
                             "archive": "removed/x/profile", "closed_sessions": []})

    monkeypatch.setattr("istota.browser.admission.browser_request", browser)
    report = removal_archive.remove_user(config, "alice")

    assert report.complete, report.problems
    [(method, url, kwargs)] = calls
    assert (method, url) == ("delete", "http://browser.invalid:9223/state")
    assert kwargs["headers"] == {"X-Istota-User": "alice"}
    assert kwargs["json"] == {"all": True, "profile": True, "force": True, "archive": report.archive.name}
    assert kwargs["db_path"] == config.db_path
    assert any("browser profile" in line for line in report.done)


@pytest.mark.parametrize("failure", [
    httpx.ConnectError("refused"),
    _answer(502, {"status": "error", "error": "Could not stop browser or remove profile"}),
])
def test_an_unreachable_browser_leaves_the_archive_open_and_says_so(config, monkeypatch, failure):
    def browser(method, url, **kwargs):
        if isinstance(failure, Exception):
            raise failure
        return failure

    monkeypatch.setattr("istota.browser.admission.browser_request", browser)
    report = removal_archive.remove_user(config, "alice")

    assert report.complete is False
    assert any("browser profile" in problem for problem in report.problems)


def test_a_rerun_after_another_step_failed_finishes(config, monkeypatch):
    answers = [_answer(200, {"status": "ok", "profile_archived": True, "archive": "removed/x/profile"}),
               _answer(200, {"status": "ok", "profile_archived": True, "archive": "removed/x/profile"})]
    monkeypatch.setattr("istota.browser.admission.browser_request", lambda *a, **kw: answers.pop(0))
    real = removal_archive._archive_user_files
    monkeypatch.setattr(removal_archive, "_archive_user_files",
                        lambda c, a, u, report: report.problems.append("mount down"))
    assert removal_archive.remove_user(config, "alice").complete is False
    monkeypatch.setattr(removal_archive, "_archive_user_files", real)
    assert removal_archive.remove_user(config, "alice").complete is True


def test_no_browser_configured_asks_nothing(config, monkeypatch):
    config.browser.enabled = False
    monkeypatch.setattr("istota.browser.admission.browser_request",
                        MagicMock(side_effect=AssertionError("called the browser")))
    assert removal_archive.remove_user(config, "alice").complete
