"""`istota apply -f plan`: bring the install in line with a declarative plan.

A plan is a TOML or JSON document of sections. This version reconciles one,
`[config]`, which holds the whole of `config.toml` as a nested table, so a
config manager (Ansible, say) can keep its variables as the source of truth
without a template per key: `{"config": {...}} | to_json`.

The contract is the exit code, after `terraform plan -detailed-exitcode`:

    0  nothing to change
    2  changed, or would change under --dry-run
    1  an error, and nothing was written

Every section is planned before anything is written, and a refusal anywhere
writes nothing. The declarative-apply spec extends the same verb with
`[users.*]` (profiles, resources, briefings, jobs, heartbeats, secret slots),
`--prune` and `istota snapshot`; each arrives as another entry in `SECTIONS`,
and the codes above do not move. A section this version does not reconcile is
refused, never skipped, so a plan written for a newer istota fails loudly here
rather than being half applied.

`[config]` is validated through `load_config` and `config_mapper`, deciding on
the typed problems `config_mapper.report_problem` records rather than on log
wording: a `discarded` problem (a value the loader would ignore, default or
replace) or a loader exception refuses the plan, and an unknown key, a retired
one or any other warning is printed and applied (a key a newer release reads
has to load on an older one). `--check` runs that validation alone, reading no
current file and writing nothing, and `--json` prints its problems as one
object for the web's config editor. The file is rendered by
`lib/toml_write.py`, the tree's one TOML writer, and compared with the current
one as data, so a hand-formatted file with the same values is left alone, its
comments included. The diff printed is of the two documents with every
credential value replaced (`config_editor.edits.diff_documents`), rendered the
same way, so it shows values that change and not formatting.

`[meta] managed` and `source` say who owns the config, recorded in
`managed.json` beside it for the config editor, which leaves a managed
resource read-only. A change to that record alone is not a config change: it
is written and the exit code stays 0, so nothing restarts for it.
"""

from __future__ import annotations

import json
import math
import os
import re
import sqlite3
import sys
import tempfile
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable

import tomli

from istota.config_editor.edits import diff_documents
from istota.lib import toml_write
from istota.lib.atomic_write import write_bytes_atomic
from istota.lib.sqlite_util import connect_read_only

EXIT_UNCHANGED = 0
EXIT_ERROR = 1
EXIT_CHANGED = 2

#: The plan format this version reads. `[meta] version` is optional; a higher
#: one is a plan written for a newer istota.
PLAN_VERSION = 1

CONFIG_HEADER = (
    "# Istota configuration, written by `istota apply` from a plan.\n"
    "# The plan is the source of truth: an edit here is replaced by the next\n"
    "# apply that changes anything. Reference: config/config.example.toml.\n\n"
)

#: The header of a file the web config editor changed. No plan stands behind it.
WEB_CONFIG_HEADER = (
    "# Istota configuration, last written by a change on Admin > Configuration.\n"
    "# Yours to edit. The next change made there keeps the values and drops the\n"
    "# comments. Reference: config/config.example.toml.\n\n"
)

#: The header of a file `istota migrate` brought over from another install.
IMPORTED_CONFIG_HEADER = (
    "# Istota configuration, written once by an `istota migrate` import.\n"
    "# Yours to edit: nothing regenerates it. Reference: config/config.example.toml.\n\n"
)


def setup_config_header(*, inline_credentials: bool) -> str:
    """The header of the file `istota setup` writes."""
    where = (
        "Credentials are in this file, which is why it is 0600."
        if inline_credentials
        else "Credentials are not in this file: each is a file under the stack's secrets/ directory."
    )
    return (
        "# Istota configuration, written once by `istota setup` and yours to edit.\n"
        "# Nothing regenerates it. Unknown keys warn at load; a key left out takes\n"
        "# its default. Reference: config/config.example.toml.\n"
        f"# {where}\n\n"
    )


#: The `[meta] source` of a plan the web config editor hands the host.
WEB_SOURCE = "web"

