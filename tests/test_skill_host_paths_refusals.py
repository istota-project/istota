"""Every stamped host path, driven end to end through its own skill CLI.

`tests/test_skill_hostpath_declaration.py` proves the machinery: `host_path`
stamps, `resolve_parsed` resolves, `parse_and_resolve` refuses. It proves it
against parsers the test builds itself. This file is the other half — the real
`build_parser`, the real `main`, the real argv a model would send — so that a
stamp is checked where it actually has to hold.

**Both halves are mandatory and neither is sufficient.** A refusal test passes
just as well against a verb whose argument was deleted, or renamed, or never
stamped in the first place: nothing happens, nothing is written, and "refused"
is indistinguishable from "not there". So every case also asserts that the
in-root call is **accepted** and that the handler received the **resolved**
path, which is what makes the write-back contract observable rather than
assumed. That is why `mount` puts the whole tree behind a symlinked ancestor:
on a plain path the resolved string and the argument are equal, and an
assertion comparing them cannot tell a resolving implementation from a
passthrough. `test_the_case_paths_are_not_already_resolved` is what holds that
property, since losing it would quietly turn every acceptance assertion
vacuous.

**And the parametrization itself is asserted.** A stamp deleted from a
declaration takes its cases out of the collection, and a shrinking
parametrization is a green run — the failure this whole file exists under. So
the collection is compared key for key against `CASES` and carries a floor,
the way `tests/test_skill_host_paths_coverage.py` asserts `len(found) > 40`.

The per-verb control the spec asks for is run against this file: remove one
argument's stamp, run this file, and require exactly that key's acceptance and
refusal node ids to change. Recorded in the stage's result file, verb by verb.
"""

from __future__ import annotations

import importlib
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import pytest

from istota.sandbox.host_paths import ATTACHMENTS_DIR_VAR
from istota.skills._hostpath import EGRESS, READ, RESOLVING, WRITE, stamped
from tests.support.skill_cli import run_skill_main

SKILLS_DIR = Path(__file__).resolve().parent.parent / "src" / "istota" / "skills"


# --------------------------------------------------------------------------- #
# The environment
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Mount:
    """A mount laid out like the real one, reached through a symlink.

    `link` is what `NEXTCLOUD_MOUNT_PATH` names and what every path in a case
    is built from; `real` is where the roots resolve to. Every acceptance
    assertion compares the two, so the indirection is what gives the word
    "resolved" something to mean.
    """

    link: Path
    real: Path
    deferred: Path
    attachments: Path

    def own(self, *parts: str) -> Path:
        return self.link.joinpath("Users", "alice", *parts)

    def channel(self, *parts: str) -> Path:
        return self.link.joinpath("Channels", "tok1", *parts)

    def attachment(self, *parts: str) -> Path:
        # A Talk attachment is a read-only copy in the control dir (ISSUE-880).
        return self.attachments.joinpath(*parts)


@pytest.fixture
def mount(tmp_path, monkeypatch) -> Mount:
    real = tmp_path / "srv" / "shared"
    for sub in ("Users/alice", "Users/bob", "Channels/tok1", "Talk"):
        (real / sub).mkdir(parents=True)
    link = tmp_path / "mount"
    link.symlink_to(real, target_is_directory=True)
    deferred = tmp_path / "deferred"
    deferred.mkdir()
    attachments = tmp_path / "control" / "room-attachments"
    attachments.mkdir(parents=True)

    monkeypatch.setenv(ATTACHMENTS_DIR_VAR, str(attachments))
    monkeypatch.setenv("NEXTCLOUD_MOUNT_PATH", str(link))
    monkeypatch.setenv("ISTOTA_USER_ID", "alice")
    monkeypatch.setenv("ISTOTA_DEFERRED_DIR", str(deferred))
    monkeypatch.setenv("ISTOTA_CONVERSATION_TOKEN", "tok1")
    monkeypatch.setenv("ISTOTA_BOT_DIR_NAME", "istota")
    return Mount(link=link, real=real, deferred=deferred, attachments=attachments)


# --------------------------------------------------------------------------- #
# The cases
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Case:
    """One stamped argument, and the argv that reaches it.

    `argv` takes the value for the stamped argument and returns the whole
    command line, so a verb's other required arguments live beside it rather
    than in the test body. `patch` names what to replace with the recorder:
    a module attribute for a skill whose `main` builds its command table from
    module globals, and a `(dict, key)` pair for one whose table is built at
    import — `devbox._DISPATCH` is the second kind, and patching the function
    it already captured would record nothing. The key of such a dict need not
    be a string: `nextcloud._COMMANDS` is keyed on `(group, command)`.
    """

    argv: Callable[[str], list[str]]
    main: str
    patch: tuple[str, object]


