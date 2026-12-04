"""Default scheduled jobs for the location module (ISSUE-1012).

One job: a nightly Garmin track import, seeded for a user with the location
module on and Garmin tokens stored, the health module's Garmin sync rule. The
scheduler runs it in its own process (``_run_garmin_track_import_inprocess``),
because the import decrypts the Garmin tokens and a skill subprocess has no
master key. A user who disconnects Garmin loses the job at the next sync.

Job rows use the ``_module.location.`` prefix so CRON.md orphan deletion never
touches them.
"""

from __future__ import annotations

import json
from pathlib import Path

from istota.health import garmin as health_garmin
from istota.health.jobs import ModuleJob

MODULE_PREFIX = "_module.location."

# Nightly, with a week's lookback: an activity synced from the watch days
# late is still caught, and points already imported are skipped.
GARMIN_TRACK_IMPORT_JOB = ModuleJob(
    name=f"{MODULE_PREFIX}garmin_track_import",
    cron="40 3 * * *",
    skill="location",
    skill_args=("import-garmin-tracks", "--days-back", "7"),
)


def jobs_for_user(framework_db_path: Path | None, user_id: str) -> list[dict] | None:
    """The location module's jobs for ``user_id``: none without Garmin tokens,
    and ``None`` when the token probe could not tell (ISSUE-1018)."""
    stored = health_garmin.tokens_stored(framework_db_path, user_id)
    if stored is None:
        return None
    if not stored:
        return []
    job = GARMIN_TRACK_IMPORT_JOB
    return [
        {
            "name": job.name,
            "cron": job.cron,
            "skill": job.skill,
            "skill_args": json.dumps(list(job.skill_args)),
        }
    ]
