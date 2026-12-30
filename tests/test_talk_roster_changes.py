"""Who reads a Talk room, kept current when people join or leave it.

Talk announces a membership change with a system message, which carries no turn.
These drive the shared results transaction, both signaling entry points and the
reconciliation pass, down to what a personal delivery is refused.
"""

import asyncio
import time
from unittest.mock import AsyncMock

import httpx
import pytest

from istota import db
from istota.config import (
    BriefingConfig, Config, NextcloudConfig, TalkConfig, UserConfig,
)
from istota.notifications import delivery
from istota.rooms.scopes import task_group_ids
from istota.transport.routing import Destination, refuse_shared_rooms, talk_delivery_rooms
from istota.transport.talk import inbound

ALICE = {"actorType": "users", "actorId": "alice", "displayName": "Alice"}
BOB = {"actorType": "users", "actorId": "bob", "displayName": "Bob"}
BOT = {"actorType": "users", "actorId": "bot", "displayName": "Bot"}
GUEST = {"actorType": "guests", "actorId": "g1", "displayName": "Visitor"}
# Talk lists an added Nextcloud group or team beside each person in it.
NC_GROUP = {"actorType": "groups", "actorId": "family", "displayName": "Family"}
NC_TEAM = {"actorType": "circles", "actorId": "bwYGq2XVtX9l", "displayName": "Crew"}
CAROL = {"actorType": "users", "actorId": "carol", "displayName": "Carol"}
TOKEN = "alicealerts1"


@pytest.fixture(autouse=True)
def _clean_caches():
    def clear():
        inbound._participant_cache.clear()
        inbound._roster_changed_at.clear()
        inbound._roster_applied.clear()
        inbound._conversation_cache = None
        inbound._dm_token_cache.clear()
        inbound._last_full_sweep = None
    clear()
    yield
    clear()


@pytest.fixture
def config(tmp_path):
    path = tmp_path / "state.db"
    db.init_db(path)
    return Config(
        db_path=path, temp_dir=tmp_path / "temp",
        nextcloud=NextcloudConfig(url="https://cloud.example.com", username="bot",
                                  app_password="secret"),
        talk=TalkConfig(enabled=True, bot_username="bot"),
        users={"alice": UserConfig(display_name="Alice", alerts_channel=TOKEN,
                                   log_channel=TOKEN),
               "bob": UserConfig(display_name="Bob")},
    )


def register(config, roster, token=TOKEN):
    with db.get_db(config.db_path) as conn:
        room = db.register_bound_room(conn, "alice", origin="talk", name=token,
                                      surface="talk", surface_ref=token)
        inbound._sync_talk_roster(conn, config, token, roster, baseline=True)
        db.set_talk_poll_state(conn, token, 5)
    return room.token


def client_with(roster):
    client = AsyncMock()
    client.get_participants.return_value = roster
    client.fetch_chat_history.return_value = []
    client.list_conversations.return_value = [listed(TOKEN)]
    return client


def listed(token, conv_type=2):
    return {"token": token, "type": conv_type, "displayName": token,
            "lastMessage": {"id": 5}}


def system(mid, kind):
    return {"id": mid, "actorId": "alice", "actorType": "users",
            "actorDisplayName": "Alice", "message": "{actor} ...",
            "messageType": "system", "systemMessage": kind,
            "messageParameters": {}, "timestamp": 1700000000}


def turn(mid, text, actor="alice"):
    return {"id": mid, "actorId": actor, "actorType": "users",
            "actorDisplayName": actor.title(), "message": text,
            "messageType": "comment", "messageParameters": {}, "timestamp": 1700000000}


async def process(config, client, *messages, token=TOKEN):
    return await inbound._process_poll_results(
        config, client, [(token, list(messages))], {token: 2}, {token: token})


async def reconcile(config, client, **kwargs):
    kwargs.setdefault("full_sweep", False)
    kwargs.setdefault("archive", True)
    return await inbound.reconcile_talk_rooms(
        config, client=client, open_poll=lambda _c, t, cur, _to: (t, cur), **kwargs)


