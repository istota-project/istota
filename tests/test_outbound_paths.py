"""Every way out of a task is in `outbound.paths`, and every sender in the source has
been looked at.

The guard reads the source. The hook of the skill commands runs in processes of its own,
since an audit hook stays in a process for good.
"""

from __future__ import annotations

import ast
import inspect
import json
import os
import re
import subprocess
import sys
import tempfile
import textwrap
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from istota import db
from istota.outbound import lookups
from istota.outbound.checkpoint import Checkpoint
from istota.outbound.client import BLOCKED, SOCKET_VAR, STRICT_VAR, Verdict
from istota.outbound.paths import NOT_COVERED, PATHS
from istota.rooms.site_rules import SiteRules

SRC = Path(__file__).resolve().parents[1] / "src" / "istota"

#: What opens a connection, by what a module imports. `istota.browser.admission` is here
#: because who asks before a page is opened depends on who calls it.
CLIENTS = (
    "httpx", "requests", "aiohttp", "smtplib", "imaplib", "urllib.request", "curl_cffi",
    "http.client", "urllib3", "ftplib", "websockets", "imap_tools", "caldav", "dns",
    "garminconnect", "yfinance", "huggingface_hub", "istota.browser.admission",
)
CONNECT_CALLS = frozenset({"create_connection", "open_connection"})
#: A word that a file with any of them has. Parsing the whole tree takes seconds.
WORTH_PARSING = re.compile(
    r"\b(%s|(from|import)\s+http|urllib|admission)\b" % "|".join([*map(re.escape, CLIENTS), *CONNECT_CALLS]))


def senders_in(source: str, package: str = "istota") -> set[str]:
    """What ``source`` can send with, wherever and under whatever name it is imported.
    ``package`` is where a relative import starts."""
    found = set()

    def imported(*names: str) -> None:
        for name in names:
            found.update(c for c in CLIENTS if name == c or name.startswith(c + "."))

    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            imported(*(alias.name for alias in node.names))
        elif isinstance(node, ast.ImportFrom):
            base = package.split(".")
            base = base[:len(base) + 1 - node.level] if node.level else []
            module = ".".join([*base, *filter(None, [node.module])])
            imported(module, *(f"{module}.{alias.name}" for alias in node.names))
            found.update(alias.name for alias in node.names if alias.name in CONNECT_CALLS)
        elif isinstance(node, ast.Attribute) and node.attr in CONNECT_CALLS:
            found.add(node.attr)
        elif isinstance(node, ast.Call) and node.args and isinstance(node.args[0], ast.Constant):
            called = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
            if called in ("import_module", "__import__"):
                imported(str(node.args[0].value))
    return found


def _senders() -> dict[str, set[str]]:
    found = {}
    for path in sorted(SRC.rglob("*.py")):
        rel = path.relative_to(SRC)
        source = path.read_text(encoding="utf-8")
        if not WORTH_PARSING.search(source):
            continue
        if senders := senders_in(source, ".".join(["istota", *rel.parent.parts])):
            found[rel.as_posix()] = senders
    return found


