---
sidebar_label: Move the bundled Nextcloud
---

# How to move the bundled Nextcloud

This guide shows you how to keep an install working after an upgrade from a release that ran its own Nextcloud. Earlier releases ran one inside the stack, as the services `nextcloud`, `postgres`, `redis` and `init-shared`. The stack no longer does, and keeps its workspace locally or connects to a Nextcloud you run.

An install whose `config.toml` still names `http://nextcloud` is refused at boot when no such host resolves. You have two ways forward:

- **Keep the Nextcloud.** Move it, unchanged, into a compose project of its own, and run istota in full Nextcloud integration against it. Talk rooms, OAuth logins and every file stay where they are.
- **Switch to local storage.** Copy the workspace into the state directory and drop Nextcloud. Simpler, for an install that does not use Talk or Nextcloud's file access.

Both start with the stack stopped: `istota-stack down` on the VM, or `docker compose down` in the old `docker/` directory for an install still started from there. Do not pass `--volumes` to it: the volumes are the data, and it would delete them.

## Keep the Nextcloud in a project of its own

The old services used five named volumes, prefixed with the old compose project name (`istota_` if `.env` set `COMPOSE_PROJECT_NAME=istota`, otherwise the directory name, often `docker_`): `nextcloud_html`, `nextcloud_data`, `shared_files`, `postgres_data` and `redis_data`. The new project reuses them as external volumes, so nothing is copied and both `files_external` mounts `provision-nc.sh` created (the bot's `Shared Files` over the shared volume, and the user's view of their bot folder) keep working.

1. Make a directory for it, for example `/srv/nextcloud`, and write a `compose.yml` with the old service definitions. Take them from the release you are running (`git show <tag>:docker/docker-compose.yml`), drop the `istota`, `web`, `webhooks`, `browser` and `whatsapp-baileys` services, and declare the five volumes as external under their existing names:

   ```yaml
   volumes:
     nextcloud_html:
       external: true
       name: istota_nextcloud_html
     nextcloud_data:
       external: true
       name: istota_nextcloud_data
     shared_files:
       external: true
       name: istota_shared_files
     postgres_data:
       external: true
       name: istota_postgres_data
     redis_data:
       external: true
       name: istota_redis_data
   ```

   Copy the Nextcloud passwords (`ADMIN_PASSWORD`, `POSTGRES_PASSWORD`, `BOT_PASSWORD` and the rest) from the old `.env` into this project's `.env`. Nextcloud now needs a front end of its own: publish its port, or put it behind your reverse proxy, and set `OVERWRITEHOST`, `OVERWRITEPROTOCOL` and `NEXTCLOUD_TRUSTED_DOMAINS` to the name browsers will use for it.

2. Start it (`docker compose up -d` in `/srv/nextcloud`) and check you can log in.

3. On the istota VM, give `mount-nextcloud.service` its remote. Write `/srv/app/istota/rclone.conf` (mode 0600, owned by uid 10001) with a WebDAV remote at the bot user's files root, using the app password istota already uses, and an alias over it rooted at `Shared Files`, not at the bot's whole tree:

   ```ini
   [nextcloud-root]
   type = webdav
   url = https://cloud.example.com/remote.php/dav/files/<bot user>/
   vendor = nextcloud
   user = <bot user>
   pass = <the app password, as `rclone obscure` prints it>

   [nextcloud]
   type = alias
   remote = nextcloud-root:Shared Files
   ```

   Set `STORAGE=nextcloud` and `RCLONE_REMOTE=nextcloud` in `/srv/app/istota/host.env` and run `/srv/app/istota/src/host/provision.sh`, which installs the unit and mounts the folder at `/srv/mount/nextcloud/content`. Compose binds it into the containers at `/mnt/shared`, which is where the workspace was before. No stored path changes, and nothing needs rebasing.

4. Edit `/srv/app/istota/config/config.toml` (`/data/config/config.toml` inside the containers):

   ```toml
   workspace_mount_path = "/mnt/shared"
   workspace_path = "/mnt/shared"

   [nextcloud]
   url = "https://cloud.example.com"   # the moved Nextcloud, as istota reaches it
   dav_prefix = "Shared Files"
   auto_share_bot_dir = false
   ```

   `dav_prefix` and `auto_share_bot_dir` are the values the old compose file set; keep them. The OAuth2 client's endpoints under `[web]` (`oauth2_provider`, `oauth2_token_endpoint`, `oauth2_userinfo_endpoint`) named `http://nextcloud` and the old front end; point them at the moved Nextcloud too. The client itself, its redirect URI and every Talk room token are stored in Nextcloud's database and survive the move, since only the URL changed. If the redirect URI named the old stack's address and that address changes, update it in Nextcloud's OAuth2 admin settings.

5. Start the istota stack with `istota-stack up`. The entrypoint checks that `/mnt/shared` is the rclone mount before the daemon starts; if the mount is not up it refuses and compose retries.

## Switch to local storage

1. Copy the workspace into the state directory, `/srv/app/istota/data`. With the old project name `istota`:

   ```bash
   docker run --rm -v istota_shared_files:/from:ro -v /srv/app/istota/data:/data alpine \
       sh -c 'mkdir -p /data/workspace && cp -a /from/. /data/workspace/ && rm -f /data/.ownership-10001'
   ```

   Removing `/data/.ownership-10001` makes the next boot hand the copied files to the daemon's uid, which it does once.

2. Edit `/srv/app/istota/config/config.toml` (`/data/config/config.toml` inside the containers): remove the `[nextcloud]` table and any `workspace_mount_path` (or its old name, `nextcloud_mount_path`), set `workspace_path = "/data/workspace"`, set `[talk] enabled = false`, and if users logged in through Nextcloud, switch `[web] auth` to `["email"]` and give each user an email identity first (see [email login](../../features/web-interface.md#email-login)).

3. Check that `STORAGE` in `/srv/app/istota/host.env` is `local`, then start the stack with `istota-stack up`. The Nextcloud volumes are now unused; keep them until you are sure, then remove them by hand.

Talk rooms do not survive this path: there is no Talk without Nextcloud. Web chat rooms do.

## Check that it worked

- `istota doctor` ends with no `FAIL`, and its mount check matches the storage you chose.
- The web UI shows your files, and the bot answers in web chat. With the Nextcloud kept, it also answers in a Talk room it was in before, and people can sign in with Nextcloud.

Keep the old volumes until all of that holds.

## Related

- [Storage](../../deployment/running-the-stack.md#storage)
- [Recovering a lost installation](../../deployment/running-the-stack.md#recovering-a-lost-installation)