CASES: dict[tuple[str, str, str], Case] = {
    ("browse", "screenshot", "output"): Case(
        argv=lambda p: ["screenshot", "https://example.com", "-o", p],
        main="istota.skills.browse",
        patch=("istota.skills.browse", "cmd_screenshot"),
    ),
    ("devbox", "exec-file", "path"): Case(
        argv=lambda p: ["exec-file", p],
        main="istota.skills.devbox",
        patch=("istota.skills.devbox._DISPATCH", "exec-file"),
    ),
    ("devbox", "cp-in", "src"): Case(
        argv=lambda p: ["cp-in", p, "/home/dev/probe.txt"],
        main="istota.skills.devbox",
        patch=("istota.skills.devbox._DISPATCH", "cp-in"),
    ),
    ("devbox", "cp-out", "dest"): Case(
        argv=lambda p: ["cp-out", "/home/dev/probe.txt", p],
        main="istota.skills.devbox",
        patch=("istota.skills.devbox._DISPATCH", "cp-out"),
    ),
    ("feeds", "import-opml", "path"): Case(
        argv=lambda p: ["import-opml", p],
        main="istota.skills.feeds",
        patch=("istota.skills.feeds", "cmd_import_opml"),
    ),
    ("feeds", "export-opml", "output"): Case(
        argv=lambda p: ["export-opml", "--output", p],
        main="istota.skills.feeds",
        patch=("istota.skills.feeds", "cmd_export_opml"),
    ),
    ("kv", "set", "value_file"): Case(
        argv=lambda p: ["set", "notes", "draft", "--value-file", p],
        main="istota.skills.kv",
        patch=("istota.skills.kv", "cmd_set"),
    ),
    ("briefings_config", "shared-block.set-prompt", "prompt_file"): Case(
        argv=lambda p: ["shared-block", "set-prompt", "world", "--prompt-file", p],
        main="istota.skills.briefings_config",
        patch=("istota.skills.briefings_config", "cmd_set_prompt"),
    ),
    ("briefings_config", "shared-block.set", "prompt_file"): Case(
        argv=lambda p: ["shared-block", "set", "world", "--prompt-file", p],
        main="istota.skills.briefings_config",
        patch=("istota.skills.briefings_config", "cmd_set"),
    ),
    ("briefings_config", "group.save", "file"): Case(
        argv=lambda p: ["group", "save", "--group-id", "team", "--file", p, "--revision", "0"],
        main="istota.skills.briefings_config",
        patch=("istota.skills.briefings_config", "cmd_group_save"),
    ),
    ("briefings_config", "group.set", "prompt_file"): Case(
        argv=lambda p: ["group", "set", "--group-id", "team", "--name", "weekly",
                        "--revision", "1", "--prompt-file", p],
        main="istota.skills.briefings_config",
        patch=("istota.skills.briefings_config", "cmd_group_set"),
    ),
    ("health", "export-csv", "output"): Case(
        argv=lambda p: ["export-csv", "--output", p],
        main="istota.skills.health",
        patch=("istota.skills.health", "cmd_export_csv"),
    ),
    ("money", "work.export", "out"): Case(
        argv=lambda p: ["work", "export", "--format", "json", "--out", p],
        main="istota.skills.money",
        patch=("istota.skills.money", "cmd_work_export"),
    ),
    ("email", "send", "attach"): Case(
        argv=lambda p: [
            "send", "--to", "someone@example.com", "--subject", "hi",
            "--body", "there", "--attach", p,
        ],
        main="istota.skills.email",
        patch=("istota.skills.email", "cmd_send"),
    ),
    ("email", "reply", "attach"): Case(
        argv=lambda p: ["reply", "17", "--body", "there", "--attach", p],
        main="istota.skills.email",
        patch=("istota.skills.email", "cmd_reply"),
    ),
    ("email", "reply-all", "attach"): Case(
        argv=lambda p: ["reply-all", "17", "--body", "there", "--attach", p],
        main="istota.skills.email",
        patch=("istota.skills.email", "cmd_reply"),
    ),
    ("email", "alias.reply", "attach"): Case(
        argv=lambda p: ["alias", "reply", "17", "--body", "there", "--attach", p],
        main="istota.skills.email",
        patch=("istota.skills.email", "cmd_alias"),
    ),
    ("email", "alias.reply", "body_file"): Case(
        argv=lambda p: ["alias", "reply", "17", "--body-file", p],
        main="istota.skills.email",
        patch=("istota.skills.email", "cmd_alias"),
    ),
    ("email", "forward", "attach"): Case(
        argv=lambda p: ["forward", "17", "--to", "someone@example.com", "--attach", p],
        main="istota.skills.email",
        patch=("istota.skills.email", "cmd_forward"),
    ),

    # -- Stage 5: the reads ------------------------------------------------- #
    ("email", "send", "body_file"): Case(
        argv=lambda p: [
            "send", "--to", "someone@example.com", "--subject", "hi",
            "--body-file", p,
        ],
        main="istota.skills.email",
        patch=("istota.skills.email", "cmd_send"),
    ),
    ("email", "reply", "body_file"): Case(
        argv=lambda p: ["reply", "17", "--body-file", p],
        main="istota.skills.email",
        patch=("istota.skills.email", "cmd_reply"),
    ),
    ("email", "reply-all", "body_file"): Case(
        argv=lambda p: ["reply-all", "17", "--body-file", p],
        main="istota.skills.email",
        patch=("istota.skills.email", "cmd_reply"),
    ),
    ("email", "output", "body_file"): Case(
        argv=lambda p: ["output", "--subject", "S", "--body-file", p],
        main="istota.skills.email",
        patch=("istota.skills.email", "cmd_output"),
    ),
    ("health", "upload", "file_path"): Case(
        argv=lambda p: ["upload", p, "--drawn-at", "2026-01-02"],
        main="istota.skills.health",
        patch=("istota.skills.health", "cmd_upload"),
    ),
    ("health", "import-csv", "file_path"): Case(
        argv=lambda p: ["import-csv", p],
        main="istota.skills.health",
        patch=("istota.skills.health", "cmd_import_csv"),
    ),
    ("health", "attach-document", "path"): Case(
        argv=lambda p: ["attach-document", "--path", p, "--to", "encounter:42"],
        main="istota.skills.health",
        patch=("istota.skills.health", "cmd_attach_document"),
    ),
    ("health", "import-immunizations", "paste_file"): Case(
        argv=lambda p: ["import-immunizations", "--paste-file", p, "--dry-run"],
        main="istota.skills.health",
        patch=("istota.skills.health", "cmd_import_immunizations"),
    ),
    ("memory_search", "index.file", "path"): Case(
        argv=lambda p: ["index", "file", p],
        main="istota.skills.memory_search",
        patch=("istota.skills.memory_search", "cmd_index_file"),
    ),
    ("money", "import-csv", "file"): Case(
        argv=lambda p: ["import-csv", p, "--account", "checking"],
        main="istota.skills.money",
        patch=("istota.skills.money", "cmd_import_csv"),
    ),
    ("money", "import-file", "file"): Case(
        argv=lambda p: ["import-file", p, "--yes"],
        main="istota.skills.money",
        patch=("istota.skills.money", "cmd_import_file"),
    ),
    ("money", "portfolio.import", "file"): Case(
        argv=lambda p: ["portfolio", "import", p],
        main="istota.skills.money",
        patch=("istota.skills.money", "cmd_portfolio_import"),
    ),
    ("nextcloud", "files.upload", "local"): Case(
        argv=lambda p: ["files", "upload", p, "/Users/alice/uploaded.bin"],
        main="istota.skills.nextcloud",
        patch=("istota.skills.nextcloud._COMMANDS", ("files", "upload")),
    ),
    ("relics", "save", "file"): Case(
        argv=lambda p: ["save", p, "--name", "trip", "--title", "Trip"],
        main="istota.skills.relics",
        patch=("istota.skills.relics", "cmd_save"),
    ),
    ("transcribe", "ocr", "image_path"): Case(
        argv=lambda p: ["ocr", p],
        main="istota.skills.transcribe",
        patch=("istota.skills.transcribe", "cmd_ocr"),
    ),
    ("shares", "get", "dest"): Case(
        argv=lambda p: ["get", "share:1:notes.txt", "--dest", p],
        main="istota.skills.shares",
        patch=("istota.skills.shares.COMMANDS", "get"),
    ),
    ("shares", "put", "sources"): Case(
        argv=lambda p: ["put", p, "--to", "share:1"],
        main="istota.skills.shares",
        patch=("istota.skills.shares.COMMANDS", "put"),
    ),
    ("whisper", "transcribe", "audio_path"): Case(
        argv=lambda p: ["transcribe", p],
        main="istota.skills.whisper.cli",
        patch=("istota.skills.whisper.cli", "cmd_transcribe"),
    ),

    ("wordpress", "describe", "output"): Case(
        argv=lambda p: ["describe", "--type", "post", "--output", p],
        main="istota.skills.wordpress",
        patch=("istota.skills.wordpress.COMMANDS", "describe"),
    ),
    ("wordpress", "get", "output"): Case(
        argv=lambda p: ["get", "--id", "1", "--output", p],
        main="istota.skills.wordpress",
        patch=("istota.skills.wordpress.COMMANDS", "get"),
    ),
    ("wordpress", "create", "content_file"): Case(
        argv=lambda p: ["create", "--type", "post", "--title", "t", "--content-file", p],
        main="istota.skills.wordpress",
        patch=("istota.skills.wordpress.COMMANDS", "create"),
    ),
    ("wordpress", "create", "meta_file"): Case(
        argv=lambda p: ["create", "--type", "post", "--title", "t", "--meta-file", p],
        main="istota.skills.wordpress",
        patch=("istota.skills.wordpress.COMMANDS", "create"),
    ),
    ("wordpress", "update", "content_file"): Case(
        argv=lambda p: ["update", "--id", "1", "--content-file", p],
        main="istota.skills.wordpress",
        patch=("istota.skills.wordpress.COMMANDS", "update"),
    ),
    ("wordpress", "update", "meta_file"): Case(
        argv=lambda p: ["update", "--id", "1", "--meta-file", p],
        main="istota.skills.wordpress",
        patch=("istota.skills.wordpress.COMMANDS", "update"),
    ),
    ("wordpress", "create", "acf_file"): Case(
        argv=lambda p: ["create", "--type", "post", "--title", "t", "--acf-file", p],
        main="istota.skills.wordpress",
        patch=("istota.skills.wordpress.COMMANDS", "create"),
    ),
    ("wordpress", "create", "featured_image"): Case(
        argv=lambda p: ["create", "--type", "post", "--title", "t", "--featured-image", p],
        main="istota.skills.wordpress",
        patch=("istota.skills.wordpress.COMMANDS", "create"),
    ),
    ("wordpress", "update", "acf_file"): Case(
        argv=lambda p: ["update", "--id", "1", "--acf-file", p],
        main="istota.skills.wordpress",
        patch=("istota.skills.wordpress.COMMANDS", "update"),
    ),
    ("wordpress", "update", "featured_image"): Case(
        argv=lambda p: ["update", "--id", "1", "--featured-image", p],
        main="istota.skills.wordpress",
        patch=("istota.skills.wordpress.COMMANDS", "update"),
    ),
    ("whatsapp", "send", "file"): Case(
        argv=lambda p: ["send", "--request-key", "k1", "--file", p, "caption"],
        main="istota.skills.whatsapp",
        patch=("istota.skills.whatsapp", "_dispatch"),
    ),
    ("wordpress", "media.upload", "file"): Case(
        argv=lambda p: ["media", "upload", "--file", p],
        main="istota.skills.wordpress",
        patch=("istota.skills.wordpress.COMMANDS", "media upload"),
    ),
    ("wordpress", "rest", "body_file"): Case(
        argv=lambda p: ["rest", "POST", "acme/v1/thing", "--body-file", p],
        main="istota.skills.wordpress",
        patch=("istota.skills.wordpress.COMMANDS", "rest"),
    ),
    ("wordpress", "abilities.run", "input_file"): Case(
        argv=lambda p: ["abilities", "run", "acme/do-thing", "--input-file", p],
        main="istota.skills.wordpress",
        patch=("istota.skills.wordpress.COMMANDS", "abilities run"),
    ),
    ("wordpress", "fields.get", "output"): Case(
        argv=lambda p: ["fields", "get", "--id", "1", "--path", "blocks", "--output", p],
        main="istota.skills.wordpress",
        patch=("istota.skills.wordpress.COMMANDS", "fields get"),
    ),
    ("wordpress", "fields.edit", "ops_file"): Case(
        argv=lambda p: ["fields", "edit", "--id", "1", "--token", "t", "--ops-file", p],
        main="istota.skills.wordpress",
        patch=("istota.skills.wordpress.COMMANDS", "fields edit"),
    ),
    ("wordpress", "options.update", "acf_file"): Case(
        argv=lambda p: ["options", "update", "--page", "acf-options", "--acf-file", p],
        main="istota.skills.wordpress",
        patch=("istota.skills.wordpress.COMMANDS", "options update"),
    ),

    # -- Stage 6: the writes ------------------------------------------------ #
    ("email", "attachments", "dest"): Case(
        argv=lambda p: ["attachments", "17", "--dest", p],
        main="istota.skills.email",
        patch=("istota.skills.email", "cmd_attachments"),
    ),
    ("nextcloud", "files.download", "local"): Case(
        argv=lambda p: ["files", "download", "/Users/alice/remote.bin", p],
        main="istota.skills.nextcloud",
        patch=("istota.skills.nextcloud._COMMANDS", ("files", "download")),
    ),
}

