import time

import pytest

from istota.config import Config, UserConfig
from istota.lib.text_match import parse_query
from istota.modules import module_loader
from istota.search.core import SearchContext, run_search
from istota.location import db


@pytest.fixture
def config(tmp_path):
    cfg = Config(db_path=tmp_path / "framework.db", workspace_mount_path=tmp_path / "mount",
                 users={"alice": UserConfig(), "bob": UserConfig()})
    cfg.workspace_mount_path.mkdir()
    return cfg


def populate(config, user="alice"):
    _, resolve, connect, _ = module_loader("location")
    ctx = resolve(user, config)
    db.init_db(ctx.db_path)
    return connect(ctx.db_path)


def search(config, query, limit=25, offset=0):
    from istota.location.search import PROVIDER
    return PROVIDER.run(SearchContext(config, "alice", time.monotonic() + 2),
                        parse_query(query), "strict", limit, offset)


async def test_missing_and_disabled_module(config):
    result = await run_search(config, "alice", "falcon", sources=["location"])
    assert result["groups"][0]["results"] == []
    assert result["groups"][0]["error"] is None
    assert not module_loader("location")[1]("alice", config).db_path.exists()
    config.users["alice"].disabled_modules = ["location"]
    assert (await run_search(config, "alice", "falcon", sources=["location"]))["groups"] == []


async def test_places_columns_scope_links_and_paging(config):
    for user in ("alice", "bob"):
        with populate(config, user) as conn:
            for name, category, notes in ((f"{user} Falcon", None, None),
                                          ("Alpha", "falcon", None),
                                          ("Beta", None, "Falcon 50% complete")):
                conn.execute("INSERT INTO places(name, category, notes, lat, lon) VALUES (?, ?, ?, 0, 0)",
                             (name, category, notes))
            conn.commit()
    result = search(config, "falcon", limit=2)
    assert [h.title for h in result.hits] == ["alice Falcon", "Alpha"]
    assert result.has_more
    assert result.hits[0].subtitle is None
    assert result.hits[1].subtitle == "falcon"
    assert result.hits[1].link == {"type": "route", "path": "/location/", "params": {"place": "2"}}
    second = search(config, "falcon", limit=2, offset=2)
    assert [h.title for h in second.hits] == ["Beta"]
    assert not second.has_more
    assert search(config, "50%").hits[0].title == "Beta"
    group = (await run_search(config, "alice", "falcon absent", sources=["location"]))["groups"][0]
    assert group["relaxed"] and group["error"] is None
    assert len(group["results"]) == 3


def add_places(config, places):
    with populate(config) as conn:
        for name, category, notes in places:
            conn.execute("INSERT INTO places(name, category, notes, lat, lon) VALUES (?, ?, ?, 0, 0)",
                         (name, category, notes))
        conn.commit()


def test_folded_matches_are_found_and_highlighted(config):
    add_places(config, [("Bułkę za Bułkę", "bakery", None),
                        ("Łódź Kaliska", "station", None),
                        ("Corner Shop", None, None)])
    bulke = search(config, "bulke")
    assert [h.title for h in bulke.hits] == ["Bułkę za Bułkę"]
    assert bulke.hits[0].snippet == "Bułkę za Bułkę bakery"
    assert bulke.hits[0].highlights == [[0, 5], [9, 14]]
    lodz = search(config, "LODZ")
    assert [h.title for h in lodz.hits] == ["Łódź Kaliska"]
    assert lodz.hits[0].highlights == [[0, 4]]


def test_name_match_ranks_before_a_notes_match(config):
    add_places(config, [("Aardvark Cafe", None, "ul. Polna 5, ramen counter"),
                        ("Zebra Ramen", None, None),
                        ("Ramen", "noodles", None)])
    result = search(config, "ramen")
    assert [h.title for h in result.hits] == ["Ramen", "Zebra Ramen", "Aardvark Cafe"]


def test_paging_covers_the_ranked_list_once(config):
    add_places(config, [(f"Place {i:02d}", None, None) for i in range(5)]
               + [(f"Other {i:02d}", None, "place in notes") for i in range(3)])
    first = search(config, "place", limit=5)
    second = search(config, "place", limit=5, offset=5)
    assert first.has_more and not second.has_more
    titles = [h.title for h in first.hits + second.hits]
    assert titles == [f"Place {i:02d}" for i in range(5)] + [f"Other {i:02d}" for i in range(3)]
    assert len(set(titles)) == 8
    exact = search(config, "place", limit=8)
    assert not exact.has_more and len(exact.hits) == 8


async def test_relaxed_pass_returns_partial_folded_matches(config):
    add_places(config, [("Łódź Fabryczna", None, None), ("Elsewhere", None, None)])
    group = (await run_search(config, "alice", "lodz absent", sources=["location"]))["groups"][0]
    assert group["relaxed"] and group["error"] is None
    assert [r["title"] for r in group["results"]] == ["Łódź Fabryczna"]