def delivers(config, purpose="alert"):
    dests = delivery.resolve_destinations(config, "alice", purpose)
    return bool(refuse_shared_rooms(config, "alice", dests, purpose=purpose))


def is_shared(config, room):
    with db.get_db(config.db_path) as conn:
        return db.room_is_shared(conn, room)


@pytest.mark.parametrize("kind", [
    "user_added", "user_removed", "group_added", "group_removed",
    "circle_added", "circle_removed", "federated_user_added",
    "federated_user_removed", "phone_added", "phone_removed",
    "guests_allowed", "guests_disallowed",
])
async def test_a_membership_message_reads_the_roster_again(config, kind):
    room = register(config, [ALICE, BOT])
    inbound._participant_cache[TOKEN] = ([ALICE, BOT], time.monotonic())
    client = client_with([ALICE, BOB, BOT])
    assert delivers(config)

    assert await process(config, client, system(10, kind)) == []

    client.get_participants.assert_awaited_once_with(TOKEN)
    assert is_shared(config, room)
    assert not delivers(config)
    assert not delivers(config, "log")


async def test_any_other_system_message_reads_nothing(config):
    register(config, [ALICE, BOT])
    client = client_with([ALICE, BOB, BOT])
    await process(config, client, system(10, "conversation_renamed"),
                  system(11, "call_started"), system(12, "moderator_promoted"))
    client.get_participants.assert_not_awaited()
    assert delivers(config)


async def test_a_turn_after_a_join_in_the_same_batch_is_a_shared_one(config):
    room = register(config, [ALICE, BOT])
    client = client_with([ALICE, BOT])
    await process(config, client, turn(9, "hello"))
    client.get_participants.return_value = [ALICE, BOB, BOT]

    message = turn(11, "@bot what is on this week?")
    message["messageParameters"] = {"mention-user1": {"type": "user", "id": "bot"}}
    created = await process(config, client, system(10, "user_added"), message)

    assert is_shared(config, room)
    with db.get_db(config.db_path) as conn:
        task = db.get_task(conn, created[-1])
    # Bob is a user, so he is no guest here though he has not written yet.
    assert task.audience == "principals"


async def test_a_visitor_who_joins_in_the_same_batch_makes_it_mixed(config):
    register(config, [ALICE, BOT])
    client = client_with([ALICE, GUEST, BOT])
    message = turn(11, "@bot what is on this week?")
    message["messageParameters"] = {"mention-user1": {"type": "user", "id": "bot"}}
    created = await process(config, client, system(10, "user_added"), message)
    with db.get_db(config.db_path) as conn:
        assert db.get_task(conn, created[-1]).audience == "mixed"


async def _ask_after_a_join(config, roster):
    """Alice's room is linked to a group she and Bob are in; the groups her
    turn gets once `roster` answers the announced join."""
    room = register(config, [ALICE, BOT])
    with db.get_db(config.db_path) as conn:
        db.create_group(conn, "fam", kind="family", display_name="Fam",
                        created_by="operator")
        for user in ("alice", "bob"):
            db.add_group_member(conn, "fam", user, added_by="operator")
        db.set_room_group(conn, room, "fam")
    client = client_with(roster)
    if isinstance(roster, Exception):
        client.get_participants.side_effect = roster
    message = turn(11, "@bot what is on this week?")
    message["messageParameters"] = {"mention-user1": {"type": "user", "id": "bot"}}
    created = await process(config, client, system(10, "user_added"), message)
    with db.get_db(config.db_path) as conn:
        return task_group_ids(conn, db.get_task(conn, created[-1]))


@pytest.mark.parametrize(("roster", "groups"), [
    ([ALICE, BOB, BOT], ["fam"]),
    ([ALICE, BOB, GUEST, BOT], []),
    ([ALICE, BOB, NC_GROUP, NC_TEAM, BOT], ["fam"]),
    # Carol came with the Nextcloud group and has no account here.
    ([ALICE, BOB, CAROL, NC_GROUP, BOT], []),
    (httpx.ReadTimeout("slow"), []),
])
async def test_what_a_join_does_to_a_linked_rooms_group(config, roster, groups):
    assert await _ask_after_a_join(config, roster) == groups