#: Where each sender asks: a key of `PATHS`, of `NOT_COVERED`, or in a sentence why
#: nobody has to. "skill" is what a skill command may run, and there the hook asks. The
#: daemon runs most of those too, for no task or after one.
SENDERS = {
    "briefings/group_delivery.py": "names the exceptions of a delivery, sends nothing itself",
    "briefings/sources/browse.py": "daemon work: a briefing's source, chosen in the settings",
    "briefings/sources/email.py": "daemon work: a briefing's source, chosen in the settings",
    "briefings/sources/my_email.py": "daemon work: a briefing's source, chosen in the settings",
    "browser/admission.py": "browser",
    "browser/document_render.py": "daemon work: a document of Istota's own, no site is opened",
    "browser/owner.py": "asks the browser container whether it is up, no site is opened",
    "cli.py": "an operator's command, no task",
    "credentials/google_tokens.py": "daemon work: sign-in tokens at Google's fixed address",
    "doctor.py": "an operator's check, no task",
    "feeds/gmail_access.py": "skill",
    "feeds/poller.py": "skill",
    "feeds/providers/arena.py": "skill",
    "feeds/providers/gmail.py": "skill",
    "feeds/providers/imap.py": "skill",
    "feeds/providers/tumblr.py": "skill",
    "google/drive.py": "the web app's file list, no task",
    "health/garmin.py": "later_work",
    "heartbeat.py": "heartbeat",
    "lib/fixed_get.py": "daemon work: fixed addresses, release checks and the plan's usage",
    "lib/local_models.py": "skill",
    "llm/anthropic_messages.py": "the model provider, which every task talks to",
    "llm/discovery.py": "the model provider, which every task talks to",
    "llm/openai_compat.py": "the model provider, which every task talks to",
    "location/map_delivery.py": "daemon work: a map posted to the room it was approved for",
    "mail/connect.py": "skill",
    "mail/domain_dns.py": "setup's look at the bot's own mail domain, no task",
    "mail/gmail_api.py": "skill",
    "mail/gmail_message.py": "skill",
    "mail/probe.py": "an operator's command, no task",
    "mail/send.py": "mail",
    "maintenance/host_pressure.py": "daemon work: the memory of the containers, no task",
    "maintenance/model_cache.py": "an operator's command, no task",
    "maintenance/removal_archive.py": "an operator's command, no task",
    "money/_vendor/monarch_client.py": "skill",
    "money/core/fx.py": "skill",
    "money/portfolio_autoclass.py": "own_connections",
    "nextcloud/_http.py": "skill",
    "nextcloud/avatars.py": "daemon work: profile pictures, no task",
    "nextcloud/compat.py": "skill",
    "nextcloud/rclone_rc.py": "the workspace's own mount, on this machine",
    "nextcloud/talk.py": "skill",
    "push/apns.py": "daemon work: alerts to the user's own phone",
    "push/relay_client.py": "daemon work: alerts to the user's own phone",
    "sandbox/cli_proxy.py": "the model provider, which every task talks to",
    "sandbox/guarded_http.py": "skill",
    "sandbox/network_proxy.py": "shell",
    "sandbox/service_http.py": "skill",
    "sandbox/tool_server.py": "the socket between a task's tools and the daemon",
    "sandbox/vpn_exit.py": "an operator's check, no task",
    "sandbox/vpn_route.py": "carries what WebFetch, the feeds and the browser have asked about",
    "sandbox/vpn_session.py": "carries what the feeds have asked about",
    "sandbox/vpn_transport.py": "carries what WebFetch and the feeds have asked about",
    "session/tools/remote.py": "the socket between a task's tools and the daemon",
    "session/tools/web_fetch.py": "web_fetch",
    "skills/browse/__init__.py": "browser",
    "skills/calendar/__init__.py": "skill",
    "skills/contacts/carddav.py": "skill",
    "skills/contacts/google.py": "skill",
    "skills/email/__init__.py": "skill",
    "skills/markets/__init__.py": "own_connections",
    "skills/markets/finviz.py": "browser",
    "skills/ntfy/__init__.py": "skill",
    "skills/servarr/client.py": "skill",
    "skills/wordpress/client.py": "skill",
    "transport/email/inbound.py": "daemon work: reading the bot's mailbox",
    "transport/sms/providers/_http.py": "daemon work: messages of a room the user is in",
    "transport/sms/providers/telnyx.py": "daemon work: messages of a room the user is in",
    "transport/sms/providers/twilio.py": "daemon work: messages of a room the user is in",
    "transport/talk/__init__.py": "daemon work: messages of a room the user is in",
    "transport/talk/inbound.py": "daemon work: messages of a room the user is in",
    "transport/talk/signaling.py": "daemon work: messages of a room the user is in",
    "transport/talk/supervisor.py": "daemon work: messages of a room the user is in",
    "transport/whatsapp/client.py": "daemon work: messages of a room the user is in",
    "webui/admin_browsers.py": "an admin's page about the browser container, no task",
    "webui/app.py": "the web app, no task",
    "webui/nextcloud_files.py": "the web app, no task",
    "webui/setup_checks.py": "an operator's check, no task",
    "webui/tokens.py": "the web app, no task",
}


