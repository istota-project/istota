"""The surface-wide doc inventories, held against the code they enumerate.

A page that enumerates the *whole* surface — every transport, every secret
override — is touched by no feature branch, so it goes stale silently and all
at once: ISSUE-495 found five such pages wrong in the same week, from a
`transport/` that had grown by two and a secret override table that had
grown by twelve. Feature docs shipped with their features; the inventories did
not.

The transports are read as *source text* rather than called: `make_registry`
registers behind `if config.x.enabled`, so calling it against a default
`Config` yields a subset and a guard over the result would pass with a
transport switched off. The secret overrides are `config.SECRET_ENV_OVERRIDES`,
imported directly since it was lifted out of `load_config`.

**ISSUE-459 residual, stated rather than implied.** The source read goes
through `tests.support.drift.source_of`, so `scripts/qt` selects these guards
when the *code* moves. The docs are read off disk as text, which `source_of`
does not cover, so a docs-only edit does not select them — the full pass before
a commit is what catches that direction.
"""

from __future__ import annotations

import argparse
import ast
import dataclasses
import re
import sys
import tomllib
from pathlib import Path
from unittest import mock

import click
import pytest

from istota import cli, cli_briefings, commands, cron_loader, doctor, heartbeat, scheduler
from istota import config as config_module
from istota.assignments import charter as assignment_charter
from istota.assignments import lifecycle as assignment_lifecycle
from istota.assignments import validators as assignment_validators
from istota.briefings import models as briefing_models
from istota.briefings.sources.browse import BROWSE_PRESETS
from istota.config import (
    DEFAULT_ACK_REACTIONS,
    SERVARR_DEFAULT_FIELDS,
    BriefingSharedBlock,
    Config,
    ProviderConfig,
    ServarrApp,
    UserConfig,
)
from istota.credentials import google_scopes
from istota.credentials import schema as secret_schema
from istota.feeds import image_dedupe as feeds_image_dedupe
from istota.feeds import jobs as feeds_jobs
from istota.feeds import models as feeds_models
from istota.feeds import poller as feeds_poller
from istota.feeds.providers import gmail as feeds_gmail
from istota.health import db as health_db
from istota.health import immunizations as health_immunizations
from istota.health.models import STAT_METRICS
from istota.llm.catalog import _OVERRIDABLE_FIELDS, LEGACY_FIELD_NAMES
from istota.llm.providers import COMPAT_TABLE_KEYS
from istota.location import garmin_import as location_garmin_import
from istota.location import ingest_tokens as location_ingest_tokens
from istota.location import jobs as location_jobs
from istota.money import config_store as money_config_store
from istota.money import db as money_db
from istota.money.cli import cli as money_cli
from istota.money.core import intake as money_intake
from istota.money.core import rules as money_rules
from istota.money.core import tax_data as money_tax_data
from istota.money.core import vat as money_vat
from istota.money.core.importers import standard_csv as money_standard_csv
from istota.nextcloud import capabilities as nextcloud_capabilities
from istota.skills import assignment as assignment_skill
from istota.rooms import surfaces as room_surfaces
from istota.skills._loader import load_skill_index
from istota.skills import servarr as servarr_skill
from istota.skills import tasks as tasks_skill
from istota.skills.servarr import access as servarr_access
from istota.skills import wordpress as wordpress_skill
from istota.transport import registry as registry_module
from istota.wallet import purchases as wallet_purchases
from istota.wallet.hosts import PAYMENT_FRAME_HOSTS
from tests.support.drift import source_of
from tests.test_config_field_coverage import walk_fields
from tests.test_config_section_coverage import walk_sections

ROOT = Path(__file__).resolve().parent.parent

#: Cardinal words for the "N transports ship" sentence. A count in the prose is
#: what makes the sentence checkable rather than a list somebody can append to
#: without reading.
COUNT_WORDS = {
    6: "Six", 7: "Seven", 8: "Eight", 9: "Nine", 10: "Ten", 11: "Eleven",
}

#: Registry name -> how the surface is labelled in the front page's
#: input-channel diagram, or `None` where it is not an input channel at all.
#: Neither half is derivable.
#:
#: The spelling is not the registry key: `istota_file` is only ever called
#: "TASKS.md" in front of a reader and `talk` is "Nextcloud Talk".
#:
#: `None` is the delivery-only surface. `docs/index.md`'s diagram shows the ways
#: a request arrives, and `NtfyTransport.poll` returns `[]`
#: unconditionally — nothing ever arrives that way, so the page is right to
#: leave it out and this guard must not push it in.
#:
#: A `KeyError` here when a ninth transport lands is the guard working: it
#: forces whoever adds it to answer both questions rather than leaking a
#: registry key into prose or quietly widening the list.
FRONT_PAGE_NAMES: dict[str, str | None] = {
    "talk": "Nextcloud Talk",
    "web": "Web chat",
    "whatsapp": "WhatsApp",
    "sms": "SMS",
    "email": "Email",
    "istota_file": "TASKS.md",
    "repl": "REPL",
    "ntfy": None,  # delivery only
}


def registered_transports() -> list[tuple[str, str]]:
    """The `(registry name, class stem)` pairs `make_registry` installs.

    Source text, not a call: four of the eight are behind an `if
    config.<surface>.enabled`, so a registry built from a default `Config`
    is a subset and a guard over it would pass with a transport switched off.
    """
    src = source_of(registry_module.make_registry)
    pairs = re.findall(r'transports\[["\'](\w+)["\']\]\s*=\s*(\w+)Transport\(', src)
    assert pairs, "no transport registrations found — did make_registry change shape?"

    # A registration the pattern cannot see is the dangerous direction: the
    # guard would go on asserting about the eight it found while a ninth was
    # documented by nobody, and every downstream check stays green — the count
    # word still matches, and `FRONT_PAGE_NAMES` is never asked about a key it
    # never captured, so the KeyError advertised below never fires. Measured
    # blind spots: `transports.update({...})`, `setdefault`, a classmethod
    # constructor, a dict literal, and a parenthesized right-hand side, which
    # is what an ordinary long-line rewrap produces.
    #
    # `make_registry` imports each class in its own body, so the import list is
    # an independent count of what it means to register.
    imported = set(re.findall(r"^\s*from \.\w+ import (\w+)Transport$", src, re.M))
    registered = {stem for _name, stem in pairs}
    assert imported == registered, (
        "make_registry imports and registrations disagree — a transport is "
        "registered in a shape this guard cannot see: "
        f"imported-not-registered={sorted(imported - registered)}, "
        f"registered-not-imported={sorted(registered - imported)}"
    )
    return pairs


def secret_overrides() -> list[tuple[str, str, str]]:
    """The `(env var, config section, field)` triples of `config.SECRET_ENV_OVERRIDES`."""
    triples = list(config_module.SECRET_ENV_OVERRIDES)
    assert triples, "SECRET_ENV_OVERRIDES is empty"
    return triples


class TestTheTransportInventory:
    def test_the_overview_names_every_transport_and_counts_them(self):
        pairs = registered_transports()
        overview = (ROOT / "docs" / "development" / "internals" / "overview.md").read_text()

        line = next(
            (ln for ln in overview.splitlines() if "transports ship" in ln), None,
        )
        assert line, "docs/development/internals/overview.md has no 'N transports ship' sentence"

        # Scoped to the sentence, never the file: "Web" appears all over this
        # page, so a file-wide substring test passes vacuously.
        assert len(pairs) in COUNT_WORDS, (
            f"{len(pairs)} transports ship; add that to COUNT_WORDS"
        )
        assert COUNT_WORDS[len(pairs)] in line, (
            f"{len(pairs)} transports ship; the sentence says: {line.strip()!r}"
        )
        for _name, stem in pairs:
            assert stem in line, f"{stem}Transport is registered but absent from: {line.strip()!r}"

    def test_the_front_page_diagram_lists_every_input_channel(self):
        """The half-state ISSUE-495 caught: SMS in the diagram, WhatsApp not,
        because the two shipped a week apart.

        Scoped to the diagram, and that scoping is the whole assertion. Searched
        file-wide this passes on exactly the state it exists to catch: the one
        mention of WhatsApp on the page before this was fixed was its nav link
        in the docs list, which says nothing about whether you can talk to it
        that way. Measured against `c68ed698` — file-wide green, diagram red.

        One-directional, like the override guard below: it walks the registered
        transports, so a *removed* one leaves a stale line in the diagram that
        nothing here notices. The overview's count word catches a removal; this
        is about pages falling behind an addition, which is the way they fall.
        """
        index = (ROOT / "docs" / "index.md").read_text()
        blocks = [b for b in index.split("```") if "──> task queue ──>" in b]
        assert len(blocks) == 1, (
            f"expected exactly one input-channel diagram in docs/index.md, found {len(blocks)}"
        )
        diagram = blocks[0]

        for name, _stem in registered_transports():
            spelling = FRONT_PAGE_NAMES[name]
            if spelling is None:
                continue
            assert spelling in diagram, (
                f"transport {name!r} is registered but {spelling!r} is missing "
                "from the input-channel diagram in docs/index.md"
            )


class TestTheSecretOverrideInventory:
    def test_every_override_is_in_the_environment_variable_reference(self):
        """One-directional. `ISTOTA_BRAIN_NATIVE_API_KEY` is legitimately in the
        table while living outside the list — it is applied separately — so the
        converse would fail on a correct doc.

        Full spellings, not a `_SUFFIX` shorthand: the page is a reference an
        operator greps for the variable already sitting in their `secrets.env`.
        """
        doc = (ROOT / "docs" / "reference" / "environment-variables.md").read_text()
        # Backticked, not bare: `ISTOTA_SMS_TWILIO_API_KEY` is a prefix of
        # `ISTOTA_SMS_TWILIO_API_KEY_SID`, so a bare substring lets a longer
        # variable's row satisfy a shorter variable's check. No such pair
        # exists today; the spelling costs nothing and removes the class.
        missing = [var for var, _s, _f in secret_overrides() if f"`{var}`" not in doc]
        assert not missing, (
            "in SECRET_ENV_OVERRIDES, absent from docs/reference/environment-variables.md: "
            + ", ".join(missing)
        )

    def test_every_override_section_has_a_credentials_row(self):
        """Section-level, deliberately, where the reference above is per-variable.

        `credentials.md` is an inventory of *credentials*, one row each, and it
        keeps the non-secret account identifiers beside them (`account_sid`,
        `messaging_profile_id`) out of the table by design. Asserting per
        variable would force those in; asserting per section catches what
        actually went wrong — a whole credential-holding service with no row.

        Scoped to the rows of the install's own table, and that scoping is the
        assertion: a search of the whole page finds a section that the prose or
        another table happens to name, and misses the deleted row.
        """
        missing = sections_without_a_row(CREDENTIALS_PAGE.read_text())
        assert not missing, (
            "config sections with an env override but no row in "
            "docs/reference/credentials.md: " + ", ".join(missing)
        )

    def test_a_deleted_row_is_reported(self):
        """Each section in turn, with every row that names it taken out: two
        rows may name one section, and then either of them answers for it."""
        doc = CREDENTIALS_PAGE.read_text()
        for section in sorted({s for _v, s, _f in secret_overrides()}):
            assert section in sections_without_a_row(without_rows(doc, f"[{section}]"))


CREDENTIALS_PAGE = ROOT / "docs" / "reference" / "credentials.md"


def table_rows(doc: str, heading: str) -> list[str]:
    """The table rows under one `##` heading of a page."""
    _before, found, rest = doc.partition(f"\n## {heading}\n")
    assert found, f"no section {heading!r}"
    return [ln for ln in rest.partition("\n## ")[0].splitlines() if ln.startswith("|")]


def without_rows(doc: str, text: str) -> str:
    return "".join(
        ln for ln in doc.splitlines(keepends=True)
        if not (ln.startswith("|") and text in ln)
    )


def sections_without_a_row(doc: str) -> list[str]:
    rows = table_rows(doc, "Credentials of the install")
    return sorted({
        section for _v, section, _f in secret_overrides()
        if not any(f"[{section}]" in row for row in rows)
    })


def services_without_a_row(doc: str, services: dict[str, str]) -> list[str]:
    # The service and key columns: what a row is used by names other services.
    rows = "\n".join(
        "|".join(row.split("|")[1:3])
        for row in table_rows(doc, "Services a user connects")
    ).casefold()
    return sorted(
        service for service, label in services.items()
        if service.replace("_", " ").casefold() not in rows
        and not (label and label.casefold() in rows)
    )


class TestThePerUserServiceInventory:
    """Every service in the secrets schema has a row in `credentials.md`.

    The guard above walks `SECRET_ENV_OVERRIDES`, which is the *global*
    credential inventory, so it sees nothing when a **per-user** service is
    added: `vault` went into `CONNECTED_SERVICE_SCHEMA` carrying a passphrase
    and the whole ISSUE-495 apparatus stayed green, because a service is not an
    env override and nothing else here reads the schema. That is the shape the
    module docstring describes — a page enumerating a whole surface, touched by
    no feature branch — one dict over.

    Widened rather than written down as a known gap, on the rule the vendored
    devbox leaves record: a guard that names its own subjects covers only the
    ones its author thought of. This walks the schema.
    """

    def services(self) -> dict[str, str]:
        """`{service key: label}` for every declared service, connected and module.

        The imported dicts rather than a regex over their source: they are plain
        data with a public accessor, so there is nothing to parse and no shape
        for a new entry to hide in. `source_of` is still needed — they are
        module-level literals evaluated at *import*, so an edit to one is
        attributed to whichever test imported the module first and `scripts/qt`
        would not reselect this guard on exactly the change it exists to catch.
        """
        source_of(secret_schema)
        known = secret_schema.all_known_services()
        assert known, "the secrets schema parsed empty"
        return {
            service: str(schema.get("label", ""))
            for service, schema in known.items()
        }

    def test_every_service_is_named_in_the_credential_inventory(self):
        """Presence per service, matched on the schema key or on the label.

        Neither alone works, and that is a property of the page rather than a
        looseness worth removing. The doc names `ntfy` and `feeds` by their
        schema key while the schema labels them "ntfy push" and "Feeds
        (Tumblr)"; it names "Google Workspace" and "Native brain provider" in
        words while the keys carry underscores. So a service passes on either
        spelling, with `_` read as a space.

        Scoped to the table rows, for the reason the override guard beside it
        gives: searched file-wide, several of these are named in the surrounding
        prose and a deleted row would not be seen.
        """
        missing = services_without_a_row(CREDENTIALS_PAGE.read_text(), self.services())
        assert not missing, (
            "declared in secret_schema, absent from the table in "
            "docs/reference/credentials.md: " + ", ".join(missing)
        )

    def test_a_deleted_row_is_reported(self):
        """Each service in turn, with the one row that is about it taken out."""
        doc = CREDENTIALS_PAGE.read_text()
        services = self.services()
        for service in services:
            cut = without_rows(doc, f"`{service}`:")
            if cut == doc:  # signed in to rather than typed, so it has no key names
                cut = without_rows(doc, f"| {services[service]} |")
            assert cut != doc, f"no row of its own for {service}"
            assert service in services_without_a_row(cut, services)

    def test_the_guard_reads_a_populated_schema(self):
        """Non-vacuity. Every assertion above is an absence, so a schema that
        parsed to `{}` — or to entries carrying neither a key nor a label —
        would pass about nothing."""
        services = self.services()
        assert len(services) >= 8, f"only {len(services)} services parsed"
        assert all(services.values()), (
            "a service declares no label, so half the match above is dead for it"
        )


