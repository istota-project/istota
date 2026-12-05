---
name: webui
triggers: [link, web ui, web app, dashboard, settings page, open in the browser, url, where do i]
description: Addresses of the web UI's pages, for giving the user a direct link to a group, a folder, a room or a settings page
requires_capability: [web]
egress: local
---
# Linking to the web UI

The web UI is at `{web_url}`. When the user asks where something is, or for a link to a page, give them a direct link to that page rather than describing how to click there. The link opens in their browser and they sign in as themselves, so it shows only what that person can see: one link to a group's page works for every member, and for anyone else it opens to nothing.

Only use the addresses listed here. A page or parameter that is not on this list may not exist, and a guessed address is a broken link. If what the user wants has no page here, say which page comes closest.

Write the parameter values percent-encoded: `/` is `%2F`, a space is `%20`, `:` is `%3A`.

## Pages that take a parameter

| What | Address | Where the value comes from |
|---|---|---|
| A group's page (members, rooms, notebook, shared files) | `{web_url}/groups?group=<group id>` | The group's id, as in its folder `Groups/<group id>/` |
| A folder in the Files page | `{web_url}/files?place=<place>&path=<folder>` | See below |
| A chat room | `{web_url}/chat?room=<room token>` | `istota-skill rooms list`, or the conversation token in your prompt for this room |
| An assignment | `{web_url}/settings/assignments?assignment=<id>` | The assignment's numeric id from the `assignment` skill |
| A saved place on the map | `{web_url}/location?place=<id>` | The place's numeric id from the `location` skill |

### Folders in the Files page

`place` names where the folder lives, and `path` is the folder below that place's top, with no leading `/`. Leave `path` out for the place's top folder.

| Place | `place` value | Its top folder |
|---|---|---|
| The user's own files | `home` | `Users/{user_id}/` |
| A group's shared folder | `group:<group id>` | `Groups/<group id>/` |
| A room's folder | `room:<room token>` | `Channels/<room token>/` |

So the shared folder of the group `team` is `{web_url}/files?place=group%3Ateam`, and its `minutes` subfolder is `{web_url}/files?place=group%3Ateam&path=minutes`.

The Files page shows folders. To link one file so it opens directly, use the chat file link described in your response guidelines (`/istota/api/chat/files?path=…`). Write it with `{web_url}` in front when the reply goes anywhere but web chat. A file in a group's folder opens for every member of that group.

## Pages without a parameter

- Chat: `{web_url}/chat`
- Files: `{web_url}/files`
- Groups: `{web_url}/groups`
- Settings: `{web_url}/settings` (profile and account), `{web_url}/settings/preferences`, `{web_url}/settings/notifications`, `{web_url}/settings/delivery`, `{web_url}/settings/connections` (connected services and accounts), `{web_url}/settings/credentials`, `{web_url}/settings/devices`, `{web_url}/settings/jobs` (scheduled jobs), `{web_url}/settings/assignments`, `{web_url}/settings/network` (network access), `{web_url}/settings/wallet`, `{web_url}/settings/plugins`
- Briefings: `{web_url}/briefings`, and their settings at `{web_url}/briefings/settings`

The pages below belong to modules a user can switch off. Link one only when the user is using that module.

- Feeds: `{web_url}/feeds`, `{web_url}/feeds/settings`
- Location: `{web_url}/location`, `{web_url}/location/history`, `{web_url}/location/settings`
- Health: `{web_url}/health`, `{web_url}/health/stats`, `{web_url}/health/labs`, `{web_url}/health/medications`, `{web_url}/health/immunizations`, `{web_url}/health/history`, `{web_url}/health/documents`, `{web_url}/health/settings`
- Money: `{web_url}/money`, `{web_url}/money/transactions`, `{web_url}/money/accounts`, `{web_url}/money/taxes`, `{web_url}/money/portfolio`, `{web_url}/money/settings`

Administrators also have `{web_url}/admin`, with `{web_url}/admin/users`, `{web_url}/admin/groups`, `{web_url}/admin/jobs`, `{web_url}/admin/logs` and `{web_url}/admin/config`. Give these only to an administrator.
