"""Read-only, redacted rendering of the loaded `Config` for the admin UI.

Walks the `Config` dataclass tree and emits ordered sections of typed fields.
The shape is deliberately field-level rather than a TOML dump — each field
carries its dotted `key`, a `type`, and a `secret` flag — so the same payload
backs the config editor's form. Each field also carries what the form needs
(its `path`, default, docs, vocabulary, credential routing, env override,
editor kind and read-only reason; `config_editor.schema` decides most of
them), and the top level carries the file's digest, the applier, who manages
each resource and the problems a check of the current file reports. Nothing
here writes; `editable` is true when the host applier is there and the file
was read.

**Redaction is the whole safety story of this module.** Config holds live
credentials (Nextcloud app password, IMAP/SMTP passwords, GitLab/GitHub tokens,
OAuth client secrets, the session signing key, the native-brain API key), and
an admin reading the page has no need for any of their values — only for
whether they are set. A credential-named field is therefore emitted with
`value: null` and `set: true|false`.

Matching is by field *name* against `SECRET_NAME_PATTERNS`. A name-pattern rule
is only as good as its coverage, so `tests/test_admin_config_view.py` asserts
the coverage two ways: every known credential field redacts, and no
credential-named field anywhere in the rendered tree is exposed. A new secret
whose name does not match the patterns fails those tests rather than shipping.
"""

from __future__ import annotations

import dataclasses
import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any

from istota.mail import providers as mail_providers

logger = logging.getLogger(__name__)

if TYPE_CHECKING:  # pragma: no cover - typing only
    from istota.config import Config

# Substring patterns marking a field name as a credential. `PASS` also catches
# `app_password` and a bare `password`, and is broad on purpose — a false positive costs an admin one
# unshown value, a false negative leaks a live secret. `AUTH` and the hyphen
# spellings exist for HTTP *header* names (`authorization`, `x-api-key`), which
# `_render_value` checks per dict key; a header dict is an auth channel.
SECRET_NAME_PATTERNS = frozenset({
    "PASSWORD", "PASS", "SECRET", "TOKEN", "API_KEY", "APIKEY",
    "PRIVATE_KEY", "CREDENTIAL", "AUTH",
})

# Fields redacted wholesale regardless of their name, because their *contents*
# are credentials even though the field itself is not named like one.
#
# `extra_headers` is the live case: `llm/openai_compat.py` merges it over the
# `Authorization` header, so it is where a non-Anthropic deployment puts its
# `x-api-key` / `api-key` / `authorization` value. Per-key redaction inside the
# dict would also catch those three spellings, but the field is an auth channel
# by construction and a header we have not thought of should not be the thing
# standing between a config page and a live provider key.
#
# A `*` segment matches any one segment: a provider's id is the operator's.
_ALWAYS_SECRET_KEYS = frozenset({
    "brain.native.extra_headers",
    "providers.*.extra_headers",
})


def _always_secret(key: str) -> bool:
    if key in _ALWAYS_SECRET_KEYS:
        return True
    segments = key.split(".")
    for pattern in _ALWAYS_SECRET_KEYS:
        parts = pattern.split(".")
        if "*" in parts and len(parts) == len(segments) and all(
            part in ("*", segment) for part, segment in zip(parts, segments)
        ):
            return True
    return False

# Fields the patterns above flag but which carry no credential. Keyed on the
# full dotted path rather than the bare name, so an allowlist entry can never
# silently un-redact a same-named field in another section.
#
# Every entry is a deliberate decision that this specific setting is
# operational. The default stays fail-safe: an unrecognized `*_token` field is
# redacted until someone adds it here.
NON_SECRET_KEYS = frozenset({
    "web.auth",
    "web.auth_enrol_ttl_hours",
    "web.auth_reset_ttl_hours",
    "web.auth_sign_in_code_ttl_minutes",
    "web.auth_min_password_length",
    "web.auth_new_browser_code",
    "web.auth_throttle_window_seconds",
    "web.auth_throttle_max_email",
    "web.auth_throttle_max_ip",
    "web.auth_mail_link_max_email",
    "web.auth_step_up_mail_max",
    "web.auth_session_max_days",

    "web.token_storage",              # "ephemeral" | "encrypted" — a mode, not a token
    "web.oauth2_token_endpoint",      # a URL
    "brain.native.max_tokens",        # a count
    "brain.native.compaction_reserve_tokens",
    "brain.native.compaction_keep_recent_tokens",
    "brain.native.compaction_background_tokens",
    "security.passthrough_env_vars",  # a list of var *names*
    # The claude CLI's auth mode ("subscription" | "api_key"); `AUTH` catches it.
    "brain.claude_code.auth",
    # A path to the model-listing key's file, never the key itself.
    "models.anthropic_listing_key_file",
})

