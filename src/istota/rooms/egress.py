"""What an owner approved for a task's network reach, and what it tried and could not do.

`rooms.scopes.reach_for_task` reads this once per task to fill `Reach.egress_hosts`.
A subject is what a grant hangs on: a cron job, an assignment or a user's own chats.
A personal briefing and a TASKS.md line have none, so they get nothing granted and
record no refusal. A row in `egress_grants` means approved, and there is no pending or
denied state. `egress_refused` is a list of things the owner may want to add, and
grants nothing.

**Only an authenticated person writes a grant.** `add_grant`'s callers are the web
route, the operator CLI and the one-time seed; no skill CLI and no deferred handler
imports this module (`tests/test_egress_grants.py`). CRON.md and prompt files are
model-writable, so `open:` and `public:` name a digest of the job's exact text, and
a row whose text has moved no longer matches.

An endpoint grant (`host:port`, IP literals included) reaches a private address or a
port other than 443, so it takes effect only where the operator has already allowed
that endpoint (`operator_endpoints`). The owner's grant narrows that decision to one
job, and text a model wrote cannot name a LAN target into existence.

A `credential:` entry is one stored credential for one assignment, or for one job
without a room (#1391). It names no value, `approve_credential` is its only writer, and
only the signed-in page calls that. A job's names the digest too.

A user's own chats (`CHAT_SUBJECT`) are the one subject its user may not approve for:
an admin does, through `approve_chat_host`. `subject_exists` and `add_grant` do not know
the subject, which is what keeps the user's own routes and the CLI from granting on it.

No `istota.db` import at load: `db._migrate_egress_seed_open` calls in here, and the
module sits below it. The chat card's read takes `db.is_private_room_of` at call time.
"""

from __future__ import annotations

import difflib
import hashlib
import ipaddress
import json
import logging
import re
import sqlite3
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING

from istota.credentials.names import VAULT_NAME_RE
from istota.lib.date_parse import iso_utc
from istota.lib.visible_text import visible_line, visible_text
from istota.sandbox.net_guard import normal_host

if TYPE_CHECKING:
    from istota import db

logger = logging.getLogger(__name__)

#: `assignments.wakes.SOURCE_TYPE`, which imports the database layer this module
#: sits below. `tests/test_egress_reach.py` uses the real name.
_ASSIGNMENT_SOURCE_TYPE = "assignment"

#: What a job occurrence copies from its row, and so what it can be compared on.
TASK_TEXT_COLUMNS = ("prompt", "command", "skill", "skill_args")
#: The publish target sends a job's answer into other users' briefings, so an
#: approval covers it, and a limited task can write it into CRON.md. `send_mail` is
#: what the `mail` approval is of, so a model's edit of it drops that approval. The
#: `precheck` runs in the job's sandbox and decides what its prompt reads. Turning
#: `mail_posture` off is the change that widens what a stranger's mail can reach.
DIGEST_COLUMNS = (
    *TASK_TEXT_COLUMNS, "publish_shared_kv", "publish_shared_kv_trusted", "send_mail",
    "precheck", "mail_posture",
)
#: CRON.md's `send_mail`: a job's mail is held for its owner, or, once its owner has
#: approved `mail:<digest>`, follows their Sending mail setting while it runs limited.
SEND_MAIL_HELD = "held"
SEND_MAIL_POLICY = "policy"
SEND_MAIL_VALUES = (SEND_MAIL_HELD, SEND_MAIL_POLICY)
#: Digest columns added after approvals were granted on the digest. At its default
#: such a column adds nothing, so a job that never set it keeps the digest its
#: approvals name; otherwise it adds its name too, so two of them cannot trade text.
_LATER_DIGEST_COLUMNS = frozenset({"send_mail", "precheck", "mail_posture"})
_JOB_ROW_COLUMNS = (
    "id, name, cron_expression, timezone, reach, once, egress_request, enabled, "
    "auto_disabled_at, file_error, conversation_token, " + ", ".join(DIGEST_COLUMNS)
)
JOB_RUNNING = "running"
JOB_DISABLED = "disabled"
JOB_SUSPENDED = "suspended"
#: Its CRON.md entry does not load, so the row is kept and does not run (#1387).
JOB_UNREADABLE = "unreadable"
#: `link` is the one-use page a job's declared requests are approved from (#1336), and
#: `admin` an admin's decision about a user's own chats.
DECIDERS = frozenset({"web", "cli", "migration", "link", "admin"})
#: What the hosts an admin approved for a user's own chat turns hang on. It has no colon,
#: so it is never a job's or an assignment's.
CHAT_SUBJECT = "chat"
POSTURE_PUBLIC = "public"
REACH_LIMITED = "limited"
REACH_FULL = "full"
#: What the `reach` column holds for a job whose file states none.
REACH_UNSTATED = "private"
#: The request a `reach` makes of its owner, as an `egress_refused` entry.
REACH_REQUESTS = {POSTURE_PUBLIC: "public", REACH_FULL: "open"}
#: What each of a job's states is written as in CRON.md.
ACCESS_REACH = {REACH_LIMITED: REACH_LIMITED, POSTURE_PUBLIC: POSTURE_PUBLIC, "open": REACH_FULL}
POSTURE_PRIVATE = "private"
#: The job requests that choose its access. One answer per job: `set_job_access`.
ACCESS_REQUESTS = ("open", "public")
#: The request that its mail follow the owner's setting while it runs limited. Apart
#: from access, which a choice of access leaves alone: a job with open egress already
#: follows the setting, and one taken back to limited keeps what was approved.
MAIL_REQUEST = "mail"
#: Who filed a refusal row first: the CRON.md sync, from what the file declares, or a
#: seam that refused the job while it ran, where a page may have chosen the name.
ORIGIN_DECLARED = "declared"
ORIGIN_RUNTIME = "runtime"
#: Refusal entries that ask for a decision about a job's exact text, rather than name
#: a host: every one is a `<kind>:<digest>` grant that an edit of the text drops.
JOB_REQUESTS = (*ACCESS_REQUESTS, MAIL_REQUEST)
#: One stored credential. The request row and CRON.md say `credential:<name>`, a job's
#: grant `credential:<digest>:<name>`. Out of `JOB_REQUESTS`, whose requests name no value.
CREDENTIAL = "credential"
_CREDENTIAL_PREFIX = f"{CREDENTIAL}:"
#: Why a job can hold no credential approval, for its owner.
CREDENTIAL_BARS = {
    "room": "This job has a room, so it uses each credential's own access. Change that in Settings, Credentials.",
    "public": "A public job gets none of your credentials.",
    "mail": "This job answers mail from other people, so it gets none of your credentials.",
    "skill": "This job runs one skill command, which uses no stored credential.",
    "module": "A module's job uses no stored credential.",
}
#: The entry kinds that name where a task may connect.
HOST_KINDS = ("host", "endpoint")
#: Skills that reach past anything a host list bounds: the browser and the devbox send
#: wherever a page or a command says. `UNBOUNDED_SKILLS` in `web/.../settings/jobState.ts`
#: is the page's copy; `tests/test_job_approval_link_page.py` holds the two equal.
UNBOUNDED_SKILLS = ("browse", "devbox")
#: `credential_bindings.source` values a person writes. A task's `new` is `generated`.
_PERSON_WRITTEN_SOURCES = frozenset({"vault", "local"})
#: A binding `forge_accounts` keeps for a Git account the user connected.
_GIT_ACCOUNT_SOURCE = "config"
#: `local.create`'s `system_prefix`: a `local` row whose URL came from a share's sender.
_SENDER_WRITTEN_PREFIX = "ocm_share_"
_HTTPS_PORT = 443
_MAX_PORT = 65535
MODULE_JOB_PREFIX = "_module."
MAX_REFUSED_PER_SUBJECT = 20
#: Credential requests a run filed, which it names freely. Fewer than the table's cap, so
#: they can never leave no room for a host.
MAX_RUNTIME_CREDENTIALS = 8
#: What a job's `egress` may list. Room is left for every job request: at the table's
#: cap, a declared row and a `public` row would evict each other on every sync.
MAX_DECLARED = MAX_REFUSED_PER_SUBJECT - len(JOB_REQUESTS)
#: `egress-refused.jsonl` channels whose entry is a name somebody else can choose.
HOST_CHANNELS = frozenset({"web_fetch", "connect"})
_MAX_HOST_CHARS = 253
#: A job's text is model-writable and the page compares it on every read.
_MAX_COMPARED_CHARS = 100_000
_MAX_COMPARED_LINES = 2_000
#: The text fields `describe_subject` shows, all digested, in the order `istota egress list` prints them.
SHOWN_COLUMNS = (
    "prompt", "command", "skill", "skill_args", "publish_shared_kv", "send_mail", "precheck",
    "mail_posture",
)

_LABEL_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_SKILL_RE = re.compile(r"[a-z0-9_-]{1,64}")
_DIGEST_RE = re.compile(r"[0-9a-f]{64}")
_NUMERIC_LABEL_RE = re.compile(r"[0-9]+|0x[0-9a-f]*")
_PORT_RE = re.compile(r"[0-9]{1,5}")


class EntryRefused(ValueError):
    """An entry, subject or decider no grant may hold. The text is for the person."""


class StaleJob(EntryRefused):
    """The job's text is not the text the person was shown."""


class RequestsChanged(EntryRefused):
    """The job's declared requests are not the set the person was shown."""


@dataclass(frozen=True)
class Entry:
    kind: str  # 'host' | 'endpoint' | 'skill' | 'public' | 'open' | 'mail' | 'credential'
    value: str

    @property
    def text(self) -> str:
        return self.value if self.kind in HOST_KINDS else f"{self.kind}:{self.value}"