#: The ownership record beside `config.toml`, and the resources it names.
#: `host/istota-stack`'s `PUT_FILES_PY` writes the `secrets` and `admins`
#: entries with its own copy of this logic, since it runs on the host with no
#: istota to import; the format here is the authoritative one.
MANAGED_FILE = "managed.json"
MANAGED_RESOURCES = ("config", "secrets", "admins")
MAX_SOURCE_LENGTH = 64

_BACKUP_STAMP = "%Y%m%dT%H%M%S.%fZ"
_BACKUP_SUFFIX = re.compile(r"\.bak\.\d{8}T\d{6}\.\d{6}Z")


class PlanError(Exception):
    """A plan this version refuses. Nothing has been written.

    `str()` is for the terminal and may quote input. `message` is what a JSON
    result carries: authored text with no submitted value in it, or `None`
    where the raise site cannot promise that. `authored()` sets both at once.
    """

    def __init__(self, text: str, *, message: str | None = None):
        super().__init__(text)
        self.message = message

    @classmethod
    def authored(cls, text: str) -> "PlanError":
        return cls(text, message=text)


@dataclass
class SectionPlan:
    """What applying one section would do."""

    name: str
    changed: bool
    diff: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    write: Callable[[], None] | None = None


#: Problem kinds that refuse a plan, here and in the web's config editor. A
#: loader exception refuses too; `config_editor.check` reports it as `error`.
#: `model` is a model field naming a provider no config has; an unresolvable
#: model of any other shape is `model_unknown`, a warning. `user_id` is a user
#: the document would create under a name catch-all mail needs; one who exists
#: already is `user_address`, a warning.
BLOCKING_KINDS = frozenset({"discarded", "error", "model", "user_id"})


@dataclass
class CheckResult:
    """What loading a `[config]` document reported.

    `problems` are `{"kind", "path", "message"}` entries from
    `config_mapper.collect_problems` or the settings schema. Paths contain
    string keys and integer indices. `error` is a refusal that stopped the
    load, or `None`.
    """

    problems: list[dict] = field(default_factory=list)
    error: str | None = None

    @property
    def discarded(self) -> list[dict]:
        return [problem for problem in self.problems if problem["kind"] == "discarded"]

    @property
    def blocking(self) -> list[dict]:
        return [problem for problem in self.problems if problem["kind"] in BLOCKING_KINDS]

    @property
    def refused(self) -> bool:
        return self.error is not None or bool(self.blocking)

    def as_json(self) -> dict:
        return {"problems": self.problems, "error": self.error}


@dataclass(frozen=True)
class Meta:
    """The plan's `[meta]`, validated: who the plan says owns the config."""

    managed: bool = False
    source: str = "plan"