#: How many resolving stamps this file expects to find at the very least.
#: A parametrization that shrinks is a green run, so the count is asserted
#: rather than trusted — the same reason the coverage walk asserts a floor.
STAMP_FLOOR = 40


def _skill_parser_modules() -> dict[str, str]:
    """Every skill exposing an argparse `build_parser`, by skill name.

    Re-derived rather than imported from either of the two other files that
    walk the same tree: importing a test module for a helper couples three
    collections together, and the thing all three claim is only that they
    agree about the tree.
    """
    out: dict[str, str] = {}
    for skill_dir in sorted(SKILLS_DIR.iterdir()):
        if not skill_dir.is_dir() or skill_dir.name.startswith("_"):
            continue
        if not (skill_dir / "skill.md").exists():
            continue
        for candidate in ("__init__", "cli"):
            source = skill_dir / f"{candidate}.py"
            if source.exists() and "def build_parser" in source.read_text():
                suffix = "" if candidate == "__init__" else ".cli"
                out[skill_dir.name] = f"istota.skills.{skill_dir.name}{suffix}"
                break
    return out


def resolving_stamps() -> dict[tuple[str, str, str], str]:
    """Every `READ` / `EGRESS` / `WRITE` stamp in the tree, by key."""
    out: dict[tuple[str, str, str], str] = {}
    for skill, module_name in _skill_parser_modules().items():
        module = importlib.import_module(module_name)
        for command, dest, mode in stamped(module.build_parser()):
            if mode in RESOLVING:
                out[(skill, command, dest)] = mode
    return out


