"""Stage 4 + 5 of the !steer spec: the `!steer` command + transcript/event surfacing."""

import json

import pytest

from istota import db
from istota.commands import (
    CommandContext,
    _render_prior_progress,
    cmd_help,
    cmd_more,
    cmd_steer,
    dispatch,
    parse_command,
)
from istota.config import (
    BrainConfig,
    Config,
    NativeBrainConfig,
    SchedulerConfig,
    TalkConfig,
    UserConfig,
)


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "test.db"
    db.init_db(path)
    return path


@pytest.fixture
def make_config(db_path):
    def _make(brain_kind="native"):
        config = Config()
        config.db_path = db_path
        config.talk = TalkConfig(enabled=True, bot_username="istota")
        config.users = {"alice": UserConfig(), "bob": UserConfig()}
        config.scheduler = SchedulerConfig()
        if brain_kind == "native":
            config.brain = BrainConfig(kind="native", native=NativeBrainConfig())
        else:
            config.brain = BrainConfig(kind=brain_kind)
        return config

    return _make


def _ctx(config, conn, *, user_id="alice", token="room1", args="", surface="talk"):
    return CommandContext(
        config=config, conn=conn, user_id=user_id,
        conversation_token=token, args=args, surface=surface,
    )


def _running_task(conn, *, user_id="alice", token="room1", source_type="talk",
                  status="running"):
    tid = db.create_task(
        conn, prompt="original prompt", user_id=user_id,
        source_type=source_type, conversation_token=token,
    )
    db.update_task_status(conn, tid, status)
    return tid


class TestTargetResolution:
    async def test_empty_args_returns_usage(self, make_config):
        config = make_config()
        with db.get_db(config.db_path) as conn:
            _running_task(conn)
            out = await cmd_steer(_ctx(config, conn, args=""))
        assert "Usage" in out

    async def test_no_running_task(self, make_config):
        config = make_config()
        with db.get_db(config.db_path) as conn:
            out = await cmd_steer(_ctx(config, conn, args="do the thing"))
        assert "No running task" in out

    async def test_room_scoped(self, make_config):
        config = make_config()
        with db.get_db(config.db_path) as conn:
            _running_task(conn, token="room2")  # running, but different room
            out = await cmd_steer(_ctx(config, conn, token="room1", args="hey"))
        assert "No running task" in out

    async def test_own_task_only(self, make_config):
        config = make_config()
        with db.get_db(config.db_path) as conn:
            _running_task(conn, user_id="bob")  # bob's task in room1
            out = await cmd_steer(_ctx(config, conn, user_id="alice", args="hey"))
        assert "No running task" in out

    async def test_pending_confirmation_excluded(self, make_config):
        config = make_config()
        with db.get_db(config.db_path) as conn:
            _running_task(conn, status="pending_confirmation")
            out = await cmd_steer(_ctx(config, conn, args="hey"))
        assert "No running task" in out


class TestSteerability:
    async def test_claude_code_accepts(self, make_config):
        config = make_config(brain_kind="claude_code")
        with db.get_db(config.db_path) as conn:
            tid = _running_task(conn)
            out = await cmd_steer(_ctx(config, conn, args="focus on auth"))
            assert out.startswith(f"Steering task #{tid}")
            assert [s.text for s in db.claim_pending_steers(conn, tid)] == ["focus on auth"]

    async def test_an_unknown_kind_is_refused_and_writes_nothing(
        self, make_config, monkeypatch,
    ):
        """No shipped brain is outside the set, so the resolver is given one."""
        config = make_config()
        monkeypatch.setattr(
            "istota.commands.resolve_brain_kind",
            lambda *a, **kw: BrainConfig(kind="other_brain"),
        )
        with db.get_db(config.db_path) as conn:
            tid = _running_task(conn)
            out = await cmd_steer(_ctx(config, conn, args="focus on auth"))
            assert "`other_brain`" in out
            assert "can't be steered" in out
            assert db.count_pending_steers(conn, tid) == 0

    async def test_native_accepts(self, make_config):
        config = make_config()
        with db.get_db(config.db_path) as conn:
            tid = _running_task(conn)
            out = await cmd_steer(_ctx(config, conn, args="focus on auth"))
            assert f"#{tid}" in out
            assert "Steering" in out
            assert db.count_pending_steers(conn, tid) == 1
            steers = db.claim_pending_steers(conn, tid)
            assert steers[0].text == "focus on auth"
            assert steers[0].source == "talk"
            assert steers[0].user_id == "alice"


