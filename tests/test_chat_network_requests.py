"""A job's declared network requests on the chat transport (#1336, step 2, Stage 4).

The card under a web-chat reply reads the same snapshot three ways, as a held draft's
card does: the `network_requests` key on `GET /chat/events` (the polling fallback), an
`event: network_requests` frame on `GET /chat/stream`, and `GET /chat/network-requests`
for a refresh after a decision. The read model itself is `egress.declared_requests_by_task`,
tested in `tests/test_egress_chat_card.py`; what is specific here is the HTTP boundary:
the key is always present, a failed read says so, the set is the session user's alone,
and the frame's budget drops job text rather than a card.
"""

import json
import sqlite3
from unittest.mock import patch

import pytest

from istota import db
from istota.cron_loader import CronJob, content_digest, sync_cron_jobs_to_db
from istota.rooms import egress
from tests.test_chat_room_stream import (
    _FakeRequest,
    _drain,
    _frame,
    _login,
    _make_config,
    _needs_web_deps,
    _patch_app,
)

try:
    from httpx import ASGITransport, AsyncClient
except ImportError:  # pragma: no cover - the module is skipped without web deps
    pass

HOST = "news.example.com"


@pytest.fixture
def config(tmp_path):
    return _make_config(tmp_path)


@pytest.fixture
async def client(config):
    app = _patch_app(config)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://example.com",
    ) as c:
        yield c


def _file_card(config, user="alice", *, prompt="check the news", jobs=None):
    """Jobs `user`'s own web task wrote into CRON.md, filed as declared by the sync.

    Both halves of the provenance join, the sync's digest on the rows and the task's
    on the task, so the read model puts each job's card under that task. `jobs` is the
    whole file, `(name, prompt)` pairs, since a sync drops a job the file leaves out.
    """
    jobs = jobs or [("probe", prompt)]
    digest = content_digest(f"{user}:{jobs!r}")
    file_jobs = [
        CronJob(name=name, cron="0 9 * * 1", prompt=text, egress=(HOST,))
        for name, text in jobs
    ]
    with db.get_db(config.db_path) as conn:
        sync_cron_jobs_to_db(conn, user, file_jobs, file_digest=digest)
        token = db.create_web_chat_room(conn, user, "general").token
        task_id = db.create_task(
            conn, "add a weekly job", user, source_type="web", conversation_token=token,
        )
        db.record_task_cron_md_digest(conn, task_id, digest)
    return task_id


def _deny_all(config, user="alice", subject="cron:probe"):
    with db.get_db(config.db_path) as conn:
        for entry in egress.open_declared(conn, user, subject):
            egress.dismiss_refused(conn, user, subject, entry)


