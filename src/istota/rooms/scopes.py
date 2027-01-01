"""What a task in a shared room may reach, and the room-scoped answers beside it.

A turn runs with its sender's reach (ISSUE-576). A member's turn in a shared
room reaches everything it would in their private room: asking in a room they
know others read is the decision that the answer may be read there, so there is
no per-room grant to make first. A guest's turn (emissary mode, multiplayer D2)
runs as the room's host at room-safe reach: the guest has no data of their own
and the host asked nothing, so every scope is withheld. So does a task nobody
asked in the room, such as a subtask whose conversation is a shared room. A
member's own cron job or briefing aimed at a room they are in counts as that
member asking (ISSUE-594). A scope is a skill
whose manifest says ``shared_room: private`` (the default), or one of the two
synthetic scopes that are not skills:

- ``files``: the workspace, ``{mount}/Users/{user_id}``, and the per-resource
  mounts, which the sandbox binds only when this is not withheld.
- ``memory``: ``USER.md``, dated memories, recalled memories, playbooks,
  knowledge-graph facts and per-skill overlays.

A ``shared_room: safe`` skill is never a scope, and the room's own
``CHANNEL.md`` is shared by construction. What is withheld is enforced by what
the task can reach, at the seams ``execute_task`` and ``task_env`` apply it to.

What a member's turn in a shared room loses is the *ambient* part of their
memory, which reaches the prompt without being asked for (`ambient_memory_off`):
the memory skill stays, so a member who asks for a note gets it.

A correspondent's turn (`turn_author`: mail somebody else wrote, on an email
thread room or roomless) is a third posture. It runs as the host and withholds
every scope except a short allowlist (`correspondent_scopes`), so a skill added
later starts out of reach. The host's standing instructions, `USER.md` and
per-skill overlays, load although ``memory`` is withheld
(`Reach.standing_memory_loads`), since they are fixed text the host wrote,
unless the user's ``correspondent_user_md`` leaves them out (by default when
they answer unknown senders, `mail.correspondence`). The rest of their memory
does not: the correspondent's mail would be the search
query and the reply a way out. The native web tools go too unless the user
allowed `web` (`Reach.web_tools_load`). The reply itself goes through the
unchanged outbound gate. The host's own tasks on a thread room withhold nothing.

A weak-surface turn (`is_weak_turn`: SMS, or any subtask or `!retry` copy of
one, #1127) is a fourth. Its author stays ``own``, so every reader asking
whether the turn is the user's keeps its answer, and the narrowing is in the
withheld set alone: everything but `weak_turn_scopes`, so the task gets its own
temp dir, no vault and the isolated browser profile. `USER.md` and overlays
load, as on a correspondent's turn, and the rest of the memory does not, since
the text is the query and the reply goes to whoever holds the number. The
native web tools stay.

A scheduled job answering a connected account's mail as a correspondent
(`job_mail_posture`, `mail.job_posture`) is a fifth. It is the user's own
job, so its author stays ``own``, and it reaches what a correspondent's turn
reaches, never `google_workspace` or the room's notes, under the job's own
egress limit. It is bound to the message its precheck found
(`Reach.mail_trigger`); without that it does not run.
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Callable, Collection, Iterator, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal

from istota import db
from istota.browser.owner import BRIEFINGS_IDENTITY
from istota.rooms import egress, site_rules
from istota.sandbox.user_scope import ROOM_NOTES_WITHHELD

if TYPE_CHECKING:
    from istota.config import Config

logger = logging.getLogger(__name__)

SYNTHETIC_SCOPES = ("files", "memory")

TurnAuthor = Literal["own", "guest", "correspondent"]

# Far above `scheduler.max_subtask_depth`; a chain this long is not trusted.
_TURN_CHAIN_LIMIT = 64

#: What a correspondent's turn keeps. `email` for its body, the reply format;
#: `skills` so a widened menu skill can be opened; `transcribe` and `whisper`
#: read the mail's own staged attachments, and `markets` public data, so none
#: makes anything private readable by the sender who reads the reply.
CORRESPONDENT_DEFAULT_SCOPES = frozenset({"email", "skills", "transcribe", "whisper", "markets"})

#: What a weak-surface turn keeps. `assignment` gates its own verbs on assurance
#: (#851); `calendar` and `markets` are what a phone is asked most; `skills`
#: opens a menu body; `transcribe` and `whisper` read the turn's own staged
#: attachments; `webui` gives links to the page that can approve.
WEAK_TURN_DEFAULT_SCOPES = frozenset(
    {"assignment", "calendar", "markets", "skills", "transcribe", "whisper", "webui"}
)

#: (setting, user, name) already warned about, so a stale setting is one line
#: per process rather than one per seam per task.
_warned_scope_names: set[tuple[str, str, str]] = set()


@dataclass(frozen=True)
class CorrespondentAllowance:
    """What a correspondent's or a weak turn may reach. ``web`` names the native
    web tools, which are not a scope; a weak turn has them regardless and never
    sets it. ``user_md`` is whether a correspondent's turn loads `USER.md` and
    overlays, off unless `correspondent_scopes` decided it; a weak turn loads
    them regardless."""

    scopes: frozenset[str] = frozenset()
    web: bool = False
    user_md: bool = False


@dataclass(frozen=True)
class Reach:
    """One task's withheld set and the posture it was derived under.

    The set alone cannot say "`memory` withheld, but `USER.md` and overlays
    load", nor carry the allowance's ``web``.
    """

    withheld: frozenset[str]
    author: TurnAuthor
    allowance: CorrespondentAllowance = CorrespondentAllowance()
    #: False only for an own task that holds the user's private data and is
    #: attended or runs an approved `open` job: nothing else may drive a browser
    #: signed in to their accounts (#899).
    isolated_browser: bool = True
    #: Where this task may send bytes. None: any public host. Otherwise the hosts
    #: its owner approved (`rooms.egress`). Every egress seam reads this.
    egress_hosts: frozenset[str] | None = None
    #: The part of `withheld` that is there only because this task is limited to
    #: those hosts: each `external` skill with no `skill:` grant.
    egress_withheld: frozenset[str] = frozenset()
    #: What a limited task's refusals hang on, for naming the page that answers them.
    #: None where nothing can be granted, or on any task that is not limited.
    egress_subject: str | None = None
    #: Hosts added to the shell's default list while `egress_hosts` is None, which
    #: widens WebFetch and leaves the CONNECT list alone: a Full job's own host and
    #: endpoint grants (#1335), and on a user's own chat turn the hosts an admin
    #: approved for their chats (`egress.CHAT_SUBJECT`). On both also the sites an admin
    #: allowed for everyone (`site_rules`), where nothing is withheld. The checkpoint
    #: drops most of its address checks for a plain name in here. Empty on a limited
    #: task, whose grants are the limit, on a chat turn with anything withheld, and on a
    #: public job or a job's correspondent posture: those run on input strangers wrote
    #: with open WebFetch, and an endpoint grant would hand them the LAN.
    granted_hosts: frozenset[str] = frozenset()
    #: An approved public job, or a subtask or `!retry` copy of one: the research
    #: posture on the job's own identity and room. It holds nothing private, which
    #: is why `egress_hosts` is None. Decided once per occurrence and kept on its
    #: row (`job_posture`).
    public: bool = False
    #: A weak-surface turn (`is_weak_turn`): author ``own``, everything withheld
    #: but `allowance.scopes`, and `USER.md` and overlays still loaded.
    weak: bool = False
    #: A limited job whose owner approved its exact text to send mail under their
    #: Sending mail setting (`egress.mail_policy_approved`). Without it a limited
    #: task's mail is all held. Meaningless while `egress_hosts` is None.
    send_mail_policy: bool = False
    #: The message a job answering a connected account's mail is bound to, from its
    #: occurrence's stored trigger (`job_mail_posture`): the correspondent posture.
    #: Its author stays ``own``; what it may reach is `allowance` alone.
    mail_trigger: Mapping[str, object] | None = field(default=None, hash=False)
    #: On that posture, whether the job may read its Gmail account through the email
    #: skill: open egress, or a `skill:google_workspace` grant. `google_workspace`
    #: itself stays withheld, so this is the only place that grant shows.
    posture_gmail: bool = False
    #: Why this task may not run at all, or None. Set with every scope withheld.
    refusal: str | None = None

    @property
    def restricted(self) -> bool:
        """Whether this task takes the restricted posture: its own temp dir, no
        vault. That is for a task whose input somebody else wrote or nobody asked
        for. A limited job loses named skills and is otherwise the user's own."""
        return bool(self.withheld - self.egress_withheld)

    @property
    def standing_memory_loads(self) -> bool:
        """Whether `USER.md` and per-skill overlays may reach this task."""
        if self.weak:
            return True
        if self.author == "correspondent" or self.mail_trigger is not None:
            return self.allowance.user_md
        return "memory" not in self.withheld

    @property
    def web_tools_load(self) -> bool:
        """Whether the native web tools reach this task. A query or a URL is an
        outbound action, which a guest's turn never takes and a correspondent's
        takes only where the user allowed `web`."""
        if self.author == "correspondent" or self.mail_trigger is not None:
            return self.allowance.web
        return self.author != "guest"