@pytest.mark.parametrize("entry", [
    NC_GROUP, NC_TEAM, {**NC_GROUP, "actorId": "alice", "displayName": "Alice"},
])
async def test_a_nextcloud_group_on_the_list_is_nobody(config, entry):
    """Rows recorded for one before it was left out end with the next list."""
    room = register(config, [ALICE, BOT])
    ref = f"{entry['actorType']}/{entry['actorId']}"
    with db.get_db(config.db_path) as conn:
        db.upsert_room_participant(conn, room_token=room, surface="talk",
                                   surface_ref=ref, kind="guest")
    assert is_shared(config, room)

    client = client_with([ALICE, entry, BOT])
    created = await process(config, client, turn(11, "what is on this week?"))

    assert not is_shared(config, room)
    assert delivers(config)
    with db.get_db(config.db_path) as conn:
        present = [r["surface_ref"] for r in conn.execute(
            "SELECT surface_ref FROM room_participants WHERE surface = 'talk' "
            "AND left_at IS NULL")]
        # No third person, so she need not mention the bot.
        task = db.get_task(conn, created[-1])
    assert present == ["alice"]
    assert (task.audience, task.is_group_chat) == ("private", False)


@pytest.mark.parametrize("driver", ["fetch", "payload", "catch_up"])
async def test_every_signaling_entry_point_applies_a_join(config, driver):
    register(config, [ALICE, BOT])
    client = client_with([ALICE, BOB, BOT])
    messages = [system(10, "user_added")]
    client.fetch_messages_since.return_value = messages
    context = {"conv_type": 2, "display_name": TOKEN, "client": client}
    if driver == "payload":
        await inbound.ingest_relayed_comments(config, TOKEN, messages, **context)
    elif driver == "fetch":
        await inbound.poll_one_conversation(config, TOKEN, **context)
    else:
        await inbound.catch_up_conversation(config, TOKEN, **context)
    assert not delivers(config)


async def test_a_join_applies_in_a_room_switched_off(config):
    room = register(config, [ALICE, BOT])
    with db.get_db(config.db_path) as conn:
        conn.execute("INSERT INTO room_vetoes (room_token, person) VALUES (?, 'u:alice')",
                     (room,))
    await process(config, client_with([ALICE, BOB, BOT]), system(10, "user_added"))
    assert is_shared(config, room)


@pytest.mark.parametrize("answer", [httpx.ReadTimeout("slow"), []])
async def test_a_join_whose_roster_cannot_be_read_leaves_the_room_not_private(
        config, answer):
    room = register(config, [ALICE, BOT])
    inbound._participant_cache[TOKEN] = ([ALICE, BOT], time.monotonic())
    client = client_with(answer)
    if isinstance(answer, Exception):
        client.get_participants.side_effect = answer

    await process(config, client, system(10, "user_added"), turn(11, "one"), turn(12, "two"))
    # One failed read for the batch, not one per message under the write lock.
    assert client.get_participants.await_count == 1
    assert is_shared(config, room)
    assert not delivers(config)

    # The next pass asks again, on a cycle that is no sweep, and settles it.
    client.get_participants.side_effect = None
    client.get_participants.return_value = [ALICE, BOT]
    await reconcile(config, client, archive=False)
    assert not is_shared(config, room)
    assert delivers(config)


async def test_a_turn_with_a_fresh_roster_settles_an_unread_one(config):
    room = register(config, [ALICE, BOT])
    client = client_with([])
    client.get_participants.side_effect = httpx.ReadTimeout("slow")
    await process(config, client, system(10, "user_added"))
    assert is_shared(config, room)
    client.get_participants.side_effect = None
    client.get_participants.return_value = [ALICE, BOT]
    await process(config, client, turn(11, "hello"))
    assert not is_shared(config, room)


def visitor_turn(mid, text):
    return {**turn(mid, text), "actorId": "g1", "actorType": "guests",
            "actorDisplayName": "Visitor"}


def mention(mid, text):
    return {**turn(mid, f"{{mention-user1}} {text}"),
            "messageParameters": {"mention-user1": {"type": "user", "id": "bot"}}}


