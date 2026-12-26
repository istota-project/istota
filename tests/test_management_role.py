"""The optional Ansible management role, held to the names it shares with istota.

`ansible/` is a thin wrapper: it writes `host.env`, the stack's `.env` keys,
the secrets files and an `istota apply` plan from variables, and calls
`provision.sh`, `istota-stack` and the VM's `istota` wrapper. Its whole
contract with this repository is a handful of name lists, and a role kept
anywhere else drifts the first time one of them grows (five secrets were added
in the one-deployment-shape spec's Stage 8). So each list is read from the
role's YAML on one side and from the code on the other:

- the secret names against `setup_wizard.SECRET_NAMES`;
- the `host.env` keys against what `provision.sh` documents and reads, what
  `istota-stack` reads, and what the wizard writes;
- the `.env` keys against `setup_wizard.stack_env_values`, with the values
  the role derives for each ingress mode rendered here and compared with the
  wizard's for the same answers;
- the `istota-stack` verbs the role calls against the script's own dispatch.

And five rules about the role's own tasks: root writes nothing below
`config/` or `secrets/`; every task whose arguments carry a secret has
`no_log`, and no secret value is on an argv; an exit 2 counts as a change
only when the command ran; the provision and image decisions come after
the inputs they read; and the application settings reach istota as one
`istota apply --input-format role-vars` envelope in two parts, the config
before the image check and the user settings after the stack is healthy,
each checked through `settings_plan.role_input.convert_role_input` here.

The release key is a bootstrap value: once `istota-stack release-key` can
name the VM's key, the role compares rather than writes (`TestTheReleaseKey`).

The role itself runs only in the vm tier (`tests/vm/test_management_role.py`).
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

import jinja2
import pytest
import yaml

from istota import setup_wizard

REPO = Path(__file__).resolve().parent.parent
ROLE = REPO / "ansible"
PROVISION = REPO / "host" / "provision.sh"
ISTOTA_STACK = REPO / "host" / "istota-stack"

STACK_COMMAND = "{{ istota_stack_command }}"
CLI_COMMAND = "{{ istota_cli_command }}"


def _load(relative: str):
    return yaml.safe_load((ROLE / relative).read_text())


def _defaults() -> dict:
    return _load("defaults/main.yml")


def _tasks() -> list[dict]:
    """Every task in the role, blocks flattened, handlers included."""
    found: list[dict] = []

    def walk(items):
        for item in items or []:
            if not isinstance(item, dict):
                continue
            found.append(item)
            for key in ("block", "rescue", "always"):
                walk(item.get(key))

    for name in ("tasks/main.yml", "tasks/push.yml", "handlers/main.yml"):
        walk(_load(name))
    return found


def _command_argv(task: dict) -> list | None:
    """A command task's argv: a YAML list, or the literal list a templated
    argv starts with (`"{{ [istota_stack_command, 'apply', path] + flags }}"`),
    with each variable in it written back as `{{ name }}`."""
    for module in ("ansible.builtin.command", "command"):
        body = task.get(module)
        if not isinstance(body, dict):
            continue
        argv = body.get("argv")
        if isinstance(argv, list):
            return argv
        match = re.match(r"^\{\{\s*\[([^\]]*)\]", str(argv or ""))
        if match:
            items = [item.strip() for item in match.group(1).split(",")]
            return [item[1:-1] if item[:1] in "'\"" else f"{{{{ {item} }}}}" for item in items]
    return None


# --- the code's side --------------------------------------------------------


def _documented_host_env_keys() -> set[str]:
    """The keys provision.sh's header lists as host.env's contract."""
    text = PROVISION.read_text()
    header = text.split("# The machine's choices come from", 1)[1].split("set -euo pipefail", 1)[0]
    keys: set[str] = set()
    for line in header.splitlines():
        match = re.match(r"^#\s{2,}([A-Z][A-Z0-9_]*(?:, [A-Z][A-Z0-9_]*)*)(?:\s|$)", line)
        if match:
            keys.update(match.group(1).split(", "))
    return keys


def _read_host_env_keys() -> set[str]:
    """The keys provision.sh and istota-stack actually look up in host.env."""
    keys = set(re.findall(r"\bhost_env ([A-Z][A-Z0-9_]*)\b", PROVISION.read_text()))
    keys |= set(re.findall(r'env_get "\$HOST_ENV" ([A-Z][A-Z0-9_]*)\b', ISTOTA_STACK.read_text()))
    return keys


def _stack_verbs() -> set[str]:
    text = ISTOTA_STACK.read_text()
    main = text.split("\nmain() {", 1)[1].split("\n}\n", 1)[0]
    verbs: set[str] = set()
    for arm in re.findall(r"^\s+([a-z|-]+)\)", main, re.M):
        verbs.update(arm.split("|"))
    return verbs


# --- rendering the role's derived values ------------------------------------


def _render(variables: dict) -> dict:
    """Resolve the role's `{{ }}` values the way Ansible would, for plain Jinja.

    Only the core filters plus `bool`: the derived values in defaults are kept
    to those, so this renderer and Ansible's agree.
    """
    env = jinja2.Environment(undefined=jinja2.StrictUndefined)
    env.filters["bool"] = lambda value: value if isinstance(value, bool) else str(value).lower() in ("1", "true", "yes", "on")

    class Vars(dict):
        """Each variable resolved when a template looks it up, so defaults may
        refer to one another without resolving the rest."""

        def __getitem__(self, name):
            return resolve(dict.__getitem__(self, name))

    lookup = Vars(variables)

    def resolve(value, depth=0):
        if depth > 20:
            raise AssertionError(f"unresolvable template: {value!r}")
        if isinstance(value, str) and "{{" in value:
            template = env.from_string(value)
            text = env.concat(template.root_render_func(template.new_context(lookup, shared=True)))
            return resolve(text, depth + 1)
        if isinstance(value, dict):
            return {k: resolve(v, depth) for k, v in value.items()}
        if isinstance(value, list):
            return [resolve(v, depth) for v in value]
        return value

    return {name: resolve(value) for name, value in variables.items()}


#: Answers the wizard can be given, and the role variables that say the same.
MODES = {
    "local": dict(ingress="local", hostname="localhost:8080"),
    "local-other-port": dict(ingress="local", hostname="localhost:9090"),
    "local-no-port": dict(ingress="local", hostname="localhost"),
    "direct-acme": dict(ingress="direct", hostname="istota.example.com", tls_cert_source="acme"),
    "direct-files": dict(ingress="direct", hostname="istota.example.com", tls_cert_source="files"),
    # A public port behind TLS: DOMAIN is the bare name certbot and the
    # self-signed certificate take (#1206).
    "direct-public-port": dict(ingress="direct", hostname="istota.example.com:8443", tls_cert_source="acme"),
    "proxied": dict(ingress="proxied", hostname="istota.example.com", upstream_proxy="192.0.2.10",
                    listen_addr="10.0.0.5", listen_port=8080, tls_cert_source=""),
    "proxied-port": dict(ingress="proxied", hostname="istota.example.com", upstream_proxy="192.0.2.0/28",
                         listen_addr="10.0.0.5", listen_port=8443, tls_cert_source=""),
    "proxied-files": dict(ingress="proxied", hostname="istota.example.com", upstream_proxy="192.0.2.10",
                          listen_addr="10.0.0.5", listen_port=8443, tls_cert_source="files"),
    "proxied-self-signed": dict(ingress="proxied", hostname="istota.example.com", upstream_proxy="192.0.2.10",
                                listen_addr="10.0.0.5", listen_port=8443, tls_cert_source="self-signed"),
    "proxied-public-port": dict(ingress="proxied", hostname="istota.example.com:8443", upstream_proxy="192.0.2.10",
                                listen_addr="10.0.0.5", listen_port=8443, tls_cert_source="self-signed"),
    "nextcloud-browser": dict(ingress="local", hostname="localhost:8080",
                              nextcloud_url="https://cloud.example.com", profiles=("browser", "signaling")),
    # Talk with the workspace on the state volume: the role sets
    # `istota_storage: local` and leaves `workspace_mount_path` out of the plan.
    "nextcloud-local-workspace": dict(ingress="local", hostname="localhost:8080",
                                      nextcloud_url="https://cloud.example.com", workspace="local"),
}


def _answers(mode: dict) -> setup_wizard.ContainerAnswers:
    return setup_wizard.ContainerAnswers(**mode)


def _role_vars(mode: dict) -> dict:
    variables = dict(_defaults())
    variables.update(
        istota_ingress=mode["ingress"],
        istota_domain=mode["hostname"],
        istota_storage=(
            "nextcloud" if mode.get("nextcloud_url") and mode.get("workspace", "mount") == "mount"
            else "local"
        ),
        istota_rclone_remote=(
            setup_wizard.RCLONE_REMOTE
            if mode.get("nextcloud_url") and mode.get("workspace", "mount") == "mount"
            else ""
        ),
        istota_compose_profiles=list(mode.get("profiles", ())),
    )
    for answer, var in (("tls_cert_source", "istota_tls_cert_source"),
                        ("upstream_proxy", "istota_upstream_proxy"),
                        ("listen_addr", "istota_listen_addr"),
                        ("listen_port", "istota_listen_port")):
        if answer in mode:
            variables[var] = mode[answer]
    return _render(variables)


# --- the tests --------------------------------------------------------------


class TestTheRoleIsThere:
    def test_every_yaml_file_parses(self):
        files = sorted(ROLE.rglob("*.yml"))
        assert files, "no role found under ansible/"
        for path in files:
            yaml.safe_load(path.read_text())

    def test_it_renders_no_unit_template_or_cron(self):
        """provision.sh and istota-stack own the units, nginx and the cron-free
        update path; the role only writes inputs and calls them."""
        assert not (ROLE / "templates").exists()
        for task in _tasks():
            for module in ("template", "ansible.builtin.template", "cron", "ansible.builtin.cron"):
                assert module not in task, task.get("name")

    def test_the_paths_are_the_ones_provision_installs(self):
        defaults = _defaults()
        text = PROVISION.read_text()
        assert f'STACK="${{ISTOTA_STACK_DIR:-{defaults["istota_stack_dir"]}}}"' in text
        assert f'/istota-stack" {defaults["istota_stack_command"]}\n' in text
        assert f'/istota" {defaults["istota_cli_command"]}\n' in text


class TestTheSecretNames:
    def test_the_role_names_every_secret_istota_reads(self):
        names = _defaults()["istota_secret_names"]
        assert len(names) == len(set(names)), "a secret named twice"
        assert sorted(names) == sorted(setup_wizard.SECRET_NAMES)

    def test_istota_secrets_starts_empty(self):
        """Values come from the estate's vault, never from this repository."""
        assert _defaults()["istota_secrets"] == {}


