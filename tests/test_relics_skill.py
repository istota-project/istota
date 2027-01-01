"""`istota-skill relics`: which turns may use it, what `save` takes and refuses, `list`, `link` and `remove`."""

import hashlib
import json
import os
import re
import signal
import subprocess
import time
from pathlib import Path

import pytest

from istota import db, user_profiles
from istota.config import RelicsConfig, SiteConfig, UserConfig, WebConfig
from istota.relics import check, document, store
from istota.rooms import scopes as room_scopes
from istota.rooms.site_rules import SiteRules
from istota.sandbox import task_env
from istota.skills import relics as skill
from istota.skills._loader import effective_disabled_skills, load_skill_index
from istota.transport.sms import sms_conversation_token
from istota.webui import secret_links
from tests.support.skill_cli import run_skill_main
from tests.test_relics_shares import share

PAGE = "<!doctype html><title>Trip</title><h1>Słowa</h1>"


@pytest.fixture
def config(make_config, tmp_path, monkeypatch):
    (tmp_path / "state").mkdir()
    cfg = make_config(
        db_path=tmp_path / "state" / "istota.db", workspace_mount_path=None,
        workspace_path=tmp_path / "workspace",
        users={"alice": UserConfig(), "bob": UserConfig()}, admin_users={"admin"},
        web=WebConfig(enabled=True), site=SiteConfig(hostname="istota.example.com"),
    )
    db.init_db(cfg.db_path)
    (cfg.workspace_path / "Users" / "alice" / "pages").mkdir(parents=True)
    (tmp_path / "deferred").mkdir()
    monkeypatch.setattr("istota.config.load_config", lambda *args, **kwargs: cfg)
    for name in ("ISTOTA_WITHHELD_SCOPES", "NEXTCLOUD_MOUNT_PATH", "ISTOTA_CONVERSATION_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ISTOTA_USER_ID", "alice")
    monkeypatch.setenv("ISTOTA_WORKSPACE_PATH", str(cfg.workspace_path))
    monkeypatch.setenv("ISTOTA_DEFERRED_DIR", str(tmp_path / "deferred"))
    monkeypatch.setenv("ISTOTA_DB_PATH", str(cfg.db_path))
    monkeypatch.setenv("ISTOTA_TASK_ID", str(_task(cfg)))
    return cfg


def _task(cfg, source_type="web", *, guest=False, author=None, **columns):
    """A task of alice's. ``author`` is somebody else who wrote what it answers."""
    with db.get_db(cfg.db_path) as conn:
        columns.setdefault("user_id", "alice")
        task_id = db.create_task(conn, prompt="make a page", source_type=source_type, **columns)
        if guest:
            conn.execute("UPDATE tasks SET guest_participant_id = 7 WHERE id = ?", (task_id,))
        if author:
            token = db.create_web_chat_room(conn, "alice", "mail").token
            db.add_message(conn, token, role="user", body="hi", origin_surface="web",
                           task_id=task_id, author_label=author)
    return task_id


def _room(cfg, *, incognito=False, member=None):
    with db.get_db(cfg.db_path) as conn:
        token = db.create_web_chat_room(conn, "alice", "Family", incognito=incognito).token
        if member:
            db.add_room_member(conn, token, member)
    return token


def _page(cfg, text=PAGE, name="trip.html"):
    path = cfg.workspace_path / "Users" / "alice" / "pages" / name
    path.write_bytes(text if isinstance(text, bytes) else text.encode())
    return path


def _run(*argv):
    result = run_skill_main(skill.main, [str(part) for part in argv])
    assert (result.exit_code == 0) == (result.envelope.get("status") == "ok"), result.stdout
    return result.envelope


def _save(path, name="trip", title="Trip"):
    return _run("save", path, "--name", name, "--title", title)


def _made(cfg, slug="trip", user="alice"):
    return store.save(cfg.db_path, user, slug=slug, title=slug.title(), source_path=f"pages/{slug}.html",
                      content=PAGE.encode(), max_per_user=50)


# --- who may -----------------------------------------------------------------


def _shared_subtask(cfg):
    return _task(cfg, "subtask", conversation_token=_room(cfg, member="bob"))


REFUSED = {
    "a guest's turn": lambda cfg: _task(cfg, guest=True),
    "a correspondent's turn": lambda cfg: _task(cfg, author="someone@elsewhere.example"),
    "a subtask of a correspondent's turn": lambda cfg: _task(
        cfg, "subtask", parent_task_id=_task(cfg, author="someone@elsewhere.example")),
    "a task nobody asked in a shared room": _shared_subtask,
    "a turn in an incognito room": lambda cfg: _task(cfg, conversation_token=_room(cfg, incognito=True)),
    "another user's task": lambda cfg: _task(cfg, user_id="bob"),
    "a text message": lambda cfg: _task(cfg, "sms", conversation_token=sms_conversation_token("alice")),
    "a task that is not there": lambda cfg: 4242,
}