#: One walk for the parametrizations and the lookups: it builds every skill's
#: parser, and a call per key at collection cost each xdist worker a minute.
#: `TestTheCollection` walks again, so testmon sees it depend on the parsers.
STAMPS = resolving_stamps()


def _resolve_dotted(dotted: str):
    """A module, or an attribute of one, from a dotted name."""
    try:
        return importlib.import_module(dotted)
    except ImportError:
        module_name, _, attribute = dotted.rpartition(".")
        return getattr(importlib.import_module(module_name), attribute)


class _Recorder:
    """Stands in for the handler and remembers the namespace it was given."""

    def __init__(self):
        self.calls: list = []

    def __call__(self, args):
        self.calls.append(args)
        return {"status": "ok"}

    @property
    def called(self) -> bool:
        return bool(self.calls)

    def received(self, dest: str):
        """The stamped value the handler was handed, unwrapped if a list.

        `email --attach` is `action="append"`, so its value is a list that
        `resolve_parsed` rewrites element by element.
        """
        value = getattr(self.calls[0], dest)
        return value[0] if isinstance(value, list) else value


@pytest.fixture
def drive(monkeypatch):
    """`(key, path) -> (run, recorder)`, with the handler replaced."""

    def _drive(key, path):
        case = CASES[key]
        recorder = _Recorder()
        target, name = case.patch
        holder = _resolve_dotted(target)
        if isinstance(holder, dict):
            monkeypatch.setitem(holder, name, recorder)
        else:
            monkeypatch.setattr(holder, name, recorder)
        main = importlib.import_module(case.main).main
        return run_skill_main(main, case.argv(str(path))), recorder

    return _drive


KEYS = sorted(CASES)


def _params(keys):
    """Parametrize with the key spelled out in the node id.

    The per-verb control is "remove one stamp and require exactly that key's
    node ids to change", which needs the key readable in the id — `key0` says
    nothing and moves when a neighbour is added.
    """
    return [
        pytest.param(key, id=".".join(part or "top" for part in key))
        for key in keys
    ]


def _expected_resolution(mode: str, given: Path) -> str:
    """What the handler must have been handed for `given`.

    A read resolves the path itself; a write anchors on the parent, which is
    what lets it name something that does not exist yet.
    """
    if mode == WRITE:
        return str(given.parent.resolve() / given.name)
    return str(given.resolve())


# --------------------------------------------------------------------------- #
# The parametrization itself
# --------------------------------------------------------------------------- #