class TestTheHostEnvKeys:
    def test_the_role_writes_exactly_the_keys_provision_documents(self):
        written = set(_defaults()["istota_host_env"])
        assert written == _documented_host_env_keys()

    def test_every_key_provision_and_istota_stack_read_is_written(self):
        read = _read_host_env_keys()
        assert read, "found no host.env lookups; the parser is broken"
        assert read <= set(_defaults()["istota_host_env"])

    def test_every_key_the_wizard_writes_is_written(self):
        wizard = set(setup_wizard.host_env_values(setup_wizard.ContainerAnswers()))
        assert wizard <= set(_defaults()["istota_host_env"])

    @pytest.mark.parametrize("mode", sorted(MODES))
    def test_the_values_are_the_wizards_for_the_same_answers(self, mode):
        wizard = setup_wizard.host_env_values(_answers(MODES[mode]))
        rendered = _role_vars(MODES[mode])["istota_host_env"]
        assert {key: str(rendered[key]) for key in wizard} == wizard


class TestTheStackEnvKeys:
    def test_the_role_writes_exactly_the_keys_the_wizard_owns(self):
        wizard = set(setup_wizard.stack_env_values(setup_wizard.ContainerAnswers()))
        assert set(_defaults()["istota_stack_env"]) == wizard

    @pytest.mark.parametrize("mode", sorted(MODES))
    def test_the_values_are_the_wizards_for_the_same_answers(self, mode):
        wizard = setup_wizard.stack_env_values(_answers(MODES[mode]))
        rendered = _role_vars(MODES[mode])["istota_stack_env"]
        assert {key: str(value) for key, value in rendered.items()} == wizard


class TestTheVerbs:
    def test_the_role_calls_istota_stack_only_by_argv(self):
        """So the verb list below is complete: a call inside a shell string
        would be invisible to it."""
        modules = ("command", "shell", "raw", "script")
        for task in _tasks():
            argv = _command_argv(task)
            if argv is not None and argv[0] == STACK_COMMAND:
                continue
            # This wrapper sources the installed stack helpers; it invokes no verb.
            if argv == ["/bin/bash", "{{ _istota_push_stage.path }}/configure_push.sh",
                        STACK_COMMAND, "{{ _istota_push_stage.path }}"]:
                continue
            for module in modules:
                body = task.get(module, task.get(f"ansible.builtin.{module}"))
                if body is None:
                    continue
                text = yaml.safe_dump(body)
                # The unit is istota-stack.service; the command is the bare name.
                assert "istota_stack_command" not in text, task.get("name")
                assert not re.search(r"istota-stack(\s|$)", text), task.get("name")

    def test_every_verb_the_role_calls_is_one_istota_stack_has(self):
        called = {argv[1] for task in _tasks() if (argv := _command_argv(task)) and argv[0] == STACK_COMMAND}
        assert called >= {"update", "apply"}, called
        assert called <= _stack_verbs(), called - _stack_verbs()

    def test_the_settings_go_through_istota_stack_apply_not_ensure_loops(self):
        """The ensure loops are gone: users, resources, briefings and secrets
        reach istota through `istota-stack apply`, whose one-shot container
        drops to uid 10001, and never by a `docker compose exec` of the
        role's own, which would run as root."""
        for task in _tasks():
            argv = _command_argv(task) or []
            assert "ensure" not in [str(arg) for arg in argv], task.get("name")
            assert "loop" not in task or "ensure" not in task.get("name", ""), task.get("name")
            assert "istota_cli_command" not in yaml.safe_dump(task), task.get("name")
            assert "docker compose exec" not in yaml.safe_dump(task), task.get("name")
        applies = [t for t in _tasks() if (argv := _command_argv(t)) and argv[:2] == [STACK_COMMAND, "apply"]]
        assert [t["name"] for t in applies] == ["istota-stack apply --check (user settings)", "istota-stack apply",
                                                "istota-stack apply (user settings)"]
        for task in applies:
            assert _command_argv(task)[3:5] == ["--input-format", "role-vars"], task["name"]


# --- what root writes ---------------------------------------------------------

#: Modules that write to a path on the VM, and the argument naming it.
_WRITING_MODULES = {
    "copy": "dest", "template": "dest", "lineinfile": "path", "blockinfile": "path",
    "replace": "path", "file": "path", "fetch": "dest", "get_url": "dest", "unarchive": "dest",
}


def _module(task: dict) -> tuple[str, object] | tuple[None, None]:
    for key, body in task.items():
        short = key.removeprefix("ansible.builtin.")
        if short in _WRITING_MODULES or short in ("command", "shell", "set_fact", "assert", "debug", "stat"):
            return short, body
    return None, None


class TestRootWritesNothingUid10001Owns:
    """`config/` and `secrets/` are uid 10001's directories, and Ansible's copy
    follows a link to a directory at its destination. A link 10001 planted
    there would have root write a 10001-owned file anywhere, so the role
    writes nothing below either directory as root: `istota-stack put-files`
    drops to 10001 before it opens anything."""

    def test_no_task_writes_below_config_or_secrets(self):
        for task in _tasks():
            module, body = _module(task)
            if module not in _WRITING_MODULES or not isinstance(body, dict):
                continue
            target = str(body.get(_WRITING_MODULES[module], ""))
            if module == "file" and body.get("state") == "directory":
                # The two directories themselves sit in root's stack directory.
                assert target == "{{ item.path }}", task.get("name")
                continue
            for owned in ("/secrets", "/config"):
                assert f"{{{{ istota_stack_dir }}}}{owned}" not in target, task.get("name")

    def test_the_secrets_and_admins_go_through_put_files_on_stdin(self):
        put = [t for t in _tasks() if (argv := _command_argv(t)) and argv[:2] == [STACK_COMMAND, "put-files"]]
        assert put, "no task calls istota-stack put-files"
        for task in put:
            body = task["ansible.builtin.command"]
            assert "stdin" in body, task.get("name")
            assert task.get("no_log") is True, task.get("name")
            assert not any("istota_secrets" in str(arg) for arg in body["argv"]), task.get("name")


class TestTheRoleClaimsWhatItWrites:
    """The role marks what it manages, so the web's config editor shows those
    resources read-only rather than taking an edit the next play reverts. The
    config is the plan's to claim, with `[meta] managed`, and the role claims
    none of it for the plan (ISSUE-993); the `put-files` request's `managed`
    claims the secrets and the admins, each only while the role sets them."""

    def _env(self):
        env = jinja2.Environment(undefined=jinja2.StrictUndefined)
        env.filters["to_json"] = json.dumps
        env.filters["string"] = str
        return env

    def _put_files(self, secrets: dict, admins: list) -> dict:
        task = next(t for t in _tasks() if t.get("name") == "Secrets and admins")
        env = self._env()
        context = {"istota_secret_names": list(setup_wizard.SECRET_NAMES),
                   "istota_secrets": secrets, "istota_admins": admins}
        for name, template in task["vars"].items():
            context[name] = env.from_string(template).render(context)
        return json.loads(context["_istota_put_files"])

    @pytest.mark.parametrize(("meta", "applied"), [
        ({"source": "snapshot"}, {"source": "snapshot"}),
        ({"source": "snapshot", "managed": False}, {"source": "ansible", "managed": False}),
        ({"source": "estate", "managed": True}, {"source": "estate", "managed": True}),
    ])
    def test_the_plan_decides_whether_the_config_is_claimed(self, meta, applied):
        """The envelope the role writes carries the plan's `[meta]`, and
        `convert_role_input` keeps its `managed`, naming only the source."""
        from istota.settings_plan.role_input import convert_role_input

        config, _ = _settings_parts({"istota_plan": {"meta": meta, "config": {"bot_name": "Zed"}}})
        plan, _ = convert_role_input(config)
        assert plan["meta"] == applied
        assert plan["config"] == {"bot_name": "Zed"}

    def test_a_plan_with_no_meta_claims_nothing(self):
        from istota.settings_plan.role_input import convert_role_input

        config, _ = _settings_parts({"istota_plan": {"config": {"bot_name": "Zed"}}})
        plan, _ = convert_role_input(config)
        assert plan["meta"] == {"source": "ansible"}

    def test_put_files_claims_what_the_role_sets(self):
        request = self._put_files({"anthropic_api_key": "sk"}, ["alice"])
        assert request["managed"] == {"source": "ansible", "secrets": True, "admins": True}

    def test_put_files_releases_what_the_role_does_not_set(self):
        request = self._put_files({}, [])
        assert request["managed"] == {"source": "ansible", "secrets": False, "admins": False}


# --- secrets stay out of output -----------------------------------------------

#: Variables whose value is a credential, or may hold one (a config can).
_SECRET_VARS = {"istota_secrets", "istota_rclone_conf", "istota_plan", "istota_plan_secrets"}
#: Task keys that are conditions or bookkeeping: a variable named there is
#: evaluated, never printed.
_CONDITION_KEYS = {"name", "when", "failed_when", "changed_when", "until", "register",
                   "notify", "no_log", "check_mode", "retries", "delay", "listen"}


def _data(task: dict) -> str:
    """The Jinja in what of a task reaches its arguments or result: a
    variable's name in plain text (a fail_msg) prints no value."""
    module, body = _module(task)
    data = {key: value for key, value in task.items() if key not in _CONDITION_KEYS}
    if module == "assert" and isinstance(body, dict):
        data[next(k for k in task if k.removeprefix("ansible.builtin.") == "assert")] = {
            key: value for key, value in body.items() if key != "that"}
    text = json.dumps(data)
    return "\n".join(re.findall(r"\{\{.*?\}\}|\{%.*?%\}", text, re.S))


def _secret_vars() -> set[str]:
    """The secret variables, plus every fact set from one."""
    names = set(_SECRET_VARS)
    while True:
        grown = set(names)
        for task in _tasks():
            module, body = _module(task)
            if module == "set_fact" and any(re.search(rf"\b{n}\b", _data(task)) for n in names):
                grown |= set(body)
        if grown == names:
            return names
        names = grown


class TestSecretsStayOutOfOutput:
    """`-v` prints a task's arguments and result unless the task has
    `no_log: true`, so any task whose arguments, vars or loop name a secret
    variable carries it. A condition names a variable without printing it."""

    def test_the_derived_secret_facts_are_found(self):
        assert _secret_vars() > _SECRET_VARS

    def test_every_task_carrying_a_secret_has_no_log(self):
        secret = _secret_vars()
        for task in _tasks():
            if "block" in task:
                continue
            text = _data(task)
            named = sorted(n for n in secret if re.search(rf"\b{n}\b", text))
            if named:
                assert task.get("no_log") is True, f"{task.get('name')} carries {named} without no_log"


