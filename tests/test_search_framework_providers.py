"""Framework providers use live membership and the existing memory index."""

import time
from unittest.mock import patch

import pytest

from istota import db
from istota.lib.text_match import parse_query
from istota.search.core import SearchContext
from tests.test_web_app import _make_config


def chunk(conn, user, kind, content, source="note.md"):
    return conn.execute(
        "INSERT INTO memory_chunks (user_id, source_type, source_id, chunk_index, content, content_hash) VALUES (?, ?, ?, 0, ?, ?)",
        (user, kind, source, content, content),
    ).lastrowid


def room(conn, token, user, name):
    conn.execute("INSERT INTO rooms (token, user_id, name, origin) VALUES (?, ?, ?, 'web')", (token, user, name))
    conn.execute("INSERT INTO room_members (room_token, user_id) VALUES (?, ?)", (token, user))


@pytest.fixture
def ctx(tmp_path):
    return SearchContext(_make_config(tmp_path), "alice", time.monotonic() + 10)


def test_memory_alias_scope_and_vector_disabled(ctx):
    from istota.search.framework import memory
    with db.get_db(ctx.config.db_path) as conn:
        room(conn, "current", "alice", "Falcon room")
        conn.execute("INSERT INTO room_token_migration VALUES ('legacy', 'current', '2026-01-01')")
        alias = chunk(conn, "channel:legacy", "channel_memory_durable", "falcon alias")
        own = chunk(conn, "alice", "memory_file", "falcon own")
        chunk(conn, "alice", "conversation", "falcon transcript")
        chunk(conn, "alice", "skill_overlay", "falcon instruction")
        chunk(conn, "bob", "memory_file", "falcon secret")
    with patch("istota.memory.search.embed_text", side_effect=AssertionError("embedding loaded")):
        result = memory(ctx, parse_query("falcon"), "strict", 20, 0)
    assert {h.id for h in result.hits} == {f"memory:{alias}", f"memory:{own}"}
    alias_hit = next(h for h in result.hits if h.id == f"memory:{alias}")
    assert alias_hit.link == {"type": "route", "path": "/chat/", "params": {"room": "current"}}
    assert alias_hit.title == "CHANNEL.md · Falcon room"
    assert next(h for h in result.hits if h.id == f"memory:{own}").link is None
    with db.get_db(ctx.config.db_path) as conn:
        conn.execute("DELETE FROM room_members WHERE room_token='current'")
    assert [h.id for h in memory(ctx, parse_query("falcon"), "strict", 20, 0).hits] == [f"memory:{own}"]


def test_a_dated_memory_keeps_its_day_in_every_time_zone(ctx):
    """Midnight UTC would show as the day before in a browser west of it."""
    from istota.search.framework import memory

    with db.get_db(ctx.config.db_path) as conn:
        dated = chunk(conn, "alice", "memory_file", "falcon walk", "2026-01-05.md")
        noted = chunk(conn, "alice", "memory_file", "falcon note")
        conn.execute("UPDATE memory_chunks SET created_at = '2026-01-05 00:00:00' WHERE id = ?", (dated,))
        conn.execute("UPDATE memory_chunks SET created_at = '2026-01-05 09:30:00' WHERE id = ?", (noted,))
    hits = memory(ctx, parse_query("falcon"), "strict", 20, 0).hits
    assert {h.id: h.date for h in hits} == {
        f"memory:{dated}": "2026-01-05", f"memory:{noted}": "2026-01-05T09:30:00Z"}


def test_memory_finds_a_query_with_an_unclosed_quote(ctx):
    """ISSUE-1150: `parse_query` keeps an unclosed quote in the term, and the
    memory index quoted it raw, so FTS5 refused the query and the group was
    empty while the Chats group answered."""
    from istota.search.framework import memory
    with db.get_db(ctx.config.db_path) as conn:
        own = chunk(conn, "alice", "memory_file", "the falcon desk")
    terms = parse_query('"falcon')
    assert [t.text for t in terms] == ['"falcon']
    assert [h.id for h in memory(ctx, terms, "strict", 20, 0).hits] == [f"memory:{own}"]


