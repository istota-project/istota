"""Web shows no held mail notice (#1332) and no job approval notice (#1336).

The notice (`mail.draft_answers.record_notice`) is a `role='system'` row in a
private Talk room or the user's WhatsApp chat, carrying a one-use review link
for a surface with no Send and Discard buttons. Web draws the draft card under
the answer, or in the bell, so web reads none of these rows: not in a room's
history, the room stream, the aggregate panes or search, and not as unread, or
a room would ring for a row the reader can never see and read-on-view would
stop at it. Talk and WhatsApp still get the notice and its offer. A scheduled
job's approval notice (`rooms.job_approval_links`) carries a one-use link the
same way, while web has the network request card, so every reader below runs
for both references.
"""
import pytest

from istota import db

from .test_web_chat import _login, _make_config, _needs_web_deps, _patch_app

NOTICE = ("Held for your approval: email to stranger@example.invalid, \"Re: Invite\". "
          "Reply here to send or discard it, or review it first: "
          "https://istota.example.test/istota/secret?token=abc (works once, until 09:00).")


PREFIXES = ("private-draft_review:", "private-job_approval:")


@pytest.fixture(params=PREFIXES)
def prefix(request):
    return request.param


def _room(conn, user="alice"):
    return db.create_web_chat_room(conn, user, "general")


def _seed(conn, token, prefix=PREFIXES[0]):
    """An answer, the notice after it, and an ordinary system row after that.

    An older link note opens the room, so no older page is left to load.
    """
    db.add_message(conn, token, role="system", body=NOTICE, origin_surface="talk",
                   about_room_token=token, delivery_reference=f"{prefix}1-nag-1:link")
    conn.execute("UPDATE messages SET created_at = '2000-01-01 00:00:00' WHERE room_token = ?",
                 (token,))
    db.initialize_room_read_state(conn, token, "web", "alice")
    task_id = db.create_task(conn, prompt="write to the stranger", user_id="alice",
                             source_type="talk", conversation_token=token)
    answer = db.add_message(conn, token, role="assistant", body="Drafted; it waits.",
                            origin_surface="talk", task_id=task_id)
    notice = db.add_message(conn, token, role="system", body=NOTICE, origin_surface="talk",
                            about_room_token=token,
                            delivery_reference=f"{prefix}{task_id}:1")
    alert = db.add_message(conn, token, role="system", body="Backup finished.",
                           origin_surface="talk")
    return answer, notice, alert


@pytest.fixture
def config(tmp_path):
    path = tmp_path / "state.db"
    db.init_db(path)
    return path


class TestTheReaders:
    def test_system_message_pages_leave_the_notice_out(self, config, prefix):
        with db.get_db(config) as conn:
            token = _room(conn).token
            _answer, notice, alert = _seed(conn, token, prefix)
            newest = db.list_system_messages(conn, token, 10)
            band = db.list_system_messages_in_band(conn, token, lo_ts="2000-01-01 00:00:00")
        assert [m.id for m in newest] == [alert]
        assert [m.id for m in band] == [alert]
        assert notice not in [m.id for m in newest + band]

    def test_the_stream_the_panes_and_search_leave_the_notice_out(self, config, prefix):
        with db.get_db(config) as conn:
            token = _room(conn).token
            answer, notice, alert = _seed(conn, token, prefix)
            stream = [r["msg_id"] for r in db.list_room_events_since(conn, "alice", since_id=0)]
            every = [r["msg_id"] for r in db.list_messages_across_rooms(conn, "alice")]
            unread = [r["msg_id"] for r in
                      db.list_messages_across_rooms(conn, "alice", view="unread")]
            found = db.search_messages(conn, "alice", "approval", limit=10, offset=0,
                                       exclude_tokens=frozenset())
        assert notice not in stream and alert in stream and answer in stream
        assert notice not in every and alert in every
        assert notice not in unread and alert in unread
        assert found == []

    def test_the_notice_is_not_unread(self, config, prefix):
        with db.get_db(config) as conn:
            token = _room(conn).token
            answer, notice, alert = _seed(conn, token, prefix)
            count = db.count_unread_messages(conn, token, "web", "alice")
            total = db.total_unread_messages(conn, "alice", "web")
            push = [r["id"] for r in db.unread_rooms_since(conn, "alice", "web", 0, alert)]
        assert count == 2 and total == 2
        assert push == [answer, alert]

    @pytest.mark.parametrize("reference, snapshot", [
        ("private-draft_review:7:1", "the held mail notice"),
        ("private-secret_link:7:1", "the secret link message"),
        ("private-job_approval:7", "the job approval notice"),
    ])
    def test_a_quote_of_a_link_row_cites_fixed_text(self, config, reference, snapshot):
        with db.get_db(config) as conn:
            token = _room(conn).token
            parent = db.add_message(conn, token, role="system", body=NOTICE,
                                    origin_surface="talk", delivery_reference=reference)
            db.add_message(conn, token, role="user", body="send it", origin_surface="talk",
                           reply_to_message_id=parent)
            rows = db.list_messages_across_rooms(conn, "alice")
        (quoting,) = [r for r in rows if r["reply_to_message_id"] == parent]
        assert quoting["reply_body"] == snapshot

    def test_a_later_link_note_does_not_move_the_room_up(self, config, prefix):
        with db.get_db(config) as conn:
            token = _room(conn).token
            _seed(conn, token, prefix)
            before = {r.token: r.last_activity for r in db.list_member_rooms(conn, "alice")}
            nag = db.add_message(conn, token, role="system", body=NOTICE, origin_surface="talk",
                                 delivery_reference=f"{prefix}9-nag:1")
            conn.execute("UPDATE messages SET created_at = '2099-01-01 00:00:00' WHERE id = ?",
                         (nag,))
            after = {r.token: r.last_activity for r in db.list_member_rooms(conn, "alice")}
        assert after[token] == before[token]

    def test_seeing_the_rows_web_shows_reads_the_room(self, config, prefix):
        with db.get_db(config) as conn:
            token = _room(conn).token
            answer, _notice, alert = _seed(conn, token, prefix)
            (result,) = db.advance_read_cursors_for_seen(conn, "alice", [answer, alert])
        assert result["fully_read"] is True and result["unread_count"] == 0


@pytest.fixture
async def client(tmp_path):
    from httpx import ASGITransport, AsyncClient

    app = _patch_app(_make_config(tmp_path))
    async with AsyncClient(transport=ASGITransport(app=app),
                           base_url="https://example.com") as c:
        yield c


def _mod():
    import istota.webui.app as mod
    return mod


@_needs_web_deps
class TestThroughTheWebRoutes:
    async def test_history_and_the_room_listing_show_no_notice(self, client, prefix):
        cookies = await _login(client, "alice")
        with db.get_db(_mod()._config.db_path) as conn:
            room = _room(conn)
            _answer, notice, alert = _seed(conn, room.token, prefix)
        history = (await client.get(f"/istota/api/chat/rooms/{room.id}/messages",
                                    cookies=cookies)).json()
        ids = [m.get("msg_id") for m in history["messages"]]
        assert notice not in ids and alert in ids
        assert "token=" not in str(history)
        assert history["has_more"] is False
        rooms = (await client.get("/istota/api/chat/rooms", cookies=cookies)).json()
        (listed,) = [r for r in rooms["rooms"] if r["token"] == room.token]
        assert listed["unread_count"] == 2