def _unique_object(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for name, value in pairs:
        if name in result:
            raise ValueError("duplicate JSON object key")
        result[name] = value
    return result


def _refuse_constant(value: str):
    raise ValueError("non-finite JSON number")


def load_plan(path: Path | str, *, stdin=None) -> dict:
    """The plan document: JSON when the file ends in `.json`, TOML otherwise.

    `-` reads the plan from `stdin` (default `sys.stdin`), which has no name to
    go by: a document opening with `{` is JSON, anything else TOML.
    """
    raw: bytes | str
    if str(path) == "-":
        where = "on stdin"
        try:
            raw = (stdin if stdin is not None else sys.stdin).read()
        except (OSError, UnicodeDecodeError):
            raise PlanError.authored(f"cannot read the plan {where}") from None
        is_json = raw.lstrip().startswith("{")
    else:
        path = Path(path)
        where = str(path)
        try:
            raw = path.read_bytes()
        except OSError as exc:
            # strerror is the OS's own text; str(exc) is the fallback for the terminal only.
            reason = f": {exc.strerror}" if exc.strerror else ""
            raise PlanError(
                f"cannot read the plan {where}: {exc.strerror or exc}",
                message=f"cannot read the plan {where}{reason}",
            ) from None
        is_json = path.suffix.lower() == ".json"
    return parse_document(raw, is_json=is_json, where=where)


def parse_document(raw: bytes | str, *, is_json: bool, where: str) -> dict:
    """Parse an already-read document without quoting submitted values in errors."""
    try:
        if is_json:
            document = json.loads(raw, object_pairs_hook=_unique_object, parse_constant=_refuse_constant)
        else:
            document = tomli.loads(raw.decode("utf-8") if isinstance(raw, bytes) else raw)
    except json.JSONDecodeError as exc:
        raise PlanError.authored(f"the plan {where} does not parse: invalid JSON at line {exc.lineno}, column {exc.colno}") from None
    except tomli.TOMLDecodeError as exc:
        # Older Python versions expose TOML locations only in the message.
        # The rest of that message can contain submitted keys and values.
        location = re.search(r"\(at (?:line \d+, column \d+|end of document)\)$", str(exc))
        suffix = " " + location.group() if location else ""
        raise PlanError.authored(f"the plan {where} does not parse: invalid TOML{suffix}") from None
    except UnicodeDecodeError:
        raise PlanError.authored(f"the plan {where} does not parse: invalid UTF-8") from None
    except ValueError:
        raise PlanError.authored(f"the plan {where} does not parse: duplicate object key or non-finite number") from None
    if not isinstance(document, dict):
        raise PlanError.authored(f"the plan {where} is not a table of sections")
    return document


def _check_meta(meta: object) -> Meta:
    if not isinstance(meta, dict):
        raise PlanError.authored("[meta] must be a table")
    version = meta.get("version", PLAN_VERSION)
    if isinstance(version, bool) or not isinstance(version, int):
        raise PlanError.authored("[meta] version must be an integer")
    if version > PLAN_VERSION:
        advice = f"this istota reads version {PLAN_VERSION}. Apply it with the release it was written for."
        raise PlanError(
            f"the plan is format version {version}; {advice}",
            message=f"the plan's format version is newer than this istota reads; {advice}",
        )
    managed = meta.get("managed", False)
    if not isinstance(managed, bool):
        raise PlanError.authored("[meta] managed must be true or false")
    source = meta.get("source", "plan")
    if not isinstance(source, str) or len(source) > MAX_SOURCE_LENGTH:
        raise PlanError.authored(f"[meta] source must be a string of at most {MAX_SOURCE_LENGTH} characters")
    # The config editor's request id, which the host records; apply only
    # checks its type.
    request = meta.get("request")
    if request is not None and (isinstance(request, bool) or not isinstance(request, int)):
        raise PlanError.authored("[meta] request must be an integer")
    return Meta(managed=managed, source=source)


def _find_null(value: object, where: str) -> str | None:
    if value is None:
        return where
    if isinstance(value, dict):
        for key, item in value.items():
            found = _find_null(item, f"{where}.{key}")
            if found:
                return found
    if isinstance(value, list):
        for index, item in enumerate(value):
            found = _find_null(item, f"{where}[{index}]")
            if found:
                return found
    return None


def _stored_user_ids(db_path: Path) -> set[str] | None:
    """The users in the database, or None when it cannot be read from here."""
    try:
        with closing(connect_read_only(db_path)) as conn:
            return {row[0] for row in conn.execute("SELECT user_id FROM user_profiles")}
    except (sqlite3.Error, OSError):
        return None


def _shared_address_problem(config, users: set[str]) -> list[dict]:
    """A shared address that is a stored user's ID or an alias, which the
    loader would drop. Refused here, before it is written."""
    from istota.mail.aliases import is_alias_local_part

    name = config.email.shared_address
    if not name:
        return []
    if any(user_id.lower() == name for user_id in users):
        holder = "a user's ID"
    elif is_alias_local_part(config.db_path, name, config.email.bot_domain):
        holder = "an alias of a user's"
    else:
        return []
    return [{
        "kind": "discarded", "path": ["email", "shared_address"],
        "message": f"[email] shared_address={name} is {holder}; there would be no shared address",
    }]


def _user_address_problems(config, declared: Iterable[str]) -> list[dict]:
    """Users who cannot have the address their id gives them, and a shared
    address that is somebody's.

    `declared` are the plan's own. One the database does not hold would be
    created by it; without the database, nobody can be told from a new user,
    and naming them is all there is to do.
    """
    from istota.mail.ownership import taken_user_ids_warning, user_id_refusal

    if not (config.email.catchall_domain or config.email.shared_address):
        return []
    declared = {*config.users, *declared}
    stored = _stored_user_ids(config.db_path)
    created = set() if stored is None else declared - stored
    problems = [
        {"kind": "user_id", "path": ["users", user_id], "message": refusal}
        for user_id in sorted(created)
        if (refusal := user_id_refusal(config.email, user_id))
    ]
    problems += _shared_address_problem(config, (declared | (stored or set())) - created)
    warning = taken_user_ids_warning(config.email, (declared | (stored or set())) - created)
    if warning:
        problems.append({
            "kind": "user_address", "path": ["email", "catchall_domain"], "message": warning,
        })
    return problems


def collect(document: object, users: Iterable[str] = ()) -> CheckResult:
    """Load `document` as `config.toml` and return what the loader reported.

    The scratch TOML retains the proposed paths. Database overlays, imports
    and seeding are disabled while a plan is only being considered. `users` are
    those the rest of the plan declares.
    """
    from istota.config import load_config
    from istota.config_mapper import collect_problems

    if not isinstance(document, dict):
        return CheckResult(error="[config] must be a table holding config.toml")
    null = _find_null(document, "config")
    if null:
        return CheckResult(error=f"{null} is null; TOML has no null. Leave the key out for its default.")
    with tempfile.TemporaryDirectory(prefix="istota-apply-") as scratch:
        path = Path(scratch) / "config.toml"
        try:
            path.write_text(toml_write.dumps(document), encoding="utf-8")
        except toml_write.TomlWriteError as exc:
            return CheckResult(error=f"[config]: {exc}")
        error = None
        config = None
        with collect_problems() as problems:
            try:
                config = load_config(path, apply_db_overlays=False)
            except Exception:  # noqa: BLE001 - loader exceptions may contain credentials
                error = "[config] does not load: invalid configuration"
    scratch_name = str(path)
    reported = [
        {
            "kind": problem["kind"],
            "path": list(problem["path"]),
            "message": problem["message"].replace(scratch_name, "the plan's [config]"),
        }
        for problem in problems
    ]
    if config is not None:
        from istota.config_editor.models import model_problems

        reported += model_problems(document, config)
        reported += _user_address_problems(config, users)
    if error is not None:
        error = error.replace(scratch_name, "the plan's [config]")
    return CheckResult(problems=reported, error=error)


def validate_config(document: dict) -> list[str]:
    """Load `document` as `config.toml` and return its warnings.

    Raises `PlanError` for a value the loader would discard (a `discarded`
    problem) or refuses outright.
    """
    result = collect(document)
    if result.error is not None:
        # collect() authors every error: key paths and type names, never a value.
        raise PlanError.authored(result.error)
    if result.blocking:
        # The loader's messages quote the value; the JSON message names the keys instead.
        keys = ", ".join(".".join(str(part) for part in problem["path"]) for problem in result.blocking)
        raise PlanError(
            "[config] has values the loader would discard or cannot use: "
            + "; ".join(problem["message"] for problem in result.blocking),
            message=f"[config] has values the loader would discard or cannot use at {keys}",
        )
    return [problem["message"] for problem in result.problems]


def render_config(document: dict, *, header: str) -> str:
    return header + toml_write.dumps(document)


def _first_header_line(text: str) -> str:
    """The first line of a header istota wrote, as a header of its own."""
    first = text.split("\n", 1)[0].rstrip()
    return f"{first}\n\n" if first.startswith("# Istota configuration, ") else ""


def without_own_header(text: str) -> str:
    """`text` without the header istota itself put at its top, whole or cut to
    its first line. A comment an operator added under one stays."""
    headers = (
        CONFIG_HEADER, WEB_CONFIG_HEADER, IMPORTED_CONFIG_HEADER,
        setup_config_header(inline_credentials=False), setup_config_header(inline_credentials=True),
    )
    for header in headers:
        for own in (header, _first_header_line(header)):
            if text.startswith(own):
                return text[len(own):]
    return text


def config_header(source: str) -> str:
    """The header for a config whose plan's `[meta] source` is `source`."""
    return WEB_CONFIG_HEADER if source == WEB_SOURCE else CONFIG_HEADER


def _parsed_or_empty(text: str) -> dict:
    """The current file as a document; one that does not parse diffs as empty."""
    try:
        return tomli.loads(text)
    except tomli.TOMLDecodeError:
        return {}


def current_document(config_path: Path) -> dict:
    """`config_path` as a document; empty when it is missing or does not parse."""
    try:
        return _parsed_or_empty(config_path.read_text(encoding="utf-8"))
    except (FileNotFoundError, UnicodeDecodeError):
        return {}


def _same_document(current_text: str, document: dict) -> bool:
    try:
        return tomli.loads(current_text) == document
    except tomli.TOMLDecodeError:
        return False


def write_private(path: Path, text: str | bytes) -> None:
    """Replace `path` with `text`, 0600, through a temporary file and a rename.

    A config can hold credentials, and a reader must never see half a file.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    data = text if isinstance(text, bytes) else text.encode("utf-8")
    write_bytes_atomic(path, data, mode=0o600, fsync=True)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def read_managed(config_dir: Path, *, fail_closed: bool = False) -> dict:
    """The ownership record in `config_dir`; a missing one is empty.

    A file that exists but cannot be read or parsed is empty too, which lets
    the writers repair it, unless `fail_closed`: then every resource reads as
    managed, source `"unreadable"`. The config editor's view asks for that, so
    a damaged marker never hands a managed resource to the web.
    """
    path = config_dir / MANAGED_FILE
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        document = None
    if isinstance(document, dict):
        return document
    if not fail_closed:
        return {}
    return {resource: {"managed": True, "source": "unreadable"} for resource in MANAGED_RESOURCES}


def _entry_is(entry: object, managed: bool, source: str) -> bool:
    return isinstance(entry, dict) and entry.get("managed") is managed and entry.get("source") == source


def managed_differs(config_dir: Path, resource: str, managed: bool, source: str) -> bool:
    return not _entry_is(read_managed(config_dir).get(resource), managed, source)


def write_managed(config_dir: Path, entries: dict[str, tuple[bool, str]]) -> bool:
    """Record `entries` (resource to `(managed, source)`) in the ownership record.

    Entries for other resources are kept, and one that already says the same
    keeps its timestamp. Returns whether the file was written.
    """
    current = read_managed(config_dir)
    updated = dict(current)
    stamp = _utc_now().strftime("%Y-%m-%dT%H:%M:%SZ")
    for resource, (managed, source) in entries.items():
        if resource not in MANAGED_RESOURCES:
            raise ValueError(f"{resource!r} is not a resource {MANAGED_FILE} records")
        if _entry_is(current.get(resource), managed, source):
            continue
        updated[resource] = {"managed": managed, "source": source, "at": stamp}
    if updated == current:
        return False
    write_private(config_dir / MANAGED_FILE, json.dumps(updated, indent=2, sort_keys=True) + "\n")
    return True


def _keep_newest_backups(config_path: Path, keep: int) -> None:
    for stale in _backups_of(config_path)[:-keep]:
        stale.unlink(missing_ok=True)


def scrub_moved_credentials(copy: Path, environ=None) -> bool:
    """Remove from a copy of `config.toml` every credential whose secret file
    holds a value; True when the copy was rewritten.

    The file wins over an inline value, so the inline copy is never read while
    the file is set and a rollback to the scrubbed copy loads the same
    credential (ISSUE-769). A copy that does not parse is left as it is. The
    rewrite keeps the header's first line, which says who wrote the file; every
    other comment goes, since one can hold an old credential, and so does the
    key order.
    """
    try:
        data = copy.read_bytes()
    except OSError:
        return False
    scrubbed = scrubbed_config(data, environ)
    if scrubbed is None:
        return False
    write_private(copy, scrubbed)
    return True


def scrubbed_config(data: bytes, environ=None) -> bytes | None:
    """`data`, a `config.toml`, rendered without every credential whose secret
    file holds a value; None when it holds none or does not parse. The bytes
    half of `scrub_moved_credentials`, for a copy that is stored encrypted."""
    from istota.config_editor.edits import _unset_everywhere, inline_file_credentials

    environ = os.environ if environ is None else environ
    try:
        text = data.decode("utf-8")
        document = tomli.loads(text)
    except (UnicodeDecodeError, tomli.TOMLDecodeError):
        return None
    moved = [
        path for path, name in inline_file_credentials(document)
        if _overrides_inline(name, environ.get(name.upper(), ""))
    ]
    if not moved:
        return None
    for path in moved:
        _unset_everywhere(document, path)
    return render_config(document, header=_first_header_line(text)).encode("utf-8")


def newest_credential_move(environ=None, secrets_dir: Path | None = None) -> float | None:
    """When the newest credential a scrub would remove reached its secret file:
    the latest mtime among the files whose value the loader takes over an
    inline one. None when no credential has moved, so no copy of `config.toml`
    has anything to scrub. `math.inf` when one has and its file cannot be
    dated (the value reached the environment some other way), which a caller
    reads as: any copy may hold it.

    The files are the stack's secret directory's (`deployment_secrets_dir`),
    the ones `istota-secrets` exported into this environment.
    """
    from istota.config_editor import schema
    from istota.config_editor.backup import deployment_secrets_dir

    environ = os.environ if environ is None else environ
    directory = deployment_secrets_dir(environ) if secrets_dir is None else secrets_dir
    newest = None
    for name in set(schema.file_credentials().values()):
        if not _overrides_inline(name, environ.get(name.upper(), "")):
            continue
        try:
            mtime = os.stat(directory / name).st_mtime
        except (OSError, ValueError):
            return math.inf
        newest = mtime if newest is None else max(newest, mtime)
    return newest


def _overrides_inline(name: str, raw: str) -> bool:
    """Whether the loader takes this variable over the inline value."""
    from istota.config import parse_native_extra_headers

    if not raw.strip():
        return False
    if name.endswith("_extra_headers"):
        # The loader keeps the inline table when the variable does not parse.
        return parse_native_extra_headers(raw) is not None
    return True


def _backups_of(config_path: Path) -> list[Path]:
    prefix = config_path.name
    return sorted(
        candidate for candidate in config_path.parent.iterdir()
        if candidate.name.startswith(prefix)
        and _BACKUP_SUFFIX.fullmatch(candidate.name[len(prefix):])
    )


def _scrub_backups(config_path: Path) -> None:
    from istota.maintenance.workspace_localize import PRE_LOCALIZE_SUFFIX

    copies = _backups_of(config_path)
    pre_localize = config_path.with_name(config_path.name + PRE_LOCALIZE_SUFFIX)
    if pre_localize.is_file() and not pre_localize.is_symlink():
        copies.append(pre_localize)
    for copy in copies:
        try:
            scrub_moved_credentials(copy)
        except OSError as exc:
            # The new config is already written; a copy left as it was is not a failed apply.
            print(f"warning: could not remove moved credentials from {copy.name}: {exc.strerror}",
                  file=sys.stderr)


def write_config_with_backup(
    config_path: Path, new_text: str, backup: int | None, *, scrub: bool = True,
) -> None:
    """Replace `config_path`, keeping the newest `backup` copies of the old file.

    `scrub` removes a moved credential from every copy (ISSUE-769), which is
    only right where the environment holds what the secret files hold; setup
    reads its answers from the same variables, so it passes False.
    """
    if backup and config_path.exists():
        # Bytes, so the backup is the file as it was, line endings included.
        previous = config_path.read_bytes()
        stamp = _utc_now().strftime(_BACKUP_STAMP)
        write_private(config_path.with_name(f"{config_path.name}.bak.{stamp}"), previous)
    write_private(config_path, new_text)
    if backup:
        _keep_newest_backups(config_path, backup)
    if scrub:
        # An apply without --backup still scrubs the copies earlier applies left.
        _scrub_backups(config_path)


def plan_config(
    document: object, config_path: Path, *, backup: int | None = None, header: str | None = None,
) -> SectionPlan:
    """Plan replacing `config_path` with `document`.

    Without a `header` the file keeps the first line of its own: setup edits a
    key or two in a file somebody else wrote, which does not make it a plan's.
    """
    if not isinstance(document, dict):
        raise PlanError.authored("[config] must be a table holding config.toml")
    warnings = validate_config(document)
    current = config_path.read_text(encoding="utf-8") if config_path.exists() else ""
    if _same_document(current, document):
        return SectionPlan("config", changed=False, warnings=warnings)
    if header is None:
        header = _first_header_line(current)
    new_text = render_config(document, header=header)
    diff = diff_documents(
        _parsed_or_empty(current), document,
        fromfile=f"a/{config_path.name}", tofile=f"b/{config_path.name}",
    )
    return SectionPlan(
        "config", changed=True, diff=diff, warnings=warnings,
        write=lambda: write_config_with_backup(config_path, new_text, backup),
    )


def load_input(path, *, input_format="plan", stdin=None):
    """Load the plan and any embedded private role sidecar through one parser."""
    from istota.settings_plan.schema import Sidecar, parse_sidecar

    if input_format == "plan":
        return load_plan(path, stdin=stdin), Sidecar()
    if input_format != "role-vars":
        raise PlanError.authored("unsupported input format")
    from istota.settings_plan.role_input import convert_role_input
    from istota.settings_plan.secrets import read_private_document

    document = (load_plan(path, stdin=stdin) if str(path) == "-" else
                read_private_document(path, field="role_vars", option="role-vars input"))
    plan, sidecar = convert_role_input(document)
    return plan, parse_sidecar(sidecar)


def check(plan_path: Path | str, *, as_json: bool, out, err, stdin=None, patches=None, input_format="plan") -> int:
    """Validate a plan without reading or writing any config. 0 valid, 1 refused.

    With `as_json`, prints `{"problems": [...], "error": str | null}` and
    nothing else, whatever the outcome; a plan that does not parse is an
    `error` there.
    """
    from istota.settings_plan.schema import SchemaError, parse_plan

    try:
        from istota.settings_plan.paths import patch_document

        document, _ = load_input(plan_path, input_format=input_format, stdin=stdin)
        document, patch_warnings = patch_document(document, patches)
        plan = parse_plan(document)
    except SchemaError as exc:
        result = CheckResult(problems=[exc.problem])
    except PlanError as exc:
        error = str(exc)
        if as_json:
            error = exc.message if exc.message is not None else "the plan is refused"
        result = CheckResult(error=error)
    else:
        result = collect(plan.config, plan.users or ()) if plan.config is not None else CheckResult()
        for warning in patch_warnings:
            err(f"istota apply: warning: {warning}")
    if as_json:
        out(json.dumps(result.as_json()))
        return EXIT_ERROR if result.refused else EXIT_UNCHANGED
    for problem in result.problems:
        err(f"istota apply: {problem['kind']}: {problem['path']}: {problem['message']}")
    if result.error is not None:
        err(f"istota apply: {result.error}")
    if result.refused:
        err("istota apply: the plan would be refused.")
        return EXIT_ERROR
    out("The plan is valid.")
    return EXIT_UNCHANGED


def run(
    plan_path: Path | str, config_path: Path, *, dry_run: bool, out, err,
    backup: int | None = None, stdin=None, output_format: str = "text",
    users: list[str] | None = None, continue_on_error: bool = False,
    prune: bool = False, prune_secrets: bool = False,
    secrets_file: Path | str | None = None, patches: list[str] | None = None,
    input_format: str = "plan", actor: str | None = None,
) -> int:
    """Plan every section, print, and write unless `dry_run`. Returns the exit code."""
    from istota.settings_plan import engine
    from istota.settings_plan.report import render_text, result_document
    from istota.settings_plan.schema import SchemaError, parse_plan

    options = engine.Options(dry_run, continue_on_error, users, prune, prune_secrets, actor)
    context = engine.Context(config_path, options=options, backup=backup)
    try:
        from istota.settings_plan.paths import patch_document

        document, context.sidecar = load_input(plan_path, input_format=input_format, stdin=stdin)
        document, patch_warnings = patch_document(document, patches)
        context.warnings.extend(patch_warnings)
        plan = parse_plan(document)
        if secrets_file is not None:
            from istota.settings_plan.secrets import read_sidecar

            if context.sidecar.users or context.sidecar.config:
                raise PlanError.authored("use either embedded role credentials or --secrets-file, not both")
            context.sidecar = read_sidecar(secrets_file)
        with engine.apply_lock(config_path):
            operations = engine.build_plan(plan, context, options)
            if output_format == "text":
                for line in render_text(engine.ApplyResult(operations, dry_run=True)):
                    out(line)
            result = engine.execute_plan(operations, context)
    except (PlanError, engine.ExecutionError, OSError) as exc:
        path = exc.problem["path"] if isinstance(exc, SchemaError) else []
        code = "validation_error"
        if isinstance(exc, engine.ExecutionError):
            code, path = exc.code, exc.path
        elif isinstance(exc, OSError):
            code = "io_error"
        error = {"code": code, "path": path}
        if isinstance(exc, PlanError) and exc.message is not None:
            # Authored and value-free by PlanError's contract; str() may quote input.
            error["message"] = exc.message
        result = engine.ApplyResult(dry_run=dry_run, errors=[error])
        if output_format == "text":
            message = str(exc) if isinstance(exc, PlanError) else code
            where = f"[{path[0]}] " if path else ""
            err(f"istota apply: {where}{message}")
            err("istota apply: nothing was written.")
        else:
            out(json.dumps(result_document(result)))
        return result.exit_code

    if output_format == "json":
        out(json.dumps(result_document(result)))
        return result.exit_code
    for warning in result.warnings:
        err(f"istota apply: warning: {warning}")
    changed = list(dict.fromkeys(op.section for op in result.operations if op.status in ("planned", "applied")))
    if result.errors:
        for error in result.errors:
            err(f"istota apply: {error['code']}: {error['path']}")
        for op in result.operations:
            out(f"{op.status}: {op.section} {op.user or ''} {op.identity}".strip())
        if result.partial:
            err("istota apply: partially applied; completed changes remain. Rerun to complete the plan.")
            if result.restart_required:
                err("istota apply: committed changes require a restart after completion.")
        return result.exit_code
    if dry_run:
        if changed:
            out(f"Would change: {', '.join(changed)} (--dry-run, nothing written).")
        else:
            out("Would update: management marker (--dry-run, nothing written)." if context.marker_pending else "No changes.")
        return result.exit_code
    if result.changed:
        out(f"Changed: {', '.join(changed)}.")
    if context.marker_updated:
        out("Updated: management marker." if changed else "Updated: management marker; config.toml is unchanged.")
    if not changed and not context.marker_updated:
        out("No changes.")
    return result.exit_code