def parse_entry(text: object) -> Entry:
    """One grant entry in its normal form, or `EntryRefused`.

    Hosts are exact: at least two labels, no scheme, path or wildcard. So a grant can
    never cover a subdomain, which is an exfiltration channel of its own, and no
    public-suffix list is needed. An IP literal or a port other than 443 makes it an
    endpoint, `host:port`, and an address always states its port.
    """
    if not isinstance(text, str):
        raise EntryRefused("An entry must be text.")
    stripped = text.strip()
    if not stripped:
        raise EntryRefused("An entry cannot be empty.")
    if stripped.startswith("skill:"):
        name = stripped[len("skill:"):]
        if not _SKILL_RE.fullmatch(name):
            raise EntryRefused("A skill entry is skill:<name>, in lowercase.")
        return Entry("skill", name)
    if stripped.startswith(_CREDENTIAL_PREFIX):
        value = stripped[len(_CREDENTIAL_PREFIX):]
        digest, colon, name = value.rpartition(":")
        if (colon and not _DIGEST_RE.fullmatch(digest)) or not VAULT_NAME_RE.fullmatch(name):
            raise EntryRefused("A credential entry is credential:<name>, in lowercase.")
        return Entry(CREDENTIAL, value)
    for kind in JOB_REQUESTS:
        if stripped.startswith(f"{kind}:"):
            digest = stripped[len(kind) + 1:]
            if not _DIGEST_RE.fullmatch(digest):
                raise EntryRefused(f"An {kind} entry names the digest of a job's text.")
            return Entry(kind, digest)
    return _host_entry(stripped.lower())


def _host_entry(text: str) -> Entry:
    host, colon, port = text.rpartition(":")
    if not colon or _is_address(text) or not _PORT_RE.fullmatch(port):
        return Entry("host", _normal_host(text))
    number = int(port)
    if not 1 <= number <= _MAX_PORT:
        raise EntryRefused("A port is a number from 1 to 65535.")
    address = _normal_address(host)
    if address is not None:
        return Entry("endpoint", f"{address}:{number}")
    name = _normal_host(host)
    return Entry("host", name) if number == _HTTPS_PORT else Entry("endpoint", f"{name}:{number}")


def _is_address(text: str) -> bool:
    try:
        ipaddress.ip_address(text.strip("[]"))
    except ValueError:
        return False
    return True


def names_address(text: str) -> bool:
    """Whether a host as somebody typed it is an address, with or without a port."""
    return _is_address(text) or _is_address(text.rpartition(":")[0])


def _normal_address(host: str) -> str | None:
    """An endpoint's IP literal in one spelling, bracketed for IPv6, or None for a name.

    The proxy connects from the daemon's network, so no grant names its loopback, and
    none names a link-local address, which is where a cloud's metadata service is.
    """
    bracketed = host.startswith("[") and host.endswith("]")
    if not bracketed and ("[" in host or "]" in host):
        raise EntryRefused("An IPv6 address goes in brackets, such as [fd00::1]:8080.")
    try:
        address = ipaddress.IPv6Address(host[1:-1]) if bracketed else ipaddress.IPv4Address(host)
    except ValueError:
        if bracketed:
            raise EntryRefused("An IPv6 address goes in brackets, such as [fd00::1]:8080.") from None
        return None
    if (
        address.is_loopback or address.is_link_local or address.is_multicast
        or address.is_unspecified or address.is_reserved
        or getattr(address, "ipv4_mapped", None) is not None
        or getattr(address, "scope_id", None) is not None
    ):
        raise EntryRefused("A grant cannot name that address.")
    return f"[{address}]" if bracketed else str(address)


def _normal_host(text: str, *, label: re.Pattern[str] = _LABEL_RE) -> str:
    host = text
    if len(host) > _MAX_HOST_CHARS:
        raise EntryRefused("That host name is too long.")
    if _is_address(host):
        raise EntryRefused("An address needs a port, such as 192.168.1.10:8080.")
    labels = host.split(".")
    if len(labels) < 2:
        raise EntryRefused("A host needs at least two labels, such as example.com.")
    if not all(label.fullmatch(part) for part in labels):
        raise EntryRefused(
            "A host is an exact name with no scheme, path or wildcard, such as "
            "news.example.com."
        )
    # A resolver reads a name ending in a number as an address: 127.1, 0x7f.0.0.1.
    if _NUMERIC_LABEL_RE.fullmatch(labels[-1]):
        raise EntryRefused("A host is a name, not an IP address.")
    return host


def job_digest(row: "Mapping | sqlite3.Row") -> str:
    """The sha256 of what a job dispatches and where its answer is published,
    length-prefixed so text cannot move between fields. A schedule, model or delivery
    edit does not change it.

    NULL and empty read the same: an older row can hold `''` where the sync writes
    NULL, and reading that as an edit would drop a seeded approval on the first tick.
    """
    return _digest_over(row, DIGEST_COLUMNS)


def _digest_over(row: "Mapping | sqlite3.Row", columns: tuple[str, ...]) -> str:
    digest = hashlib.sha256()
    for column in columns:
        data = _column_text(column, _column_value(row, column)).encode("utf-8", "surrogatepass")
        if column in _LATER_DIGEST_COLUMNS:
            if not data:
                continue
            digest.update(f"{column}=".encode())
        digest.update(f"{len(data)}:".encode())
        digest.update(data)
    return digest.hexdigest()


def _column_value(row: "Mapping | sqlite3.Row", column: str) -> object:
    """A later column may be missing from a mapping written before it, which reads
    as its default."""
    if column not in _LATER_DIGEST_COLUMNS:
        return row[column]
    try:
        return row[column]
    except (KeyError, IndexError):
        return None


def _column_text(column: str, value: object) -> str:
    if column == "publish_shared_kv_trusted":
        # A bool in the file, 0 or 1 in the row, and only its truth means anything.
        return "1" if value else ""
    if column == "send_mail":
        return "" if value in (None, "", SEND_MAIL_HELD) else str(value)
    return "" if value is None else str(value)


def job_text_changes(approved: Mapping, current: "Mapping | sqlite3.Row") -> list[dict] | None:
    """What moved between an approved text and the job's, per digest column, as unified
    diff lines without the file headers. None where it is too long to compare here.

    Split on `\\n` alone: `splitlines` also breaks on `\\r` and `\\u2028` and drops a final
    newline, so text whose digest moved could read as no change at all.
    """
    pairs = [
        (
            column,
            _column_text(column, approved.get(column)),
            _column_text(column, _column_value(current, column)),
        )
        for column in DIGEST_COLUMNS
    ]
    if (
        sum(len(before) + len(after) for _, before, after in pairs) > _MAX_COMPARED_CHARS
        or sum(before.count("\n") + after.count("\n") for _, before, after in pairs) > _MAX_COMPARED_LINES
    ):
        return None
    changes = []
    for column, before, after in pairs:
        if before == after:
            continue
        diff = difflib.unified_diff(before.split("\n"), after.split("\n"), n=2, lineterm="")
        changes.append({"field": column, "lines": [visible_line(line) for line in list(diff)[2:]]})
    return changes


def cron_subject(job_name: str) -> str:
    return f"cron:{job_name}"


def job_row(conn: sqlite3.Connection, task: "db.Task") -> sqlite3.Row | None:
    """The user's own job row behind a scheduled task, or None."""
    if task.source_type != "scheduled" or task.scheduled_job_id is None:
        return None
    return conn.execute(
        f"SELECT {_JOB_ROW_COLUMNS} FROM scheduled_jobs WHERE id = ? AND user_id = ?",
        (task.scheduled_job_id, task.user_id),
    ).fetchone()


def subject_for(conn: sqlite3.Connection, root: "db.Task") -> str | None:
    """What grants hang on for this root task, or None where nothing can."""
    if root.source_type == "scheduled":
        row = job_row(conn, root)
        return cron_subject(row["name"]) if row is not None else None
    if root.source_type == _ASSIGNMENT_SOURCE_TYPE:
        return f"assignment:{root.assignment_id}" if root.assignment_id is not None else None
    return None


def _valid_subject(subject: object) -> bool:
    """Whether a user may decide about this subject. `CHAT_SUBJECT` is not one."""
    if not isinstance(subject, str):
        return False
    kind, _, rest = subject.partition(":")
    if kind == "assignment":
        return rest.isascii() and rest.isdigit()
    return kind == "cron" and bool(rest)


def grants_for(conn: sqlite3.Connection, user_id: str, subject: str | None) -> frozenset[str]:
    """Every stored entry for a subject, as written. Raises what the read raises."""
    if subject is None:
        return frozenset()
    rows = conn.execute(
        "SELECT entry FROM egress_grants WHERE user_id = ? AND subject = ?",
        (user_id, subject),
    ).fetchall()
    return frozenset(row[0] for row in rows)


def _entries_of_kind(grants: frozenset[str], *kinds: str) -> frozenset[str]:
    """The values of these kinds. A row written by hand that does not parse grants nothing."""
    values = set()
    for text in grants:
        try:
            entry = parse_entry(text)
        except EntryRefused:
            logger.warning("egress_grant_malformed: dropped on read")
            continue
        if entry.kind in kinds:
            values.add(entry.value)
    return frozenset(values)


def approved_hosts(conn: sqlite3.Connection, user_id: str, subject: str | None) -> frozenset[str]:
    return _entries_of_kind(grants_for(conn, user_id, subject), *HOST_KINDS)


def approved_skills(conn: sqlite3.Connection, user_id: str, subject: str | None) -> frozenset[str]:
    return _entries_of_kind(grants_for(conn, user_id, subject), "skill")


def requested_credential(entry: str) -> str | None:
    """The name a request row or a CRON.md entry asks for, or None. A digest makes it a
    grant, which is not a request."""
    name = entry.removeprefix(_CREDENTIAL_PREFIX)
    return name if name != entry and VAULT_NAME_RE.fullmatch(name) else None


def _credential_grants(grants: "Iterable[str]") -> list[tuple[str, str, str]]:
    """Each credential grant as `(entry, digest, name)`, the digest empty for an
    assignment's."""
    found = []
    for text in grants:
        if text.startswith(_CREDENTIAL_PREFIX):
            digest, _, name = text[len(_CREDENTIAL_PREFIX):].rpartition(":")
            found.append((text, digest, name))
    return found


def approved_credentials(
    grants: "Iterable[str]", row: "Mapping | sqlite3.Row | None",
) -> frozenset[str]:
    """The credentials a subject's grants give it now: for a job (`row`), those approved
    for its exact text while it can hold any; for an assignment (`row` None), all."""
    if row is None:
        return frozenset(name for _, digest, name in _credential_grants(grants) if not digest)
    if credential_bar(row) is not None:
        return frozenset()
    current = job_digest(row)
    return frozenset(name for _, digest, name in _credential_grants(grants) if digest == current)