@pytest.mark.parametrize("verb", ["save", "list", "link", "share", "unshare", "remove"])
@pytest.mark.parametrize("turn", REFUSED)
def test_a_turn_that_is_not_the_owners_is_refused(config, monkeypatch, verb, turn):
    relic = _made(config)
    path = _page(config, PAGE + "changed")
    monkeypatch.setenv("ISTOTA_TASK_ID", str(REFUSED[turn](config)))
    argv = {"save": ("save", path, "--name", "trip", "--title", "New"),
            "list": ("list",)}.get(verb, (verb, "trip"))
    answer = _run(*argv)
    assert answer["reason"] == "not_allowed_here"
    assert _sent(config) == [] and _links(config) == []
    assert relic.id not in str(answer)
    assert store.list_for_user(config.db_path, "alice") == [relic]


@pytest.mark.parametrize("missing", ["ISTOTA_TASK_ID", "ISTOTA_DB_PATH"])
def test_nothing_runs_when_the_task_cannot_be_read(config, monkeypatch, missing):
    _made(config)
    monkeypatch.delenv(missing)
    assert _run("list")["reason"] == "not_allowed_here"


def test_what_the_task_started_with_can_only_narrow(config, monkeypatch):
    monkeypatch.setenv("ISTOTA_WITHHELD_SCOPES", "files,memory")
    assert _run("list")["reason"] == "not_allowed_here"


def test_a_user_who_widened_their_correspondents_does_not_let_them_in(config, monkeypatch):
    with db.get_db(config.db_path) as conn:
        conn.execute("INSERT INTO user_profiles (user_id, correspondent_scopes) VALUES ('alice', '[\"relics\"]')")
    monkeypatch.setenv("ISTOTA_TASK_ID", str(_task(config, author="someone@elsewhere.example")))
    assert _run("list")["reason"] == "not_allowed_here"


def test_a_user_can_let_their_own_texts_in(config, monkeypatch, tmp_path):
    with db.get_db(config.db_path) as conn:
        conn.execute("INSERT INTO user_profiles (user_id, weak_turn_scopes) VALUES ('alice', '[\"relics\"]')")
    monkeypatch.setenv("ISTOTA_TASK_ID", str(REFUSED["a text message"](config)))
    # What the proxy says of such a turn: no workspace, so the page is in its own directory.
    monkeypatch.setenv("ISTOTA_WITHHELD_SCOPES", "files,memory,email")
    page = tmp_path / "deferred" / "trip.html"
    page.write_text(PAGE)
    assert _save(page)["status"] == "ok"
    assert _save(_page(config))["reason"] == "host_path_refused"


def test_a_members_own_turn_in_a_shared_room_may(config, monkeypatch):
    monkeypatch.setenv("ISTOTA_TASK_ID", str(_task(config, conversation_token=_room(config, member="bob"))))
    assert _save(_page(config))["status"] == "ok"


def _job(cfg, **columns):
    names = ["user_id", "name", "cron_expression", "prompt", *columns]
    with db.get_db(cfg.db_path) as conn:
        return conn.execute(
            f"INSERT INTO scheduled_jobs ({', '.join(names)}) VALUES ({', '.join('?' * len(names))})",
            ("alice", "spending", "0 7 * * *", "refresh the page", *columns.values()),
        ).lastrowid


def test_the_owners_scheduled_job_keeps_a_page_current(config, monkeypatch):
    first = _made(config)
    task_id = _task(config, "scheduled", scheduled_job_id=_job(config))
    monkeypatch.setenv("ISTOTA_TASK_ID", str(task_id))
    index = load_skill_index(config.skills_dir, bundled_dir=config.bundled_skills_dir)
    with db.get_db(config.db_path) as conn:
        reach = room_scopes.reach_for_task(conn, db.get_task(conn, task_id), skill_index=index)
    # Limited to approved hosts, which costs it other skills and not this one.
    assert reach.egress_hosts == frozenset() and "browse" in reach.withheld and "relics" not in reach.withheld
    monkeypatch.setenv("ISTOTA_WITHHELD_SCOPES", ",".join(reach.withheld))

    answer = _save(_page(config, PAGE + "<p>today"))

    assert answer["replaced"] is True and answer["address"].endswith(f"/{first.id}/")


def test_a_job_that_answers_a_strangers_mail_may_not(config, monkeypatch):
    job = _job(config, precheck="istota-skill email watch --account work", send_mail="policy")
    trigger = '{"kind": "imap", "account": "work", "folder": "INBOX", "uidvalidity": 7, "uid": 42}'
    monkeypatch.setenv("ISTOTA_TASK_ID", str(_task(config, "scheduled", scheduled_job_id=job, trigger_key=trigger)))
    assert _run("list")["reason"] == "not_allowed_here"


@pytest.mark.parametrize("change", [
    {"relics": RelicsConfig(enabled=False)}, {"web": WebConfig(enabled=False)}, {"site": SiteConfig(hostname="")},
])
def test_it_is_neither_offered_nor_run_where_a_relic_would_not_open(config, change):
    _made(config)
    index = load_skill_index(config.skills_dir, bundled_dir=config.bundled_skills_dir)
    assert "relics" not in effective_disabled_skills(config, "alice", index)
    for name, value in change.items():
        setattr(config, name, value)
    assert "relics" in effective_disabled_skills(config, "alice", index)
    for argv in (("list",), ("link", "trip"), ("remove", "trip"), ("save", _page(config), "--name", "trip", "--title", "New")):
        assert _run(*argv)["reason"] == "not_available"
    assert [relic.title for relic in store.list_for_user(config.db_path, "alice")] == ["Trip"]


