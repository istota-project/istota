# Security internals

Where the security behaviour that the published pages describe is written, and which tests hold it. The pages are [About Istota's security](../../explanation/security.md), [The task sandbox](../../reference/sandbox.md), [Release signing](../../reference/release-signing.md) and [Encryption](../../reference/encryption.md). They carry no source paths, so a change to the code below has to be carried to them by hand.

## What a claim rests on

| Claim | Code | Witness |
|---|---|---|
| What a task sees, and the database masks | `src/istota/sandbox/plan.py` | `tests/smoke/test_sandbox_in_stack.py` |
| A guest's turn has nothing of the host's | `src/istota/rooms/scopes.py`, `src/istota/sandbox/plan.py` | `tests/smoke/test_sandbox_shared_room.py` |
| A linked resource is mounted from an open file, never by name | `src/istota/sandbox/bind_launcher.py` | `tests/linux/test_resource_bind_identity.py` |
| The `claude` program's credential is nowhere in the sandbox, for the model calls with no task too | `src/istota/brain/_tool_harness.py` | `tests/smoke/test_cli_credential_unreachable.py`, control `scripts/test-image-negative-control.sh cli-witness` |
| The `claude` program can connect to its proxy and nothing else | `src/istota/sandbox/cli_proxy.py`, `src/istota/sandbox/cli_launcher.py` | `tests/linux/test_cli_namespace.py`, with the same program outside the namespace as its control, and `tests/image/test_cli_harness_init.py`, control `cli-in-the-daemons-network` |
| Daemon-side git sees one user's repositories | `src/istota/sandbox/git_namespace.py` | `tests/linux/test_git_dir_routes.py` |
| An attended turn can still be made to send data out | `src/istota/rooms/scopes.py` | `tests/test_egress_closure.py`, which keeps the accepted risk as a tested statement |
| A site that an admin blocked is refused in every task, and one approved for a user's chats opens for that user alone | `src/istota/rooms/site_rules.py`, `src/istota/rooms/scopes.py`, `src/istota/sandbox/network_proxy.py`, `src/istota/outbound/checkpoint.py` | `tests/smoke/test_blocked_site_in_stack.py`, `tests/smoke/test_chat_network_grant.py` |
| With `url_checks = "hold"`, an address that fails a check is not opened before the user says yes | `src/istota/outbound/url_policy.py`, `src/istota/outbound/holds.py` | `tests/smoke/test_held_address_in_stack.py` |
| A browser or devbox reaches no private address and no listener on the VM | `host/istota-devbox-egress.sh` | `tests/vm/test_browser.py`, `tests/vm/test_devbox.py` |
| `istota-stack up` starts the browser, and nginx behind a proxy, only while the unit that writes those rules is active | `host/istota-stack` (`egress_gated_services`) | `tests/test_istota_stack.py`, `tests/vm/test_browser.py`, `tests/vm/test_proxied.py` |
| The VPN container reaches no private address and no listener on the VM, and the browser only its proxy port | `host/istota-devbox-egress.sh` | `tests/test_host_units.py`, `tests/vm/test_vpn.py` |
| A site of the VPN is read directly only while the host's state file says the VPN is suspended and failing open; a missing or damaged file reads through the VPN | `host/istota-stack` (`vpn watch`), `src/istota/sandbox/vpn_state.py`, `src/istota/sandbox/vpn_route.py` | `tests/test_vpn_route.py`, `tests/test_istota_stack.py`, `tests/vm/test_vpn.py` |
| A read by a named VPN exit leaves by a relay of that exit or fails, with `owned_only` by one that the published list says Mullvad owns, and one asked for by name is never direct | `src/istota/sandbox/vpn_route.py`, `docker/browser/egress_proxy.py` | `tests/test_vpn_route.py`, `tests/test_browser_egress_proxy.py` |
| The browser cannot stop the VPN through the VPN container's own proxy | `docker/docker-compose.vpn.yml` | `tests/test_istota_stack.py`, `tests/vm/test_vpn.py` |
| The public address's tunnel container reaches nginx, name lookups and the internet, and no private address or listener on the VM | `docker/docker-compose.tunnel.yml`, `host/istota-devbox-egress.sh` | `tests/test_host_units.py`, `tests/vm/test_public_address.py`, control `no-tunnel-firewall` |
| The Mac app's sign-in codes are refused at the public name, and a second proxy that rewrites `Host` is refused | `src/istota/webui/app.py`, `src/istota/webui/origin.py` | `tests/test_public_address.py` |
| The tunnel's token is on the tunnel container alone | `docker/docker-compose.tunnel.yml`, `host/istota-stack` | `tests/test_istota_stack.py`, `tests/vm/test_public_address.py` |
| Chrome's own sandbox is on, and its user cannot get the API's token | `docker/browser/` | `tests/image/test_browser_image.py`, control `browser-uid` |
| With `HOST_PRIVATE_BLOCK=1`, containers open no private address but the listed ones and DNS | `host/istota-devbox-egress.sh` | `tests/test_host_units.py`, `tests/vm/test_devbox.py`, control `private-block-off` |
| Containers cannot reach the Mac's loopback, and what the folder lets through | `host/istota-devbox-egress.sh`, `host/lima/istota.yaml` | `tests/vm/test_host_folder.py` |
| The VM reaches nothing on the Mac's loopback, and only two of its ports are on the Mac | `host/lima/istota.yaml`, `host/mac/istota-stack` | `tests/vm/test_mac_network.py` |
| An uploaded backup or KeePass file is decrypted in a bounded child, one at a time | `src/istota/credentials/kdbx_worker.py` | `tests/test_kdbx_worker.py`, `tests/linux/test_kdbx_worker_address_space.py` |
| An image or GIF somebody sent is decoded in a child with no network, no data and no secrets, and nowhere else | `src/istota/sandbox/decode_worker.py` | `tests/test_image_formats.py`, `tests/linux/test_decode_worker_real.py`, `tests/image/test_decode_worker_image.py` |
| A task writes the store of All users only for an admin | `src/istota/groups/system.py` | `tests/test_all_users_task_writes.py` |
| A page of the web app runs only the bundle's scripts, and another site cannot frame it | `web/csp.js`, `src/istota/webui/response_headers.py` | `web/scripts/check-csp.mjs` in every build, `web/scripts/csp.test.ts`, `tests/test_response_headers.py` |
| A relic's code has no origin, and nothing leaves it in the Chrome that was tested | `src/istota/relics/policy.py` | `tests/image/test_relic_sandbox.py`, with an unprotected page in the same run as its control, and `tests/image/test_relic_viewer.py` for the pages the app serves. Other browsers were run by hand with `tests/support/relic_probe` |
| A relic opens for its owner, the devices they let in and the people they share it with, group membership asked on each request | `src/istota/relics/routes.py`, `src/istota/relics/store.py` (`share_for_reader`) | `tests/test_relics_routes.py`, `tests/test_relics_device_access.py`, `tests/test_relics_readers.py` |
| The owner's entries reach a reader only where the owner chose that, and never a visitor with the public link | `src/istota/relics/routes.py`, `src/istota/relics/share_routes.py` | `tests/test_relics_routes.py`, `tests/test_relics_share_routes.py` |
| Nothing is shared but the version a person was shown, unless they chose later ones, and with nobody but those they were shown | `src/istota/relics/store.py` (`share`, `shared_document`), `src/istota/relics/sharing.py` (`proposed`) | `tests/test_relics_shares.py`, `tests/test_relics_share_routes.py`, `tests/test_relics_share_link.py` |
| Release tags, rotation records, retired keys | `host/istota-stack`, `scripts/rotate-release-key.sh` | `tests/test_release_signing.py`, `tests/test_host_units.py` |

The sensitive variables are not a list anyone maintains. They are every `env:` entry marked `sensitive: true` in a skill's manifest, collected when a task starts, so marking a new credential is the only step. `.claude/rules/executor.md` and `.claude/rules/sandbox.md` have the derivations. The list printed in the sandbox reference is a copy: update it when a manifest adds one.

## How the network list was measured

The hosts for npm, cargo and GitHub's job logs were read off a logging CONNECT proxy, not taken from the vendors' pages.

- A full `npm ci` of this repository's frontend made 15 CONNECTs, all to `registry.npmjs.org`.
- `cargo fetch` used the sparse index and the download host. `crates.io` itself is the publish and search API, and a build never contacted it.
- `gh run view --log-failed` fetched from one stable name, `results-receiver.actions.githubusercontent.com`, across independent runs without a cache. So an exact entry covers it, and the proxy needs no wildcards.

Measure a new default the same way before you add it. There is no `allow_npm` switch: the registries come with the developer skill, through the same gate as the forge's own hosts.

## Where each use of cryptography is

[Encryption](../../reference/encryption.md) is the standing checklist. A change that adds a use of cryptography, or changes one, updates its row there and here.

| What | Code | Held by |
|---|---|---|
| Stored credentials, Google OAuth tokens | `src/istota/credentials/store.py`, `db.upsert_google_token` | `tests/test_doctor_crypto_posture.py` for the posture checks |
| Web OAuth tokens | `src/istota/webui/tokens.py` | |
| Credential backup archive | `src/istota/credentials/backup_export.py` | |
| KeePass export and installation backup | `src/istota/credentials/kdbx.py`, `src/istota/credentials/kdbx_export.py`, `src/istota/config_editor/backup.py` | `tests/test_kdbx.py`, `tests/test_kdbx_export.py` |
| Database snapshots and config copies | `src/istota/maintenance/db_backup.py` | |
| `rclone.conf` | `src/istota/lib/rclone_conf.py` | |
| Tokens and links, web passwords | `src/istota/lib/tokens.py`, `src/istota/webui/auth.py` | |
| The launch key of a relic's device, the document key of a shared relic | `src/istota/relics/store.py` (`launch_key`, `frame_key`) | `tests/test_relics_devices.py`, `tests/test_relics_shares.py` |
| Browser to nginx | `docker/nginx/tls.conf` | `tests/image/test_nginx_ingress.py` asks the running nginx for `X25519MLKEM768` alone. Its control, `scripts/test-image-negative-control.sh tls-groups`, is the same test against `X25519` only |
| Daemon outbound TLS | `src/istota/mail/connect.py`, the httpx clients | `tests/image/test_istota_image.py` requires OpenSSL 3.5 or later in the image. Python 3.12 has no way to set the groups, so the library default is what there is |
| Push notification content | `src/istota/push/envelope.py` | `tests/test_push_envelope_v2.py`, against the HPKE working group's X-Wing vectors |
| Credential broker certificates | `src/istota/credentials/broker/ca.py` | `tests/test_credential_broker_ca.py` |
| Browser console VNC | `docker/browser/entrypoint.sh`, `docker/browser/pool.py`, `src/istota/webui/admin_browser_console.py` | `tests/image/test_browser_image.py`: the key type, a new key at each start, the argv, the authentication offered |
| Public certificates | `host/istota-certbot`, `host/provision.sh` | |
| APNs provider token | `src/istota/push/apns.py` | |
| Release tags and the image manifest | `host/istota-stack`, `scripts/sign-images-manifest.sh` | `tests/test_release_signing.py` |
| Open Cloud Mesh requests | `src/istota/sharing/ocm.py` | |
| TOTP | `src/istota/lib/totp.py` | |

The session cookie is signed by Starlette's `SessionMiddleware`, through itsdangerous' `TimestampSigner`. HMAC-SHA1 is not broken, and changing it means replacing that middleware and signing every user out. Look at it again if the middleware is replaced for another reason. Moving git to SHA-256 object names would likewise be a separate change.

Security values come from `secrets` or `os.urandom`. Python's `random` is used only for retry and poll jitter, the order of briefing reminders and the wording of progress messages.

Two handshakes are taken from the library's documentation and not from a capture: rclone 1.75.2 to Nextcloud, and the Baileys sidecar to WhatsApp. A server that accepts only `X25519MLKEM768` would settle each.