class TestTheSkillsPage:
    """`docs/reference/skills.md` against the skills' own metadata, in both
    directions: which there are, who is offered each, what loads it at once,
    what it needs, what it brings along, and where it is limited."""

    PAGE = ROOT / "docs" / "reference" / "skills.md"
    #: What the page calls each capability a skill can require.
    NEEDS = {
        "browser": "The browser", "devbox": "Devboxes", "nextcloud": "A Nextcloud",
        "relics": "Relics", "servarr": "A media app", "web": "The web app", "whatsapp": "WhatsApp",
    }
    #: Decided for each user in `effective_disabled_skills`, so in no metadata.
    USER_NEEDS = {
        "contacts": "Nextcloud contacts, or Google with contacts allowed",
        "gitea": "A Gitea or Forgejo account, or `gitea_url`",
    }

    @staticmethod
    def index() -> dict:
        return load_skill_index(ROOT / "no-operator-skills", plugin_entry_points=[])

    @staticmethod
    def part(doc: str, heading: str) -> str:
        """The text under one heading, up to the next of any level."""
        m = re.search(rf"^##+ {re.escape(heading)}\n(.*?)(?=^##|\Z)", doc, re.M | re.S)
        return m.group(1) if m else ""

    @classmethod
    def rows(cls, doc: str, heading: str) -> list[list[str]]:
        lines = [ln for ln in cls.part(doc, heading).splitlines() if ln.startswith("|")]
        return [[cell.strip() for cell in re.split(r"(?<!\\)\|", ln)[1:-1]] for ln in lines[2:]]

    @classmethod
    def problems(cls, doc: str) -> list[str]:
        index = cls.index()
        names, problems = [], []
        for name_cell, _for, who, at_once, needs in cls.rows(doc, "The skills"):
            name = name_cell.strip("`")
            names.append(name)
            meta = index.get(name)
            if meta is None:
                continue
            read = {
                "who": "Admins" if meta.admin_only
                else "With `develop`" if meta.requires_permission == "develop" else "Everyone",
                "loaded at once": {"Always"} if meta.always_include else {*meta.source_types, *meta.file_types},
                "needs": cls.USER_NEEDS.get(name) or ", ".join(cls.NEEDS[c] for c in meta.requires_capability),
            }
            said = {
                "who": who,
                "loaded at once": {"Always"} if at_once == "Always" else set(re.findall(r"`([^`]+)`", at_once)),
                "needs": needs,
            }
            problems += [f"{name}: {field} is {read[field]!r}" for field in read if said[field] != read[field]]
        problems += name_problems(names, set(index))

        needs = [row[0] for row in cls.rows(doc, "What a skill needs")]
        problems += [f"needs / {p}" for p in name_problems(needs, set(cls.NEEDS.values()))]

        brings = [
            (name, other)
            for names_cell, others in cls.rows(doc, "Skills that come with others")
            for name in re.findall(r"`([^`]+)`", names_cell)
            for other in re.findall(r"`([^`]+)`", others)
        ]
        declared = {(name, other) for name, meta in index.items() for other in meta.companion_skills}
        problems += [f"companions / {p}" for p in name_problems(
            [" + ".join(pair) for pair in brings], {" + ".join(pair) for pair in declared},
        )]

        limits = [re.findall(r"`([^`]+)`", row[1]) for row in cls.rows(doc, "Skills with limits")]
        guests, approval = limits if len(limits) == 2 else ([], [])
        problems += [f"guests / {p}" for p in name_problems(
            guests, {n for n, m in index.items() if m.shared_room == "safe"})]
        problems += [f"approval / {p}" for p in name_problems(
            approval, {n for n, m in index.items() if m.egress == "external"})]
        return sorted(problems)

    def test_the_index_read_is_the_shipped_one(self):
        """Nothing below says anything if the index came back short."""
        root = ROOT / "src" / "istota" / "skills"
        dirs = {p.parent.name for p in root.glob("*/skill.md") if not p.parent.name.startswith("_")}
        index = self.index()
        assert set(index) == dirs
        assert len(index) >= 40, f"only {len(index)} skills found"
        for field in ("admin_only", "always_include", "source_types", "file_types", "requires_capability", "companion_skills"):
            assert any(getattr(m, field) for m in index.values()), field
        assert {c for m in index.values() for c in m.requires_capability} == set(self.NEEDS)

    def test_the_page_is_what_the_skills_declare(self):
        assert self.problems(self.PAGE.read_text()) == []

    def test_the_one_table_is_the_only_one(self):
        """The two lists this page replaced drifted apart."""
        assert not (ROOT / "docs" / "reference" / "skills-index.md").exists()
        assert not (ROOT / "docs" / "features" / "skills.md").exists()

    @pytest.mark.parametrize("old, new, wanted", [
        ("| `todos` |", "| `todo` |", ["todo: a row for a field nothing reads", "todos: not in the table"]),
        ("| `usage` |", "| `wallet` |", ["usage: not in the table", "wallet: twice"]),
        ("for admins | Everyone | | |\n| `browse`", "for admins | Admins | | |\n| `browse`",
         ["briefings_config: who is 'Everyone'"]),
        ("starting new ones | Admins |", "starting new ones | Everyone |", ["tasks: who is 'Admins'"]),
        ("Your calendars | Everyone | `briefing` |", "Your calendars | Everyone | |",
         ["calendar: loaded at once is {'briefing'}"]),
        ("| Market prices | Everyone | `briefing` |", "| Market prices | Everyone | Always |",
         ["markets: loaded at once is {'briefing'}"]),
        ("| | A Nextcloud |", "| | |", ["nextcloud: needs is 'A Nextcloud'"]),
        ("| Devboxes | [", "| Boxes | [", ["needs / Boxes: a row for a field nothing reads", "needs / Devboxes: not in the table"]),
        ("| `ntfy` | `sensitive_actions` |\n", "", ["companions / ntfy + sensitive_actions: not in the table"]),
        ("| `notes`, `files` |", "| `notes`, `todos` |",
         ["companions / spec + files: not in the table", "companions / spec + todos: a row for a field nothing reads"]),
        ("`untrusted_input`, `writing` |", "`untrusted_input` |", ["guests / writing: not in the table"]),
        ("`shares`, `wordpress`, and every plugin", "`wordpress`, `kv`, and every plugin",
         ["approval / kv: a row for a field nothing reads", "approval / shares: not in the table"]),
    ])
    def test_a_wrong_row_is_reported(self, old, new, wanted):
        doc = self.PAGE.read_text()
        assert doc.count(old) == 1, old
        assert self.problems(doc.replace(old, new)) == wanted

    @pytest.mark.parametrize("heading, prefix", [
        ("## The skills", "todos: not"), ("### What a skill needs", "needs /"),
        ("### Skills that come with others", "companions /"), ("### Skills with limits", "guests /"),
    ])
    def test_a_table_that_is_not_found_is_no_pass(self, heading, prefix):
        doc = self.PAGE.read_text()
        assert doc.count(f"{heading}\n") == 1
        assert any(p.startswith(prefix) for p in self.problems(doc.replace(f"{heading}\n", "## Moved\n")))


#: Tables whose header names one item of a dict or list of dataclasses.
CONFIG_ITEMS = {
    "users.<id>": UserConfig,
    "providers.<id>": ProviderConfig,
    "briefings.shared_blocks": BriefingSharedBlock,
}

#: Item fields that are not keys of the file: the loader fills them from the
#: retired spellings the page describes in prose.
CONFIG_ITEM_NOT_SETTINGS = {
    "users.<id>.briefings",
    "users.<id>.legacy_briefing_seeds",
    "users.<id>.default_briefings",
}

#: Documented defaults that are not the dataclass's, each with the reason.
CONFIG_COMPUTED_DEFAULTS = {
    "security.credential_broker.enforce_reveal": "follows `enabled`",
    "users.<id>.display_name": "the loader falls back to the user id",
}

#: Dict-valued tables with a fixed set of keys, from the code that reads them.
#: The keys of every other dict field are names the operator chooses.
CONFIG_CLOSED_TABLES = {
    "models.overrides": set(_OVERRIDABLE_FIELDS - LEGACY_FIELD_NAMES),
    "providers.<id>.compat": set(COMPAT_TABLE_KEYS),
    "servarr.apps.<app>": {field.name for field in dataclasses.fields(ServarrApp)},
    "servarr.defaults.<app>": {
        key for keys in SERVARR_DEFAULT_FIELDS.values() for key in keys
    },
    "speech_gate.ack_reactions": {*DEFAULT_ACK_REACTIONS, "default"},
}

#: Collections of dataclasses with a heading and no table of keys, each with
#: the reason.
CONFIG_ITEMS_IN_PROSE = {
    "default_briefings": "deprecated, and read once from entries of the old shape",
}

UNSET = object()


def config_doc() -> str:
    """The configuration pages, joined. Every row is scoped by its heading."""
    folder = ROOT / "docs" / "reference" / "configuration"
    return "\n".join(path.read_text() for path in sorted(folder.glob("*.md")))


def documented_settings(text: str) -> dict[str, str | None]:
    """`table.key` -> the default cell, for every row of a settings table.

    A heading that names a table in backticks opens it, and deeper headings
    without a name stay in it. Only a table whose header row starts with
    "Setting" or "Old setting" holds keys, and only one with a "Default"
    column says a default; the rest map to `None`.
    """
    found: dict[str, str | None] = {}
    table, level, columns, fenced = None, 0, None, False
    for line in text.splitlines():
        if line.startswith("```"):
            fenced = not fenced
        if fenced:
            continue
        heading = re.match(r"(#+) (.*)", line)
        if heading:
            columns = None
            depth = len(heading[1])
            named = re.fullmatch(r"`\[{1,2}([^\]`]+)\]{1,2}`", heading[2].strip())
            if named:
                table, level = named[1], depth
            elif heading[2].strip() == "Top-level settings":
                table, level = "", depth
            elif depth <= level:
                table = None
            continue
        if not line.startswith("|"):
            columns = None
            continue
        cells = [cell.strip() for cell in re.split(r"(?<!\\)\|", line)[1:-1]]
        if columns is None:
            columns = cells
            continue
        if table is None or columns[0] not in {"Setting", "Old setting"}:
            continue
        for key in re.findall(r"`([a-z_0-9]+)`", cells[0]):
            default = cells[columns.index("Default")] if "Default" in columns else None
            path = f"{table}.{key}" if table else key
            assert path not in found, f"{path} has two rows"
            found[path] = default
    return found


def documented_tables(text: str) -> set[str]:
    return set(re.findall(r"^#+ `\[{1,2}([^\]`]+)\]{1,2}`$", text, re.M))


def config_settings() -> dict[str, object]:
    """`table.key` -> the dataclass default, for every key the file may hold."""
    settings: dict[str, object] = {}
    config = Config()
    not_settings = config_module._NOT_CONFIGURATION
    for path in walk_fields(config):
        if path in not_settings or any(part.startswith("_") for part in path.split(".")):
            continue
        value = config
        for part in path.split("."):
            value = getattr(value, part)
        settings[path] = value
    for table, item in CONFIG_ITEMS.items():
        for field in dataclasses.fields(item):
            path = f"{table}.{field.name}"
            if path in CONFIG_ITEM_NOT_SETTINGS or field.name.startswith("_"):
                continue
            if field.default is not dataclasses.MISSING:
                settings[path] = field.default
            elif field.default_factory is not dataclasses.MISSING:
                settings[path] = field.default_factory()
            else:
                settings[path] = UNSET
    return settings


def config_dicts(instance: object, prefix: str = "") -> set[str]:
    """Every dict or collection field, which is a table or a row of its parent."""
    found = set()
    for field in dataclasses.fields(instance):
        value = getattr(instance, field.name)
        path = f"{prefix}.{field.name}" if prefix else field.name
        if dataclasses.is_dataclass(value):
            found |= config_dicts(value, path)
        elif isinstance(value, dict):
            found.add(path)
    return found


def config_collections(config: object) -> set[str]:
    """Every list or dict of dataclasses, whose items are tables of their own."""
    found = set()
    for section in walk_sections(config):
        value = config
        for part in section.path.split("."):
            value = getattr(value, part)
        if not dataclasses.is_dataclass(value):
            found.add(section.path)
    return found


def undeclared_collections(config: object) -> list[str]:
    """Collections whose item fields nothing above compares with the pages."""
    declared = CONFIG_ITEMS.keys() | CONFIG_CLOSED_TABLES.keys() | CONFIG_ITEMS_IN_PROSE.keys()
    return sorted(config_collections(config) - {re.sub(r"\.<\w+>$", "", path) for path in declared})