def _bool(value):
    return value if isinstance(value, bool) else str(value).lower() in ("1", "true", "yes", "on")


def _envs():
    """A text and a native Jinja environment with the filters the role's
    settings tasks use, all of which Ansible's own reduce to here."""
    from jinja2.nativetypes import NativeEnvironment

    text_env = jinja2.Environment(undefined=jinja2.StrictUndefined)
    native_env = NativeEnvironment(undefined=jinja2.StrictUndefined)
    for env in (text_env, native_env):
        env.filters["to_json"] = json.dumps
        env.filters["from_json"] = json.loads
        env.filters["bool"] = _bool
    return text_env, native_env


def _role_context(variables: dict) -> dict:
    from istota.settings_plan.role_input import ROLE_VARIABLES

    defaults = _defaults()
    names = (*ROLE_VARIABLES, "istota_plan_prune", "istota_plan_prune_secrets", "istota_plan_actor")
    return {name: defaults[name] for name in names} | variables


def _settings_parts(variables: dict) -> tuple[dict, dict]:
    """The two `--input-format role-vars` envelopes the role writes for
    `variables`: the config part and the user-settings part."""
    text_env, native_env = _envs()
    task = _tasks()[_index("Split the application settings")]
    context = _role_context(variables)
    for name, template in (task.get("vars") or {}).items():
        context[name] = text_env.from_string(template).render(context)
    facts = {name: native_env.from_string(template).render(context)
             for name, template in task["ansible.builtin.set_fact"].items()}
    return facts["_istota_settings_config"], facts["_istota_settings_users"]


def _apply_argv(name: str, **context) -> list:
    _, native_env = _envs()
    task = _tasks()[_index(name)]
    full = _role_context({}) | {"istota_stack_command": STACK_COMMAND, "ansible_check_mode": False,
                                "_istota_config_input": {"path": "/tmp/config.json"},
                                "_istota_users_input": {"path": "/tmp/users.json"},
                                "_istota_users_check_input": {"path": "/tmp/users-check.json"},
                                "_istota_users_checked": {"skipped": True}} | context
    return native_env.from_string(task["ansible.builtin.command"]["argv"]).render(full)


class TestTheSettingsInput:
    """The role's application variables reach istota as `istota apply
    --input-format role-vars` envelopes, converted by the same Python adapter
    the CLI uses. The config goes first, alone, because the stack cannot
    start without it; everything else waits for an initialized database."""

    VALUE = "kk-secret-value"
    HEADER = ["brain", "native", "extra_headers", "x.tenant"]

    def _canonical(self) -> dict:
        return {
            "istota_plan": {
                "meta": {"version": 1, "generated_by": "snapshot", "source": "snapshot"},
                "config": {"bot_name": "Zed", "brain": {"native": {"extra_headers": {"x.tenant": "<unchanged>"}}}},
                "users": {"alice": {"profile_mode": "update", "profile": {"timezone": "UTC"},
                                    "secrets": [{"service": "karakeep", "keys": ["api_key"]}]}},
                "shared_briefing_blocks": [],
            },
            "istota_plan_secrets": {
                "config": [{"path": self.HEADER, "value": "inline-value"}],
                "users": {"alice": {"karakeep": {"api_key": self.VALUE}}},
            },
        }

    def test_a_canonical_plan_splits_and_each_secret_follows_its_section(self):
        from istota.settings_plan.role_input import convert_role_input

        variables = self._canonical()
        plan, secrets = variables["istota_plan"], variables["istota_plan_secrets"]
        config, users = _settings_parts(variables)
        assert config == {"istota_plan": {"meta": plan["meta"], "config": plan["config"]},
                          "istota_plan_secrets": {"config": secrets["config"]}}
        assert users == {"istota_plan": {k: v for k, v in plan.items() if k != "config"},
                         "istota_plan_secrets": {"users": secrets["users"]}}
        converted, sidecar = convert_role_input(config)
        assert converted["config"] == plan["config"] and converted["meta"] == plan["meta"]
        assert sidecar == {"config": secrets["config"]}
        converted, sidecar = convert_role_input(users)
        assert "config" not in converted and converted["users"] == plan["users"]
        assert converted["shared_briefing_blocks"] == [] and sidecar == {"users": secrets["users"]}

    def test_a_part_with_nothing_to_apply_is_empty(self):
        assert _settings_parts({}) == ({}, {})
        only_config = {"istota_plan": {"config": {"bot_name": "Zed"}}}
        assert _settings_parts(only_config)[1] == {}
        only_users = {"istota_plan": {"users": {"alice": {"profile": {"timezone": "UTC"}}}}}
        assert _settings_parts(only_users)[0] == {}

    def test_a_secret_with_no_section_to_land_in_is_refused_not_dropped(self):
        """A user value with no user settings, or a config value with no
        config, still reaches apply, which refuses it before writing."""
        from istota.settings_plan.role_input import convert_role_input
        from istota.settings_plan.schema import SchemaError

        users_only_secret = {"istota_plan": {"config": {"bot_name": "Zed"}},
                             "istota_plan_secrets": {"users": {"alice": {"karakeep": {"api_key": self.VALUE}}}}}
        _, users = _settings_parts(users_only_secret)
        assert users
        with pytest.raises(SchemaError):
            convert_role_input(users)
        config_only_secret = {"istota_plan": {"users": {"alice": {"profile": {"timezone": "UTC"}}}},
                              "istota_plan_secrets": {"config": [{"path": self.HEADER, "value": "v"}]}}
        config, _ = _settings_parts(config_only_secret)
        assert config
        with pytest.raises(SchemaError):
            convert_role_input(config)

    def test_no_secret_value_is_on_an_argv(self):
        """argv is in root's docker CLI command line and dockerd's exec records."""
        for name in ("istota-stack apply", "istota-stack apply (user settings)",
                     "istota-stack apply --check (user settings)"):
            for check in (False, True):
                argv = _apply_argv(name, ansible_check_mode=check, **self._canonical())
                assert all(isinstance(arg, str) for arg in argv), argv
                assert not any(self.VALUE in arg or "inline-value" in arg for arg in argv), argv


class TestTheSpeechModelThroughTheRole:
    """`istota_plan.config.transcription` needs no variable of its own."""

    @staticmethod
    def _apply(monkeypatch, capsys, tmp_path, model) -> tuple[int, dict, Path]:
        import io

        from istota import cli

        envelope, _ = _settings_parts({"istota_plan": {"config": {
            "bot_name": "Zed", "db_path": str(tmp_path / "istota.db"), "transcription": {"model": model},
        }}})
        config = tmp_path / "config.toml"
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(envelope)))
        monkeypatch.setattr("sys.argv", [
            "istota", "-c", str(config), "apply", "--input-format", "role-vars", "--format", "json", "-f", "-",
        ])
        with pytest.raises(SystemExit) as exit_:
            cli.main()
        return exit_.value.code, json.loads(capsys.readouterr().out), config

    @pytest.mark.parametrize("model", ["cohere-nano", "", "maker/some-gguf/some-Q8_0.gguf"])
    def test_the_model_reaches_the_config(self, monkeypatch, capsys, tmp_path, model):
        from istota.config import load_config

        code, result, config = self._apply(monkeypatch, capsys, tmp_path, model)
        assert code == 2, result
        assert load_config(config).transcription.model == model

    def test_a_name_that_is_not_one_is_refused_and_its_key_named(self, monkeypatch, capsys, tmp_path):
        code, result, config = self._apply(monkeypatch, capsys, tmp_path, "whisper-small")
        assert code == 1 and not config.exists()
        # The JSON result quotes no value from the plan, so it cannot say more.
        assert "transcription.model" in json.dumps(result["errors"])


class TestTheApplyCalls:
    NAMES = ("istota-stack apply", "istota-stack apply (user settings)")

    def test_check_mode_is_a_dry_run(self):
        for name in self.NAMES:
            assert "--dry-run" not in _apply_argv(name, ansible_check_mode=False)
            assert "--dry-run" in _apply_argv(name, ansible_check_mode=True)
            # The command itself runs under --check; --dry-run keeps it from writing.
            assert _tasks()[_index(name)].get("check_mode") is False, name

    def test_the_input_is_the_role_vars_envelope(self):
        assert _apply_argv("istota-stack apply") == [
            STACK_COMMAND, "apply", "/tmp/config.json", "--input-format", "role-vars"]
        assert _apply_argv("istota-stack apply (user settings)") == [
            STACK_COMMAND, "apply", "/tmp/users.json", "--input-format", "role-vars"]

    def test_group_changes_forward_only_an_explicit_actor(self):
        assert "--actor" not in _apply_argv("istota-stack apply (user settings)")
        assert _apply_argv("istota-stack apply (user settings)", istota_plan_actor="alice")[-2:] == ["--actor", "alice"]

    def test_prune_reaches_only_the_user_settings(self):
        """The config is a whole document, so prune means nothing to it."""
        prune = {"istota_plan_prune": True, "istota_plan_prune_secrets": True}
        assert "--prune" not in _apply_argv("istota-stack apply", **prune)
        users = _apply_argv("istota-stack apply (user settings)", **prune)
        assert users[-2:] == ["--prune", "--prune-secrets"]
        only_prune = _apply_argv("istota-stack apply (user settings)", istota_plan_prune=True)
        assert only_prune[-1] == "--prune" and "--prune-secrets" not in only_prune

    def test_istota_stack_restarts_and_the_role_does_not_again(self):
        """`istota-stack apply` restarts the stack once when the result says a
        committed change needs it; the ensure loops' notify restarted it a
        second time."""
        for name in self.NAMES:
            assert "notify" not in _tasks()[_index(name)], name

    def test_the_config_apply_leaves_its_restart_to_the_user_settings(self):
        """A play that changes both halves restarts the stack once (ISSUE-741):
        the config apply defers its restart whenever the user settings apply
        will run after it, and that apply takes it with its own. Whether it
        will is read from the user settings check, which runs on the same
        conditions, rather than from the settings themselves, which carry
        credentials an argv template may not name."""
        checked = {"rc": 0, "stdout": "{}"}
        assert _apply_argv("istota-stack apply", _istota_users_checked=checked)[-1] == "--no-restart"
        assert "--no-restart" not in _apply_argv("istota-stack apply")
        for check in (False, True):
            argv = _apply_argv("istota-stack apply (user settings)", _istota_users_checked=checked,
                               ansible_check_mode=check)
            assert "--no-restart" not in argv
        check_block = next(t for t in _tasks() if t.get("name") == "Check the user settings")
        apply_block = next(t for t in _tasks() if t.get("name") == "Apply the user settings")
        assert set(check_block["when"]) == set(apply_block["when"]) - {
            "not ansible_check_mode or _istota_config_present.stat.exists"}

    def test_a_restart_the_user_settings_took_is_waited_for(self):
        """The health wait before the user settings no longer follows the
        config's restart, so a second one follows the apply that took it."""
        wait = _tasks()[_index("Wait for the daemon service to be healthy after the user settings")]
        first = _tasks()[_index("Wait for the daemon service to be healthy")]
        assert wait["ansible.builtin.shell"] == first["ansible.builtin.shell"]
        assert wait["retries"] == first["retries"] and wait["until"] == f"{wait['register']}.rc == 0"
        assert _index("Wait for the daemon service to be healthy after the user settings") > _index(
            "Report a refused user settings apply")
        assert "not ansible_check_mode" in _when(wait)
        assert "_istota_users_applied" in _when(wait)
        assert "tags" not in wait

    def test_each_input_file_is_private_and_removed_afterwards(self):
        for block_name, write, remove in (
                ("Apply the config", "Write the config input", "Remove the config input file"),
                ("Apply the user settings", "Write the user settings input",
                 "Remove the user settings input file")):
            block = next(t for t in _tasks() if t.get("name") == block_name)
            assert remove in [t.get("name") for t in block.get("always", [])], block_name
            task = _tasks()[_index(write)]
            assert task.get("no_log") is True, write
            assert task["ansible.builtin.copy"]["mode"] == "0600", write


