---
sidebar_label: Connect Sonarr, Radarr and Lidarr
---

# How to connect Sonarr, Radarr, Lidarr and Prowlarr

This guide shows you how to let people ask the bot for films, shows and music, and for the state of downloads, on a media stack that you run. It is for the operator, and is set once for the whole install. What people can then do is in [how to request films, shows and music](../chat/request-films-shows-and-music.md).

You need the address and the API key of each app. The key is in the app under Settings > General > Security. **It is full access to that app.** Istota keeps it away from users and tasks, and uses it for a [fixed list of actions](../../reference/servarr.md#what-each-person-may-do). It deletes nothing in the apps.

## Connect the apps

1. Open Admin > Connections. On the Servarr card, choose Add apps, or Configure.
2. For each app, enter its URL, such as `http://192.168.1.10:7878`, and its API key.
3. An app on a private address or on plain HTTP has to be allowed first. In the same change, add its host to `private_hosts` under General. The field needs the first line too:

   ```toml
   [private_hosts]
   "192.168.1.10" = ["servarr"]
   ```

   If the host is there already, add `"servarr"` to its line.
4. Enter who may make requests under `requesters`, by user ID. Admins need not be listed. If you leave it empty, only admins can use it.
5. Review, submit and confirm. Istota restarts, which interrupts running tasks.

**Do not add these addresses to `[security.network] extra_hosts`.** Every task's shell could then reach your apps directly.

If the page is read-only, write the [tables](../../reference/configuration/integrations.md#servarr) into the file, and store each key as a [credential](../operate/manage-the-stack.md#replace-a-credential) with the name `istota_servarr_radarr_api_key`, and so on.

## Set the defaults for requests

People other than admins cannot choose a quality or a folder. If an app has more than one quality profile or root folder, set which one a request uses:

```toml
[servarr.defaults.radarr]
quality_profile = "HD - 720p/1080p"
root_folder = "/data/media/films"
```

The names have to be those in the app. To see them, ask the bot as an admin: "describe the arr apps".

## Check it

```bash
sudo istota doctor --only servarr.connection
```

The Servarr card shows the same for each app. Check now asks again.

| It says | What to do |
|---|---|
| OK, with a version | It works |
| No answer | The app is down, the address is wrong, or a firewall drops the connection. On a Docker host whose `DOCKER-USER` chain has a list of allowed addresses, add the address of the Istota machine |
| The key was refused | Copy the key again |
| Setup incomplete | The URL or the key is missing, or the host is not in `private_hosts` |

Then ask in a chat: "search for the film Paris, Texas". A search adds nothing.

## Take it back

- **One person:** remove them from `requesters`. What they asked for stays in the apps.
- **One app:** in Admin > Configuration, turn the app off. That deletes its address and its key in Istota.
- **The key:** make a new one in the app. The old one is useless from then on, wherever a copy is, also in a backup.

## Related

- [Servarr](../../reference/servarr.md)
- [How to request films, shows and music](../chat/request-films-shows-and-music.md)
- [How to change the configuration from the web](../operate/change-configuration-from-the-web.md)