def undocumented_settings(text: str) -> list[str]:
    rows, tables = documented_settings(text), documented_tables(text)
    missing = [path for path in config_settings() if path not in rows]
    missing += [path for path in CONFIG_ITEMS_IN_PROSE if path not in tables]
    missing += [
        f"{table}.{key}" for table, keys in CONFIG_CLOSED_TABLES.items()
        for key in keys if f"{table}.{key}" not in rows
    ]
    for path in config_dicts(Config()):
        named = {path, f"{path}.<id>", f"{path}.<app>"}
        if path not in rows and not named & tables:
            missing.append(path)
    return sorted(missing)


def rows_naming_no_setting(text: str) -> list[str]:
    known = set(config_settings()) | config_dicts(Config())
    known |= {section.path for section in walk_sections(Config())}
    known |= {f"{table}.{key}" for table, keys in CONFIG_CLOSED_TABLES.items() for key in keys}
    free = config_dicts(Config()) - CONFIG_CLOSED_TABLES.keys()
    return sorted(
        path for path in documented_settings(text)
        if path not in known and path.rpartition(".")[0] not in free
    )


def documented_default(cell: str) -> object:
    """The value a default cell states: its first code span as TOML, or no value."""
    if cell.startswith(("unset", "required")):
        return None if cell.startswith("unset") else UNSET
    span = re.match(r"`([^`]+)`", cell)
    if not span:
        return cell
    try:
        return tomllib.loads(f"value = {span[1]}")["value"]
    except tomllib.TOMLDecodeError:
        return cell


def wrong_defaults(text: str) -> list[str]:
    """Settings whose row states no default, or not the dataclass's."""
    wrong = []
    actual = config_settings()
    for path in config_dicts(Config()):
        value = Config()
        for part in path.split("."):
            value = getattr(value, part)
        actual.setdefault(path, value)
    for kind, emoji in DEFAULT_ACK_REACTIONS.items():
        actual[f"speech_gate.ack_reactions.{kind}"] = emoji
    for path, cell in documented_settings(text).items():
        if path not in actual or path in CONFIG_COMPUTED_DEFAULTS:
            continue
        if cell is None:
            wrong.append(f"{path}: the page has no default")
            continue
        said, value = documented_default(cell), actual[path]
        value = str(value) if isinstance(value, Path) else value
        value = list(value) if isinstance(value, (tuple, set, frozenset)) else value
        if said != value or isinstance(said, bool) != isinstance(value, bool):
            wrong.append(f"{path}: the page says {cell}, the code {value!r}")
    return sorted(wrong)


class TestTheConfigurationReference:
    """`docs/reference/configuration/` against the `Config` tree.

    Scoped by table: `enabled` and `model` are keys of a dozen tables, so a
    search for the bare name finds almost any deleted row somewhere else.
    """

    def test_every_setting_has_a_row_under_its_table(self):
        missing = undocumented_settings(config_doc())
        assert not missing, "no row in docs/reference/configuration/: " + ", ".join(missing)

    def test_no_row_names_a_setting_that_does_not_exist(self):
        stale = rows_naming_no_setting(config_doc())
        assert not stale, "documented, but not a setting: " + ", ".join(stale)

    def test_every_documented_default_is_the_code_s(self):
        wrong = wrong_defaults(config_doc())
        assert not wrong, "\n".join(wrong)

    def test_the_exceptions_are_still_needed(self):
        rows, actual = documented_settings(config_doc()), config_settings()
        for path in CONFIG_COMPUTED_DEFAULTS:
            assert documented_default(rows[path]) != actual[path], f"{path} needs no exception"
        fields = {
            f"{table}.{field.name}"
            for table, item in CONFIG_ITEMS.items() for field in dataclasses.fields(item)
        }
        assert CONFIG_ITEM_NOT_SETTINGS <= fields

    def test_every_collection_of_tables_is_accounted_for(self):
        assert not undeclared_collections(Config())

        @dataclasses.dataclass
        class Wider(Config):
            widgets: list[ServarrApp] = dataclasses.field(default_factory=list)

        assert undeclared_collections(Wider()) == ["widgets"]

    def test_a_table_with_a_fixed_set_of_keys_is_held_to_it(self):
        text = config_doc()
        for old, table in (
            ("output_cap", "models.overrides"),
            ("cost_accounting", "providers.<id>.compat"),
            ("quality_profile", "servarr.defaults.<app>"),
            ("celebration", "speech_gate.ack_reactions"),
        ):
            assert text.count(f"\n| `{old}` |") == 1
            renamed = text.replace(f"\n| `{old}` |", "\n| `nonsense` |")
            assert undocumented_settings(renamed) == [f"{table}.{old}"]
            assert rows_naming_no_setting(renamed) == [f"{table}.nonsense"]

    def test_the_index_links_every_table(self):
        index = (ROOT / "docs" / "reference" / "configuration" / "index.md").read_text()
        linked = set(re.findall(r"\[`\[{1,2}([^\]`]+)\]{1,2}`\]\(", index))
        settings = config_settings()
        tables = {
            section.path for section in walk_sections(Config())
            if any(path.rpartition(".")[0] == section.path for path in settings)
        }
        tables |= CONFIG_ITEMS.keys() | {"models.aliases", "private_hosts", "servarr.apps.<app>"}
        assert not tables - linked, f"not in the index: {sorted(tables - linked)}"

    def test_the_guards_report_a_deleted_row_a_stale_one_and_a_changed_default(self):
        text = config_doc()
        row = "| `accuracy_threshold_m` | `100.0` |"
        enabled = "| `enabled` | `false` | Learn and use playbooks |\n"
        assert text.count(row) == text.count(enabled) == 1

        assert undocumented_settings(text.replace(enabled, "")) == ["playbooks.enabled"]
        assert undocumented_settings(text.replace("## `[models.aliases]`", "## Aliases")) == [
            "models.aliases",
        ]
        renamed = text.replace(row, "| `accuracy_m` | `100.0` |")
        assert undocumented_settings(renamed) == ["location.accuracy_threshold_m"]
        assert rows_naming_no_setting(renamed) == ["location.accuracy_m"]
        changed = wrong_defaults(text.replace(row, "| `accuracy_threshold_m` | `50.0` |"))
        assert len(changed) == 1 and changed[0].startswith("location.accuracy_threshold_m:")


# --- The command pages -------------------------------------------------------

CLI_DOCS = ROOT / "docs" / "reference" / "cli"


#: Command path -> its options, each a tuple of the spellings it has.
CommandOptions = dict[tuple[str, ...], set[tuple[str, ...]]]


def section_of(doc: str, heading: str) -> str:
    """The text of one `##` section, its `###` sections included."""
    m = re.search(rf"^## {re.escape(heading)}\n(.*?)(?=^## |\Z)", doc, re.M | re.S)
    return m.group(1) if m else ""


def fenced_lines(text: str) -> list[str]:
    """The lines of every code block, continued ones joined, without trailing comments."""
    blocks = re.findall(r"^```\w*\n(.*?)^```", text, re.M | re.S)
    return [re.sub(r"\s+#\s.*", "", ln) 
            for block in blocks for ln in re.sub(r"\\\n\s*", "", block).splitlines() if ln.strip()]


def code_in(text: str) -> str:
    return "\n".join(fenced_lines(text) + re.findall(r"`([^`\n]+)`", text))


def argparse_commands(parser: argparse.ArgumentParser, path: tuple[str, ...]):
    """`(path, options)` of each command a parser takes, an option being its spellings.

    Hidden options are left out.
    """
    subs = [a for a in parser._actions if isinstance(a, argparse._SubParsersAction)]
    for action in subs:
        for name, child in action.choices.items():
            yield from argparse_commands(child, (*path, name))
    if subs:
        return
    options = {
        tuple(a.option_strings) for a in parser._actions
        if a.option_strings and a.help is not argparse.SUPPRESS and "--help" not in a.option_strings
    }
    # `istota resource list` is a positional with choices, not a subparser.
    first = next((a for a in parser._actions if not a.option_strings), None)
    names = list(first.choices) if first is not None and first.choices else [None]
    for name in names:
        yield ((*path, name) if name else path), options


def click_commands(command: click.Command, path: tuple[str, ...]):
    if isinstance(command, click.Group):
        for name, child in command.commands.items():
            yield from click_commands(child, (*path, name))
        return
    yield path, {
        tuple(opts) for p in command.params if isinstance(p, click.Option) and not p.hidden
        for opts in (p.opts, p.secondary_opts) if opts
    }


class _Parsed(Exception):
    """Carries the parser a module's `main` built out of it, before it parses."""


def migrate_commands() -> CommandOptions:
    """The `migrate` verbs whose options are in a parser of the module's own."""
    def stop(parser, *_args, **_kwargs):
        raise _Parsed(parser)

    names = re.findall(r'argv\[:2\] == \["migrate", "([\w-]+)"\]', source_of(cli._main))
    assert names, "no peeled migrate verbs found: did cli._main change shape?"
    found: CommandOptions = {}
    for name in names:
        with (
            mock.patch.object(argparse.ArgumentParser, "parse_args", stop),
            mock.patch.object(sys, "argv", ["istota", "migrate", name]),
            pytest.raises(_Parsed) as caught,
        ):
            cli.main()
        found |= dict(argparse_commands(caught.value.args[0], ("migrate", name)))
    return found


def istota_commands() -> CommandOptions:
    found = dict(argparse_commands(cli.build_parser(), ()))
    # `main` takes these off the command line before the parser sees them.
    found |= dict(argparse_commands(cli_briefings.build_parser(), ("briefings",)))
    found |= migrate_commands()
    found.pop(("money",), None)
    found |= dict(click_commands(money_cli, ("money",)))
    return found


def command_sections(doc: str) -> dict[str, str]:
    """Top-level command -> its section, as the `## Commands` table links them."""
    headings = {
        re.sub(r"[^\w\s-]", "", h.lower()).strip().replace(" ", "-"): h
        for h in re.findall(r"^## (.+)$", doc, re.M)
    }
    out = {}
    for row in section_of(doc, "Commands").splitlines():
        link = re.search(r"\]\(#([\w-]+)\) \|$", row)
        if link:
            for name in re.findall(r"`(?:istota )?([\w-]+)`", row.split("|")[1]):
                out[name] = headings.get(link.group(1), "")
    return out


def names_path(line: str, program: str, path: tuple[str, ...]) -> bool:
    """Whether a synopsis line is for `path`; `list|ensure` stands for both."""
    words = line.split()
    return words[:1] == [program] and len(words) > len(path) and all(
        part in word.strip("[]").split("|") for part, word in zip(path, words[1:])
    )


#: Commands whose verbs share one flat parser, so that a verb takes options it
#: has no use for. The section has to name those, and not each synopsis.
SHARED_PARSERS = {"briefings", "email", "resource", "secret"}


def names_option(text: str, opt: str) -> bool:
    return re.search(rf"(?<![\w-]){opt}(?![\w-])", text) is not None


def undocumented_commands(doc: str, commands_: CommandOptions) -> list[str]:
    sections = command_sections(doc)
    problems = []
    for path, options in sorted(commands_.items()):
        if path[0] not in sections:
            problems.append(f"{path[0]}: not in the table")
            continue
        section = section_of(doc, sections[path[0]])
        own = "\n".join(ln for ln in fenced_lines(section) if names_path(ln, "istota", path))
        if not own:
            problems.append(f"{' '.join(path)}: no synopsis")
        # A synopsis can leave its options to a table below it, by saying so.
        elsewhere = path[0] in SHARED_PARSERS or "[OPTIONS]" in own or "[the options of" in own
        code = code_in(section)
        for spellings in sorted(options):
            # The Money section names `-u` once for all of its commands.
            where = code if elsewhere or (path[0] == "money" and "-u" in spellings) else own
            if not any(names_option(where, opt) for opt in spellings):
                problems.append(f"{' '.join(path)}: {spellings[-1]}")
    return problems


def synopses_of_nothing(doc: str, commands_: CommandOptions) -> list[str]:
    """Synopsis lines whose command, or an option on them, the program does not take."""
    global_options = {opt for a in cli.build_parser()._actions for opt in a.option_strings}
    problems = [
        f"{name}: a row for no command" for name in command_sections(doc)
        if name not in {path[0] for path in commands_}
    ]
    for line in fenced_lines(doc):
        if not line.startswith("istota ") or line.startswith("istota ["):
            continue
        matches = [path for path in commands_ if names_path(line, "istota", path)]
        if not matches:
            problems.append(f"{line}: no such command")
            continue
        takes = global_options.union(*(opts for path in matches for opts in commands_[path]))
        problems += [
            f"{line}: {opt}" for opt in re.findall(r"(?<![\w-])--[a-z][\w-]*", line)
            if opt not in takes
        ]
    return problems


def usage_verbs(script: str) -> dict[str, set[str]]:
    """verb -> long options, from the usage text at the top of an `istota-stack`."""
    head = (ROOT / script).read_text().split("# --- end usage ---")[0]
    # A synopsis goes on over indented lines that open with a bracket or a bar.
    head = re.sub(r"\n# {10,}(?=[\[(|])", " ", head)
    verbs: dict[str, set[str]] = {}
    for m in re.finditer(r"^#   istota-stack (\S.*)$", head, re.M):
        synopsis = re.split(r"\s{2,}", m.group(1))[0]
        for name in re.findall(r"(?:^|(?<= \| ))([a-z][\w-]*)", re.sub(r"\[.*", "", synopsis)):
            verbs.setdefault(name, set()).update(re.findall(r"--[a-z][\w-]*", synopsis))
    # The Mac's own handling of two verbs that it otherwise passes on.
    for name in re.findall(r"`([a-z][\w-]*)\s(?:#\s)?<", head):
        verbs.setdefault(name, set())
    # `setup --desktop-app` is only in the text beside `setup`.
    if re.search(r"^#\s+--desktop-app ", head, re.M):
        verbs["setup"].add("--desktop-app")
    assert len(verbs) > 10, f"{script}: the usage text changed shape"
    return verbs