def _failure_message(name: str, result: dict) -> str:
    text_env, native_env = _envs()
    task = _tasks()[_index(name)]
    context = dict(result)
    for key, template in (task.get("vars") or {}).items():
        context[key] = native_env.from_string(template).render(context)
    return " ".join(text_env.from_string(task["ansible.builtin.fail"]["msg"]).render(context).split())


class TestAFailedApplyIsReportedFromItsResult:
    """A refused or partial apply is reported from the result document's
    error codes and operation identities, never by matching words in stdout."""

    NAMES = (("Report a refused config apply", "_istota_applied"),
             ("Report a refused user settings apply", "_istota_users_applied"))

    def _doc(self, **overrides) -> str:
        document = {"version": 1, "dry_run": False, "changed": False, "partial": False, "restart_required": False,
                    "counts": {}, "operations": [], "warnings": [],
                    "errors": [{"code": "validation_error", "path": ["users", "alice", "profile", 0]}]}
        return json.dumps(document | overrides)

    def test_a_refusal_names_its_codes_and_paths(self):
        for name, register in self.NAMES:
            message = _failure_message(name, {register: {"rc": 1, "stdout": self._doc(), "stderr": ""}})
            assert "validation_error at users.alice.profile.0" in message, message
            assert "nothing was written" in message, message
            assert f"{register}.rc == 1" in _when(_tasks()[_index(name)]), name

    def test_a_refusal_carries_its_message_when_the_document_has_one(self):
        """The role's refusals name the variable and the fix; without the
        message a JSON error says only where."""
        errors = [{"code": "validation_error", "path": ["istota_users"],
                   "message": "not a settings variable; the role takes istota_plan and istota_plan_secrets"}]
        for name, register in self.NAMES:
            message = _failure_message(name, {register: {"rc": 1, "stdout": self._doc(errors=errors), "stderr": ""}})
            assert ("validation_error at istota_users: not a settings variable; "
                    "the role takes istota_plan and istota_plan_secrets") in message, message

    def test_a_partial_apply_names_what_was_applied(self):
        operations = [
            {"section": "profile", "user": "alice", "identity": "alice", "action": "update",
             "status": "applied", "changes": []},
            {"section": "resources", "user": "bob", "identity": "folder:/data/x", "action": "create",
             "status": "failed", "changes": []},
        ]
        name, register = self.NAMES[1]
        stdout = self._doc(partial=True, changed=True, operations=operations,
                           errors=[{"code": "execution_failed", "path": ["users", "bob", "resources"]}])
        message = _failure_message(name, {register: {"rc": 1, "stdout": stdout, "stderr": ""}})
        assert "partially applied" in message and "execution_failed at users.bob.resources" in message, message
        assert "profile alice alice" in message and "folder:/data/x" not in message, message

    def test_no_result_document_reports_the_exit_and_stderr(self):
        name, register = self.NAMES[0]
        message = _failure_message(name, {register: {"rc": 1, "stdout": "", "stderr": "update the stack first."}})
        assert "without a result document" in message and "update the stack first." in message, message


class TestACheckShowsTheConfigChangesAPlayWouldWrite:
    """A config the plan does not mark managed can be edited on the VM, in the
    web config editor, and the plan's `config` is the whole file. So under
    --check the role prints the dry run's diff, which is where a play run
    that would undo such an edit says so (ISSUE-993)."""

    NAME = "Report the config changes --check would write"

    def _lines(self, operations: list) -> list:
        _, native_env = _envs()
        document = {"version": 1, "dry_run": True, "changed": True, "partial": False,
                    "restart_required": True, "operations": operations, "warnings": [], "errors": []}
        task = _tasks()[_index(self.NAME)]
        context = {"_istota_applied": {"rc": 2, "stdout": json.dumps(document) + "\n"}}
        return native_env.from_string(task["ansible.builtin.debug"]["msg"]).render(context)

    def test_it_prints_the_diff_of_the_config_operation(self):
        diff = ["--- config.toml", "+++ plan", '-bot_name = "Web edit"', '+bot_name = "Inventory"']
        lines = self._lines([{"section": "config", "identity": "config", "action": "update",
                              "status": "planned", "changes": [{"diff": diff}]}])
        assert lines[1:] == diff
        assert "config.toml" in lines[0] and "istota snapshot --format ansible" in lines[0]

    def test_it_runs_under_check_alone_and_only_for_a_change(self):
        task = _tasks()[_index(self.NAME)]
        assert _when(task) == "ansible_check_mode and _istota_applied.rc == 2"
        block = next(t for t in _tasks() if t.get("name") == "Apply the config")
        names = [t.get("name") for t in block["block"]]
        assert names.index(self.NAME) > names.index("istota-stack apply")
        # Reporting is not a second change: the apply task already counted it.
        assert "changed_when" not in task


def _assert_fails(task_name: str, variables: dict) -> list[str]:
    """The `that` expressions of an assert task that fail for `variables`."""
    env = jinja2.Environment(undefined=jinja2.StrictUndefined)
    env.filters["difference"] = lambda a, b: [x for x in a if x not in b]
    env.filters["bool"] = _bool
    env.filters["basename"] = lambda path: str(path).rsplit("/", 1)[-1]
    # Ansible's `match` test is re.match: anchored at the start only.
    env.tests["match"] = lambda value, pattern: re.match(pattern, str(value)) is not None
    task = _tasks()[_index(task_name)]
    context = _render(_defaults() | (task.get("vars") or {}) | variables)
    return [that for that in task["ansible.builtin.assert"]["that"] if not env.compile_expression(that)(**context)]


class TestTheSettingsVariablesAreCheckedFirst:
    """Contradictory application inputs are refused before the play changes
    anything on the VM; deployment variables may sit beside the plan."""

    CHECK = "Check the application-settings variables"
    PLAN = {"istota_plan": {"users": {"alice": {"profile": {"timezone": "UTC"}}}}}

    def _fails(self, **variables) -> list[str]:
        return _assert_fails(self.CHECK, variables)

    def test_the_check_runs_before_the_first_change(self):
        assert _index(self.CHECK) < _index("Stack directories")
        assert _index("Split the application settings") < _index("Stack directories")

    def test_no_input_or_the_plan_passes(self):
        assert self._fails() == []
        assert self._fails(**self.PLAN, istota_plan_secrets={"users": {}}, istota_plan_prune=True,
                           istota_plan_prune_secrets=True) == []

    def test_deployment_variables_may_sit_beside_the_plan(self):
        assert self._fails(**self.PLAN, istota_secrets={"anthropic_api_key": "k"}, istota_admins=["alice"],
                           istota_rclone_conf="[x]") == []

    def test_a_retired_settings_variable_is_refused_even_empty(self):
        """The role no longer reads them; without the refusal a play would
        apply no settings and report success."""
        retired = "Refuse the retired settings variables"
        assert _index(retired) < _index("Stack directories")
        assert _assert_fails(retired, {}) == []
        assert _assert_fails(retired, self.PLAN) == []
        for name in ("istota_config", "istota_users", "istota_user_resources",
                     "istota_user_briefings", "istota_user_secrets", "istota_user_profile_mode"):
            assert _assert_fails(retired, {name: {}}) == [f"{name} is not defined"], name

    def test_plan_secrets_need_the_plan(self):
        assert self._fails(istota_plan_secrets={"users": {}}) != []

    def test_prune_secrets_needs_prune_and_prune_needs_the_plan(self):
        assert self._fails(**self.PLAN, istota_plan_prune_secrets=True) != []
        assert self._fails(istota_plan_prune=True) != []

    def test_the_inputs_must_be_mappings(self):
        assert self._fails(istota_plan="settings.json") != []
        assert self._fails(**self.PLAN, istota_plan_secrets=["x"]) != []