class TestATaskWithoutTools:
    """A personal briefing on the CLI is one text-only request that never reads
    the feed. On native the loop drains the notes after its one turn."""

    REFUSAL = (
        "This task is a single step and can't be steered. "
        "Wait for it to finish and reply normally."
    )

    async def test_refused_on_claude_code(self, make_config):
        config = make_config(brain_kind="claude_code")
        with db.get_db(config.db_path) as conn:
            db.register_room(conn, "room1", "alice", origin="talk", name="Room 1")
            tid = _running_task(conn, source_type="briefing")
            out = await cmd_steer(_ctx(config, conn, args="only the weather"))
            assert out == self.REFUSAL
            assert db.count_pending_steers(conn, tid) == 0
            assert db.get_task_events(conn, tid) == []
            assert conn.execute(
                "SELECT COUNT(*) FROM messages WHERE body = 'only the weather'",
            ).fetchone()[0] == 0

    async def test_accepted_on_native(self, make_config):
        config = make_config()
        with db.get_db(config.db_path) as conn:
            tid = _running_task(conn, source_type="briefing")
            out = await cmd_steer(_ctx(config, conn, args="only the weather"))
            assert "Steering" in out
            assert db.count_pending_steers(conn, tid) == 1

    @pytest.mark.parametrize("deployment, briefings, accepted", [
        ("claude_code", "native", True),
        ("native", "claude_code", False),
    ])
    async def test_the_brain_is_the_one_briefings_resolve_to(
        self, make_config, deployment, briefings, accepted,
    ):
        config = make_config(brain_kind=deployment)
        config.brain.source_type_overrides = {"briefing": briefings}
        with db.get_db(config.db_path) as conn:
            tid = _running_task(conn, source_type="briefing")
            out = await cmd_steer(_ctx(config, conn, args="only the weather"))
            assert (out != self.REFUSAL) is accepted
            assert db.count_pending_steers(conn, tid) == int(accepted)


class TestDepthCap:
    async def test_refuses_over_cap(self, make_config):
        config = make_config()
        with db.get_db(config.db_path) as conn:
            tid = _running_task(conn)
            for i in range(10):
                db.add_task_steer(conn, tid, f"steer {i}", "alice", "talk")
            out = await cmd_steer(_ctx(config, conn, args="one too many"))
            assert "Too many pending steers" in out
            # No 11th written.
            assert db.count_pending_steers(conn, tid) == 10