def verb_problems(doc: str, verbs: dict[str, set[str]]) -> list[str]:
    rows = set(re.findall(r"^\| `([\w-]+)` \|", section_of(doc, "Verbs"), re.M))
    lines = fenced_lines(doc)
    problems = [f"{v}: a row for no verb" for v in sorted(rows - verbs.keys())]
    for line in lines:
        words = line.split()
        if words[0] != "istota-stack" or len(words) < 2:
            continue
        named = [v for v in words[1].split("|") if v in verbs]
        if not named:
            problems.append(f"{line}: no such verb")
            continue
        takes = set().union(*(verbs[v] for v in named))
        problems += [
            f"{line}: {opt}" for opt in re.findall(r"(?<![\w-])--[a-z][\w-]*", line)
            if opt not in takes
        ]
    for verb, options in sorted(verbs.items()):
        if verb not in rows:
            problems.append(f"{verb}: not in the table")
        for opt in sorted(options):
            if not any(names_path(ln, "istota-stack", (verb,)) and names_option(ln, opt) for ln in lines):
                problems.append(f"{verb}: {opt}")
    return problems


def without_line(doc: str, starts: str) -> str:
    """The page less the one line that starts so."""
    lines = doc.splitlines(keepends=True)
    kept = [ln for ln in lines if not ln.startswith(starts)]
    assert len(lines) - len(kept) == 1, f"{starts!r} is on {len(lines) - len(kept)} lines"
    return "".join(kept)


class TestTheIstotaPage:
    PAGE = CLI_DOCS / "istota.md"

    def test_every_command_and_option_is_in_its_section(self):
        assert undocumented_commands(self.PAGE.read_text(), istota_commands()) == []

    def test_every_synopsis_is_a_command(self):
        assert synopses_of_nothing(self.PAGE.read_text(), istota_commands()) == []

    def test_a_deleted_entry_is_reported(self):
        doc, found = self.PAGE.read_text(), istota_commands()
        assert undocumented_commands(without_line(doc, "| `istota devbox` |"), found) == [
            "devbox: not in the table",
        ]
        for line, command in (
            ("istota user lookup ", "user lookup"),
            ("istota money revenue-register ", "money revenue-register"),
            ("istota resource list ", "resource list"),
        ):
            problems = undocumented_commands(without_line(doc, line), found)
            assert f"{command}: no synopsis" in problems
            # The same line in another section does not stand in for it.
            moved = without_line(doc, line) + f"\n## Elsewhere\n\n```bash\n{line}\n```\n"
            assert f"{command}: no synopsis" in undocumented_commands(moved, found)
        assert "user ensure: --language" in undocumented_commands(
            without_line(doc, "| `--language TAG` |"), found,
        )

    def test_a_stale_command_and_option_are_reported(self):
        doc = self.PAGE.read_text() + "\n```bash\nistota user rename X\nistota list --all\n```\n"
        assert synopses_of_nothing(doc, istota_commands()) == [
            "istota user rename X: no such command", "istota list --all: --all",
        ]

    def test_an_option_named_only_by_a_neighbour_is_reported(self):
        doc, found = self.PAGE.read_text(), istota_commands()
        for command, opt in (
            ("money rename-account", "--dry-run"),
            ("money config import", "--dry-run"),
            ("migrate import-standalone", "--dry-run"),
            ("push keygen", "--force"),
        ):
            line = next(ln for ln in doc.splitlines() if ln.startswith(f"istota {command}"))
            cut = doc.replace(line, line.replace(opt, "", 1))
            assert cut != doc
            assert f"{command}: {opt}" in undocumented_commands(cut, found)


class TestTheIstotaStackPages:
    PAGES = {
        "host/istota-stack": CLI_DOCS / "istota-stack.md",
        "host/mac/istota-stack": CLI_DOCS / "istota-stack-on-the-mac.md",
    }

    def test_every_verb_and_option_of_the_usage_text_is_on_the_page(self):
        for script, page in self.PAGES.items():
            assert verb_problems(page.read_text(), usage_verbs(script)) == [], script

    def test_a_deleted_entry_is_reported(self):
        for script, page in self.PAGES.items():
            doc, verbs = page.read_text(), usage_verbs(script)
            for verb in verbs:
                assert f"{verb}: not in the table" in verb_problems(
                    without_line(doc, f"| `{verb}` |"), verbs,
                )
            assert verb_problems(doc.replace("[--dry-run]", ""), verbs)
            stale = doc.replace("## Verbs\n\n", "## Verbs\n\n| `launch` | Nothing |\n", 1)
            assert verb_problems(stale, verbs) == ["launch: a row for no verb"]
            for line, problem in (
                ("istota-stack vanish", "istota-stack vanish: no such verb"),
                ("istota-stack restore --wipe", "istota-stack restore --wipe: --wipe"),
            ):
                assert verb_problems(f"{doc}\n```bash\n{line}\n```\n", verbs) == [problem]


def table_ids(doc: str) -> list[str]:
    """The first cell of each table row that is one check id."""
    return re.findall(r"^\| `([a-z0-9_]+\.[a-z0-9_]+)` \|", doc, re.M)


class TestTheDoctorPage:
    PAGE = ROOT / "docs" / "reference" / "doctor-checks.md"

    @staticmethod
    def problems(doc: str) -> list[str]:
        ids = table_ids(doc)
        registry = {name for name, _check in doctor.CHECKS} | {doctor.CONFIG_GATE}
        return sorted(
            [f"{i}: not in a table" for i in registry - set(ids)]
            + [f"{i}: a row for no check" for i in set(ids) - registry]
            + [f"{i}: twice" for i in set(ids) if ids.count(i) > 1]
        )

    def test_the_tables_are_the_registry(self):
        assert self.problems(self.PAGE.read_text()) == []

    def test_a_deleted_a_stale_and_a_doubled_row_are_reported(self):
        doc = self.PAGE.read_text()
        for name in ("config.loaded", "runtime.bwrap", "i18n.catalog"):
            gone = without_line(doc, f"| `{name}` |") + f"\nSee `{name}`.\n"
            assert self.problems(gone) == [f"{name}: not in a table"]
        assert self.problems(doc + "| `runtime.nothing` | |\n") == [
            "runtime.nothing: a row for no check",
        ]
        assert self.problems(doc + "| `runtime.bwrap` | |\n") == ["runtime.bwrap: twice"]


class TestTheChatCommandPage:
    PAGE = ROOT / "docs" / "reference" / "commands.md"

    @staticmethod
    def problems(doc: str) -> list[str]:
        named = {
            name
            for row in section_of(doc, "Available commands").splitlines() if row.startswith("| `")
            for name in re.findall(r"`!([a-z]+)", row.split("|")[1])
        }
        return sorted(
            [f"!{n}: not in the table" for n in commands.COMMANDS.keys() - named]
            + [f"!{n}: a row for no command" for n in named - commands.COMMANDS.keys()]
        )

    def test_the_table_is_the_registry(self):
        assert self.problems(self.PAGE.read_text()) == []

    def test_a_deleted_and_a_stale_row_are_reported(self):
        doc = self.PAGE.read_text()
        for row, name in (("| `!steer TEXT` |", "steer"), ("| `!flagged` |", "flagged")):
            assert self.problems(without_line(doc, row) + f"\n`!{name}`\n") == [
                f"!{name}: not in the table",
            ]
        assert self.problems(doc.replace("| `!flagged` |", "| `!flags` |")) == [
            "!flagged: not in the table", "!flags: a row for no command",
        ]


class TestTheWebAppPage:
    PAGE = ROOT / "docs" / "reference" / "web-interface.md"
    ROUTES = ROOT / "web" / "src" / "routes"

    @classmethod
    def routes(cls) -> set[str]:
        """The address of each page folder. A `(group)` folder is in no address."""
        return {
            "/" + "/".join(
                part for part in page.parent.relative_to(cls.ROUTES).parts
                if not part.startswith("(")
            )
            for page in cls.ROUTES.rglob("+page.svelte")
        }

    @classmethod
    def problems(cls, doc: str) -> list[str]:
        rows = re.findall(r"^\| `(/[^`]*)` \|", section_of(doc, "Addresses"), re.M)
        routes = cls.routes()
        return sorted(
            [f"{r}: not in the table" for r in routes - set(rows)]
            + [f"{r}: a row for no page" for r in set(rows) - routes]
            + [f"{r}: twice" for r in set(rows) if rows.count(r) > 1]
        )

    def test_the_table_is_the_route_folders(self):
        routes = self.routes()
        assert {"/", "/login", "/admin/logs"} <= routes
        assert self.problems(self.PAGE.read_text()) == []

    def test_a_deleted_a_stale_and_a_doubled_row_are_reported(self):
        doc = self.PAGE.read_text()
        for route in ("/", "/login", "/chat", "/health/labs/panel"):
            gone = without_line(doc, f"| `{route}` |") + f"\nSee `{route}`.\n"
            assert self.problems(gone) == [f"{route}: not in the table"]
        row = "| `/chat` |"
        assert self.problems(doc.replace(row, f"| `/nothing` | | |\n{row}", 1)) == [
            "/nothing: a row for no page",
        ]
        assert self.problems(doc.replace(row, f"{row} | |\n{row}", 1)) == ["/chat: twice"]


def first_column(rows: str) -> list[str]:
    """The names in backticks that open the rows of a table, in order."""
    return re.findall(r"^\| `([^`]+)` \|", rows, re.M)


def name_problems(documented: list[str], read: set[str]) -> list[str]:
    return sorted(
        [f"{n}: not in the table" for n in read - set(documented)]
        + [f"{n}: a row for a field nothing reads" for n in set(documented) - read]
        + [f"{n}: twice" for n in set(documented) if documented.count(n) > 1]
    )


class TestTheCronMdPage:
    PAGE = ROOT / "docs" / "reference" / "files" / "cron-md.md"

    @staticmethod
    def fields() -> set[str]:
        """The keys `_parse_job` reads off a `[[jobs]]` table."""
        return set(re.findall(r"\bj\.get\(\s*\"(\w+)\"", source_of(cron_loader._parse_job)))

    @classmethod
    def problems(cls, doc: str) -> list[str]:
        return name_problems(first_column(section_of(doc, "Fields")), cls.fields())

    def test_the_table_is_what_the_loader_reads(self):
        fields = self.fields()
        assert {"name", "cron", "timezone", "egress", "mail_posture"} <= fields
        assert self.problems(self.PAGE.read_text()) == []

    def test_every_job_attribute_the_file_sets_was_found(self):
        """A key read some other way than `j.get(...)` would escape the pattern."""
        daemon_only = {
            "egress_kept", "egress_problem", "egress_written", "model_refused", "model_split",
            "reach_problem", "reach_written",
        }
        assert {f.name for f in dataclasses.fields(cron_loader.CronJob)} - self.fields() == daemon_only

    def test_a_deleted_a_stale_and_a_doubled_row_are_reported(self):
        doc = self.PAGE.read_text()
        for field in sorted(self.fields()):
            gone = re.sub(rf"^\| `{field}` \|.*\n", "", doc, count=1, flags=re.M)
            assert self.problems(gone + f"\nSee `{field}`.\n") == [f"{field}: not in the table"]
        row = "| `once` |"
        assert self.problems(doc.replace(row, f"| `twice` | | |\n{row}", 1)) == [
            "twice: a row for a field nothing reads",
        ]
        assert self.problems(doc.replace(row, f"{row} | |\n{row}", 1)) == ["once: twice"]


class TestTheHeartbeatMdPage:
    PAGE = ROOT / "docs" / "reference" / "files" / "heartbeat-md.md"

    @staticmethod
    def tables() -> dict[str, set[str]]:
        """What the parser and each check's handler read, by the page's heading."""
        parser = source_of(heartbeat.parse_heartbeat_text)
        return {
            "Settings": set(re.findall(r"\bsettings_data\.get\(\"(\w+)\"", parser)),
            "Fields of every check": set(re.findall(r"\bcheck_data\.get\(\"(\w+)\"", parser)),
            "Check types": set(heartbeat._CHECK_HANDLERS),
            **{
                f"`{kind}`": set(re.findall(
                    r"\bcheck\.config\.get\(\"(\w+)\"", source_of(handler),
                ))
                for kind, handler in heartbeat._CHECK_HANDLERS.items()
            },
        }

    @staticmethod
    def section(doc: str, heading: str) -> str:
        """The text under a `##` or `###` heading, up to the next one of either."""
        found = re.search(
            rf"^##+ {re.escape(heading)}\n(.*?)(?=^##+ |\Z)", doc, re.M | re.S,
        )
        return found.group(1) if found else ""

    @classmethod
    def problems(cls, doc: str) -> list[str]:
        problems = [
            f"{heading} / {problem}"
            for heading, read in cls.tables().items()
            for problem in name_problems(first_column(cls.section(doc, heading)), read)
        ]
        for kind, defaults in heartbeat.CHECK_CONFIG_DEFAULTS.items():
            section = cls.section(doc, f"`{kind}`")
            for field, value in defaults.items():
                cell = re.search(rf"^\| `{field}` \| ([^|]*) \|", section, re.M)
                wanted = "None" if value in ("", None) else f"`{str(value).lower() if isinstance(value, bool) else value}`"
                if cell and cell.group(1) != wanted:
                    problems.append(f"`{kind}` / {field}: the default is {wanted}")
        return sorted(problems)

    def test_the_tables_are_what_the_code_reads(self):
        tables = self.tables()
        assert all(tables.values())
        assert "quiet_hours" in tables["Settings"] and "command" in tables["`shell-command`"]
        assert self.problems(self.PAGE.read_text()) == []

    def test_a_deleted_a_stale_and_a_wrong_row_are_reported(self):
        doc = self.PAGE.read_text()
        for heading, read in self.tables().items():
            for name in sorted(read):
                gone = re.sub(
                    rf"(^##+ {re.escape(heading)}\n(?:(?!^##+ ).*\n)*?)\| `{name}` \|.*\n",
                    r"\1", doc, count=1, flags=re.M,
                )
                assert f"{heading} / {name}: not in the table" in self.problems(gone)
        assert self.problems(doc.replace("| `timeout` | `10` |", "| `timeout` | `11` |")) == [
            "`url-health` / timeout: the default is `10`",
        ]
        assert self.problems(doc.replace("| `url` |", "| `uri` |")) == [
            "`url-health` / uri: a row for a field nothing reads",
            "`url-health` / url: not in the table",
        ]


def codes_in_first_column(section: str) -> list[str]:
    """Every name in backticks in the first cell of a table's rows, in order."""
    return [
        name for cell in re.findall(r"^\| ([^|]*) \|", section, re.M)
        for name in re.findall(r"`([^`]+)`", cell)
    ]