class TestTheUserSettingsAreCheckedBeforeTheConfig:
    """The user settings are applied after the health wait, but a schema
    error or an unknown field in them must fail the play before the
    config is written. `apply --check` reads no config and no database."""

    CHECK = "istota-stack apply --check (user settings)"
    REPORT = "Report refused user settings"

    def test_the_check_runs_before_the_config_is_written(self):
        assert _index("Split the application settings") < _index(self.CHECK) < _index("istota-stack apply")
        assert _index(self.CHECK) < _index("Write the config input")

    def test_the_check_is_schema_only_and_never_a_change(self):
        for check in (False, True):
            assert _apply_argv(self.CHECK, ansible_check_mode=check) == [
                STACK_COMMAND, "apply", "/tmp/users-check.json", "--input-format", "role-vars", "--check", "--json"]
        task = _tasks()[_index(self.CHECK)]
        assert task.get("check_mode") is False and task.get("changed_when") is False
        failed_when = str(task["failed_when"])
        assert "_istota_users_checked.delta is not defined" in failed_when and "[0, 1]" in failed_when

    def test_it_runs_wherever_the_user_settings_would(self):
        block = next(t for t in _tasks() if t.get("name") == "Check the user settings")
        assert "_istota_settings_users | length > 0" in _when(block)
        assert self.CHECK in [t.get("name") for t in block["block"]]

    def test_a_refusal_fails_the_play_with_its_messages(self):
        stdout = json.dumps({"problems": [{"kind": "discarded", "path": ["istota_users"],
                                           "message": "not a settings variable; the role takes istota_plan"}],
                             "error": None})
        message = _failure_message(self.REPORT, {"_istota_users_checked": {"rc": 1, "stdout": stdout, "stderr": ""}})
        assert "istota_users: not a settings variable; the role takes istota_plan" in message, message
        assert "nothing was written" in message, message
        assert "_istota_users_checked.rc == 1" in _when(_tasks()[_index(self.REPORT)])
        stdout = json.dumps({"problems": [], "error": "the plan in role-vars input does not parse: invalid JSON"})
        message = _failure_message(self.REPORT, {"_istota_users_checked": {"rc": 1, "stdout": stdout, "stderr": ""}})
        assert "does not parse: invalid JSON" in message, message
        message = _failure_message(self.REPORT, {"_istota_users_checked": {"rc": 1, "stdout": "", "stderr": "boom"}})
        assert "boom" in message, message

    def test_the_check_input_is_private_and_removed_afterwards(self):
        block = next(t for t in _tasks() if t.get("name") == "Check the user settings")
        assert "Remove the user settings check file" in [t.get("name") for t in block.get("always", [])]
        task = _tasks()[_index("Write the user settings check input")]
        assert task.get("no_log") is True
        assert task["ansible.builtin.copy"]["mode"] == "0600"


class TestTheUserSettingsWaitForTheStack:
    """The user settings need an initialized database, which the daemon's
    entrypoint makes; the config has to be written before the stack starts."""

    def test_the_config_is_applied_before_the_image_check_and_the_rest_after_health(self):
        assert _index("istota-stack apply") < _index("Does the image have what the config needs")
        assert _index("istota-stack apply (user settings)") > _index("Wait for the daemon service to be healthy")

    def test_check_mode_reports_what_it_cannot_dry_run(self):
        """Under --check on a VM with no deployed release or no config yet,
        there is nothing to dry-run the user settings against."""
        report = _tasks()[_index("Report the user settings --check would apply")]
        assert report.get("changed_when") is True
        assert "ansible_check_mode" in _when(report)
        assert _index("Does the VM have a config") < _index("istota-stack apply (user settings)")


# --- exit codes ---------------------------------------------------------------


class TestAnExitTwoIsOnlyAChangeWhenTheCommandRan:
    """The command module answers rc 2 when it cannot exec the program at all
    (ENOENT), with no start, end or delta. A task treating rc 2 as "changed"
    requires the command to have run."""

    def test_every_rc_two_task_requires_a_delta(self):
        found = 0
        for task in _tasks():
            failed_when = str(task.get("failed_when", ""))
            if "[0, 2]" not in failed_when and "[0, 1, 2]" not in failed_when:
                continue
            found += 1
            register = task["register"]
            assert f"{register}.delta is not defined" in failed_when, task.get("name")
        assert found >= 6


# --- order --------------------------------------------------------------------


def _index(name: str) -> int:
    names = [task.get("name") for task in _tasks()]
    assert name in names, name
    return names.index(name)


class TestTheImageFollowsTheConfig:
    """`istota-stack update` decides from config.toml whether to build Claude
    Code in, and on a first converge the update runs before the apply writes
    the config. So the image is checked against the config after the apply,
    and the same tag rebuilt when it lacks what the config needs."""

    def test_the_check_runs_after_the_apply(self):
        check = [t for t in _tasks() if (argv := _command_argv(t)) and argv[:2] == [STACK_COMMAND, "check-image"]]
        assert check, "no task calls istota-stack check-image"
        assert _index(check[0]["name"]) > _index("istota-stack apply")

    def test_a_mismatch_rebuilds_the_deployed_tag(self):
        rebuild = _index("Rebuild the image for the config")
        task = _tasks()[rebuild]
        assert _command_argv(task)[:2] == [STACK_COMMAND, "update"]
        assert rebuild > _index("istota-stack apply")
        assert rebuild < _index("Restart the stack now if an input changed")


def _assert_holds(variables: dict) -> list[str]:
    """The `that` expressions of the role's variable check that fail for `variables`."""
    env = jinja2.Environment(undefined=jinja2.StrictUndefined)
    env.filters["difference"] = lambda a, b: [x for x in a if x not in b]
    task = _tasks()[_index("Check the variables")]
    context = _render(_defaults() | variables)
    return [that for that in task["ansible.builtin.assert"]["that"] if not env.compile_expression(that)(**context)]


def _when(task: dict) -> str:
    when = task.get("when", "")
    return " and ".join(when) if isinstance(when, list) else str(when)


class TestTheTwoUpdateModes:
    """`release` installs a signed tag named by istota_release; `latest`
    follows main through `update --unsigned latest` and needs no key."""

    PROXIED = {"istota_ingress": "local"}

    def test_release_is_the_default(self):
        assert _defaults()["istota_update_mode"] == "release"

    def test_release_mode_requires_the_signing_key(self):
        assert _assert_holds({"istota_release_signing_key": ""}) != []
        assert _assert_holds({"istota_release_signing_key": "ssh-ed25519 AAAA releases"}) == []

    def test_latest_mode_needs_no_key(self):
        assert _assert_holds({"istota_update_mode": "latest", "istota_release_signing_key": ""}) == []

    def test_an_unknown_mode_is_refused(self):
        assert _assert_holds({"istota_update_mode": "nightly", "istota_release_signing_key": "k"}) != []

    def _update_tasks(self) -> dict[tuple, dict]:
        return {
            tuple(argv[2:]): task for task in _tasks()
            if (argv := _command_argv(task)) and argv[:2] == [STACK_COMMAND, "update"]
            and "Rebuild" not in task["name"]
        }

    def test_each_mode_has_its_own_update_call(self):
        tasks = self._update_tasks()
        assert set(tasks) == {("{{ istota_release }}",), ("--unsigned", "latest")}
        assert "istota_update_mode == 'release'" in _when(tasks[("{{ istota_release }}",)])
        assert "istota_update_mode == 'latest'" in _when(tasks[("--unsigned", "latest")])

    def test_latest_updates_only_when_main_moved(self):
        """An update always rebuilds, so following main compares the name
        `latest-tag` gives with the deployed one first."""
        latest = _index("What main's tip would install")
        task = _tasks()[latest]
        assert _command_argv(task) == [STACK_COMMAND, "latest-tag"]
        assert task.get("check_mode") is False and task.get("changed_when") is False
        follow = self._update_tasks()[("--unsigned", "latest")]
        assert latest < _index(follow["name"])
        assert "_istota_current_tag.stdout" in _when(follow)

    def test_a_new_release_or_a_moved_main_both_reprovision(self):
        when = _when(_tasks()[_index("Provision from the new release")])
        assert "_istota_updated is changed" in when and "_istota_followed is changed" in when

    def test_the_rebuild_keeps_an_unsigned_tag_unsigned(self):
        """Rebuilding the deployed main-<hex> or unsigned tag through a signed
        update would be refused."""
        signed = _tasks()[_index("Rebuild the image for the config")]
        unsigned = _tasks()[_index("Rebuild the image for the config (unsigned tag)")]
        assert _command_argv(signed)[:2] == [STACK_COMMAND, "update"] and "--unsigned" not in _command_argv(signed)
        assert _command_argv(unsigned)[:3] == [STACK_COMMAND, "update", "--unsigned"]
        reread = _index("Read the tag now deployed")
        assert reread > max(_index(t["name"]) for t in self._update_tasks().values())
        assert reread < _index("Rebuild the image for the config")
        for task in (signed, unsigned):
            assert "_istota_deployed" in str(_command_argv(task)) and "_istota_deployed" in _when(task)


def _when_holds(task: dict, context: dict) -> bool:
    env = jinja2.Environment(undefined=jinja2.ChainableUndefined)
    env.filters["bool"] = lambda value: value if isinstance(value, bool) else str(value).lower() in ("1", "true", "yes", "on")
    when = task.get("when", [])
    for condition in (when if isinstance(when, list) else [when]):
        if not env.compile_expression(str(condition))(**context):
            return False
    return True


class TestAnUpdateOnItsOwn:
    """`--tags istota_update` runs the version update and nothing else, the
    play's form of ssh-ing in and running `istota-stack update`; and
    `istota_update_force` runs it when nothing moved, as the command would."""

    UPDATE_ONLY = [
        "Check the variables",
        "Check the VM was bootstrapped from a verified release",
        "Refuse a VM with no checkout",
        "Is istota-stack installed",
        "Read the deployed tag",
        "What main's tip would install",
        "Report the update --check would make",
        "Update to the release",
        "Follow main",
        "Provision from the new release",
        "Read the tag now deployed",
        "The stack is enabled and running",
        "Wait for the daemon service to be healthy",
    ]

    def test_the_tag_selects_exactly_the_update(self):
        tagged = [t["name"] for t in _tasks() if "istota_update" in (t.get("tags") or [])]
        assert tagged == self.UPDATE_ONLY

    def test_nothing_that_writes_config_secrets_or_users_is_tagged(self):
        for task in _tasks():
            if "istota_update" not in (task.get("tags") or []):
                continue
            argv = _command_argv(task) or []
            assert argv[1:2] not in (["apply"], ["put-files"]), task["name"]
            assert "ensure" not in task["name"], task["name"]

    def test_force_is_off_by_default(self):
        assert _defaults()["istota_update_force"] is False

    def _context(self, **overrides) -> dict:
        context = {
            "ansible_check_mode": False, "istota_update_force": False,
            "istota_update_mode": "latest", "istota_release": "",
            "_istota_current_tag": {"stdout": "main-0123456789ab"},
            "_istota_latest": {"stdout": "main-0123456789ab"},
        }
        context.update(overrides)
        return context

    def test_latest_with_main_unmoved_updates_only_when_forced(self):
        follow = _tasks()[_index("Follow main")]
        assert not _when_holds(follow, self._context())
        assert _when_holds(follow, self._context(istota_update_force=True))

    def test_release_unchanged_updates_only_when_forced(self):
        update = _tasks()[_index("Update to the release")]
        same = dict(istota_update_mode="release", istota_release="v1", _istota_current_tag={"stdout": "v1"})
        assert not _when_holds(update, self._context(**same))
        assert _when_holds(update, self._context(istota_update_force=True, **same))

    def test_force_never_updates_in_check_mode(self):
        for name in ("Update to the release", "Follow main"):
            task = _tasks()[_index(name)]
            assert not _when_holds(task, self._context(ansible_check_mode=True, istota_update_force=True,
                                                       istota_update_mode=task["name"] == "Follow main" and "latest" or "release",
                                                       istota_release="v1"))

    OLD_USAGE = "istota-stack: the VM's command ...\n  istota-stack update --unsigned latest\n"

    def test_an_istota_stack_without_latest_tag_does_not_fail_the_play(self):
        """A VM provisioned before `latest-tag` existed answers it with usage
        and 64; the update that follows installs the istota-stack that has it."""
        task = _tasks()[_index("What main's tip would install")]
        env = jinja2.Environment(undefined=jinja2.ChainableUndefined)
        failed = env.compile_expression(str(task["failed_when"]))
        assert not failed(_istota_latest={"rc": 64, "stdout": "", "stderr": self.OLD_USAGE})
        assert failed(_istota_latest={"rc": 64, "stdout": "", "stderr": "usage ... latest-tag ..."})
        assert failed(_istota_latest={"rc": 1, "stdout": "", "stderr": "could not read main"})
        assert not failed(_istota_latest={"rc": 0, "stdout": "main-0123456789ab", "stderr": ""})

    def test_an_unknown_tip_follows_main(self):
        follow = _tasks()[_index("Follow main")]
        old = {"rc": 64, "stdout": "", "stderr": self.OLD_USAGE}
        assert _when_holds(follow, self._context(_istota_latest=old))
        report = _tasks()[_index("Report the update --check would make")]
        assert _when_holds(report, self._context(ansible_check_mode=True, _istota_latest=old,
                                                 _istota_target=""))

    def test_check_mode_reports_a_forced_update(self):
        report = _tasks()[_index("Report the update --check would make")]
        assert "istota_update_force" in _when(report)


