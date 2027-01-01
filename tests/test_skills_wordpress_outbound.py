"""Which WordPress writes the outbound checkpoint hears of, and what it may stop.

Every write goes through `WordPressClient.request`, which asks unless the verb says that
its result is not public, or is a delete. Driven through `main` with the fake site of
`tests/test_skills_wordpress.py` and a real checkpoint.
"""

from __future__ import annotations

import json

import pytest

from istota.skills.wordpress.common import reaches_readers
from tests import test_skills_wordpress as base
from tests.support.share_attempt import share_attempt
from tests.test_skills_wordpress import HOST, Posts, run
from tests.test_skills_wordpress_admin import ability
from tests.test_skills_wordpress_connector import Connector
from tests.test_skills_wordpress_fields import Fields, edit
from tests.test_skills_wordpress_media import UPDATE_SCHEMA, Media, own, writes

env = base.env


@pytest.fixture
def attempt(env, monkeypatch):
    with share_attempt(env.config, monkeypatch, "fix the typo") as attempt:
        yield attempt


def published(times: int) -> dict:
    return {"public": (times, 0, None)} if times else {}


@pytest.mark.parametrize("status,reached", [
    ("draft", False), ("pending", False), ("auto-draft", False), ("private", False),
    ("trash", False), ("publish", True), ("future", True), ("inherit", True),
    ("on-hold", True), (None, True), ({"raw": "draft"}, True),
])
def test_what_an_unknown_status_counts_as(status, reached):
    assert reaches_readers(status) is reached


class TestPosts:
    @pytest.fixture
    def posts(self, env):
        return Posts(env.site)

    @pytest.mark.parametrize("status", ["draft", "pending"])
    def test_a_new_draft(self, env, posts, attempt, capsys, status):
        code, out = run(["create", "--type", "post", "--title", "x", "--status", status], capsys)
        assert code == 0, out
        assert attempt.rows() == {}

    @pytest.mark.parametrize("now,sent,times", [
        ("draft", None, 0),
        ("pending", "draft", 0),
        ("private", None, 0),
        ("publish", "draft", 0),
        ("draft", "private", 0),
        ("publish", None, 1),
        ("draft", "publish", 1),
        ("draft", "future", 1),
        ("private", "publish", 1),
        ("on-hold", None, 1),
    ])
    def test_an_update_counts_by_the_status_it_leaves(
        self, env, posts, attempt, capsys, now, sent, times,
    ):
        posts.add(status=now)
        status = ["--status", sent] if sent else []
        status += ["--date", "2031-01-01T09:00:00"] if sent == "future" else []
        code, out = run(
            ["update", "--id", "50", "--type", "post", "--title", "x", *status, "--confirmed"], capsys)
        assert code == 0, out
        assert attempt.rows() == published(times)

    def test_publishing_and_taking_away(self, env, posts, attempt, capsys):
        posts.add(status="draft")
        assert run(["publish", "--id", "50", "--type", "post", "--confirmed"], capsys)[0] == 0
        assert run(["delete", "--id", "50", "--type", "post", "--confirmed"], capsys)[0] == 0
        assert attempt.rows() == published(1)

    def test_reading_asks_nothing(self, env, posts, attempt, capsys):
        posts.add(status="publish")
        assert run(["get", "--id", "50", "--type", "post"], capsys)[0] == 0
        assert attempt.rows() == {}