def credential_bar(row: "Mapping | sqlite3.Row") -> str | None:
    """Why this job can hold no credential approval, a `CREDENTIAL_BARS` key, or None.

    One with a room has the credential's own room access. The others run with no vault
    whatever is approved, so an approval there would wait to come true by an edit."""
    if row["name"].startswith(MODULE_JOB_PREFIX):
        return "module"
    if row["conversation_token"]:
        return "room"
    if row["skill"]:
        return "skill"
    if row["reach"] == POSTURE_PUBLIC:
        return "public"
    from istota.mail import job_posture

    posture = job_posture.effective(
        precheck=row["precheck"] or "", send_mail=row["send_mail"] or SEND_MAIL_HELD,
        mail_posture=row["mail_posture"] or "",
    )
    return "mail" if posture == job_posture.CORRESPONDENT else None


def credential_subject(conn: sqlite3.Connection, task: "db.Task") -> str | None:
    """The subject this task can hold or ask for a credential as: only a wake or a job's
    own occurrence, with no room. A subtask and a `!retry` copy descend from one and are
    not it, so an approval stops there."""
    if task.conversation_token:
        return None
    subject = subject_for(conn, task)
    if subject is None:
        return None
    row = job_row(conn, task)
    if row is not None and credential_bar(row) is not None:
        return None
    return subject


def task_credentials(conn: sqlite3.Connection, task: "db.Task") -> frozenset[str]:
    """The credentials approved for the subject this task runs, read live."""
    subject = credential_subject(conn, task)
    if subject is None:
        return frozenset()
    row = job_row(conn, task)
    if row is not None and not _task_runs_row_text(conn, task, row):
        return frozenset()
    return approved_credentials(grants_for(conn, task.user_id, subject), row)


@dataclass(frozen=True)
class OperatorEndpoints:
    """Where the deployment already lets a job's owner point a grant: exact `host:port`
    endpoints and hosts at any port the operator wrote, and an admin's credential hosts."""

    endpoints: frozenset[str] = frozenset()
    hosts: frozenset[str] = frozenset()
    bound: frozenset[str] = frozenset()

    def allows(self, endpoint: str) -> bool:
        return endpoint in self.bound or self._operator_wrote(endpoint)

    def may_be_private(self, endpoint: str) -> bool:
        """Listing a name switches off the proxy's address check, so its DNS decides
        where the daemon connects. A binding says which credential goes to a name, not
        that the name is the deployment's, so it lets only a literal address through."""
        if self._operator_wrote(endpoint):
            return True
        return endpoint in self.bound and _is_address(_endpoint_host(endpoint))

    def _operator_wrote(self, endpoint: str) -> bool:
        return endpoint in self.endpoints or _endpoint_host(endpoint) in self.hosts


def _endpoint_host(endpoint: str) -> str:
    """The host the network proxy compares: no port, no IPv6 brackets."""
    return endpoint.rpartition(":")[0].strip("[]")


def _table_host(host: object) -> str:
    """A `[private_hosts]` name in the spelling an entry's host has."""
    name = normal_host(host)
    try:
        return str(ipaddress.ip_address(name))
    except ValueError:
        return name


def _bound_endpoint(bound: str) -> str:
    """A credential binding's host (`credential_host`) as `host:port`. It omits a
    scheme's default port, and only plain http keeps its scheme."""
    authority = bound.removeprefix("http://")
    if authority.endswith("]") or ":" not in authority:
        return f"{authority}:{80 if authority != bound else _HTTPS_PORT}"
    return authority


def _bound_endpoints(
    conn: sqlite3.Connection, user_id: str, sources: frozenset[str],
) -> set[str]:
    """Where the user's stored credentials go, for bindings with one of ``sources``."""
    bound: set[str] = set()
    for name, hosts, source in conn.execute(
        "SELECT name, hosts, source FROM credential_bindings WHERE user_id = ?", (user_id,),
    ):
        if source in sources and not name.startswith(_SENDER_WRITTEN_PREFIX):
            bound.update(_bound_endpoint(host) for host in json.loads(hosts))
    return bound


def user_named_endpoints(conn: sqlite3.Connection, user_id: str) -> frozenset[str]:
    """Every ``host:port`` the user has decided about: approved for any of their
    subjects, or bound to a credential they stored, their Git accounts included."""
    subjects = conn.execute(
        "SELECT DISTINCT subject FROM egress_grants WHERE user_id = ?", (user_id,)).fetchall()
    approved = {host for [subject] in subjects for host in approved_hosts(conn, user_id, subject)}
    return frozenset(
        {host if ":" in host else f"{host}:{_HTTPS_PORT}" for host in approved}
        | _bound_endpoints(conn, user_id, _PERSON_WRITTEN_SOURCES | {_GIT_ACCOUNT_SOURCE}))


def operator_endpoints(
    conn: sqlite3.Connection | None, config, user_id: str,
) -> OperatorEndpoints:
    """What counts as the operator's decision for this user's endpoint grants.

    `extra_hosts`, the `egress` grants in `[private_hosts]`, and for an admin the hosts
    of their own person-written credentials. A task can make a credential with a URL it
    chose (`generated`), a share's sender chooses an accepted share's, and any user can
    add one, so none of those is the deployment deciding what is on its LAN. No other
    consumer's `[private_hosts]` grant counts. `conn` None reads no binding, which only
    narrows.
    """
    bound: set[str] = set()
    if conn is not None and config.is_admin(user_id):
        bound = _bound_endpoints(conn, user_id, _PERSON_WRITTEN_SOURCES)
    return OperatorEndpoints(
        frozenset(str(entry).strip().lower() for entry in config.security.network.extra_hosts),
        frozenset(_table_host(host) for host in config.egress.private_hosts),
        frozenset(bound),
    )


def grants_in_force(
    hosts: frozenset[str], operator: OperatorEndpoints,
) -> tuple[frozenset[str], frozenset[str]]:
    """A limited task's approved hosts as they take effect now: the ones it keeps, and
    the names among them that may resolve to a private address.

    Checked at each task as well as at the grant, so that an operator withdrawing an
    endpoint withdraws what was granted on it. A plain name keeps its grant at 443 and
    must resolve public unless the operator allows it.
    """
    kept: set[str] = set()
    private: set[str] = set()
    for host in hosts:
        endpoint = host if ":" in host else f"{host}:{_HTTPS_PORT}"
        if operator.may_be_private(endpoint):
            private.add(_endpoint_host(endpoint))
        if endpoint != host or operator.allows(endpoint):
            kept.add(host)
    return frozenset(kept), frozenset(private)


def job_approved(conn: sqlite3.Connection, root: "db.Task", kind: str) -> bool:
    """Whether this scheduled root's job, as its row reads now, has an approved
    `open:` or `public:` for that exact text, and the root is running that text. A
    digest that moved answers False, so a race with the sync cannot widen anything."""
    return _row_approved(conn, root, job_row(conn, root), kind)


def mail_policy_approved(conn: sqlite3.Connection, root: "db.Task") -> bool:
    """Whether this root's job sends mail under its owner's setting: its row asks for
    it now and its exact text holds `mail:`. Setting the job back to `held` takes
    effect without the owner removing the grant."""
    row = job_row(conn, root)
    if row is None or row["send_mail"] != SEND_MAIL_POLICY:
        return False
    return _row_approved(conn, root, row, MAIL_REQUEST)


def public_job_approved(conn: sqlite3.Connection, root: "db.Task") -> bool:
    """Whether this root's job runs public: its row asks for it now and its exact
    text is approved. Turning the job back to `private` takes effect without the
    owner removing the grant."""
    row = job_row(conn, root)
    if row is None or row["reach"] != "public":
        return False
    return _row_approved(conn, root, row, "public")


def reach_permits(reach: str | None, kind: str) -> bool:
    """Whether what the file states leaves room for this access approval: `limited` for
    none, `public` for no `open:`. A file stating nothing leaves an approval alone, since
    the upgrade's seed and the operator's CLI approve jobs whose file never asked."""
    if reach == REACH_LIMITED:
        return kind not in ACCESS_REQUESTS
    return not (reach == POSTURE_PUBLIC and kind == "open")


def _row_approved(
    conn: sqlite3.Connection, root: "db.Task", row: sqlite3.Row | None, kind: str,
) -> bool:
    if row is None or not reach_permits(row["reach"], kind):
        return False
    if not _task_runs_row_text(conn, root, row):
        return False
    grants = grants_for(conn, root.user_id, cron_subject(row["name"]))
    return f"{kind}:{job_digest(row)}" in grants


def task_text_digest(row: "Mapping | sqlite3.Row") -> str:
    """The sha256 of what a job or an occurrence dispatches: `job_digest` without the
    publish columns, which a task does not carry."""
    return _digest_over(row, TASK_TEXT_COLUMNS)


def occurrence_text_digest(conn: sqlite3.Connection, task_id: int) -> str | None:
    """`task_text_digest` of the text an occurrence is running. From the table, since
    `execute_task` enriches the prompt on the object it holds. `db.create_task` is the
    one writer of these fields on an occurrence, and `_create_scheduled_job_task`
    copies them from the row."""
    stored = conn.execute(
        "SELECT prompt, command, skill, skill_args FROM tasks WHERE id = ?", (task_id,),
    ).fetchone()
    return task_text_digest(stored) if stored is not None else None