@pytest.mark.parametrize("age", [0, 60])
async def test_a_visitor_who_wrote_still_counts_while_the_roster_is_cached(config, age):
    """Talk announces nobody who enters by the link, so a cached roster lacks a
    visitor whose message was just handled."""
    room = register(config, [ALICE, BOT])
    inbound._participant_cache[TOKEN] = ([ALICE, BOT], time.monotonic() - age)
    client = client_with([ALICE, GUEST, BOT])

    await process(config, client, visitor_turn(10, "hello"))
    created = await process(config, client, mention(11, "what is on today?"))

    client.get_participants.assert_not_awaited()
    assert is_shared(config, room)
    assert not delivers(config)
    with db.get_db(config.db_path) as conn:
        assert [db.get_task(conn, t).audience for t in created] == ["mixed"]


async def test_a_visitor_on_no_cached_roster_keeps_the_groups_material_out(config):
    room = register(config, [ALICE, BOB, BOT])
    with db.get_db(config.db_path) as conn:
        db.create_group(conn, "band", kind="group", display_name="Band",
                        created_by="operator")
        for user in ("alice", "bob"):
            db.add_room_member(conn, room, user)
            db.add_group_member(conn, "band", user, added_by="operator")
        db.set_room_group(conn, room, "band")
    inbound._participant_cache[TOKEN] = ([ALICE, BOB, BOT], time.monotonic() - 60)
    client = client_with([ALICE, BOB, GUEST, BOT])

    async def groups_of_a_question(mid):
        created = await process(config, client, mention(mid, "what did we decide?"))
        with db.get_db(config.db_path) as conn:
            return task_group_ids(conn, db.get_task(conn, created[-1]))

    assert await groups_of_a_question(10) == ["band"]
    await process(config, client, visitor_turn(11, "hello"))
    assert await groups_of_a_question(12) == []


async def test_a_visitor_who_writes_while_the_pass_reads_the_roster_stays(config):
    """The pass's answer can predate a message handled while it was out."""
    room = register(config, [ALICE, BOT])
    inbound._participant_cache[TOKEN] = ([ALICE, BOT], time.monotonic() - 60)
    client = client_with([ALICE, BOT])
    asked = time.monotonic()
    await inbound._fetch_roster(client, TOKEN)
    await process(config, client, visitor_turn(10, "hello"))
    with db.get_db(config.db_path) as conn:
        inbound._apply_delivery_rosters(conn, config, {TOKEN: asked})
    assert is_shared(config, room)


async def test_a_visitor_who_writes_while_talk_fails_is_not_undone_by_the_pass(config):
    """The pass asked first and is answered last; the turn's own read failed."""
    room = register(config, [ALICE, BOT])
    client = client_with([ALICE, BOT])
    asked, answer = asyncio.Event(), asyncio.Event()

    async def slow(_token):
        asked.set()
        await answer.wait()
        return [ALICE, BOT]

    client.get_participants.side_effect = slow
    since = time.monotonic()
    out = asyncio.create_task(inbound._fetch_roster(client, TOKEN))
    await asked.wait()
    failing = client_with([])
    failing.get_participants.side_effect = httpx.ReadTimeout("slow")
    await process(config, failing, visitor_turn(10, "hello"))
    answer.set()
    await out
    with db.get_db(config.db_path) as conn:
        inbound._apply_delivery_rosters(conn, config, {TOKEN: since})
    assert is_shared(config, room)


@pytest.mark.parametrize("text", ["yes", "sure, see you at noon"])
async def test_a_plain_reply_after_a_visitor_wrote_leaves_the_question_open(config, text):
    """The room is shared by then, so only an addressed answer counts."""
    room = register(config, [ALICE, BOT])
    inbound._participant_cache[TOKEN] = ([ALICE, BOT], time.monotonic() - 60)
    client = client_with([ALICE, GUEST, BOT])
    with db.get_db(config.db_path) as conn:
        parked = db.create_task(conn, prompt="send it", user_id="alice",
                                source_type="talk", conversation_token=room)
        db.update_task_status(conn, parked, "running")
        db.set_task_confirmation(conn, parked, "Shall I send it?")

    await process(config, client, visitor_turn(10, "hello"))
    await process(config, client, turn(11, text))

    with db.get_db(config.db_path) as conn:
        assert db.get_task(conn, parked).status == "pending_confirmation"