def column_values(table: str, column: str) -> set[str]:
    """What the CHECK of one column in `schema.sql` allows."""
    schema = (ROOT / "schema.sql").read_text()
    body = re.search(rf"^CREATE TABLE IF NOT EXISTS {table} \((.*?)^\);", schema, re.M | re.S).group(1)
    allowed = re.search(rf"\b{column} IN \((.*?)\)", body, re.S)
    return set(re.findall(r"'(\w+)'", allowed.group(1)))


def table_problems(doc: str, tables: dict[tuple[str, str], set[str]]) -> list[str]:
    """`tables` maps `(heading, a name only that table's section part holds)` to its names.

    A section can hold two tables, so the part after the marker is what is read.
    """
    problems = []
    for (heading, marker), read in tables.items():
        section = TestTheHeartbeatMdPage.section(doc, heading)
        table = section[section.find(marker):].split("\n\n")[0] if marker in section else ""
        problems += [f"{heading} / {p}" for p in name_problems(codes_in_first_column(table), read)]
    return sorted(problems)


class TestTheBriefingsPage:
    PAGE = ROOT / "docs" / "reference" / "briefings.md"

    @staticmethod
    def tables() -> dict[tuple[str, str], set[str]]:
        return {
            ("Sources", "| Kind | Reads | Settings |"): set(briefing_models.SOURCE_KINDS),
            ("Sources for a group", "| Kind | Reads |"): set(briefing_models.GROUP_SOURCE_KINDS),
            ("Shared blocks", "| Format | In the web app | Made by |"): set(briefing_models.SHARED_RENDER_MODES),
            ("Editions of a group", "| State | Meaning |\n|---|---|\n| `queued`"):
                column_values("group_briefing_runs", "state"),
            ("Editions of a group", "| State | Meaning |\n|---|---|\n| `pending`"):
                column_values("group_briefing_recipients", "state"),
        }

    @classmethod
    def problems(cls, doc: str) -> list[str]:
        presets = re.findall(r"^\| [^|]+ \| `(\w+)` \|", section_of(doc, "Presets"), re.M)
        sites = re.findall(r"`(\w+)`", TestTheHeartbeatMdPage.section(doc, "Website presets"))
        return table_problems(doc, cls.tables()) + [
            f"Presets / {p}" for p in name_problems(presets, {t["id"] for t in briefing_models.BLOCK_TEMPLATES})
        ] + [f"Website presets / {p}" for p in name_problems(sites, set(BROWSE_PRESETS))]

    def test_the_tables_are_what_the_code_has(self):
        assert all(self.tables().values())
        assert self.problems(self.PAGE.read_text()) == []

    def test_a_deleted_and_a_stale_name_are_reported(self):
        doc = self.PAGE.read_text()
        for old, new, wanted in [
            ("| `rss` |", "| `atom` |", ["Sources / atom: a row for a field nothing reads", "Sources / rss: not in the table"]),
            ("`published` |", "`posted` |", ["Editions of a group / posted: a row for a field nothing reads",
                                            "Editions of a group / published: not in the table"]),
            ("| `uncertain` |", "| Unsure |", ["Editions of a group / uncertain: not in the table"]),
            ("| `agent` |", "| Agent |", ["Shared blocks / agent: not in the table"]),
            ("| `group_file` |", "| A file |", ["Sources for a group / group_file: not in the table"]),
            ("| `reminder` |", "| |", ["Presets / reminder: not in the table"]),
            ("`techmeme`, ", "", ["Website presets / techmeme: not in the table"]),
        ]:
            assert doc.count(old) == 1, old
            assert self.problems(doc.replace(old, new)) == wanted


class TestTheAssignmentsPage:
    PAGE = ROOT / "docs" / "reference" / "assignments.md"

    @staticmethod
    def tables() -> dict[tuple[str, str], set[str]]:
        return {
            ("Checked items", "| Check |"): set(assignment_validators.CHECKS),
            ("States", "| State |"): column_values("assignments", "state"),
            ("Pauses", "| Reason |"): {"user", *assignment_lifecycle.SYSTEM_PAUSE_REASONS},
        }

    @classmethod
    def problems(cls, doc: str) -> list[str]:
        verbs = set(re.findall(
            r"`([a-z]+)(?: done)?`",
            section_of(doc, "Commands and refusals").partition("`show` has")[0],
        ))
        parsed = {path[1] for path, _ in argparse_commands(assignment_skill.build_parser(), ("assignment",))}
        return table_problems(doc, cls.tables()) + [f"Commands / {p}" for p in name_problems(sorted(verbs), parsed)]

    @staticmethod
    def limits() -> dict[str, int]:
        """A phrase of the page with `{}`, and the constant that fills it."""
        return {
            "| Title | Up to {} characters": assignment_charter.TITLE_MAX_CHARS,
            "| Goal | Up to {} characters": assignment_charter.GOAL_MAX_CHARS,
            "Checked or confirmed, up to {} characters each": assignment_charter.ITEM_MAX_CHARS,
            "A name of up to {} characters": assignment_charter.FROZEN_NAME_MAX_CHARS,
            "a value of up to {}.": assignment_charter.FROZEN_VALUE_MAX_CHARS,
            "every named column (up to {})": assignment_validators.MAX_COLUMNS,
            "a piece of text of up to {} characters": assignment_validators.MAX_TEXT_CHARS,
        }

    def test_the_tables_are_what_the_code_has(self):
        assert all(self.tables().values())
        assert self.problems(self.PAGE.read_text()) == []

    def test_the_limits_are_the_codes(self):
        doc = self.PAGE.read_text()
        assert [phrase for phrase, value in self.limits().items() if phrase.format(f"{value:,}") not in doc] == []

    def test_a_deleted_and_a_stale_name_are_reported(self):
        doc = self.PAGE.read_text()
        for old, new, wanted in [
            ("| `waiting` |", "| `held` |", ["States / held: a row for a field nothing reads", "States / waiting: not in the table"]),
            ("| `thrash` |", "| Repeats |", ["Pauses / thrash: not in the table"]),
            ("| `contains` |", "| Contains |", ["Checked items / contains: not in the table"]),
            ("`topup`, ", "`refill`, ", ["Commands / refill: a row for a field nothing reads", "Commands / topup: not in the table"]),
        ]:
            assert doc.count(old) == 1, old
            assert self.problems(doc.replace(old, new)) == wanted


class TestTheGoogleWorkspacePage:
    PAGE = ROOT / "docs" / "reference" / "google-workspace.md"
    PREFIX = "https://www.googleapis.com/auth/"

    @classmethod
    def problems(cls, doc: str) -> list[str]:
        rows = {
            label: (readonly, full) for label, readonly, full
            in re.findall(r"^\| ([^|`]+) \| (`[^|]*`) \| (`[^|]*`) \|$", section_of(doc, "Scopes"), re.M)
        }
        wanted = {
            service.label: tuple(
                " ".join(f"`{scope.removeprefix(cls.PREFIX)}`" for scope in scopes)
                for scopes in (service.readonly, service.full)
            )
            for service in google_scopes.SERVICES
        }
        return sorted(
            label for label in rows.keys() | wanted.keys() if rows.get(label) != wanted.get(label)
        )

    def test_the_scopes_are_the_codes(self):
        assert google_scopes.SERVICES
        assert self.problems(self.PAGE.read_text()) == []

    def test_a_deleted_and_a_changed_row_are_reported(self):
        doc = self.PAGE.read_text()
        for old, new, wanted in [
            ("| `gmail.modify` |", "| `gmail` |", ["Gmail"]),
            ("| Docs | `documents.readonly` |", "| Docs |", ["Docs"]),
            ("| Drive | `drive.readonly` |", "| Files | `drive.readonly` |", ["Drive", "Files"]),
        ]:
            assert doc.count(old) == 1, old
            assert self.problems(doc.replace(old, new)) == wanted


class TestTheServarrPage:
    PAGE = ROOT / "docs" / "reference" / "servarr.md"

    @staticmethod
    def problems(doc: str) -> list[str]:
        rows = re.findall(r"^\| `([a-z-]+)` \| .* \| (admin|requester) \|$", section_of(doc, "What each person may do"), re.M)
        documented = dict(rows)
        read = {path[1] for path, _ in argparse_commands(servarr_skill.build_parser(), ("servarr",))}
        return name_problems([name for name, _ in rows], read) + sorted(
            f"{name}: for {tier}" for name, tier in documented.items()
            if name in read and servarr_access.VERB_TIERS.get(name) != tier
        )

    def test_the_commands_and_who_may_use_them_are_the_codes(self):
        assert servarr_access.VERB_TIERS
        assert self.problems(self.PAGE.read_text()) == []

    def test_what_a_requester_cannot_use_with_a_command_is_named(self):
        section = section_of(self.PAGE.read_text(), "What each person may do")
        flags = [flag for (verb, flag), tier in servarr_access.FLAG_TIERS.items() if verb == "add" and tier == "admin"]
        assert flags
        assert [flag for flag in flags if f"`{flag}`" not in section] == []

    def test_a_deleted_a_stale_and_a_wrong_row_are_reported(self):
        doc = self.PAGE.read_text()
        for old, new, wanted in [
            ("| `queue` |", "| Queue |", ["queue: not in the table"]),
            ("| `wanted` |", "| `missing` |", ["missing: a row for a field nothing reads", "wanted: not in the table"]),
            ("tests every one | admin |", "tests every one | requester |", ["indexers: for requester"]),
        ]:
            assert doc.count(old) == 1, old
            assert self.problems(doc.replace(old, new)) == wanted


class TestTheWordpressPage:
    PAGE = ROOT / "docs" / "reference" / "wordpress.md"

    @staticmethod
    def problems(doc: str) -> list[str]:
        table = codes_in_first_column(section_of(doc, "Commands"))
        read = {path[1] for path, _ in argparse_commands(wordpress_skill.build_parser(), ("wordpress",))}
        return name_problems(table, read)

    def test_the_commands_are_the_parsers(self):
        assert self.problems(self.PAGE.read_text()) == []

    def test_a_deleted_and_a_stale_command_are_reported(self):
        doc = self.PAGE.read_text()
        assert self.problems(doc.replace("| `rest` |", "| `api` |")) == [
            "api: a row for a field nothing reads", "rest: not in the table",
        ]


class TestTheNextcloudPage:
    PAGE = ROOT / "docs" / "reference" / "nextcloud.md"

    @staticmethod
    def problems(doc: str) -> list[str]:
        return name_problems(
            codes_in_first_column(section_of(doc, "Checking the server")),
            set(nextcloud_capabilities.known_feature_names()),
        )

    def test_the_names_for_check_are_the_codes(self):
        assert nextcloud_capabilities.known_feature_names()
        assert self.problems(self.PAGE.read_text()) == []

    def test_a_deleted_and_a_stale_name_are_reported(self):
        doc = self.PAGE.read_text()
        assert self.problems(doc.replace("| `dav.chunking` |", "| `dav.parts` |")) == [
            "dav.chunking: not in the table", "dav.parts: a row for a field nothing reads",
        ]


class TestTheWalletPage:
    PAGE = ROOT / "docs" / "reference" / "wallet.md"

    @staticmethod
    def tables() -> dict[tuple[str, str], set[str]]:
        purchases = source_of(wallet_purchases)
        # `_result` answers `wallet_unavailable` for every other refusal of a request.
        reasons = {
            *wallet_purchases._PUBLIC_REASONS,
            *re.findall(r'WalletRefusal\("(\w+)"\)', purchases),
            *re.findall(r'PurchaseResult\("refused", old\["id"\], reason="(\w+)"\)', purchases),
        }
        return {
            ("States of a purchase", "| State |"): column_values("wallet_purchases", "state"),
            ("What is refused", "| Reason |"): reasons,
        }

    @classmethod
    def problems(cls, doc: str) -> list[str]:
        return table_problems(doc, cls.tables())

    def test_the_tables_are_what_the_code_has(self):
        assert all(len(names) > 5 for names in self.tables().values())
        assert self.problems(self.PAGE.read_text()) == []

    def test_the_payment_frames_and_limits_are_the_codes(self):
        doc = self.PAGE.read_text()
        security = Config().security
        assert f"`wallet_authorization_minutes` ({security.wallet_authorization_minutes})" in doc
        assert f"`wallet_fills_per_purchase` ({security.wallet_fills_per_purchase})" in doc
        assert f"`wallet_requests_per_task` times ({security.wallet_requests_per_task})" in doc
        assert {host.split(".")[-2] for host in PAYMENT_FRAME_HOSTS} == {"stripe", "braintreegateway", "adyen"}
        assert "a payment frame of Stripe, Braintree or Adyen" in doc

    def test_a_deleted_and_a_stale_name_are_reported(self):
        doc = self.PAGE.read_text()
        for old, new, wanted in [
            ("| `unreported` |", "| Unreported |", ["States of a purchase / unreported: not in the table"]),
            ("`card_paused`, ", "`card_blocked`, ", ["What is refused / card_blocked: a row for a field nothing reads",
                                                     "What is refused / card_paused: not in the table"]),
            ("| `over_ceiling` |", "| Too much |", ["What is refused / over_ceiling: not in the table"]),
        ]:
            assert doc.count(old) == 1, old
            assert self.problems(doc.replace(old, new)) == wanted