class TestTheGuard:
    def test_every_sender_is_in_the_table(self):
        found = _senders()
        assert sorted(set(found) - set(SENDERS)) == [], (
            "these modules can send something out. Make a task's send ask the checkpoint "
            "(istota.outbound.client says how) and name its path here, or say here why "
            "nobody has to")
        assert sorted(set(SENDERS) - set(found)) == [], "no longer senders, take them out"

    def test_the_table_says_where_each_asks(self):
        assert [where for where in SENDERS.values()
                if where not in PATHS and where not in NOT_COVERED and " " not in where] == []

    def test_each_path_has_a_sender_that_asks(self):
        """By name, in the source. The hook asks for all of `skill`."""
        asking = {}
        for path in SRC.rglob("*.py"):
            source = path.read_text(encoding="utf-8")
            if "Outgoing(" not in source and "may_send(" not in source:
                continue
            for node in ast.walk(ast.parse(source)):
                if not isinstance(node, ast.Call) or not node.args:
                    continue
                name = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
                if name in ("Outgoing", "may_send"):
                    rel = path.relative_to(SRC).as_posix()
                    asking.setdefault(rel, set()).update(
                        a.value for a in node.args if isinstance(a, ast.Constant))
        assert asking.keys() == {
            "browser/admission.py", "credentials/broker/intercept.py", "mail/send.py",
            "outbound/checkpoint.py", "outbound/lookups.py", "outbound/recipients.py",
            "sandbox/network_proxy.py", "session/tools/web_fetch.py",
        }
        # The proxy's path is a variable: the broker's or its own.
        assert set().union(*asking.values()) | {"shell"} == set(PATHS)

    @pytest.mark.parametrize("source", [
        "import httpx",
        "import requests as r",
        "from requests import get",
        "from urllib import request",
        "from http import client",
        "import urllib.request",
        "from urllib.request import urlopen as u",
        "def late():\n    import aiohttp.client",
        "try:\n    pass\nexcept OSError:\n    from curl_cffi import requests as c",
        "import importlib\nimportlib.import_module('smtplib')",
        "import socket as s\ns.create_connection(('a.example', 1))",
        "from socket import create_connection as c",
        "from ..browser.admission import browser_call",
        "from ..browser import admission",
        "from istota.browser import admission as a",
    ])
    def test_a_sender_is_found_however_it_is_imported(self, source):
        assert WORTH_PARSING.search(source) and senders_in(source, "istota.briefings")

    @pytest.mark.parametrize("source", [
        "from urllib.parse import urlsplit", "import httpx_like", "from . import requests",
        "'import httpx'", "from ..browser import owner",
    ])
    def test_control_what_sends_nothing_is_not(self, source):
        assert not senders_in(source, "istota.briefings")


#: The functions that give somebody else access to something, or put something in front
#: of them. `make` is one only as `relics.sharing.make`.
GIVING_CALLS = frozenset({
    "create_share", "create_talk_share", "create_link", "ocs_create_share",
    "ocs_create_public_link", "share_file", "send_message", "add_participant",
    "create_conversation", "deliver_question", "deliver_request", "execvp",
})
WORTH_A_LOOK = re.compile(r"\b(?:%s|make)\b" % "|".join(GIVING_CALLS))


def gives_in(source: str) -> tuple[set[str], bool]:
    """Which giving functions ``source`` uses or defines, called or handed on, and
    whether it asks who receives it."""
    found, asks, sharing = set(), False, set()
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if not isinstance(node, ast.ImportFrom):
            continue
        module = node.module or ""
        for alias in node.names:
            if alias.name == "sharing":
                sharing.add(alias.asname or alias.name)
            # Under another name its calls would be missed.
            if alias.name in GIVING_CALLS or alias.name == "make" and module.endswith("sharing"):
                found.add(alias.name)
    for node in ast.walk(tree):
        name = getattr(node, "attr", None) or getattr(node, "id", None) or getattr(node, "name", None)
        if isinstance(node, (ast.Attribute, ast.Name, ast.FunctionDef, ast.AsyncFunctionDef)):
            if name in GIVING_CALLS:
                found.add(name)
            asks = asks or isinstance(node, (ast.Attribute, ast.Name)) and name in ("ask_recipient", "may_share")
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            if name == "make" and node.value.id in sharing:
                found.add(name)
            asks = asks or name == "ask" and node.value.id.endswith("recipients")
    return found, asks


#: What each module with one of them does about it: "share" asks who receives it, a key
#: of `PATHS` or `NOT_COVERED` is where it is instead, or a sentence says why nobody has
#: to ask.
GIVERS = {
    "location/map_delivery.py": "the picture of a room post, which was asked about when it was released",
    "nextcloud/compat.py": "share",
    "nextcloud/shares.py": "share",
    "nextcloud/talk.py": "the client itself, whose callers are here",
    "relay/relays.py": "share",
    "relay/requests.py": "hands each request to the two functions that ask",
    "relics/owner_routes.py": "a person shares it in Files, and no task prepared it",
    "rooms/private_replies.py": "share",
    "rooms/provision.py": "daemon work: a user's own rooms, with that user in them",
    "skills/email/__init__.py": "mail",
    "skills/google_workspace/__init__.py": "share",
    "skills/nextcloud/__init__.py": "share",
    "transport/talk/__init__.py": "answers",
    "transport/talk/inbound.py": "answers",
    "transport/whatsapp/client.py": "answers",
    "webui/app.py": "share",
}