# Fields excluded from the view entirely, with the reason each is out.
_EXCLUDED_TOP_LEVEL = {
    # Per-user config is a separate surface (the Users card on the status page)
    # and dumping it here would put one user's briefings and resources in front
    # of every admin for no operational gain. Summarized as a count instead.
    "users",
    # Test-only override; meaningless to an operator.
    "bundled_skills_dir",
    # Process state for the live profile refresh, not configuration.
    "_profile_generation",
    "_profile_checked_at",
    "_profile_refresh_failing",
    # Retired (ISSUE-418): the loader moves them onto [brain.claude_code], so
    # a field here would read as a deployment-wide model. A file still setting
    # one gets a `retired` problem with its own remove action.
    "model",
    "effort",
}

#: Root table fields shown as a section of their own rather than in General.
_OWN_SECTION_TOP_LEVEL = {
    "providers": (
        "[providers]",
        "One endpoint and its key per provider. anthropic and openrouter are "
        "built in and need no table; a table sets fields on one of them or "
        "adds a provider of your own. Which brain runs is [brain] kind, and "
        "each brain's model and effort are in its own section.",
    ),
}

# Fields, by dotted key, rendered as a count rather than their contents: lists
# of dataclasses whose detail belongs on their own module page, not here.
_COUNT_FIELDS = {"users", "default_briefings", "briefings.shared_blocks"}


def _mask_phone_number(number: Any) -> str:
    """`user_profiles.mask_phone_number`, imported lazily.

    This module is imported by the web app on a request path and holds no
    package imports at module scope; `user_profiles` opens databases.
    """
    from istota.user_profiles import mask_phone_number

    return mask_phone_number(str(number or ""))


# Fields rendered through a masking function rather than in full. Not
# credentials — a redacted value would tell an operator nothing, and these are
# settings they have to be able to check against a provider portal — but
# private operational data that identifies a person and does not belong on a
# page an admin may screen-share or paste into a report.
#
# Keyed on the full dotted path for the reason `NON_SECRET_KEYS` is: a bare
# name would mask a same-named field in another section, or fail to.
#
# `sms.default_sender_number` and `sms.service_numbers` satisfy the same rule
# and are deliberately not here yet: they are the deployment's own numbers
# rather than a person's, and adding them is a behaviour change to the SMS
# surface that belongs with that surface rather than riding in on this one.
# It is a gap, not a distinction.
MASKED_KEYS = {
    "whatsapp.business_phone_number": _mask_phone_number,
}


def is_secret_name(name: str) -> bool:
    """Whether a field or header name looks like a credential.

    Hyphens fold to underscores so an HTTP header (`x-api-key`) matches the same
    patterns a Python field name would.
    """
    upper = name.upper().replace("-", "_")
    return any(pattern in upper for pattern in SECRET_NAME_PATTERNS)


def is_secret_field(key: str, name: str) -> bool:
    """Whether the field at dotted ``key`` must be redacted."""
    if _always_secret(key):
        return True
    if key in NON_SECRET_KEYS:
        return False
    return is_secret_name(name)


#: Tables keyed by a host or another name the operator chose, which hold no
#: credential and which the name patterns would misread (`compass.lan` holds `PASS`).
_NAMED_TABLES = (("private_hosts",), ("vpn", "exits"), ("vpn", "host_exits"))


def is_secret_path(path: tuple[str, ...] | list[str]) -> bool:
    """Whether the value at ``path`` in a config document must be redacted.

    The path-aware form of :func:`is_secret_field`, for a value that may sit
    inside a field: a header under ``[brain.native.extra_headers]`` or an
    element of a list. A section (a field holding a nested dataclass) decides
    nothing by its name, as in the view's own walk, so every key under
    ``[security.credential_broker]`` is not secret for being there. From the
    first non-section segment on, the path is secret when any prefix is.

    Nothing in one of ``_NAMED_TABLES`` is.
    """
    from istota.config import Config

    segments = [str(segment) for segment in path]
    if any(tuple(segments[:len(table)]) == table for table in _NAMED_TABLES):
        return False
    section: Any = Config
    for index, name in enumerate(segments):
        key = ".".join(segments[: index + 1])
        if _always_secret(key):
            return True
        field = None
        if section is not None:
            field = next((f for f in dataclasses.fields(section) if f.name == name), None)
        if field is not None and dataclasses.is_dataclass(field.type):
            section = field.type
            continue
        section = None
        if is_secret_field(key, name):
            return True
    return False


def _is_set(value: Any) -> bool:
    """Whether a credential is configured, without inspecting its content."""
    if value is None:
        return False
    if isinstance(value, (str, bytes, list, tuple, set, dict)):
        return len(value) > 0
    return bool(value)