class TestTheMoneyPages:
    PAGES = ROOT / "docs" / "reference" / "modules"

    @staticmethod
    def tables() -> dict[str, dict[tuple[str, str], set[str]]]:
        rates = money_tax_data.load_tax_rates()
        operators = {op for ops in money_rules.OPS_BY_FIELD.values() for op in ops}
        assert operators
        return {
            "money-transactions.md": {
                ("The standard CSV", "| Column |"): set(money_standard_csv.COLUMNS),
                ("Rules", "| Condition |"): set(money_rules.OPS_BY_FIELD),
                ("Rules", "| Action |"): set(money_rules.ACTION_TYPES),
            },
            "money-invoicing.md": {
                ("Invoices", "| Status |"): set(re.search(
                    r"status IN \(([^)]*)\)", source_of(money_db),
                ).group(1).replace("'", "").split(",")),
                ("VAT treatment", "| Code |"): set(money_vat.RATE_CODES),
                ("What is refused", "| Code |"): {
                    *re.findall(r'InvoiceTaxError\(\s*"(\w+)"', source_of(money_vat)),
                },
            },
            "money-tax.md": {
                ("States", "| State |"): set(rates.bundled_state_codes()),
            },
        }

    @classmethod
    def problems(cls, page: str, doc: str) -> list[str]:
        return table_problems(doc, cls.tables()[page])

    @classmethod
    def doc(cls, page: str) -> str:
        return (cls.PAGES / page).read_text()

    @staticmethod
    def rows(doc: str, heading: str, marker: str) -> list[list[str]]:
        section = TestTheHeartbeatMdPage.section(doc, heading)
        lines = section[section.index(marker):].split("\n\n")[0].splitlines()[2:]
        return [[cell.strip() for cell in line.strip("|").split("|")] for line in lines]

    def test_the_tables_are_what_the_code_has(self):
        for page, tables in self.tables().items():
            assert all(len(names) > 2 for names in tables.values()), page
            assert self.problems(page, self.doc(page)) == []

    def test_a_deleted_and_a_stale_name_are_reported(self):
        for page, old, new, wanted in [
            ("money-transactions.md", "| `payee` | no |", "| `shop` | no |", [
                "The standard CSV / payee: not in the table",
                "The standard CSV / shop: a row for a field nothing reads"]),
            ("money-transactions.md", "| `split` | [", "| Split | [", ["Rules / split: not in the table"]),
            ("money-invoicing.md", "| `consumer_abroad` |", "| Abroad |", [
                "What is refused / consumer_abroad: not in the table"]),
            ("money-tax.md", "| `NC` |", "| `ND` |", [
                "States / NC: not in the table", "States / ND: a row for a field nothing reads"]),
        ]:
            doc = self.doc(page)
            assert doc.count(old) == 1, old
            assert self.problems(page, doc.replace(old, new)) == wanted

    def review_flags(self, doc: str) -> set[str]:
        return {row[1].strip("`") for row in self.rows(doc, "The review queue", "| Heading |")}

    def test_the_review_flags_and_the_required_columns_are_the_codes(self):
        doc = self.doc("money-transactions.md")
        assert self.review_flags(doc) == set(money_intake.REVIEW_FLAGS)
        assert self.review_flags(doc.replace("`diverged`", "`changed`")) != set(money_intake.REVIEW_FLAGS)
        required = {
            row[0].strip("`") for row in self.rows(doc, "The standard CSV", "| Column |") if row[1] == "yes"
        }
        assert required == set(money_standard_csv.REQUIRED)

    @classmethod
    def tax_facts(cls, doc: str) -> dict[str, object]:
        shares = {}
        for state, basis, current, prior in cls.rows(doc, "States", "| State |"):
            percents = [int(n) for n in re.findall(r"(\d+)%", prior)]
            shares[state.strip("`")] = (basis, int(current.strip("%")), percents[0], percents[-1])
        years = {
            row[0]: sorted(int(y) for y in re.findall(r"\d{4}", row[1]))
            for row in cls.rows(doc, "Tax years", "| Figures |")
        }
        untaxed = next(
            row[0] for row in cls.rows(doc, "States", "| Another state |") if "income tax" in row[0]
        )
        return {
            "statuses": {r[1].strip("`") for r in cls.rows(doc, "What it covers", "| Filing status |")},
            "shares": shares,
            "years": years,
            "untaxed": set(re.findall(r"`(\w\w)`", untaxed)),
        }

    def test_the_tax_page_has_the_rates_years_shares_and_states_of_the_data(self):
        rates = money_tax_data.load_tax_rates()
        states = rates.bundled_state_codes()
        years = {state: sorted(int(y) for y in rates.state_years(state)) for state in states}
        assert states and all(years.values())
        others = {tuple(found) for state, found in years.items() if state != "CA"}
        assert len(others) == 1
        basis = {
            "federal_agi": "Federal adjusted gross income",
            "federal_taxable_income": "Federal taxable income",
            "gross_compensation": "Gross pay and self-employment income",
        }
        shares = {}
        for state in states:
            rule = rates.state_safe_harbor(state, years[state][-1])
            prior = rule.prior_year
            shares[state] = (basis[rates.state_meta(state).starts_from], *(
                round(100 * share)
                for share in (rule.current_year_share, prior.share, prior.higher_share or prior.share)
            ))
        untaxed = {code for code in _US_STATES if not rates.taxes_income(code)}
        assert untaxed
        wanted = {
            "statuses": set(money_config_store.FILING_STATUSES),
            "shares": shares,
            "years": {
                "Federal": sorted(int(y) for y in rates.federal_years()),
                "California": years["CA"],
                "Every other state below": list(others.pop()),
            },
            "untaxed": untaxed,
        }
        doc = self.doc("money-tax.md")
        assert self.tax_facts(doc) == wanted
        for old, new in [("| 70% | 100% |", "| 90% | 100% |"), ("| California | 2025 |", "| California | 2026 |"),
                         ("| `hoh` |", "| `head` |"), ("`WA`", "`OR`")]:
            assert doc.count(old) == 1, old
            assert self.tax_facts(doc.replace(old, new)) != wanted

    def test_the_exemption_limit_is_the_codes(self):
        limits = money_vat.vat_limits()
        assert limits
        (limit,) = {entry["limit"] for entry in limits.values()}
        years = " and for ".join(str(year) for year in sorted(limits))
        assert f"{limit:,.0f} zł for {years}." in self.doc("money-invoicing.md")
        assert f"From {money_vat.LIMIT_WARN_SHARE:.0%}" in self.doc("money-invoicing.md")



class TestTheHealthPage:
    PAGE = ROOT / "docs" / "reference" / "modules" / "health.md"

    @staticmethod
    def tables() -> dict[tuple[str, str], set[str]]:
        return {
            ("Measurements", "| Name |"): set(STAT_METRICS),
            ("Vaccination coverage", "| Status |"): {
                value for name, value in vars(health_immunizations).items() if name.startswith("STATUS_")
            },
        }

    @classmethod
    def facts(cls, doc: str) -> dict[str, object]:
        def names(heading: str, sentence: str) -> tuple[str, ...]:
            (line,) = re.findall(sentence, TestTheHeartbeatMdPage.section(doc, heading))
            return tuple(re.findall(r"`(\w+)`", line))

        return {
            "units": {
                row[0].strip("`"): row[1]
                for row in TestTheMoneyPages.rows(doc, "Measurements", "| Name |")
            },
            "specimens": names("Lab reports", r"a specimen: ([^.]*)\."),
            "records": names("Documents", r"of these kinds: ([^.]*)\."),
        }

    def test_the_tables_are_what_the_code_has(self):
        tables = self.tables()
        assert all(len(names) > 4 for names in tables.values())
        assert table_problems(self.PAGE.read_text(), tables) == []

    def test_a_deleted_and_a_stale_name_are_reported(self):
        doc = self.PAGE.read_text()
        for old, new, wanted in [
            ("| `steps` |", "| `floors` |", [
                "Measurements / floors: a row for a field nothing reads",
                "Measurements / steps: not in the table"]),
            ("| `expired` |", "| Expired |", ["Vaccination coverage / expired: not in the table"]),
        ]:
            assert doc.count(old) == 1, old
            assert table_problems(doc.replace(old, new), self.tables()) == wanted

    def test_the_units_specimens_and_record_kinds_are_the_codes(self):
        doc = self.PAGE.read_text()
        wanted = {
            "units": STAT_METRICS,
            "specimens": health_db.SPECIMENS,
            "records": health_db.DOCUMENT_ENTITY_TYPES,
        }
        assert all(wanted.values())
        assert self.facts(doc) == wanted
        for old, new in [("| `weight` | kg |", "| `weight` | lb |"), ("`saliva` or `other`", "`saliva`"),
                         ("`immunization`, `medication`.", "`immunization`.")]:
            assert doc.count(old) == 1, old
            assert self.facts(doc.replace(old, new)) != wanted


def states(text: str, value: str) -> bool:
    """Whether the text has the value, and not as the end of a longer number."""
    return re.search(rf"(?<![\d.]){re.escape(value)}", text) is not None


class TestTheFeedsPage:
    PAGE = ROOT / "docs" / "reference" / "modules" / "feeds.md"

    @staticmethod
    def wanted() -> dict[str, object]:
        minute, hour, *_ = next(
            job.cron for job in feeds_jobs.DEFAULT_JOBS if job.name.endswith("prune")
        ).split()
        mib = feeds_poller.FETCH_MAX_BYTES // 1024 ** 2
        words = {5: "five"}
        return {
            "defaults": {
                "default_poll_interval_minutes": feeds_models.DEFAULT_POLL_INTERVAL_MINUTES,
                "image_dedupe_window_days": feeds_image_dedupe.DEFAULT_WINDOW_DAYS,
                "entry_retention_days": feeds_models.DEFAULT_ENTRY_RETENTION_DAYS,
                "max_entries_per_feed": feeds_models.DEFAULT_MAX_ENTRIES_PER_FEED,
            },
            "limits": {
                "Feeds in one run": f"{feeds_models.DEFAULT_SCHEDULED_POLL_LIMIT}.",
                "Between two requests to one host": f"{feeds_models.DEFAULT_HOST_GAP_SECONDS:g} seconds",
                "One feed": f"{mib} MiB uncompressed, {feeds_poller.FETCH_DEADLINE_SECONDS:g} seconds, "
                            f"{words[feeds_poller.MAX_REDIRECTS]} redirects",
                "One run": f"after {feeds_models.DEFAULT_MAX_RUN_SECONDS / 60:g} minutes, or after waiting "
                           f"{feeds_models.DEFAULT_MAX_PACING_SECONDS:g} seconds",
            },
            "sentences": [
                f"Once a day, at {int(hour):02}:{int(minute):02}:",
                f"the last {feeds_models.MIN_ENTRIES_PER_FEED} of a feed",
                f"nothing is deleted for {feeds_models.UPGRADE_GRACE_DAYS} days",
                f"The last {feeds_gmail.FIRST_FILL_DAYS} days, {feeds_gmail.FIRST_FILL_MESSAGES} mails",
                f"{feeds_models.DEFAULT_SOURCE_POLL_INTERVAL_MINUTES} minutes by default, from "
                f"{feeds_models.MIN_SOURCE_POLL_INTERVAL_MINUTES} minutes to "
                f"{feeds_models.MAX_SOURCE_POLL_INTERVAL_MINUTES // (24 * 60)} days",
                f"{feeds_gmail.MAX_MESSAGES_PER_RUN} mails of a label",
                f"since its last full read, {feeds_gmail.RELIST_MESSAGES} at most",
            ],
        }

    @staticmethod
    def problems(doc: str, wanted: dict) -> list[str]:
        rows = TestTheMoneyPages.rows
        defaults = {r[1].strip("`"): r[2].strip("`") for r in rows(doc, "Settings", "| Setting |")}
        limits = {r[0]: r[1] for r in rows(doc, "How often it asks", "| Limit |")}
        return [
            *(f"{n}: {v}" for n, v in wanted["defaults"].items() if defaults.get(n) != str(v)),
            *(f"{n}: a row for a field nothing reads" for n in defaults if n not in wanted["defaults"]),
            *(f"{n}: {v}" for n, v in wanted["limits"].items() if not states(limits.get(n, ""), v)),
            *(s for s in wanted["sentences"] if not states(doc, s)),
        ]

    def test_the_defaults_and_limits_are_the_codes(self):
        wanted, doc = self.wanted(), self.PAGE.read_text()
        assert all(wanted.values())
        assert self.problems(doc, wanted) == []

    def test_a_wrong_value_is_reported(self):
        wanted, doc = self.wanted(), self.PAGE.read_text()
        for old, new, problem in [
            ("| `90` |", "| `30` |", "entry_retention_days: 90"),
            ("| 16 MiB uncompressed,", "| 8 MiB uncompressed,", "One feed: 16 MiB uncompressed, 90 seconds, five redirects"),
            ("at 03:17:", "at 04:17:", "Once a day, at 03:17:"),
            ("| 16 MiB uncompressed,", "| 116 MiB uncompressed,", "One feed: 16 MiB uncompressed, 90 seconds, five redirects"),
        ]:
            assert doc.count(old) == 1, old
            assert self.problems(doc.replace(old, new), wanted) == [problem]


def table_names(text: str, header: str) -> list[str]:
    """The code spans in the first column of the table under ``header``."""
    names: list[str] = []
    lines = iter(text.splitlines())
    if not any(line.startswith(header) for line in lines):
        return []
    next(lines, None)  # the rule below the header
    for line in lines:
        if not line.startswith("|"):
            break
        names += re.findall(r"`([\w-]+)`", line.split("|")[1])
    return names