#: Modules that hold an address at which Nextcloud makes shares or posts messages.
SHARING_ADDRESSES = ("/apps/files_sharing/api/v1/shares", "/apps/spreed/api/")
KNOWS_AN_ADDRESS = {
    "nextcloud/compat.py", "nextcloud/shares.py", "nextcloud/talk.py",
    "skills/nextcloud/__init__.py", "transport/talk/signaling.py",
}


def addresses_in(source: str) -> set[str]:
    return {address for node in ast.walk(ast.parse(source))
            if isinstance(node, ast.Constant) and isinstance(node.value, str)
            for address in SHARING_ADDRESSES if address in node.value}


#: The verbs of the two skills that act in Nextcloud: whether one gives somebody
#: something that they did not have.
NEXTCLOUD_GIVES = {
    ("share", "create"), ("share", "link"), ("talk", "create"), ("talk", "invite"),
    ("talk", "send"), ("talk", "share-file"),
}
NEXTCLOUD_GIVES_NOTHING = {
    ("capabilities", None), ("user", "whoami"), ("user", "search"), ("user", "get"), ("user", "groups"),
    ("group", "list"), ("group", "members"),
    # More rights on a share that exists are a limit that the docs name.
    ("share", "list"), ("share", "get"), ("share", "update"), ("share", "revoke"),
    ("share", "delete"), ("share", "search"),
    # A file put into a folder that is shared already is `shared_places`.
    ("files", "stat"), ("files", "list"), ("files", "search"), ("files", "upload"),
    ("files", "download"), ("files", "versions"), ("files", "restore-version"),
    ("files", "trash"), ("files", "favorite"), ("files", "quota"),
    ("talk", "rooms"), ("talk", "room"), ("talk", "rename"), ("talk", "describe"),
    ("talk", "participants"), ("talk", "read"), ("talk", "mentions"), ("talk", "search"),
    ("talk", "leave"), ("talk", "delete"),
    ("notify", "list"), ("notify", "get"), ("notify", "dismiss"), ("notify", "dismiss-all"),
    ("activity", "list"),
}
SHARES_GIVES = {"put", "mkdir", "move"}
SHARES_GIVES_NOTHING = {"list", "ls", "get", "delete"}

_NO_WAY = "reads, or changes what is the user's own"
#: How each bundled skill with commands can give something to others, as in `GIVERS`.
SKILLS = {
    "assignment": "answers",
    "bookmarks": _NO_WAY,
    "briefings": _NO_WAY,
    "briefings_config": "shared_places",
    "browse": "browser",
    "calendar": "shared_places",
    "code_review": _NO_WAY,
    "contacts": _NO_WAY,
    "devbox": "devbox",
    "email": "mail",
    "feeds": _NO_WAY,
    "google_workspace": "share",
    "health": _NO_WAY,
    "kv": "shared_places",
    "location": "the daemon asks when it posts a one-time share, and the rest is `live_location`",
    "markets": _NO_WAY,
    "memory": "shared_places",
    "memory_search": _NO_WAY,
    "money": _NO_WAY,
    "network_access": "asks the admins for a site, in the user's name",
    "nextcloud": "share",
    "ntfy": "share",
    "relay": "the daemon asks when it delivers the question",
    "relics": "shares nothing itself, and the web app asks when the user does",
    "room": "the daemon asks when it posts, and a whisper is one of `answers`",
    "rooms": _NO_WAY,
    "schedules": _NO_WAY,
    "sensitive_actions": _NO_WAY,
    "servarr": _NO_WAY,
    "shares": "share",
    "skills": _NO_WAY,
    "tasks": _NO_WAY,
    "transcribe": _NO_WAY,
    "usage": _NO_WAY,
    "wallet": _NO_WAY,
    "whatsapp": "answers",
    "whisper": _NO_WAY,
    "wordpress": "share",
}

#: Each function of the WordPress skill that says whether a write reaches the readers.
SAYS_IF_PUBLIC = {
    "admin.py": {"_plugin_status", "cmd_plugins_install", "cmd_users_create", "cmd_users_update"},
    "content.py": {"cmd_create", "cmd_update"},
    "fields.py": {"cmd_fields_edit"},
    "generic.py": {"run_ability"},
}


def says_if_public(source: str) -> set[str]:
    """The functions of ``source`` that pass ``public=``."""
    return {function.name for function in ast.walk(ast.parse(source))
            if isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef))
            for node in ast.walk(function)
            if isinstance(node, ast.Call) and any(word.arg == "public" for word in node.keywords)}