class TestThePushTask:
    """A lost signing key is replaced only with the operator's consent, and a
    refusal reaches the operator although the apply task is `no_log`."""

    def _block(self) -> dict:
        return next(item for item in _load("tasks/push.yml") if item.get("name") == "Configure push delivery")

    def test_replacing_a_signing_key_is_off_by_default(self):
        assert _defaults()["istota_push_replace_signing_key"] is False

    def test_the_consent_marker_is_staged_only_when_asked(self):
        task = _tasks()[_index("Stage consent to replace a lost push signing key")]
        assert task["ansible.builtin.copy"]["dest"] == "{{ _istota_push_stage.path }}/replace-signing-key"
        assert "istota_push_replace_signing_key | bool" in _when(task)
        assert _index(task["name"]) < _index("Apply push settings and restart when changed")

    def test_a_failure_reports_the_helpers_stderr_and_still_cleans_up(self):
        block = self._block()
        assert [t["name"] for t in block["always"]] == ["Remove the push staging directory"]
        (report,) = block["rescue"]
        message = report["ansible.builtin.fail"]["msg"]
        env = jinja2.Environment(undefined=jinja2.ChainableUndefined)
        assert env.from_string(message).render(
            _istota_push_applied={"stderr": "The push signing key is missing"}) == "The push signing key is missing"
        assert "The push signing key is missing" not in env.from_string(message).render()
        assert env.from_string(message).render().strip()
        assert "no_log" not in report
        apply = _tasks()[_index("Apply push settings and restart when changed")]
        assert apply.get("no_log") is True


def _push_refusals(key_file: str, push_config: dict) -> list[str]:
    """The push input checks that run for these variables and fail, by task name."""
    env = jinja2.Environment(undefined=jinja2.StrictUndefined)
    context = {"istota_apns_key_file": key_file, "istota_push_config": push_config}
    refused = []
    for task in _load("tasks/push.yml"):
        check = task.get("ansible.builtin.assert")
        if not check or "istota_push_config" not in yaml.safe_dump(check):
            continue
        if not _when_holds(task, context):
            continue
        if not all(env.compile_expression(that)(**context) for that in check["that"]):
            refused.append(task["name"])
    return refused


class TestPushDeliveryInputs:
    """Relay delivery reads no APNs setting (#967): the task neither requires
    nor stages one, and refuses one left over from direct delivery."""

    KEY = "files/AuthKey.p8"
    DIRECT = {"enabled": True, "apns_key_id": "ABCDEFGHIJ", "apns_team_id": "KLMNOPQRST",
              "apns_topic": "com.example.app"}
    RELAY = {"enabled": True, "delivery": "relay", "content": "private",
             "relay_url": "https://relay.example.com/istota"}

    def test_relay_needs_no_apns_key_or_ids(self):
        assert _push_refusals("", self.RELAY) == []

    def test_direct_keeps_todays_checks(self):
        assert _push_refusals(self.KEY, self.DIRECT) == []
        assert _push_refusals(self.KEY, {**self.DIRECT, "delivery": "direct"}) == []
        assert _push_refusals("", self.DIRECT) == ["Check direct delivery inputs"]
        without_id = {k: v for k, v in self.DIRECT.items() if k != "apns_key_id"}
        assert _push_refusals(self.KEY, without_id) == ["Check direct delivery inputs"]

    @pytest.mark.parametrize("key,extra", [
        (KEY, {}), ("", {"apns_key_id": "ABCDEFGHIJ"}), ("", {"apns_team_id": "KLMNOPQRST"}),
        ("", {"apns_topic": "com.example.app"}),
    ])
    def test_relay_refuses_a_leftover_apns_input(self, key, extra):
        assert _push_refusals(key, {**self.RELAY, **extra}) == ["Check relay delivery inputs"]

    def test_an_unknown_delivery_is_refused(self):
        assert _push_refusals(self.KEY, {**self.DIRECT, "delivery": "pigeon"}) == ["Check push deployment inputs"]

    def test_the_apns_key_is_staged_only_for_direct_delivery(self):
        task = _tasks()[_index("Stage the vaulted APNs signing key")]
        assert _when_holds(task, {"istota_push_config": self.DIRECT})
        assert not _when_holds(task, {"istota_push_config": self.RELAY})


class TestTheProvisionDecisionIsDurable:
    """A play that dies after host.env, .env or rclone.conf changed and before
    provision.sh finished must still provision on the next play, so the
    decision is a digest of those inputs compared with the one provision.sh
    records on success, not whether this play's writes changed something."""

    def test_the_digest_is_read_after_every_input_is_written(self):
        digest = _index("What provision.sh would run with")
        for name in ("host.env", "The stack's .env keys", "rclone.conf"):
            assert _index(name) < digest, name
        assert digest < _index("Provision the VM")

    def test_provision_runs_on_a_digest_mismatch(self):
        task = _tasks()[_index("Provision the VM")]
        when = str(task["when"])
        assert "_istota_provision_inputs.stdout" in when and "_istota_provisioned_with" in when
        assert "_istota_host_env is changed" not in when


# --- skill plugins ------------------------------------------------------------

PLUGIN_TASKS = {
    "assert": "Check the skill plugin wheels",
    "copy": "Copy the skill plugin wheels",
    "find": "Find the skill plugin wheels on the VM",
    "prune": "Remove the skill plugin wheels the list does not name",
    "synced": "Has a skill plugin sync run before",
    "report": "Report the plugins --check would change",
    "sync": "Install the skill plugins with istota-stack plugins sync",
}
WHEEL = "example_plugin-0.1.0-py3-none-any.whl"


def _plugin_env() -> jinja2.Environment:
    """Plain Jinja with the Ansible filters and tests the plugin tasks use."""
    env = jinja2.Environment(undefined=jinja2.ChainableUndefined)
    env.filters["basename"] = lambda path: str(path).rsplit("/", 1)[-1]
    env.filters["difference"] = lambda a, b: [x for x in a if x not in b]
    env.filters["bool"] = _bool
    env.tests["changed"] = lambda result: bool((result or {}).get("changed"))
    return env


def _plugin_context(task: dict, **variables) -> dict:
    """`variables` plus the task's own vars, each a `{{ }}` expression,
    evaluated over them."""
    env = _plugin_env()
    context = {"ansible_check_mode": False, "istota_skill_plugins": []} | variables
    for name, template in (task.get("vars") or {}).items():
        expression = str(template).strip()
        assert expression.startswith("{{") and expression.endswith("}}"), name
        context[name] = env.compile_expression(expression[2:-2])(**context)
    return context


def _plugin_when(task: dict, **variables) -> bool:
    env = _plugin_env()
    context = _plugin_context(task, **variables)
    when = task.get("when", [])
    return all(env.compile_expression(str(condition))(**context)
               for condition in (when if isinstance(when, list) else [when]))


def _found(*names: str) -> dict:
    return {"files": [{"path": f"/srv/app/istota/plugins/src/{name}"} for name in names]}