class TestTheCollection:
    def test_every_resolving_stamp_has_a_case(self):
        """A stamp with no case here is an argument nothing drives.

        The coverage walk would still call it accounted for — it is stamped —
        so this is the only thing standing between "declared" and "checked".
        """
        assert sorted(resolving_stamps()) == KEYS

    def test_it_found_at_least_the_stamps_it_expects(self):
        found = resolving_stamps()
        assert len(found) >= STAMP_FLOOR, sorted(found)

    def test_the_case_paths_are_not_already_resolved(self, mount):
        """The premise every acceptance assertion below rests on.

        `mount.link` is a symlink, so an argument built through it is a
        different string from its resolution. On a plain path the two are
        equal and `received == expected` passes against a `main` that resolves
        nothing at all.
        """
        given = mount.own("probe.txt")
        assert str(given) != str(given.resolve())


# --------------------------------------------------------------------------- #
# Accepted, refused, and the filesystem afterwards
# --------------------------------------------------------------------------- #


class TestEveryStampedArgument:
    @pytest.mark.parametrize("key", _params(KEYS))
    def test_an_in_root_path_reaches_the_handler_resolved(self, key, mount, drive):
        mode = STAMPS[key]
        if mode == WRITE:
            given = mount.own("out", "landed.bin")
        else:
            given = mount.own("source.bin")
            given.write_bytes(b"payload")

        run, recorder = drive(key, given)

        assert recorder.called, (
            f"{key} refused an in-root path: {run.envelope or run.stdout!r}"
        )
        received = recorder.received(key[2])
        assert received == _expected_resolution(mode, given), received
        assert received != str(given), (
            "the handler was handed the argument rather than its resolution"
        )

    @pytest.mark.parametrize("key", _params(KEYS))
    def test_a_path_outside_the_roots_is_refused_before_the_handler(
        self, key, mount, tmp_path, drive,
    ):
        mode = STAMPS[key]
        outside = tmp_path / "outside"
        if mode == WRITE:
            given = outside / "landed.bin"
        else:
            outside.mkdir()
            given = outside / "source.bin"
            given.write_bytes(b"payload")

        run, recorder = drive(key, given)

        assert not recorder.called, f"{key} dispatched an out-of-root path"
        assert run.exit_code == 1, run.stdout
        assert run.envelope.get("status") == "error", run.stdout
        assert run.envelope.get("reason") == "host_path_refused", run.envelope
        if mode == WRITE:
            # Asserted on the filesystem, not on the envelope: the ordering
            # defect this convention exists for created the tree and *then*
            # refused, which a test reading the message alone cannot see.
            assert not outside.exists(), outside

    @pytest.mark.parametrize("key", _params(KEYS))
    def test_another_users_workspace_is_refused(self, key, mount, drive):
        given = mount.link / "Users" / "bob" / "theirs.bin"
        if STAMPS[key] != WRITE:
            given.write_bytes(b"payload")

        run, recorder = drive(key, given)

        assert not recorder.called, f"{key} reached another user's workspace"
        assert run.exit_code == 1, run.stdout

    @pytest.mark.parametrize("key", _params(KEYS))
    def test_a_symlink_out_of_the_roots_is_refused(
        self, key, mount, tmp_path, drive,
    ):
        """In-roots as a name, somewhere else on disk.

        A read refuses the link before resolving it; a write refuses one
        standing at the destination's own leaf, which is the check
        `write_resolved`'s `O_NOFOLLOW` then backs up.
        """
        target = tmp_path / "elsewhere.bin"
        target.write_bytes(b"not yours")
        given = mount.own("innocent.bin")
        given.symlink_to(target)

        run, recorder = drive(key, given)

        assert not recorder.called, f"{key} followed a link out of the roots"
        assert run.exit_code == 1, run.stdout
        assert target.read_bytes() == b"not yours"

    @pytest.mark.parametrize("key", _params(KEYS))
    def test_an_explicitly_empty_value_is_refused(self, key, mount, drive):
        """The second, smaller narrowing this work carries, named here.

        `resolve_parsed` skips a value of `None` — the argument was not passed
        — and refuses one that is present and empty, because `Path("")` is
        `Path(".")`, the process cwd, which for a proxied skill is the
        daemon's and for a task's own shell may well be inside the workspace.

        Three of these verbs used to branch on falsiness themselves and reach
        their own "not given" path: `browse screenshot --output ""` derived a
        destination of its own, `health export-csv --output ""` printed the CSV
        to stdout, `feeds export-opml --output ""` did the same. Those branches
        are unreachable through an explicit empty string now. It is a refusal
        rather than a widening, and it is the one the spec's Edge cases list
        does not name, so it is asserted here rather than left to be
        rediscovered from a bug report.
        """
        run, recorder = drive(key, "")

        assert not recorder.called, f"{key} dispatched an empty path"
        assert run.exit_code == 1, run.stdout
        assert "empty" in run.envelope.get("error", "").lower(), run.envelope

    @pytest.mark.parametrize("key", _params(KEYS))
    def test_a_refusal_does_not_name_the_other_roots(self, key, mount, drive):
        """The message goes back to the model; the roots are other people's
        directory names."""
        run, _ = drive(key, Path("/etc/passwd"))
        message = run.envelope.get("error", "")
        # The refused path, not the allowlist. A write anchors on the parent,
        # so what it names is `/etc` rather than the leaf.
        assert "/etc" in message, message
        assert str(mount.real / "Channels") not in message
        assert str(mount.deferred) not in message


# --------------------------------------------------------------------------- #
# Which roots each mode gets
# --------------------------------------------------------------------------- #


