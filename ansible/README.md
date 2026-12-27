# The istota management role

An optional Ansible role for operators who manage an istota VM from an estate. It is not an install path: the supported install is `host/cloud-init.yaml` (or `host/provision.sh` by hand) followed by `istota-stack setup`, and nothing here is needed for that. Use this role when an Ansible inventory, rather than a hand-edited file, is the source of truth for the VM's settings.

The role is thin. It writes the inputs `host/provision.sh` and `istota-stack` read, then calls them:

1. `host.env` from variables, the keys of the stack's `.env` that `istota setup` owns, and `rclone.conf` when the storage is Nextcloud.
2. `provision.sh`, when what it acts on (`host.env`, `rclone.conf`, `.env`'s `COMPOSE_PROFILES`, the checkout's commit) differs from the digest its last successful run recorded, or where `istota-stack` is missing. A play that dies between writing an input and `provision.sh` finishing therefore still provisions on the next play.
3. One file per deployment secret under `secrets/` (0400, uid 10001) from vault variables, and `config/admins` when `istota_admins` is set, through `istota-stack put-files`. Both directories are uid 10001's, so the files are written as 10001 with the values on stdin, and root never opens a file there.
4. `istota-stack update <tag>`, only when `istota_release` differs from `ISTOTA_TAG` in `.env`. An update is a deliberate change to that variable.
5. The skill plugin wheels in `istota_skill_plugins`, copied into `plugins/src/` with the wheels the list no longer names removed, then `istota-stack plugins sync --no-restart`. A change restarts the stack through the role's one restart, so a play that also changes `host.env` restarts once.
6. The config, from the `config` of `istota_plan`, applied with `istota-stack apply --input-format role-vars`. Exit 2 is reported as changed. `istota-stack` restarts a running stack once, only when the result says a committed change needs it; when user settings follow, it passes `--no-restart` and leaves that restart to the user settings apply, so a play changing both restarts the stack once (twice when the image is also rebuilt). Before it, the user settings are checked with `istota-stack apply --check --json`, which reads no config and no database, runs under `--check` too and is never a change; a refusal there fails the play, naming the field and the fix, before anything is written.
7. `istota-stack check-image`, after the apply: a build decides from `config.toml` whether Claude Code and Node.js go in, so when the image lacks what the config needs (or has another version than `istota_claude_code_version`), the deployed tag is rebuilt. `istota_install_node` settles Node.js whatever the config says.
8. The user settings, once the stack is healthy: profiles, folder resources, briefings, scheduled jobs, heartbeats, provisionable credentials and shared briefing definitions, from the rest of `istota_plan`. They go through the same `istota-stack apply`, because they need the database the daemon initializes on its first start. The role adds no restart of its own: this apply restarts the stack once for its own changes and for the config's, and the role waits for it to be healthy again.

Both applies read the role's variables from a private 0600 file that is removed afterwards, whatever the outcome; credential values are never on a command line. The command prints `istota apply`'s JSON result, and a refused or partial apply fails the play with the error codes and field paths from that result.

It renders no unit, nginx config or cron entry, and runs no build or migration. `provision.sh` and `istota-stack` own those.

## Before the first run

The VM must already be bootstrapped from a verified release: `host/cloud-init.yaml`, or `host/provision.sh` run from a checkout of a signed tag. The role refuses a VM with no checkout at `/srv/app/istota/src`, because nothing should run from a checkout before its tag is verified, and that bootstrap is where the first verification happens.

## Variables

`defaults/main.yml` lists every variable with a comment, and is the overview of what an operator sets. Its values are generic placeholders, except `istota_release_signing_key`, which defaults to the project's release key (`host/release-signing-key.pub`). An estate's real values (hostnames, addresses, every credential) belong in the estate's own `host_vars` and vault, never in this repository. On an install imported from a bare-metal host, `istota migrate import-bare-metal --emit-plan` writes the rewritten config as a plan, which is a starting point for `istota_plan`.

A minimal `host_vars` file for a proxied VM:

```yaml
istota_release: v0.45.0
istota_ingress: proxied
istota_domain: istota.example.com
istota_upstream_proxy: 192.0.2.10
istota_listen_addr: 10.0.0.5
istota_listen_port: 8080
istota_admins: [alice]
istota_secrets:
  istota_provider_openrouter_api_key: "{{ vault_openrouter_api_key }}"
  istota_web_session_secret_key: "{{ vault_web_session_secret }}"
istota_plan:
  config:
    bot_name: Istota
    site: {hostname: istota.example.com}
    # ... the rest of config.toml
  users:
    alice:
      profile: {display_name: Alice, email_addresses: [alice@example.com]}
```

