"""What the config editor may do with each key, by path.

- `READ_ONLY`: keys the editor shows and never edits, each with the reason the
  page gives and where the key is changed instead.
- `RETIRED`: the `READ_ONLY` keys that are old input: they may be removed,
  never written.
- `RISKY_KEYS`: editable, but able to lock admins out or change the security
  posture, so a change needs a typed confirmation. Any change to the admins
  file is risky too; it is not a config path, so it is not listed here. A `*`
  segment is any name. Each `[security]` field is here or on the list of plain
  ones in tests/test_config_editor_schema.py.
- `TABLE_PATHS`: structured fields, edited as a TOML snippet (`set_toml`).
- `editor_kind`: which control a field gets.

A path is a tuple of field names. The dotted form is a display label only.
"""

from __future__ import annotations

import dataclasses
import functools
import os
import types
import typing
from pathlib import Path
from typing import Any, Mapping

from istota import config as config_module
from istota.config import Config
from istota.config_editor import reference
from istota.webui.admin_config_view import is_secret_path

_ON_THE_HOST = "Change it on the host with `istota-stack setup --force`."


def _read_only() -> dict[tuple[str, ...], str]:
    found: dict[tuple[str, ...], str] = {}
    for name in config_module._NOT_CONFIGURATION:
        found[tuple(name.split("."))] = "Not a setting: istota sets this itself."
    found[("default_briefings",)] = "default_briefings is migration input only; use istota briefings migrate report/import."
    # `*` is any user id.
    found[("users", "*", "briefings")] = (
        "[users.*.briefings] is retired: its entries were imported into the briefings "
        "database once. Edit briefings on the Briefings settings page."
    )
    found[("admin_users",)] = "Edited in the admins editor, which writes config/admins."
    found[("users",)] = (
        "Per-user settings are edited on the Users page. [users.*] in config.toml "
        "is seed-only and is kept as it is."
    )
    for consumer in config_module.PRIVATE_HOST_CONSUMERS:
        found[(consumer, "private_hosts")] = (
            "This setting moved to [private_hosts], where each host lists its consumers, "
            f'as in "<host>" = ["{consumer}"]. A history entry holding this key can be '
            "restored once the key is moved into that table."
        )
    for name in reference.setup_paths():
        found[(name,)] = (
            "The container layout `istota setup` writes. Changing it would move the "
            f"stack onto an empty database. {_ON_THE_HOST}"
        )
    found[("workspace_mount_path",)] = (
        "The storage `istota setup` chose: the stack refuses to start when it disagrees "
        "with the mount the host provides. Change storage on the host with "
        "`istota-stack setup --force`, or `istota-stack localize-workspace` to move to local disk."
    )
    found[("site", "hostname")] = (
        "Its name must equal host.env's DOMAIN, or the stack refuses to start. Change it on "
        "the host: host.env and `provision.sh`, then `istota-stack setup --force`."
    )
    for name in ("public_hostname", "tunnel"):
        found[("site", name)] = (
            "The public address of a local install, with the tunnel in front of it. Change it on "
            "the host with `istota-stack public-address`, or in the Mac app's settings."
        )
    mount = (
        "The Nextcloud mount reads rclone.conf, which setup writes from this, so "
        f"a change here would leave the mount on the old account. {_ON_THE_HOST}"
    )
    found[("nextcloud", "url")] = mount
    found[("nextcloud", "username")] = mount
    found[("nextcloud", "app_password")] = mount
    found[("nextcloud", "dav_prefix")] = mount
    found[("devbox", "network_subnet")] = (
        f"Must match the VM's egress unit, which the host renders. {_ON_THE_HOST}"
    )
    web_ui = f"This page is served by it, and a wrong value has no recovery from here. {_ON_THE_HOST}"
    found[("web", "enabled")] = web_ui
    found[("web", "port")] = web_ui
    runs_code = (
        "The daemon runs what this names. Change it on the host, in "
        "/srv/app/istota/config/config.toml, then restart the stack."
    )
    for path in [
        ("whatsapp", "baileys", "sidecar_command"),
        ("developer", "gh_bin_path"), ("developer", "glab_bin_path"),
        ("developer", "tea_bin_path"),
        ("skills_dir",),
    ]:
        found[path] = runs_code
    profile = f"Selects a compose profile, which changes the services the stack runs. {_ON_THE_HOST}"
    for path in [
        ("browser", "enabled"), ("browser", "api_url"),
        ("talk", "signaling", "enabled"), ("talk", "signaling", "url"),
        ("whatsapp", "enabled"), ("whatsapp", "provider"),
    ]:
        found[path] = profile
    found[("web", "session_secret_key")] = (
        "Rotating it ends every session, this one included, while the change is "
        "applied. Rotate it on the host with `istota-stack put-files`."
    )
    return found