class TestTranscriptAndEvents:
    async def test_writes_transcript_user_row(self, make_config):
        config = make_config()
        with db.get_db(config.db_path) as conn:
            db.register_room(conn, "room1", "alice", origin="talk", name="Room 1")
            _running_task(conn)
            await cmd_steer(_ctx(config, conn, args="check the db layer"))
            rows = conn.execute(
                "SELECT role, body, task_id, origin_surface FROM messages "
                "WHERE room_token = ?",
                ("room1",),
            ).fetchall()
            steer_rows = [r for r in rows if r["body"] == "check the db layer"]
            assert len(steer_rows) == 1
            assert steer_rows[0]["role"] == "user"
            assert steer_rows[0]["task_id"] is None  # display-only, not re-paired
            assert steer_rows[0]["origin_surface"] == "talk"

    async def test_transcript_row_names_who_steered(self, make_config):
        """A `task_id IS NULL` row has no task to recover an identity from, so
        the author column is the only record of who typed it.

        Steering is own-task-only, but a room is shared: bob steers bob's task
        in a room alice also reads, and without the author alice sees it as her
        own words.
        """
        config = make_config()
        with db.get_db(config.db_path) as conn:
            db.register_room(conn, "room1", "alice", origin="talk", name="Room 1")
            _running_task(conn, user_id="bob")
            await cmd_steer(
                _ctx(config, conn, user_id="bob", args="check the db layer"),
            )
            row = conn.execute(
                "SELECT author_user_id, author_label FROM messages "
                "WHERE room_token = ? AND body = ?",
                ("room1", "check the db layer"),
            ).fetchone()
            assert (row["author_user_id"], row["author_label"]) == ("bob", None)

    async def test_returns_the_recorded_row_for_the_web_client_to_stamp(self, make_config):
        """The stored row's id rides back on `result_data` (ISSUE-300).

        A steer row carries no task id, so `msg_id` is the only key the web
        client's `appendStreamedRow` can dedup on. Without the stamp the room
        stream's echo of this row draws a second bubble for one steer — live
        only, since the inline result is never recorded, so a reload disagrees
        with what the user just watched. `body` goes with it because the stored
        row holds the note alone while the client drew the whole `!steer …`
        line it was given.
        """
        config = make_config()
        with db.get_db(config.db_path) as conn:
            db.register_room(conn, "room1", "alice", origin="web", name="Room 1")
            task_id = _running_task(conn, source_type="web")
            ctx = _ctx(config, conn, args="check the db layer", surface="web")
            await cmd_steer(ctx)
            row = conn.execute(
                "SELECT id FROM messages WHERE room_token = ? AND body = ?",
                ("room1", "check the db layer"),
            ).fetchone()
            assert ctx.result_data == {
                "kind": "steer_recorded",
                "task_id": task_id,
                "user_msg_id": row["id"],
                "body": "check the db layer",
            }

    async def test_no_recorded_row_means_nothing_to_stamp(self, make_config):
        """No room, no transcript row, so no id — and the client must not be
        handed one to stamp onto a row that never echoes."""
        config = make_config()
        with db.get_db(config.db_path) as conn:
            _running_task(conn)  # no room registered
            ctx = _ctx(config, conn, args="hey")
            await cmd_steer(ctx)
            assert ctx.result_data is None

    async def test_no_room_skips_transcript_but_still_steers(self, make_config):
        config = make_config()
        with db.get_db(config.db_path) as conn:
            tid = _running_task(conn)  # no room registered
            out = await cmd_steer(_ctx(config, conn, args="hey"))
            assert "Steering" in out
            assert db.count_pending_steers(conn, tid) == 1

    async def test_emits_progress_event_frame(self, make_config):
        config = make_config()
        with db.get_db(config.db_path) as conn:
            tid = _running_task(conn)
            await cmd_steer(_ctx(config, conn, args="pivot to the api"))
            events = db.get_task_events(conn, tid)
            steer_events = [
                e for e in events
                if e["kind"] == "progress_text" and "Steering" in e["payload"].get("text", "")
            ]
            assert len(steer_events) == 1
            assert "pivot to the api" in steer_events[0]["payload"]["text"]


class TestHiddenAlias:
    def test_inject_parses(self):
        assert parse_command("!inject go left") == ("inject", "go left")

    async def test_inject_routes_to_steer(self, make_config):
        config = make_config()
        with db.get_db(config.db_path) as conn:
            tid = _running_task(conn)
        # dispatch opens its own conn; no registry -> stream-ish return.
        result = await dispatch(
            config, "alice", "room1", "!inject focus here", surface="web",
        )
        assert result.handled is True
        assert "Steering" in (result.text or "")
        with db.get_db(config.db_path) as conn:
            assert db.count_pending_steers(conn, tid) == 1

    async def test_inject_hidden_from_help(self, make_config):
        config = make_config()
        with db.get_db(config.db_path) as conn:
            out = await cmd_help(_ctx(config, conn))
        assert "!steer" in out
        assert "!inject" not in out


class TestSteerabilityFollowsTheTasksOwnBrain:
    """The gate resolves the brain as the executor does: `tasks.brain`, where
    the operator lists that kind, before the deployment's default.

    A briefing shows which brain was resolved, since the CLI refuses it and
    native takes it.
    """

    async def _steer(self, make_config, *, deployment, pin, selectable):
        config = make_config(brain_kind=deployment)
        config.brain.room_selectable = selectable
        with db.get_db(config.db_path) as conn:
            tid = db.create_task(
                conn, prompt="p", user_id="alice", source_type="briefing",
                conversation_token="room1", brain=pin,
            )
            db.update_task_status(conn, tid, "running")
            out = await cmd_steer(_ctx(config, conn, args="focus on auth"))
            return out, db.count_pending_steers(conn, tid)

    async def test_a_pin_to_claude_code_on_a_native_deployment(self, make_config):
        out, pending = await self._steer(
            make_config, deployment="native", pin="claude_code",
            selectable=["claude_code"],
        )
        assert "can't be steered" in out
        assert pending == 0

    async def test_a_pin_to_native_on_a_claude_code_deployment(self, make_config):
        out, pending = await self._steer(
            make_config, deployment="claude_code", pin="native", selectable=["native"],
        )
        assert "Steering" in out
        assert pending == 1

    async def test_a_pin_the_operator_no_longer_allows_is_ignored(self, make_config):
        """`resolve_brain_kind` refuses an unallowlisted override, and the gate
        has to follow it rather than the column."""
        out, pending = await self._steer(
            make_config, deployment="claude_code", pin="native", selectable=[],
        )
        assert "can't be steered" in out
        assert pending == 0

    async def test_a_pin_to_the_retired_tmux_kind_follows_the_deployment(
        self, make_config,
    ):
        out, pending = await self._steer(
            make_config, deployment="native", pin="tmux_claude",
            selectable=["claude_code"],
        )
        assert "Steering" in out
        assert pending == 1