def _row_text_for_occurrence(conn: sqlite3.Connection, task_id: int, row: sqlite3.Row) -> dict:
    """What an occurrence of ``row`` dispatches. A precheck occurrence runs the row's
    `precheck` as its command and nothing else, so that is the text it is compared on."""
    phase = conn.execute("SELECT job_phase FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if phase is not None and phase[0] == "precheck":
        return {"prompt": "", "command": row["precheck"], "skill": None, "skill_args": None}
    return {column: row[column] for column in TASK_TEXT_COLUMNS}


def _task_runs_row_text(conn: sqlite3.Connection, root: "db.Task", row: sqlite3.Row) -> bool:
    """Whether the task is running the text its job row holds. An approval is of the
    row, and the task is what runs."""
    return occurrence_text_digest(conn, root.id) == task_text_digest(
        _row_text_for_occurrence(conn, root.id, row),
    )


def stored_posture(conn: sqlite3.Connection, task_id: int) -> str | None:
    """A task row's `egress_posture`, read from the table: the `Task` a caller holds
    may have been loaded before the row was decided."""
    row = conn.execute("SELECT egress_posture FROM tasks WHERE id = ?", (task_id,)).fetchone()
    return row[0] if row is not None else None


def record_posture(conn: sqlite3.Connection, task_id: int, posture: str) -> None:
    """What this occurrence was decided as, once, on the caller's transaction.

    Daemon only, before the model runs. `tests/test_egress_grants.py` holds its one
    caller, and nothing a task writes reaches it: not a deferred file, not a skill.
    """
    conn.execute(
        "UPDATE tasks SET egress_posture = ? WHERE id = ? AND egress_posture IS NULL",
        (posture, task_id),
    )


def unapproved_reach(reach: str | None, ceiling: str) -> str:
    """What a job gets with no approval, under `[security] scheduled_job_max_unapproved`.

    It gets what it asks for up to the ceiling, and limited past it. A job that states
    nothing is limited, except under `full`, where an operator has said jobs need no
    approval. Under `public` it stays limited so that a job needing memory does not
    run without it. `public` is below `full`, so asking for less is never worse off.
    """
    if reach in (None, "", REACH_UNSTATED):
        return REACH_FULL if ceiling == REACH_FULL else REACH_LIMITED
    if reach == POSTURE_PUBLIC and ceiling in (POSTURE_PUBLIC, REACH_FULL):
        return POSTURE_PUBLIC
    if reach == REACH_FULL and ceiling == REACH_FULL:
        return REACH_FULL
    return REACH_LIMITED


def occurrence_unapproved(
    conn: sqlite3.Connection, user_id: str, job_name: str, reach: str | None, ceiling: str,
) -> str:
    """What an occurrence of this job gets from the ceiling. Limited if the job's state
    is already something else: an approval counts under every setting, and the page
    reads `job_state`, so the run must not answer differently."""
    subject = cron_subject(job_name)
    row = job_row_by_subject(conn, user_id, subject)
    if row is not None and job_state(grants_for(conn, user_id, subject), row) != REACH_LIMITED:
        return REACH_LIMITED
    return unapproved_reach(reach, ceiling)


def record_unapproved(conn: sqlite3.Connection, task_id: int, reach: str) -> None:
    """What this occurrence gets with no approval, on the caller's transaction.
    Daemon only, and it widens, so `tests/test_egress_grants.py` holds its one caller."""
    conn.execute("UPDATE tasks SET egress_unapproved = ? WHERE id = ?", (reach, task_id))


def narrow_queued(conn: sqlite3.Connection, job_id: int, reach: str) -> None:
    """Bring occurrences still queued down to ``reach``, what the job's edited `reach`
    gets with no approval. It only ever narrows. One already running keeps the reach it
    read at its start, and an approval needs nothing here, since a task reads those then."""
    if reach == REACH_FULL:
        return
    wider = (REACH_FULL,) if reach == POSTURE_PUBLIC else (REACH_FULL, POSTURE_PUBLIC)
    conn.execute(
        "UPDATE tasks SET egress_unapproved = ? WHERE scheduled_job_id = ? "
        f"AND status IN ('pending', 'locked') AND egress_unapproved IN ({', '.join('?' for _ in wider)})",
        (reach if reach == POSTURE_PUBLIC else None, job_id, *wider),
    )


def stored_unapproved(conn: sqlite3.Connection, task_id: int) -> str | None:
    row = conn.execute("SELECT egress_unapproved FROM tasks WHERE id = ?", (task_id,)).fetchone()
    return row[0] if row is not None else None


def declared_entries(raw: str | None) -> tuple[str, ...]:
    """`scheduled_jobs.egress_request` as entries. What will not read asks for nothing."""
    if not raw:
        return ()
    try:
        values = json.loads(raw)
    except ValueError:
        logger.warning("egress_request_malformed: dropped on read")
        return ()
    if not isinstance(values, list):
        return ()
    return tuple(value for value in values if isinstance(value, str))


def unmet_entries(raw: str | None, grants: frozenset[str], digest: str) -> list[str]:
    """What a job with this text declared and its owner has not granted."""
    return [entry for entry in declared_entries(raw) if not entry_granted(grants, entry, digest)]


def entry_granted(grants: frozenset[str], entry: str, digest: str) -> bool:
    """Whether a declared entry is approved. A credential is approved for a text."""
    name = requested_credential(entry)
    if name is None:
        return entry in grants
    return f"{_CREDENTIAL_PREFIX}{digest}:{name}" in grants


def drop_credentials(
    conn: sqlite3.Connection, user_id: str, subject: str, names: "Iterable[str] | None" = None,
) -> None:
    """End this subject's approvals of these credentials (all with None), on the caller's
    transaction, a run under way included. Its task rows go too, so that approving one
    again does not bring it back to a run that lost it."""
    wanted = None if names is None else frozenset(names)
    from istota.credentials.broker.grants import APPROVAL_REVISION

    dropped = set()
    for text, _, name in _credential_grants(grants_for(conn, user_id, subject)):
        if wanted is None or name in wanted:
            conn.execute(
                "DELETE FROM egress_grants WHERE user_id = ? AND subject = ? AND entry = ?",
                (user_id, subject, text),
            )
            dropped.add(name)
    kind, _, rest = subject.partition(":")
    of_subject = (
        "SELECT id FROM tasks WHERE assignment_id = ?" if kind == "assignment" else
        "SELECT t.id FROM tasks t JOIN scheduled_jobs j ON j.id = t.scheduled_job_id "
        "WHERE j.user_id = t.user_id AND j.name = ?"
    )
    for name in dropped:
        conn.execute(
            "DELETE FROM credential_task_grants WHERE user_id = ? AND name = ? "
            f"AND policy_revision = ? AND task_id IN ({of_subject})",
            (user_id, name, APPROVAL_REVISION, rest),
        )


def forget_credential(conn: sqlite3.Connection, user_id: str, name: str) -> None:
    """The credential is gone: every approval of it goes, so one made later under the
    same name starts with none. On the caller's transaction."""
    subjects = {
        row[0] for row in conn.execute(
            "SELECT subject, entry FROM egress_grants WHERE user_id = ?", (user_id,),
        ) if any(found == name for _, _, found in _credential_grants([row[1]]))
    }
    for subject in subjects:
        drop_credentials(conn, user_id, subject, [name])


def credential_approved(conn: sqlite3.Connection, user_id: str, name: str) -> bool:
    """Whether any of this user's jobs or assignments holds this credential."""
    return any(
        found == name for row in conn.execute(
            "SELECT entry FROM egress_grants WHERE user_id = ?", (user_id,),
        ) for _, _, found in _credential_grants([row[0]])
    )


def end_credentials(conn: sqlite3.Connection, user_id: str, subject: str) -> None:
    """This subject can hold no credential any more: its approvals and requests go."""
    drop_credentials(conn, user_id, subject)
    clear_credential_requests(conn, user_id, subject)


def clear_credential_requests(conn: sqlite3.Connection, user_id: str, subject: str) -> None:
    for item in list_refused(conn, user_id, subject):
        if requested_credential(item["entry"]) is not None:
            clear_refused(conn, user_id, subject, item["entry"])


def sync_declared(
    conn: sqlite3.Connection,
    user_id: str,
    subject: str,
    declared: str | None,
    previous: str | None,
    *,
    ask: bool,
    ask_credentials: bool = False,
    digest: str = "",
    file_digest: str | None = None,
) -> bool:
    """File a job's declared requests as rows the owner answers, on the caller's
    transaction. True if a row is new. It grants nothing. `file_digest` is the CRON.md
    text's, written on a new row (`note_refused`).

    Decided from the rows rather than from an edit, so a request is asked again when
    a flood evicted its row or the deployment went back to requiring approval. A
    dismissed row is still a row and does not ask again. A request taken out of the
    file stops asking, and an approval of it goes too: the owner has narrowed the list,
    and putting the entry back asks again. A host approved without the file ever naming
    it is not in ``previous`` and stays.

    `ask_credentials` is apart from `ask`: no access a job has includes a credential, so
    one is asked for whatever its `reach`. `digest` is the text a credential's approval
    has to name.
    """
    entries = declared_entries(declared)
    for entry in declared_entries(previous):
        if entry not in entries:
            name = requested_credential(entry)
            if name is not None:
                drop_credentials(conn, user_id, subject, [name])
            conn.execute(
                "DELETE FROM egress_grants WHERE user_id = ? AND subject = ? AND entry = ?",
                (user_id, subject, entry),
            )
            clear_refused(conn, user_id, subject, entry)
    asks = [
        entry for entry in entries
        if (ask_credentials if requested_credential(entry) is not None else ask)
    ]
    if not asks:
        return False
    grants = grants_for(conn, user_id, subject)
    present = {row["entry"] for row in list_refused(conn, user_id, subject)}
    missing = [
        entry for entry in asks
        if not entry_granted(grants, entry, digest) and entry not in present
    ]
    for entry in missing:
        note_refused(
            conn, user_id, subject, entry, origin=ORIGIN_DECLARED, file_digest=file_digest,
        )
    return bool(missing)


def once_job_waiting(
    conn: sqlite3.Connection, user_id: str, job_name: str, *, ceiling: str, broker: bool = True,
) -> bool:
    """Whether a due `once` job holds its fire for its owner. With the credential
    `broker` off no credential is approved anywhere, so it waits on none.

    It would run limited and delete itself, taking the request with it, so there
    would be no moment to approve it. An approval, or a `reach` the ceiling covers,
    needs nothing further.
    """
    row = job_row_by_subject(conn, user_id, cron_subject(job_name))
    if row is None or not row["once"]:
        return False
    grants = grants_for(conn, user_id, cron_subject(job_name))
    if broker and _unmet_credentials(row, grants):
        return True
    if job_state(grants, row) != "limited":
        return False
    return _waits_on_reach(row, ceiling) or (
        unapproved_reach(row["reach"], ceiling) == REACH_LIMITED
        and bool(_unmet_access(row, grants))
    )


def _unmet_access(row: "Mapping | sqlite3.Row", grants: frozenset[str]) -> list[str]:
    """The hosts and skills this job's file asks for and lacks."""
    return [
        entry for entry in unmet_entries(row["egress_request"], grants, job_digest(row))
        if requested_credential(entry) is None
    ]


def _unmet_credentials(row: "Mapping | sqlite3.Row", grants: frozenset[str]) -> list[str]:
    """The credentials this job's file asks for and lacks, none where it can hold none."""
    if credential_bar(row) is not None:
        return []
    return [
        entry for entry in unmet_entries(row["egress_request"], grants, job_digest(row))
        if requested_credential(entry) is not None
    ]


def _waits_on_reach(row: "Mapping | sqlite3.Row", ceiling: str) -> bool:
    return row["reach"] in REACH_REQUESTS and unapproved_reach(row["reach"], ceiling) != row["reach"]


def add_grant(
    conn: sqlite3.Connection,
    user_id: str,
    subject: str,
    entry: str,
    *,
    decided_via: str,
    skill_index: "Mapping[str, object] | None" = None,
    operator: OperatorEndpoints | None = None,
) -> Entry:
    """Approve an entry for a subject, on the caller's transaction.

    The writer. A task reaching this could approve itself, so its callers are
    held to a short list by `tests/test_egress_grants.py`. `skill_index` is what a
    `skill:` entry is checked against: it must name an `external` skill. `operator` is
    what an endpoint is checked against, so the page can say why at the moment it asks.
    """
    if decided_via not in DECIDERS:
        raise EntryRefused("Unknown way of deciding.")
    if not _valid_subject(subject):
        raise EntryRefused("Unknown subject.")
    parsed = parse_entry(entry)
    if parsed.kind == CREDENTIAL:
        raise EntryRefused("A credential is approved on the job's or assignment's own page.")
    if parsed.kind in JOB_REQUESTS and not subject.startswith("cron:"):
        raise EntryRefused("Only a scheduled job has fixed text to approve.")
    if parsed.kind == "skill":
        meta = (skill_index or {}).get(parsed.value)
        if meta is None:
            raise EntryRefused("There is no such skill.")
        if getattr(meta, "egress", "external") == "local":
            raise EntryRefused("That skill does not need approval.")
    if parsed.kind == "endpoint" and (operator is None or not operator.allows(parsed.value)):
        raise EntryRefused(
            "That address is not one this deployment allows. An operator can allow it with "
            '"egress" in [private_hosts], and an admin by binding a credential to it.'
        )
    conn.execute(
        "INSERT OR IGNORE INTO egress_grants (user_id, subject, entry, decided_via) "
        "VALUES (?, ?, ?, ?)",
        (user_id, subject, parsed.text, decided_via),
    )
    return parsed


def approve_chat_host(conn: sqlite3.Connection, user_id: str, host: str) -> Entry:
    """Approve one public host for a user's own chat turns, on the caller's transaction.

    A writer, held to an admin's decision by `tests/test_egress_grants.py`: the user it
    is for may not call it. Port 443 of an exact name and nothing else, since an endpoint
    is the operator's to allow.
    """
    parsed = parse_entry(host)
    if parsed.kind != "host":
        raise EntryRefused("Name one public host, such as api.example.com, with no other port.")
    conn.execute(
        "INSERT OR IGNORE INTO egress_grants (user_id, subject, entry, decided_via) "
        "VALUES (?, ?, ?, 'admin')",
        (user_id, CHAT_SUBJECT, parsed.text),
    )
    return parsed


def remove_chat_host(conn: sqlite3.Connection, user_id: str, host: str) -> bool:
    """Take one off, on the caller's transaction. Whether there was one.

    Not `remove_grant`: the dismissed row that leaves stops a job's file from asking
    again, and a chat has no file."""
    # As it stands first: a row written by hand may parse to another spelling, or not at all.
    entries = [host]
    try:
        entries.append(parse_entry(host).text)
    except EntryRefused:
        pass
    return any(
        conn.execute(
            "DELETE FROM egress_grants WHERE user_id = ? AND subject = ? AND entry = ?",
            (user_id, CHAT_SUBJECT, entry),
        ).rowcount > 0
        for entry in entries
    )


def approve_job(
    conn: sqlite3.Connection,
    user_id: str,
    subject: str,
    kind: str,
    digest: str,
    *,
    decided_via: str,
) -> Entry:
    """Approve a job's exact text for `open`, `public` or `mail`, on the caller's
    transaction.

    A writer, held to the same short list as `add_grant`. `digest` is the text the
    person was shown, on the page or by `istota egress list`, and a row that has moved
    since refuses with `StaleJob`, so an approval can never reach text nobody read.
    """
    if kind not in JOB_REQUESTS:
        raise EntryRefused("Unknown kind of approval.")
    row = job_row_by_subject(conn, user_id, subject)
    if row is None:
        raise EntryRefused("There is no such job.")
    check_job_text(row, digest)
    if kind == "open" and not reach_permits(row["reach"], kind):
        raise EntryRefused(
            f'This job\'s file says reach = "{row["reach"]}". Set reach = "full" in CRON.md, '
            "or choose Full access on the job's page."
        )
    if kind == "public" and row["reach"] != "public":
        raise EntryRefused('This job does not ask for public access: its reach is not "public".')
    if kind == MAIL_REQUEST and row["send_mail"] != SEND_MAIL_POLICY:
        raise EntryRefused('This job does not ask to send mail: its send_mail is not "policy".')
    parsed = add_grant(conn, user_id, subject, f"{kind}:{digest}", decided_via=decided_via)
    clear_refused(conn, user_id, subject, kind)
    return parsed


def approve_saved_text(
    conn: sqlite3.Connection,
    user_id: str,
    subject: str,
    kind: str,
    digest: str,
    *,
    decided_via: str,
) -> Entry:
    """Keep a job's approval for the text its owner just saved on the page, on the
    caller's transaction.

    A writer, held to the same short list as `add_grant`. `approve_job` compares with
    the row, and here the row is behind by design until the next sync. So `digest` must
    come from `cron_loader.job_text_digest` on the server, never from the client. Until
    the sync moves the row the grant names text no row holds, and `_row_approved`
    compares digests, so it grants nothing early.
    """
    if kind not in JOB_REQUESTS:
        raise EntryRefused("Unknown kind of approval.")
    if job_row_by_subject(conn, user_id, subject) is None:
        raise EntryRefused("There is no such job.")
    parsed = add_grant(conn, user_id, subject, f"{kind}:{digest}", decided_via=decided_via)
    clear_refused(conn, user_id, subject, kind)
    return parsed


def approve_credential(
    conn: sqlite3.Connection,
    user_id: str,
    subject: str,
    name: str,
    digest: str,
    *,
    decided_via: str,
) -> None:
    """Let one assignment, or one job without a room, use one stored credential, on the
    caller's transaction. It takes effect at the subject's next run.

    A writer, held to the same short list as `add_grant`, and to the signed-in page:
    not the one-use link, not the CLI. A job's approval is of the text the page showed,
    `digest`, as for `approve_job`: the run it is given to is whatever the text says.
    An assignment has no such text, and its charter changes only on its owner's turn.
    """
    if decided_via != "web":
        raise EntryRefused("A credential is approved on the job's or assignment's own page.")
    if not subject_exists(conn, user_id, subject):
        raise EntryRefused("There is no such job or assignment.")
    if name not in offered_credentials(conn, user_id):
        raise EntryRefused(
            "You have no credential with that name that a run could use. In Settings, Credentials, "
            "give it a site or let tasks read the secret."
        )
    prefix = _CREDENTIAL_PREFIX
    row = job_row_by_subject(conn, user_id, subject)
    if row is not None:
        bar = credential_bar(row)
        if bar is not None:
            raise EntryRefused(CREDENTIAL_BARS[bar])
        check_job_text(row, digest)
        prefix = f"{_CREDENTIAL_PREFIX}{digest}:"
    conn.execute(
        "INSERT OR IGNORE INTO egress_grants (user_id, subject, entry, decided_via) "
        "VALUES (?, ?, ?, ?)",
        (user_id, subject, f"{prefix}{name}", decided_via),
    )
    clear_refused(conn, user_id, subject, f"{_CREDENTIAL_PREFIX}{name}")


def offered_credentials(conn: sqlite3.Connection, user_id: str) -> dict[str, list[str]]:
    """The stored credentials this user could approve, with the sites each is bound to:
    none for one that a task may only read.
    Not a Git account's token, nor a folder share's secret, which are no entry a
    person stored."""
    from istota.credentials.broker import bindings

    groups = bindings.credential_groups(conn, user_id)
    offered = {}
    for name in sorted(groups):
        if name.startswith(_SENDER_WRITTEN_PREFIX) or not VAULT_NAME_RE.fullmatch(name):
            continue
        binding = bindings.get_entry_binding(conn, user_id, name, groups)
        if bindings.grantable(binding):
            offered[name] = binding["hosts"]
    return offered


def check_job_text(row: "Mapping | sqlite3.Row", digest: str) -> None:
    """`StaleJob` unless this row's text is the text the person was shown."""
    if digest != job_digest(row):
        raise StaleJob("This job's text has changed. Reload the page and read it again.")


def access_writes_file(row: "Mapping | sqlite3.Row", access: str, ceiling: str) -> bool:
    """Whether choosing this access has to change the job's `reach` in CRON.md. Limited
    leaves a file alone unless what it says, under this ceiling, would run as more or
    keep asking."""
    if access == REACH_LIMITED:
        return row["reach"] in REACH_REQUESTS or unapproved_reach(row["reach"], ceiling) != REACH_LIMITED
    return row["reach"] != ACCESS_REACH[access]


def set_job_access(
    conn: sqlite3.Connection,
    user_id: str,
    subject: str,
    access: str,
    digest: str,
    *,
    reach: str | None,
    ceiling: str,
    decided_via: str,
) -> None:
    """What a job's owner chose, on the caller's transaction: the approvals, and the
    row's `reach` where the caller has just written it to the file (`None` if not).

    A writer, held to the same short list as `add_grant`. Any other access approval
    goes, so the job holds one answer; a `mail:` approval stays. Limited reads no text,
    so a stale digest cannot stand in the way of narrowing. A choice the ceiling covers
    needs no approval and stores none.
    """
    row = job_row_by_subject(conn, user_id, subject)
    if row is None:
        raise EntryRefused("There is no such job.")
    if access != REACH_LIMITED:
        check_job_text(row, digest)
    for kind in ACCESS_REQUESTS:
        if kind != access:
            for entry in grants_for(conn, user_id, subject):
                if entry.startswith(f"{kind}:"):
                    remove_grant(conn, user_id, subject, entry)
            dismiss_refused(conn, user_id, subject, kind)
    if reach is not None:
        conn.execute(
            "UPDATE scheduled_jobs SET reach = ? WHERE user_id = ? AND name = ?",
            (reach, user_id, row["name"]),
        )
    if access == REACH_LIMITED:
        return
    wanted = ACCESS_REACH[access]
    if unapproved_reach(wanted, ceiling) == wanted:
        clear_refused(conn, user_id, subject, access)
    else:
        approve_job(conn, user_id, subject, access, digest, decided_via=decided_via)


def remove_grant(conn: sqlite3.Connection, user_id: str, subject: str, entry: str) -> None:
    """Take an approval off. It leaves a dismissed row: a job whose file still asks for
    this would otherwise ask again on the next tick, against the owner's own decision."""
    if entry.startswith(_CREDENTIAL_PREFIX):
        name = entry.rpartition(":")[2]
        drop_credentials(conn, user_id, subject, [name])
        entry = f"{_CREDENTIAL_PREFIX}{name}"
    conn.execute(
        "DELETE FROM egress_grants WHERE user_id = ? AND subject = ? AND entry = ?",
        (user_id, subject, entry),
    )
    try:
        parsed = parse_entry(entry)
    except EntryRefused:
        return
    row_entry = parsed.kind if parsed.kind in JOB_REQUESTS else parsed.text
    note_refused(conn, user_id, subject, row_entry)
    dismiss_refused(conn, user_id, subject, row_entry)


def drop_job_approvals(
    conn: sqlite3.Connection, user_id: str, subject: str, *, keep_digest: str,
) -> list[str]:
    """Delete the `open:`, `public:`, `mail:` and `credential:` rows that do not name this
    digest, and return the requests they answered. Host and `skill:` entries stay, on purpose (#984):
    see "Grants that survive an edit" in docs/development/internals/egress.md."""
    dropped = []
    for kind in JOB_REQUESTS:
        cursor = conn.execute(
            "DELETE FROM egress_grants WHERE user_id = ? AND subject = ? "
            "AND substr(entry, 1, ?) = ? AND entry != ?",
            (user_id, subject, len(kind) + 1, f"{kind}:", f"{kind}:{keep_digest}"),
        )
        if cursor.rowcount > 0:
            dropped.append(kind)
    stale = sorted({
        name for _, digest, name in _credential_grants(grants_for(conn, user_id, subject))
        if digest != keep_digest
    })
    for name in stale:
        kept = f"{_CREDENTIAL_PREFIX}{keep_digest}:{name}" in grants_for(conn, user_id, subject)
        drop_credentials(conn, user_id, subject, [name])
        if not kept:
            dropped.append(f"{_CREDENTIAL_PREFIX}{name}")
    return dropped


def drop_unasked_access(
    conn: sqlite3.Connection, user_id: str, subject: str, reach: str, previous: str,
) -> tuple[str, ...]:
    """Delete the access approvals wider than what the job's file now asks for, and
    return the kinds it asks for no longer. A `reach` taken out of the file means the
    default, so it withdraws both; one that was never there withdraws nothing. An
    approval narrower than the file stays."""
    withdrawn = reach == REACH_UNSTATED and previous != REACH_UNSTATED
    closed = tuple(
        kind for kind in ACCESS_REQUESTS if withdrawn or not reach_permits(reach, kind)
    )
    for kind in closed:
        conn.execute(
            "DELETE FROM egress_grants WHERE user_id = ? AND subject = ? "
            "AND substr(entry, 1, ?) = ?",
            (user_id, subject, len(kind) + 1, f"{kind}:"),
        )
    return closed


def approvals_of_text(
    conn: sqlite3.Connection, user_id: str, subject: str, digest: str,
) -> dict[str, sqlite3.Row]:
    """When and how each approval naming this digest was decided, by the request entry
    it answered."""
    prefixes = {f"{kind}:{digest}": kind for kind in JOB_REQUESTS}
    decided = {}
    for row in conn.execute(
        "SELECT entry, decided_at, decided_via FROM egress_grants WHERE user_id = ? AND subject = ?",
        (user_id, subject),
    ):
        request = prefixes.get(row["entry"])
        for _, approved, name in _credential_grants([row["entry"]]):
            request = f"{_CREDENTIAL_PREFIX}{name}" if approved == digest else None
        if request is not None:
            decided[request] = row
    return decided


def record_dropped_approval(
    conn: sqlite3.Connection,
    user_id: str,
    subject: str,
    kind: str,
    approved: Mapping,
    grant: sqlite3.Row,
) -> None:
    """Keep what was approved on the request a drop just filed, on the caller's
    transaction. `approved` must be the text `grant` named, which `approvals_of_text`
    establishes. It grants nothing and the owner reads it as data."""
    text = {column: approved[column] for column in DIGEST_COLUMNS}
    conn.execute(
        "UPDATE egress_refused SET approved_text = ?, approved_at = ?, approved_via = ?, "
        "text_changed_at = datetime('now') WHERE user_id = ? AND subject = ? AND entry = ?",
        (json.dumps(text), grant["decided_at"], grant["decided_via"], user_id, subject, kind),
    )


def note_text_changed(conn: sqlite3.Connection, user_id: str, subject: str) -> None:
    """The text moved again. A record keeps the approved text, so the owner's diff still
    covers every edit since their approval rather than the latest one alone."""
    conn.execute(
        "UPDATE egress_refused SET text_changed_at = datetime('now') "
        "WHERE user_id = ? AND subject = ? AND approved_text IS NOT NULL",
        (user_id, subject),
    )


def _dropped_approval(item: sqlite3.Row, row: sqlite3.Row | None) -> dict | None:
    if item["approved_text"] is None or row is None:
        return None
    try:
        approved = json.loads(item["approved_text"])
    except ValueError:
        logger.warning("egress_approved_text_malformed: dropped on read")
        return None
    if not isinstance(approved, dict):
        return None
    return {
        "approved_at": iso_utc(item["approved_at"]),
        # The upgrade seed kept this job running. Nobody read its text then.
        "carried_over": item["approved_via"] == "migration",
        "text_changed_at": iso_utc(item["text_changed_at"]),
        "changes": job_text_changes(approved, row),
    }


def forget_subject(conn: sqlite3.Connection, user_id: str, subject: str) -> None:
    """The subject is gone: its grants, refusals and bell row go with it."""
    from istota.notifications.resolvers import egress_refused

    conn.execute(
        "DELETE FROM egress_grants WHERE user_id = ? AND subject = ?", (user_id, subject),
    )
    conn.execute(
        "DELETE FROM egress_refused WHERE user_id = ? AND subject = ?", (user_id, subject),
    )
    egress_refused.close(conn, user_id, subject, by="subject_deleted")


def note_refused(
    conn: sqlite3.Connection,
    user_id: str,
    subject: str,
    entry: str,
    *,
    reopen: bool = False,
    origin: str = ORIGIN_RUNTIME,
    file_digest: str | None = None,
) -> None:
    """Record what a subject tried, on the caller's transaction. It grants nothing.

    A repeat counts hits and leaves `dismissed` alone, so a dismissed entry does
    not ask again. `reopen` is for a new fact about the job (its approval was just
    dropped, its text changed), which the owner has not dismissed.

    `origin` is kept from the first write: a name a page made the job ask for stays
    `runtime` after the file declares it too, and a declared host the run then hit
    stays `declared`. `request_origin` reads it. `file_digest`, the digest of the
    CRON.md text the sync filed a declared row from, is kept from the first write the
    same way, and the chat card joins it to the task that left that text (#1336). A
    `reopen` is a new filing from new text, so it takes the new digest: the card then
    follows the edit that asked again, not the one that asked first.

    Past `MAX_REFUSED_PER_SUBJECT` the oldest goes. A host goes before a request
    for a decision about the job, or a flood of hosts could hide that request, and
    a declared entry before a runtime one, since the sync files it again from the file
    while a runtime row's origin is held nowhere else. A run picks the credential names it
    asks for, so those have a cap of their own, `MAX_RUNTIME_CREDENTIALS`.
    """
    if len(entry) > _MAX_HOST_CHARS:
        logger.debug("egress_refused_too_long: not stored")
        return
    conn.execute(
        "INSERT INTO egress_refused (user_id, subject, entry, origin, file_digest) "
        "VALUES (?, ?, ?, ?, ?) "
        "ON CONFLICT (user_id, subject, entry) DO UPDATE SET "
        "hits = hits + 1, last_seen = datetime('now'), "
        "dismissed = CASE WHEN ? THEN 0 ELSE dismissed END, "
        "file_digest = CASE WHEN ? THEN excluded.file_digest ELSE file_digest END",
        (user_id, subject, entry, origin, file_digest, 1 if reopen else 0, 1 if reopen else 0),
    )
    conn.execute(
        "DELETE FROM egress_refused WHERE rowid IN ("
        "  SELECT rowid FROM egress_refused WHERE user_id = ? AND subject = ?"
        "  AND substr(entry, 1, 11) = 'credential:' AND origin IS NOT 'declared'"
        "  ORDER BY approved_text IS NOT NULL DESC, last_seen DESC, rowid DESC"
        "  LIMIT -1 OFFSET ?"
        ")",
        (user_id, subject, MAX_RUNTIME_CREDENTIALS),
    )
    conn.execute(
        "DELETE FROM egress_refused WHERE rowid IN ("
        "  SELECT rowid FROM egress_refused WHERE user_id = ? AND subject = ?"
        "  ORDER BY entry IN ('open', 'public', 'mail') DESC,"
        "  (substr(entry, 1, 11) = 'credential:' AND origin IS NOT 'declared') DESC,"
        "  origin IS 'runtime' DESC,"
        "  last_seen DESC, rowid DESC"
        "  LIMIT -1 OFFSET ?"
        ")",
        (user_id, subject, MAX_REFUSED_PER_SUBJECT),
    )


def entries_from_log(pairs: "Iterable[tuple[str, str]]") -> set[str]:
    """What the lines of `egress-refused.jsonl` may become.

    The channel decides. A page chooses a hostname, so a name a network seam
    refused can only ever be a host: `https://open/` must not read as a request for
    full access, nor `CONNECT skill:browse:443` as one for a skill. A name no grant
    could hold (an IP literal, one label) is dropped, since there is nothing to add.
    """
    entries = set()
    for channel, text in pairs:
        if channel in HOST_CHANNELS:
            try:
                parsed = parse_entry(text)
            except EntryRefused:
                continue
            if parsed.kind == "host":
                entries.add(parsed.text)
        elif channel == "browse" and text == "open":
            entries.add(text)
        elif channel == CREDENTIAL and requested_credential(text) is not None:
            entries.add(text)
        elif channel == "skill" and text.startswith("skill:"):
            try:
                entries.add(parse_entry(text).text)
            except EntryRefused:
                continue
    return entries


def record_log(
    conn: sqlite3.Connection, user_id: str, subject: str, pairs: "Iterable[tuple[str, str]]",
) -> bool:
    """File a finished task's log under its subject, on the caller's transaction.

    One hit per entry per read, however many times the task tried. Answers whether
    any of it still asks the owner: a dismissed entry does not ask again.
    """
    entries = entries_from_log(pairs)
    for entry in entries:
        note_refused(conn, user_id, subject, entry)
    if not entries:
        return False
    return any(
        row["entry"] in entries and not row["dismissed"]
        for row in list_refused(conn, user_id, subject)
    )


def clear_refused(conn: sqlite3.Connection, user_id: str, subject: str, entry: str) -> None:
    conn.execute(
        "DELETE FROM egress_refused WHERE user_id = ? AND subject = ? AND entry = ?",
        (user_id, subject, entry),
    )


def list_refused(conn: sqlite3.Connection, user_id: str, subject: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT entry, hits, last_seen, dismissed, approved_text, approved_at, approved_via, "
        "text_changed_at, origin, file_digest FROM egress_refused "
        "WHERE user_id = ? AND subject = ? "
        "ORDER BY last_seen DESC, rowid DESC",
        (user_id, subject),
    ).fetchall()


def dismiss_refused(conn: sqlite3.Connection, user_id: str, subject: str, entry: str) -> None:
    """The owner does not expect this: it stays recorded and does not ask again. It has
    answered a dropped approval too, so a later request does not claim that history."""
    conn.execute(
        "UPDATE egress_refused SET dismissed = 1, approved_text = NULL, approved_at = NULL, "
        "approved_via = NULL, text_changed_at = NULL "
        "WHERE user_id = ? AND subject = ? AND entry = ?",
        (user_id, subject, entry),
    )


def request_origin(entry: str, stored: str | None, row: "Mapping | sqlite3.Row | None") -> str:
    """Whether a refusal row is a request the job's file makes now, or something it was
    refused while running.

    Declared only while the file still asks for it. A host or skill also needs the row's
    first writer to have been the sync, so a name a page chose stays runtime. A row from
    before the column has no writer and reads from the file. `open`, `public` and `mail`
    are approved through a dialog that shows the whole text, so the file alone decides.

    The marker lasts as long as its row: more than `MAX_REFUSED_PER_SUBJECT` runtime
    hosts evict the oldest, and a name the file declares after that reads declared.
    That gives a page nothing it lacks already, since a task a page steers can write a
    name into CRON.md before the job ever connects. Declared means the file names it,
    and the owner sees every name before Approve all.
    """
    if row is None:
        return ORIGIN_RUNTIME
    if entry in JOB_REQUESTS:
        asked = REACH_REQUESTS.get(row["reach"]) == entry or (
            entry == MAIL_REQUEST and row["send_mail"] == SEND_MAIL_POLICY
        )
        return ORIGIN_DECLARED if asked else ORIGIN_RUNTIME
    if entry not in declared_entries(row["egress_request"]):
        return ORIGIN_RUNTIME
    return ORIGIN_RUNTIME if stored == ORIGIN_RUNTIME else ORIGIN_DECLARED


def open_declared(conn: sqlite3.Connection, user_id: str, subject: str) -> list[str]:
    """The declared requests still waiting on the owner, which Approve all and Deny all
    decide: hosts, `skill:` entries and a raised reach. `mail` has its own approval, and
    so has each credential, which is why the one-use link cannot approve one."""
    row = job_row_by_subject(conn, user_id, subject)
    return sorted(
        item["entry"]
        for item in list_refused(conn, user_id, subject)
        if not item["dismissed"]
        and item["entry"] != MAIL_REQUEST
        and requested_credential(item["entry"]) is None
        and request_origin(item["entry"], item["origin"], row) == ORIGIN_DECLARED
    )


def job_approval_digest(conn: sqlite3.Connection, user_id: str, subject: str) -> str | None:
    """The digest a one-use approval link is issued for and its page's POST is checked
    against (#1336): the open declared set and the job's text, so a later edit or a
    decision elsewhere moves it and a runtime refusal does not. None when the user has
    no such job. An empty set still has a digest; whoever reads it checks the set."""
    row = job_row_by_subject(conn, user_id, subject)
    if row is None:
        return None
    shown = {
        "subject": subject,
        "entries": open_declared(conn, user_id, subject),
        "job_digest": job_digest(row),
    }
    encoded = json.dumps(shown, sort_keys=True, ensure_ascii=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


#: Whose tasks a declared request's card may go under: a web chat reply (#1336).
_CARD_SOURCE_TYPES = ("web",)
#: Whose tasks a declared request's one-use link may go under: the surfaces a held
#: mail notice goes to (`private_replies.DRAFT_REVIEW_SURFACES`), never SMS.
_LINK_SOURCE_TYPES = ("talk", "whatsapp")


def declared_requests_by_task(
    conn: sqlite3.Connection,
    user_id: str,
    *,
    ceiling: str,
    user_tz: str,
    surfaces: tuple[str, ...] = _CARD_SOURCE_TYPES,
    broker: bool = True,
) -> list[dict]:
    """Each job's open declared requests, under the task whose CRON.md text the sync
    filed them from (#1336). Read only.

    The join is `egress_refused.file_digest` = `tasks.cron_md_digest`, made here at read
    so it holds whichever of the sync and the task wrote first. A digest goes to the
    latest task of ``surfaces`` holding it, and only while that task's room passes the
    surface's gate now: for ``("web",)``, the card's, its owner's private room; for
    talk and whatsapp, the link's, `private_replies.draft_review_destination`. Mixing
    the two is refused, since a task never gets both a card and a link. A subject comes
    back only while `open_declared` is not empty, the set Approve all must match, and
    only under a digest one of whose rows is in it. `mail` has its own approval and
    joins nothing. One item per (task, subject), in that order.
    """
    # It imports this module at load, so it cannot be imported above.
    from istota import cron_loader

    surfaces = tuple(surfaces)
    if surfaces != _CARD_SOURCE_TYPES and (
        not surfaces or not set(surfaces) <= set(_LINK_SOURCE_TYPES)
    ):
        raise ValueError("surfaces must be ('web',) or a subset of ('talk', 'whatsapp')")

    rows = conn.execute(
        "SELECT subject, entry, file_digest FROM egress_refused "
        "WHERE user_id = ? AND dismissed = 0 AND file_digest IS NOT NULL AND entry != ?",
        (user_id, MAIL_REQUEST),
    ).fetchall()
    entries_by_subject: dict[str, dict[str, set[str]]] = {}
    for row in rows:
        by_digest = entries_by_subject.setdefault(row["subject"], {})
        by_digest.setdefault(row["file_digest"], set()).add(row["entry"])

    items = []
    for subject, by_digest in entries_by_subject.items():
        job = job_row_by_subject(conn, user_id, subject)
        if job is None:
            continue
        waiting = set(open_declared(conn, user_id, subject))
        if not waiting:
            continue
        task_ids = set()
        for digest, entries in by_digest.items():
            if not entries & waiting:
                continue
            task = _digest_task(conn, user_id, digest, surfaces)
            if task is None or task["id"] in task_ids:
                continue
            task_ids.add(task["id"])
            items.append({
                "task_id": task["id"],
                "room_token": task["conversation_token"],
                "subject": subject,
                "name": job["name"],
                "job_id": job["id"],
                "cron": job["cron_expression"],
                "next_run_at": cron_loader.job_next_run(
                    job["cron_expression"], job["timezone"], job_run_state(job), user_tz,
                ),
                "network": describe_subject(
                    conn, user_id, subject, ceiling=ceiling, broker=broker,
                ),
            })
    items.sort(key=lambda item: (item["task_id"], item["subject"]))
    return items


def _digest_task(
    conn: sqlite3.Connection, user_id: str, digest: str, surfaces: tuple[str, ...],
) -> sqlite3.Row | None:
    """The latest of this user's ``surfaces`` tasks that left `digest`, while its room
    still passes that surface's gate: a room that gained a member or was archived, and
    for the link one that lost its Talk binding or is not the user's own chat, shows
    nothing."""
    from istota import db
    from istota.rooms import private_replies

    placeholders = ", ".join("?" for _ in surfaces)
    task = conn.execute(
        "SELECT id, conversation_token FROM tasks "
        f"WHERE user_id = ? AND cron_md_digest = ? AND source_type IN ({placeholders}) "
        "ORDER BY id DESC LIMIT 1",
        (user_id, digest, *surfaces),
    ).fetchone()
    if task is None:
        return None
    if surfaces == _CARD_SOURCE_TYPES:
        private = db.is_private_room_of(conn, task["conversation_token"], user_id)
    else:
        private = private_replies.draft_review_destination(
            conn, task["conversation_token"], user_id,
        ) is not None
    return task if private else None


def decide_declared(
    conn: sqlite3.Connection,
    user_id: str,
    subject: str,
    approve: bool,
    entries: "Iterable[str]",
    digest: str,
    *,
    ceiling: str,
    decided_via: str,
    skill_index: "Mapping[str, object] | None" = None,
    operator: OperatorEndpoints | None = None,
) -> None:
    """Approve or deny every declared request at once, on the caller's transaction.

    A writer, held to the same short list as `add_grant`. `entries` is the set the page
    showed and must equal `open_declared` now, or `RequestsChanged`, so nothing is
    decided that the owner did not see and a runtime refusal is never covered. A raised
    reach needs `digest`, the text the page showed, checked before anything is written.
    Any refusal raises, and the caller's rollback leaves every entry as it was.
    """
    shown = sorted(set(entries))
    if not shown or shown != open_declared(conn, user_id, subject):
        raise RequestsChanged("This job's requests have changed. Reload the page and read them again.")
    access = [entry for entry in shown if entry in ACCESS_REQUESTS]
    if not approve:
        for entry in shown:
            dismiss_refused(conn, user_id, subject, entry)
        return
    if access:
        row = job_row_by_subject(conn, user_id, subject)
        if row is None:
            raise EntryRefused("There is no such job.")
        check_job_text(row, digest)
    for entry in shown:
        if entry in ACCESS_REQUESTS:
            continue
        parsed = add_grant(
            conn, user_id, subject, entry,
            decided_via=decided_via, skill_index=skill_index, operator=operator,
        )
        clear_refused(conn, user_id, subject, parsed.text)
    for kind in access:
        set_job_access(
            conn, user_id, subject, kind, digest,
            reach=None, ceiling=ceiling, decided_via=decided_via,
        )


def has_open_refusal(conn: sqlite3.Connection, user_id: str, subject: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM egress_refused WHERE user_id = ? AND subject = ? AND dismissed = 0 LIMIT 1",
        (user_id, subject),
    ).fetchone()
    return row is not None


def job_row_by_subject(
    conn: sqlite3.Connection, user_id: str, subject: str,
) -> sqlite3.Row | None:
    """The user's own job row a `cron:` subject names, or None."""
    if not subject.startswith("cron:"):
        return None
    return conn.execute(
        f"SELECT {_JOB_ROW_COLUMNS} FROM scheduled_jobs WHERE user_id = ? AND name = ?",
        (user_id, subject[len("cron:"):]),
    ).fetchone()


def subject_exists(conn: sqlite3.Connection, user_id: str, subject: object) -> bool:
    """Whether this user owns a live thing this subject names. A closed assignment
    will not wake again, so nothing is left to decide about it."""
    if not _valid_subject(subject):
        return False
    kind, _, rest = str(subject).partition(":")
    if kind == "cron":
        return job_row_by_subject(conn, user_id, str(subject)) is not None
    return conn.execute(
        "SELECT 1 FROM assignments WHERE user_id = ? AND id = ? "
        "AND state NOT IN ('completed', 'abandoned')",
        (user_id, rest),
    ).fetchone() is not None


def subject_label(subject: str) -> str:
    """A subject in words. A job name is the owner's, or a limited task's, so whoever
    draws this treats it as text."""
    if subject == CHAT_SUBJECT:
        return "Your chats"
    kind, _, rest = subject.partition(":")
    if kind == "cron":
        return f"Scheduled job: {rest}"
    return f"Assignment {rest}"


def job_state(grants: frozenset[str], row: "sqlite3.Row | None") -> str:
    """What a job runs as now, in `scopes._egress_for`'s order: an approved `public`
    the row asks for, then an approved `open`. Anything else is limited."""
    if row is None:
        return "limited"
    digest = job_digest(row)
    if row["reach"] == "public" and f"public:{digest}" in grants:
        return "public"
    if f"open:{digest}" in grants and reach_permits(row["reach"], "open"):
        return "open"
    return "limited"


def job_run_state(row: "Mapping | sqlite3.Row") -> str:
    """Whether the scheduler fires this job, by `db.get_enabled_scheduled_jobs`'s rule.
    A job both disabled and suspended reads as disabled, the state someone chose."""
    if not row["enabled"]:
        return JOB_DISABLED
    if row["file_error"]:
        return JOB_UNREADABLE
    return JOB_SUSPENDED if row["auto_disabled_at"] else JOB_RUNNING


def list_subject_names(conn: sqlite3.Connection, user_id: str) -> list[str]:
    """Every subject this user can see on the page, sorted.

    Their jobs, their assignments still running, and whatever else has a row. A `_module.*` job is the module's and shows only with an open refusal,
    which needs somewhere to be answered. The upgrade seed gave those rows a grant that
    does nothing, since a module's skills are `local`, so a grant does not show one.
    """
    module_subject = cron_subject(MODULE_JOB_PREFIX)
    names = set()
    for row in conn.execute(
        "SELECT name FROM scheduled_jobs WHERE user_id = ? AND substr(name, 1, 8) != '_module.'",
        (user_id,),
    ):
        names.add(cron_subject(row[0]))
    for row in conn.execute(
        "SELECT id FROM assignments WHERE user_id = ? AND state NOT IN ('completed', 'abandoned')",
        (user_id,),
    ):
        names.add(f"assignment:{row[0]}")
    for table in ("egress_grants", "egress_refused"):
        for row in conn.execute(f"SELECT DISTINCT subject FROM {table} WHERE user_id = ?", (user_id,)):
            if row[0].startswith(module_subject) and not has_open_refusal(conn, user_id, row[0]):
                continue
            if subject_exists(conn, user_id, row[0]):
                names.add(row[0])
    return sorted(names)


def _mail_posture_view(row: sqlite3.Row) -> dict:
    """How the job answers mail as its row reads now, and how it would with
    ``mail_posture`` unset, so the page can say what an explicit `owner` gave up."""
    from istota.mail import job_posture

    precheck = row["precheck"] or ""
    send_mail = row["send_mail"] or SEND_MAIL_HELD
    return {
        "mail_posture_effective": job_posture.effective(
            precheck=precheck, send_mail=send_mail, mail_posture=row["mail_posture"] or "",
        ),
        "mail_posture_default": (
            job_posture.derived(precheck=precheck, send_mail=send_mail)
            if precheck else job_posture.OWNER
        ),
    }


def describe_subject(
    conn: sqlite3.Connection, user_id: str, subject: str, *, ceiling: str = REACH_LIMITED,
    broker: bool = True,
) -> dict:
    """One subject as the page and `istota egress list` show it. Hostnames and job
    text are for the owner's own session or the operator's terminal, and are data.

    `waiting_on` lists a `once` job's declared entries while it holds its fire, a
    dismissed one included, since the job waits on it all the same. A job the scheduler
    is not firing is waiting on nothing here. `by_default` is the state a limited job
    runs in anyway, because the ceiling covers it. With the credential `broker` off a
    credential request is left out: the page has nothing to answer it with.
    """
    grants = grants_for(conn, user_id, subject)
    row = job_row_by_subject(conn, user_id, subject)
    refused = [
        {
            "entry": item["entry"],
            "hits": item["hits"],
            "last_seen": item["last_seen"],
            "origin": request_origin(item["entry"], item["origin"], row),
            "dropped_approval": _dropped_approval(item, row),
        }
        for item in list_refused(conn, user_id, subject)
        if not item["dismissed"]
        and (broker or requested_credential(item["entry"]) is None)
    ]
    job = None
    waiting_on: list[str] = []
    by_default = None
    if row is not None and job_state(grants, row) == "limited":
        by_default = {POSTURE_PUBLIC: "public", REACH_FULL: "open"}.get(
            unapproved_reach(row["reach"], ceiling),
        )
    if row is not None:
        # The Access dialog approves this text, so nothing in it may be invisible (#982).
        shown = {column: visible_text(row[column] or "") for column in SHOWN_COLUMNS}
        run_state = job_run_state(row)
        waiting = run_state == JOB_RUNNING and once_job_waiting(
            conn, user_id, row["name"], ceiling=ceiling, broker=broker,
        )
        limited = job_state(grants, row) == "limited"
        # A job waiting on its `reach` waits on that approval whatever its hosts say.
        if waiting and not (limited and _waits_on_reach(row, ceiling)):
            if limited and unapproved_reach(row["reach"], ceiling) == REACH_LIMITED:
                waiting_on = _unmet_access(row, grants)
            if broker:
                waiting_on += _unmet_credentials(row, grants)
        job = {
            "run_state": run_state,
            "once": bool(row["once"]),
            "waiting": waiting,
            "digest": job_digest(row),
            "reach": row["reach"],
            # A module's row is in nobody's CRON.md, so it has no `reach` to choose.
            "settable": not row["name"].startswith(MODULE_JOB_PREFIX),
            "needs_approval": {
                kind: unapproved_reach(ACCESS_REACH[kind], ceiling) != ACCESS_REACH[kind]
                for kind in ACCESS_REQUESTS
            },
            "mail_approved": f"{MAIL_REQUEST}:{job_digest(row)}" in grants,
            **_mail_posture_view(row),
            **shown,
            "hidden_characters": any(shown[column] != (row[column] or "") for column in shown),
            "publish_shared_kv_trusted": bool(row["publish_shared_kv_trusted"]),
        }
    return {
        "subject": subject,
        "kind": subject.partition(":")[0],
        "label": subject_label(subject),
        "state": job_state(grants, row),
        "by_default": by_default,
        "hosts": sorted(_entries_of_kind(grants, *HOST_KINDS)),
        "skills": sorted(_entries_of_kind(grants, "skill")),
        "approvals": sorted(
            text for text in grants if text.partition(":")[0] in JOB_REQUESTS
        ),
        "credentials": sorted(approved_credentials(grants, row)),
        "credentials_unavailable": (
            CREDENTIAL_BARS.get(credential_bar(row) or "", "") if row is not None else ""
        ),
        "job": job,
        "waiting_on": waiting_on,
        "needs_decision": bool(refused),
        "refused": refused,
    }


def open_job_counts(conn: sqlite3.Connection) -> tuple[int, int]:
    """How many jobs hold full access, for `doctor`: those the scheduler fires, then
    those it does not, whose approval applies again once they are started. A digest is
    computed here, so a stale grant does not count, nor does a module's own row, whose
    grant from the seed does nothing, nor a job whose approved `public` comes first."""
    grants: dict[tuple[str, str], set[str]] = {}
    for row in conn.execute("SELECT user_id, subject, entry FROM egress_grants"):
        grants.setdefault((row[0], row[1]), set()).add(row[2])
    running = stopped = 0
    for job in conn.execute(
        f"SELECT user_id, {_JOB_ROW_COLUMNS} FROM scheduled_jobs "
        "WHERE substr(name, 1, 8) != '_module.'"
    ):
        entries = frozenset(grants.get((job["user_id"], cron_subject(job["name"])), ()))
        if job_state(entries, job) != "open":
            continue
        if job_run_state(job) == JOB_RUNNING:
            running += 1
        else:
            stopped += 1
    return running, stopped


def raise_refused_bell(
    config, conn: sqlite3.Connection, user_id: str, subjects: list[str],
) -> None:
    """Open or bump one bell row per subject that still exists, then push what is new.

    Called by the CRON.md sync and at task end, both in the daemon, with no
    transaction open. A task can end after its job was deleted or its assignment
    closed, and nothing would close a row raised then. Never raises and logs no name:
    a job name is model-writable.
    """
    from istota.notifications import store
    from istota.notifications.resolvers import egress_refused

    try:
        results = [
            egress_refused.write(conn, user_id, subject)
            for subject in subjects
            if subject_exists(conn, user_id, subject)
        ]
        conn.commit()
        store.deliver_pending(config, results)
    except Exception as exc:  # noqa: BLE001 — logging never decides
        logger.warning("egress_bell_failed user=%s: %s", user_id, type(exc).__name__)
