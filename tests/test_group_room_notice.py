"""What a room its group runs is told when the group's notes and files stay out."""

import pytest

from istota import db
from istota.config import Config, UserConfig
from istota.groups import room_notice
from istota.rooms import policy as room_policy
from tests.support.rooms import plain_talk_room

LEAD = 'I\'m not using the notes and files of the group "Website" here, because '


@pytest.fixture
def config(tmp_path):
    path = tmp_path / "state.db"
    db.init_db(path)
    return Config(db_path=path, users={
        "alice": UserConfig(display_name="Alice"), "dana": UserConfig(display_name="Dana"),
        "erin": UserConfig(display_name="Erin"), "frank": UserConfig(display_name="Frank"),
        "gina": UserConfig(display_name="Gina"), "hugo": UserConfig(display_name="@all"),
        "ivo@example.com": UserConfig(),
    })


@pytest.fixture
def conn(config):
    with db.get_db(config.db_path) as c:
        yield c


@pytest.fixture
def told(config, conn):
    """The text for a room with these people in it beside Alice."""
    db.create_group(conn, "website", kind="team", display_name="Website", created_by="operator")
    db.add_group_member(conn, "website", "alice", role="owner", added_by="operator")
    token = plain_talk_room(conn, "alice", name="Site").canonical

    def tell(*users, guests=(), bots=()):
        for user in users:
            db.add_room_member(conn, token, user, acknowledged=True)
        for number, name in enumerate(guests):
            db.upsert_room_participant(conn, room_token=token, surface="talk", kind="guest",
                                       surface_ref=f"guests/{number}", display_name=name)
        for name in bots:
            db.upsert_room_participant(conn, room_token=token, surface="talk", kind="agent",
                                       surface_ref=f"bots/{name}", display_name=name)
        gap = room_policy.audience_gap(conn, token, "website")
        return room_notice.audience_text(conn, config, "website", gap)

    return tell


def test_a_user_outside_the_group(told):
    assert told("dana") == (
        LEAD + "Dana isn't in that group. An owner can add Dana on the Groups page.")


def test_somebody_who_matches_no_user(told):
    assert told(guests=["Dana Rossi"]) == (
        LEAD + "I can't match Dana Rossi to anyone in that group.")


def test_another_bot(told):
    assert told(bots=["Helper"]) == (
        LEAD + "another bot reads this room. A new conversation without it would work.")


def test_at_most_three_names_users_first(told):
    assert told("dana", "erin", guests=["Max", "Lea", "Tom"], bots=["Helper"]) == (
        LEAD + "these people aren't in that group: Dana, Erin. An owner can add them on the "
        "Groups page. I also can't match Max and 2 others to anyone in that group. "
        "Another bot reads this room too. A new conversation without it would work.")


def test_the_others_are_counted(told):
    assert told("dana", "erin", "frank", "gina", guests=["Max"]) == (
        LEAD + "these people aren't in that group: Dana, Erin, Frank and one other. An owner "
        "can add them on the Groups page. There is also someone here I can't identify.")


@pytest.mark.parametrize("name", [
    None, "", "  ", "\u200b\u2060", "@all", "Dana\n@all", "＠all", "dana@example.com",
    "[Dana](https://example.com)", "see https://example.com", "www.example", "example.com",
    "+1 (555) 000-1111", "Dana 555 000 1111", "`Dana`", "{mention-user1}", "Da\u202ena",
])
def test_a_name_that_could_act_or_identify_is_never_shown(told, name):
    assert told(guests=[name]) == LEAD + "there is someone here I can't identify."


@pytest.mark.parametrize(("name", "shown"), [
    ("Dana\nRossi", "Dana Rossi"), ("<b>Dana</b>", "b Dana /b"), ("Dana (work)", "Dana (work)"),
    ("J. Rossi 2", "J. Rossi 2"), ("D" * 5000, "D" * 80), ("Dana 👩‍💻", "Dana 👩‍💻"),
])
def test_a_plain_name_is_one_short_line(told, name, shown):
    assert told(guests=[name]) == LEAD + f"I can't match {shown} to anyone in that group."


@pytest.mark.parametrize(("user", "shown"), [("hugo", "hugo"), ("ivo@example.com", None)])
def test_a_user_with_an_unusable_name_goes_by_their_id_if_that_can_be_shown(told, user, shown):
    if shown:
        assert f"because {shown} isn't in that group" in told(user)
    else:
        assert told(user) == (LEAD + "someone here isn't in that group. An owner can add them "
                              "on the Groups page.")


def test_an_unread_list_alone_says_nothing(config, conn, told):
    told("dana")
    db.add_group_member(conn, "website", "dana", added_by="operator")
    token = conn.execute("SELECT token FROM rooms").fetchone()[0]
    db.mark_roster_unknown(conn, token, "talk")
    assert told() is None