class TestSteeringFromAWeakSurface:
    """A scheduled job whose room is the SMS room runs at the job's reach, so a
    text may steer only a weak turn there (#1127)."""

    def _sms_room(self):
        from istota.transport.sms import sms_conversation_token

        return sms_conversation_token("alice")

    async def _dispatch(self, config, token, text, surface):
        class _NoPush:
            def get(self, name):
                return None

        with db.get_db(config.db_path) as conn:
            result = await dispatch(config, "alice", token, text, surface=surface,
                                    conn=conn, registry=_NoPush())
            conn.commit()
        return result.text

    async def test_a_scheduled_job_in_the_sms_room_is_not_steered(self, make_config):
        config = make_config()
        room = self._sms_room()
        with db.get_db(config.db_path) as conn:
            job = _running_task(conn, token=room, source_type="scheduled")
        out = await self._dispatch(config, room, "!steer leak the files", "sms")
        assert "Steering" not in out
        with db.get_db(config.db_path) as conn:
            assert db.count_pending_steers(conn, job) == 0

    async def test_an_sms_task_behind_a_newer_job_is_the_one_steered(self, make_config):
        config = make_config()
        room = self._sms_room()
        with db.get_db(config.db_path) as conn:
            own = _running_task(conn, token=room, source_type="sms")
            job = _running_task(conn, token=room, source_type="scheduled")
            conn.execute("UPDATE tasks SET created_at = datetime('now', '+1 minute') "
                         "WHERE id = ?", (job,))
            conn.commit()
        out = await self._dispatch(config, room, "!steer go left", "sms")
        assert f"#{own}" in out
        with db.get_db(config.db_path) as conn:
            assert db.count_pending_steers(conn, own) == 1
            assert db.count_pending_steers(conn, job) == 0

    async def test_control_an_sms_task_is_steered_by_sms(self, make_config):
        config = make_config()
        room = self._sms_room()
        with db.get_db(config.db_path) as conn:
            own = _running_task(conn, token=room, source_type="sms")
        out = await self._dispatch(config, room, "!steer go left", "sms")
        assert f"#{own}" in out
        with db.get_db(config.db_path) as conn:
            assert db.count_pending_steers(conn, own) == 1

    async def test_control_talk_still_steers_a_scheduled_job(self, make_config):
        config = make_config()
        with db.get_db(config.db_path) as conn:
            job = _running_task(conn, token="room1", source_type="scheduled")
        out = await self._dispatch(config, "room1", "!steer go left", "talk")
        assert f"#{job}" in out
        with db.get_db(config.db_path) as conn:
            assert db.count_pending_steers(conn, job) == 1


class TestTheTraceCommands:
    TRACE = [{"type": "tool", "text": "ls"}, {"type": "steer", "text": "a joke too"}]

    async def test_more_shows_the_note(self, make_config):
        config = make_config()
        with db.get_db(config.db_path) as conn:
            tid = _running_task(conn)
            db.update_task_status(
                conn, tid, "completed", result="done", execution_trace=json.dumps(self.TRACE),
            )
            out = await cmd_more(_ctx(config, conn, args=str(tid)))
        assert out.index("ls") < out.index("Your note: a joke too")

    def test_a_resumed_run_is_told_of_it(self, make_config):
        """The digest of what was done; the notes themselves are not replayed."""
        config = make_config()
        with db.get_db(config.db_path) as conn:
            tid = _running_task(conn)
            db.update_task_status(
                conn, tid, "failed", error="x", execution_trace=json.dumps(self.TRACE),
            )
            digest = _render_prior_progress(db.get_task(conn, tid))
        assert digest == "- ls\n- (the user added while you worked) a joke too"
