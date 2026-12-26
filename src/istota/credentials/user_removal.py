"""A removed user's credentials, deleted with their profile (ISSUE-1015).

`user_profiles.delete_profile` calls `delete_user_credentials` inside its own
write transaction, so the profile and everything here go together or not at
all. Every credential is a bearer secret for an outside account, for the
user's vault, or for signing in as the user, and an account re-created under
the same id would otherwise be connected to the previous person's Google
account, Nextcloud account, mailboxes and vault from the first moment, and
reachable with the previous person's password and session cookies (#998 is the
same rule for secret links).

Rows a module already knows how to remove go through that module's own
function, so its side effects come too: the sign-in identity retires its
credential epoch, a mail account's held drafts are discarded and their bell
rows closed, a wallet card's open purchases are cancelled, a push device's
relay route is queued for revocation.

In the reserved KV store, `_credential_grants` keeps its `revision:<name>`
counters: they must outlive a deletion so a recreated grant cannot revive an
old snapshot (`.claude/rules/sandbox.md`, "Credential grant snapshots"). Its
other keys (`granted_existing`, `auto:<name>`, ...) describe the old vault and
go.
"""

from __future__ import annotations

import sqlite3

BY = "user_removed"

# Credential tables keyed by user_id with no side effects of their own.
_TABLES = (
    "web_auth_browser_watch",
    "web_auth_ended_sessions",
    "web_auth_step_ups",
    "web_auth_sign_ins",
    "web_auth_tokens",
    "web_mobile_auth_requests",
    "web_mobile_pairings",
    "google_oauth_tokens",
    "web_user_tokens",
    "secrets",
    "secrets_history",
    "credential_bindings",
    "credential_grants",
    "credential_grant_rooms",
    "credential_task_grants",
    "credential_audit",
    "recovery_code_state",
    "recovery_fill_authorizations",
    "wallet_policies",
)

_KV_NAMESPACES = ("_credential_fields", "_generated_credentials")


def delete_user_credentials(conn: sqlite3.Connection, user_id: str) -> None:
    """Delete every credential `user_id` holds, on `conn`, inside its transaction.

    Raises on any failure so the caller's transaction rolls the profile
    removal back with it: a removal that left half the credentials behind
    would report success.
    """
    from istota.mail import accounts
    from istota.push import devices
    from istota.wallet import cards
    from istota.webui import auth

    if not conn.in_transaction:
        raise ValueError("delete_user_credentials requires the caller's write transaction")

    auth.retire_sessions_in(conn, user_id)
    for account in accounts.list_accounts(conn, user_id):
        accounts.delete_account(conn, user_id, account.id, by=BY)
    for card in cards.list_cards(conn, user_id):
        cards.remove_card(conn, user_id, card.id)
    devices.delete_user_devices(conn, user_id)

    for table in _TABLES:
        conn.execute(f"DELETE FROM {table} WHERE user_id = ?", (user_id,))
    conn.execute(
        f"DELETE FROM istota_kv WHERE user_id = ? AND namespace IN ({','.join('?' * len(_KV_NAMESPACES))})",
        (user_id, *_KV_NAMESPACES),
    )
    conn.execute(
        "DELETE FROM istota_kv WHERE user_id = ? AND namespace = '_credential_grants'"
        " AND substr(key, 1, 9) != 'revision:'",
        (user_id,),
    )