def _keys_for(mode: str) -> list[tuple[str, str, str]]:
    return sorted(k for k in KEYS if STAMPS.get(k) == mode)


class TestTheModeDecidesTheRoots:
    """The two root sets, observed through the verbs rather than the helper.

    `tests/test_skill_hostpath_declaration.py` asserts the same split against
    a parser it builds itself. These are the shipped verbs, which is where a
    stamp chosen wrongly actually costs something — and both directions are
    asserted, because a mode that is too narrow refuses work that has always
    been legitimate and arrives with no test naming it.
    """

    @pytest.mark.parametrize("key", _params(_keys_for(WRITE)))
    def test_a_write_may_still_name_the_tasks_own_channel_directory(
        self, key, mount, drive,
    ):
        """The correction: a `WRITE` keeps the task's roots minus the
        read-only ones, exactly `env_host_roots(writable=True)`.

        A destination's content does not leave the task's context — it lands
        where the task reads it back — so `browse screenshot --output`,
        `devbox cp-out --dest`, `feeds export-opml --output` and `health
        export-csv --output` all write into `{mount}/Channels/{token}` today
        and must keep doing so. Under an `OWN` reading of `WRITE` every one of
        these goes red.
        """
        run, recorder = drive(key, mount.channel("landed.bin"))
        assert recorder.called, run.envelope or run.stdout

    @pytest.mark.parametrize("key", _params(_keys_for(WRITE)))
    def test_a_write_may_still_name_the_deferred_directory(
        self, key, mount, drive,
    ):
        run, recorder = drive(key, mount.deferred / "landed.bin")
        assert recorder.called, run.envelope or run.stdout

    @pytest.mark.parametrize("key", _params(_keys_for(READ)))
    def test_a_read_may_name_a_talk_attachment(self, key, mount, drive):
        source = mount.attachment("shared.pdf")
        source.write_bytes(b"payload")
        run, recorder = drive(key, source)
        assert recorder.called, run.envelope or run.stdout

    @pytest.mark.parametrize("key", _params(_keys_for(EGRESS)))
    def test_egress_refuses_a_talk_attachment(self, key, mount, drive):
        """The spec's one user-visible narrowing.

        `email --attach` may no longer mail on a Talk attachment or a file
        from the task's channel directory. It is not a new rule — the held
        draft path already applied it, because `outbound_drafts` re-validates
        against the workspace alone hours later — it is the direct-send path
        getting the same answer as the held one.
        """
        source = mount.attachment("shared.pdf")
        source.write_bytes(b"payload")
        run, recorder = drive(key, source)
        assert not recorder.called, f"{key} mailed a Talk attachment"
        assert run.envelope.get("reason") == "host_path_refused", run.envelope

    @pytest.mark.parametrize("key", _params(_keys_for(EGRESS)))
    def test_egress_refuses_the_tasks_own_channel_directory(
        self, key, mount, drive,
    ):
        source = mount.channel("shared.pdf")
        source.write_bytes(b"payload")
        run, recorder = drive(key, source)
        assert not recorder.called, f"{key} mailed a file from a channel dir"

    @pytest.mark.parametrize("key", _params(_keys_for(EGRESS)))
    def test_egress_admits_the_deferred_directory(self, key, mount, drive):
        """`OWN` is the workspace **and the task's own deferred dir**.

        Stage 5 asserted the opposite and it was wrong. What `EGRESS` exists
        to exclude is *shared* material — `{mount}/Channels/{token}` and
        `{mount}/Talk`, which other people put there — so that a verb sending
        bytes out of the task cannot name something the model did not author.
        The deferred dir is not that: it is per *user* rather than per task,
        so this user's concurrent tasks share one, and each is the same
        person's model acting for them. Excluding it bought no boundary
        and cost two things — every `EGRESS` argument refused unconditionally
        on a deployment with no mount (`NEXTCLOUD_MOUNT_PATH` is `""` there,
        so `OWN` came back empty), and a CLI whose accepted set disagreed with
        `scheduler_deferred._source_path_allowed`, whose two roots are exactly
        this pair.
        """
        source = mount.deferred / "scratch.bin"
        source.write_bytes(b"payload")
        run, recorder = drive(key, source)
        assert recorder.called, run.envelope or run.stdout

    @pytest.mark.parametrize("key", _params(_keys_for(EGRESS)))
    def test_egress_still_admits_the_users_own_workspace(
        self, key, mount, drive,
    ):
        source = mount.own("letter.pdf")
        source.write_bytes(b"payload")
        run, recorder = drive(key, source)
        assert recorder.called, run.envelope or run.stdout


class TestTheDerivedEgressRoots:
    """`egress_roots()` is the `EGRESS` mapping for a path read out of content.

    `wordpress --acf-file` carries `$upload` paths the argv stamp never sees;
    resolving them against anything but the stamp's own set would let a JSON
    file name what the flag beside it could not.
    """

    def test_it_is_the_set_an_egress_stamp_resolves_against(self, mount):
        from istota.skills import _hostpath

        assert _hostpath.egress_roots() == _hostpath._roots_for(EGRESS, writable=False)

    def test_it_admits_the_workspace_and_deferred_dir_and_nothing_shared(self, mount):
        from istota.sandbox.host_paths import path_under_roots
        from istota.skills._hostpath import egress_roots

        roots = egress_roots()
        assert path_under_roots(mount.real / "Users" / "alice" / "a.png", roots)
        assert path_under_roots(mount.deferred.resolve() / "a.png", roots)
        assert not path_under_roots(mount.real / "Talk" / "a.png", roots)
        assert not path_under_roots(mount.real / "Channels" / "tok1" / "a.png", roots)
        assert not path_under_roots(mount.real / "Users" / "bob" / "a.png", roots)


