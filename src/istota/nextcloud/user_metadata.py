"""Nextcloud API integration for user metadata hydration."""

import logging

from istota import user_profiles
from istota.config import Config
from istota.nextcloud.compat import ocs_get

logger = logging.getLogger("istota.nextcloud.user_metadata")


def fetch_user_info(config: Config, user_id: str) -> dict | None:
    """
    Fetch user info from Nextcloud OCS API.

    Returns dict with 'displayname' and 'email' keys, or None on error.
    """
    data = ocs_get(config, f"/cloud/users/{user_id}")
    if data is None:
        return None
    return {
        "displayname": data.get("displayname", ""),
        "email": data.get("email", ""),
    }


def fetch_user_timezone(config: Config, user_id: str) -> str | None:
    """
    Fetch user timezone from Nextcloud preferences API.

    Returns timezone string (e.g. "America/New_York"), or None on error.
    """
    data = ocs_get(
        config,
        f"/apps/provisioning_api/api/v1/config/users/{user_id}/core/timezone",
    )
    if data is None:
        return None
    tz = data.get("data", "")
    return tz if tz else None


def hydrate_user_configs(config: Config) -> None:
    """
    Merge Nextcloud API metadata into config.users in place.

    Override logic:
    - display_name: always uses Nextcloud's value (canonical source)
    - email: seed-only. Stored in the profile of a user who has none yet and
      whose config.toml block names no address, if it is no other user's
      (`user_profiles.seed_nextcloud_addresses`). Used only if it was stored.
    - timezone: seed-only (ISSUE-102). Nextcloud fills in the timezone only
      when the user has not set one in the Istota UI; an explicit Istota value
      wins over Nextcloud and survives restarts.

    Graceful degradation: API failures are silently logged and skipped.
    """
    if not config.nextcloud.url:
        logger.info("Skipping user hydration: Nextcloud not configured")
        return

    addresses: dict[str, str] = {}
    for user_id, user_config in config.users.items():
        # Fetch basic user info (display name, email)
        info = fetch_user_info(config, user_id)
        if info:
            # display_name: always use Nextcloud's value if available
            api_name = info.get("displayname", "")
            if api_name:
                user_config.display_name = api_name
                logger.debug("Set display_name for %s: %s", user_id, api_name)

            addresses[user_id] = info.get("email") or ""

        # Timezone is seed-only (ISSUE-102): Nextcloud fills it in only when the
        # user hasn't set one in the Istota UI. A timezone the user picked in the
        # web UI is stored in user_profiles.timezone and overlaid onto
        # user_config.timezone by _apply_user_profiles before this runs, so any
        # non-default value here is the user's explicit choice and must survive
        # restarts — we never overwrite it from Nextcloud.
        current_tz = (user_config.timezone or "").strip()
        if current_tz in ("", "UTC"):
            tz = fetch_user_timezone(config, user_id)
            if tz:
                user_config.timezone = tz
                logger.debug("Seeded timezone for %s from Nextcloud: %s", user_id, tz)

    # After the loop: it needs every account's address, and it makes the rows of
    # new users, which carry the name and timezone set above.
    stored = user_profiles.seed_nextcloud_addresses(
        config.db_path, config.users, addresses,
    )
    for user_id, address in stored.items():
        config.users[user_id].email_addresses = [address]
        logger.info("Stored the Nextcloud address of %s", user_id)