class TestTheSkillPlugins:
    """`istota_skill_plugins` declares the wheels a VM runs (spec:
    external-skill-packages, Stage 6). The role copies each into root's
    `plugins/src/`, removes the wheels the list no longer names, and runs
    `istota-stack plugins sync --no-restart`, whose exit 2 notifies the
    role's one restart, so a play changing plugins and host.env restarts once."""

    def _task(self, key: str) -> dict:
        return _tasks()[_index(PLUGIN_TASKS[key])]

    def test_the_list_starts_empty(self):
        assert _defaults()["istota_skill_plugins"] == []

    # The assert.

    def test_an_empty_list_and_pure_python_wheels_pass(self):
        name = PLUGIN_TASKS["assert"]
        assert _assert_fails(name, {}) == []
        assert _assert_fails(name, {"istota_skill_plugins": [f"/play/files/{WHEEL}"]}) == []
        assert _assert_fails(name, {"istota_skill_plugins": [
            f"files/{WHEEL}", "files/other_plugin-2.0.0.post1+local-py3-none-any.whl"]}) == []

    @pytest.mark.parametrize("path", [
        "files/example_plugin-0.1.0-cp312-cp312-manylinux_2_17_x86_64.whl",
        "files/example_plugin-0.1.0-py2.py3-none-any.whl",
        "files/example_plugin-0.1.0.tar.gz",
        "files/example_plugin.whl",
        "files/example-plugin-0.1.0-py3-none-any.whl",
        "files/_example_plugin-0.1.0-py3-none-any.whl",
        "files/.example_plugin-0.1.0-py3-none-any.whl",
        "files/example plugin-0.1.0-py3-none-any.whl",
        "files/example_plugin-0.1.0-py3-none-any.whl/",
    ])
    def test_anything_but_a_pure_python_wheel_is_refused(self, path):
        assert _assert_fails(PLUGIN_TASKS["assert"], {"istota_skill_plugins": [path]}) != []

    def test_two_entries_with_one_basename_are_refused(self):
        """Both would land on one file in plugins/src/."""
        assert _assert_fails(PLUGIN_TASKS["assert"], {
            "istota_skill_plugins": [f"a/{WHEEL}", f"b/{WHEEL}"]}) != []

    def test_a_string_or_a_mapping_is_refused(self):
        for value in (f"files/{WHEEL}", {"example": f"files/{WHEEL}"}):
            assert _assert_fails(PLUGIN_TASKS["assert"], {"istota_skill_plugins": value}) != [], value

    def test_the_assert_runs_before_the_first_change(self):
        assert _index(PLUGIN_TASKS["assert"]) < _index("Stack directories")

    def test_every_name_the_role_accepts_is_one_plugins_sync_accepts(self):
        """`plugins sync` refuses a wheel name outside its own pattern, so a
        name the role copied and the sync then refused would fail the play
        with the wheel already on the VM. Every position of the role's
        pattern is tried with every printable ASCII character."""
        role = self._task("assert")["vars"]["_istota_plugin_wheel_pattern"]
        match = re.search(r'\[\[ "\$name" =~ (\S+\.whl\$) \]\]', ISTOTA_STACK.read_text())
        assert match, "istota-stack's wheel name check is gone"
        script = match.group(1)
        accepted = 0
        for code in range(32, 127):
            c = chr(code)
            for name in (f"{c}-1-py3-none-any.whl", f"a{c}-1-py3-none-any.whl",
                         f"a-{c}-py3-none-any.whl", f"a-1{c}-py3-none-any.whl"):
                if re.match(role, name):
                    accepted += 1
                    assert re.match(script, name), name
        assert accepted > 100, "the role's pattern accepts almost nothing; the probe is broken"
        assert re.match(role, WHEEL) and re.match(script, WHEEL)

    # The writes.

    def test_each_wheel_is_copied_into_roots_src_as_root(self):
        task = self._task("copy")
        body = task["ansible.builtin.copy"]
        assert body["dest"] == "{{ istota_stack_dir }}/plugins/src/{{ item | basename }}"
        assert body["src"] == "{{ item }}"
        assert (body["owner"], body["group"], body["mode"]) == ("root", "root", "0644")
        assert task["loop"] == "{{ istota_skill_plugins }}"

    def test_the_prune_removes_only_wheels_the_list_does_not_name(self):
        find = self._task("find")["ansible.builtin.find"]
        assert find["paths"] == "{{ istota_stack_dir }}/plugins/src"
        assert find["patterns"] == "*.whl"
        task = self._task("prune")
        assert task["ansible.builtin.file"] == {"path": "{{ item.path }}", "state": "absent"}
        assert task["loop"] == "{{ _istota_plugins_found.files }}"
        listed = [f"files/{WHEEL}"]
        keep = {"path": f"/srv/app/istota/plugins/src/{WHEEL}"}
        drop = {"path": "/srv/app/istota/plugins/src/old_plugin-0.1.0-py3-none-any.whl"}
        assert not _plugin_when(task, istota_skill_plugins=listed, item=keep)
        assert _plugin_when(task, istota_skill_plugins=listed, item=drop)
        assert _plugin_when(task, istota_skill_plugins=[], item=keep), "an empty list removes them all"
        assert _index(PLUGIN_TASKS["find"]) < _index(PLUGIN_TASKS["prune"])

    def test_the_sync_is_the_roles_exit_two_shape_and_notifies_the_restart(self):
        task = self._task("sync")
        assert _command_argv(task) == [STACK_COMMAND, "plugins", "sync", "--no-restart"]
        register = task["register"]
        assert task["changed_when"] == f"{register}.rc == 2"
        assert task["failed_when"] == f"{register}.rc not in [0, 2] or {register}.delta is not defined"
        assert task["notify"] == "Restart the istota stack"
        handlers = [t["name"] for t in _load("handlers/main.yml")]
        assert "Restart the istota stack" in handlers

    def test_the_sync_runs_when_there_is_something_to_sync(self):
        task = self._task("sync")
        nothing = {"_istota_plugins_pruned": {"changed": False},
                   "_istota_plugins_synced_before": {"stat": {"exists": False}}}
        assert not _plugin_when(task, **nothing)
        assert _plugin_when(task, **nothing | {"istota_skill_plugins": [f"files/{WHEEL}"]})
        assert _plugin_when(task, **nothing | {"_istota_plugins_pruned": {"changed": True}})
        # A play that died between the prune and the sync leaves nothing to
        # prune next time; a VM that has synced before syncs again, and an
        # unchanged sync is exit 0 and restarts nothing.
        assert _plugin_when(task, **nothing | {"_istota_plugins_synced_before": {"stat": {"exists": True}}})
        synced = self._task("synced")["ansible.builtin.stat"]
        assert synced["path"] == "{{ istota_stack_dir }}/plugins/.synced"

    def test_the_three_writes_are_skipped_under_check(self):
        listed = {"istota_skill_plugins": [f"files/{WHEEL}"], "_istota_plugins_pruned": {"changed": True},
                  "item": {"path": "/srv/app/istota/plugins/src/old-0.1-py3-none-any.whl"}}
        for key in ("copy", "prune", "sync"):
            task = self._task(key)
            assert "not ansible_check_mode" in _when(task), key
            assert not _plugin_when(task, ansible_check_mode=True, **listed), key
            assert _plugin_when(task, **listed), key

    def test_check_mode_reports_what_would_be_copied_and_removed(self):
        task = self._task("report")
        assert "ansible.builtin.debug" in task and task.get("changed_when") is True
        env = _plugin_env()
        listed = [f"files/{WHEEL}", "files/new_plugin-1.0-py3-none-any.whl"]
        found = _found(WHEEL, "old_plugin-0.1.0-py3-none-any.whl")
        context = _plugin_context(task, ansible_check_mode=True, istota_skill_plugins=listed,
                                  _istota_plugins_found=found)
        assert _plugin_when(task, ansible_check_mode=True, istota_skill_plugins=listed,
                            _istota_plugins_found=found)
        message = env.from_string(task["ansible.builtin.debug"]["msg"]).render(context)
        assert "new_plugin-1.0-py3-none-any.whl" in message and "old_plugin-0.1.0-py3-none-any.whl" in message
        assert WHEEL not in message, message
        same = {"istota_skill_plugins": [f"files/{WHEEL}"], "_istota_plugins_found": _found(WHEEL)}
        assert not _plugin_when(task, ansible_check_mode=True, **same)
        assert not _plugin_when(task, ansible_check_mode=False, istota_skill_plugins=listed,
                                _istota_plugins_found=found)
        # The find is read-only and has to answer under --check for the
        # report to have anything to compare.
        assert self._task("find").get("when") is None

    def test_the_plugin_tasks_come_after_the_update_and_before_the_flush(self):
        """The VM's istota-stack has to have the verb and provision.sh has to
        have made plugins/, and the user settings (which may provision a
        plugin's secret) come after the restart."""
        on_the_vm = [_index(PLUGIN_TASKS[key]) for key in PLUGIN_TASKS if key != "assert"]
        assert min(on_the_vm) > _index("Provision from the new release")
        assert min(on_the_vm) > _index("Read the tag now deployed")
        assert max(on_the_vm) < _index("Restart the stack now if an input changed")
        for key in ("copy", "prune", "synced"):
            assert _index(PLUGIN_TASKS[key]) < _index(PLUGIN_TASKS["sync"]), key

    def test_plugins_joins_the_verb_parity(self):
        called = {argv[1] for task in _tasks() if (argv := _command_argv(task)) and argv[0] == STACK_COMMAND}
        assert "plugins" in called and "plugins" in _stack_verbs()
        text = ISTOTA_STACK.read_text()
        dispatch = text.split("\ncmd_plugins() {", 1)[1].split("\n}\n", 1)[0]
        assert re.search(r"^\s+sync\) cmd_plugins_sync ", dispatch, re.M)
        sync = text.split("\ncmd_plugins_sync() {", 1)[1].split("\n}\n", 1)[0]
        assert re.search(r"^\s+--no-restart\)", sync, re.M)


# --- the release key ------------------------------------------------------------
# istota_release_signing_key is where a VM starts. An update following a signed
# rotation moves the VM past it, so the role reads the key the VM trusts
# (`istota-stack release-key --json`) and acts on the variable by the release
# key rotation spec's three-way rule rather than writing it on every play.

RELEASE_KEY_TASKS = {
    "installed": "Is istota-stack installed",
    "read": "Read the release key the VM trusts",
    "fingerprint": "Fingerprint the role's release key",
    "decide": "Decide what the role does with its release key",
    "note": "Note a release key the VM moved past by rotation",
    "report": "Report the release key change --check would make",
    "trust": "Trust the role's release key",
}

ROLE_KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIRoleKeyRoleKeyRoleKeyRoleKeyRoleKeyRole istota-releases"
ROLE_FP = "SHA256:role"
OLD_STACK_USAGE = "istota-stack: the VM's command ...\n  istota-stack trust-signer KEY\n"
SKIPPED = {"skipped": True, "changed": False}


def _vm_key(fingerprint: str, retired: list[str], key: str = "ssh-rsa AAAAB3Nz istota-releases") -> dict:
    """What `release-key --json` registers, for a VM trusting `fingerprint`."""
    document = {"key": key, "fingerprint": fingerprint, "sequence": len(retired), "retired": retired}
    return {"rc": 0, "stdout": json.dumps(document), "stderr": ""}


def _fingerprinted(fingerprint: str = ROLE_FP) -> dict:
    return {"rc": 0, "stdout": f"256 {fingerprint} istota-releases (ED25519)", "stderr": ""}


def _release_key_action(vm: dict, role_fp: dict, key: str = ROLE_KEY) -> str:
    text_env, _ = _envs()
    task = _tasks()[_index(RELEASE_KEY_TASKS["decide"])]
    template = task["ansible.builtin.set_fact"]["_istota_release_key_action"]
    context = {"istota_release_signing_key": key, "_istota_release_key": vm,
               "_istota_role_key_fingerprint": role_fp}
    return text_env.from_string(template).render(context).strip()