#: Research tasks run as `__briefings__` behind the executor's research gate:
#: a group edition's research, and an agent shared block's whole run.
BRIEFING_RESEARCH_SOURCE_TYPES = frozenset({"group_briefing_research", "shared_block_research"})

#: All research and a public job keep. `browse` is what they are for, `skills` opens
#: its body and `untrusted_input` is its companion. `writing` is advice with no
#: program, and people read what both write.
PUBLIC_KEPT_SKILLS = frozenset({"browse", "skills", "untrusted_input", "writing"})

#: A public job also keeps `sensitive_actions`: it keeps its room, so it can park,
#: and that skill's `ask` verb can only add a park. Research has no room.
PUBLIC_JOB_KEPT_SKILLS = PUBLIC_KEPT_SKILLS | {"sensitive_actions"}


#: Off the menu and off the proxy in an incognito room (ISSUE-892), and their
#: CLIs refuse there as well. The `memory` skill stays, for the room's own
#: CHANNEL.md. Not scopes: withholding one would give the task a restricted
#: temp dir, which is for input somebody else wrote.
INCOGNITO_DISABLED_SKILLS = frozenset(
    {"memory_search", "kv", "relay", "room", "rooms", "assignment", "relics", "network_access"}
)


def is_briefing_research(task: "db.Task") -> bool:
    return task.source_type in BRIEFING_RESEARCH_SOURCE_TYPES or task.user_id == BRIEFINGS_IDENTITY


def scope_names(skill_index: Mapping[str, object]) -> list[str]:
    """Every scope: private skills, then the two synthetic."""
    private = sorted(
        name for name, meta in skill_index.items()
        if getattr(meta, "shared_room", "private") != "safe"
        and name not in SYNTHETIC_SCOPES
    )
    return [*private, *SYNTHETIC_SCOPES]


def all_scopes(skill_index: Mapping[str, object]) -> frozenset[str]:
    """Every scope, which is what a restricted task withholds."""
    return frozenset(scope_names(skill_index))


def correspondent_scopes(
    conn: sqlite3.Connection | None,
    user_id: str,
    *,
    skill_index: Mapping[str, object],
    config: "Config | None" = None,
    task: "db.Task | None" = None,
) -> CorrespondentAllowance:
    """What ``user_id``'s correspondents' turns keep: the default set and the
    user's widening, of the scopes this index has, and whether `USER.md` and
    overlays load (`_correspondent_user_md`, for ``task`` when given).

    The writers refuse the names no setting may widen; this drops them too, since
    a hand-edited row reaches here unchecked. An unknown name is a typo or a
    removed skill. `wallet.policy` passes an empty index, against which every
    name looks unknown, so that case is not worth a warning.
    """
    from istota.user_profiles import (
        CORRESPONDENT_REFUSED_SCOPES,
        stored_correspondent_scopes,
    )

    scopes, tokens = _allowance(
        conn, user_id, skill_index=skill_index,
        default=CORRESPONDENT_DEFAULT_SCOPES,
        refused=CORRESPONDENT_REFUSED_SCOPES,
        read_stored=stored_correspondent_scopes,
        setting="correspondent_scopes",
        tokens=frozenset({"web"}),
    )
    return CorrespondentAllowance(
        scopes=scopes, web="web" in tokens,
        user_md=_correspondent_user_md(conn, user_id, config, task),
    )


def _correspondent_user_md(
    conn: sqlite3.Connection | None, user_id: str, config: "Config | None",
    task: "db.Task | None",
) -> bool:
    """`mail.correspondence.correspondent_loads_user_md` over the profile row,
    read here as the widening is, never the ``config.users`` snapshot. ``config``
    supplies only the install default; without it, or when the row cannot be
    read, the answer can only leave the profile out. So does a ``task`` whose
    `_answered_unknown_turn`, or a user whose `keepers.is_kept`, cannot be read."""
    from istota.mail.correspondence import correspondent_loads_user_md
    from istota.notifications.keepers import is_kept
    from istota.user_profiles import stored_correspondence_choices

    stored = ("", "") if conn is None else stored_correspondence_choices(conn, user_id)
    if stored is None:
        return False
    answered = unmonitored = False
    if conn is not None and task is not None:
        try:
            unmonitored = is_kept(conn, config, user_id)
            answered = _answered_unknown_turn(conn, task)
        except Exception as exc:
            logger.warning(
                "room_scopes: could not read who task %s answers, "
                "leaving USER.md out: %s", task.id, exc,
            )
            return False
    answering, user_md = stored
    return correspondent_loads_user_md(
        config, answer_unknown_senders=answering, correspondent_user_md=user_md,
        user_id=user_id, answered_unknown=answered, unmonitored=unmonitored,
    )