def test_an_incognito_room_is_not_offered_it():
    assert "relics" in room_scopes.INCOGNITO_DISABLED_SKILLS


# --- save --------------------------------------------------------------------


def test_a_saved_page_has_an_address(config):
    answer = _save(_page(config))
    [relic] = store.list_for_user(config.db_path, "alice")
    assert answer == {
        "status": "ok", "name": "trip", "title": "Trip", "replaced": False,
        "address": f"https://istota.example.com/istota/relics/{relic.id}/",
    }
    assert store.read_document(config.db_path, relic.id) == PAGE.encode()
    assert (relic.user_id, relic.source_path) == ("alice", "pages/trip.html")


def test_the_same_name_replaces_the_page_and_keeps_what_was_saved(config):
    first = _save(_page(config))
    [relic] = store.list_for_user(config.db_path, "alice")
    store.merge_data(config.db_path, "alice", relic.id, store.DataChange(set={"score": "3"}))
    second = _save(_page(config, PAGE + "more"), title="Trip 2")
    assert (second["address"], second["replaced"], second["title"]) == (first["address"], True, "Trip 2")
    assert store.read_data(config.db_path, "alice", relic.id) == {"score": "3"}


@pytest.mark.parametrize("text, reason", [
    ("# A trip\n\n<b>bold</b>", "not_html"),
    ("", "not_html"),
    (b"<!doctype html>\xff", "not_utf8"),
    (b"<p>" + b"a" * store.MAX_FILE_BYTES, "too_large"),
    ('<!doctype html><img src="https://example.org/a.png">', "will_not_load"),
])
def test_a_refused_file_leaves_the_former_version(config, text, reason):
    relic = _made(config)
    assert _save(_page(config, text))["reason"] == reason
    assert store.list_for_user(config.db_path, "alice") == [relic]
    assert store.read_document(config.db_path, relic.id) == PAGE.encode()


@pytest.mark.parametrize("name, title", [("My Trip", "Trip"), ("../trip", "Trip"), ("trip", "  ")])
def test_a_bad_name_is_refused(config, name, title):
    assert _save(_page(config), name, title)["reason"] == "bad_name"


def test_one_more_than_the_limit_is_refused(config):
    config.relics.max_per_user = 1
    _made(config)
    answer = _save(_page(config), name="other")
    assert answer["reason"] == "too_many" and "1" in answer["error"]
    assert _save(_page(config))["status"] == "ok"


def test_what_will_not_load_is_listed(config):
    answer = _save(_page(config, """<!doctype html>
        <link rel="preconnect" href="https://fonts.example.org">
        <script>const peer = new RTCPeerConnection();</script>"""))
    assert answer["reason"] == "will_not_load"
    assert answer["found"] == [
        "<link rel> preconnect", "<link href> https://fonts.example.org", "<script> RTCPeerConnection",
    ]
    assert store.list_for_user(config.db_path, "alice") == []


def test_a_long_list_is_cut_and_counted(config):
    text = "<!doctype html>" + "".join(f'<img src="{n}.png">' for n in range(check.MAX_LISTED + 7))
    answer = _save(_page(config, text))
    assert len(answer["found"]) == check.MAX_LISTED and answer["more"] == 7


def test_a_file_that_takes_too_long_to_check_is_refused(config, monkeypatch):
    monkeypatch.setattr(check, "TIMEOUT_SECONDS", 2)
    started = time.monotonic()
    answer = _save(_page(config, "<!doctype html>" + "<a " * 200_000))
    assert answer["reason"] == "too_complex"
    assert time.monotonic() - started < 10
    assert store.list_for_user(config.db_path, "alice") == []


def test_a_check_left_behind_ends_itself():
    child = subprocess.run(check._command(1), input=b"<a " * 200_000, capture_output=True, timeout=30)
    assert child.returncode == -signal.SIGALRM


def test_a_check_that_breaks_saves_nothing(config, monkeypatch):
    monkeypatch.setattr(check, "_command", lambda timeout: ["/nonexistent"])
    assert _save(_page(config))["reason"] == "check_failed"
    assert store.list_for_user(config.db_path, "alice") == []


# --- the path ----------------------------------------------------------------


def test_only_the_users_own_files_can_be_saved(config, tmp_path):
    others = config.workspace_path / "Users" / "bob" / "x.html"
    others.parent.mkdir()
    others.write_text(PAGE)
    link = config.workspace_path / "Users" / "alice" / "link.html"
    link.symlink_to(others)
    secret = tmp_path / "state" / "secret.html"
    secret.write_text(PAGE)
    for path in (others, link, secret, config.workspace_path / "Users/alice/../bob/x.html"):
        assert _save(path)["reason"] == "host_path_refused"
    assert _save(link.parent / "pages")["reason"] == "not_a_file"
    assert store.list_for_user(config.db_path, "alice") == []


