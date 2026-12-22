"""Stopping a share also withdraws the one-time shares that have not been posted (#1404)."""

import asyncio
import json
import sqlite3
from contextlib import nullcontext
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from istota import confirmations, db
from istota.location import map_delivery, sharing
from istota.notifications import store
from istota.notifications.resolvers import confirmation
from istota.relay import requests
from istota.relay.requests import RequestError
from istota.rooms import private_replies

from .test_location_grants import held as hold_grant
from .test_room_locations import _hold, _posted, share, turn
from .test_room_locations import setup  # noqa: F401 - the fixture

NOW = datetime(2026, 3, 8, 12, tzinfo=timezone.utc)


def _stop(config, room=None, actor="alice"):
    with db.get_db(config.db_path) as conn:
        return sharing.revoke_location_shares(
            conn, actor_user_id=actor, room_token=room, all_rooms=room is None, now=NOW)


def _park(config, ident):
    with db.get_db(config.db_path) as conn:
        assert requests.park_question(conn, config, task=db.get_task(conn, ident))
        confirmation.write(conn, "alice", task_id=ident, title=confirmation.ROOM_POST_TITLE,
                           body=confirmation.ROOM_POST_BODY)
        return db.get_task(conn, ident)


def _waiting(config, private, shared, **options):
    """A one-time share from the private chat, parked and in the bell."""
    ident = turn(config, private, about_room_token=shared)
    assert share(config, ident, **options)["status"] == "held"
    return _park(config, ident)


def _request(config, ident):
    with db.get_db(config.db_path) as conn:
        return dict(conn.execute(
            "SELECT * FROM whatsapp_skill_requests WHERE origin_task_id=?", (ident,)).fetchone())


def _drain(config):
    asyncio.run(requests.drain_requests(config))
    asyncio.run(requests.drain_requests(config))


@pytest.mark.parametrize("scope", ["room", "everywhere"])
@pytest.mark.parametrize("map_card", [True, False])
def test_a_stop_withdraws_a_waiting_one_time_share(setup, scope, map_card):  # noqa: F811
    config, shared, private, _ = setup
    task = _waiting(config, private, shared, map_card=map_card)
    with db.get_db(config.db_path) as conn:
        assert store.list_open(config, conn, "alice")[1] == 1

    assert _stop(config, shared if scope == "room" else None) == {"stopped": 1}

    request = _request(config, task.id)
    assert (request["state"], request["error_code"]) == ("cancelled", "owner_stop")
    with db.get_db(config.db_path) as conn:
        assert db.get_task(conn, task.id).status == "cancelled"
        # Closed by the stop itself: the bell counts rows without resolving them.
        assert conn.execute("SELECT count(*) FROM notifications WHERE user_id='alice' "
                            "AND state='open'").fetchone()[0] == 0
        # An approval that lost the race, from a button and from a chat.
        assert confirmations.approve(conn, task, config=config, by="web") is False
        ack = confirmations.apply_answer(conn, task, confirmations.parse_answer("yes"), config=config)
        assert "Confirmed" not in (ack or "")
    _drain(config)
    assert _posted(config, shared) == []
    assert _stop(config) == {"stopped": 0}


def test_a_stop_withdraws_an_approved_share_that_was_not_posted_yet(setup):  # noqa: F811
    config, shared, private, _ = setup
    task = _waiting(config, private, shared)
    with db.get_db(config.db_path) as conn:
        confirmations.approve(conn, task, config=config, by="web")

    assert _stop(config) == {"stopped": 1}

    _drain(config)
    assert _posted(config, shared) == []
    assert _request(config, task.id)["state"] == "cancelled"


def test_a_posted_share_is_not_counted(setup):  # noqa: F811
    config, shared, private, _ = setup
    task = _waiting(config, private, shared)
    with db.get_db(config.db_path) as conn:
        confirmations.approve(conn, task, config=config, by="web")
    _drain(config)
    assert len(_posted(config, shared)) == 1
    assert _stop(config) == {"stopped": 0}
    assert _request(config, task.id)["state"] == "sent"


def test_a_share_asked_for_in_the_stopping_turn_leaves_that_turn_running(setup):  # noqa: F811
    config, shared, private, _ = setup
    ident = turn(config, private, about_room_token=shared)
    share(config, ident)
    assert _stop(config) == {"stopped": 1}
    with db.get_db(config.db_path) as conn:
        assert db.get_task(conn, ident).status == "running"
        assert requests.held_question(conn, ident) is None