def _answered_unknown_turn(conn: sqlite3.Connection, task: "db.Task") -> bool:
    """Whether ``task`` answers a stranger let in without a yes: its room was
    minted by such a mail (`db.room_answered_unknown`), or a link of its chain
    is one (`processed_emails.answered_unknown`; a `!retry` copy of a roomless
    one). A broken chain counts. Decided from the admission rather than the
    user's current answering setting, which may have been turned off since.
    Raises what the reads raise."""
    token = canonical_token(conn, task.conversation_token)
    if token is not None and db.room_answered_unknown(conn, token):
        return True
    for link in _turn_chain(conn, task):
        if link is None:
            return True
        if conn.execute(
            "SELECT 1 FROM processed_emails WHERE task_id = ? AND answered_unknown = 1",
            (link.id,),
        ).fetchone():
            return True
    return False


def weak_turn_scopes(
    conn: sqlite3.Connection | None,
    user_id: str,
    *,
    skill_index: Mapping[str, object],
) -> frozenset[str]:
    """What ``user_id``'s weak-surface turns keep: `WEAK_TURN_DEFAULT_SCOPES` and
    the user's widening (`user_profiles.weak_turn_scopes`), of the scopes this
    index has. No ``web`` token, since the native web tools are always on for a
    weak turn; a stored ``web`` is an unknown name.

    As for `correspondent_scopes`, a refused name a hand-edited row carries is
    dropped here too.
    """
    from istota.user_profiles import (
        WEAK_TURN_REFUSED_SCOPES,
        stored_weak_turn_scopes,
    )

    scopes, _tokens = _allowance(
        conn, user_id, skill_index=skill_index,
        default=WEAK_TURN_DEFAULT_SCOPES,
        refused=WEAK_TURN_REFUSED_SCOPES,
        read_stored=stored_weak_turn_scopes,
        setting="weak_turn_scopes",
    )
    return scopes


def _allowance(
    conn: sqlite3.Connection | None,
    user_id: str,
    *,
    skill_index: Mapping[str, object],
    default: frozenset[str],
    refused: Collection[str],
    read_stored: Callable[[sqlite3.Connection, str], list[str]] | None,
    setting: str,
    tokens: frozenset[str] = frozenset(),
) -> tuple[frozenset[str], frozenset[str]]:
    """The shared body of the per-user allowlists: ``(scopes, tokens)``.

    ``scopes`` is the default plus the stored widening, less ``refused``, of the
    scopes this index has. ``tokens`` are the stored names in ``tokens``, which
    are not scopes (`correspondent_scopes`' ``web``). A refused or unknown name
    is dropped with one warning per process.
    """
    widening: set[str] = set()
    if conn is not None and read_stored is not None:
        widening = set(read_stored(conn, user_id))
    found_tokens = frozenset(widening & tokens)
    widening -= tokens
    known = all_scopes(skill_index)
    dropped = widening & set(refused)
    widening -= dropped
    for name in sorted(dropped):
        _warn_about_scope_name(setting, user_id, name, "may not be widened")
    if skill_index:
        for name in sorted(widening - known):
            _warn_about_scope_name(setting, user_id, name, "is not a scope")
    return (default | widening) & known, found_tokens


def _warn_about_scope_name(setting: str, user_id: str, name: str, why: str) -> None:
    if (setting, user_id, name) in _warned_scope_names:
        return
    _warned_scope_names.add((setting, user_id, name))
    logger.warning(
        "room_scopes: %s for %s names %r, which %s; dropped",
        setting, user_id, name, why,
    )


def withheld_for_task(
    conn: sqlite3.Connection | None,
    task: "db.Task",
    *,
    skill_index: Mapping[str, object],
    own_addresses: Collection[str] | None = None,
) -> frozenset[str]:
    """What one task may not reach: `reach_for_task`'s set, for the callers
    that read nothing else."""
    return reach_for_task(
        conn, task, skill_index=skill_index, own_addresses=own_addresses,
    ).withheld


def reach_for_task(
    conn: sqlite3.Connection | None,
    task: "db.Task",
    *,
    skill_index: Mapping[str, object],
    own_addresses: Collection[str] | None = None,
    config: "Config | None" = None,
    strict: bool = False,
) -> Reach:
    """What one task may not reach and who wrote its turn, from its own row.
    The one derivation the executor's reach seams and the `skills` CLI's guard
    both read.

    Every scope on a guest's turn. All but the allowlist on a correspondent's
    (`correspondent_scopes`), with a room or without one, and on a weak-surface
    turn (`is_weak_turn`, `weak_turn_scopes`), whose author stays ``own``. Every scope, too, on
    a task in a room more than one human reads that no member asked there: one
    with no origin surface (a subtask, a CLI task, a heartbeat) unless it is
    the user's own cron job or briefing and the user is a current member. Such
    a task's answer lands in the room with no member asking, so the consent a
    member's turn carries does not reach it. Nothing otherwise: a member's turn
    runs at full reach in every room (ISSUE-576), and the host's own tasks in
    an email thread room withhold nothing (`is_email_thread_room`).

    An own task that is unattended and holds private data is limited as well
    (`_egress_for`): `egress_hosts` is what its owner approved, and each `external`
    skill with no `skill:` grant joins the set (`Reach.egress_withheld`). A job its
    owner approved as public has open web and holds nothing (`Reach.public`), asked
    first, so an owner who has approved both `public` and `open` gets the narrower.

    An own task that descends from an attended turn has open egress, and with nothing
    withheld the hosts an admin approved for the user's chats, and the sites allowed for
    everyone (`Reach.granted_hosts`).

    ``conn`` is ``None`` for a database that does not exist, which holds no
    room. ``own_addresses`` is `turn_author`'s, and the default can only misread
    the user's own mail as a correspondent's. ``config`` is `correspondent_scopes`',
    and without it a correspondent's turn loads `USER.md` only where the user
    chose that. Any error reading the turn or the
    room withholds every scope, and an unreadable author loads no standing
    memory. ``strict`` raises those errors instead, for a caller whose closed
    side is not a guest's reach: that carries no ``egress_hosts``, so it reads
    as unlimited to the mail decision (`mail.send.task_mail_limits`).
    """
    if is_briefing_research(task):
        return Reach(_public_withheld(skill_index), "own")
    if task.guest_participant_id is not None:
        return Reach(all_scopes(skill_index), "guest")
    try:
        author = turn_author(conn, task, own_addresses=own_addresses)
    except Exception as exc:
        if strict:
            raise
        logger.warning(
            "room_scopes: could not read who wrote task %s, withholding every "
            "scope: %s", task.id, exc,
        )
        return Reach(all_scopes(skill_index), "guest")
    if author == "guest":
        return Reach(all_scopes(skill_index), "guest")
    if author == "correspondent":
        allowance = correspondent_scopes(
            conn, task.user_id, skill_index=skill_index, config=config, task=task,
        )
        return Reach(all_scopes(skill_index) - allowance.scopes, author, allowance)
    try:
        weak = is_weak_turn(conn, task)
    except Exception as exc:
        if strict:
            raise
        logger.warning(
            "room_scopes: could not read whether task %s is a weak turn, "
            "withholding every scope: %s", task.id, exc,
        )
        return Reach(all_scopes(skill_index), "guest")
    if weak:
        kept = weak_turn_scopes(conn, task.user_id, skill_index=skill_index)
        return Reach(
            all_scopes(skill_index) - kept, "own",
            CorrespondentAllowance(scopes=kept), weak=True,
        )
    try:
        mail_posture, trigger = job_mail_posture(conn, task)
    except Exception as exc:
        if strict:
            raise
        logger.warning(
            "room_scopes: could not read whether task %s answers mail as a "
            "correspondent, withholding every scope: %s", task.id, exc,
        )
        return Reach(all_scopes(skill_index), "guest")
    if mail_posture:
        return _mail_posture_reach(conn, task, trigger, skill_index=skill_index, config=config)
    posture = _job_posture_narrowing(conn, task)
    if posture == "public":
        return Reach(
            _public_withheld(skill_index, kept=PUBLIC_JOB_KEPT_SKILLS) | {ROOM_NOTES_WITHHELD},
            "own", public=True,
        )
    if posture == "unknown" and (conn is None or _is_descendant(conn, task)):
        return Reach(all_scopes(skill_index), "own", egress_hosts=frozenset())
    withheld = _withheld_from_own_task(conn, task, skill_index)
    egress_hosts, granted_skills, subject = _egress_for(conn, task)
    if egress_hosts is None:
        # A withheld scope means nobody asked in this room, so it is not a chat turn.
        reads_grants = subject != egress.CHAT_SUBJECT or not withheld
        return Reach(
            withheld, "own", isolated_browser=bool(withheld),
            granted_hosts=(
                _open_grant_hosts(conn, task.user_id, subject, everyones=not withheld)
                if reads_grants else frozenset()
            ),
        )
    egress_withheld = _external_skills(skill_index) - granted_skills - withheld
    return Reach(
        withheld | egress_withheld, "own", isolated_browser=True,
        egress_hosts=egress_hosts, egress_withheld=egress_withheld, egress_subject=subject,
        send_mail_policy=_send_mail_policy(conn, task),
    )