def _bundled_commands() -> set[str]:
    return {path.parent.name for path in (SRC / "skills").glob("*/skill.md")
            if re.search(r"^cli:\s*true\s*$", path.read_text(encoding="utf-8"), re.MULTILINE)}


class TestTheSharingGuard:
    """Whatever gives something to others asks who receives it, as far as source shows.

    It sees no new verb in a skill other than the two below, no new method of a later gws,
    no skill plugin, and not what a program the model runs does.
    """

    HOW = (
        "Call `outbound.recipients.ask` before anything is shared (or `checkpoint.may_share` "
        "in the daemon, for what a person released) and mark it \"share\" here, or say here "
        "why nobody has to ask")

    def test_every_call_that_gives_something_is_placed(self):
        found = {}
        for path in sorted(SRC.rglob("*.py")):
            source = path.read_text(encoding="utf-8")
            if WORTH_A_LOOK.search(source):
                gives, asks = gives_in(source)
                if gives:
                    found[path.relative_to(SRC).as_posix()] = asks
        assert sorted(set(found) - set(GIVERS)) == [], f"these modules give something to others. {self.HOW}"
        assert sorted(set(GIVERS) - set(found)) == [], "these give nothing any more, take them out"
        assert {name for name, where in GIVERS.items() if where == "share" and not found[name]} == set(), (
            f"marked \"share\" and nothing in them asks. {self.HOW}")

    @pytest.mark.parametrize("source", [
        "def cmd(c):\n    c.share_file('room', '/a')",
        "async def cmd(c):\n    await run(c.send_message)",
        "from istota.nextcloud.shares import create_link as make_one",
        "import os\nos.execvp('gws', ['gws'])",
        "from istota.relics import sharing\nsharing.make(conn)",
        "from . import sharing as s\ns.make(conn)",
        "from .sharing import make",
        "def deliver_request(row):\n    pass",
    ])
    def test_control_a_call_that_does_not_ask(self, source):
        gives, asks = gives_in(source)
        assert gives and WORTH_A_LOOK.search(source) and not asks

    @pytest.mark.parametrize("source,gives,asks", [
        ("recipients.ask(recipients.PUBLIC)\nc.share_file(a, b)", {"share_file"}, True),
        ("outbound_recipients.ask('x')", set(), True),
        ("to_thread(may_share, config)", set(), True),
        ("ask_recipient(3, None)", set(), True),
        # The command's own refusal, and another thing called `ask`.
        ("recipients.refused('x')\nclient.ask(out)\nsegno.make('x')", set(), False),
    ])
    def test_control_what_counts_as_asking(self, source, gives, asks):
        assert gives_in(source) == (gives, asks)

    def test_nothing_else_knows_an_address_that_shares(self):
        found = {path.relative_to(SRC).as_posix() for path in SRC.rglob("*.py")
                 if "/apps/" in (source := path.read_text(encoding="utf-8")) and addresses_in(source)}
        assert found == KNOWS_AN_ADDRESS, (
            "a share or a Talk message made at the address itself passes the functions that "
            "ask. Go through `nextcloud.shares` or `skills/nextcloud._post_into`. Add a "
            "module here only when it shares and posts nothing, and take out one that is gone")

    @pytest.mark.parametrize("source", [
        "PATH = '/apps/files_sharing/api/v1/shares'",
        "post(f'{base}/ocs/v2.php/apps/spreed/api/v1/chat/{token}')",
    ])
    def test_control_an_address_is_found(self, source):
        assert addresses_in(source)
        assert not addresses_in("PATH = '/apps/files_sharing/api/v1/sharees'")

    def test_every_nextcloud_verb_is_placed(self):
        from istota.skills.nextcloud import _COMMANDS
        from istota.skills.shares import COMMANDS

        for verbs, gives, nothing in (
            (_COMMANDS, NEXTCLOUD_GIVES, NEXTCLOUD_GIVES_NOTHING),
            (COMMANDS, SHARES_GIVES, SHARES_GIVES_NOTHING),
        ):
            assert not gives & nothing
            assert set(verbs) == gives | nothing, (
                "say of each new verb whether it gives somebody something. If it does, it "
                "calls `outbound.recipients.ask` first and its test reads the row")

    def test_every_skill_with_commands_is_placed(self):
        assert set(SKILLS) == _bundled_commands(), (
            "look at what the new skill can give to others, and say so here. If it can, its "
            "command calls `outbound.recipients.ask` first")
        for name, where in SKILLS.items():
            assert where in PATHS or where in NOT_COVERED or " " in where, name
            if where == "share":
                assert any(gives_in(path.read_text(encoding="utf-8"))[1]
                           for path in (SRC / "skills" / name).rglob("*.py")), f"{name}: {self.HOW}"

    def test_a_wordpress_write_asks_unless_its_verb_says_otherwise(self):
        from istota.skills.wordpress import client, generic

        folder = SRC / "skills" / "wordpress"
        found = {path.name: said for path in folder.glob("*.py")
                 if (said := says_if_public(path.read_text(encoding="utf-8")))}
        # `request` itself asks, and takes it from its caller.
        assert found == SAYS_IF_PUBLIC, (
            "a verb that passes `public=` can keep a write out of the record. Pass it only "
            "where the result is not public, test both answers, and name the function here")
        for function, default in ((client.WordPressClient.request, None), (generic.run_ability, True)):
            assert inspect.signature(function).parameters["public"].default is default
        assert client._GIVES_NOTHING == {"GET", "HEAD", "OPTIONS", "DELETE"}

    def test_control_a_verb_that_says_it_is_not_public(self):
        assert says_if_public("def cmd(c):\n    c.request('POST', 'x', public=False)") == {"cmd"}
        assert says_if_public("def cmd(c):\n    c.request('POST', 'x')") == set()

    def test_the_gws_commands_were_read_for_the_version_that_ships(self):
        from istota.skills.google_workspace.recipients import CHECKED_WITH

        dockerfile = (SRC.parents[1] / "docker" / "istota" / "Dockerfile").read_text(encoding="utf-8")
        assert re.findall(r"^ARG GWS_VERSION=(\S+)$", dockerfile, re.MULTILINE) == [CHECKED_WITH], (
            "the image has another gws. Read its commands again for new ways to share, bring "
            "`google_workspace/recipients.py` up to date, and only then move CHECKED_WITH")