async def test_a_bot_that_writes_is_not_put_on_the_roster(config):
    register(config, [ALICE, BOT])
    inbound._participant_cache[TOKEN] = ([ALICE, BOT], time.monotonic())
    await process(config, client_with([ALICE, BOT]), {
        **turn(10, "build passed"), "actorId": "b1", "actorType": "bots"})
    assert inbound._participant_cache[TOKEN][0] == [ALICE, BOT]


async def test_a_departure_is_recorded_however_late_the_roster_is_applied(config):
    """A slow classifier or a slow Talk stands between the request and the sync."""
    room = register(config, [ALICE, GUEST, BOT])
    assert is_shared(config, room)
    inbound._participant_cache[TOKEN] = ([ALICE, BOT], time.monotonic() - 40)
    await process(config, client_with([ALICE, BOT]), mention(10, "what is on today?"))
    assert not is_shared(config, room)


async def test_a_roster_read_again_takes_out_a_visitor_who_left(config):
    room = register(config, [ALICE, BOT])
    inbound._participant_cache[TOKEN] = ([ALICE, BOT], time.monotonic() - 60)
    client = client_with([ALICE, BOT])
    await process(config, client, visitor_turn(10, "hello"))
    assert is_shared(config, room)

    inbound._participant_cache[TOKEN] = (
        [ALICE, BOT], time.monotonic() - inbound._PARTICIPANT_CACHE_TTL - 1)
    await process(config, client, mention(11, "what is on today?"))

    client.get_participants.assert_awaited_once_with(TOKEN)
    assert not is_shared(config, room)


async def test_an_outage_alone_refuses_nothing(config):
    room = register(config, [ALICE, BOT])
    client = client_with([])
    client.get_participants.side_effect = httpx.ConnectError("down")
    await reconcile(config, client)
    await process(config, client, turn(11, "hello"))
    assert not is_shared(config, room)
    assert delivers(config)


async def test_the_pass_finds_a_join_no_message_announced(config):
    register(config, [ALICE, BOT])
    client = client_with([ALICE, GUEST, BOT])
    await reconcile(config, client)
    client.get_participants.assert_awaited_once_with(TOKEN)
    assert not delivers(config)


async def test_the_pass_reads_only_rooms_somebody_delivers_to(config):
    register(config, [ALICE, BOT])
    register(config, [ALICE, BOT], token="aliceother1")
    client = client_with([ALICE, BOT])
    client.list_conversations.return_value = [listed(TOKEN), listed("aliceother1")]
    await reconcile(config, client, archive=False)
    client.get_participants.assert_not_awaited()
    await reconcile(config, client)
    client.get_participants.assert_awaited_once_with(TOKEN)
    # A roster read moments ago is not read again, however often a pass runs.
    await reconcile(config, client)
    client.get_participants.assert_awaited_once_with(TOKEN)


async def test_an_empty_answer_does_not_replace_a_known_roster(config):
    register(config, [ALICE, BOT])
    known = ([ALICE, BOT], time.monotonic() - 100)
    inbound._participant_cache[TOKEN] = known
    await reconcile(config, client_with([]))
    assert inbound._participant_cache[TOKEN] == known
    assert delivers(config)


async def test_the_pass_stops_reading_when_talk_does_not_answer(config):
    register(config, [ALICE, BOT])
    register(config, [ALICE, BOT], token="alicelogs1")
    config.users["alice"].log_channel = "alicelogs1"
    client = client_with([])
    client.get_participants.side_effect = httpx.ReadTimeout("slow")
    client.list_conversations.return_value = [listed(TOKEN), listed("alicelogs1")]
    await reconcile(config, client)
    assert client.get_participants.await_count == 1


async def test_a_roster_requested_before_a_join_does_not_undo_it(config):
    """The pass's request is out while the event stream applies a join."""
    room = register(config, [ALICE, BOT])
    joined = client_with([ALICE, BOB, BOT])
    client = client_with(None)

    async def old_answer(_token):
        await process(config, joined, system(10, "user_added"))
        return [ALICE, BOT]

    client.get_participants.side_effect = old_answer
    await reconcile(config, client)
    assert is_shared(config, room)
    assert inbound._participant_cache[TOKEN][0] == [ALICE, BOB, BOT]