#: Never reached by a job's correspondent posture, whatever the allowance says: the
#: Gmail scope of the user's Google token also reaches Drive and the rest, so Gmail
#: goes through the email skill's own channel alone.
_MAIL_POSTURE_WITHHELD = frozenset({"google_workspace", ROOM_NOTES_WITHHELD})


def job_mail_posture(
    conn: sqlite3.Connection | None, task: "db.Task",
) -> tuple[bool, dict | None]:
    """Whether this task answers mail as its job's correspondent, and the trigger
    it is bound to (None where the occurrence carries none that parses).

    Read from the decision root, so a subtask or `!retry` copy answers with its
    occurrence, and only for a prompt occurrence: the precheck task reads the
    account as the job's own limited task. The job's row decides
    (`mail.job_posture.effective`). A row that went while the occurrence was queued
    leaves the trigger to say a stranger's mail is in it. Raises what the reads
    raise.
    """
    from istota.mail import job_posture

    if conn is None:
        return False, None
    root = _decision_root(conn, task)
    if not is_occurrence(root) or root.job_phase == db.JOB_PHASE_PRECHECK:
        return False, None
    row = egress.job_row(conn, root)
    if row is None:
        if root.trigger_key is None:
            return False, None
    elif job_posture.effective(
        precheck=row["precheck"] or "", send_mail=row["send_mail"] or "",
        mail_posture=row["mail_posture"] or "",
    ) != job_posture.CORRESPONDENT:
        return False, None
    return True, job_posture.parse_trigger(root.trigger_key)


def in_job_mail_posture(conn: sqlite3.Connection | None, task: "db.Task") -> bool:
    """Whether ``task`` answers mail as its job's correspondent, True when that
    cannot be read.

    For the readers that admit a task into the user's memory by
    ``turn_author == "own"``: the posture keeps that author, and its answer was
    steered by a stranger's mail, so each of them asks this as well and fails
    closed.
    """
    try:
        return job_mail_posture(conn, task)[0]
    except Exception as exc:
        logger.warning(
            "room_scopes: could not read whether task %s answers mail as a "
            "correspondent, keeping it out of memory: %s", task.id, type(exc).__name__,
        )
        return True


def _mail_posture_reach(
    conn: sqlite3.Connection | None,
    task: "db.Task",
    trigger: dict | None,
    *,
    skill_index: Mapping[str, object],
    config: "Config | None",
) -> Reach:
    """A job's correspondent posture: the user's own turn, reaching what a
    correspondent's turn on the bot mailbox reaches and not `google_workspace` or
    the room's notes, under the job's egress limit. Without a trigger it does not
    run."""
    from istota.mail import job_posture

    every = all_scopes(skill_index)
    if trigger is None:
        return Reach(
            every | {ROOM_NOTES_WITHHELD}, "own", egress_hosts=frozenset(),
            refusal=job_posture.POSTURE_WITHOUT_TRIGGER,
        )
    allowance = correspondent_scopes(
        conn, task.user_id, skill_index=skill_index, config=config, task=task,
    )
    withheld = (every - allowance.scopes) | _MAIL_POSTURE_WITHHELD
    egress_hosts, granted_skills, subject = _egress_for(conn, task)
    egress_withheld: frozenset[str] = frozenset()
    send_mail_policy = False
    if egress_hosts is not None:
        egress_withheld = _external_skills(skill_index) - granted_skills - withheld
        send_mail_policy = _send_mail_policy(conn, task)
    return Reach(
        withheld | egress_withheld, "own", allowance, isolated_browser=True,
        egress_hosts=egress_hosts, egress_withheld=egress_withheld,
        egress_subject=subject if egress_hosts is not None else None,
        send_mail_policy=send_mail_policy, mail_trigger=trigger,
        posture_gmail=egress_hosts is None or "google_workspace" in granted_skills,
    )


def _public_withheld(
    skill_index: Mapping[str, object], *, kept: frozenset[str] = PUBLIC_KEPT_SKILLS,
) -> frozenset[str]:
    return frozenset(set(skill_index) - kept) | frozenset(SYNTHETIC_SCOPES)


JobPosture = Literal["public", "private", "unknown"]


def job_posture(conn: sqlite3.Connection, task: "db.Task") -> JobPosture:
    """What this task's occurrence was decided as, from its row, never asking the
    job again once it has answered: the row can change or go while the task runs,
    and a `once` job's goes ahead of the drain.

    `private` is what makes a missing job row mean something. A `once` job that ran
    as itself recorded `private`, and keeps its writes. `unknown` is an occurrence
    nobody decided whose job has gone, so no one can say what it held or read, and
    each reader narrows. Raises what the reads raise; each caller chooses its
    failure direction.
    """
    root = _decision_root(conn, task)
    stored = egress.stored_posture(conn, root.id)
    if stored == egress.POSTURE_PUBLIC:
        return "public"
    if stored == egress.POSTURE_PRIVATE:
        return "private"
    unapproved = egress.stored_unapproved(conn, root.id)
    if unapproved is not None:
        return "public" if unapproved == egress.POSTURE_PUBLIC else "private"
    if is_occurrence(root) and egress.job_row(conn, root) is None:
        return "unknown"
    return "public" if egress.public_job_approved(conn, root) else "private"