#: Where each path is seen to work: a row, a refusal that lets nothing out, and a dead
#: checkpoint that stops nothing.
WITNESSES = {
    "shell": ("test_network_proxy.py", (
        "test_a_tunnel_is_one_contact_with_both_directions_counted",
        "test_a_refusal_by_the_policy_comes_before_the_lookup",
        "test_a_broken_checkpoint_stops_nothing")),
    "broker": ("test_credential_broker_intercept.py", (
        "test_each_request_is_one_contact_with_its_own_bytes",
        "test_a_refusing_policy_lets_nothing_through", "test_a_broken_checkpoint_stops_nothing")),
    "web_fetch": ("test_native_web_fetch.py", (
        "test_a_given_url_counts_as_nothing_sent", "test_a_refusal_leaves_nothing",
        "test_a_dead_socket_stops_nothing")),
    "browser": ("test_skills_browse.py", (
        "test_a_page_it_opened", "test_a_refusal_sends_nothing", "test_a_dead_socket_stops_nothing")),
    "mail": ("test_mail_send_seam.py", (
        "test_one_row_per_recipient_from_every_mailbox",
        "test_a_refusal_for_one_recipient_sends_nothing", "test_a_dead_socket_stops_nothing")),
    "share": ("test_outbound_share.py", (
        "test_each_recipient_leaves_one_row_without_bytes",
        "test_one_refused_recipient_refuses_the_share", "test_a_dead_socket_stops_nothing")),
    "skill": ("test_outbound_paths.py", (
        "test_a_command_leaves_one_row_per_host", "test_a_refusal_comes_before_the_lookup",
        "test_a_dead_socket_stops_nothing")),
}


@pytest.mark.parametrize("path", PATHS)
def test_each_path_has_a_test_that_leaves_a_row(path):
    file, names = WITNESSES[path]
    tree = ast.parse((Path(__file__).parent / file).read_text(encoding="utf-8"))
    assert set(names) <= {n.name for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)}


def test_the_page_can_show_every_entry():
    for entry in (*PATHS.values(), *NOT_COVERED.values()):
        text = entry.sentence if hasattr(entry, "sentence") else entry.reason
        assert entry.label and text.endswith(".") and "\u2014" not in text
    assert not PATHS.keys() & NOT_COVERED.keys()
    columns = {"bytes_sent", "bytes_received"}
    assert all(entry.counts <= columns for entry in PATHS.values())


#: A name server and the network of a skill command's process: every name has one public
#: address, and that address is this machine. The event is the one the real call raises.
NETWORK = """
import socket, sys
real = socket.getaddrinfo
ADDRESS = "93.184.216.34"
def lookup(host, port, *args, **kwargs):
    if host == ADDRESS:
        sys.audit("socket.getaddrinfo", host, port, 0, 0, 0)
        return real("127.0.0.1", port, *args, **kwargs)
    if host in ("127.0.0.1", "localhost"):
        return real(host, port, *args, **kwargs)
    sys.audit("socket.getaddrinfo", host, port, 0, 0, 0)
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ADDRESS, port))]
socket.getaddrinfo = lookup
"""