@_needs_web_deps
class TestEventsSnapshot:
    async def test_the_key_is_always_present(self, client, config):
        cookies = await _login(client, "alice")
        resp = await client.get("/istota/api/chat/events", cookies=cookies)
        assert resp.status_code == 200
        body = resp.json()
        assert body["network_requests"] == []
        assert "network_requests_unavailable" not in body

    async def test_it_carries_the_card_for_the_task(self, client, config):
        task_id = _file_card(config)
        cookies = await _login(client, "alice")

        resp = await client.get("/istota/api/chat/events", cookies=cookies)

        [item] = resp.json()["network_requests"]
        assert item["task_id"] == task_id
        assert item["subject"] == "cron:probe"
        assert item["name"] == "probe"
        assert item["cron"] == "0 9 * * 1"
        assert item["next_run_at"]
        assert [r["entry"] for r in item["network"]["refused"]] == [HOST]
        assert item["network"]["job"]["prompt"] == "check the news"
        assert item.get("truncated") is not True

    async def test_the_deployment_ceiling_reaches_the_read(self, client, config):
        """The default ceiling is `public`, so a job's public access needs no approval;
        the read model's own default would say it does."""
        _file_card(config)
        cookies = await _login(client, "alice")

        resp = await client.get("/istota/api/chat/events", cookies=cookies)

        [item] = resp.json()["network_requests"]
        assert item["network"]["job"]["needs_approval"]["public"] is False

    async def test_a_failed_read_says_so_rather_than_dropping_the_key(self, client, config):
        """A client reading an absent key as "none" would clear the cards whenever the
        database was busy, and the read runs on the stream's 2s busy timeout."""
        import istota.webui.app as mod
        _file_card(config)
        cookies = await _login(client, "alice")

        with patch.object(mod, "_network_requests_snapshot") as snap:
            snap.side_effect = sqlite3.OperationalError("database is locked")
            resp = await client.get("/istota/api/chat/events", cookies=cookies)

        assert resp.status_code == 200
        assert resp.json()["network_requests"] == []
        assert resp.json()["network_requests_unavailable"] is True
        # The drafts half of the response is untouched by it.
        assert resp.json()["drafts"] == []
        assert "drafts_unavailable" not in resp.json()

    async def test_another_users_requests_never_appear(self, client, config):
        _file_card(config, "bob", prompt="bob's private job text")
        cookies = await _login(client, "alice")

        resp = await client.get("/istota/api/chat/events", cookies=cookies)

        assert resp.json()["network_requests"] == []
        assert "bob's private job text" not in resp.text

    async def test_a_decided_set_leaves_the_snapshot(self, client, config):
        _file_card(config)
        _deny_all(config)
        cookies = await _login(client, "alice")

        resp = await client.get("/istota/api/chat/events", cookies=cookies)

        assert resp.json()["network_requests"] == []


@_needs_web_deps
class TestBudget:
    """Past the frame budget an item rides with its job text dropped, so the card is
    still placed and its per-entry decisions still work. The first rides whole."""

    async def test_items_past_the_budget_drop_the_job_text(self, client, config):
        import istota.webui.app as mod
        _file_card(config, jobs=[("first", "x" * 4000), ("second", "y" * 4000)])
        cookies = await _login(client, "alice")

        with patch.object(mod, "_NETWORK_REQUESTS_FRAME_MAX_BYTES", 3000):
            resp = await client.get("/istota/api/chat/events", cookies=cookies)

        items = {item["subject"]: item for item in resp.json()["network_requests"]}
        assert set(items) == {"cron:first", "cron:second"}
        assert items["cron:first"].get("truncated") is not True
        assert items["cron:first"]["network"]["job"]["prompt"] == "x" * 4000

        stub = items["cron:second"]
        assert stub["truncated"] is True
        # A dropped approval's diff is unbounded too, and the card does not draw it.
        assert all(row["dropped_approval"] is None for row in stub["network"]["refused"])
        assert "y" * 4000 not in json.dumps(stub)
        for column in egress.SHOWN_COLUMNS:
            assert column not in stub["network"]["job"]
        # What places the card and decides an entry stays.
        assert stub["task_id"] == items["cron:first"]["task_id"]
        assert stub["room_token"]
        assert stub["job_id"]
        assert stub["network"]["job"]["digest"]
        assert [r["entry"] for r in stub["network"]["refused"]] == [HOST]

    async def test_the_plain_read_is_not_budgeted(self, client, config):
        """`GET /chat/network-requests` is where the card goes for the whole item."""
        import istota.webui.app as mod
        _file_card(config, jobs=[("first", "x" * 4000), ("second", "y" * 4000)])
        cookies = await _login(client, "alice")

        with patch.object(mod, "_NETWORK_REQUESTS_FRAME_MAX_BYTES", 3000):
            resp = await client.get("/istota/api/chat/network-requests", cookies=cookies)

        prompts = sorted(
            item["network"]["job"]["prompt"] for item in resp.json()["network_requests"]
        )
        assert prompts == ["x" * 4000, "y" * 4000]
        assert all(item.get("truncated") is not True
                   for item in resp.json()["network_requests"])