### Application settings: `istota_plan`

The application settings are one plan, `istota_plan`. The variables the role took before it (`istota_config`, `istota_users`, `istota_user_resources`, `istota_user_briefings`, `istota_user_secrets`, `istota_user_profile_mode`) are retired, and a play that still sets one fails before it changes anything. Deployment variables (`istota_secrets`, `istota_admins`, the `host.env` variables, `istota_rclone_conf`) sit beside it, because a snapshot does not cover them.

`istota_plan` is an `istota apply` plan as a mapping, with the CLI's own field names ([Settings plans](../docs/reference/settings-plan.md)). A snapshot of a running install is one, and `--format ansible` writes it as a `group_vars` file that sets `istota_plan`, so it goes into the inventory as it is:

```sh
plan=$(ssh vm sudo istota snapshot --format ansible) \
  && printf '%s\n' "$plan" | ansible-vault encrypt --output inventory/group_vars/istota/istota_plan.json -
```

The snapshot goes into a variable first because a failed snapshot writes nothing to stdout, and piping it straight into `ansible-vault encrypt` would replace the inventory's plan with an encrypted empty file.

Run that again whenever the VM's settings should become the inventory's. The output holds no credential values; it does hold names, addresses and paths, which is why it goes in the vault. The snapshot writes the same bytes when nothing changed, but `ansible-vault encrypt` salts each run, so the encrypted file changes in git every time; compare with `ansible-vault view` to see whether a setting did. The play applies the inventory's copy, so a setting changed in the web UI since the last snapshot is put back by the next play, and the user gets an inbox notice naming the fields; take a snapshot first when the VM is the source of truth. `ansible-playbook --check` after a snapshot shows no drift.

```yaml
istota_plan_secrets:
  users:
    alice: {karakeep: {api_key: "{{ vault_alice_karakeep }}"}}
```

`istota_plan_secrets` is the plan's private sidecar: `users` maps user, service and key to a value, and `config` replaces inline config credentials by path. The config is managed, and read-only in the web config editor, only when the plan sets `meta.managed = true`: the role passes the plan's `meta` through, adding only `source: ansible` where the plan names no source (or names `snapshot` and sets `managed`). An unmanaged config can be edited in the web, and the next play run replaces every such edit with the inventory's plan; `--check` prints the changes the run would write. Take a snapshot first to keep them. Up to 0.52.0 the role marked every config it applied as managed; to release an install it marked, set `meta: {managed: false}` in `istota_plan` and run the play once, which changes only the marker and restarts nothing. Secrets and the admins list are marked managed when the role sets them. Each user's `profile_mode` stays as the plan says. A snapshot says `update`, which neither adds nor releases a field lock; set `managed` on the profiles the inventory should own.

`istota_plan_prune: true` removes the folders, briefings, jobs and heartbeat checks a user's plan does not list, from the collections it does list. It never removes users or credentials. `istota_plan_prune_secrets: true`, which needs `istota_plan_prune`, also removes the provisionable keys of a service a user's `secrets` entry names but does not list. Both need `istota_plan`.

An image older than this role's `istota-stack` cannot read the role's input and returns no result document. The play then fails with nothing written. Update the release first (`--tags istota_update`), then run the whole play.

### Deployment settings: host.env and .env

The snapshot covers the application settings only. `host.env` (storage, ingress, domain, `SITE_DIR` and the rest) and the role's keys in the stack's `.env` (the release, the compose profiles) come from the deployment variables in the inventory, such as `istota_ingress`, `istota_site_dir` and `istota_update_mode`. The play writes every key it names, so a change made on the VM (`istota-stack host-env KEY=VALUE`, a `setup --force` re-run) is put back by the next play, as a web UI change is.

To see the VM's current values in the role's names, run the converter from the istota checkout the role comes from, without `--old-vars`:

```sh
uv run --project /path/to/istota istota migrate role-vars \
  --host-env <(ssh vm sudo cat /srv/app/istota/host.env) \
  --stack-env <(ssh vm sudo cat /srv/app/istota/.env) \
  --output -
```

It prints `istota_storage`, `istota_ingress`, `istota_site_dir`, `istota_update_mode` and the rest as YAML on stdout. Neither file holds a credential (the release signing key is public), so nothing needs the vault. A key the role has no variable for lands in `istota_host_env_extra`. Copy the values that differ into the inventory's deployment variables by hand: the converter does not write the inventory, because that file also holds `istota_secrets`, `istota_admins` and `rclone.conf`, which the VM's files cannot give back.