class TestSkillCommands:
    @pytest.fixture
    def config(self, make_config):
        cfg = make_config()
        cfg.site.hostname = "istota.example"
        db.init_db(cfg.db_path)
        return cfg

    @pytest.fixture
    def checkpoint(self, config):
        with db.get_db(config.db_path) as conn:
            task = db.get_task(conn, db.create_task(
                conn, prompt="p", user_id="alice", source_type="web"))
        path = Path(tempfile.gettempdir()) / f"istota-test-skill-{os.getpid()}.sock"
        checkpoint = Checkpoint(config, task, socket_path=path)
        checkpoint.start()
        yield checkpoint
        checkpoint.close()

    @pytest.fixture
    def site(self):
        """An HTTP server that answers any request with an empty bookmark list."""
        paths = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                paths.append(self.path)
                body = json.dumps({"bookmarks": [], "tags": []}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        yield server.server_port, paths
        server.shutdown()
        thread.join()
        server.server_close()

    @staticmethod
    def _run(code, *args, checkpoint=None, **env):
        """``code`` in a process with a skill command's environment."""
        if checkpoint is not None:
            env[SOCKET_VAR] = str(checkpoint.socket_path)
        return subprocess.run(
            [sys.executable, "-P", "-c", textwrap.dedent(code), *args],
            capture_output=True, text=True, timeout=30,
            env={"PATH": os.environ["PATH"], "HOME": os.environ["HOME"], **env},
        )

    def _bookmarks(self, port, **kwargs):
        """The real command, over a client that checks the address before it connects."""
        code = NETWORK + (
            "import runpy\n"
            "runpy.run_module('istota.skills.bookmarks', run_name='__main__', alter_sys=True)\n")
        return self._run(
            code, "tags", KARAKEEP_BASE_URL=f"http://keep.example:{port}", KARAKEEP_API_KEY="k",
            **kwargs)

    @staticmethod
    def _rows(config, checkpoint, *columns):
        checkpoint.close()
        with db.get_db(config.db_path) as conn:
            return {row["destination"]: tuple(row[column] for column in columns)
                    for row in conn.execute("SELECT * FROM task_traffic WHERE path = 'skill'")}

    def test_a_command_leaves_one_row_per_host(self, config, checkpoint, site):
        """Not one more for the address the name was checked to."""
        port, paths = site
        ran = self._bookmarks(port, checkpoint=checkpoint)
        assert json.loads(ran.stdout)["status"] == "ok", ran.stderr
        assert paths
        rows = self._rows(
            config, checkpoint, "count", "bytes_sent", "bytes_received", "refusals", "named_by")
        assert rows == {f"keep.example:{port}": (1, None, None, 0, None)}

    def test_a_blocked_site_is_refused_to_a_command(self, config, checkpoint, site):
        port, paths = site
        checkpoint.site_rules = SiteRules(blocked=frozenset({"keep.example"}))
        ran = self._bookmarks(port, checkpoint=checkpoint)
        envelope = json.loads(ran.stdout)
        assert (ran.returncode, envelope["status"], envelope["reason"]) == (1, "error", "outbound_blocked")
        assert paths == []
        rows = self._rows(config, checkpoint, "count", "refusals", "blocked")
        assert rows == {f"keep.example:{port}": (0, 1, 1)}

    def test_a_refusal_comes_before_the_lookup(self, config, checkpoint, site):
        port, paths = site
        checkpoint.policy = lambda _out, _facts: Verdict(False, "not_today")
        ran = self._bookmarks(port, checkpoint=checkpoint)
        envelope = json.loads(ran.stdout)
        assert (ran.returncode, envelope["status"], envelope["reason"]) == (1, "error", "outbound_refused")
        assert paths == []
        # The real call. `.example` has no answer to give, so what it raises says which came first.
        ran = self._run("""
            import istota.skills, socket
            from istota.outbound.client import OutboundRefused
            for look in (lambda: socket.getaddrinfo("Drop.example.", 443),
                         lambda: socket.create_connection(("drop.example", 443)),
                         lambda: socket.gethostbyname("drop.example"),
                         lambda: socket.create_connection(("2001:db8::7", 443))):
                try:
                    look()
                except OutboundRefused as exc:
                    print(exc)
        """, checkpoint=checkpoint)
        assert [line.split()[1] for line in ran.stdout.splitlines()] == [
            "drop.example", "drop.example", "drop.example", "2001:db8::7"], ran.stderr
        assert self._rows(config, checkpoint, "count", "refusals") == {
            f"keep.example:{port}": (0, 1), "drop.example": (0, 1), "2001:db8::7": (0, 1)}

    def test_a_dead_socket_stops_nothing(self, checkpoint, site):
        port, paths = site
        checkpoint._server.stop()
        ran = self._bookmarks(port, checkpoint=checkpoint)
        assert json.loads(ran.stdout)["status"] == "ok" and paths
        assert ran.stderr.count("outbound_checkpoint_unavailable") == 1
        assert "keep.example" not in ran.stderr

    @pytest.mark.parametrize("has_socket", [True, False])
    def test_but_where_a_site_is_blocked_it_stops_every_one(self, checkpoint, site, has_socket):
        """Without a socket in the environment too, or nobody would be asked at all."""
        port, paths = site
        checkpoint._server.stop()
        ran = self._bookmarks(
            port, checkpoint=checkpoint if has_socket else None, **{STRICT_VAR: "1"})
        envelope = json.loads(ran.stdout)
        assert (ran.returncode, envelope["reason"]) == (1, "outbound_refused"), ran.stderr
        assert paths == [] and "keep.example" not in ran.stderr

    def test_what_is_asked_about_and_how_often(self, config, checkpoint):
        """Threads after one host at once ask once, and this machine, the stack's
        services and the install's own names are nobody's destination."""
        ran = self._run("""
            import istota.skills, os, subprocess, sys, threading
            def look(host, port=443):
                sys.audit("socket.getaddrinfo", host, port, 0, 0, 0)
            together = threading.Barrier(8)
            def run():
                together.wait()
                look("news.example")
            threads = [threading.Thread(target=run) for _ in range(8)]
            for thread in threads: thread.start()
            for thread in threads: thread.join()
            for host in ("News.Example.", b"news.example", "b\u00fccher.example", "xn--bcher-kva.example",
                         None, "", "localhost", "127.0.0.1", "::1", "nextcloud", "Istota.example"):
                look(host)
            look("203.0.113.7", "8443")
            look("text.example", "https")
            look("none.example", None)
            print(os.environ.get("ISTOTA_OUTBOUND_SOCKET"))
            subprocess.run([sys.executable, "-c", "import os; print(os.environ.get('ISTOTA_OUTBOUND_SOCKET'))"])
        """, checkpoint=checkpoint)
        assert ran.stdout.split() == ["None", "None"], ran.stderr
        assert ran.stderr == ""
        assert self._rows(config, checkpoint, "count") == {
            "news.example": (1,), "xn--bcher-kva.example": (1,), "203.0.113.7:8443": (1,),
            "text.example": (1,), "none.example": (1,)}

    def test_a_host_the_model_wrote_is_the_models(self, config, checkpoint):
        """Only a host in none of its words is not known: that one came from settings."""
        checkpoint.called("Bash", {"command": "istota-skill feeds add https://a.example/rss"})
        self._run("""
            import istota.skills, sys
            for host in ("a.example", "b.example"):
                sys.audit("socket.getaddrinfo", host, 443, 0, 0, 0)
        """, checkpoint=checkpoint)
        assert self._rows(config, checkpoint, "named_by") == {
            "a.example": ("model",), "b.example": (None,)}

    def test_without_a_checkpoint_nothing_is_loaded_or_hooked(self):
        ran = self._run("""
            import sys, istota.skills
            print([m for m in sys.modules if m.startswith("istota.")])
        """)
        assert ran.stdout.strip() == "['istota.skills']"

    def test_an_error_names_the_refusal_only_when_there_was_one(self, monkeypatch, capsys):
        from istota.skills._cli import emit

        def envelope():
            with pytest.raises(SystemExit):
                emit({"status": "error", "error": "no route", "reason": "unreachable"})
            return json.loads(capsys.readouterr().out)["reason"]

        monkeypatch.setattr(lookups, "_verdicts", {"a.example": Verdict(True)})
        assert envelope() == "unreachable"
        monkeypatch.setitem(lookups._verdicts, "b.example", Verdict(False))
        assert envelope() == "outbound_refused"
        # A block is the more useful one of the two: no other try helps.
        monkeypatch.setitem(lookups._verdicts, "c.example", Verdict(False, BLOCKED))
        assert envelope() == "outbound_blocked"
        emit({"status": "ok"})
        assert json.loads(capsys.readouterr().out) == {"status": "ok"}