def _render_value(value: Any) -> tuple[Any, str]:
    """Return ``(json_safe_value, type_name)`` for a non-secret field."""
    if value is None:
        return None, "null"
    if isinstance(value, bool):
        return value, "bool"
    if isinstance(value, int):
        return value, "int"
    if isinstance(value, float):
        return value, "float"
    if isinstance(value, Path):
        return str(value), "path"
    if isinstance(value, str):
        return value, "str"
    if isinstance(value, (set, frozenset)):
        return sorted(str(v) for v in value), "list"
    if isinstance(value, (list, tuple)):
        if any(dataclasses.is_dataclass(v) for v in value):
            return len(value), "count"
        return [_render_value(v)[0] for v in value], "list"
    if isinstance(value, dict):
        # Redact secret-named *keys* too. No shipped config field nests a
        # credential in a dict today, but the walk cannot see inside one, so a
        # future `{service: {api_key: ...}}` would otherwise render in full.
        return {
            str(k): (None if is_secret_name(str(k)) else _render_value(v)[0])
            for k, v in value.items()
        }, "dict"
    if dataclasses.is_dataclass(value):
        return None, "section"
    return str(value), "str"


def _field_entry(prefix: str, name: str, value: Any) -> dict:
    key = f"{prefix}.{name}" if prefix else name
    if is_secret_field(key, name):
        return {
            "key": key,
            "name": name,
            "value": None,
            "type": "secret",
            "secret": True,
            "set": _is_set(value),
        }
    masker = MASKED_KEYS.get(key)
    if masker is not None:
        return {
            "key": key,
            "name": name,
            "value": masker(value),
            "type": "str",
            "secret": False,
            "set": _is_set(value),
        }
    if key in _COUNT_FIELDS:
        size = len(value) if hasattr(value, "__len__") else 0
        return {
            "key": key,
            "name": name,
            "value": size,
            "type": "count",
            "secret": False,
            "set": size > 0,
        }
    if tuple(key.split(".")) in _NAMED_TABLES:
        # Not `_render_value`: its per-key name check reads a host name as a
        # credential's and would hide that host's value.
        return {
            "key": key,
            "name": name,
            "value": {str(name): _render_value(held)[0] for name, held in value.items()},
            "type": "dict",
            "secret": False,
            "set": _is_set(value),
        }
    rendered, type_name = _render_value(value)
    return {
        "key": key,
        "name": name,
        "value": rendered,
        "type": type_name,
        "secret": False,
        "set": _is_set(value),
    }


_MISSING = object()

#: Display names for the credential files no config key reads.
_SECRET_LABELS = {
    "anthropic_api_key": "Anthropic API key",
    "claude_code_oauth_token": "Claude Code OAuth token",
    "istota_anthropic_listing_key": "Anthropic model-listing key, used only to list Anthropic's models",
    "istota_vpn_wireguard_private_key": "WireGuard private key, from the VPN provider's configuration",
    "istota_vpn_wireguard_preshared_key": "WireGuard preshared key, only for a provider that gives one",
}

# The section a file no config key reads belongs with. The first two are the
# Claude Code CLI's, which the claude_code brain runs.
_STANDALONE_SECTIONS = {
    "anthropic_api_key": "brain.claude_code",
    "claude_code_oauth_token": "brain.claude_code",
    "istota_anthropic_listing_key": "models",
    "istota_vpn_wireguard_private_key": "vpn",
    "istota_vpn_wireguard_preshared_key": "vpn",
}


def _lookup(document: Any, path: tuple[str, ...]) -> tuple[bool, Any]:
    node = document
    for segment in path:
        if not isinstance(node, dict) or segment not in node:
            return False, None
        node = node[segment]
    return True, node


def _type_hints(owner: type) -> dict:
    import typing

    try:
        return typing.get_type_hints(owner)
    except Exception:  # noqa: BLE001 - a hint that does not resolve falls back to the value
        return {}


def managed_state(managed: dict | None) -> dict[str, dict]:
    """Each resource's owner. An entry that is not a table fails closed."""
    from istota.apply import MANAGED_RESOURCES

    state: dict[str, dict] = {}
    for resource in MANAGED_RESOURCES:
        entry = (managed or {}).get(resource)
        if entry is None:
            state[resource] = {"managed": False, "source": None, "at": None}
        elif isinstance(entry, dict):
            source, at = entry.get("source"), entry.get("at")
            state[resource] = {
                "managed": entry.get("managed") is not False,
                "source": source if isinstance(source, str) else None,
                "at": at if isinstance(at, str) else None,
            }
        else:
            state[resource] = {"managed": True, "source": "unreadable", "at": None}
    return state