# --------------------------------------------------------------------------- #
# A deployment with no mount
# --------------------------------------------------------------------------- #


@pytest.fixture
def mountless(tmp_path, monkeypatch) -> Path:
    """The rclone-CLI shape: `workspace_path` unset, a deferred dir set.

    `task_env` exports `NEXTCLOUD_MOUNT_PATH=""` on a deployment with no
    mount configured, so the only root a task has is its own deferred
    directory. Returns it.
    """
    deferred = tmp_path / "deferred"
    deferred.mkdir()
    monkeypatch.setenv("NEXTCLOUD_MOUNT_PATH", "")
    monkeypatch.setenv("ISTOTA_USER_ID", "alice")
    monkeypatch.setenv("ISTOTA_DEFERRED_DIR", str(deferred))
    monkeypatch.delenv("ISTOTA_CONVERSATION_TOKEN", raising=False)
    monkeypatch.setenv("ISTOTA_BOT_DIR_NAME", "istota")
    return deferred


class TestAMountlessDeployment:
    """The shape correction A was found on, asserted rather than reasoned about.

    With `OWN` as `{mount}/Users/{user_id}` alone, an empty mount made the
    `EGRESS` root list empty and `resolve_in_roots` refuses everything against
    an empty allowlist — correctly, since an empty allowlist must never read
    as "allow everything". The bug was upstream of that: the deferred dir is a
    root and was being dropped. `memory_search index file` worked on this shape
    before the stamp.
    """

    @pytest.mark.parametrize("key", _params(_keys_for(EGRESS)))
    def test_egress_still_accepts_the_deferred_directory(
        self, key, mountless, drive,
    ):
        given = mountless / "source.bin"
        given.write_bytes(b"payload")

        run, recorder = drive(key, given)

        assert recorder.called, run.envelope or run.stdout

    @pytest.mark.parametrize("key", _params(_keys_for(EGRESS)))
    def test_egress_still_refuses_everything_else(self, key, mountless, tmp_path, drive):
        """The half that makes the one above mean something.

        A root list of one is still an allowlist, and the acceptance test
        alone would pass just as well against a mountless shape that had
        stopped resolving at all.
        """
        outside = tmp_path / "outside"
        outside.mkdir()
        given = outside / "source.bin"
        given.write_bytes(b"payload")

        run, recorder = drive(key, given)

        assert not recorder.called, f"{key} reached outside the deferred dir"
        assert run.envelope.get("reason") == "host_path_refused", run.envelope


# --------------------------------------------------------------------------- #
# The verbs whose reader is the daemon
# --------------------------------------------------------------------------- #


#: The three health verbs that defer a *path* for `scheduler_deferred` to read
#: after the task has ended. Named here rather than derived, because what the
#: class below asserts is precisely that their stamp has not drifted away from
#: the replay's own root set — and deriving the list from the stamp would make
#: that assertion circular.
DEFERRED_TO_THE_DAEMON = [
    ("health", "upload", "file_path"),
    ("health", "import-csv", "file_path"),
    ("health", "attach-document", "path"),
]


class TestTheVerbsTheDaemonReplays:
    """The CLI accepts exactly what the replay will, and no more.

    These three verbs never read the bytes themselves: they write a deferred
    op carrying the path and return, and `scheduler_deferred` opens it later
    from the daemon, where `_source_path_allowed` derives its own two roots.
    A stamp wider than that set is a success the model is told about and a row
    nobody ever wrote — accepted here, deferred, then dropped there with
    nothing but a scheduler warning. That is what stamping them `READ` did,
    and it is why the assertion is against the *replay's* derivation rather
    than against a mode spelled out in a table.
    """

    @pytest.mark.parametrize("key", _params(DEFERRED_TO_THE_DAEMON))
    def test_the_stamp_admits_exactly_what_the_replay_admits(self, key, mount):
        """Asked of `_source_path_allowed` itself, not of a copy of its roots.

        Rebuilding the replay's own `workspace_roots` call here would be the
        drift this class exists to catch, wearing the costume of a guard: an
        ingredient added or dropped over there would leave the comparison
        running against the test's copy and staying green.
        """
        from types import SimpleNamespace

        from istota.scheduler_deferred import _source_path_allowed
        from istota.sandbox.host_paths import path_under_roots
        from istota.skills._hostpath import _roots_for

        config = SimpleNamespace(workspace_path=str(mount.link))
        roots = _roots_for(STAMPS[key], writable=False)
        candidates = {
            "own workspace": mount.own("labs.csv"),
            "deferred dir": mount.deferred / "labs.csv",
            "channel dir": mount.channel("labs.csv"),
            "talk": mount.attachment("labs.csv"),
            "another user": mount.link / "Users" / "bob" / "labs.csv",
        }
        for path in candidates.values():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("x")

        stamp_says = {
            name: path_under_roots(path.resolve(), roots)
            for name, path in candidates.items()
        }
        replay_says = {
            name: _source_path_allowed(path, mount.deferred, config, "alice")
            for name, path in candidates.items()
        }

        assert stamp_says == replay_says, (stamp_says, replay_says)
        # Two sets that both reach nothing satisfy the equality above and say
        # nothing at all.
        assert stamp_says["own workspace"] and stamp_says["deferred dir"]
        assert not stamp_says["another user"]

    @pytest.mark.parametrize("key", _params(DEFERRED_TO_THE_DAEMON))
    def test_a_talk_attachment_is_refused_here_rather_than_at_replay(
        self, key, mount, drive,
    ):
        """The observable half of the same property, at the CLI.

        The attachments dir is the root the two sets disagree about, so it is the
        one worth driving end to end: the refusal has to arrive in the turn
        that asked, not as a warning in a log the model cannot read.
        """
        source = mount.attachment("labs.pdf")
        source.write_bytes(b"payload")

        run, recorder = drive(key, source)

        assert not recorder.called, f"{key} deferred a path the replay drops"
        assert run.envelope.get("reason") == "host_path_refused", run.envelope