class TestTheOtherVerbs:
    def test_an_image_has_an_address_even_in_a_draft(self, env, attempt, capsys):
        Media(env.site)
        env.site.routes[("OPTIONS", "/wp-json/wp/v2/posts")] = UPDATE_SCHEMA
        Posts(env.site)
        code, out = run(["create", "--type", "post", "--title", "x",
                         "--featured-image", str(own(env, "a.png"))], capsys)
        assert code == 0, out
        assert attempt.rows() == published(1)

    def test_accounts_and_plugins_are_not_for_readers(self, env, attempt, capsys):
        account = {"id": 7, "username": "anna", "roles": ["author"], "email": "anna@example.org"}
        plugins = "/wp-json/wp/v2/plugins"
        plugin = {"plugin": "garden/garden", "status": "inactive", "name": "Garden"}
        env.site.routes.update({
            ("POST", "/wp-json/wp/v2/users"): account,
            ("GET", "/wp-json/wp/v2/users/7"): account,
            ("POST", "/wp-json/wp/v2/users/7"): account,
            ("GET", plugins): [],
            ("POST", plugins): plugin,
            ("GET", f"{plugins}/garden/garden"): plugin,
            ("POST", f"{plugins}/garden/garden"): {**plugin, "status": "active"},
        })
        for argv in (
            ["users", "create", "--username", "anna", "--email", "anna@example.org", "--role", "author"],
            ["users", "update", "--id", "7", "--email", "anna.berg@example.org", "--role", "editor"],
            ["plugins", "install", "--slug", "garden"],
            ["plugins", "activate", "--plugin", "garden/garden"],
        ):
            code, out = run([*argv, "--confirmed"], capsys)
            assert code == 0, out
        assert len(writes(env.site)) == 4
        assert attempt.rows() == {}

    def test_the_name_of_an_author_stands_on_the_site(self, env, attempt, capsys):
        account = {"id": 7, "username": "anna", "name": "Anna", "roles": ["author"]}
        env.site.routes.update({
            ("GET", "/wp-json/wp/v2/users/7"): account, ("POST", "/wp-json/wp/v2/users/7"): account})
        code, out = run(["users", "update", "--id", "7", "--name", "Anna Berg", "--confirmed"], capsys)
        assert code == 0, out
        assert attempt.rows() == published(1)

    @pytest.mark.parametrize("notes,method,times", [
        ({}, "POST", 1),
        ({"destructive": True}, "POST", 1),
        # The site chooses the method by what it says of the ability, so the method tells nothing.
        ({"destructive": True, "idempotent": True}, "DELETE", 1),
        ({"readonly": True}, "GET", 0),
    ])
    def test_an_ability_asks_unless_it_only_reads(self, env, attempt, capsys, notes, method, times):
        calls = ability(env, **notes)
        code, out = run(["abilities", "run", "acme/do-thing", "--confirmed"], capsys)
        assert code == 0, out
        assert [call.method for call in calls] == [method]
        assert attempt.rows() == published(times)

    @pytest.mark.parametrize("method,times", [("POST", 1), ("PUT", 1), ("PATCH", 1), ("DELETE", 0), ("GET", 0)])
    def test_a_raw_route(self, env, attempt, capsys, method, times):
        env.site.routes[(method, "/wp-json/acme/v1/thing")] = {"ok": True}
        code, out = run(["rest", method, "acme/v1/thing", "--confirmed"], capsys)
        assert code == 0, out
        assert attempt.rows() == published(times)

    def test_an_options_page(self, env, attempt, capsys):
        Connector(env.site)
        path = env.mount / "Users" / "alice" / "options.json"
        path.write_text(json.dumps({"frontend_url": "https://new.example.test"}))
        assert run(["options", "get", "--page", "acf-options"], capsys)[0] == 0
        code, out = run(["options", "update", "--page", "acf-options", "--acf-file", str(path),
                         "--confirmed"], capsys)
        assert code == 0, out
        assert attempt.rows() == published(1)

    @pytest.mark.parametrize("status,target,times", [
        ("draft", ("--id", "4580"), 0),
        ("private", ("--id", "4580"), 0),
        ("publish", ("--id", "4580"), 1),
        ("draft", ("--page", "acf-options"), 1),
    ])
    def test_a_field_counts_as_the_post_it_is_in(self, env, attempt, capsys, status, target, times):
        Fields(env.site, status=status)
        code, out = run(edit("--set", 'blocks/1/body="Hello"', target=target) + ["--confirmed"], capsys)
        assert code == 0, out
        assert attempt.rows() == published(times)


class TestTheQuestion:
    # No prompt here has a word that asks for something public.
    @pytest.mark.parametrize("name,blog,named_by", [
        (HOST, [], "user"),
        ("net", [], "user"),
        ("garden.example", ["--blog", "garden.example"], "user"),
        ("garden.example", [], None),
    ])
    def test_naming_the_site_asks_for_it(self, env, monkeypatch, capsys, name, blog, named_by):
        env.vault["wordpress_net"][1].append("garden.example")
        here = "https://garden.example"
        env.site.routes[("GET", "/wp-json/")] = {"url": here, "home": here}
        env.site.routes[("POST", "/wp-json/acme/v1/thing")] = {"ok": True}
        with share_attempt(env.config, monkeypatch, f"fix the typo on {name}") as attempt:
            code, out = run(["rest", "POST", "acme/v1/thing", "--site", "net", *blog, "--confirmed"],
                            capsys)
            assert code == 0, out
            assert attempt.rows() == {"public": (1, 0, named_by)}

    @pytest.mark.parametrize("argv", [
        ["rest", "POST", "acme/v1/thing", "--confirmed"],
        ["media", "upload", "--file", "a.png"],
        ["update", "--id", "50", "--type", "post", "--title", "x", "--confirmed"],
    ])
    def test_a_refusal_sends_nothing(self, env, attempt, capsys, caplog, argv):
        """An upload included, which has words of its own for an `OSError`."""
        Media(env.site)
        Posts(env.site).add(status="publish")
        argv = [str(own(env, "a.png")) if part == "a.png" else part for part in argv]
        attempt.refuse()
        code, out = run(argv, capsys)
        assert (code, out["reason"]) == (1, "outbound_refused")
        assert out["error"].startswith("outbound_refused:")
        assert writes(env.site) == []
        assert "public" not in json.dumps(out) + caplog.text
        assert attempt.rows() == {"public": (0, 1, None)}

    def test_an_address_is_not_looked_up_for_a_refused_write(self, env, attempt, capsys):
        attempt.refuse()
        run(["rest", "POST", "acme/v1/thing", "--confirmed"], capsys)
        assert env.resolved == []

    def test_a_host_the_password_is_not_bound_to_is_not_asked_about(self, env, attempt, capsys):
        env.vault["wordpress_blog"][1][:] = ["elsewhere.example.test"]
        code, out = run(["rest", "POST", "acme/v1/thing", "--confirmed"], capsys)
        assert (code, out["reason"]) == (1, "credential_host_mismatch")
        assert attempt.rows() == {}

    def test_a_dead_socket_stops_nothing(self, env, attempt, capsys):
        env.site.routes[("POST", "/wp-json/acme/v1/thing")] = {"ok": True}
        attempt.lose_the_socket()
        assert run(["rest", "POST", "acme/v1/thing", "--confirmed"], capsys)[0] == 0
        assert len(writes(env.site)) == 1