READ_ONLY: dict[tuple[str, ...], str] = _read_only()

RETIRED: frozenset[tuple[str, ...]] = frozenset({
    ("default_briefings",),
    ("users", "*", "briefings"),
    *((consumer, "private_hosts") for consumer in config_module.PRIVATE_HOST_CONSUMERS),
})


def read_only_reason(path: tuple[str, ...] | list[str]) -> str | None:
    """The `READ_ONLY` reason for `path`, a `*` segment matching any one segment."""
    path = tuple(path)
    if path in READ_ONLY:
        return READ_ONLY[path]
    for pattern, reason in READ_ONLY.items():
        if "*" in pattern and len(pattern) == len(path) and all(
            want in ("*", got) for want, got in zip(pattern, path)
        ):
            return reason
    return None

RISKY_KEYS: frozenset[tuple[str, ...]] = frozenset({
    # Hands the raw forge tokens to everything running in those users' devboxes.
    ("devbox", "forge_users"),
    ("web", "auth"),
    # Off drops the second proof; on locks out whoever cannot read their mail.
    ("web", "auth_new_browser_code"),
    ("web", "oauth2_provider"),
    ("web", "oauth2_client_id"),
    # The file credential istota_web_oauth2_client_secret.
    ("web", "oauth2_client_secret"),
    # Where the client secret and the sign-in token go, and who that says signed in.
    ("web", "oauth2_token_endpoint"),
    ("web", "oauth2_userinfo_endpoint"),
    ("web", "trusted_proxy_hops"),
    ("web", "auth_throttle_window_seconds"),
    ("web", "auth_throttle_max_email"),
    ("web", "auth_throttle_max_ip"),
    ("email", "outbound_approval_floor"),
    ("email", "outbound_approval_default"),
    # Answers a stranger's first mail without asking, for every user who never chose.
    ("email", "answer_unknown_senders_default"),
    # Answers strangers whose domain says nothing about forged mail.
    ("email", "answer_senders_without_dmarc"),
    ("email", "confirm_sender_match"),
    # Claims every address at the bot's domain; mail to one Istota does not know is dropped.
    ("email", "catchall_domain"),
    # Lets Istota write from other addresses at the bot's domain, which that domain vouches for.
    ("email", "send_as"),
    ("security", "sandbox_enabled"),
    ("security", "network", "enabled"),
    ("security", "network", "extra_hosts"),
    ("security", "passthrough_env_vars"),
    ("security", "sandbox_ro_paths"),
    ("security", "allow_unsandboxed_multi_user_vaults"),
    # Past "limited", a planted job can send what it was written with, or holds, anywhere.
    ("security", "scheduled_job_max_unapproved"),
    ("security", "skill_proxy_enabled"),
    ("security", "credential_broker", "enabled"),
    ("security", "credential_broker", "enforce_reveal"),
    # Back to "record", and an address that carries something private is opened.
    ("security", "outbound", "url_checks"),
    ("brain", "kind"),
    ("brain", "fallback"),
    ("brain", "room_selectable"),
    # What the CLI, which holds the credential and the whole prompt, can send to.
    ("brain", "claude_code", "extra_hosts"),
    # Every prompt goes to this address, with the provider's key.
    ("brain", "native", "base_url"),
    ("providers", "*", "base_url"),
    # Opens unauthenticated public routes that write per-user rows.
    ("sharing", "ocm", "enabled"),
    # Lifts the private-address refusal, for any consumer a host names: Chrome,
    # a daemon-side fetch, a mail password or an API key.
    ("private_hosts",),
})


