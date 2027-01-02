---
sidebar_label: Delivery routing
---

# Delivery routing

Where Istota sends what a user did not just ask for in a room: alerts, briefings, logs and results that have no room of their own. Users set it in Settings > Delivery. An operator sets it with [`istota user ensure`](cli/istota.md#user-management) or a [settings plan](settings-plan.md).

## Destinations

| Destination | Where it arrives |
|---|---|
| `talk` | The user's Talk room, [below](#a-destination-without-a-room) |
| `web` | The user's [default room](#the-default-room) in web chat, as a system message |
| `email` | Their address |
| `sms`, `whatsapp` | Their phone, where the surface is set up for them |
| `ntfy` | Their ntfy topic. It is a [credential](credentials.md), not part of the profile |
| `<surface>:<room>` | One room, such as `web:<room token>` or `talk:<conversation token>` |

The web app lists a destination only when it is set up for the user: `talk` when the install has a Nextcloud, `email` with an address, `ntfy` with a topic. The one in use now stays listed, set up or not, and is kept until the user changes it.

Several are separated with commas. A personal message never goes to a room that others are in, or to an incognito room, even when the room is named. The web app refuses to save such a room, or one that the user is not in. A route that was set elsewhere and names one is dropped at delivery. Leaving a room does not change the settings, but nothing is delivered there until the user is back in it. A default room counts again only once they have written there.

## Purposes

`routing` has one destination for each purpose. A purpose without one uses the older field, if there is one, then `default_destination`, which is `talk` unless set.

| Purpose | Carries | Older field |
|---|---|---|
| `reply` | Results with no place of their own | |
| `alert` | What Istota raises itself: failed checks, security warnings, a job that was switched off after failures, a draft waiting for approval, a new time zone | `alerts_channel` |
| `log` | The detailed log of each task | `log_channel` |
| `briefing` | Briefings that name no destination | The room of the user's first briefing |
| `notification` | Not sent to. It decides where mail that belongs to no conversation shows up | |

An alert names the thing and where to answer it, and not the text of a conversation. A question that waits for approval is pushed to `ntfy` and `email` only, since it is in a room already.

`log` is off for a user who has neither `log` nor `log_channel`. A Talk room follows the task as it runs. Other destinations get one summary at the end. The web app does not offer `web` for it, since web chat shows the same in the task's own turn. A `web` that was set elsewhere works.

A room can also be [switched off for the bot](../how-to/chat/switch-istota-off-in-a-room.md), and heartbeat checks can have a [destination of their own](files/heartbeat-md.md#fields-of-every-check).

## A destination without a room

`web` uses the default room. `talk` uses the first of these that there is:

1. a Talk room named in `routing` under `alert`, then under `reply`
2. `alerts_channel`
3. the default room, if it is in Talk
4. the room of a briefing
5. the user's direct conversation with the bot

For `log`, `log_channel` comes before all of them.

## The default room

`default_room`, set in Settings > Delivery beside the destination, or with `--default-room`.

When it is not set, it is the oldest of the user's rooms that nobody else is in. Rooms that the user [archived](web-chat.md#archived-rooms), rooms the bot is no longer in, and rooms used for logs or alerts are left out. If no room is left, Istota makes one named `general`.

A default room that the user archives is passed over for `web`, as if none were set. Settings > Delivery marks it "(ignored)", and it counts again when it is unarchived. `talk` still uses it if it is open in Talk, since an archive is for web chat only.

A route that names an archived room, as `web:<room token>`, goes on writing there, with no unread count and no alert. Settings > Delivery marks it "(unavailable)".

A room can be named only after it was made, since that is when it gets its token.

## Used by

- [How to manage users](../how-to/operate/manage-users.md)
- [Notifications](notifications.md)