@pytest.mark.parametrize("swapped", ["file", "folder"])
def test_a_path_swapped_after_it_was_checked_is_not_followed(config, tmp_path, monkeypatch, swapped):
    path = _page(config)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "trip.html").write_text("<p>secret")
    real = skill.parse_and_resolve

    def swap(parser, argv):
        args = real(parser, argv)
        if swapped == "file":
            path.unlink()
            path.symlink_to(elsewhere / "trip.html")
        else:
            path.parent.rename(tmp_path / "moved")
            path.parent.symlink_to(elsewhere)
        return args

    monkeypatch.setattr(skill, "parse_and_resolve", swap)
    assert _save(path)["reason"] == "not_a_file"
    assert store.list_for_user(config.db_path, "alice") == []


def test_a_pipe_is_not_waited_for(config):
    path = config.workspace_path / "Users" / "alice" / "pipe.html"
    os.mkfifo(path)
    assert _save(path)["reason"] == "not_a_file"


# --- list and remove ---------------------------------------------------------


def test_the_list_has_the_users_own_relics(config):
    relic = _made(config)
    _made(config, "other", user="bob")
    assert _run("list") == {"status": "ok", "relics": [{
        "name": "trip", "title": "Trip", "saved": relic.updated_at,
        "address": f"https://istota.example.com/istota/relics/{relic.id}/",
    }]}


def test_the_list_says_which_need_saving_again(config):
    relic = _made(config)
    (store.relics_dir(config.db_path) / f"{relic.id}.html").unlink()
    [listed] = _run("list")["relics"]
    assert listed["save_again_from"] == "pages/trip.html"


def test_a_removed_relic_is_gone(config):
    relic, kept = _made(config), _made(config, "other")
    assert _run("remove", "trip") == {"status": "ok", "removed": "trip"}
    assert store.list_for_user(config.db_path, "alice") == [kept]
    assert store.read_document(config.db_path, relic.id) is None


def test_only_ones_own_can_be_removed(config):
    theirs = _made(config, "theirs", user="bob")
    assert _run("remove", "theirs")["reason"] == "not_found"
    assert store.list_for_user(config.db_path, "bob") == [theirs]


# --- a link that opens one on a device -----------------------------------------


def _links(cfg):
    with db.get_db(cfg.db_path) as conn:
        return [dict(row) for row in conn.execute("SELECT * FROM secret_links ORDER BY id")]


def _sent(cfg):
    """The host's queued messages, which are where a link goes and the only place it is."""
    with db.get_db(cfg.db_path) as conn:
        return [row["service_body"] for row in conn.execute(
            "SELECT service_body FROM whatsapp_skill_requests WHERE kind = 'secret_link' ORDER BY id")]


@pytest.fixture
def asking(config, monkeypatch):
    """alice's own running turn in her own web room."""
    task_id = _task(config, conversation_token=_room(config))
    with db.get_db(config.db_path) as conn:
        conn.execute("UPDATE tasks SET status = 'running' WHERE id = ?", (task_id,))
    monkeypatch.setenv("ISTOTA_TASK_ID", str(task_id))
    return config


def test_the_link_goes_to_the_user_and_not_to_the_agent(asking):
    relic = _made(asking)
    answer = _run("link", "trip")
    [message], [link] = _sent(asking), _links(asking)
    [address] = re.findall(r"https://istota\.example\.com/istota/secret\?token=([\w-]{40,})", message)
    assert "“Trip”" in message
    assert set(answer) == {"status", "name", "expires_at", "delivered_to"}
    assert (answer["status"], answer["name"], answer["delivered_to"]) == ("ok", "trip", "web")
    assert address not in str(answer) and "/secret" not in str(answer)
    assert (link["intent"], link["user_id"], link["used_at"]) == ("relic_device", "alice", None)
    peeked = secret_links.peek(asking.db_path, address)
    assert peeked.params["relic_id"] == relic.id
    assert store.list_devices(asking.db_path, "alice", relic.id) == []


def test_a_title_cannot_dress_the_message_up(asking):
    store.save(asking.db_path, "alice", slug="trip", title="Trip\u202e\u200b", source_path="x", content=b"x",
               max_per_user=50)
    _run("link", "trip")
    assert "\u202e" not in _sent(asking)[0] and "\u200b" not in _sent(asking)[0]


def test_a_task_sends_one_link_for_each_relic(asking):
    _made(asking)
    _made(asking, "other")
    assert _run("link", "trip")["status"] == "ok"
    assert _run("link", "trip")["reason"] == "link_already_sent"
    assert _run("link", "other")["status"] == "ok"
    assert len(_sent(asking)) == 2


def test_only_ones_own_relic_gets_a_link(asking):
    _made(asking, "theirs", user="bob")
    assert _run("link", "theirs")["reason"] == "not_found"
    assert _sent(asking) == []


def test_a_scheduled_job_sends_none(asking, monkeypatch):
    _made(asking)
    task_id = _task(asking, "scheduled", scheduled_job_id=_job(asking))
    with db.get_db(asking.db_path) as conn:
        conn.execute("UPDATE tasks SET status = 'running' WHERE id = ?", (task_id,))
    monkeypatch.setenv("ISTOTA_TASK_ID", str(task_id))
    assert _run("list")["status"] == "ok"
    assert _run("link", "trip")["reason"] == "scheduled_turn"
    assert _links(asking) == []