def _managed_reason(entry: dict) -> str | None:
    if not entry["managed"]:
        return None
    if entry["source"] == "unreadable":
        return (
            "config/managed.json cannot be read, so every resource reads as managed. "
            "Re-run `istota-stack apply` on the host with the intended [meta] to repair it."
        )
    return (
        f"Managed by {entry['source'] or 'a plan'}, whose next run would revert a change "
        "made here. Change it there, or hand it to the web by removing it from that source."
    )


def _snippet(document: dict | None, path: tuple[str, ...]) -> str:
    """The value at `path` as TOML whose one top-level key is the field's name."""
    from istota.lib import toml_write

    found, value = _lookup(document, path)
    if not found:
        return ""
    try:
        return toml_write.dumps({path[-1]: value})
    except toml_write.TomlWriteError:
        return ""


def _editor_keys(
    ctx: dict, prefix: str, name: str, declared: Any, value: Any, default: Any,
) -> dict:
    """What the editor's form needs for one field, beside the read-only entry."""
    schema = ctx["schema"]
    key = f"{prefix}.{name}" if prefix else name
    path = tuple(key.split("."))
    credential = schema.credential_for(path)
    env_override = schema.env_override_for(path)
    choices = schema.choices_for(path)
    multi_choices = schema.multi_choices_for(path)

    reason = schema.read_only_reason(path)
    if reason is None and env_override:
        reason = _env_override_reason(env_override)
    if reason is None:
        resource = "secrets" if credential and credential["kind"] == "file" else "config"
        reason = ctx["managed_reasons"][resource]

    entry: dict[str, Any] = {"path": list(path)}
    if default is not _MISSING and not is_secret_field(key, name):
        entry["default"] = _field_entry(prefix, name, default)["value"]
    entry.update({
        "in_file": _lookup(ctx["read"], path)[0] if ctx["read"] is not None else False,
        "choices": list(choices) if choices is not None else None,
        "multi_choices": list(multi_choices) if multi_choices is not None else None,
        "doc": ctx["docs"].get(path),
        "credential": credential,
        "env_override": env_override,
        "editor": "readonly" if reason else schema.editor_kind(path, declared, value),
        "read_only_reason": reason,
        "risky": schema.may_be_risky(path),
    })
    if path in schema.TABLE_PATHS and path not in schema.READ_ONLY:
        entry["toml"] = _snippet(ctx["read_redacted"], path)
    model_field = schema.model_field_for(path)
    if model_field is not None:
        entry["model_field"] = {
            "sources": _model_sources(ctx["config"], model_field.sources),
            "effort": model_field.effort,
            "aliases": model_field.aliases,
        }
    return entry


def _model_sources(config: "Config", sources: str) -> list[str]:
    """The provider ids a model field may name, for the picker's source list.

    `anthropic` is the CLI brains'; `native` is `[brain.native] model`'s,
    which is native's default provider's default model and so names that
    provider alone (D22: another provider's default is its own
    `default_model`); `any` is `anthropic` plus every provider `[brain.native]
    providers` lists (`llm.providers.brain_can_run`).
    """
    from istota.brain._resolve import config_providers, native_provider_id, native_reach_ids
    from istota.llm.catalog import SHIPPED_PROVIDER
    from istota.llm.providers import brain_can_run

    found: list[str] = []
    if sources in ("anthropic", "any"):
        found.append(SHIPPED_PROVIDER)
    if sources in ("native", "any"):
        try:
            providers = config_providers(config)
            native_id = native_provider_id(config)
        except Exception:  # noqa: BLE001 - a view never fails on a model list
            return found
        if native_id and sources == "native":
            if native_id not in found:
                found.append(native_id)
        elif native_id:
            for provider_id in sorted(providers, key=lambda p: (p != native_id, p)):
                if provider_id not in found and brain_can_run(
                    "native", f"{provider_id}/-", providers, native_provider=native_id,
                    native_reach=native_reach_ids(config),
                ):
                    found.append(provider_id)
    return found


#: How the picker names the built-in providers; any other id is shown as is.
_PROVIDER_LABELS = {"anthropic": "Anthropic", "openrouter": "OpenRouter"}


def model_catalogue(config: "Config") -> dict | None:
    """What the config page's model pickers choose from: one source per
    configured provider with its models, and the aliases.

    Read from the process's catalogue snapshot (the caller takes up the
    discovery caches first) and the caches' fetch state; no fetch, no key.
    Deprecated models are included, marked, and sorted last. Never raises:
    with no catalogue the fields fall back to text.
    """
    try:
        return _model_catalogue(config)
    except Exception as exc:  # noqa: BLE001 - the page still renders without pickers
        logger.warning("model catalogue unavailable for the config view: %s", type(exc).__name__)
        return None