class TestTheTasksPage:
    PAGE = ROOT / "docs" / "reference" / "tasks.md"
    INTERNALS = ROOT / "docs" / "development" / "internals" / "tasks.md"
    #: The calls that put a row in `tasks`, or hand one to a call that does.
    CREATORS = frozenset({"create_task", "record_inbound", "IncomingMessage"})
    #: Where those calls take a source type from a variable, `(file, expression)`,
    #: each a value that is in the set already.
    PASSED_ON = frozenset({
        ("cli.py", "source_type"),  # `--source-type`, else `talk` or `cli`
        ("commands.py", "original.source_type"),  # a repeated task keeps its own
        ("rooms/private_replies.py", "dest.surface"),  # a room surface
        ("transport/ingest.py", "source_type"),  # the caller's
        ("transport/ingest.py", "surface"),  # a room surface
        ("transport/ingest.py", "msg.source_type"),  # the `IncomingMessage`'s
    })

    @classmethod
    def source_types(cls) -> set[str]:
        """Literal source types at those calls, plus the room surfaces: a phone
        turn's type is its surface's name, which reaches the call as a variable."""
        found = {
            name for name, spec in room_surfaces.SURFACES.items()
            if spec.room_role is not None
        }
        assert found, "no room surface"
        literals, passed_on = 0, set()
        for path in sorted((ROOT / "src" / "istota").rglob("*.py")):
            tree = ast.parse(path.read_text())
            constants = {
                target.id: node.value.value
                for node in tree.body
                if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant)
                for target in node.targets if isinstance(target, ast.Name)
            }
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                name = getattr(node.func, "attr", None) or getattr(node.func, "id", None)
                if name not in cls.CREATORS:
                    continue
                for keyword in node.keywords:
                    if keyword.arg != "source_type":
                        continue
                    value = (
                        keyword.value.value if isinstance(keyword.value, ast.Constant)
                        else constants.get(getattr(keyword.value, "id", ""))
                    )
                    if value is not None:
                        found.add(value)
                        literals += 1
                    else:
                        where = path.relative_to(ROOT / "src" / "istota").as_posix()
                        passed_on.add((where, ast.unparse(keyword.value)))
        assert literals > 10, "the scan no longer sees the calls that create tasks"
        assert passed_on == cls.PASSED_ON, "a source type the scan cannot read: say where it comes from"
        return found

    @staticmethod
    def statuses() -> set[str]:
        """From the skill's list, which has to agree with the schema's comment."""
        comment = re.search(
            r"^\s*status TEXT DEFAULT 'pending',?\s*--\s*(.+)$",
            (ROOT / "schema.sql").read_text(), re.M,
        )
        assert comment, "schema.sql no longer lists the statuses beside tasks.status"
        listed = set(re.findall(r"[a-z_]+", comment.group(1)))
        assert listed == set(tasks_skill.TASK_STATUSES)
        return listed

    @staticmethod
    def problems(doc: str, header: str, wanted: set[str]) -> list[str]:
        named = table_names(doc, header)
        return sorted([
            *(f"missing: {name}" for name in wanted - set(named)),
            *(f"not in the code: {name}" for name in set(named) - wanted),
            *(f"twice: {name}" for name in set(named) if named.count(name) > 1),
        ])

    def test_the_statuses_are_the_codes(self):
        doc, wanted = self.PAGE.read_text(), self.statuses()
        assert self.problems(doc, "| Status |", wanted) == []
        assert self.problems("", "| Status |", wanted) == [f"missing: {s}" for s in sorted(wanted)]
        assert self.problems(
            doc.replace("| `locked` |", "| `claimed` |"), "| Status |", wanted,
        ) == ["missing: locked", "not in the code: claimed"]

    def test_the_source_types_are_the_ones_the_code_creates(self):
        doc, wanted = self.PAGE.read_text(), self.source_types()
        assert self.problems(doc, "| Source type |", wanted) == []
        assert self.problems(
            doc.replace("| `signup` |", "| `mailbox` |"), "| Source type |", wanted,
        ) == ["missing: signup", "not in the code: mailbox"]

    def test_a_source_type_the_scan_cannot_read_fails(self, monkeypatch):
        monkeypatch.setattr(type(self), "PASSED_ON", self.PASSED_ON - {("cli.py", "source_type")})
        with pytest.raises(AssertionError, match="cannot read"):
            self.source_types()

    def test_the_contributor_page_names_the_same_source_types(self):
        doc = self.INTERNALS.read_text()
        section = doc.split("\n## Creating a task\n")[1].split("\n## ")[0]
        rows = [line for line in section.splitlines() if line.startswith("|")][2:]
        assert rows
        named = {n for row in rows for n in re.findall(r"`(\w+)`", row.split("|")[3])}
        assert named == self.source_types()

    def test_the_numbers_are_the_defaults(self):
        doc, s = self.PAGE.read_text(), Config().scheduler
        wanted = [
            f"within {s.stale_pending_fail_hours} hours after it could start",
            f"stopped after {s.task_timeout_minutes} minutes",
            f"{s.confirmation_timeout_minutes // 60} hours without an answer",
            f"are deleted after {s.task_retention_days} days",
        ]
        assert [w for w in wanted if not states(doc, w)] == []
        assert s.max_retry_age_minutes == 60 and "asked for over an hour ago" in doc


class TestTheDatabasePage:
    PAGE = ROOT / "docs" / "development" / "internals" / "database.md"
    #: Module -> the heading of its section on the page.
    MODULES = {
        "feeds": "### Feeds", "location": "### Location", "health": "### Health",
        "briefings": "### Briefings", "money": "### Money",
    }
    #: Made on demand by `memory/search.py` where sqlite-vec loads.
    ON_DEMAND = {"memory_chunks_vec"}
    TABLE = re.compile(r"CREATE (?:VIRTUAL )?TABLE IF NOT EXISTS (\w+)\s*(?:\(|USING)")

    @classmethod
    def tables(cls, *paths: Path) -> set[str]:
        found = {name for path in paths for name in cls.TABLE.findall(path.read_text())}
        assert found, f"no tables in {[p.name for p in paths]}"
        return found

    @staticmethod
    def named(section: str) -> set[str]:
        return {
            name for line in section.splitlines() if line.startswith("| `")
            for name in re.findall(r"`(\w+)`", line.split("|")[1])
        }

    def section(self, doc: str, start: str, end: str) -> str:
        assert doc.count(f"\n{start}") == 1, start
        return doc.split(f"\n{start}")[1].split(f"\n{end}")[0]

    def test_the_framework_tables_are_the_schemas(self):
        doc = self.PAGE.read_text()
        framework = self.section(doc, "## Tables", "## ")
        wanted = self.tables(ROOT / "schema.sql") | self.ON_DEMAND
        assert self.named(framework) == wanted
        assert wanted - self.named(framework.replace("| `signup_tags` |", "| x |")) == {"signup_tags"}

    @pytest.mark.parametrize("module", sorted(MODULES))
    def test_a_modules_tables_are_its_schemas(self, module):
        doc = self.PAGE.read_text()
        named = self.named(self.section(doc, self.MODULES[module], "##"))
        paths = sorted((ROOT / "src" / "istota" / module).glob("*.py"))
        assert named == self.tables(*paths)


class TestTheSchedulerPage:
    PAGE = ROOT / "docs" / "development" / "internals" / "scheduler.md"

    @staticmethod
    def rows(doc: str) -> list[tuple[str, str, str]]:
        """`(gate, interval, thread)` for each name in the gate table, in order."""
        section = doc.split("\n## Main loop\n")[1].split("\n### ")[0]
        found = []
        for line in section.splitlines():
            if not line.startswith("| `"):
                continue
            names, interval, thread = (cell.strip() for cell in line.strip("|").split("|"))
            # A parenthesis after the names says what the gate does.
            for name in re.findall(r"`([\w-]+)`", re.sub(r"\(.*?\)", "", names)):
                found.append((name, interval, thread))
        return found

    @staticmethod
    def problems(rows: list[tuple[str, str, str]]) -> list[str]:
        gates = scheduler.build_interval_gates(Config())
        assert len(gates) > 30
        wanted = {gate.name: gate for gate in gates}
        out = [f"missing: {name}" for name in wanted if name not in {r[0] for r in rows}]
        for name, interval, thread in rows:
            gate = wanted.get(name)
            if gate is None:
                out.append(f"no such gate: {name}")
                continue
            if thread.startswith("background") != gate.background:
                out.append(f"{name}: wrong thread")
            if gate.field and gate.field not in interval:
                out.append(f"{name}: {gate.field}")
            if gate.field is None:
                value = f"{gate.fixed_interval:g}s" if gate.fixed_interval else "every tick"
                if not states(interval, value):
                    out.append(f"{name}: {value}")
        return out

    def test_the_gates_are_the_codes(self):
        doc = self.PAGE.read_text()
        assert self.problems(self.rows(doc)) == []
        assert self.problems(self.rows(doc.replace("| 900s; `[location]", "| 90s; `[location]"))) == [
            "travel-timezone: 900s"]
        assert self.problems(self.rows(doc.replace("`tree-watch`", "`tree-look`"))) == [
            "missing: tree-watch", "no such gate: tree-look"]


class TestTheModuleMap:
    def test_every_package_is_on_the_map(self):
        overview = (ROOT / "docs" / "development" / "internals" / "overview.md").read_text()
        packages = {p.parent.name for p in (ROOT / "src" / "istota").glob("*/__init__.py")}
        assert len(packages) > 30
        assert {p for p in packages if f"`{p}/" not in overview} == set()


class TestTheLocationPage:
    PAGE = ROOT / "docs" / "reference" / "modules" / "location.md"

    @staticmethod
    def sentences() -> list[str]:
        options = location_garmin_import.ImportOptions()
        job = location_jobs.GARMIN_TRACK_IMPORT_JOB
        minute, hour, *_ = job.cron.split()
        config = Config()
        assert options.days_back and int(job.skill_args[-1])
        return [
            f"| Number | {location_ingest_tokens.MAX_TOKENS_PER_USER} for each account |",
            f"Nightly at {int(hour):02}:{int(minute):02}, the last {job.skill_args[-1]} days.",
            f"within {options.guard_band:g} seconds and {options.guard_radius:g} metres",
            f"`accuracy_threshold_m`, {config.location.accuracy_threshold_m:g} metres by default",
            f"{config.scheduler.location_ping_retention_days} days after they arrived",
        ]

    @classmethod
    def problems(cls, doc: str) -> list[str]:
        return [sentence for sentence in cls.sentences() if not states(doc, sentence)]

    def test_the_limits_are_the_codes(self):
        doc = self.PAGE.read_text()
        assert self.problems(doc) == []
        assert self.problems("") == self.sentences()
        kept = self.sentences()[-1]
        assert self.problems(doc.replace(kept, f"1{kept}")) == [kept]
        for sentence in self.sentences():
            assert self.problems(doc.replace(sentence, "")) == [sentence]


_US_STATES = (
    "AL AK AZ AR CA CO CT DE FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ NM NY "
    "NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY DC"
).split()


ENVIRONMENT_PAGE = ROOT / "docs" / "reference" / "environment-variables.md"

#: Expansions in the machine's scripts that no line of `host.env` sets: a test's
#: seam, and the unit's own paths.
NOT_HOST_ENV_KEYS = frozenset({
    "ISTOTA_STACK_BIN", "ISTOTA_STACK_DIR", "ISTOTA_MOUNT_DIR", "ISTOTA_EGRESS_GATED_MARK",
})


def subsection_of(doc: str, heading: str) -> str:
    """The text of one `###` section."""
    m = re.search(rf"^### {re.escape(heading)}\n(.*?)(?=^##|\Z)", doc, re.M | re.S)
    return m.group(1) if m else ""


def host_env_keys() -> set[str]:
    """Every key of `host.env` that something on the machine or in setup reads."""
    from istota import setup_wizard

    host = ROOT / "host"
    keys: set[str] = set()
    for script in ("istota-stack", "provision.sh"):
        text = (host / script).read_text()
        found = set(re.findall(r'(?:env_get "\$HOST_ENV"|\bhost_env) ([A-Z][A-Z_]+)', text))
        assert found, f"no host.env read found in host/{script}"
        keys |= found
    for unit in sorted(host.glob("*.service")):
        text = unit.read_text()
        if "/host.env" not in text:
            continue
        for program in re.findall(r"^ExecStart=\S*/(istota-[\w.-]+)", text, re.M):
            script = next((p for p in (host / program, host / f"{program}.sh") if p.is_file()), None)
            if script is None or program == "istota-stack":
                continue
            keys |= set(re.findall(r"\$\{([A-Z][A-Z_]+):[-?]", script.read_text()))
    ingress = (ROOT / "docker" / "nginx" / "istota-ingress.sh").read_text()
    keys |= set(re.findall(r"\$\{(INGRESS|DOMAIN|TLS_CERT_SOURCE|UPSTREAM_PROXY)\b", ingress))
    written = re.search(
        r"return \{(.*?)\n    \}", source_of(setup_wizard.host_env_values), re.S,
    )
    keys |= set(re.findall(r'"([A-Z][A-Z_]+)":', written.group(1)))
    assert len(keys) > 25, sorted(keys)
    return keys - NOT_HOST_ENV_KEYS


def whisper_keys() -> set[str]:
    from istota.skills.whisper import models

    keys = set(re.findall(r'environ\.get\("([A-Z_]+)"', Path(models.__file__).read_text()))
    assert keys
    return keys


def compose_files() -> list[Path]:
    files = sorted((ROOT / "docker").glob("docker-compose*.yml"))
    assert len(files) > 1
    return files


def compose_variables() -> set[str]:
    """What the compose files take from outside: `${NAME`, not compose's `$$` escape, and
    a build argument with no value, `- NAME`."""
    names: set[str] = set()
    bare: set[str] = set()
    for path in compose_files():
        code = "\n".join(re.sub(r"(^|\s)#.*", "", ln) for ln in path.read_text().splitlines())
        names |= set(re.findall(r"(?<!\$)\$\{([A-Z][A-Z0-9_]+)", code))
        bare |= set(re.findall(r"^\s*- ([A-Z][A-Z0-9_]+)\s*$", code, re.M))
    bare -= {"SETUID", "SETGID", "SETPCAP", "ALL"}  # capabilities
    assert len(names) > 40 and bare, (sorted(names), sorted(bare))
    return names | bare


def exported_secret_names() -> set[str]:
    """The variable of each compose secret file that `istota-secrets` exports."""
    compose = (ROOT / "docker" / "docker-compose.yml").read_text()
    files = set(re.findall(r"file: \$\{ISTOTA_SECRETS_DIR[^}]*\}/(\w+)", compose))
    script = (ROOT / "docker" / "istota" / "istota-secrets").read_text()
    kept = re.findall(r"^\s*(istota_\w+(?:\|istota_\w+)*)\) continue", script, re.M)
    assert len(files) > 25 and kept
    return {name.upper() for name in files - set("|".join(kept).split("|"))}


def services_with_host_env() -> set[str]:
    import yaml

    class Loader(yaml.SafeLoader):
        """Compose's own tags, `!reset` and `!override`, read as their value."""

    Loader.add_multi_constructor("!", lambda loader, suffix, node: None)
    found: set[str] = set()
    for path in compose_files():
        services = yaml.load(path.read_text(), Loader).get("services") or {}
        found |= {name for name, service in services.items() if "ISTOTA_HOST_ENV" in str(service.get("env_file"))}
    return found


