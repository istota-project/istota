# Environment variables

The environment variables that you may set or meet, by who sets them and where. Switches that Istota's own programs pass to each other are left out. Istota's settings are not variables: they are in [`config.toml`](configuration/index.md).

| Set by | In | Section |
| --- | --- | --- |
| You, setup and `provision.sh` | `/srv/app/istota/host.env` | [`host.env`](#hostenv-and-env) |
| You, setup and `istota-stack update` | `/srv/app/istota/.env` | [`.env`](#env) |
| `istota-stack` | Each `docker compose` call | [What `istota-stack` passes to compose](#what-istota-stack-passes-to-compose) |
| The compose file and the images | One container | [Inside the containers](#inside-the-containers) |
| A file per credential, or you | The daemon and the web service | [Secret overrides](#secret-overrides) |
| The daemon | A task, and the skill programs it runs | [A task's environment](#a-tasks-environment) |

## host.env and .env

The machine keeps both files beside the checkout. `istota setup` writes the keys it owns in each and keeps every other line.

`host.env` has the choices about the machine. `istota-stack host-env` reads and sets its keys. `provision.sh`, `istota-stack` and the units on the machine read it. Every line of it is also in the environment of the `daemon` and `nginx` containers. The `web` container has none of it: a value reaches it only where the table says so. The commands of a task have none of it.

| Key | Read by | Meaning |
| --- | --- | --- |
| `STORAGE` | `istota-stack`, `provision.sh` | Where the workspace is: `local` (`/data/workspace`, no mount), `nextcloud` (the rclone mount of the bot's Nextcloud files) or `host-folder` (a folder the Mac shares into the local VM). `nextcloud` means the mount, not Nextcloud itself: Talk and the `nextcloud` skill work with `local` too |
| `INGRESS` | `istota-stack`, `provision.sh`, nginx, the daemon | How the stack is reached: `local`, `proxied` or `direct` |
| `DOMAIN` | certbot, nginx, the daemon | The public hostname. In `direct` and `proxied` ingress the daemon refuses to start when `[site] hostname` differs |
| `TLS_CERT_SOURCE` | `istota-stack`, `provision.sh`, nginx, certbot | Where the certificate comes from: `acme`, `files`, `self-signed` or empty ([Ingress and TLS](stack.md#ingress-and-tls)) |
| `UPSTREAM_PROXY` | nginx, the firewall unit | The addresses, with commas, that `proxied` ingress accepts connections from. An address or a range, and never every address |
| `LISTEN_ADDR`, `LISTEN_PORT` | `provision.sh`, the firewall unit | The private address and the port, `8080` by default, that `proxied` ingress listens on |
| `ACME_EMAIL`, `ACME_SERVER` | certbot | Optional. The address to register with the certificate authority, and another authority to use |
| `RCLONE_REMOTE` | `provision.sh`, the mount unit | The remote in `/srv/app/istota/rclone.conf` the mount uses (`nextcloud` when setup wrote the file) |
| `RELEASE_SIGNING_KEY` | `istota-stack`, `provision.sh` | The release key, one line of an SSH public key, written to `allowed_signers`. The installer writes the project's key unless it was given another. An update that follows a release key rotation writes the new key here, and `provision.sh` never writes a key `release-key-history` retired into `allowed_signers` |
| `CLAUDE_CODE_VERSION` | `istota-stack` | The Claude Code version a build installs, in place of the release's own. The build takes its checksum from the npm registry and refuses a download that does not match. A version before 2.1.113 needs `INSTALL_NODE=1` |
| `INSTALL_NODE` | `istota-stack` | `1` puts Node.js and npm in the daemon's image, `0` leaves them out. Absent or empty, they go in where the developer skill is on and `[devbox]` is off, since [builds then run in that image](../how-to/operate/run-devboxes.md#build-javascript-projects-without-a-devbox). A change needs a build of the image |
| `APT_MIRROR` | `istota-stack`, `provision.sh` | A Debian mirror (`http://` or `https://`, a path ending in `debian`, no trailing slash) used instead of deb.debian.org for Debian's main archive, by the host's apt (set by `provision.sh`) and by the image builds. The security archive is unchanged. Removing it puts deb.debian.org back on the next `provision.sh` |
| `APT_SNAPSHOT` | `provision.sh` | A snapshot.debian.org id (`YYYYMMDDTHHMMSSZ`) the host's apt reads Debian's archives at, through apt's `APT::Snapshot`. Set by release builds so the source of every package they ship stays available; unset on a server. Removing it puts the live archives back on the next `provision.sh` |
| `ISTOTA_LOCAL_LAYERS` | `istota-stack` | The layers `istota-stack local-layers` builds on a release's loaded images, separated by spaces or commas: `claude-code`, `chrome`. Absent means both, empty means neither. Leaving `claude-code` out removes its layer, and the stack goes back to the release's own image. The `claude-code` layer has Node.js too, where `INSTALL_NODE` says so. A server builds both into its images and never reads it |
| `ISTOTA_DESKTOP_APP` | `istota-stack` | `1` on a VM the Mac's `istota-stack create --appliance` made, whose images are a release's loaded from its archive. A setup that needs Claude Code or the browser then builds the local layers rather than every image, and `check-image` names `local-layers`. Under `local` ingress setup also writes `[web] auth = ["local_code", "email"]`, the app's login codes. Empty on a server |
| `SSL_CERT_FILE` | The daemon; the web service, through `istota-stack` | A certificate file for a server such as your mail server whose certificate comes from a private certificate authority. The path is the one inside the container: `/srv/app/istota/config` is `/data/config` there. The file replaces the certificates the container trusts by default, so it has to hold the system's (`/etc/ssl/certs/ca-certificates.crt`) and yours, and uid 10001 has to be able to read it. Sending text messages trusts the public certificates in any case. Run `istota-stack up` after a change. Absent or empty means the default |
| `SSL_CERT_DIR` | The same | The same as a directory of certificates prepared with `openssl rehash`. `SSL_CERT_FILE` alone is enough. Set only this one, and the directory has to hold the system's certificates too |
| `ZRAM_ENABLED` | `provision.sh` | `0` leaves swap alone. Anything else, and no value, sets up compressed swap in memory |
| `SECURITY_UPDATES_ENABLED` | `provision.sh` | `0` leaves automatic updates alone, and turns them off again where `provision.sh` had turned them on. Anything else, and no value, installs Debian's security updates and Docker's updates through `unattended-upgrades`, unless apt on the machine is set not to run it ([updates of the operating system](../how-to/install/install-on-a-server.md#updates-of-the-operating-system)) |
| `ISTOTA_BROWSER_SUBNET` | `istota-stack`, the firewall unit | A `x.y.z.0/24` for the browser's network when the default `172.29.0.0/24` is taken on this host. The browser is its `.2`, and the firewall unit reads the same key |
| `ISTOTA_DEVBOX_SUBNET` | the firewall unit | The devbox network's subnet for the firewall unit's drops (`172.30.0.0/24` by default). It has to match `[devbox] network_subnet` |
| `LOCAL_FORWARD_PORT` | `istota-stack` | The Mac port Lima forwards to this VM, written by the Mac's `istota-stack` and empty on a server. Setup publishes nginx and its setup page on it |
| `SITE_DIR` | `istota-stack` | A directory of static files nginx serves read-only at `/` in place of the redirect to the web UI ([a static site at the root](../how-to/operate/set-up-ingress-and-tls.md#serve-your-own-site-at-the-root)). `istota-stack` passes it to compose as `ISTOTA_SITE_DIR` only when it overlaps no directory the stack writes |
| `HOST_LOOPBACK_BLOCK`, `HOST_GATEWAY_ADDR`, `HOST_LOOPBACK_ALLOW` | the firewall unit; `istota-stack` reads the address | The local VM's block on container traffic to the Mac's loopback (`HOST_GATEWAY_ADDR`), except DNS and the TCP ports in `HOST_LOOPBACK_ALLOW`, which `allow-host-port` and `deny-host-port` on the Mac edit, together with [Lima's own setting](cli/istota-stack-on-the-mac.md#ports-between-the-mac-and-the-vm); a devbox and the browser get neither exception, and no `[private_hosts]` browser grant opens `HOST_GATEWAY_ADDR` |
| `HOST_PRIVATE_BLOCK` | the firewall unit | `1` drops what the containers open to private addresses outside the stack: RFC 1918, CGNAT and link-local, and Azure's host agent. DNS (port 53), the containers' traffic to each other and the addresses in `HOST_PRIVATE_ALLOW` pass. `0` by default, and setup never sets it. It covers the stack's own containers, not an image build, and not a service on the machine itself. Any other value blocks and fails the unit |
| `HOST_PRIVATE_ALLOW` | the firewall unit | The addresses that block leaves open, separated by spaces or commas, each `ADDRESS[/PREFIX][:PORT]`: `192.168.1.20`, `10.0.0.0/24`, `192.168.1.30:11434`. IPv4 only, and no names. A port means TCP. An entry that is not valid opens none of them and fails the unit. An entry opens nothing to the browser or a devbox. A `browser` grant in `[private_hosts]` and the ports in `HOST_LOOPBACK_ALLOW` need no entry; a host granted to any other consumer there does. Only `HOST_LOOPBACK_ALLOW` opens `HOST_GATEWAY_ADDR` while `HOST_LOOPBACK_BLOCK` is on. After a change, run `systemctl restart istota-devbox-egress` ([how to](../how-to/operate/manage-the-stack.md#close-the-local-network-to-the-containers)) |

[Speech transcription](transcription.md) takes one more from here. The model itself is the [`[transcription] model`](configuration/memory-and-skills.md#transcription) setting:

| Key | Default | Meaning |
| --- | --- | --- |
| `RAM_HEADROOM_MB` | 300 MB | The memory that must stay free beside the speech model. With less, the recording is not transcribed. It covers voice messages and attachments, and the `whisper` skill in a task only if `[security] passthrough_env_vars` names it |

These set the [browser watchdog](stack.md#the-health-verdict-and-the-watchdog). All are optional:

| Key | Default | Meaning |
| --- | --- | --- |
| `ISTOTA_BROWSER_WATCHDOG_NTFY_URL` | none | An ntfy topic's address, which gets each alert |
| `ISTOTA_BROWSER_WATCHDOG_ALERT_EMAIL` | none | An address that gets each alert, if the machine has a `mail` program |
| `ISTOTA_BROWSER_WATCHDOG_DEBOUNCE` | `2` | Unhealthy reads in a row before a restart |
| `ISTOTA_BROWSER_WATCHDOG_CRASHLOOP_MAX` | `5` | Restarts within the window after which it stops |
| `ISTOTA_BROWSER_WATCHDOG_CRASHLOOP_WINDOW` | `1800` | That window, in seconds |
| `ISTOTA_BROWSER_DAILY_RESTART_HOUR` | `5` | The hour after which the daily restart comes |
| `ISTOTA_BROWSER_CONTAINER` | `istota-browser` | The container it watches |
| `ISTOTA_BROWSER_WATCHDOG_STATE_DIR` | `/var/lib/istota/browser-watchdog` | Where it keeps its counts |
| `ISTOTA_BROWSER_WATCHDOG_LOG` | `/var/log/istota/browser-health.log` | Its log |

### .env

`/srv/app/istota/.env` is compose's own file: values for the compose file, and nothing about Istota itself. No container gets the file as a whole.

| Key | Written by | Meaning |
| --- | --- | --- |
| `COMPOSE_PROJECT_NAME` | setup | The name of the stack's project, `istota` |
| `COMPOSE_PROFILES` | setup | The [optional services](stack.md#optional-services) that run |
| `DOMAIN` | setup | The public hostname |
| `ISTOTA_SECRETS_DIR` | setup | The directory of credential files. `istota-stack` passes its own value, which wins |
| `NGINX_PUBLISH`, `NGINX_PUBLISH_TLS` | setup | The two addresses that nginx is published on |
| `ISTOTA_WEB_INSECURE_COOKIES` | setup | `1` for `local` ingress, and `0` for the others. With `1`, the session cookie has no `Secure` flag. That is right only for plain HTTP on loopback, where Safari and the Mac app drop a `Secure` cookie |
| `ISTOTA_TAG`, `ISTOTA_PREVIOUS_TAG` | `update`, `rollback` | The deployed release and the one before |
| `ISTOTA_TAG_UNSIGNED`, `ISTOTA_PREVIOUS_TAG_UNSIGNED` | `update`, `rollback` | Whether each was deployed without a signature |
| `ISTOTA_TAG_OBJECT`, `ISTOTA_PREVIOUS_TAG_OBJECT` | `update`, `rollback` | The tag object that each signed tag was verified as, and empty for an unsigned one. `rollback` returns to a tag that still names its recorded object, without checking the signature again |
| `ISTOTA_IMAGE` | `local-layers`, `update`, `rollback` | When set, the image that `daemon` and `web` run in place of `istota:<ISTOTA_TAG>`: the tag's Claude Code layer, `istota:<ISTOTA_TAG>-cc` |
| `NGINX_CLIENT_MAX_BODY_SIZE` | you | The [largest request](stack.md#upload-limits) that nginx takes, `101M` by default |
| `WEB_MEMORY_LIMIT`, `WEB_TMP_SIZE` | you | The [web container's memory limit and the size of its `/tmp`](stack.md#upload-limits), `2G` and `512M` by default. A `NGINX_CLIENT_MAX_BODY_SIZE` that you set is the default of the second |
| `WEB_PORT` | you | The port of the web service inside the stack, `8766` by default |
| `VNC_PASSWORD` | you | The password of the browser's own console. It wins over the generated one. The browser and web services read it, and no task does |
| `ISTOTA_BROWSER_VNC_URL` | you | The address of the noVNC page, for the viewer links the browser makes |
| `BROWSER_API_BIND`, `BROWSER_API_PORT` | you | Where the browser's API is published, `127.0.0.1` and `9223` by default |
| `BROWSER_VNC_BIND`, `BROWSER_VNC_PORT` | you | Where its console is published, `127.0.0.1` and `6080` by default |
| `BROWSER_PLATFORM` | you | The architecture of the browser image. Empty means the machine's own |
| `ISTOTA_TALK_SIGNALING_SECRET`, `ISTOTA_TALK_SIGNALING_BACKEND_URLS` | you | The [Talk signaling server](../how-to/connect/run-the-talk-signaling-server.md): the secret it shares with Nextcloud, and the Nextcloud addresses it accepts |
| `ISTOTA_TALK_SIGNALING_HASH_KEY`, `ISTOTA_TALK_SIGNALING_BLOCK_KEY`, `ISTOTA_TALK_SIGNALING_INTERNAL_SECRET` | you | The signaling server's other keys. Without them it makes its own at each start |
| `ISTOTA_TALK_SIGNALING_BIND`, `ISTOTA_TALK_SIGNALING_PORT` | you | Where it is published, `127.0.0.1` and `8081` by default |
| `ISTOTA_TALK_SIGNALING_IMAGE_TAG` | you | The version of its image, in place of the one the stack pins |
| `ISTOTA_BAILEYS_LOG_LEVEL` | you | How much the paired WhatsApp sidecar logs, `info` by default |

[The browser container](stack.md#the-browser-container) has the limits of the browser, which go in this file too.

## What istota-stack passes to compose

`istota-stack` sets these for every `docker compose` call, and they win over `.env`. Run compose through `istota-stack compose`, so that it gets them.

| Variable | Value on the machine |
| --- | --- |
| `ISTOTA_CONFIG_DIR` | `/srv/app/istota/config`, bound at `/data/config` |
| `ISTOTA_DATA_DIR` | `/srv/app/istota/data`, bound at `/data`. Unset (Docker Desktop, the test tiers), `/data` is the named volume `data` |
| `ISTOTA_SECRETS_DIR` | `/srv/app/istota/secrets`, one file per credential |
| `ISTOTA_MOUNT_DIR` | The workspace mount's directory, bound at `/mnt/shared`: `/srv/mount/host-folder` when `host.env` says `STORAGE=host-folder`, else `/srv/mount/nextcloud/content` |
| `ISTOTA_HOST_ENV` | `/srv/app/istota/host.env`, which `daemon` and `nginx` read |
| `ISTOTA_WORKSPACE_FSTYPE` | The filesystem the workspace must be on, from `STORAGE`: `fuse.rclone` for `nextcloud`, `virtiofs` for `host-folder`, empty for `local`. The entrypoint refuses to start when `workspace_mount_path` is set and `/mnt/shared` is not that type |
| `ISTOTA_WORKSPACE_MARKER_REQUIRED` | `1` for `host-folder`: the entrypoint, doctor and the database backup require `.istota-workspace` at the folder's root, since a folder that went away still looks like a mount |
| `ISTOTA_SSL_CERT_FILE`, `ISTOTA_SSL_CERT_DIR` | `host.env`'s `SSL_CERT_FILE` and `SSL_CERT_DIR`, for the `web` container |
| `ISTOTA_LOG_DRIVER` | `journald`, so container output reaches the VM's journal. The compose default is `json-file` |
| `ISTOTA_BUILD_REVISION`, `ISTOTA_BUILD_TAG` | The commit and tag being built, set when a build names a tag. The image keeps both, so the running version reads `<version>+<short commit>` for anything but a release tag |
| `ISTOTA_REQUESTS_DIR` | `/srv/app/istota/requests`, the [web config editor's](config-editor.md) trigger directory, bound into `web` alone. Set only where `provision.sh` made it |
| `ISTOTA_PLUGINS_DIR` | `/srv/app/istota/plugins`, bound read-only at `/app/plugins` in `daemon` and `web` for [skill plugins](plugin-packages.md#on-the-server). Set only where `provision.sh` made `plugins/installed` |
| `ISTOTA_VPN_STATE_DIR` | `/srv/app/istota/vpn`, bound read-only at `/run/istota-vpn` in `daemon`, `web` and `browser`, where the host says that the [VPN](configuration/core.md#vpn) is suspended and lists the relays that [named exits](configuration/core.md#named-exits) are chosen from. Set only where `provision.sh` made it |
| `ISTOTA_RCLONE_RC_DIR`, `ISTOTA_RCLONE_RC_ENV` | `/srv/app/istota/rclone-rc` and `/srv/app/istota/rclone-rc.env`, the rclone mount's control socket directory and its password file, bound into `daemon` alone. Set with `STORAGE=nextcloud` where `provision.sh` made them |
| `ISTOTA_EGRESS_HOLD` | `1` while `istota-stack hold` keeps the containers off the network, for doctor, which cannot see the host's firewall |
| `ISTOTA_EGRESS_RULES` | `1` when `istota-devbox-egress.service` is active, `private` when only a value of `HOST_PRIVATE_BLOCK` or `HOST_PRIVATE_ALLOW` made it fail, else `0`, for the same reason. Empty on a machine without systemd |
| `ISTOTA_BROWSER_SUBNET`, `ISTOTA_BROWSER_GATEWAY`, `ISTOTA_BROWSER_ADDR`, `ISTOTA_BROWSER_IP_RANGE` | The browser network, from `host.env`'s `ISTOTA_BROWSER_SUBNET` (`172.29.0.0/24` by default): its `.1` gateway, the browser at `.2` and the rest from `.128/25` |
| `CERTS_DIR`, `ACME_WEBROOT` | nginx's certificates (`letsencrypt/` with `TLS_CERT_SOURCE=acme`, else `certs/`) and the ACME webroot |
| `ISTOTA_SITE_DIR` | `host.env`'s `SITE_DIR`, when nginx may serve it |
| `ISTOTA_PUBLIC_HOSTNAME` | [`[site] public_hostname`](configuration/core.md#site), for nginx, which then listens for that name on a port that is not published. Empty unless ingress is `local` and the name is valid |
| `BROWSER_PRIVATE_HOSTS` | The private hosts that `[private_hosts]` opens to the browser. Empty means none |
| `BROWSER_OWN_HOSTS` | The install's own names from [`[site]`](configuration/core.md#site), without port, which the browser refuses. A loopback name is left out, since the browser refuses every loopback address. Empty means none |
| `VPN_HOSTS` | The sites of [`[vpn]`](configuration/core.md#vpn), for the browser: its `hosts` and the sites in `host_exits`, or `*` for `all_sites`, then each of its `direct_hosts` after a `!`. Set while the VPN is enabled, even if it could not start. Empty means none, also when `uses` leaves out the browser |
| `VPN_EXITS` | The `exits` and `host_exits` of [`[vpn]`](configuration/core.md#vpn), for the browser, as JSON: `{"exits": {name: [relay]}, "hosts": {site: name}, "owned_only": false}`. An exit that is a place is `{"country": name, "city": name}`, with an empty city for the whole country. Set and empty as `VPN_HOSTS` is, and empty without either table |
| `ISTOTA_VPN_KEY_SET`, `ISTOTA_VPN_PRESHARED_KEY_SET` | `1` when that VPN key's [credential file](stack.md#credential-files) holds a key, else `0` |
| `ISTOTA_VPN_ADDR` | The VPN container's address on the browser network, its `.3` |
| `ISTOTA_VPN_PROVIDER`, `ISTOTA_VPN_ADDRESS`, `ISTOTA_VPN_RELAYS`, `ISTOTA_VPN_COUNTRIES`, `ISTOTA_VPN_CITIES`, `ISTOTA_VPN_OWNED_ONLY`, `ISTOTA_VPN_ENDPOINT_IP`, `ISTOTA_VPN_ENDPOINT_PORT`, `ISTOTA_VPN_PUBLIC_KEY` | The settings of `[vpn]`, for the VPN container. One that does not apply is empty, and all are when the settings have an error |
| `ISTOTA_VPN_SERVERS_DIR` | `/srv/app/istota/vpn-servers`, bound read-only at `/servers` in the VPN container: the provider's [server list](stack.md#the-vpn-container) |
| `ISTOTA_VPN_PRESHARED_KEY_FILE` | The preshared key's path in the VPN container, empty when there is no such key |
| `INSTALL_CLAUDE_CODE` | For a build: `1` when a brain in `config.toml` needs the `claude` program, else `0`, and the image is built without it. A value you set wins. Unset, as in a plain `docker compose build`, the image has it |
| `INSTALL_NODE` | For a build: `1` or `0`, by the rule of `host.env`'s key. A value you set wins. Unset, as in a plain `docker compose build`, the image has no Node.js |
| `CLAUDE_CODE_VERSION`, `APT_MIRROR` | `host.env`'s values, for a build. Unset there, they are unset here, and the build uses its own |

Two more are for one command at a time:

| Variable | Effect |
| --- | --- |
| `ISTOTA_CONFIG_READ_ONLY` | Whether `/data/config` is read-only in the container, `true` by default. `istota-stack` sets `false` for the one-shot containers of `setup`, `apply`, the imports, `restore` and `localize-workspace`, and for nothing that keeps running |
| `ISTOTA_SETUP_PUBLISH` | Where `istota-stack setup --web` publishes its page: `0.0.0.0:443` by default (`[::]:443` on a machine with only IPv6), `127.0.0.1:<LOCAL_FORWARD_PORT>` with `--local`, the port `host.env` says Lima forwards (8080 when that is empty). Set it to a free address and port when that one is taken |

## Inside the containers

What the compose file and the images set. Do not set these yourself.

| Variable | Container | Value |
| --- | --- | --- |
| `ISTOTA_CONFIG_PATH`, `ISTOTA_ADMINS_FILE` | `daemon`, `web` | `/data/config/config.toml` and `/data/config/admins` |
| `ISTOTA_WORKSPACE_FSTYPE`, `ISTOTA_WORKSPACE_MARKER_REQUIRED` | `daemon`, `web` | From `istota-stack`, above |
| `ISTOTA_EGRESS_HOLD`, `ISTOTA_EGRESS_RULES` | `daemon` | From `istota-stack`, above |
| `ISTOTA_VPN_KEY_SET`, `ISTOTA_VPN_PRESHARED_KEY_SET` | `daemon`, `web` | From `istota-stack`, above. Neither container has the keys |
| `VPN_HOSTS`, `VPN_EXITS` | `browser` | From `istota-stack`, above |
| `ISTOTA_TASK_CGROUP_ROOT` | `daemon` | `/sys/fs/cgroup`, where each task gets a group of its own |
| `ISTOTA_RCLONE_RC` | `daemon` | `1` when the mount's control socket is there ([Storage](stack.md#storage)) |
| `ISTOTA_CONFIG_APPLIER` | `web` | `host` where the machine applies config changes, which turns the [config editor](config-editor.md) on |
| `ISTOTA_WEB_STATIC_DIR`, `ISTOTA_WEB_RENDER_DIR` | image | The built web app, and the pages that are turned into images |
| `ISTOTA_DEFAULT_LOG_FILE` | image | `/data/logs/istota.log`, used when `[logging]` has no `file` key. `file = ""` turns the file off |
| `ISTOTA_CLAUDE_CODE_INSTALLED`, `ISTOTA_CLAUDE_CODE_VERSION` | image | What the build put in, which `istota doctor` compares with the config |
| `ISTOTA_NODE_INSTALLED` | image | `1` when the build put Node.js in, which `istota-stack` compares with `host.env` and the config |
| `ISTOTA_SITE` | `nginx` | `1` when a site is served at the root |
| `ISTOTA_BAILEYS_SOCKET`, `ISTOTA_BAILEYS_SESSION_DIR`, `ISTOTA_BAILEYS_MEDIA_DIR` | `whatsapp-baileys` | Paths under `/data/db/whatsapp` |

Four hold keys. No task gets any of them:

| Variable | Read by | Value |
| --- | --- | --- |
| `ISTOTA_SECRET_KEY` | `daemon`, `web` | The master key of the stored credentials. It wins over the file that `ISTOTA_SECRET_KEY_FILE` names, `/data/.secret_key` by default |
| `ISTOTA_WEB_TOKEN_KEY` | `web` | The key of the stored Nextcloud tokens, from `/data/.web_token_key` when it is not set |
| `ISTOTA_BROWSER_API_TOKEN` | `daemon`, `browser` | The browser API's token. The daemon also hands it to the programs of the `browse` and `markets` skills |
| `CLAUDE_CODE_OAUTH_TOKEN` | `daemon`, `web` | The Claude subscription's token, with `[brain.claude_code] auth = "subscription"` |

## Secret overrides

These win over `config.toml`. On the stack each comes from the [credential file](stack.md#credential-files) with its name in lower case. Elsewhere it is an ordinary variable, or a line in the file that `istota serve --env-file` reads.

The daemon and the web service hold them. A task's own commands get none of them. What a skill's program gets, and under which name, is listed under [Credentials of a task](#credentials-of-a-task). [Credentials](credentials.md) says what each account is for.

| Variable | Replaces |
| --- | --- |
| `ISTOTA_NEXTCLOUD_APP_PASSWORD` | `nextcloud.app_password` |
| `ISTOTA_CALDAV_PASSWORD` | `caldav.password` |
| `ISTOTA_EMAIL_IMAP_PASSWORD` | `email.imap_password` |
| `ISTOTA_EMAIL_SMTP_PASSWORD` | `email.smtp_password` |
| `ISTOTA_DEVELOPER_GITLAB_TOKEN` | `developer.gitlab_token`, which is [retired](configuration/integrations.md#retired-account-settings) |
| `ISTOTA_DEVELOPER_GITHUB_TOKEN` | `developer.github_token`, which is retired too |
| `ISTOTA_GOOGLE_WORKSPACE_CLIENT_SECRET` | `google_workspace.client_secret` |
| `ISTOTA_SERVARR_SONARR_API_KEY` | `servarr.apps.sonarr.api_key` |
| `ISTOTA_SERVARR_RADARR_API_KEY` | `servarr.apps.radarr.api_key` |
| `ISTOTA_SERVARR_LIDARR_API_KEY` | `servarr.apps.lidarr.api_key` |
| `ISTOTA_SERVARR_PROWLARR_API_KEY` | `servarr.apps.prowlarr.api_key` |
| `ISTOTA_WEB_OAUTH2_CLIENT_SECRET` | `web.oauth2_client_secret` |
| `ISTOTA_WEB_SESSION_SECRET_KEY` | `web.session_secret_key` |
| `ISTOTA_WEB_TOKEN_STORAGE` | `web.token_storage`. An unknown value is warned about and ignored |
| `ISTOTA_PROVIDER_<ID>_API_KEY` | `providers.<id>.api_key`, for every provider, built in or your own |
| `ISTOTA_PROVIDER_<ID>_EXTRA_HEADERS` | `providers.<id>.extra_headers`, as a JSON object of header name to string value. Replaces the table whole; a value that is not such an object is ignored with a warning |
| `ANTHROPIC_API_KEY` | An old name of `ISTOTA_PROVIDER_ANTHROPIC_API_KEY`, [still read for one release](models.md#names-from-before-providers) |
| `ISTOTA_BRAIN_NATIVE_API_KEY` | Legacy, read for one release as native's provider's key; the provider's own variable wins |
| `ISTOTA_BRAIN_NATIVE_EXTRA_HEADERS` | Legacy, read for one release as native's provider's headers, the same JSON object |
| `ISTOTA_SMS_TWILIO_ACCOUNT_SID` | `sms.twilio.account_sid` |
| `ISTOTA_SMS_TWILIO_AUTH_TOKEN` | `sms.twilio.auth_token` |
| `ISTOTA_SMS_TWILIO_API_KEY_SID` | `sms.twilio.api_key_sid` |
| `ISTOTA_SMS_TWILIO_API_KEY_SECRET` | `sms.twilio.api_key_secret` |
| `ISTOTA_SMS_TWILIO_MESSAGING_SERVICE_SID` | `sms.twilio.messaging_service_sid` |
| `ISTOTA_SMS_TELNYX_API_KEY` | `sms.telnyx.api_key` |
| `ISTOTA_SMS_TELNYX_PUBLIC_KEY` | `sms.telnyx.public_key` |
| `ISTOTA_SMS_TELNYX_MESSAGING_PROFILE_ID` | `sms.telnyx.messaging_profile_id` |
| `ISTOTA_WHATSAPP_ACCESS_TOKEN` | `whatsapp.cloud.access_token` |
| `ISTOTA_WHATSAPP_APP_SECRET` | `whatsapp.cloud.app_secret` |
| `ISTOTA_WHATSAPP_VERIFY_TOKEN` | `whatsapp.cloud.verify_token` |

These override settings that are not credentials:

| Variable | Replaces |
| --- | --- |
| `ISTOTA_WEB_AUTH` | `web.auth`, as a comma-separated list |
| `ISTOTA_APNS_KEY_PATH` | `push.apns_key_path` |
| `ISTOTA_PUSH_SIGNING_KEY_PATH` | `push.signing_key_path` |
| `ISTOTA_PUSH_RELAY_URL` | `push.relay_url` |

## A task's environment

The daemon builds the environment of each task. It starts from nothing: a variable of the daemon reaches a task only if `[security] passthrough_env_vars` names it, and never if it controls how a shell starts or holds a model credential.

The parts of a task see different things. The model's own commands run in the sandbox. A skill's program runs outside it, started by the skill proxy, and gets the same variables and more. A credential goes only to the program of the skill that declared it. This separation is the skill proxy's work: [with it off](configuration/security.md#turning-the-skill-proxy-off) the credentials are in the model's environment.

### What the model's commands have

| Variable | Value |
| --- | --- |
| `PATH`, `HOME`, `USER`, `LOGNAME`, `PYTHONUNBUFFERED` | The basics of a process |
| `SHELLOPTS` | `pipefail`, so that a pipeline in any Bash fails when one of its parts does |
| `ISTOTA_TASK_ID`, `ISTOTA_USER_ID` | The task and its user |
| `ISTOTA_USER_TZ` | The user's timezone, such as `Europe/Warsaw`, read when the task starts. Unset for a user who never chose one, or whose zone this machine does not know; prompts, jobs and briefings then use UTC. `istota user ensure --name <id> --tz ""` clears it. A research task of a briefing gets that briefing's zone. `TZ` is left alone, so the server's local time stays the server's |
| `ISTOTA_CONVERSATION_TOKEN` | The room of the task, on any channel. Empty when it has none |
| `ISTOTA_BOT_DIR_NAME` | The name of the bot's directory in the user's workspace |
| `ISTOTA_WORKSPACE_PATH`, `NEXTCLOUD_MOUNT_PATH` | The root of the workspace. The second is the old name. The sandbox shows only the user's part of it |
| `ISTOTA_DEFERRED_DIR` | The task's temporary directory, which also takes the files of writes that wait for the task to end |
| `ISTOTA_ATTACHMENTS_DIR` | The task's own read-only copies of the files it was sent |
| `ISTOTA_CONFIG_PATH`, `ISTOTA_ADMINS_FILE` | The paths of the two files. The sandbox does not show either |
| `ISTOTA_CLI_AUTH` | How the `claude` program signs in, `subscription` or `api_key`. Never the credential |
| `ISTOTA_EXPERIMENTAL_FEATURES` | The [experimental features](experimental-features.md) that are on, with commas |
| `ISTOTA_SANDBOXED` | `1` when the task is in the sandbox, and otherwise unset. `istota-skill` then refuses to run a skill's program by itself |
| `ISTOTA_SKILL_PROXY_SOCK` | The skill proxy's socket |
| `ISTOTA_SKILL_CLIENT_WAIT` | `[security] skill_client_wait_seconds`. A task that changes it changes only how long it waits |
| `ISTOTA_DEVBOX_CONTAINER`, `ISTOTA_DEVBOX_MAX_OUTPUT_BYTES` | The user's [devbox](stack.md#devboxes), and the most output one command may return |
| `BROWSER_API_URL`, `BROWSER_VNC_URL` | The browser container, when `[browser]` is on. The API's token is not here |
| `UV_CACHE_DIR`, `npm_config_cache`, `XDG_CACHE_HOME` | The user's package cache on disk, in the sandbox only. Without them a download would fill the sandbox's temporary space, which is memory. `[security] sandbox_cache_max_gb` bounds it |
| `HF_HOME` | The shared read-only model cache, in the sandbox only |
| `PRECOMMIT_SCANS_REQUIRED` | `1` for a scheduled command or a heartbeat shell check |

The network of the sandbox is a proxy with a list of allowed hosts. With `[security.network]` on, these point at it:

| Variable | Value |
| --- | --- |
| `HTTPS_PROXY`, `HTTP_PROXY`, `http_proxy` | A bridge on the sandbox's own loopback |
| `NO_PROXY`, `no_proxy` | Empty, so that nothing goes around it |
| `SSL_CERT_FILE`, `REQUESTS_CA_BUNDLE`, `CURL_CA_BUNDLE`, `GIT_SSL_CAINFO` | The system's certificates and the credential broker's, when the broker acts for this task |
| `NODE_EXTRA_CA_CERTS` | The broker's certificate, in the same case |

Skills add these, which are addresses, names and settings and not credentials. Each is there when its service is set up and the task may use the skill, picked or not:

| Variable | Skill | Value |
| --- | --- | --- |
| `NC_URL`, `NC_USER` | `files`, `nextcloud` | `[nextcloud]` `url` and `username` |
| `NC_DAV_PREFIX`, `NC_SHARE_DEFAULT_EXPIRE_DAYS` | `nextcloud` | `[nextcloud]` `dav_prefix` and `share_default_expire_days` |
| `NC_STORAGE_IS_NEXTCLOUD` | `nextcloud` | Whether the workspace is the bot's Nextcloud files |
| `CALDAV_URL`, `CALDAV_USERNAME` | `calendar`, `location` | `[caldav]`, else the bot's Nextcloud |
| `CARDDAV_URL`, `CARDDAV_USERNAME` | `contacts` | The bot's Nextcloud |
| `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_SECURITY`, `SMTP_FROM` | `email` | `[email]`. `SMTP_FROM` is the bot's address |
| `IMAP_HOST`, `IMAP_PORT`, `IMAP_USER`, `IMAP_SECURITY`, `IMAP_TIMEOUT` | `email` | `[email]` |
| `KARAKEEP_BASE_URL` | `bookmarks` | The user's own setting |
| `NTFY_SERVER_URL`, `NTFY_TOPIC`, `NTFY_USERNAME` | `ntfy` | The user's own settings |
| `BRIEFINGS_USER` | `briefings` | The task's user |
| `FEEDS_USER` | `feeds` | The task's user |
| `MONEY_USER` | `money` | The task's user |
| `DEVELOPER_REPOS_DIR` | `developer`, `code_review` | The user's own directory of repositories. Only with the permission `develop` |
| `GITLAB_URL`, `GITLAB_DEFAULT_NAMESPACE`, `GITLAB_REVIEWER` | `developer` | The user's own Git account. Without one, only `GITLAB_URL`, from `[developer]` |
| `GITHUB_URL`, `GITHUB_DEFAULT_OWNER`, `GITHUB_REVIEWER` | `developer` | The same, with `GITHUB_URL` |
| `GITEA_URL`, `GITEA_DEFAULT_OWNER`, `GITEA_REVIEWER` | `developer` | The same for a Gitea or Forgejo server. `GITEA_URL` is absent when neither the user nor `[developer]` names a server |
| `DEVELOPER_AUTHOR_CREDIT` | `developer` | `[developer] author_credit` |

None of this goes into a devbox: a command there has the container's own environment, plus `GIT_CONFIG_*` for the user's commit name and email.

The developer skill also sets `GIT_CONFIG_*`, which give git its credential helpers and, when the user has set a name and email for commits, `user.name` and `user.email`. The `gh`, `glab` and `tea` wrappers set `GH_HOST`, `GITLAB_HOST` and `GITEA_INSTANCE_URL` for the program they start.

### What only skill programs have

The model cannot read these or change them. Every skill's program gets them:

| Variable | Value |
| --- | --- |
| `ISTOTA_DB_PATH` | The framework database |
| `ISTOTA_TASK_ATTEMPT` | Which attempt of the task this is, from 1. `istota-skill tasks transcript` leaves out the transcript of this attempt |
| `ISTOTA_TASK_GROUPS` | The ids of the [groups](groups.md) that the task may use, with commas. Absent means none |
| `ISTOTA_READ_ONLY_GROUPS` | Those of them that the task may read and not change, with commas |
| `ISTOTA_TURN_AUTHOR` | Who wrote the turn: `own`, `guest` or `correspondent` |
| `ISTOTA_WITHHELD_SCOPES` | What the task may not reach, with commas. Absent when nothing is withheld ([Shared rooms](shared-rooms.md)) |
| `ISTOTA_WORKSPACE_FSTYPE`, `ISTOTA_WORKSPACE_MARKER_REQUIRED` | The daemon's values, so that a reindex of the memory index can tell a missing mount from deleted files. Absent when the daemon has none |
| `ISTOTA_BROWSER_PROFILE` | The browser profile that `browse` acts in: the user's, or one that holds no user's data |
| `ISTOTA_EGRESS_LIMITED` | `1` when the task may reach approved hosts only |
| `ISTOTA_EGRESS_LOG` | Where a program notes a request that was refused, so that the job's page can offer it for approval |
| `ISTOTA_OUTBOUND_SOCKET` | Where a program says which host it is about to reach, so that the task's record has it. Absent for a heartbeat check |
| `ISTOTA_OUTBOUND_HOLD_SECONDS` | How long `browse` waits to hear whether it may open an address, which it does not open without an answer. `0.0` where no address is refused, and then no answer stops nothing. Absent for a heartbeat check |
| `ISTOTA_OUTBOUND_STRICT` | `1` when an administrator blocked a site. A program that gets no answer about a host then does not contact it. Absent for a heartbeat check |
| `ISTOTA_SEND_MAIL_POLICY` | `1` for a job limited to approved hosts whose owner approved that it sends mail |
| `ISTOTA_MAIL_TRIGGER` | The mail that a job was started for, when its instructions come from a user and the mail from somebody else |
| `ISTOTA_MAIL_TRIGGER_GMAIL` | `1` when that job may use Gmail |
| `ISTOTA_ASSIGNMENT_ID` | The assignment that the task works on. The program checks it against the task |
| `ISTOTA_SERVARR_DAEMON_KEYED` | The names of the arr apps that have a key. Never the keys |
| `HEALTH_DB_PATH`, `LOCATION_DB_PATH` | The user's databases of these modules, when the module is on |
| `ISTOTA_SESSION_LOG_DIR` | The user's transcripts. Unset when they are off |
| `ISTOTA_TRANSCRIPTION_MODEL` | The [speech model](transcription.md) of the install, from `[transcription] model` |
| `ISTOTA_CRED_FD` | A private channel to the proxy, for a program that fetches a stored password or a payment card. A plugin's program has none |

With `SSL_CERT_FILE`, `SSL_CERT_DIR`, `NODE_EXTRA_CA_CERTS`, `REQUESTS_CA_BUNDLE` or `CURL_CA_BUNDLE` in the daemon's environment, the programs get the same value, so that they trust the same servers.

### Credentials of a task

Only the program of the named skill gets the variable, and the model gets none. A user's own value goes to tasks of that user alone.

| Variable | Skill | From |
| --- | --- | --- |
| `NC_PASS` | `files`, `nextcloud` | The bot's Nextcloud app password |
| `ISTOTA_NEXTCLOUD_APP_PASSWORD` | `relay` | The same |
| `CALDAV_PASSWORD` | `calendar`, `location` | `[caldav] password`, else the same |
| `CARDDAV_PASSWORD` | `contacts` | The same as `NC_PASS` |
| `SMTP_PASSWORD`, `IMAP_PASSWORD` | `email` | The bot's mailbox |
| `GITLAB_TOKEN`, `GITHUB_TOKEN`, `GITEA_TOKEN` | `developer` | The user's own Git account. A task may also ask the proxy for them by name, which git's credential helper does |
| `GOOGLE_WORKSPACE_CLI_TOKEN` | `google_workspace` | The user's Google account |
| `RELICS_SHARE_TOKENS` | `relics` | The links of the relics the user shares, on their own turn alone |
| `GOOGLE_CONTACTS_TOKEN`, `GOOGLE_CONTACTS_SCOPES` | `contacts` | The user's Google account |
| `KARAKEEP_API_KEY` | `bookmarks` | The user's own key |
| `MONARCH_SESSION_ID`, `MONARCH_CSRFTOKEN` | `money` | The user's own session |
| `NTFY_TOKEN`, `NTFY_PASSWORD` | `ntfy` | The user's own |
| `TUMBLR_API_KEY` | `feeds` | The user's own key |

The daemon adds a few that no skill declares, each for one skill's program:

| Variable | Skill |
| --- | --- |
| `ISTOTA_BROWSER_API_TOKEN` | `browse`, `markets` |
| `ISTOTA_SERVARR_<APP>_API_KEY` | `servarr` |
| The model provider's key, or the Claude token | `code_review` |

`GOOGLE_WORKSPACE_CLI_CONFIG_DIR` is not a credential. The `google_workspace` program sets it to a new private directory for each call. A mail account that a user connected has no variable: the `email` program fetches its password over the private channel. The master key is in no task and in no skill program.

## On a Mac

Read by the Mac's own `istota-stack`, `istota` and the installer:

| Variable | Default | Meaning |
| --- | --- | --- |
| `ISTOTA_LIMA_INSTANCE` | `istota` | The Lima VM that the commands act on |
| `ISTOTA_REPO_URL` | `https://github.com/istota-project/istota.git` | The repository that `create` takes the newest release from and the VM clones |
| `RELEASE_SIGNING_KEY` | the project's key | The release key that `create` uses without `--signing-key` |
| `ISTOTA_MAC_BIN_DIR` | `~/.local/bin` | Where `create` puts the commands |

## Development

These belong to a checkout. The pages that use them describe them:

- [Testing](../development/testing.md): `QTEST_NEED`, `QTEST_WORKERS`, `QTEST_TIMEOUT`, `QTEST_LOCK_DIR`, `QTEST_DISABLE`, `ISTOTA_UPDATE_GOLDEN`
- [Test tiers](../development/test-tiers.md): `ISTOTA_LINUX_TIER_MODE` and the other settings of the tiers, `ISTOTA_IMAGE_TAG`, `ISTOTA_KEEP_TEST_IMAGES`
- [Secret scanning](../development/secret-scanning.md): `PRECOMMIT_SCANS_REQUIRED`
- [Run the native brain locally](../development/run-the-native-brain-locally.md): `ISTOTA_NATIVE_RECORD`

One more is for the `money` program when it is run by itself, in a test for example:

| Variable | Meaning |
| --- | --- |
| `MONEY_SECRETS_FILE` | A TOML file with the user's secrets for the money module, in place of the stored ones. Istota never sets it |

## Used by

- [How to set up ingress and TLS](../how-to/operate/set-up-ingress-and-tls.md)
- [How to manage the stack](../how-to/operate/manage-the-stack.md)
- [How to recover a lost installation](../how-to/operate/recover-a-lost-installation.md)
- [Add a bundled skill](../development/add-a-bundled-skill.md)