def test_no_link_is_sent_for_a_page_ten_devices_open(asking):
    relic = _made(asking)
    for _ in range(store.MAX_DEVICES):
        with db.get_db(asking.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            store.allow_device(conn, "alice", relic.id, "x")
    assert _run("link", "trip")["reason"] == "too_many_devices"
    assert _links(asking) == []


def test_a_message_that_cannot_be_queued_leaves_no_link(asking, monkeypatch):
    _made(asking)

    def broken(*args, **kwargs):
        raise RuntimeError("istota/secret?token=abc")

    monkeypatch.setattr("istota.rooms.private_replies.enqueue_secret_link", broken)
    answer = _run("link", "trip")
    assert answer["reason"] == "internal_error" and "token" not in str(answer)
    assert _links(asking) == []


def test_no_answer_has_a_device_s_cookie_or_key(asking):
    relic = _made(asking)
    with db.get_db(asking.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        cookie = store.allow_device(conn, "alice", relic.id, "Safari on iPhone")
    key = store.launch_key(cookie)
    seen = str([_run("list"), _run("link", "trip"), _save(_page(asking)), _run("remove", "trip")])
    assert cookie not in seen and key not in seen


# --- sharing -----------------------------------------------------------------


@pytest.fixture
def key(monkeypatch):
    monkeypatch.setenv("ISTOTA_SECRET_KEY", "a" * 64)


def _shared(cfg, relic, content=PAGE, **how):
    return share(cfg.db_path, relic, content=content.encode(), **how)[1]


def _as_a_task_runs_it(cfg, monkeypatch):
    """Give this process the environment the skill proxy starts the program with, and return what the model has."""
    task_id = int(os.environ["ISTOTA_TASK_ID"])
    with db.get_db(cfg.db_path) as conn:
        task = db.get_task(conn, task_id)
    temp, control = cfg.temp_dir / "alice", cfg.temp_dir / ".control" / "alice" / f"task_{task_id}"
    temp.mkdir(parents=True, exist_ok=True)
    control.mkdir(parents=True, exist_ok=True)
    runtime = task_env.build_task_runtime(
        cfg, task, user_temp_dir=temp, control_dir=control, task_attempt=1, selected_skills=[],
        skill_index=load_skill_index(Path("/nonexistent-operator-skills")), is_admin=False,
        user_resources=[], user_config=None, site_rules=SiteRules(),
    )
    proxy = runtime.proxy_ctx
    given = dict(proxy.base_env)
    for name in proxy.skill_credential_map.get("relics", set()):
        if name in proxy.credential_env:
            given[name] = proxy.credential_env[name]
    for name in set(os.environ) - set(given) - {"PYTEST_CURRENT_TEST"}:
        monkeypatch.delenv(name)
    for name, value in given.items():
        monkeypatch.setenv(name, value)
    return {**runtime.env, **runtime.sandbox_env}


def _scheduled(cfg, monkeypatch):
    task_id = _task(cfg, "scheduled", scheduled_job_id=_job(cfg))
    with db.get_db(cfg.db_path) as conn:
        conn.execute("UPDATE tasks SET status = 'running' WHERE id = ?", (task_id,))
    monkeypatch.setenv("ISTOTA_TASK_ID", str(task_id))


def test_sharing_from_a_task_shares_nothing(asking, key):
    relic = _made(asking)
    answer = _run("share", "trip")
    [message], [link] = _sent(asking), _links(asking)
    [token] = re.findall(r"https://istota\.example\.com/istota/secret\?token=([\w-]{40,})", message)
    assert "“Trip”" in message and "Nothing is shared until you do" in message
    assert (answer["status"], answer["shared"], answer["delivered_to"]) == ("ok", False, "web")
    assert token not in str(answer) and "/secret" not in str(answer) and "/r/" not in str(answer)
    assert (link["intent"], link["user_id"], link["used_at"]) == ("relic_share", "alice", None)
    params = secret_links.peek(asking.db_path, token).params
    assert (params["relic_id"], params["digest"]) == (relic.id, relic.digest)
    assert store.share_of(asking.db_path, "alice", relic.id) is None
    assert "shared" not in _run("list")["relics"][0]


def test_the_link_is_made_for_the_bytes_on_disk(asking):
    """After a crash the row's digest can be behind its file."""
    relic = _made(asking)
    (store.relics_dir(asking.db_path) / f"{relic.id}.html").write_bytes(b"<p>new</p>")
    _run("share", "trip")
    [link] = _links(asking)
    assert hashlib.sha256(b"<p>new</p>").hexdigest() in link["params"]


def test_a_task_sends_one_link_to_share_and_one_to_open(asking):
    _made(asking)
    assert _run("share", "trip")["status"] == "ok"
    assert _run("share", "trip")["reason"] == "link_already_sent"
    assert _run("link", "trip")["status"] == "ok"


def test_a_page_with_no_file_is_not_offered(asking):
    relic = _made(asking)
    store.delete_files(asking.db_path, relic.id)
    assert _run("share", "trip")["reason"] == "file_missing"
    assert _links(asking) == []


def test_a_version_saved_since_may_be_offered_too(asking):
    _made(asking)
    assert _run("share", "trip")["status"] == "ok"
    for text, said in (("<p>2</p>", "ok"), ("<p>3</p>", "ok"), ("<p>4</p>", "too_many_links")):
        store.save(asking.db_path, "alice", slug="trip", title="Trip", source_path="x", content=text.encode(),
                   max_per_user=50)
        answer = _run("share", "trip")
        assert (answer.get("reason") or answer["status"]) == said
    assert len(_sent(asking)) == 3


def test_the_address_is_read_on_the_user_s_own_turn(asking, key, monkeypatch):
    relic = _made(asking)
    token = _shared(asking, relic)
    model = _as_a_task_runs_it(asking, monkeypatch)
    assert "ISTOTA_SECRET_KEY" not in os.environ and token not in str(model)
    [listed] = _run("list")["relics"]
    assert listed["shared"].pop("address") == f"https://istota.example.com/r/{token}"
    assert listed["shared"].pop("until") > relic.created_at
    assert listed["shared"] == {"versions": "one", "public_link": True}
    store.save(asking.db_path, "alice", slug="trip", title="Trip", source_path="x", content=b"<p>new</p>",
               max_per_user=50)
    assert "older" in _run("list")["relics"][0]["shared"]["note"]
    monkeypatch.setenv("ISTOTA_SECRET_KEY", "a" * 64)
    _shared(asking, relic, "<p>new</p>", follows=True, days=None)
    shared = _run("list")["relics"][0]["shared"]
    assert (shared["versions"], shared["until"]) == ("this and later", "it is stopped")
    assert "note" not in shared


def test_an_address_the_task_was_not_given_is_said_to_be_missing(asking, key, monkeypatch):
    """The user shared it after this task began."""
    relic = _made(asking)
    _as_a_task_runs_it(asking, monkeypatch)
    monkeypatch.setenv("ISTOTA_SECRET_KEY", "a" * 64)
    _shared(asking, relic)
    shared = _run("list")["relics"][0]["shared"]
    assert "address" not in shared and "next message" in shared["address_missing"]


def test_a_scheduled_job_neither_shares_nor_reads_the_address(asking, key, monkeypatch):
    relic = _made(asking)
    token = _shared(asking, relic)
    _scheduled(asking, monkeypatch)
    _as_a_task_runs_it(asking, monkeypatch)
    assert "RELICS_SHARE_TOKENS" not in os.environ
    answer = _run("list")
    assert answer["relics"][0]["shared"]["versions"] == "one"
    assert token not in str(answer) and "/r/" not in str(answer)
    assert _run("share", "trip")["reason"] == "scheduled_turn"
    assert _links(asking) == []


def test_stopping_needs_no_approval(asking, key):
    relic = _made(asking)
    token = _shared(asking, relic)
    assert _run("unshare", "trip") == {"status": "ok", "name": "trip", "shared": False}
    assert store.share_for_token(asking.db_path, token) is None
    assert _run("unshare", "trip")["reason"] == "not_shared"
    assert _sent(asking) == []


def test_somebody_else_s_relic_is_neither_shared_nor_stopped(asking, key):
    theirs = _made(asking, "theirs", user="bob")
    token = _shared(asking, theirs)
    for verb in ("share", "unshare"):
        assert _run(verb, "theirs")["reason"] == "not_found"
    assert store.share_for_token(asking.db_path, token) is not None
    assert _links(asking) == [] and token not in str(_run("list"))


# --- sharing with people -----------------------------------------------------


BOB, FAMILY = store.Reader("user", "bob"), store.Reader("group", "family")


@pytest.fixture
def people(asking, key):
    """Bob and the family, which both are in, and Carol, who is another member."""
    asking.users["alice"].display_name = "Alice"
    asking.users["bob"].display_name = "Bob Karlsson"
    asking.users["carol"] = UserConfig(display_name="Carol")
    for user in asking.users:
        user_profiles.ensure_profile(asking.db_path, user)
    with db.get_db(asking.db_path) as conn:
        db.create_group(conn, "family", kind="group", display_name="Family", created_by="alice")
        for user in ("alice", "bob"):
            db.add_group_member(conn, "family", user, added_by="alice")
    return asking


def _with(cfg, relic, *readers, by_link=False, together=False, content=PAGE):
    return share(cfg.db_path, relic, content=content.encode(), readers=readers, by_link=by_link, together=together)[0]


def _held(cfg):
    held = store.share_of(cfg.db_path, "alice", store.list_for_user(cfg.db_path, "alice")[0].id)
    return held and set(held.readers)


def _params(cfg):
    return [json.loads(link["params"]) for link in _links(cfg)]


def test_naming_people_shares_nothing_and_sends_whom_was_named(people, monkeypatch):
    relic = _made(people)
    model = _as_a_task_runs_it(people, monkeypatch)
    assert "ISTOTA_SECRET_KEY" not in os.environ
    answer = _run("share", "trip", "--with", "BOB karlsson", "--with", "family", "--with", "user:bob")
    assert (answer["status"], answer["shared"], answer["with"]) == ("ok", False, ["Bob Karlsson", "Family"])
    [params] = _params(people)
    assert params["readers"] == [["user", "bob"], ["group", "family"]]
    assert (params["relic_id"], params["digest"]) == (relic.id, relic.digest)
    assert "Nothing is shared until you do" in _sent(people)[0]
    assert store.share_of(people.db_path, "alice", relic.id) is None
    assert "/secret" not in str(answer) and model


def test_without_a_name_the_link_proposes_the_public_one(people):
    _made(people)
    assert "with" not in _run("share", "trip")
    assert "readers" not in _params(people)[0]


@pytest.mark.parametrize("names, reason, named", [
    (["erin"], "unknown_recipient", "erin"), (["bob", ""], "unknown_recipient", ""),
    ([""], "unknown_recipient", ""),
    (["Alice"], "not_needed", "Alice"), (["bob", "ALICE"], "not_needed", "ALICE"),
    (["bob"], "ambiguous", "bob"),
])
@pytest.mark.parametrize("verb", ["share", "unshare"])
def test_a_name_that_is_not_one_person_or_group_does_nothing(people, verb, names, reason, named):
    relic = _made(people)
    if reason == "ambiguous":
        people.users["carol"].display_name = "Bob"
    if verb == "unshare":
        _with(people, relic, BOB, FAMILY, store.Reader("user", "carol"))
        reason = "unknown_recipient" if reason == "not_needed" else reason
    before = _held(people)
    answer = _run(verb, "trip", *(part for name in names for part in ("--with", name)))
    assert (answer["reason"], answer["name"]) == (reason, named)
    assert _links(people) == [] and _held(people) == before
    if reason == "ambiguous":
        assert answer["candidates"] == [
            {"with": "user:bob", "name": "Bob Karlsson"}, {"with": "user:carol", "name": "Bob (carol)"},
        ]
        assert _run(verb, "trip", "--with", "user:carol")["status"] == "ok"
    else:
        # Nobody the user did not name is told of.
        said = json.dumps({**answer, "name": ""})
        assert "Carol" not in said and "Karlsson" not in said and "Family" not in said


def test_another_choice_of_people_is_another_link(people):
    _made(people)
    for argv, said in (
        ((), "ok"), (("--with", "bob"), "ok"), (("--with", "bob", "--with", "family"), "ok"),
        (("--with", "family", "--with", "Bob Karlsson"), "link_already_sent"), ((), "link_already_sent"),
        (("--with", "carol"), "too_many_links"),
    ):
        answer = _run("share", "trip", *argv)
        assert (answer.get("reason") or answer["status"]) == said


def test_no_link_is_sent_for_more_people_than_a_share_takes(people, monkeypatch):
    relic = _made(people)
    _with(people, relic, BOB)
    monkeypatch.setattr(store, "MAX_READERS", 1)
    assert _run("share", "trip", "--with", "carol")["reason"] == "too_many_readers"
    assert _links(people) == []
    # Whoever has it already counts once.
    assert _run("share", "trip", "--with", "bob")["status"] == "ok"


def test_a_scheduled_job_names_nobody_either(people, monkeypatch):
    _made(people)
    _scheduled(people, monkeypatch)
    assert _run("share", "trip", "--with", "erin")["reason"] == "scheduled_turn"
    assert _links(people) == []


def test_taking_somebody_out_needs_no_approval(people, monkeypatch):
    relic = _made(people)
    made = _with(people, relic, BOB, store.Reader("user", "carol"), together=True)
    _as_a_task_runs_it(people, monkeypatch)
    answer = _run("unshare", "trip", "--with", "bob karlsson")
    assert answer == {"status": "ok", "name": "trip", "shared": True, "removed": ["Bob Karlsson"],
                      "with": ["Carol"], "public_link": False}
    held = store.share_of(people.db_path, "alice", relic.id)
    assert (held.id, held.readers, held.together) == (made.id, (store.Reader("user", "carol"),), True)
    assert _sent(people) == []


def test_taking_the_last_one_out_ends_a_share_with_no_link(people):
    relic = _made(people)
    _with(people, relic, BOB, FAMILY)
    copies = list(store.relics_dir(people.db_path).glob("*.shared.html"))
    assert copies
    answer = _run("unshare", "trip", "--with", "bob", "--with", "family")
    assert (answer["shared"], answer["with"]) == (False, [])
    assert store.share_of(people.db_path, "alice", relic.id) is None
    assert [path for path in copies if path.exists()] == []


def test_the_link_stays_when_the_last_one_is_out(people):
    relic = _made(people)
    token = _shared(people, relic, readers=(BOB,), together=True)
    answer = _run("unshare", "trip", "--with", "bob")
    assert (answer["shared"], answer["with"], answer["public_link"]) == (True, [], True)
    held = store.share_for_token(people.db_path, token)
    assert held is not None and not held.together


def test_somebody_a_group_lets_in_is_said_to_be_in_still(people):
    relic = _made(people)
    _with(people, relic, BOB, FAMILY)
    answer = _run("unshare", "trip", "--with", "bob")
    assert (answer["removed"], answer["still_in_a_group"]) == (["Bob Karlsson"], ["Bob Karlsson"])
    assert store.share_for_reader(people.db_path, relic.id, "bob") is not None


def test_nobody_is_taken_out_of_a_relic_that_is_not_shared(people):
    _made(people)
    assert _run("unshare", "trip", "--with", "bob")["reason"] == "not_shared"


def test_a_name_beside_none_takes_nobody_out(people):
    """A share with others in it, so that ending it all would show."""
    relic = _made(people)
    _with(people, relic, FAMILY)
    assert _run("unshare", "trip", "--with", "bob")["reason"] == "unknown_recipient"
    assert _held(people) == {FAMILY}


def test_the_list_says_whom_it_is_shared_with(people, monkeypatch):
    relic = _made(people)
    _with(people, relic, BOB, FAMILY, together=True)
    _as_a_task_runs_it(people, monkeypatch)
    [listed] = _run("list")["relics"]
    listed["shared"].pop("until")
    assert listed["shared"] == {"versions": "one", "public_link": False, "with": ["Bob Karlsson", "Family"],
                                "entries": "together"}
    assert "/r/" not in str(listed)


def test_the_list_has_the_address_beside_the_people(people, monkeypatch):
    relic = _made(people)
    token = _shared(people, relic, readers=(BOB,))
    _as_a_task_runs_it(people, monkeypatch)
    shared = _run("list")["relics"][0]["shared"]
    assert shared["address"].endswith(f"/r/{token}")
    assert (shared["with"], shared["entries"], shared["public_link"]) == (["Bob Karlsson"], "kept apart", True)


def test_a_group_that_lets_nobody_in_is_listed_apart(people):
    relic = _made(people)
    _with(people, relic, BOB, FAMILY)
    with db.get_db(people.db_path) as conn:
        assert db.archive_group(conn, "family")
    shared = _run("list")["relics"][0]["shared"]
    assert shared["with"] == ["Bob Karlsson"] and shared["no_access"] == ["Family: the group is archived"]


@pytest.mark.parametrize("by_link", [False, True])
def test_a_newer_version_is_not_offered_to_the_public_by_mistake(people, by_link):
    """With no link on, `relics share` alone would propose one."""
    relic = _made(people)
    _with(people, relic, BOB, by_link=by_link)
    store.save(people.db_path, "alice", slug="trip", title="Trip", source_path="x", content=b"<p>new</p>",
               max_per_user=50)
    note = _run("list")["relics"][0]["shared"]["note"]
    assert "older" in note and ("--with" in note) is not by_link


def test_the_address_of_a_link_turned_off_and_on_is_not_the_old_one(people, monkeypatch):
    relic = _made(people)
    _shared(people, relic, readers=(BOB,))
    _as_a_task_runs_it(people, monkeypatch)
    monkeypatch.setenv("ISTOTA_SECRET_KEY", "a" * 64)
    _with(people, relic, BOB)
    assert "address" not in str(_run("list")["relics"][0]["shared"])
    _shared(people, relic, readers=(BOB,))
    shared = _run("list")["relics"][0]["shared"]
    assert "address" not in shared and "address_missing" in shared


# --- the skill's text --------------------------------------------------------


def test_the_text_names_only_what_the_program_has():
    text = (Path(skill.__file__).parent / "skill.md").read_text()
    verbs = set(re.findall(r"istota-skill relics ([a-z]+)", text))
    assert verbs == {"starter", "save", "list", "link", "share", "unshare", "remove"}


def test_the_text_says_how_to_share_with_people():
    text = (Path(skill.__file__).parent / "skill.md").read_text()
    assert "relics share trip-plan --with" in text and "relics unshare trip-plan --with" in text
    assert "is never shared" not in text


def test_the_starter_is_a_page_that_saves(config, capsys):
    skill.main(["starter"])
    page = capsys.readouterr().out
    assert page.startswith("<!doctype html>")
    assert _run("save", _page(config, page), "--name", "trip", "--title", "Trip")["status"] == "ok"


def test_the_starter_has_every_class_and_colour_the_text_names():
    text = (Path(skill.__file__).parent / "skill.md").read_text()
    [building] = re.findall(r"## Building it\n(.*?)\nA game", text, re.S)
    style = document.STARTER.read_text()
    names = set(re.findall(r"`[a-z]*\.([a-z-]+)`", building))
    assert {"card", "wide", "stats", "primary", "check"} <= names
    assert [name for name in names if f".{name}" not in style] == []
    colours = set(re.findall(r"--[a-z]+(?:-\d)?", building))
    assert len(colours) >= 9 and [name for name in colours if f"{name}:" not in style] == []


def test_the_starter_has_each_colour_in_both_themes():
    light, dark = re.findall(r":root \{(.*?)\}", document.STARTER.read_text(), re.S)[:2]
    names = [set(re.findall(r"(--[a-z0-9-]+):", block)) for block in (light, dark)]
    assert names[0] - names[1] == {"--fill", "--on-fill"} and names[1] <= names[0]


def test_the_mock_s_relics_would_save():
    """They are what `web/vite-mock-api.ts` shows, so a page `save` refuses would preview something nobody can make."""
    folder = Path(__file__).parents[1] / "web" / "mock-relics"
    pages = sorted(folder.glob("*.html"))
    assert len(pages) >= 5
    for page in pages:
        assert document.is_html(page.read_text()) and document.unloadable_refs(page.read_text()) == [], page.name