def may_be_risky(path: tuple[str, ...] | list[str]) -> bool:
    """Whether the field at `path` is a risky key, or a table that can hold one."""
    path = tuple(path)
    return any(
        len(path) <= len(pattern) and all(want in ("*", got) for want, got in zip(pattern, path))
        for pattern in RISKY_KEYS
    )


@dataclasses.dataclass(frozen=True)
class ModelField:
    """How a field that names a model is picked and checked.

    `sources` is which providers it may name: `anthropic` (the CLI brains),
    `native` (native's default provider, whose default model the field is) or
    `any` (`anthropic` and the providers `[brain.native] providers` lists). `effort` says whether the field
    honours `:effort`, `aliases` whether an alias is offered. `brain` is the
    kind that runs it, or None for `[brain] kind` (the internal callers).
    """

    sources: str
    effort: bool
    aliases: bool = True
    brain: str | None = None


#: Every config field that names one model, edited with the model picker and
#: checked by `config_editor.models.model_problems`. The drift guard in
#: tests/test_config_editor_schema.py holds this to the `Config` tree.
MODEL_FIELDS: dict[tuple[str, ...], ModelField] = {
    ("brain", "claude_code", "model"): ModelField("anthropic", effort=True, brain="claude_code"),
    # Resolved through the alias table with no effort (`executor._resolve_advisor`).
    ("brain", "claude_code", "advisor_model"): ModelField("anthropic", effort=False, brain="claude_code"),
    ("brain", "native", "model"): ModelField("native", effort=True, brain="native"),
    # Triage and the speech gate strip `:effort` (`claude_code.cli_model_name`).
    ("conversation", "selection_model"): ModelField("any", effort=False),
    ("speech_gate", "model"): ModelField("any", effort=False),
    ("email", "draft_reply_model"): ModelField("any", effort=False),
    ("email", "stranger_classifier_model"): ModelField("any", effort=False),
    ("i18n", "model"): ModelField("any", effort=False),
    ("i18n", "check_model"): ModelField("any", effort=False),
    ("sleep_cycle", "extraction_model"): ModelField("any", effort=True),
    ("sleep_cycle", "curation_model"): ModelField("any", effort=True),
    ("channel_sleep_cycle", "extraction_model"): ModelField("any", effort=True),
    ("developer", "review", "model"): ModelField("any", effort=True),
    # Both money passes call `build_narrow_completer`, as the speech gate does.
    ("money", "classifier_model"): ModelField("any", effort=False),
    ("money", "statement_model"): ModelField("any", effort=False),
    ("scheduler", "confirmation_model"): ModelField("any", effort=False),
    ("security", "outbound", "url_classifier_model"): ModelField("any", effort=False),
    ("traffic", "review_model"): ModelField("any", effort=True),
}

#: `model` / `*_model` string fields that are not edited with the picker.
MODEL_FIELD_EXEMPT: dict[tuple[str, ...], str] = {
    ("model",): (
        "Deprecated: migrated onto [brain.claude_code] model at load. "
        "A plain text field until it is removed."
    ),
    ("transcription", "model"): "A speech model Istota runs itself. No provider lists it.",
}

#: `[models] enabled`: glob patterns over refs, each row picked or typed.
MODEL_PATTERN_FIELDS: frozenset[tuple[str, ...]] = frozenset({("models", "enabled")})


def model_field_for(path: tuple[str, ...] | list[str]) -> ModelField | None:
    return MODEL_FIELDS.get(tuple(path))


def _unwrap_optional(declared: Any) -> Any:
    if typing.get_origin(declared) in (typing.Union, types.UnionType):
        args = [arg for arg in typing.get_args(declared) if arg is not type(None)]
        if len(args) == 1:
            return args[0]
    return declared


def _is_table_type(declared: Any) -> bool:
    declared = _unwrap_optional(declared)
    origin = typing.get_origin(declared)
    if declared is dict or origin is dict:
        return True
    if origin is list:
        return any(dataclasses.is_dataclass(arg) for arg in typing.get_args(declared))
    return False