# --------------------------------------------------------------------------- #
# The Click stamps
# --------------------------------------------------------------------------- #


#: Every resolving stamp in a Click skill, and the argv that reaches it. The
#: Click walk keys the same way as `CASES`, but the driver differs: the stamp
#: resolves in a parameter callback inside the facade's `CliRunner`, so what is
#: recorded is the path the command hands to `read_resolved_text`.
CLICK_CASES: dict[tuple[str, str, str], Callable[[str], list[str]]] = {
    ("briefings", "blocks.add", "directive_file"): lambda p: [
        "blocks", "add", "--briefing", "noon", "--title", "Day", "--directive-file", p,
    ],
    ("briefings", "blocks.set", "directive_file"): lambda p: [
        "blocks", "set", "--id", "1", "--directive-file", p,
    ],
    ("briefings", "blocks.save", "payload_file"): lambda p: ["blocks", "save", "--file", p],
}

#: What the recorder hands back for each file, so an accepted call runs to the end.
_CLICK_FILE_TEXT = {
    "directive_file": "Lead with the outage.",
    "payload_file": '{"briefing_name": "noon", "title": "Day"}',
}


def _click_resolving_stamps() -> dict[tuple[str, str, str], str]:
    from istota.skills._hostpath import click_stamped

    out: dict[tuple[str, str, str], str] = {}
    for skill_dir in sorted(SKILLS_DIR.iterdir()):
        source = skill_dir / "__init__.py"
        if not source.exists() or "def build_cli" not in source.read_text():
            continue
        module = importlib.import_module(f"istota.skills.{skill_dir.name}")
        for command, dest, mode in click_stamped(module.build_cli()):
            if mode in RESOLVING:
                out[(skill_dir.name, command, dest)] = mode
    return out


@pytest.fixture
def click_drive(mount, tmp_path, monkeypatch):
    """`(key, path) -> (run, read_paths)` through the real `briefings` facade."""
    import istota.briefings as briefings_pkg
    import istota.briefings.cli as briefings_cli
    import istota.config as config_module
    from istota.briefings import db as bdb
    from istota.briefings.workspace import synthesize_briefings_context

    ctx = synthesize_briefings_context("alice", tmp_path / "briefings")
    ctx.ensure_dirs()
    bdb.init_db(ctx.db_path)
    with bdb.connect(ctx.db_path) as conn:
        bdb.add_block(conn, briefing_name="morning", title="Headlines")
        conn.commit()
    monkeypatch.setattr(config_module, "load_config", lambda *a, **k: None)
    monkeypatch.setattr(briefings_pkg, "resolve_for_user", lambda user_id, cfg: ctx)
    monkeypatch.setattr(briefings_pkg, "ensure_initialised", lambda c, app_config=None: None)
    monkeypatch.setenv("BRIEFINGS_USER", "alice")

    def _drive(key, path):
        dest = key[2]
        read_paths: list[str] = []

        def recorder(resolved, *, flag, max_bytes):
            read_paths.append(str(resolved))
            return _CLICK_FILE_TEXT[dest]

        monkeypatch.setattr(briefings_cli, "read_resolved_text", recorder)
        main = importlib.import_module(f"istota.skills.{key[0]}").main
        return run_skill_main(main, CLICK_CASES[key](str(path))), read_paths

    return _drive


CLICK_KEYS = sorted(CLICK_CASES)


class TestTheClickStamps:
    def test_every_click_resolving_stamp_has_a_case(self):
        assert sorted(_click_resolving_stamps()) == CLICK_KEYS

    @pytest.mark.parametrize("key", _params(CLICK_KEYS))
    def test_an_in_root_path_reaches_the_read_resolved(self, key, mount, click_drive):
        given = mount.own("probe.txt")
        given.write_text("x")

        run, read_paths = click_drive(key, given)

        assert run.exit_code == 0, run.stdout
        assert read_paths == [str(given.resolve())]
        assert read_paths[0] != str(given)

    @pytest.mark.parametrize("key", _params(CLICK_KEYS))
    def test_a_path_outside_the_roots_is_refused_before_the_read(
        self, key, mount, tmp_path, click_drive,
    ):
        outside = tmp_path / "elsewhere" / "probe.txt"
        outside.parent.mkdir()
        outside.write_text("x")

        run, read_paths = click_drive(key, outside)

        assert read_paths == [], f"{key} read a file outside the roots"
        assert run.exit_code == 1, run.stdout
        assert run.envelope.get("reason") == "host_path_refused", run.envelope

    @pytest.mark.parametrize("key", _params(CLICK_KEYS))
    def test_another_users_workspace_is_refused(self, key, mount, click_drive):
        theirs = mount.link / "Users" / "bob" / "probe.txt"
        theirs.write_text("x")

        run, read_paths = click_drive(key, theirs)

        assert read_paths == []
        assert run.envelope.get("reason") == "host_path_refused", run.envelope

    @pytest.mark.parametrize("key", _params(CLICK_KEYS))
    def test_an_explicitly_empty_value_is_refused(self, key, mount, click_drive):
        run, read_paths = click_drive(key, "")

        assert read_paths == []
        assert run.exit_code == 1, run.stdout
        assert run.envelope.get("reason") == "host_path_refused", run.envelope