To check without changing anything, run the play with `--check --tags istota`. The `host.env` and `.env` tasks report each key that would change by name (the loop label), not by value; leave off `--diff`, which would print the files. The role sets the keys it names and removes none, so a key on the VM that no variable names stays as it is.

### Release or latest

`istota_update_mode` picks how the VM is updated. `release` (the default) runs the signed tag in `istota_release`, verified against `istota_release_signing_key` (the project's key unless a fork sets its own), and updates only when that variable changes. `latest` follows main: each play asks `istota-stack latest-tag` for the name main's tip would install (`main-<12 hex>`, read from origin without fetching) and runs `istota-stack update --unsigned latest` only when it differs from the deployed one. Nothing is verified in `latest` mode, so no key is required and `istota_release` is ignored. Either way the rebuild after a config change uses the way the deployed tag was installed, so an unsigned tag is rebuilt unsigned.

`istota_release_signing_key` is the key a VM starts from, not the key it trusts for good. A release can carry a signed key rotation, and an `istota-stack update` that follows one moves the VM to the new key on its own. So the role writes the variable into `host.env` only on a VM where `istota-stack` is not installed yet, or is too old to have `istota-stack release-key`. On any other VM it reads `release-key` first and compares:

- The variable names the key the VM trusts: nothing changes.
- The variable names a key a rotation retired: nothing changes, and the play prints the VM's current fingerprint. Copy the VM's key (`istota-stack release-key`) into the variable when convenient. Until then the role leaves the host alone.
- The variable names any other key: the role runs `istota-stack trust-signer` with it, as an operator changing keys by hand would. Under `--check` this is reported as a change and not run.

An empty variable, which `latest` mode allows, changes nothing on a VM that already trusts a key.

```yaml
istota_update_mode: latest
```

To update the version without touching anything else, run the play with `--tags istota_update`: it runs the variable checks, the update for the mode, a provision from the new checkout when the update ran, and waits for the stack to be healthy, and skips the config, the secrets and the users. An update runs only when there is something new, a changed `istota_release` or a moved main. `-e istota_update_force=true` runs it anyway, as typing `istota-stack update` on the VM does, which rebuilds the images and restarts the stack. `--check` reports either.

```sh
ansible-playbook site.yml --limit istota-vm --tags istota_update
ansible-playbook site.yml --limit istota-vm --tags istota_update -e istota_update_force=true
```

### Skill plugins

A skill plugin is a skill packaged as its own Python wheel, outside this repository ([installing plugins](../docs/how-to/extend/install-a-plugin.md) and [writing a plugin](../docs/how-to/extend/write-a-plugin.md) have the details). `istota_skill_plugins` lists the wheels the VM runs, as paths on the controller:

```yaml
istota_skill_plugins:
  - "{{ playbook_dir }}/files/example_plugin-0.1.0-py3-none-any.whl"
```

Each entry must be a pure-Python wheel, named `NAME-VERSION-py3-none-any.whl` with `NAME` starting with a letter or a digit, and no two entries may share a file name. The play refuses anything else before it changes the VM. Each wheel is copied to `/srv/app/istota/plugins/src/` (root's, 0644), and a wheel there that the list does not name is removed, so an empty list removes every plugin. Then `istota-stack plugins sync --no-restart` installs them; its exit 2 is a change and restarts the stack once, with any other input that changed. The sync runs whenever the list is not empty, something was removed, or the VM has synced before, and an unchanged sync is no change.

The wheels are copied after the update, because the plugins directory and the verb come with a release that has them. On a VM still on an older release, an empty list does nothing and a non-empty one fails at the copy. The user settings are applied after the restart, so a plan may provision a plugin's secret (a `plugin_*` service) in the same play, against a stack that already loads the plugin.

### iOS push deployment

`--tags istota_push` updates only `[push]` in the live config and, for direct delivery to APNs, installs an APNs signing key. It skips the saved settings plan, user provisioning, release updates and firewall tasks. The deployed image must already include native push, and for direct delivery HTTP/2 support. A normal role run does not select these tasks; check mode refuses before staging a credential.

```yaml
istota_apns_key_file: "{{ playbook_dir }}/files/app-keys/AuthKey.p8"
istota_push_config:
  enabled: true
  apns_key_id: ABCDEFGHIJ
  apns_team_id: KLMNOPQRST
  apns_topic: com.example.app
```

For relay delivery, the push relay holds the APNs key and the installation reads no APNs setting. Leave `istota_apns_key_file` empty and give no APNs IDs or topic:

```yaml
istota_push_config:
  enabled: true
  delivery: relay
  content: private
  relay_url: https://relay.example.com/istota
```

The task then stages no APNs key, removes `apns_key_path`, `apns_key_id`, `apns_team_id` and `apns_topic` from the live `[push]`, and deletes the key a direct run staged at `config/apns/AuthKey.p8`, after the config stops naming it. The vaulted source in the inventory stays the copy, and a later direct run writes it again. No other file is removed, whatever `apns_key_path` named before. It refuses an APNs input it would only ignore: a set `istota_apns_key_file`, an APNs ID or topic, or an `ISTOTA_APNS_KEY_PATH` override in the host's environment. A `[push]` already on relay delivery is not switched back by settings that leave `delivery` out; set `delivery: direct` to switch back. `istota doctor --only push.relay` then has no APNs setting to warn about.

For private push, add `content: private` to `istota_push_config`. The task handles a signing key only when the merged content is `private`; under `legacy` it ignores `signing_key_path`. On the first enable, the task creates the key: at `signing_key_path` if the config sets it, otherwise at `/data/config/push/signing.pem`, which it writes into `[push]`. It is an Ed25519 key, mode 0600 and owned by the service account, with its public half beside it as `signing.pem.pub`. A rerun leaves a valid key alone. It repairs two things and counts each as a change: a missing `.pub` is written from the private key, and a key owned by the service account with a mode other than 0600 is set to 0600. Everything else refuses the change rather than replacing the key, because a new key makes every enrolled phone enroll again: a key that does not parse, a `.pub` that does not match it, a `.pub` with no private key, a key owned by another account, and a conflicting `ISTOTA_PUSH_SIGNING_KEY_PATH` override.

A lost key is refused too. When the live config already has `content = "private"` and the same `signing_key_path`, and both key files are gone, the task does not create a new pair. Restore the pair from a backup, or accept that every device enrolls again and set `istota_push_replace_signing_key: true` for one run. That variable only creates a missing pair; it never overwrites a valid one, which stays `istota-stack push-key create --force` on the VM (or `istota push keygen --force` wherever the config directory is writable). `istota-stack push-key import` writes a saved key from stdin instead. The apply task is `no_log`, so a refusal is reported by a following task that prints only the helper's error output.

Keep the `.p8` source vault-encrypted. Under direct delivery the role stages it with `no_log` and diff output disabled, then uses the installed stack's container privilege drop to write `config/apns/AuthKey.p8` as the service account, mode 0600. The configured path inside the container is `/data/config/apns/AuthKey.p8`. A conflicting `ISTOTA_APNS_KEY_PATH` override refuses the change. The key's P-256 format is checked locally; matching its key ID and Apple authorization still needs an APNs send.

```sh
ansible-playbook site.yml --limit istota-vm --tags istota_push -e @push-deployment.yml
```

The helper holds the deployment lock and uses the existing settings writer's lock, validation and backups. It preserves unrelated live settings, unspecified push settings and the config-management marker. A changed config or key restarts the stack through its existing restart path; an unchanged rerun does not. A partial write records a restart owed, so a corrected rerun completes the restart. The role removes its staging directory on success or failure.

Refresh the inventory settings snapshot after deployment, before the next full role run. That run still applies the saved plan and can otherwise replace the new push settings. This tag does not merge or deploy application code, send a test notification, or verify phone delivery.

### Writing the config

The plan's `config` is config.toml written as YAML, key for key: a TOML table is a mapping, an array of tables (`[[briefings.shared_blocks]]`) is a list of mappings, and the key names do not change. `config/config.example.toml` documents every key. Credentials go in `istota_secrets` (the deployment's files) or `istota_plan_secrets` (inline config credentials), never in the plan. A key left out takes the code's default, and the apply validates the whole plan through the config loader before it writes anything, so an unknown key warns and a bad value is refused.

```toml
# config.toml
[speech_gate]
mode = "classifier"

[brain.native]
model = "general"
```

```yaml
# host_vars
istota_plan:
  config:
    speech_gate: {mode: classifier}
    brain:
      native: {model: general}
```

### Choosing the speech model

The model that turns voice messages into text is a config setting like any other, and the role has no variable of its own for it:

```yaml
istota_plan:
  config:
    transcription: {model: cohere-nano}   # "" turns transcription off
```

Left out, it is `cohere-2b`, which takes 2 GB of memory while it transcribes. Use `cohere-nano` on a VM with 4 GB. The apply refuses a name that is no model and names `transcription.model`. [Speech transcription](../docs/reference/transcription.md) has the models, their languages and their limits.

A full role run applies the whole saved plan. If the model was changed on the VM after the last snapshot, the run puts the older one back, so take a new snapshot first or change the plan too.

### Moving from the old role

An estate that ran `deploy/ansible/` keeps its settings as flat `istota_*` variables in a vault. After the bare-metal import, `istota migrate role-vars` writes this role's variables from that vault and the migrated VM's own files, so the first `--check` reports no drift:

```sh
ssh vm sudo cat /srv/app/istota/config/config.toml > config.toml   # likewise host.env, .env, rclone.conf
ansible-vault view group_vars/istota.yml > old.yml
uv run istota migrate role-vars --old-vars old.yml --config config.toml \
    --host-env host.env --stack-env .env --rclone-conf rclone.conf --output new.yml
ansible-vault encrypt new.yml
shred -u old.yml config.toml rclone.conf
```

`--old-vars` repeats, later files winning, for a host_vars file on top of group_vars. The output is 0600 and only names are printed. It maps the old secret variables to `istota_secrets` and the old per-user credentials to `istota_plan_secrets`, and keeps the master key and web token key as `vault_istota_secret_key` and `vault_istota_web_token_key` (no task reads them; the vault is their only copy off the VM). It writes no `istota_plan`: the import already put the users and the config on the VM, with the paths rewritten, so the VM's own `istota snapshot --format ansible` is the plan. A Twilio or WhatsApp Cloud credential has no secrets file, so the converter refuses and writes nothing; every old variable it does not carry is listed.

A secret named in `istota_secrets` is written exactly, an empty string included. A secret left out is created empty if its file is missing and otherwise left alone, so a file the wizard or the import wrote survives a play that does not manage it.

## A playbook

```yaml
- hosts: istota
  become: true
  roles:
    - role: /path/to/istota/ansible
```

## Check mode

`ansible-playbook --check` reports drift. Both settings steps run `istota-stack apply --dry-run` against the settings the play would apply, so a changed profile, resource, briefing, job, heartbeat or credential shows as changed, and nothing is written or restarted. The secrets step runs `istota-stack put-files --dry-run`, an update, a provision, a rebuild or a `trust-signer` that would run is reported as changed, and the other file writes are checked as usual. On a VM with no deployed release or no config yet, the user settings cannot be dry-run and are reported as a change.

Skill plugins are not copied, removed or synced under `--check`. One task reports, by file name, the wheels the play would copy and remove; a wheel rebuilt under a file name it already has is not reported. Because nothing is synced, the user settings dry run sees only the plugins the VM already has. A plan naming the secret of a plugin the VM has not synced yet is refused there with `secret_service_not_provisionable`, so the first `--check` of a play that adds a plugin and its secret together fails at that step. A real run, or a `--check` after the plugin is synced, does not.

## Tests

`tests/test_management_role.py`, in the default suite, holds the role's names to the code: the secret names to `setup_wizard.SECRET_NAMES`, the `host.env` keys to what `provision.sh` documents and reads and what `istota-stack` reads, the `.env` keys and their derived values to the wizard's, and the `istota-stack` verbs the role calls to the script's own. It also requires that no task writes below `config/` or `secrets/`, that every task whose arguments carry a secret has `no_log`, that no secret value is on an argv, and that an exit 2 counts as a change only when the command ran. For the skill plugins it checks the wheel name refusals, that every name the role accepts is one `plugins sync` accepts, the copy's owner and mode, the prune, the sync's exit codes and restart, that none of them writes under `--check`, and their place between the update and the restart. For the release key it checks that the `host.env` loop leaves the key out once the VM can name its own, the three-way rule (run against `istota-stack release-key --json` and `ssh-keygen` for real), and that `trust-signer` never runs under `--check`. It renders the role's settings envelopes and passes each through `istota apply`'s own converter, and checks the variable refusals, the `--dry-run` and prune flags, and the failure message read from a result document. The vm tier applies its proxied and nextcloud modes with this role and checks that a `--check` right after a converge changes nothing, that a link planted in `secrets/` is not written through, that a provision a dead play left undone runs on the next, that a claude_code brain gets an image with Claude Code, and that the VM's own snapshot used as `istota_plan` is no drift while a profile changed in it is drift under `--check` and is applied by a converge (`tests/vm/test_management_role.py`).