def _table_paths() -> frozenset[tuple[str, ...]]:
    found: set[tuple[str, ...]] = set()

    def walk(owner: type, prefix: tuple[str, ...]) -> None:
        hints = typing.get_type_hints(owner)
        for field in dataclasses.fields(owner):
            declared = _unwrap_optional(hints.get(field.name))
            path = prefix + (field.name,)
            if dataclasses.is_dataclass(declared):
                walk(declared, path)
            elif _is_table_type(declared):
                found.add(path)

    walk(Config, ())
    return frozenset(found)


TABLE_PATHS: frozenset[tuple[str, ...]] = _table_paths()


@functools.cache
def file_credentials() -> dict[tuple[str, ...], str]:
    """Each config path with a stack secrets file, to the file's name."""
    return {
        tuple(dotted.split(".")): name
        for dotted, name in reference.credential_files().items()
        if name
    }


def credential_for(path: tuple[str, ...] | list[str]) -> dict | None:
    """How the credential at `path` is edited, or None for a plain field.

    A file credential is edited through `secrets` by its file's name, even
    when it is not secret-named (the SMS identifiers), because routing follows
    membership, not secrecy. Any other secret leaf is an inline credential,
    named by its dotted label.
    """
    from istota.config_editor.secrets import label

    path = tuple(path)
    name = file_credentials().get(path)
    if name:
        return {"kind": "file", "name": name}
    if is_secret_path(path):
        return {"kind": "inline", "name": label(path)}
    return None


def choices_for(path: tuple[str, ...] | list[str]) -> tuple[str, ...] | None:
    return config_module.FIELD_CHOICES.get(tuple(path))


def multi_choices_for(path: tuple[str, ...] | list[str]) -> tuple[str, ...] | None:
    vocabulary = config_module.MULTI_CHOICES.get(tuple(path))
    return tuple(vocabulary()) if vocabulary is not None else None


def env_override_for(
    path: tuple[str, ...] | list[str], environ: Mapping[str, str] | None = None,
) -> str | None:
    """The variable that sets `path` over the file right now, or None.

    A file credential's variable never counts: on the stack every secrets file
    is exported as one, and it is edited through the file, not the config.
    """
    environ = os.environ if environ is None else environ
    path = tuple(path)
    for var, target in config_module.ENV_OVERRIDES:
        if target == path and environ.get(var, "").strip():
            return var
    if path in file_credentials():
        return None
    for var, section, key in config_module.SECRET_ENV_OVERRIDES:
        if tuple(section.split(".")) + (key,) == path and environ.get(var, "").strip():
            return var
    return None


def _scalar_kind(declared: Any) -> str | None:
    declared = _unwrap_optional(declared)
    origin = typing.get_origin(declared) or declared
    if declared is bool:
        return "bool"
    if declared is int:
        return "int"
    if declared is float:
        return "float"
    if declared is str:
        return "str"
    if isinstance(declared, type) and issubclass(declared, Path):
        return "path"
    if origin in (list, tuple, set, frozenset):
        return "list"
    return None


def _value_kind(value: Any) -> str | None:
    if isinstance(value, bool):
        return "bool"
    for kind, cls in (("int", int), ("float", float), ("str", str), ("path", Path)):
        if isinstance(value, cls):
            return kind
    if isinstance(value, (list, tuple, set, frozenset)):
        return "list"
    return None


def editor_kind(path: tuple[str, ...] | list[str], declared: Any, value: Any) -> str:
    """The control for the field at `path`, its declared type `declared`.

    `bool` | `int` | `float` | `str` | `path` | `list` | `choice` |
    `multi_choice` | `model` | `model_patterns` | `secret` | `table` |
    `readonly`. What a live environment
    variable or a managed resource makes read-only is the view's to decide.
    """
    path = tuple(path)
    if read_only_reason(path) is not None:
        return "readonly"
    # A table with a secrets file (`extra_headers`) holds its value there as
    # one JSON object, so it is one write-only field rather than a table.
    if path in file_credentials():
        return "secret"
    if path in TABLE_PATHS:
        return "table"
    if credential_for(path) is not None:
        return "secret"
    if path in MODEL_FIELDS:
        return "model"
    if path in MODEL_PATTERN_FIELDS:
        return "model_patterns"
    if path in config_module.FIELD_CHOICES:
        return "choice"
    if path in config_module.MULTI_CHOICES:
        return "multi_choice"
    return _scalar_kind(declared) or _value_kind(value) or "readonly"