async def test_removing_the_other_person_makes_the_room_private_again(config):
    room = register(config, [ALICE, BOT])
    client = client_with([ALICE, BOB, BOT])
    await process(config, client, system(10, "user_added"))
    assert not delivers(config)
    client.get_participants.return_value = [ALICE, BOT]
    await process(config, client, system(11, "user_removed"))
    assert not is_shared(config, room)
    assert delivers(config)


@pytest.mark.parametrize("through", ["message", "message and turn", "pass"])
async def test_a_departed_recipient_is_taken_off_and_gets_nothing_there(
        config, through):
    room = register(config, [ALICE, BOB, BOT])
    client = client_with([BOB, BOT])
    if through == "message":
        await process(config, client, system(10, "user_removed"))
    elif through == "message and turn":
        await process(config, client, system(10, "user_removed"), turn(11, "ok", "bob"))
    else:
        await reconcile(config, client)
    client.get_participants.assert_awaited_once()
    # Bob is alone there now, so the room is no longer shared.
    assert not is_shared(config, room)
    assert not delivers(config)
    assert not delivers(config, "log")


def test_delivery_rooms_are_read_from_every_setting_that_names_one(config, tmp_path):
    tokens = ["routed1", "fallback1", "briefing1", "brieftarget1", "jobroom1",
              "jobtarget1", "homeroom1", "default1", "mine1"]
    refs = {}
    for token in tokens:
        refs[token] = register(config, [ALICE, BOT], token=token)
    config.users["alice"] = UserConfig(
        display_name="Alice", routing={"notification": "talk:routed1,email"},
        default_destination="talk:fallback1",
        briefings=[BriefingConfig(name="m", cron="0 7 * * *",
                                  conversation_token="briefing1",
                                  output=f"room:{refs['brieftarget1']}")],
    )
    with db.get_db(config.db_path) as conn:
        conn.execute(
            "INSERT INTO scheduled_jobs (user_id, name, cron_expression, prompt, "
            "conversation_token, output_target) VALUES "
            "('alice', 'j', '0 8 * * *', 'x', ?, 'talk:jobtarget1')",
            (refs["jobroom1"],),
        )
        conn.execute(
            "INSERT INTO user_profiles (user_id, default_room) VALUES ('alice', ?)",
            (refs["default1"],),
        )
        # Counting as shared does not take a default room off the list.
        db.mark_roster_unknown(conn, refs["default1"], "talk")
        conn.execute(
            "INSERT INTO assignments (user_id, slug, title, goal, budget, dir_relpath, "
            "state, home_room) VALUES ('alice', 's', 't', 'g', '{}', 'd', 'active', ?)",
            (refs["homeroom1"],),
        )
    assert talk_delivery_rooms(config) == set(tokens) - {"mine1"}


def test_delivery_rooms_include_the_heartbeat_files(config, monkeypatch):
    from istota import heartbeat
    monkeypatch.setattr(heartbeat, "load_heartbeat_config", lambda _c, user: (
        heartbeat.HeartbeatSettings(conversation_token="beat1"),
        [heartbeat.HeartbeatCheck(name="c", type="url-health", config={},
                                  channel="talk:beat2")],
    ) if user == "bob" else None)
    for token in ("beat1", "beat2"):
        register(config, [ALICE, BOT], token=token)
    assert {"beat1", "beat2"} <= talk_delivery_rooms(config)


def test_a_leg_into_an_unread_room_is_refused_and_no_other(config):
    room = register(config, [ALICE, BOT])
    register(config, [ALICE, BOT], token="aliceother1")
    with db.get_db(config.db_path) as conn:
        db.mark_roster_unknown(conn, room, "talk")
    kept = refuse_shared_rooms(
        config, "alice", [Destination("talk", TOKEN), Destination("talk", "aliceother1")],
        purpose="alert")
    assert [d.channel for d in kept] == ["aliceother1"]