def test_rooms_display_name_and_facts_current_only(ctx):
    from istota.search.framework import facts, rooms
    with db.get_db(ctx.config.db_path) as conn:
        room(conn, "current", "alice", "Falcon room")
        room(conn, "private", "bob", "Falcon private")
        conn.execute("INSERT INTO web_chat_rooms (token,user_id,name) VALUES ('current','alice','Old handle')")
        conn.execute("INSERT INTO knowledge_facts (user_id,subject,predicate,object,valid_until) VALUES ('alice','falcon','is','current',NULL), ('alice','falcon','was','expired','2000-01-01'), ('bob','falcon','is','secret',NULL)")
    result = rooms(ctx, parse_query("falcon"), "strict", 5, 0)
    assert [h.title for h in result.hits] == ["Falcon room"]
    assert rooms(ctx, parse_query("Old handle"), "strict", 5, 0).hits == []
    result = facts(ctx, parse_query("falcon"), "strict", 5, 0)
    assert [h.title for h in result.hits] == ["falcon is current"]
    assert result.hits[0].link is None


def test_memory_file_links_are_scoped(ctx):
    from istota.search.framework import memory
    root = ctx.config.workspace_root("alice")
    root.mkdir(parents=True)
    path = root / "note.md"
    path.write_text("falcon")
    with db.get_db(ctx.config.db_path) as conn:
        chunk(conn, "alice", "memory_file", "falcon file", str(path))
    result = memory(ctx, parse_query("falcon"), "strict", 5, 0)
    assert result.hits[0].link == {"type": "file", "path": "/Users/alice/note.md"}



def test_chats_badges_author_label_and_paging(ctx):
    from istota.search.framework import chats
    with db.get_db(ctx.config.db_path) as conn:
        room(conn, "shared", "alice", "Falcon room")
        conn.execute("INSERT INTO room_members (room_token,user_id) VALUES ('shared','bob')")
        first = db.add_message(conn, "shared", role="user", body="falcon invoice", origin_surface="web", author_user_id="bob", author_label="Guest")
        db.add_message(conn, "shared", role="assistant", body="falcon invoice", origin_surface="web")
        conn.execute("INSERT INTO message_stars (message_id,user_id) VALUES (?, 'alice')", (first,))
    result = chats(ctx, parse_query("falcon"), "strict", 1, 0)
    assert result.has_more is True
    assert result.hits[0].subtitle == ctx.config.bot_name
    result = chats(ctx, parse_query("falcon"), "strict", 1, 1)
    assert result.has_more is False
    assert result.hits[0].subtitle == "Guest"
    assert result.hits[0].badges == ["shared", "starred"]
    assert result.hits[0].link["params"]["msg"] == str(first)
    with db.get_db(ctx.config.db_path) as conn:
        stamp = conn.execute("SELECT created_at FROM messages WHERE id=?", (first,)).fetchone()[0]
    assert result.hits[0].cursor == {"ts": stamp, "id": first}
    assert result.hits[0].link["params"]["ts"] == stamp


def test_an_archived_room_is_found_and_marked(ctx):
    """In the three groups that read rooms. A room that is dead on its surface,
    an unlisted email thread and an incognito room are found by none of them,
    and archiving the last two does not change that."""
    from istota.search.framework import chats, memory, rooms
    with db.get_db(ctx.config.db_path) as conn:
        for token in ("live", "archived", "dead", "hidden", "incognito"):
            room(conn, token, "alice", "Falcon " + token)
            chunk(conn, "channel:" + token, "channel_memory", "falcon " + token)
            db.add_message(conn, token, role="user", body="falcon " + token, origin_surface="web")
        conn.execute("INSERT INTO room_bindings (room_token,surface,surface_ref) VALUES ('hidden','email','thread@example.com')")
        conn.execute("UPDATE rooms SET incognito=1 WHERE token='incognito'")
        db.set_room_archived(conn, "dead", True)
        for token in ("archived", "hidden", "incognito"):
            db.set_room_archived_for(conn, token, "alice", True)
    for provider in (chats, rooms, memory):
        hits = provider(ctx, parse_query("falcon"), "strict", 10, 0).hits
        assert {h.link["params"]["room"]: h.badges for h in hits} == {
            "live": [], "archived": ["archived"]}, provider.__name__


