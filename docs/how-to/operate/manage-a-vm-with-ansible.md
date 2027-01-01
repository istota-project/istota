---
sidebar_label: Manage a VM with Ansible
---

# How to manage a VM with Ansible

This guide shows you how to keep an Istota server's settings, credentials and release in an Ansible inventory.

This is an extra for people who already manage their machines with Ansible. It does not install Istota, and an install does not need it. Once you use it, the inventory is the source of truth: a change made in the web UI or on the machine is put back by the next play, unless you take a snapshot first.

## Before you start

- Install the machine with [`install.sh --server`](../install/install-on-a-server.md) or `host/cloud-init.yaml`. The role refuses a machine without a verified checkout.
- Have the `ansible/` directory of an Istota checkout on the controller, at the release the machine runs or a newer one.
- Have a vault for the credentials.

Two files in that directory have the detail. `ansible/defaults/main.yml` lists every variable, with a comment. `ansible/README.md` says what each step does.

## Take over a machine

1. If the machine has not been set up, stop the setup page, which waits on port 443 for an hour. The role configures the machine instead:

   ```bash
   sudo systemctl stop istota-setup
   ```

   To avoid starting it at all, install with `--terminal-setup` and no terminal, which stops after the build.

   Such a machine has no settings to take over, so you write them all: `istota_plan` with the whole configuration, and in `istota_secrets` also `istota_web_session_secret_key`, a random value from `openssl rand -hex 32`. Without that key the web UI does not start. `ansible/README.md` has a small example. If you would rather not write the configuration by hand, finish setup first and go on with step 2.

2. If it has been set up, take its settings into the inventory:

   ```bash
   plan=$(ssh vm sudo istota snapshot --format ansible) \
     && printf '%s\n' "$plan" | ansible-vault encrypt --output inventory/group_vars/istota/istota_plan.json -
   ```

   This sets `istota_plan`. It has names, addresses and paths, but no credentials.

3. Write the variables of the machine itself in its `host_vars`, with your own values:

   ```yaml
   istota_release: v0.60.0
   istota_ingress: proxied
   istota_domain: istota.example.com
   istota_upstream_proxy: 192.0.2.10
   istota_listen_addr: 10.0.0.5
   istota_listen_port: 8080
   istota_admins: [alice]
   istota_secrets:
     istota_provider_openrouter_api_key: "{{ vault_openrouter_api_key }}"
   ```

   A snapshot does not have these. `istota migrate role-vars`, given the machine's `host.env` and `.env`, prints the first six under the role's names.

   Each play writes `host.env` from the role's variables, and an empty variable empties the line there. If the machine trusts a certificate file of your own, set `istota_ssl_cert_file` or `istota_ssl_cert_dir`, which are `SSL_CERT_FILE` and `SSL_CERT_DIR` in [`host.env`](../../reference/environment-variables.md#hostenv-and-env). A value set there by hand is lost at the next play.

   `istota_secrets` takes the credentials that have a file, and `istota_plan_secrets` those of users and those written in the config. A credential you leave out stays as it is. An empty string empties it.

4. Add the role to a playbook:

   ```yaml
   - hosts: istota
     become: true
     roles:
       - role: /path/to/istota/ansible
   ```

5. See what a play would change, then run it:

   ```bash
   ansible-playbook site.yml --limit istota-vm --check
   ansible-playbook site.yml --limit istota-vm
   ```

   Do not add `--diff`, which would print files that hold secrets.

## Change a setting

Change the plan in the inventory and run the play. If someone changed settings in the web UI and you want to keep them, take the snapshot again first.

To make the config read-only in the web UI, set `meta: {managed: true}` in `istota_plan`.

The play only adds and changes. To have it also remove the folders, briefings, jobs and checks that a user's plan does not list, set `istota_plan_prune: true`. `istota_plan_prune_secrets: true` also deletes stored credentials that it leaves out, in the services it names. Look at `--check` before either.

## Update Istota

Change `istota_release` and run the play. To run only the update:

```bash
ansible-playbook site.yml --limit istota-vm --tags istota_update
```

With `istota_update_mode: latest`, each play follows the newest commit of `main` instead. Nothing is verified in that mode. To rebuild the release the machine has already, add `-e istota_update_force=true`.

`istota_release_signing_key` is the key a new machine starts from. When a release changes the project's key, the machine follows by itself, and the play tells you to copy the new one into the variable. Any other key you put there is one the machine will trust from then on.

## Install skill plugins

List the wheels by their paths on the controller:

```yaml
istota_skill_plugins:
  - "{{ playbook_dir }}/files/example_plugin-0.1.0-py3-none-any.whl"
```

A wheel on the machine that is not in the list is removed, so list them all. `--check` names the wheels it would copy or remove. If a play adds a plugin together with its secret, the first `--check` stops with `secret_service_not_provisionable`, because the machine does not have the plugin yet. The real run does not.

## Set up iOS push

Set `istota_push_config`, and for direct delivery `istota_apns_key_file`. Then run the part of the role that a normal play leaves out:

```bash
ansible-playbook site.yml --limit istota-vm --tags istota_push
```

Take a new snapshot afterwards, or the next full play puts the old push settings back. The README has the variables for both ways of delivery, and what happens to a lost signing key.

## If you come from the old role

The role that installed Istota without containers, in `deploy/ansible/`, is gone. First [move the install](../install/move-from-bare-metal.md). Then `istota migrate role-vars` converts the old vault into this role's variables, and `istota snapshot --format ansible` on the new machine gives the plan. The README has the whole sequence.

## Check that it worked

Run the play with `--check` again. It reports no change.

## Related

- [How to keep the settings in a file](apply-and-snapshot-settings.md)
- [How to install a plugin](../extend/install-a-plugin.md)