def is_public_job(conn: sqlite3.Connection, task: "db.Task") -> bool:
    """Whether this task's occurrence is a public job. Raises what the reads raise."""
    return job_posture(conn, task) == "public"


def _job_posture_narrowing(conn: sqlite3.Connection | None, task: "db.Task") -> JobPosture:
    """`job_posture`, where a failure narrows: the task falls through to
    `_egress_for`, which limits it."""
    if conn is None:
        return "private"
    try:
        return job_posture(conn, task)
    except Exception as exc:  # noqa: BLE001 — a read failure narrows
        logger.warning("egress_decide_failed task=%s: %s", task.id, type(exc).__name__)
        return "private"


def _is_descendant(conn: sqlite3.Connection, task: "db.Task") -> bool:
    return _decision_root(conn, task).id != task.id


def _external_skills(skill_index: Mapping[str, object]) -> frozenset[str]:
    return frozenset(
        name for name, meta in skill_index.items()
        if getattr(meta, "egress", "external") != "local"
    )


def _root_is_attended(root: "db.Task") -> bool:
    """Whether a person is there for this root task. TASKS.md is a surface and is
    not attended, because a limited task can write a line into it."""
    from .surfaces import origin_surface_for_source_type

    if root.source_type == "cli":
        return True
    surface = origin_surface_for_source_type(root.source_type)
    return surface is not None and surface != "istota_file"


def descends_from_chat(conn: sqlite3.Connection, task: "db.Task") -> bool:
    """Whether a person was there for the turn this task comes from, so that the user's
    chat hosts are about it. A job, an assignment wake and a TASKS.md line are not.
    Raises on a chain that cannot be read."""
    return _root_is_attended(_decision_root(conn, task))


def _egress_for(
    conn: sqlite3.Connection | None, task: "db.Task",
) -> tuple[frozenset[str] | None, frozenset[str], str | None]:
    """Where an own task may send bytes: ``(hosts, granted skills, subject)``, with None
    hosts for any public host. A subtask or `!retry` copy has its root's answer. An
    open job still names its subject, for `Reach.granted_hosts`, and so does an attended
    root, whose subject is the user's own chats; a research root names none.

    `reach_for_task` has already asked about a public job, whose posture is more
    than an answer here. Reading the grants can fail only toward the empty set.
    """
    if conn is None:
        return frozenset(), frozenset(), None
    try:
        root = _decision_root(conn, task)
        if is_briefing_research(root):
            return None, frozenset(), None
        if _root_is_attended(root):
            return None, frozenset(), egress.CHAT_SUBJECT
        if (
            egress.job_approved(conn, root, "open")
            or egress.stored_unapproved(conn, root.id) == egress.REACH_FULL
        ):
            return None, frozenset(), egress.subject_for(conn, root)
        subject = egress.subject_for(conn, root)
        return (
            egress.approved_hosts(conn, task.user_id, subject),
            egress.approved_skills(conn, task.user_id, subject),
            subject,
        )
    except Exception as exc:  # noqa: BLE001 — a read failure narrows
        logger.warning("egress_decide_failed task=%s: %s", task.id, type(exc).__name__)
        return frozenset(), frozenset(), None


def _open_grant_hosts(
    conn: sqlite3.Connection | None, user_id: str, subject: str | None, *, everyones: bool,
) -> frozenset[str]:
    """The host and endpoint grants of a subject with open egress: an open job, or a
    user's own chats. ``everyones`` adds the sites an admin allowed for everyone, which a
    full-access job that nobody asked in its room does not get: its owner approved the
    others for it. Research, and a job whose row is gone, have no subject and get neither.
    A read failure keeps none: the task still has the default list."""
    if conn is None or subject is None:
        return frozenset()
    try:
        hosts = egress.approved_hosts(conn, user_id, subject)
        return hosts | site_rules.read(conn, user_id).allowed if everyones else hosts
    except Exception as exc:  # noqa: BLE001 — a read failure narrows
        logger.warning("egress_decide_failed subject_read: %s", type(exc).__name__)
        return frozenset()


def _send_mail_policy(conn: sqlite3.Connection | None, task: "db.Task") -> bool:
    """Whether a limited task's mail follows its owner's setting, from the root as
    `_egress_for` reads it. The occurrence must be running the approved text, so an
    edit made while it was queued does not carry the approval. A read failure holds
    the mail."""
    if conn is None:
        return False
    try:
        return egress.mail_policy_approved(conn, _decision_root(conn, task))
    except Exception as exc:  # noqa: BLE001 — a read failure holds the mail
        logger.warning("send_mail_decide_failed task=%s: %s", task.id, type(exc).__name__)
        return False


def egress_subject(conn: sqlite3.Connection, task: "db.Task") -> str | None:
    """What this task's refusals and grants hang on: its root's subject."""
    return egress.subject_for(conn, _decision_root(conn, task))


def is_occurrence(task: "db.Task") -> bool:
    """Whether this task is one run of a job, made from the job's row."""
    return task.source_type == "scheduled" and task.scheduled_job_id is not None


def _decision_root(conn: sqlite3.Connection, task: "db.Task") -> "db.Task":
    """The task whose answer this one takes: the nearest job occurrence up the
    `parent_task_id` walk, else the task at its end.

    A job re-run links to the failed occurrence it replaces and runs the job as it
    stands now, so it decides for itself. A subtask or a `!retry` copy, which has
    no job of its own, takes the answer of what it descends from. `turn_author` has
    just read this chain as whole, so a break here is a race, and raises.
    """
    root = task
    for link in _turn_chain(conn, task):
        if link is None:
            raise LookupError("broken task chain")
        root = link
        if is_occurrence(link):
            break
    return root


def _withheld_from_own_task(
    conn: sqlite3.Connection | None,
    task: "db.Task",
    skill_index: Mapping[str, object],
) -> frozenset[str]:
    """`reach_for_task` for a task whose turn is the user's own: what its room
    says. A thread room is asked first, since the poller marks its turns group
    chats and the host's subtask there has no origin surface."""
    from .surfaces import origin_surface_for_source_type

    if not task.conversation_token:
        return frozenset()
    if conn is not None:
        try:
            if is_email_thread_room(conn, task.conversation_token):
                return frozenset()
        except Exception as exc:
            logger.warning(
                "room_scopes: could not read the room %s, withholding every "
                "scope: %s", task.conversation_token, exc,
            )
            return all_scopes(skill_index)
    member_surface = origin_surface_for_source_type(task.source_type) is not None
    if not member_surface and (task.is_group_chat or task.audience == "mixed"):
        return all_scopes(skill_index)
    if conn is None:
        return frozenset()
    try:
        token = canonical_token(conn, task.conversation_token)
        if token is None or not (
            db.room_is_shared(conn, token) or task.is_group_chat
            or _read_by_others(task)
        ):
            return frozenset()
        if not member_surface and not _members_own_schedule(conn, task, token):
            return all_scopes(skill_index)
    except Exception as exc:
        logger.warning(
            "room_scopes: could not read the room %s, withholding every "
            "scope: %s", task.conversation_token, exc,
        )
        return all_scopes(skill_index)
    return frozenset()