def test_a_stop_just_before_the_park_settles_the_turn(setup, monkeypatch):  # noqa: F811
    """Otherwise the task stays running with nobody to finish it."""
    from istota.relay import relays

    config, shared, private, _ = setup
    ident = turn(config, private, about_room_token=shared)
    share(config, ident)

    async def stop_first(*args, **kwargs):
        if _request(config, ident)["state"] == "held":
            _stop(config)

    monkeypatch.setattr(relays, "verify_private_audience", stop_first)
    with db.get_db(config.db_path) as conn:
        task = db.get_task(conn, ident)
    assert asyncio.run(requests.present_question(config, task=task, success=True)) is True
    with db.get_db(config.db_path) as conn:
        assert db.get_task(conn, ident).status == "cancelled"
        assert conn.execute("SELECT count(*) FROM notifications WHERE state='open'").fetchone()[0] == 0


def test_only_the_owners_location_shares_are_touched(setup):  # noqa: F811
    config, shared, private, _ = setup
    other = turn(config, private, about_room_token=shared)
    _hold(config, other, text="Back by six")
    other = _park(config, other)
    waiting = _waiting(config, private, shared)

    assert _stop(config, actor="bob") == {"stopped": 0}
    assert _request(config, waiting.id)["state"] == "held"
    with db.get_db(config.db_path) as conn:
        elsewhere = db.create_web_chat_room(conn, "alice", "Elsewhere").token
        db.add_web_room_member(conn, elsewhere, "bob")
    assert _stop(config, elsewhere) == {"stopped": 0}
    assert _request(config, waiting.id)["state"] == "held"

    assert _stop(config) == {"stopped": 1}
    assert _request(config, other.id)["state"] == "held"
    with db.get_db(config.db_path) as conn:
        assert db.get_task(conn, other.id).status == "pending_confirmation"
        views, _ = store.list_open(config, conn, "alice")
        assert [view.object_id for view in views] == [str(other.id)]


def test_waiting_and_timed_shares_are_counted_together(setup):  # noqa: F811
    config, shared, private, _ = setup
    _waiting(config, private, shared)
    with db.get_db(config.db_path) as conn:
        hold_grant(conn, shared)
    assert _stop(config) == {"stopped": 2}


# --- a stop while the post is on its way ------------------------------------


class _Talk:
    sent: list = []

    def __init__(self, config):
        pass

    async def deliver(self, token, body, **kwargs):
        self.sent.append(body)
        return 7


def _claimed_talk_post(setup, monkeypatch):  # noqa: F811
    config, shared, private, _ = setup
    monkeypatch.setattr("istota.transport.talk.TalkTransport", _Talk)
    monkeypatch.setattr(_Talk, "sent", [])
    task = _waiting(config, private, shared)
    with db.get_db(config.db_path) as conn:
        confirmations.approve(conn, task, config=config, by="web")
    return config, shared, task


def test_a_stop_after_the_claim_sends_nothing_further(setup, monkeypatch):  # noqa: F811
    config, shared, task = _claimed_talk_post(setup, monkeypatch)
    real = private_replies._claim

    def claim_then_stop(*args):
        claim = real(*args)
        if claim is not None:
            claim["talk_ref"] = "talk-room"
            assert _stop(config) == {"stopped": 0, "already_posting": 1}
        return claim

    monkeypatch.setattr(private_replies, "_claim", claim_then_stop)
    maps = []
    monkeypatch.setattr(map_delivery, "deliver_talk_maps", lambda *a, **k: maps.append(a) or [])
    _drain(config)

    assert _Talk.sent == [] and maps == []
    # The row was in the room before the stop, and the ledger says so.
    assert len(_posted(config, shared)) == 1
    assert _request(config, task.id)["state"] == "sent"


def test_a_stop_during_the_drawing_of_a_group_map_sends_nothing(setup, monkeypatch):  # noqa: F811
    config, shared, task = _claimed_talk_post(setup, monkeypatch)
    real = private_replies._claim

    def claim(*args):
        found = real(*args)
        if found is not None:
            found["whatsapp_group"] = True
        return found

    def draw(*args, **kwargs):
        _stop(config)
        return None

    sent = []

    async def deliver(*args, **kwargs):
        sent.append(kwargs)

    monkeypatch.setattr(private_replies, "_claim", claim)
    monkeypatch.setattr(map_delivery, "prepare_whatsapp_map", draw)
    monkeypatch.setattr("istota.transport.whatsapp.outbound.deliver_whatsapp", deliver)
    _drain(config)
    assert sent == []
    assert _request(config, task.id)["state"] == "sent"


