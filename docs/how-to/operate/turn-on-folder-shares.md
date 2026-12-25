---
sidebar_label: Turn on folder shares
---

# How to turn on folder shares from other servers

This guide shows you how to let your users share folders from their own Nextcloud, or another server with Open Cloud Mesh, with the bot. It is for the operator, and is off until you do it. Each user then [shares and accepts a folder](../connect/share-a-folder-with-istota.md) themselves.

**This opens a door to the internet:** any server can send an offer to `<user id>@<your hostname>`. Nothing is read before the user accepts, and a user can have at most 20 offers waiting. An accepted folder can let the bot write on somebody else's server.

## Before you start

- Istota needs a public hostname with HTTPS. An install that answers only at `localhost` has to be [given one](reach-a-local-install-from-outside.md) first.
- The hostname must be another one than your Nextcloud's. Istota does not start when they are the same.
- The other server has to reach Istota, and Istota the other server.
- If a proxy of yours is in front of Istota, let it pass `/ocm-provider/`, `/.well-known/ocm` and `/ocm/` on to Istota.
- On an install with more than one user, the sandbox has to work. Without it, nobody can accept a folder.

## Turn it on

1. In `/srv/app/istota/config/config.toml`, or on Admin > Configuration:

   ```toml
   [sharing.ocm]
   enabled = true
   ```

2. Restart, which interrupts running tasks. The web page does this by itself.

   ```bash
   sudo istota-stack down && sudo istota-stack up
   ```

3. Check it. This asks for your public address the way another server does:

   ```bash
   sudo istota doctor --only sharing.ocm
   ```

   | It says | What to do |
   |---|---|
   | OK | Another server can find Istota |
   | FAIL | It names the reason: the hostname, or an answer that is not Istota's. Then the proxy or another program on that name answered |

4. Under Settings > Connections, "Shared with Istota" now shows each user their address. Share a folder with yours and accept it.

## If the other server cannot find Istota

A Nextcloud remembers what it learned about a server: five minutes after a failure, a day after a success. After a repair, wait that long before you try again.

Entries with 404 for `/ocs-provider/` and `/ocs/v2.php/cloud/shares` in the access log are normal. After a refused offer, Nextcloud tries an older way that Istota does not have.

## If the Nextcloud is in your own network

The two then need to accept private addresses. On the Nextcloud:

1. Allow servers in the local network:

   ```bash
   occ config:system:set allow_local_remote_servers --value true --type boolean
   ```

   **This lifts the protection for the whole Nextcloud**, not for Istota alone.

2. Set `overwritehost` and `overwrite.cli.url` to the name under which Istota reaches it.
3. If Istota's certificate is from your own authority, add that authority to the system's certificates on the Nextcloud server, with `update-ca-certificates`. An import with `occ security:certificates:import` is not used here.

In Istota, allow that name in the [private hosts](../../reference/configuration/core.md#private_hosts), and restart:

```toml
[private_hosts]
"cloud.example.internal" = ["sharing"]
```

If the host is in the table already, add `"sharing"` to its line. A second line for the same host is an error.

## Turn it off

Set `enabled = false` and restart. New offers are refused. **Folders that were accepted go on working**, and Istota no longer hears when somebody ends such a share. It finds that out the next time the folder is used. To end one at once, its user removes it, before you turn this off, or on the other server.

## Related

- [Shared with Istota](../../reference/sharing.md), with calendars, the feed and the settings
- [How to share a folder from your own cloud](../connect/share-a-folder-with-istota.md)