def test_a_joined_turn_is_no_memory_hit_and_a_rooms_note_names_its_room(ctx):
    """The provider reads a hit's `user_id` as its room, so a joined row, whose
    room is in the other column, must never be one of its hits."""
    from istota.search.framework import memory
    with db.get_db(ctx.config.db_path) as conn:
        room(conn, "garden", "alice", "Garden")
        turn = chunk(conn, "alice", "conversation", "falcon turn", "7")
        conn.execute("UPDATE memory_chunks SET room_namespace='channel:garden' WHERE id=?", (turn,))
        note = chunk(conn, "channel:garden", "channel_memory", "falcon note", "2026-01-02.md")
    hits = memory(ctx, parse_query("falcon"), "strict", 5, 0).hits
    assert [(h.id, h.title) for h in hits] == [(f"memory:{note}", "2026-01-02 · Garden")]


def test_fact_calendar_dates_stay_dates(ctx):
    from istota.search.framework import facts
    with db.get_db(ctx.config.db_path) as conn:
        conn.execute("INSERT INTO knowledge_facts (user_id,subject,predicate,object,valid_from) VALUES ('alice','falcon','is','current','2026-01-04')")
    assert facts(ctx, parse_query("falcon"), "strict", 5, 0).hits[0].date == "2026-01-04"


def relic(conn, relic_id, user, slug, title, saved="2026-12-01 10:00:00"):
    conn.execute(
        "INSERT INTO relics (id, user_id, slug, title, source_path, size, digest, updated_at) "
        "VALUES (?, ?, ?, ?, '/srv/falcon.html', 1, '', ?)",
        (relic_id * 16, user, slug, title, saved),
    )


def test_relics_match_by_title_and_name_for_their_owner(ctx):
    from istota.search.framework import relics
    with db.get_db(ctx.config.db_path) as conn:
        relic(conn, "a", "alice", "trip-plan", "Wycieczka do Łodzi")
        relic(conn, "b", "alice", "reading-log", "Books", "2026-12-02 10:00:00")
        relic(conn, "c", "bob", "trip-plan", "Wycieczka do Łodzi")
    [hit] = relics(ctx, parse_query("lodz"), "strict", 5, 0).hits
    assert (hit.id, hit.title, hit.snippet, hit.date) == (
        "relics:" + "a" * 16, "Wycieczka do Łodzi", "Wycieczka do Łodzi", "2026-12-01T10:00:00Z")
    assert [hit.snippet[lo:hi] for lo, hi in hit.highlights] == ["Łodz"]
    assert hit.link == {"type": "relic", "id": "a" * 16}
    [hit] = relics(ctx, parse_query("reading"), "strict", 5, 0).hits
    assert (hit.title, hit.snippet, hit.highlights) == ("Books", "reading-log", [[0, 7]])
    # One word in the title, one in the name; and the path is not searched.
    assert len(relics(ctx, parse_query("lodz trip"), "strict", 5, 0).hits) == 1
    assert relics(ctx, parse_query("falcon"), "strict", 5, 0).hits == []


def test_relics_page_with_the_last_saved_first(ctx):
    from istota.search.framework import relics
    with db.get_db(ctx.config.db_path) as conn:
        for n, letter in enumerate("abc", start=1):
            relic(conn, letter, "alice", f"log-{letter}", "Log", f"2026-12-0{n} 10:00:00")
    first = relics(ctx, parse_query("log"), "strict", 2, 0)
    rest = relics(ctx, parse_query("log"), "strict", 2, 2)
    assert [h.id[-1] for h in first.hits] == ["c", "b"] and first.has_more
    assert [h.id[-1] for h in rest.hits] == ["a"] and not rest.has_more