def _read_by_others(task: "db.Task") -> bool:
    """Whether the task was recorded as read by more than one person.

    `db.room_is_shared` counts members and participants apart, so it misses a
    room of one member and one user who has not written yet, which
    `policy.audience_class` stores as ``principals``.
    """
    return task.audience in ("principals", "mixed")


def _members_own_schedule(
    conn: sqlite3.Connection, task: "db.Task", room_token: str,
) -> bool:
    """Whether this task is the task's user's own CRON.md job or briefing,
    aimed at a room they are a current member of (ISSUE-594).

    The job lives in the user's workspace and names this room as where its
    answer is read, which is the member asking in advance. Under bwrap a
    guest's turn and a restricted task cannot write that file. Without it
    (Docker, macOS, a checkout running ``istota serve``) a guest's tools can, but such a job could
    already be aimed at the host's private room at full reach, so this adds
    nothing a guest could not reach before. A ``scheduled`` task must point at
    a job row owned by its user; a briefing is only ever created by the
    scheduler from the user's own config.

    Membership is `is_current_member`.
    """
    if task.source_type == "scheduled":
        if task.scheduled_job_id is None:
            return False
        row = conn.execute(
            "SELECT user_id FROM scheduled_jobs WHERE id = ?",
            (task.scheduled_job_id,),
        ).fetchone()
        if row is None or row[0] != task.user_id:
            return False
    elif task.source_type == "briefing":
        if not task.briefing_name:
            return False
    else:
        return False
    return is_current_member(conn, room_token, task.user_id)


def is_current_member(conn: sqlite3.Connection, room_token: str, user_id: str) -> bool:
    """Whether ``user_id`` is in ``room_token`` now, not only once.

    A ``room_members`` row and, where the user has any principal participant
    row, a present one: Talk records a departure only as ``left_at`` and never
    removes the member row.
    """
    if not db.is_room_member(conn, room_token, user_id):
        return False
    present = conn.execute(
        "SELECT COUNT(*), COUNT(*) FILTER (WHERE left_at IS NULL) "
        "FROM room_participants WHERE room_token = ? AND user_id = ? "
        "AND kind = 'principal'",
        (room_token, user_id),
    ).fetchone()
    return present[0] == 0 or present[1] > 0


def reads_room(conn: sqlite3.Connection, room_token: str, user_id: str) -> bool:
    """Whether what is posted in this registered room reaches ``user_id``.

    `is_current_member`, corrected by the room's Talk or WhatsApp roster.
    Somebody on it now with no member row is there: a roster lists a person who
    never wrote as a guest. A member of a Talk room who is on no record while
    others are is not: they left before rosters were kept. And somebody who
    hid a Talk room while hiding still took the member row is there as long as
    nothing says who is: no roster was ever read, as for a one-to-one chat, and
    nobody else is on record.
    """
    room = db.get_room(conn, room_token)
    if room is None:
        return False
    member = is_current_member(conn, room.token, user_id)
    if db.is_group_owned_room(room):
        return member
    rows = conn.execute(
        "SELECT user_id, surface, left_at IS NULL AS present FROM room_participants "
        "WHERE room_token = ? AND kind != 'agent'", (room.token,),
    ).fetchall()
    own = [row for row in rows if row["user_id"] == user_id]
    on_roster = [row["present"] for row in own if row["surface"] != "web"]
    if any(on_roster):
        return True
    if member:
        return bool(own) or room.origin != "talk" or not any(
            row["surface"] == "talk" for row in rows)
    return (
        not on_roster
        and db.is_room_dismissed(conn, room.token, user_id)
        and db.get_room_binding(conn, room.token, "talk") is not None
        and not db.audience_baseline_taken(conn, room.token, "talk")
        and not db.audience_persons(conn, room.token)
    )


def talk_conversation_readable(
    conn: sqlite3.Connection, user_id: str, talk_token: str, *, here: str | None = None,
) -> bool:
    """Whether a task of ``user_id`` may read the Talk conversation ``talk_token``.

    Talk is read with the bot's credentials, which reach every conversation the
    bot is in, other users' private ones included. A task reads only the room it
    was asked in (``here``) and rooms its user is a current member of. One rule
    for `!search`'s Talk hits (#1092) and the nextcloud skill's read verbs
    (#1106). A Talk token is mapped to its room first, since a promoted room's
    Talk token is not its room token. Whether the bot is switched off there is a
    separate question a caller that returns messages asks as well
    (`veto.is_vetoed_ref`, #1366). Raises what the reads raise; a caller fails
    toward hiding.
    """
    if not talk_token:
        return False
    if here and talk_token == here:
        return True
    room = db.resolve_room_token(conn, "talk", talk_token) or talk_token
    if here and room == here:
        return True
    return is_current_member(conn, room, user_id)


def turn_author(
    conn: sqlite3.Connection | None,
    task: "db.Task",
    *,
    own_addresses: Collection[str] | None,
) -> TurnAuthor:
    """Who wrote the turn this task answers: the one authorship predicate.

    Walks ``parent_task_id`` to the root, because a subtask or a `!retry` copy
    has its parent's user and room but no turn of its own. The chain is
    ``guest`` if any link is, else ``correspondent`` if any link is, else
    ``own``. A missing ancestor, a cycle or a chain past the limit is
    ``correspondent``, and so is a link belonging to another user.

    ``own_addresses`` is the user's own addresses (`mail.support.own_addresses`)
    and is required so a caller has to decide: ``None`` falls back to
    `db.own_addresses_without_config`, which misses TOML-only addresses and so
    can only misread the user's own mail as a correspondent's.

    An account nobody reads (`notifications.keepers`) writes no mail, so its
    email turns are all a correspondent's, one from its own address and one
    admitted to no room included.

    With no database (``conn`` is ``None``) nothing can be walked or attributed:
    an email task is not trusted and any other task is the user's own. Raises
    what the reads raise; each caller chooses its failure direction.
    """
    if conn is None:
        if task.guest_participant_id is not None:
            return "guest"
        return "correspondent" if task.source_type == "email" else "own"

    someone_else = False
    for current in _turn_chain(conn, task):
        if current is None:
            someone_else = True
            break
        link = _link_author(conn, current, task.user_id, own_addresses)
        if link == "guest":
            return "guest"
        if link == "correspondent":
            someone_else = True
    return "correspondent" if someone_else else "own"