def test_a_stop_during_the_upload_of_a_talk_map_shares_no_picture(setup, monkeypatch):  # noqa: F811
    config, shared, task = _claimed_talk_post(setup, monkeypatch)
    real = private_replies._claim

    def claim(*args):
        found = real(*args)
        if found is not None:
            found["talk_ref"] = shared
        return found

    def render(*args, **kwargs):
        return SimpleNamespace(rendered=SimpleNamespace(data=b"png"), reason=None)

    def upload(*args, **kwargs):
        _stop(config)
        return "/Talk/map.png"

    shares = []

    async def share_file(self, token, path):
        shares.append(path)

    monkeypatch.setattr(private_replies, "_claim", claim)
    monkeypatch.setattr(map_delivery, "render_location_map", render)
    monkeypatch.setattr(map_delivery, "private_file", lambda *a: nullcontext("map.png"))
    monkeypatch.setattr("istota.nextcloud.talk_files.upload_copy", upload)
    monkeypatch.setattr(_Talk, "share_file", share_file, raising=False)
    _drain(config)

    assert len(_Talk.sent) == 1 and shares == []
    with db.get_db(config.db_path) as conn:
        assert conn.execute("SELECT image_state FROM location_share_cards").fetchone()[0] == "skipped"
        assert conn.execute("SELECT count(*) FROM notifications WHERE dedup_key "
                            "LIKE 'private-reply-map:%'").fetchone()[0] == 0


@pytest.mark.parametrize("location_post", [True, False])
def test_an_unreadable_stop_holds_back_a_position_and_no_other_post(
        setup, monkeypatch, location_post):  # noqa: F811
    config, shared, private, _ = setup
    monkeypatch.setattr("istota.transport.talk.TalkTransport", _Talk)
    monkeypatch.setattr(_Talk, "sent", [])
    monkeypatch.setattr(map_delivery, "deliver_talk_maps", lambda *a, **k: [])
    ident = turn(config, private, about_room_token=shared)
    if location_post:
        share(config, ident, map_card=False)
    else:
        _hold(config, ident, text="Back by six")
    task = _park(config, ident)
    with db.get_db(config.db_path) as conn:
        confirmations.approve(conn, task, config=config, by="web")
    real, get_db = private_replies._claim, db.get_db
    broken = []

    def claim(*args):
        found = real(*args)
        if found is not None:
            found["talk_ref"] = "talk-room"
        return found

    def withdrawn(*args):
        broken.append(True)
        monkeypatch.setattr(db, "get_db", _unreadable)
        try:
            return check(*args)
        finally:
            monkeypatch.setattr(db, "get_db", get_db)

    check = private_replies._withdrawn
    monkeypatch.setattr(private_replies, "_claim", claim)
    monkeypatch.setattr(private_replies, "_withdrawn", withdrawn)
    _drain(config)
    assert bool(broken) is location_post
    assert len(_Talk.sent) == (0 if location_post else 1)


def _unreadable(*args, **kwargs):
    raise sqlite3.OperationalError("database is locked")


# --- who may stop, and from where -------------------------------------------


def _cli(config, ident, monkeypatch, capsys, skill, argv, actor="alice"):
    monkeypatch.setenv("ISTOTA_USER_ID", actor)
    monkeypatch.setenv("ISTOTA_TASK_ID", str(ident))
    monkeypatch.setenv("ISTOTA_DB_PATH", str(config.db_path))
    monkeypatch.setattr("istota.config.load_config", lambda: config)
    if skill == "room":
        from istota.skills import room as cli
        try:
            cli.main(argv)
        except SystemExit:
            pass
        return json.loads(capsys.readouterr().out)
    from istota.skills import location as cli
    cli.cmd_unshare(cli.build_parser().parse_args(argv))
    return json.loads(capsys.readouterr().out)


def _from(config, room, surface):
    ident = turn(config, room)
    with db.get_db(config.db_path) as conn:
        conn.execute("UPDATE tasks SET source_type=? WHERE id=?", (surface, ident))
        conn.execute("UPDATE messages SET origin_surface=? WHERE task_id=?", (surface, ident))
    return ident