def _host_env_keys_written(action: str, extra: dict | None = None) -> list[str]:
    """The host.env keys the loop writes, given the decision."""
    _, native_env = _envs()
    native_env.filters["combine"] = lambda a, b: {**a, **b}
    native_env.filters["dict2items"] = lambda d: [{"key": k, "value": v} for k, v in d.items()]
    task = _tasks()[_index("host.env")]
    context = {"istota_host_env": {"STORAGE": "local", "RELEASE_SIGNING_KEY": ROLE_KEY},
               "istota_host_env_extra": extra or {}, "_istota_release_key_action": action}
    for name, template in (task.get("vars") or {}).items():
        context[name] = native_env.from_string(template).render(context)
    return [item["key"] for item in native_env.from_string(task["loop"]).render(context)]


class TestTheReleaseKey:
    """The variable is a bootstrap value. The key the VM trusts wins over it,
    a key a rotation retired is left alone with a note, and only a different,
    current key is trusted, by `istota-stack trust-signer`, which under
    --check is reported and not run."""

    def test_the_key_stays_one_of_the_documented_host_env_keys(self):
        assert "RELEASE_SIGNING_KEY" in _defaults()["istota_host_env"]
        assert "RELEASE_SIGNING_KEY" in _documented_host_env_keys()

    @pytest.mark.parametrize("action", ["none", "retired", "trust"])
    def test_the_loop_leaves_the_key_out_once_the_vm_can_say_which_it_trusts(self, action):
        assert _host_env_keys_written(action) == ["STORAGE"]
        # Not through the extra keys either.
        assert _host_env_keys_written(action, {"RELEASE_SIGNING_KEY": "k", "OTHER": "1"}) == ["STORAGE", "OTHER"]

    def test_the_loop_writes_the_key_where_nothing_can_have_rotated(self):
        """No istota-stack yet, or one from before release-key: as before."""
        assert _host_env_keys_written("host.env") == ["STORAGE", "RELEASE_SIGNING_KEY"]

    @pytest.mark.parametrize(("vm", "role_fp", "key", "action"), [
        # No istota-stack yet: the loop writes the key and provision.sh trusts it.
        (SKIPPED, SKIPPED, ROLE_KEY, "host.env"),
        # An istota-stack from before the verb: no rotation can have happened.
        ({"rc": 64, "stdout": "", "stderr": OLD_STACK_USAGE}, SKIPPED, ROLE_KEY, "host.env"),
        (_vm_key(ROLE_FP, ["SHA256:older"]), _fingerprinted(), ROLE_KEY, "none"),
        (_vm_key("SHA256:new", [ROLE_FP]), _fingerprinted(), ROLE_KEY, "retired"),
        (_vm_key("SHA256:new", ["SHA256:older"]), _fingerprinted(), ROLE_KEY, "trust"),
        # No allowed_signers yet: release-key prints empty values.
        (_vm_key("", [], key=""), _fingerprinted(), ROLE_KEY, "trust"),
        # latest mode may leave the variable empty, which clears nothing.
        (_vm_key("SHA256:new", []), SKIPPED, "", "none"),
    ])
    def test_the_three_way_rule(self, vm, role_fp, key, action):
        assert _release_key_action(vm, role_fp, key) == action

    def test_the_read_tolerates_an_istota_stack_without_the_verb(self):
        task = _tasks()[_index(RELEASE_KEY_TASKS["read"])]
        assert _command_argv(task) == [STACK_COMMAND, "release-key", "--json"]
        assert task.get("check_mode") is False and task.get("changed_when") is False
        assert "_istota_stack_installed.stat.exists" in _when(task)
        env = jinja2.Environment(undefined=jinja2.ChainableUndefined)
        failed = env.compile_expression(str(task["failed_when"]))
        assert not failed(_istota_release_key={"rc": 0, "stdout": "{}", "stderr": ""})
        assert not failed(_istota_release_key={"rc": 64, "stdout": "", "stderr": OLD_STACK_USAGE})
        assert failed(_istota_release_key={"rc": 64, "stdout": "", "stderr": "usage ... release-key [--json]"})
        assert failed(_istota_release_key={"rc": 1, "stdout": "", "stderr": "boom"})

    def test_the_fingerprint_is_taken_only_when_there_is_something_to_compare(self):
        task = _tasks()[_index(RELEASE_KEY_TASKS["fingerprint"])]
        assert _command_argv(task) == ["ssh-keygen", "-l", "-E", "sha256", "-f", "-"]
        assert task["ansible.builtin.command"]["stdin"] == "{{ istota_release_signing_key }}"
        assert task.get("check_mode") is False and task.get("changed_when") is False
        assert _when_holds(task, {"_istota_release_key": {"rc": 0}, "istota_release_signing_key": ROLE_KEY})
        assert not _when_holds(task, {"_istota_release_key": SKIPPED, "istota_release_signing_key": ROLE_KEY})
        assert not _when_holds(task, {"_istota_release_key": {"rc": 64}, "istota_release_signing_key": ROLE_KEY})
        assert not _when_holds(task, {"_istota_release_key": {"rc": 0}, "istota_release_signing_key": ""})

    def test_trust_signer_runs_only_for_a_different_current_key_and_never_under_check(self):
        task = _tasks()[_index(RELEASE_KEY_TASKS["trust"])]
        assert _command_argv(task) == [STACK_COMMAND, "trust-signer", "{{ istota_release_signing_key }}"]
        assert _when_holds(task, {"ansible_check_mode": False, "_istota_release_key_action": "trust"})
        assert not _when_holds(task, {"ansible_check_mode": True, "_istota_release_key_action": "trust"})
        for action in ("none", "retired", "host.env"):
            assert not _when_holds(task, {"ansible_check_mode": False, "_istota_release_key_action": action})

    def test_check_mode_reports_the_change_as_a_would_change(self):
        task = _tasks()[_index(RELEASE_KEY_TASKS["report"])]
        assert "ansible.builtin.debug" in task and task.get("changed_when") is True
        assert _when_holds(task, {"ansible_check_mode": True, "_istota_release_key_action": "trust"})
        assert not _when_holds(task, {"ansible_check_mode": False, "_istota_release_key_action": "trust"})
        assert not _when_holds(task, {"ansible_check_mode": True, "_istota_release_key_action": "none"})

    def test_a_retired_key_is_left_alone_with_a_note_naming_the_current_one(self):
        task = _tasks()[_index(RELEASE_KEY_TASKS["note"])]
        assert "ansible.builtin.debug" in task and task.get("changed_when", False) is False
        assert _when_holds(task, {"_istota_release_key_action": "retired"})
        assert not _when_holds(task, {"_istota_release_key_action": "trust"})
        text_env, _ = _envs()
        message = text_env.from_string(task["ansible.builtin.debug"]["msg"]).render(
            _istota_release_key=_vm_key("SHA256:current", [ROLE_FP]))
        assert "SHA256:current" in message and "istota_release_signing_key" in message

    def test_the_output_is_not_hidden(self):
        """A public key: the operator should see what was trusted and why."""
        for key in ("read", "fingerprint", "note", "report", "trust"):
            assert "no_log" not in _tasks()[_index(RELEASE_KEY_TASKS[key])], key

    def test_the_order(self):
        """The decision before the host.env loop it changes; trust-signer
        before provision.sh's digest, so a changed key provisions in the same
        play; all of it before the update verifies a tag against the key."""
        index = {key: _index(name) for key, name in RELEASE_KEY_TASKS.items()}
        assert index["installed"] < index["read"] < index["fingerprint"] < index["decide"] < _index("host.env")
        assert _index("host.env") < index["trust"] < _index("What provision.sh would run with")
        assert max(index.values()) < _index("Update to the release")

    def test_both_verbs_are_istota_stacks(self):
        called = {argv[1] for task in _tasks() if (argv := _command_argv(task)) and argv[0] == STACK_COMMAND}
        assert {"release-key", "trust-signer"} <= called <= _stack_verbs()

    def test_the_decision_reads_what_release_key_and_ssh_keygen_print(self, tmp_path):
        """Through the real seam: istota-stack's own `release-key --json` on a
        stack whose history retired key A for B, and the role's own ssh-keygen
        argv, decide for A, B and a third key C."""
        from tests.support import rotation

        stack = tmp_path / "stack"
        stack.mkdir()
        a, b, c = (rotation.keygen(tmp_path / name) for name in ("a", "b", "c"))
        (stack / "allowed_signers").write_text(f'releases namespaces="git,istota-images" {rotation.pub(b)}\n')
        (stack / "release-key-history").write_text(
            f"1 {rotation.fp(a)} {rotation.fp(b)} 2027-01-15T10:22:03Z rotation\n")
        env = {**os.environ, "ISTOTA_STACK_DIR": str(stack), "ISTOTA_MOUNT_DIR": str(tmp_path / "mount")}
        read = subprocess.run(["bash", str(ISTOTA_STACK), "release-key", "--json"],
                              capture_output=True, text=True, env=env, timeout=60)
        assert read.returncode == 0, read.stderr
        vm = {"rc": 0, "stdout": read.stdout, "stderr": read.stderr}
        argv = _command_argv(_tasks()[_index(RELEASE_KEY_TASKS["fingerprint"])])
        for key, action in ((a, "retired"), (b, "none"), (c, "trust")):
            out = subprocess.run(argv, input=rotation.pub(key) + "\n", capture_output=True, text=True, timeout=60)
            assert out.returncode == 0, out.stderr
            assert _release_key_action(vm, {"rc": 0, "stdout": out.stdout}, rotation.pub(key)) == action, key.name

    def test_a_vm_with_no_history_still_retires_the_key_its_release_rotated_away_from(self, tmp_path):
        """A VM restored or made on B has no history; the record A to B in the
        release it runs is what keeps the role from trusting A again."""
        from tests.support import rotation

        stack = tmp_path / "stack"
        stack.mkdir()
        a, b = (rotation.keygen(tmp_path / name) for name in ("a", "b"))
        (stack / "allowed_signers").write_text(f'releases namespaces="git,istota-images" {rotation.pub(b)}\n')
        rotation.deployed_checkout(stack / "src", (a, b))
        env = {**os.environ, "ISTOTA_STACK_DIR": str(stack), "ISTOTA_MOUNT_DIR": str(tmp_path / "mount")}
        read = subprocess.run(["bash", str(ISTOTA_STACK), "release-key", "--json"],
                              capture_output=True, text=True, env=env, timeout=60)
        assert read.returncode == 0, read.stderr
        vm = {"rc": 0, "stdout": read.stdout, "stderr": read.stderr}
        argv = _command_argv(_tasks()[_index(RELEASE_KEY_TASKS["fingerprint"])])
        out = subprocess.run(argv, input=rotation.pub(a) + "\n", capture_output=True, text=True, timeout=60)
        assert out.returncode == 0, out.stderr
        assert _release_key_action(vm, {"rc": 0, "stdout": out.stdout}, rotation.pub(a)) == "retired"
