"""Default scheduled jobs for the native feeds module.

When a user has the feeds module enabled, the istota scheduler auto-seeds
these jobs into the ``scheduled_jobs`` table. Names use the
``_module.feeds.`` prefix so CRON.md orphan deletion never touches them.

Two jobs are auto-seeded. ``run_scheduled`` polls every feed whose
``next_poll_at`` is in the past, then every source of mail that is due; the
scheduler looks every five minutes and queues it only when one is due (#933). ``prune`` applies
the entry retention policy once a day. Users wanting a
narrated/observable poll can add their own prompt-based job to CRON.md.

Phase 1.3 (unified credential resolution refactor): jobs are dispatched
as skill-tasks (``skill`` + ``skill_args``) rather than shell
command-tasks, so the master Fernet key no longer needs to flow into the
subprocess env.
"""

import json
from dataclasses import dataclass

MODULE_PREFIX = "_module.feeds."

RUN_SCHEDULED_JOB = f"{MODULE_PREFIX}run_scheduled"
RUN_SCHEDULED_ARGS = ("run-scheduled",)

# How `scheduler._feeds_mail_env` gives that job's process its Gmail token, or
# why there is none, and what it signs in to mail accounts with
# (`account_access.sign_ins`). The process takes them out of its environment at
# start.
GMAIL_TOKEN_VAR = "FEEDS_GMAIL_TOKEN"
GMAIL_REFUSED_VAR = "FEEDS_GMAIL_REFUSED"
MAIL_ACCOUNTS_VAR = "FEEDS_MAIL_ACCOUNTS"
MAIL_VARS = (GMAIL_TOKEN_VAR, GMAIL_REFUSED_VAR, MAIL_ACCOUNTS_VAR)


@dataclass(frozen=True)
class ModuleJob:
    name: str
    cron: str
    skill: str
    skill_args: tuple[str, ...]


DEFAULT_JOBS: tuple[ModuleJob, ...] = (
    ModuleJob(
        name=RUN_SCHEDULED_JOB,
        cron="*/5 * * * *",
        skill="feeds",
        skill_args=RUN_SCHEDULED_ARGS,
    ),
    # Entry retention, daily and off-peak. The minute is off the poll's
    # five-minute boundary so the two are not *dispatched* on the same tick,
    # which is all a cron offset can buy: the poll's own run is bounded by
    # pacing plus network time and can outlast it. What actually keeps the
    # two off one another's write lock is that both run in the scheduler's
    # module lane, which is always one worker per user. Together, a prune
    # holding its transaction longer than ``busy_timeout`` would fail the
    # poll rather than delay it.
    ModuleJob(
        name=f"{MODULE_PREFIX}prune",
        cron="17 3 * * *",
        skill="feeds",
        skill_args=("prune",),
    ),
)


def jobs_for_user(feeds_context, user_id: str) -> list[dict]:
    """Render module job definitions for a specific user.

    Returns dicts with ``name``, ``cron``, ``skill``, ``skill_args``
    (JSON-encoded ``list[str]``). Consumed by
    ``_sync_feeds_module_jobs``. Always seeds both jobs: the scheduler
    queues no poll when no feed or source is due (#933), and the prune cheaply no-ops
    when nothing is over its age window or its per-feed maximum.
    """
    if feeds_context is None:
        return []
    return [
        {
            "name": j.name,
            "cron": j.cron,
            "skill": j.skill,
            "skill_args": json.dumps(list(j.skill_args)),
        }
        for j in DEFAULT_JOBS
    ]