def bundled_env_specs() -> list[tuple[str, object]]:
    from istota.skills import _loader

    index = _loader.load_skill_index(Path("/nonexistent"), bundled_dir=_loader._BUNDLED_SKILLS_DIR)
    specs = [(name, spec) for name, meta in index.items() for spec in meta.env_specs]
    assert len(specs) > 40
    return specs


def skills_by_variable(specs) -> dict[str, set[str]]:
    skills: dict[str, set[str]] = {}
    for name, spec in specs:
        skills.setdefault(spec.var, set()).add(name)
    return skills


def documented_skills(section: str) -> dict[str, set[str]]:
    """Variable to skills, for the rows whose first two cells are both in backticks."""
    found: dict[str, set[str]] = {}
    for names, skills in re.findall(r"^\| (`[^|]*`) \| (`[^|]*`) \|", section, re.M):
        for name in re.findall(r"`([^`]+)`", names):
            found.setdefault(name, set()).update(re.findall(r"`([^`]+)`", skills))
    return found


#: What `named_in` cannot read off a function because a call or a loop fills it
#: in, and what stands for it: the names themselves, or None where the skills'
#: manifests are the source and have a test of their own.
FILLED_IN = {
    "env.update(user_timezone_env(config, task, conn=conn))": "USER_TZ_VAR",
    "env.update(pipefail_env())": "SHELLOPTS_VAR",
    "env[k]": None,
    "env[key]": None,  # `passthrough_env_vars`, the operator's own names
    "env[identity_key]": ("USER", "LOGNAME"),
    "proxy_base_env.update(skill_cli_tls_env(proxy_base_env, credential_env))": "SKILL_CLI_TLS_VARS",
    "proxy_base_env.update(servarr_daemon_keyed_env(os.environ))": "SERVARR_DAEMON_KEYED_VAR",
    "proxy_base_env.update(mount_env())": ("ISTOTA_WORKSPACE_FSTYPE", "ISTOTA_WORKSPACE_MARKER_REQUIRED"),
    "proxy_base_env.update(checkpoint.sender_env())": (
        "ISTOTA_OUTBOUND_SOCKET", "ISTOTA_OUTBOUND_HOLD_SECONDS", "ISTOTA_OUTBOUND_STRICT"),
}


def named_in(function) -> tuple[dict[str, set[str]], set[str]]:
    """The variables a function writes to `env` and `proxy_base_env`, and the
    writes whose names it cannot read. A name in a constant is looked up in the
    function's module and in what the function imports."""
    import importlib

    module = sys.modules[function.__module__]
    tree = ast.parse(source_of(function))
    constants = dict(vars(module))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            source = importlib.import_module("." * node.level + (node.module or ""), module.__package__)
            constants.update({
                a.asname or a.name: getattr(source, a.name) for a in node.names if hasattr(source, a.name)
            })
    named: dict[str, set[str]] = {"env": set(), "proxy_base_env": set()}
    unread: set[str] = set()

    def add(target: str, key: ast.expr | None, written: str) -> None:
        value = key.value if isinstance(key, ast.Constant) else constants.get(getattr(key, "id", ""))
        if isinstance(value, str):
            named[target].add(value)
        else:
            unread.add(written)

    for node in ast.walk(tree):
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            for target in node.targets if isinstance(node, ast.Assign) else [node.target]:
                if isinstance(target, ast.Subscript) and getattr(target.value, "id", "") in named:
                    add(target.value.id, target.slice, ast.unparse(target))
                elif getattr(target, "id", "") in named and isinstance(node.value, ast.Dict):
                    for key in node.value.keys:
                        add(target.id, key, ast.unparse(node.value))
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            target = getattr(node.func.value, "id", "")
            if target not in named or node.func.attr not in {"update", "setdefault"}:
                continue
            if node.func.attr == "setdefault":
                add(target, node.args[0], ast.unparse(node))
            elif node.args and isinstance(node.args[0], ast.Dict):
                for key in node.args[0].keys:
                    add(target, key, ast.unparse(node))
            else:
                unread.add(ast.unparse(node))
    return named, unread


def runtime_variables() -> tuple[set[str], set[str]]:
    """What the daemon itself sets for a task: `(the model's, the skill programs' alone)`."""
    from istota import config, executor
    from istota.sandbox import confined_command, shell_exec, skill_proxy, task_env, tool_server

    model: set[str] = set()
    programs: set[str] = set()
    unread: set[str] = set()
    for function in (executor.build_clean_env, task_env.build_task_runtime):
        named, missed = named_in(function)
        assert len(named["env"]) > 4, function.__name__
        model |= named["env"]
        programs |= named["proxy_base_env"]
        unread |= missed
    assert unread == set(FILLED_IN), "a write whose variables the scan cannot read"
    for written, name in FILLED_IN.items():
        if name is None:
            continue
        if isinstance(name, str):
            name = next(getattr(m, name) for m in (task_env, executor, config, shell_exec) if hasattr(m, name))
        # The programs' trust-store names are in prose under their table.
        if written.startswith("env"):
            model |= {name} if isinstance(name, str) else set(name)
        elif isinstance(name, str):
            programs.add(name)
        elif isinstance(FILLED_IN[written], tuple):
            programs |= set(name)
    # Set around the environment: by the bridge in the sandbox, a
    # confined command and the proxy's channel to a program.
    model |= set(tool_server._PROXY_ENV_VARS)
    for module, name, kind in (
        (confined_command, "PRECOMMIT_SCANS_REQUIRED", model), (skill_proxy, "ISTOTA_CRED_FD", programs),
    ):
        assert f'env["{name}"] = ' in Path(module.__file__).read_text()
        kind.add(name)
    withheld = set(executor._EXECUTOR_PROXY_ONLY_VARS)
    return model - withheld, programs | withheld


class TestTheEnvironmentVariablePage:
    """Who sets each variable and where it is seen, against what sets it."""

    HOST = "host.env and .env"
    MODEL = "What the model's commands have"
    PROGRAMS = "What only skill programs have"
    CREDENTIALS = "Credentials of a task"

    @classmethod
    def host_env_table(cls, doc: str) -> list[str]:
        return codes_in_first_column(section_of(doc, cls.HOST).split("\n### ")[0])

    def test_every_key_of_host_env_has_a_row(self):
        documented = self.host_env_table(ENVIRONMENT_PAGE.read_text())
        assert not name_problems(documented, host_env_keys() | whisper_keys())

    def test_a_deleted_and_a_stale_host_env_row_are_reported(self):
        doc = ENVIRONMENT_PAGE.read_text()
        read = host_env_keys() | whisper_keys()
        gone = without_rows(doc, "| `ZRAM_ENABLED`")
        assert name_problems(self.host_env_table(gone), read) == ["ZRAM_ENABLED: not in the table"]
        stale = doc.replace("| `ZRAM_ENABLED` |", "| `NO_SUCH_KEY` |\n| `ZRAM_ENABLED` |")
        assert name_problems(self.host_env_table(stale), read) == ["NO_SUCH_KEY: a row for a field nothing reads"]

    @staticmethod
    def undocumented_compose_variables(doc: str) -> list[str]:
        stack = (ROOT / "docs" / "reference" / "stack.md").read_text()
        rows = set(codes_in_first_column(doc)) | set(codes_in_first_column(stack))
        return sorted(compose_variables() - rows)

    def test_every_variable_the_compose_files_take_has_a_row(self):
        doc = ENVIRONMENT_PAGE.read_text()
        assert not self.undocumented_compose_variables(doc)
        assert self.undocumented_compose_variables(without_rows(doc, "`NGINX_PUBLISH`")) == [
            "NGINX_PUBLISH", "NGINX_PUBLISH_TLS",
        ]
        assert self.undocumented_compose_variables(without_rows(doc, "`INSTALL_CLAUDE_CODE`")) == [
            "INSTALL_CLAUDE_CODE",
        ]

    @staticmethod
    def undocumented_secrets(doc: str) -> list[str]:
        rows = codes_in_first_column(doc)
        patterns = [re.escape(row).replace("<ID>", r"\w+") for row in rows]
        return sorted(n for n in exported_secret_names() if not any(re.fullmatch(p, n) for p in patterns))

    def test_every_secret_file_has_a_row_under_its_variable(self):
        doc = ENVIRONMENT_PAGE.read_text()
        assert self.undocumented_secrets(doc) == []
        assert self.undocumented_secrets(without_rows(doc, "`ANTHROPIC_API_KEY`")) == ["ANTHROPIC_API_KEY"]

    def test_the_claude_token_names_the_services_that_mount_it(self):
        import yaml

        services = yaml.safe_load((ROOT / "docker" / "docker-compose.yml").read_text())["services"]
        holders = {n for n, s in services.items() if "claude_code_oauth_token" in (s.get("secrets") or [])}
        row = next(
            ln for ln in ENVIRONMENT_PAGE.read_text().splitlines()
            if ln.startswith("| `CLAUDE_CODE_OAUTH_TOKEN` |")
        )
        assert holders and set(re.findall(r"`([^`]+)`", row.split("|")[2])) == holders

    def test_the_page_names_the_containers_that_get_host_env(self):
        assert services_with_host_env() == {"daemon", "nginx"}
        intro = section_of(ENVIRONMENT_PAGE.read_text(), self.HOST).split("\n| ")[0]
        assert "in the environment of the `daemon` and `nginx` containers" in intro
        assert "The `web` container has none of it" in intro

    def test_each_credential_of_a_task_names_the_skills_that_get_it(self):
        doc = ENVIRONMENT_PAGE.read_text()
        documented = documented_skills(subsection_of(doc, self.CREDENTIALS))
        # The rows the daemon adds, which no manifest declares.
        from istota.executor import SKILL_DAEMON_CREDENTIAL_VARS

        added = {
            var: {s for s, names in SKILL_DAEMON_CREDENTIAL_VARS.items() if var in names}
            for names in SKILL_DAEMON_CREDENTIAL_VARS.values() for var in names
        }
        assert added
        servarr = documented.pop("ISTOTA_SERVARR_<APP>_API_KEY")
        assert all(skills == servarr for var, skills in added.items() if "_SERVARR_" in var)
        expected = skills_by_variable((n, s) for n, s in bundled_env_specs() if s.sensitive)
        expected |= {var: skills for var, skills in added.items() if "_SERVARR_" not in var}
        assert documented == expected

    def test_each_plain_variable_of_a_skill_is_where_it_is_seen(self):
        doc = ENVIRONMENT_PAGE.read_text()
        plain = skills_by_variable(
            (n, s) for n, s in bundled_env_specs() if not s.sensitive and not s.proxy_only
        )
        assert documented_skills(subsection_of(doc, self.MODEL)) == plain
        withheld = {s.var for _n, s in bundled_env_specs() if s.proxy_only}
        assert withheld and withheld <= set(codes_in_first_column(subsection_of(doc, self.PROGRAMS)))

    @classmethod
    def runtime_problems(cls, doc: str) -> dict[str, list[str]]:
        """The two tables against what sets them, in both directions."""
        model, programs = runtime_variables()
        plain = {s.var for _n, s in bundled_env_specs() if not s.sensitive and not s.proxy_only}
        withheld = {s.var for _n, s in bundled_env_specs() if s.proxy_only}
        found = {
            cls.MODEL: name_problems(codes_in_first_column(subsection_of(doc, cls.MODEL)), model | plain),
            cls.PROGRAMS: name_problems(
                codes_in_first_column(subsection_of(doc, cls.PROGRAMS)), programs | withheld),
        }
        return {heading: problems for heading, problems in found.items() if problems}

    def test_what_the_daemon_sets_is_in_the_table_of_who_sees_it(self):
        doc = ENVIRONMENT_PAGE.read_text()
        assert self.runtime_problems(doc) == {}
        assert self.runtime_problems(without_rows(doc, "| `ISTOTA_TURN_AUTHOR`")) == {
            self.PROGRAMS: ["ISTOTA_TURN_AUTHOR: not in the table"]}
        for row, heading in (("ISTOTA_BOT_DIR_NAME", self.MODEL), ("ISTOTA_EGRESS_LOG", self.PROGRAMS)):
            stale = doc.replace(f"| `{row}` |", f"| `NO_SUCH_VAR` | x |\n| `{row}` |")
            assert self.runtime_problems(stale) == {heading: ["NO_SUCH_VAR: a row for a field nothing reads"]}

    def test_a_write_the_scan_cannot_read_fails(self, monkeypatch):
        gone = {k: v for k, v in FILLED_IN.items() if "servarr" not in k}
        monkeypatch.setitem(globals(), "FILLED_IN", gone)
        with pytest.raises(AssertionError, match="cannot read"):
            runtime_variables()

    def test_the_trust_store_names_of_the_programs_are_named(self):
        from istota.executor import SKILL_CLI_TLS_VARS

        prose = subsection_of(ENVIRONMENT_PAGE.read_text(), self.PROGRAMS).split("\nWith `SSL_CERT_FILE`")[1]
        named = {"SSL_CERT_FILE", *re.findall(r"`([A-Z_]+)`", prose)}
        assert named == set(SKILL_CLI_TLS_VARS)


class TestTheBundledSkillGuide:
    """The guide's `env:` samples, loaded the way a skill is."""

    PAGE = ROOT / "docs" / "development" / "add-a-bundled-skill.md"

    @staticmethod
    def variables(sample: str, directory: Path) -> list[str]:
        from istota.skills import _loader

        body = sample if sample.startswith("---") else f"---\ndescription: x\n{sample}---\n"
        directory.mkdir()
        (directory / "skill.md").write_text(body)
        return [spec.var for spec in _loader._load_skill_meta(directory).env_specs]

    def test_every_sample_declares_the_variables_it_shows(self, tmp_path):
        blocks = re.findall(r"^( *)```yaml\n(.*?)^ *```", self.PAGE.read_text(), re.M | re.S)
        samples = [
            "".join(ln.removeprefix(indent) for ln in block.splitlines(keepends=True))
            for indent, block in blocks if "env:" in block
        ]
        assert len(samples) == 3
        assert self.variables(samples[1], tmp_path / "inline") == self.variables(samples[2], tmp_path / "listed")
        for n, sample in enumerate(samples):
            shown = re.findall(r'"var":"(\w+)"', sample)
            assert shown and self.variables(sample, tmp_path / str(n)) == shown