def _model_catalogue(config: "Config") -> dict:
    from istota.brain._resolve import (
        DEFAULT_ALIAS,
        DEFAULT_TIER_TARGETS,
        FAMILY_SHORTCUTS,
        Resolution,
        config_providers,
        enabled_patterns,
        enabled_refs,
        resolve_selection,
        supported_efforts,
    )
    from istota.brain._roles import parse_alias_overrides
    from istota.llm import discovery
    from istota.llm.catalog import SHIPPED_PROVIDER, current_catalogue
    from istota.llm.providers import build_providers

    catalogue = current_catalogue()
    enabled = set(enabled_refs(catalogue, enabled_patterns(config)))
    cache_dir = discovery.config_cache_dir(config)
    sources = []
    specs = sorted(build_providers(config).values(), key=lambda s: (s.id != SHIPPED_PROVIDER, s.id))
    for spec in specs:
        fetched_at, last_error = discovery.cache_state(cache_dir, spec.id)
        models = sorted(
            catalogue.models(spec.id),
            key=lambda m: (m.deprecated, m.ref not in enabled, m.family or "", m.ref),
        )
        sources.append({
            "id": spec.id,
            "kind": spec.kind,
            "label": _PROVIDER_LABELS.get(spec.id, spec.id),
            "discovered_at": _iso_from_epoch(fetched_at),
            "last_error": last_error,
            "models": [
                {
                    "ref": m.ref,
                    "name": m.name,
                    "family": m.family,
                    "deprecated": m.deprecated,
                    "reasoning": m.reasoning,
                    "efforts": supported_efforts(m),
                    "context_window": m.context_window,
                    "enabled": m.ref in enabled,
                }
                for m in models
            ],
        })

    aliases_table = parse_alias_overrides(config.models.aliases, log=False)
    providers = config_providers(config)
    names = [*DEFAULT_TIER_TARGETS, *FAMILY_SHORTCUTS]
    names += sorted(n for n in aliases_table.names() if n not in names and n != DEFAULT_ALIAS)
    aliases = []
    for name in names:
        resolved = resolve_selection(
            name, catalogue, aliases=aliases_table, namespace="anthropic",
            prefer_provider=SHIPPED_PROVIDER, providers=providers,
        )
        ok = isinstance(resolved, Resolution)
        aliases.append({
            "name": name,
            "target": (resolved.ref or None) if ok else None,
            "effort": resolved.effort_requested if ok else None,
            "efforts": supported_efforts(resolved.info) if ok and resolved.info is not None else None,
        })
    # The count beside each stored `[models] enabled` entry, by the rule that
    # decides what a non-admin may pick; the page counts a typed one itself.
    pattern_counts = {
        pattern: len(enabled_refs(catalogue, [pattern]))
        for pattern in (config.models.enabled or [])
        if isinstance(pattern, str)
    }
    return {"sources": sources, "aliases": aliases, "pattern_counts": pattern_counts}