@pytest.mark.parametrize("surface", ["web", "whatsapp", "sms", "email"])
def test_the_owner_may_stop_everything_from_any_private_chat(
        setup, surface, monkeypatch, capsys):  # noqa: F811
    """`room location-stop --all`: the `room` skill is the one an SMS turn has."""
    config, shared, private, _ = setup
    _waiting(config, private, shared)
    ident = _from(config, private, surface)
    assert _cli(config, ident, monkeypatch, capsys, "room",
                ["location-stop", "--all"]) == {"stopped": 1}


def test_the_owner_may_stop_by_mail_with_the_location_skill(setup, monkeypatch, capsys):  # noqa: F811
    config, shared, private, _ = setup
    _waiting(config, private, shared)
    ident = _from(config, private, "email")
    assert _cli(config, ident, monkeypatch, capsys, "location",
                ["unshare", "--all"]) == {"stopped": 1}


@pytest.mark.parametrize("surface", ["sms", "email"])
def test_nothing_but_a_stop_opens_up_by_sms_or_email(setup, surface):  # noqa: F811
    config, shared, private, _ = setup
    ident = _from(config, private, surface)
    with pytest.raises(RequestError):
        share(config, ident, room=shared)
    with db.get_db(config.db_path) as conn:
        with pytest.raises(RequestError):
            sharing._interactive_task(conn, config, actor_user_id="alice", task_id=ident)


@pytest.mark.parametrize("change", ["guest", "correspondent", "unattributed_mail", "subtask", "scheduled"])
def test_a_turn_that_is_not_the_owners_own_stops_nothing(setup, change):  # noqa: F811
    config, shared, private, _ = setup
    waiting = _waiting(config, private, shared)
    ident = _from(config, private, "email")
    with db.get_db(config.db_path) as conn:
        if change == "guest":
            guest = db.upsert_room_participant(
                conn, room_token=private, surface="talk", surface_ref="visitor", kind="guest")
            conn.execute("UPDATE tasks SET guest_participant_id=? WHERE id=?", (guest, ident))
        elif change == "correspondent":
            conn.execute("UPDATE messages SET author_user_id=NULL, author_label='Mallory' "
                         "WHERE task_id=?", (ident,))
        elif change == "unattributed_mail":
            conn.execute("DELETE FROM messages WHERE task_id=?", (ident,))
        elif change == "subtask":
            conn.execute("UPDATE tasks SET parent_task_id=? WHERE id=?", (waiting.id, ident))
        else:
            conn.execute("UPDATE tasks SET source_type='scheduled' WHERE id=?", (ident,))
        with pytest.raises(RequestError):
            sharing.stopping_task(conn, config, actor_user_id="alice", task_id=ident)


def test_stopping_in_this_room_still_needs_a_shared_room(setup, monkeypatch, capsys):  # noqa: F811
    config, shared, private, _ = setup
    _waiting(config, private, shared)
    ident = _from(config, private, "sms")
    assert "error" in json.dumps(_cli(config, ident, monkeypatch, capsys, "room", ["location-stop"]))
    with db.get_db(config.db_path) as conn:
        assert conn.execute("SELECT count(*) FROM whatsapp_skill_requests "
                            "WHERE state='held'").fetchone()[0] == 1


@pytest.mark.parametrize("surface", ["sms", "email"])
def test_a_turn_recorded_by_the_real_intake_may_stop(setup, surface, monkeypatch, capsys):  # noqa: F811
    from istota.transport.email.private_room import email_conversation_token
    from istota.transport.ingest import record_phone_turn
    from istota.transport.sms import sms_conversation_token

    config, shared, private, _ = setup
    _waiting(config, private, shared)
    ref = {"sms": sms_conversation_token, "email": email_conversation_token}[surface]("alice")
    with db.get_db(config.db_path) as conn:
        result = record_phone_turn(conn, config, channel_name=None, surface=surface, surface_ref=ref,
                                   user_id="alice", text="Stop sharing everywhere")
        conn.execute("UPDATE tasks SET status='running' WHERE id=?", (result.task_id,))
    assert _cli(config, result.task_id, monkeypatch, capsys, "room",
                ["location-stop", "--all"]) == {"stopped": 1}