def is_weak_turn(conn: sqlite3.Connection | None, task: "db.Task") -> bool:
    """Whether this task answers a weak-surface turn: any link of its
    `parent_task_id` chain originated on a weak surface
    (`surfaces.is_weak_surface(origin_surface_for_source_type(link.source_type))`).

    A subtask or a `!retry` copy of an SMS turn is weak; so is a copy made
    from a strong surface, since the copy keeps the original's source type.
    With no database the task's own row decides. A broken chain is not
    weak here: `turn_author` already answers ``correspondent`` for it and the
    reach withholds more than this would. Raises what the reads raise; each
    caller chooses its failure direction.
    """
    from .surfaces import is_weak_surface, origin_surface_for_source_type

    def _weak(link: "db.Task") -> bool:
        return is_weak_surface(origin_surface_for_source_type(link.source_type))

    if conn is None:
        return _weak(task)
    for link in _turn_chain(conn, task):
        if link is None:
            return False
        if _weak(link):
            return True
    return False


#: What a request function says when it refuses a weak turn (`weak_surface`).
WEAK_REQUEST_REFUSAL = "This can't be asked by SMS. Ask from the web, Talk or WhatsApp."


def weak_turn_refused(conn: sqlite3.Connection | None, task: "db.Task") -> bool:
    """Whether a request function must refuse ``task`` as ``weak_surface``.

    `is_weak_turn`, failing closed: the purchase, recovery-fill, location-share
    and clean-turn gates refuse a task whose chain cannot be read (#1127).
    """
    try:
        return is_weak_turn(conn, task)
    except Exception as exc:
        logger.warning("room_scopes: could not read whether task %s is a weak turn, refusing: %s",
                       task.id, exc)
        return True


def _turn_chain(conn: sqlite3.Connection, task: "db.Task") -> "Iterator[db.Task | None]":
    """``task``, then each ancestor up `parent_task_id`. Ends in None where the
    chain breaks: a missing ancestor, a cycle or a chain past the limit."""
    seen: set[int] = set()
    current = task
    while True:
        if current.id in seen or len(seen) >= _TURN_CHAIN_LIMIT:
            yield None
            return
        seen.add(current.id)
        yield current
        if current.parent_task_id is None:
            return
        parent = db.get_task(conn, current.parent_task_id)
        if parent is None:
            yield None
            return
        current = parent


def _link_author(
    conn: sqlite3.Connection,
    task: "db.Task",
    user_id: str,
    own_addresses: Collection[str] | None,
) -> TurnAuthor:
    """One link of `turn_author`'s chain, read off its own rows."""
    from istota.notifications.keepers import is_kept

    if task.user_id != user_id:
        return "correspondent"
    if task.guest_participant_id is not None:
        return "guest"
    if task.source_type == "email" and is_kept(conn, None, user_id):
        return "correspondent"
    stored = _stored_turn_author(conn, task)
    if stored is not None:
        return stored
    if task.source_type == "email":
        return _mail_author(conn, task, own_addresses)
    return "own"


def _stored_turn_author(conn: sqlite3.Connection, task: "db.Task") -> TurnAuthor | None:
    """What the task's stored user row says, or None where it says nothing: no
    row, or an email row with neither column set, which must not read as the
    host's by default. On any other surface such a row predates attribution
    and is the user's, as every history reader reads it.
    """
    row = conn.execute(
        "SELECT author_user_id, author_label FROM messages "
        "WHERE task_id = ? AND role = 'user' ORDER BY id LIMIT 1",
        (task.id,),
    ).fetchone()
    if row is None:
        return None
    author_user_id, author_label = row[0], row[1]
    if author_user_id is not None:
        return "own" if author_user_id == task.user_id else "correspondent"
    if author_label:
        return "correspondent"
    return None if task.source_type == "email" else "own"


def _mail_author(
    conn: sqlite3.Connection,
    task: "db.Task",
    own_addresses: Collection[str] | None,
) -> TurnAuthor:
    """An email task with no attributed row, read from its `processed_emails`
    row (ISSUE-874): an approved held mail no room admitted keeps no stored row
    and still runs as the host on the sender's text.
    """
    ledger = conn.execute(
        "SELECT sender_email, routing_method FROM processed_emails "
        "WHERE task_id = ? ORDER BY id LIMIT 1",
        (task.id,),
    ).fetchone()
    if ledger is None:
        # A `!retry` copy has neither row and its parent decides on the chain.
        # Any other such task has a sender nobody can read, which is not proof
        # the user wrote it; `author_for_email_task` answers "the user's" here.
        return "own" if task.parent_task_id is not None else "correspondent"
    if not ledger[0] and ledger[1] != "sender_match":
        # `external_email_sender` reads no sender as a non-email turn.
        return "correspondent"
    own = None if own_addresses is None else sorted(own_addresses)
    author_user_id, author_label = db.author_for_email_task(conn, task.id, task.user_id, own)
    if author_label or author_user_id != task.user_id:
        return "correspondent"
    return "own"


def ambient_memory_off(conn: sqlite3.Connection | None, task: "db.Task") -> bool:
    """Whether this task's prompt leaves out the sender's ambient memory.

    True in a room more than one human reads now: a guest's turn, a turn whose
    stored audience is ``mixed``, a surface roster saying "group", or a
    registered room with more than one member. True as well in a room its
    group runs at any headcount (`db.is_group_run_room`), one member included,
    without the turn being a group chat: `task_group_ids` still loads that
    group's notebook and the member's reach is unchanged. `USER.md`, dated and recalled
    memories, knowledge-graph facts and playbooks reach the prompt without the
    member asking for them, so a question about lunch could come back carrying
    a health note; that is the one thing asking in the room did not consent to.
    A fixed rule, not a setting. Fails toward leaving the memory out: a room
    whose audience cannot be read counts as shared.

    Not in an email thread room, asked ahead of the audience and the roster
    (the poller marks every thread turn a group chat): the thread is the
    host's correspondence. Their memory loads on their own turn there; on a
    correspondent's, the executor loads `USER.md` and overlays alone, from
    the withheld ``memory`` scope and the posture.
    """
    # An incognito room, at any headcount, by the task's own flag (ISSUE-892).
    if task.incognito or is_briefing_research(task) or task.guest_participant_id is not None:
        return True
    if task.conversation_token and conn is not None:
        try:
            if is_email_thread_room(conn, task.conversation_token):
                return False
        except Exception as exc:
            logger.warning(
                "room_scopes: could not read the room %s, leaving ambient "
                "memory out: %s", task.conversation_token, exc,
            )
            return True
    if _read_by_others(task) or task.is_group_chat:
        return True
    if not task.conversation_token or conn is None:
        return False
    try:
        token = canonical_token(conn, task.conversation_token)
        if token is None:
            return False
        # Headcount is not the rule here: a group room's history is read by
        # every future member, so a lone member's turn is no more private.
        if db.is_group_run_room(db.get_room(conn, token)):
            return True
        return db.room_is_shared(conn, token)
    except Exception as exc:
        logger.warning(
            "room_scopes: could not read the audience of %s, leaving ambient "
            "memory out: %s", task.conversation_token, exc,
        )
        return True