def _iso_from_epoch(value: float | None) -> str | None:
    from datetime import datetime, timezone

    if value is None:
        return None
    try:
        return datetime.fromtimestamp(value, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (OverflowError, OSError, ValueError):
        return None


def _walk(
    obj: Any, prefix: str, sections: list[dict], *, label: str, ctx: dict, default: Any,
) -> None:
    """Emit one section for ``obj``, recursing into nested dataclass fields.

    A nested dataclass becomes its own dotted section (``brain.native``) rather
    than a nested object, so the frontend renders one flat list of sections and
    the editor addresses every field by one path. ``default`` is the same
    section of a default ``Config``, or ``None``.
    """
    from istota import config as config_module

    fields: list[dict] = []
    nested: list[tuple[str, Any, Any]] = []
    hints = _type_hints(type(obj))

    for f in dataclasses.fields(obj):
        if prefix == "" and f.name in _EXCLUDED_TOP_LEVEL:
            continue
        # Loader output inside a section (`servarr.incomplete_apps`) is no
        # setting; the surface that reports it is the section's own card.
        if prefix and f"{prefix}.{f.name}" in config_module._NOT_CONFIGURATION:
            continue
        value = getattr(obj, f.name, None)
        default_value = getattr(default, f.name, _MISSING) if default is not None else _MISSING
        if dataclasses.is_dataclass(value) and not isinstance(value, type):
            nested.append((f.name, value, None if default_value is _MISSING else default_value))
            continue
        entry = _field_entry(prefix, f.name, value)
        entry.update(_editor_keys(ctx, prefix, f.name, hints.get(f.name), value, default_value))
        fields.append(entry)

    sections.append({"key": prefix or "general", "label": label, "fields": fields})

    for name, value, default_value in nested:
        child_prefix = f"{prefix}.{name}" if prefix else name
        _walk(value, child_prefix, sections, label=f"[{child_prefix}]", ctx=ctx, default=default_value)


def _problems(check: Any) -> list[dict]:
    from istota.config_editor.check import problems_of

    return [] if check is None else problems_of(check)


_REMOVABLE_KINDS = frozenset({"unknown", "retired"})


def _file_problems(
    check: Any, document: dict | None, *, config_managed: bool, secrets_managed: bool = False,
) -> list[dict]:
    """The current file's problems, with a remove or move action where one works.

    An unknown or retired key, and a file credential also set inline, carry
    `action: "unset"` when the file holds the key through tables alone, which
    is what an `unset` op can reach; one inside an array of tables is removed
    in the raw editor. A file credential held only inline carries
    `action: "move"`, which writes both the config and the secrets, so either
    being managed drops it. A managed config offers no action.
    """
    import os

    from istota.config_editor.edits import file_credential_problems, normalized

    found = _problems(check)
    if document is None:
        return found
    found += file_credential_problems(document, os.environ)
    read = normalized(document)
    for problem in found:
        path = tuple(problem.get("path") or ())
        held = bool(path) and not config_managed and (
            _lookup(document, path)[0] or _lookup(read, path)[0]
        )
        if problem.get("action") == "move":
            if held and not secrets_managed:
                continue
            problem.pop("action")
            continue
        removable = problem.get("action") == "unset" or problem.get("kind") in _REMOVABLE_KINDS
        if removable and held:
            problem["action"] = "unset"
        else:
            problem.pop("action", None)
    return found


def _raw_document(redacted: dict | None) -> str | None:
    """The whole file for the raw editor, a sentinel at every secret leaf."""
    from istota.lib import toml_write

    if redacted is None:
        return None
    if not redacted:
        return ""
    try:
        return toml_write.dumps(redacted)
    except toml_write.TomlWriteError:
        return None


def _value_at(config: Any, path: tuple[str, ...]) -> Any:
    node = config
    for segment in path:
        # `servarr.apps` is a dict field: its keys are path segments too.
        node = node.get(segment) if isinstance(node, dict) else getattr(node, segment, None)
    return node


#: Where the stack mounts its secret files, in every container.
STACK_SECRETS_DIR = Path("/run/secrets")

def _env_override_reason(variable: str) -> str:
    return (
        f"Set by the environment variable {variable}, which wins over "
        "config.toml, so an edit here would do nothing. Change it on the host."
    )


def _file_holds_value(secrets_dir: Path, name: str) -> bool:
    """Whether the stack's secret file `name` supplies a value, without reading it.

    `istota-secrets` exports `$(cat file)`, which strips trailing newlines, and
    skips an empty result, so a non-empty file counts only when its variable
    is set too: a file holding only newlines exports nothing.
    """
    import os

    if not os.environ.get(name.upper(), "").strip():
        return False
    try:
        return (secrets_dir / name).stat().st_size > 0
    except OSError:
        return False


def _secret_source(
    name: str, path: tuple[str, ...] | None, document: dict | None, secrets_dir: Path,
) -> str:
    """Where the credential in secret file `name` comes from, without reading it.

    `document` is the file with the loader's legacy rewrites applied
    (`edits.normalized`). `file` when `/run/secrets/<name>` is non-empty and
    the uppercase variable is set: `istota-secrets` exports each file with a value as that variable,
    in this process too. `environment` when the variable is set over an empty
    file, so it came from outside the stack. `inline` when neither holds it
    and `config.toml` has a value at `path`; `none` otherwise. The file is
    checked with `stat` for its size and never opened.
    """
    import os

    from istota.config_editor import edits, secrets

    if _file_holds_value(secrets_dir, name):
        return "file"
    if os.environ.get(name.upper(), "").strip():
        return "environment"
    if path is not None and document is not None:
        present, value = secrets.lookup(document, path)
        if present and edits._holds_value(value):
            return "inline"
    return "none"


def _admin_candidates(config: "Config") -> list[str]:
    """Who may be picked as an admin: every user with a live sign-in identity,
    the rule `edits.check_admins` holds a submitted list to. Empty when the
    table cannot be read; the editor then still shows the current admins."""
    from istota import db
    from istota.webui import auth as web_auth

    # Opening a missing database creates it, and the default path is relative.
    if not db.database_present(config.db_path):
        return []
    try:
        identities = web_auth.list_identities(config.db_path)
    except Exception as exc:
        logger.warning("admin candidates unavailable: %s", type(exc).__name__)
        return []
    return [identity.user_id for identity in identities if not identity.disabled]


def _listing_key_path_reason(config: "Config") -> str | None:
    """Why the page cannot write the model-listing key: the config points the
    daemon at another file than the stack secret the host applier writes."""
    from istota.config import DEFAULT_ANTHROPIC_LISTING_KEY_FILE

    configured = (config.models.anthropic_listing_key_file or "").strip()
    if not configured or configured == DEFAULT_ANTHROPIC_LISTING_KEY_FILE:
        return None
    return (
        "`[models] anthropic_listing_key_file` names another file, which this page "
        "does not write. Put the key in that file on the host."
    )


def _daemon_only_secret(config: "Config") -> tuple[bool, str]:
    """`set` and `source` for the model-listing key, from the daemon's last
    doctor run: `unknown` until one has said."""
    from istota import doctor

    present = doctor.daemon_listing_key_present(config)
    if present is None:
        return False, "unknown"
    return present, "file" if present else "none"


def _vpn_secret(variable: str) -> tuple[bool, str]:
    """`set` and `source` for a VPN key, from what `istota-stack` said of the file
    when it started this process: `unknown` on a stack it did not start."""
    import os

    answer = os.environ.get(variable, "")
    if answer not in ("0", "1"):
        return False, "unknown"
    return answer == "1", "file" if answer == "1" else "none"


def _section_without_field(dotted: str, sections: list[dict]) -> str | None:
    """The section to show a credential in when no field carries its key: it
    sits inside a table field (`providers`, `servarr.apps`). None when the
    credential has a field of its own."""
    holder = None
    for section in sections:
        for field in section["fields"]:
            if field["key"] == dotted:
                return None
            if dotted.startswith(f"{field['key']}."):
                holder = section["key"]
    return holder


def _secret_files(config: "Config", ctx: dict, sections: list[dict]) -> list[dict]:
    """One entry per stack secrets file: whether it is set, where from, and
    never its value. `section` is set only for one no field shows."""
    import os

    from istota.config_editor.reference import credential_files
    from istota.setup_wizard import (
        DAEMON_ONLY_SECRETS,
        GENERATED_SECRETS,
        SECRET_NAMES,
        TUNNEL_SECRETS,
        VPN_SECRETS,
    )

    schema = ctx["schema"]
    config_keys = {name: dotted for dotted, name in credential_files().items() if name}
    entries = []
    for name in SECRET_NAMES:
        if name in GENERATED_SECRETS or name in TUNNEL_SECRETS:
            continue
        dotted = config_keys.get(name)
        if dotted:
            path = tuple(dotted.split("."))
            is_set = _is_set(_value_at(config, path))
        else:
            path = None
            # No config key reads it; `istota-secrets` exports each file as
            # the uppercase variable, in the web process too.
            is_set = bool(os.environ.get(name.upper(), "").strip())
        if name in DAEMON_ONLY_SECRETS:
            # The model-listing key: mounted on the daemon alone, so this
            # process shows the daemon's last answer, never its own guess.
            is_set, source = _daemon_only_secret(config)
        elif name in VPN_SECRETS:
            is_set, source = _vpn_secret(VPN_SECRETS[name])
        else:
            source = _secret_source(name, path, ctx["read"], ctx["secrets_dir"])
            if source == "none" and path and path[0] == "providers" and ctx["read"] is not None:
                # Loaded from an old name (`config._settle_providers`), which
                # has its own field; clearing this file would change nothing.
                is_set = False
        reason = (
            (schema.READ_ONLY.get(path) if path else None)
            or ctx["managed_reasons"]["secrets"]
        )
        if reason is None and source == "environment":
            reason = _env_override_reason(name.upper())
        if reason is None and name in DAEMON_ONLY_SECRETS:
            reason = _listing_key_path_reason(config)
        # A move writes both resources but keeps the value, so `READ_ONLY`,
        # which refuses a new value, does not stop it.
        movable = (
            source == "inline"
            and ctx["managed_reasons"]["secrets"] is None
            and ctx["managed_reasons"]["config"] is None
        )
        entries.append({
            "name": name,
            "label": dotted or _SECRET_LABELS.get(name, name),
            "config_key": dotted,
            "section": (
                _section_without_field(dotted, sections) if dotted
                else _STANDALONE_SECTIONS.get(name)
            ),
            "set": is_set,
            "source": source,
            "read_only_reason": reason,
            "movable": movable,
            "risky": schema.may_be_risky(path) if path else False,
        })
    return entries


def build_config_view(
    config: "Config",
    *,
    document: str | None = None,
    document_digest: str | None = None,
    check: Any = None,
    applier: dict | None = None,
    managed: dict | None = None,
    started_at: str | None = None,
    secrets_dir: Path = STACK_SECRETS_DIR,
) -> dict:
    """Render the loaded config as ordered, redacted sections.

    ``document`` is the text of ``config.toml`` and ``document_digest`` its
    sha256; ``check`` the ``apply.CheckResult`` of a check of it; ``managed``
    what ``apply.read_managed(..., fail_closed=True)`` returned; ``applier``
    the applier's ``{kind, available, reason}``. Each is optional, and the
    view is the read-only one without it. ``secrets_dir`` is where the stack's
    secret files are, whose sizes alone decide a credential's ``source``.
    """
    import tomli

    from istota.apply import without_own_header
    from istota.config_editor import backup, edits, schema, secrets
    from istota.config_editor.applier import NO_APPLIER
    from istota.config_editor.reference import field_docs

    parsed = None
    if document is not None:
        try:
            parsed = tomli.loads(document)
        except tomli.TOMLDecodeError:
            parsed = None
    managed_by = managed_state(managed)
    applier_state = dict(applier) if applier is not None else dict(NO_APPLIER)
    try:
        docs = field_docs(Path(config.skills_dir).parent)
    except (OSError, TypeError):
        docs = {}
    # Fields are looked up where the loader reads them, so a key still at an
    # old spelling shows in its new place; the raw editor keeps the file as is.
    read = edits.normalized(parsed) if parsed is not None else None
    ctx = {
        "schema": schema,
        "config": config,
        "document": parsed,
        "redacted": secrets.redact_document(parsed) if parsed is not None else None,
        "read": read,
        "read_redacted": secrets.redact_document(read) if read is not None else None,
        "docs": docs,
        "managed_reasons": {
            resource: _managed_reason(entry) for resource, entry in managed_by.items()
        },
        "secrets_dir": secrets_dir,
    }
    try:
        default_config = type(config)()
    except Exception:  # noqa: BLE001 - a subclass needing arguments has no defaults to show
        default_config = None

    sections: list[dict] = []
    _walk(config, "", sections, label="General", ctx=ctx, default=default_config)

    # `users` is excluded from the walk but reported as a count so an admin can
    # see the instance has users without seeing their config.
    general = sections[0]
    users = getattr(config, "users", {}) or {}
    users_entry = _field_entry("", "users", users)
    users_entry.update(_editor_keys(
        ctx, "", "users", _type_hints(type(config)).get("users"), users,
        getattr(default_config, "users", _MISSING) if default_config is not None else _MISSING,
    ))
    general["fields"].append(users_entry)
    # General only: it is a grab-bag of ~25 unrelated top-level keys where
    # declaration order says nothing, so alphabetical is easier to scan. A
    # `[section]` keeps its declaration order, which groups related knobs.
    general["fields"].sort(key=lambda f: f["name"])
    for name, (label, doc) in _OWN_SECTION_TOP_LEVEL.items():
        moved = [f for f in general["fields"] if f["name"] == name]
        if not moved:
            continue
        general["fields"] = [f for f in general["fields"] if f["name"] != name]
        for entry in moved:
            entry["doc"] = entry.get("doc") or doc
        # Beside the brain and model sections it configures for.
        after = max(
            (i for i, s in enumerate(sections) if s["key"].startswith("brain")),
            default=len(sections) - 1,
        )
        sections.insert(after + 1, {"key": name, "label": label, "fields": moved})

    return {
        "config_path": str(config.config_path) if config.config_path else None,
        "editable": bool(applier_state["available"]) and document_digest is not None,
        "sections": sections,
        "applier": applier_state,
        "managed": managed_by,
        "document_digest": document_digest,
        "started_at": started_at,
        "problems": _file_problems(
            check, parsed, config_managed=ctx["managed_reasons"]["config"] is not None,
            secrets_managed=ctx["managed_reasons"]["secrets"] is not None,
        ),
        "raw_toml": _raw_document(ctx["redacted"]),
        # The plain download measures itself against the server's limit and
        # preamble rather than keeping copies of either.
        "backup_limits": {
            "config_bytes": backup.CONFIG_MAX_BYTES,
            "config_preamble": backup.CONFIG_PREAMBLE,
        },
        "backup_encrypted_available": backup.encrypted_backup_available(),
        "has_comments": edits.has_comments(without_own_header(document)) if document is not None else False,
        "secrets": _secret_files(config, ctx, sections),
        "model_catalogue": model_catalogue(config),
        "mail_providers": mail_providers.as_dicts(),
        "admins": {
            "users": sorted(str(user) for user in (getattr(config, "admin_users", None) or ())),
            "candidates": _admin_candidates(config),
            "read_only_reason": ctx["managed_reasons"]["admins"],
        },
    }
