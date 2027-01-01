"""Which KV namespaces the model may not touch.

A reserved namespace holds framework state that happens to live in the KV
store: today the USER.md curation audit trail and the fingerprints the
bypass detector compares against (`memory/curation/audit.py`),
`_provisioned_rooms` — the Talk token `rooms/provision.py` provisioned for each
default room name, plus whether an invite to it is still outstanding, which is
what lets a deploy recognise a room the user has since renamed instead of
minting a second one (ISSUE-342) and tell a room they left from one whose
invite never landed (ISSUE-408) — and
`_avatar_import`, what the scheduler's Nextcloud profile-picture import tick
wrote down for `doctor`'s socket-free `web.avatar_import` check to read, and
`_doctor`, the daemon's recorded doctor runs and the Health pane's pending run
request, and `_browser`, the daemon's snapshot of the browser pool for the
admin Browsers page, and `_shared_block_run`, a pending shared-block Run now
and the daemon's answer to it, and `_health_extract`, a health document
extraction the web process handed to the daemon and its result, and
`_health_explain`, the biomarker explainer's question handed over the same way
(a marker of the user's and which way it is out of range), and
`_web_cli`, a classifier's prompt the web process handed over the same way (the
prompt quotes messages, and a task that could write one could have the daemon run
it as another user), and
`_avatar_upload`, a picture upload handed over the same way, and
`_money_classify`, an import batch's request for the money classifier pass
(a task that could write one would make the daemon send a user's transactions
to the model provider), and `_money_convert`, the same for a statement
conversion, and `_mail_account_test`, a connected mail account's connection test handed over
the same way, and `_mail_probe`, the test of the bot's own mailbox (`mail/probe.py`): its
request, and the ids of the mails it sent, which the email poll files and answers in no way
(a task that could write one could hide a mail from the poll), and `_session_log_sweep`, the same shape for the native-brain transcript sweep —
what the scheduler's cleanup tick reclaimed, so `runtime.session_log_dir` can
say whether the size ceiling rather than `retention_days` is the retention in
force — and `_room_backfill`, the scheduler's per-user marker that a minted SMS or
WhatsApp room's pre-room history has been copied in, and
`_notification_delivery`, the pushes the web process hands to the daemon
to send, and
`_credential_backup`, the recipient and backup status (a task that could write
its recipient could redirect backups to a key it holds), and
`_credential_migration`, the one-time retirement marker and retry clock, and
`_email_watch`, each scheduled job's position in a connected mail account
(`mail/watch.py`), written only by the scheduler once the job's work is done,
so a task that could write it could skip or replay mail, and
`_operator_persona`, the operator persona sync's state (`prompts/persona.py`):
the shipped digest it last saw and the last good copy of `{root}/PERSONA.md`,
which every task's prompt falls back to while the mount is unreadable, so a
task that could write it could choose the bot's character for everyone, and
`_briefing_digest`, each briefing's last edition, quoted in its next prompt, and
`_vpn_watch`, the VPN outage the admins were last told about. Those
rows are written by the daemon, by the host-side `memory` skill CLI, by the
`provision-rooms` CLI and by `istota init`, and read by neither the model nor the `kv` skill.

Both KV tables, not only the per-user one: `skills/kv` applies this in `main`
before it dispatches a verb, so `--shared` — which reads and writes the
deployment-wide `shared_kv` — is covered by the same line. `_avatar_import`,
`_session_log_sweep`, `_health_explain`, `_web_cli`, `_avatar_upload`, `_mail_account_test`, `_mail_probe`, `_money_classify`, `_money_convert`, `_notification_delivery`, `_operator_persona`, `_vpn_watch` and `_config_writes` are `shared_kv` namespaces and
would otherwise be reachable; `_credential_backup`, `_credential_migration` and `_briefing_digest` are per-user namespaces.

The rule is a name prefix rather than a list, so a further reserved namespace
costs nothing here or at either enforcement point. Both of those are needed
and neither substitutes for the other:

- `skills/kv` refuses the namespace before it does anything, which covers a
  CLI call made host-side through the skill proxy.
- `scheduler_deferred` refuses it again when it applies a deferred op, which
  covers a **sandboxed** task: the sandbox has no database, so `kv set` there
  writes a JSON op file that the scheduler replays afterwards. Guarding only
  the CLI would leave that path open, and it is the path most tasks take.

This is defence in depth rather than the boundary. The boundary is that the
framework database is bound into no sandbox at any path; what this stops is a
task reaching the same rows through the one tool that legitimately spans the
whole store.

stdlib-only leaf: it imports nothing, so the `kv` skill subprocess can use it
without pulling in `istota.db`.
"""

from __future__ import annotations

# Every reserved namespace starts with this. Chosen because the `kv` skill has
# always documented namespaces as caller-chosen labels and nothing in the
# store used a leading underscore, so reserving the prefix orphaned no rows.
RESERVED_NAMESPACE_PREFIX = "_"


def is_reserved_namespace(namespace: object) -> bool:
    """True when `namespace` names framework state the model may not reach.

    Takes `object` rather than `str` on purpose: both call sites pass a value
    that came off an argparse namespace or out of model-written JSON, so a
    non-string is a case to answer rather than to crash on. Anything that is
    not a string is not a reserved namespace — the caller's own validation
    rejects it moments later for being unusable.
    """
    return isinstance(namespace, str) and namespace.startswith(
        RESERVED_NAMESPACE_PREFIX
    )