@_needs_web_deps
class TestPlainRead:
    async def test_it_needs_a_session(self, client, config):
        _file_card(config)
        resp = await client.get("/istota/api/chat/network-requests")
        assert resp.status_code == 401

    async def test_it_is_no_store_and_carries_the_set(self, client, config):
        task_id = _file_card(config)
        cookies = await _login(client, "alice")

        resp = await client.get("/istota/api/chat/network-requests", cookies=cookies)

        assert resp.status_code == 200
        assert resp.headers["cache-control"] == "no-store"
        [item] = resp.json()["network_requests"]
        assert item["task_id"] == task_id

    async def test_another_users_requests_never_appear(self, client, config):
        _file_card(config, "bob", prompt="bob's private job text")
        cookies = await _login(client, "alice")

        resp = await client.get("/istota/api/chat/network-requests", cookies=cookies)

        assert resp.json() == {"network_requests": []}


@_needs_web_deps
class TestStreamFrame:
    async def _setup(self, tmp_path):
        config = _make_config(
            tmp_path,
            room_stream_poll_interval_ms=5,
            room_stream_room_check_seconds=0.001,
            room_stream_keepalive_seconds=3600,
        )
        _patch_app(config)
        return config

    async def test_a_filed_request_is_pushed_with_no_id(self, tmp_path):
        config = await self._setup(tmp_path)
        task_ids: list[int] = []

        def on_check(n):
            if n == 2:
                task_ids.append(_file_card(config))

        buf = await _drain(_FakeRequest(disconnect_after=4, on_check=on_check))

        [item] = _frame(buf, "network_requests")["network_requests"]
        assert item["task_id"] == task_ids[0]
        # Auxiliary, like `drafts`: an `id:` here would move EventSource's resume
        # cursor off the message tail.
        assert "id:" not in buf

    async def test_an_unchanged_set_is_not_re_pushed(self, tmp_path):
        config = await self._setup(tmp_path)
        _file_card(config)

        buf = await _drain(_FakeRequest(disconnect_after=4))

        assert buf.count("event: network_requests") == 1

    async def test_nothing_open_pushes_nothing(self, tmp_path):
        """Seeded empty, like drafts, so an empty set costs no frame at all."""
        await self._setup(tmp_path)
        buf = await _drain(_FakeRequest(disconnect_after=4))
        assert "event: network_requests" not in buf

    async def test_a_decided_set_pushes_the_empty_set(self, tmp_path):
        """Decided in Settings or another tab: the card goes on the next snapshot."""
        config = await self._setup(tmp_path)
        task_id = _file_card(config)

        def on_check(n):
            if n == 2:
                _deny_all(config)

        buf = await _drain(_FakeRequest(disconnect_after=4, on_check=on_check))

        frames = [
            json.loads(chunk.split("data: ", 1)[1].split("\n\n", 1)[0])
            for chunk in buf.split("event: network_requests\n")[1:]
        ]
        assert frames[0]["network_requests"][0]["task_id"] == task_id
        assert frames[-1]["network_requests"] == []

    async def test_another_users_requests_are_not_streamed(self, tmp_path):
        config = await self._setup(tmp_path)
        _file_card(config, "bob", prompt="bob's private job text")

        buf = await _drain(_FakeRequest(disconnect_after=4))

        assert "bob's private job text" not in buf
        assert "event: network_requests" not in buf

    async def test_a_failed_read_skips_the_tick(self, tmp_path, monkeypatch):
        """A failed read is not an empty set: pushing `[]` would clear the cards."""
        import istota.webui.app as mod
        config = await self._setup(tmp_path)
        _file_card(config)

        def boom(*a, **kw):
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(mod, "_network_requests_snapshot", boom)
        buf = await _drain(_FakeRequest(disconnect_after=4))

        assert "event: network_requests" not in buf