def is_email_thread_room(conn, token: str | None) -> bool:
    """Whether ``token`` names a room bound to an email thread.

    The one rule the three seams ask (the guest branch at ingest, the withheld
    scopes, the ambient memory): such a room is the host's correspondence, so
    an admitted turn on it runs as the host, not as a guest, at whatever reach
    its author has (`reach_for_task`). The token form of
    `transport.email.threads.thread_room_for_task`. Raises what the reads
    raise; each caller chooses its failure direction.

    The user's private email room is bound to email too, under its creator's
    own token rather than a Message-ID, and is not a thread: its turns are the
    user's own (`transport.email.private_room`). The rule itself is
    `thread_binding`'s; this adds the canonicalisation.
    """
    from istota.transport.email.threads import thread_binding

    return thread_binding(conn, canonical_token(conn, token)) is not None


def canonical_token(conn, token: str | None) -> str | None:
    """The registry token a conversation token names, or None for no room.

    The one copy: `private_replies` re-exports it, and the memory skill CLI
    reaches it here without importing `private_replies`.
    """
    if not token:
        return None
    token = db._canonical_room_token(conn, token)
    return token if db.get_room(conn, token) is not None else None


#: The fence label a shared room's `CHANNEL.md` carries, in the prompt block,
#: in recall and in `memory show --channel` (multiplayer D24).
CHANNEL_NOTES_LABEL = "room notes"


def channel_notes_shared(
    conn: sqlite3.Connection,
    conversation_token: str | None,
    *,
    guest_turn: bool = False,
    is_group_chat: bool = False,
) -> bool:
    """Whether a room's `CHANNEL.md` may have several authors (D24).

    A guest's turn, a surface roster saying "group", or a registered room more
    than one human has ever been in. Ever, not now: notes a member wrote stay
    theirs after they leave. Raises what the reads raise; each caller chooses
    its failure direction, and both choose the fence.
    """
    if guest_turn or is_group_chat:
        return True
    token = canonical_token(conn, conversation_token)
    return token is not None and db.room_was_ever_shared(conn, token)


def _is_own_push_token(user_id: str, token: str) -> bool:
    """Whether ``token`` is ``user_id``'s own SMS or WhatsApp 1:1 token."""
    from istota.transport.sms import sms_conversation_token
    from istota.transport.whatsapp import whatsapp_conversation_token

    return token in (
        sms_conversation_token(user_id), whatsapp_conversation_token(user_id),
    )


def task_group_ids(
    conn: sqlite3.Connection,
    task: "db.Task",
    *,
    own_addresses: Collection[str] | None = None,
) -> list[str]:
    """The groups whose material this task may carry, sorted; the one answer
    the prompt's ``## Group memory``, the ``Groups/<id>`` binds and the
    ``kv --group`` gate (multiplayer D21) all read.

    A group is in it when ``task.user_id`` is a current member and everyone
    who reads the answer is too (groups spec D6). Off a room that is every
    group of the user, since the answer goes to the user alone (a shared room
    is refused as a delivery target, multiplayer Stage 15). In a room, only the
    groups `rooms.policy.audience_gap` finds nobody outside of; in a room linked
    to a group (``rooms.group_id``), that group alone, under the same rule.

    Nothing at all on a turn the user did not write (`turn_author`: a guest's,
    or a correspondent's, which off a room would otherwise be every group),
    on a turn whose stored
    audience is ``mixed``, or while any guest or agent is present: the charter
    is "may be said in front of every member", and a guest or another bot is
    not one. Nothing either where the audience cannot be read: a room with no
    recorded readers, one whose list is known to be out of date
    (`db.roster_unknown`), or a surface roster saying "group" over a room the
    registry records one person in. A token naming no registered room is the
    first case, so an email thread with no thread room loads nothing.

    Nothing on a weak-surface turn either (`is_weak_turn`: an SMS task, its
    subtasks and `!retry` copies, #1127). Its author stays ``own``, so this
    one has to be asked here; a group's folder and notebook are files and
    memory, which a weak turn never reaches. A read error gives nothing.

    The exception is the user's own WhatsApp 1:1 (multiplayer D23): its token
    is derived from ``task.user_id`` alone and names no room, and the
    conversation is as private as a room-less task, so it loads the same set.
    Recognised by deriving the token, never by its prefix, so another user's
    push token is still an unknown room. The SMS 1:1 has the same token shape
    and loads nothing, by the weak-turn rule above.

    The audience rule here is the only gate on group material; a member's
    full reach in a shared room is their own data and never widens it. Raises
    on a database error; the caller treats that as the empty set.
    """
    if task.incognito:
        return []
    if is_briefing_research(task) or task.guest_participant_id is not None or task.audience == "mixed":
        return []
    if turn_author(conn, task, own_addresses=own_addresses) != "own":
        return []
    try:
        weak = is_weak_turn(conn, task)
    except Exception as exc:
        logger.warning(
            "room_scopes: could not read whether task %s is a weak turn, loading no group: %s",
            task.id, exc,
        )
        return []
    if weak:
        return []
    try:
        mail_posture, _trigger = job_mail_posture(conn, task)
    except Exception as exc:
        logger.warning(
            "room_scopes: could not read whether task %s answers mail as a "
            "correspondent, loading no group: %s", task.id, exc,
        )
        return []
    if mail_posture:
        return []
    if job_posture(conn, task) != "private":
        return []
    groups: list[str] = []
    automatic: set[str] = set()
    for group_id in db.list_user_groups(conn, task.user_id):
        group = db.get_group(conn, group_id)
        if group is None:
            # Archived or deleted since the listing.
            continue
        if group["system_key"] == "all_users":
            automatic.add(group_id)
        else:
            groups.append(group_id)
    if not task.conversation_token:
        return groups

    from istota.rooms import policy as room_policy

    room_token = canonical_token(conn, task.conversation_token)
    if room_token is None:
        if _is_own_push_token(task.user_id, task.conversation_token):
            return groups
        room_token = task.conversation_token
    if (task.is_group_chat
            and len(room_policy.room_readers(conn, room_token).members) < 2):
        _log_groups_skipped("room_members_unknown", task)
        return []
    # A room linked to a group (multiplayer Stage 27) carries that group and no
    # other, still under the rule below: the link narrows the candidates, it
    # never makes a reader a member.
    registered = db.get_room(conn, room_token)
    if registered is not None and registered.group_id:
        groups = [g for g in [*groups, *automatic] if g == registered.group_id]
    covering: list[str] = []
    for group_id in groups:
        gap = room_policy.audience_gap(conn, room_token, group_id)
        if gap is None:
            covering.append(group_id)
        elif gap.list_unknown:
            _log_groups_skipped("roster_unknown", task)
        elif gap.no_readers:
            _log_groups_skipped("room_members_unknown", task)
        else:
            _log_groups_skipped("non_member_reader", task)
    return covering


def _log_groups_skipped(reason: str, task: "db.Task") -> None:
    logger.debug(
        "group_memory_skipped reason=%s token=%s", reason, task.conversation_token,
    )