@pytest.fixture
def lent(ctx):
    """Bob shares one frozen version with alice, saves another, and shares two more that follow their relic."""
    from istota.config import UserConfig
    from istota.relics import store
    ctx.config.users = {"alice": UserConfig(), "bob": UserConfig(display_name="Robert"), "carol": UserConfig()}
    path = ctx.config.db_path

    def save(slug, title):
        return store.save(path, "bob", slug=slug, title=title, source_path=f"{slug}.html",
                          content=title.encode(), max_per_user=50)

    def share(relic, reader, *, follows):
        with db.get_db(path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            store.share(conn, path, "bob", relic.id, digest=relic.digest, follows=follows, days=30, via="web",
                        readers=[store.Reader("user", reader)], by_link=False, together=False)
        return relic

    frozen = share(save("ferry-times", "Trip to Łódź"), "alice", follows=False)
    live = share(save("notes", "Draft"), "alice", follows=True)
    share(save("trip-secret", "Trip for carol"), "carol", follows=False)
    save("trip-own", "Trip of bob alone")
    with db.get_db(path) as conn:
        conn.execute("UPDATE relic_shares SET created_at = '2026-12-05 10:00:00' WHERE relic_id = ?", (frozen.id,))
        conn.execute("UPDATE relic_shares SET created_at = '2026-12-03 10:00:00' WHERE relic_id = ?", (live.id,))
    save("ferry-times", "Surprise party")
    save("notes", "Trip notes")
    return frozen, live


def test_relics_shared_with_the_user_match_by_the_title_they_are_served(ctx, lent):
    from istota.search.framework import relics
    frozen, live = lent
    [hit] = relics(ctx, parse_query("lodz"), "strict", 5, 0).hits
    assert (hit.id, hit.title, hit.subtitle, hit.snippet, hit.date) == (
        f"relics:{frozen.id}", "Trip to Łódź", "Shared by Robert", "Trip to Łódź", "2026-12-05T10:00:00Z")
    assert hit.link == {"type": "relic", "id": frozen.id}
    # One that follows its relic has the title it has now.
    [hit] = relics(ctx, parse_query("notes"), "strict", 5, 0).hits
    assert (hit.title, hit.date) == ("Trip notes", "2026-12-03T10:00:00Z")
    assert hit.link == {"type": "relic", "id": live.id}


@pytest.mark.parametrize("query", ["surprise", "ferry", "secret", "alone", "bob"])
def test_a_search_tells_nothing_of_what_was_not_shared(ctx, lent, query):
    """A newer version of a frozen share, the name its owner's agent gave it, and other people's relics."""
    from istota.search.framework import relics
    for mode in ("strict", "relaxed"):
        assert relics(ctx, parse_query(query), mode, 5, 0).hits == []


def test_own_and_shared_relics_page_as_one_list(ctx, lent):
    from istota.search.framework import relics
    frozen, live = lent
    with db.get_db(ctx.config.db_path) as conn:
        relic(conn, "a", "alice", "my-trip", "My trip", "2026-12-04 10:00:00")
    pages = [relics(ctx, parse_query("trip"), "strict", 1, offset) for offset in range(3)]
    assert [hit.id for page in pages for hit in page.hits] == [
        f"relics:{frozen.id}", "relics:" + "a" * 16, f"relics:{live.id}"]
    assert [page.has_more for page in pages] == [True, True, False]
    assert pages[1].hits[0].subtitle is None


def test_relics_switched_off_are_not_found(ctx):
    from istota.search.framework import relics
    with db.get_db(ctx.config.db_path) as conn:
        relic(conn, "a", "alice", "trip-plan", "Trip")
    assert len(relics(ctx, parse_query("trip"), "strict", 5, 0).hits) == 1
    ctx.config.relics.enabled = False
    assert relics(ctx, parse_query("trip"), "strict", 5, 0).hits == []
