---
sidebar_label: Notifications
---

# Notifications

The list under the bell in the web app, what puts a line there and takes it away, and how push to the iPhone app works. Where alerts are sent apart from that is in [Delivery routing](delivery-routing.md).

## The bell

The bell is at the top right on every page. The number is the count of open items, seen or not. It is refreshed about every 30 seconds, and sooner on the chat page.

| Part of the panel | |
|---|---|
| All | Everything open. The panel always opens on it |
| Needs action | Items that wait for you and have a button for it |
| Coloured dot | How serious the item is |
| Bold | Not seen yet |
| `×N` | It happened N times |
| Showing N of M open | The panel shows the newest 50 |
| Dismiss all | Dismisses the items that need nothing from you. It asks first |

Choose an item for its full text and all its buttons. Dismiss is there too, unless the item's own buttons close it: Approve and Decline, Send and Discard, or the choice of an invoice. If the same thing happens again, a dismissed item comes back. Titles and texts can hold words from outside, such as a mail's subject. A title is shown as plain text. In the text, paragraphs, lists, quotes and links are formatted, a picture is only a link, and a link with words of its own says which address it leads to. Buttons lead only to pages of Istota.

Dismiss all leaves everything under Needs action. It also leaves questions that you answer by text message, a scheduled job that was switched off after failures, an assignment that is paused or low on budget, and mail that still needs an answer from a person. It takes only what the panel shows, so with more than 50 open you may have to use it again. Something that happens while it asks you stays. The items of [an account that answers to you](messaging/email.md#accounts-nobody-reads) are gone for everybody who sees them, and the question says how many there are.

An approval shows what its card in the chat shows: the request and what the bot says it will do. Open leads to the conversation, with the text that came before it. Read that first when the request is about it, such as "Shall I send this?" under a draft. If no conversation shows the question, the item has the whole answer.

## Sources

The category is its name in Settings > Notifications.

| Category | Source | What it is | Buttons | Closes when |
|---|---|---|---|---|
| Approvals | `confirmation` | A task that waits for your approval: held mail from an unknown sender, [a web address that was not opened](sandbox.md#when-an-address-is-held), or a question of the bot | Approve, Decline, Open. For a relay question, a post to a room, a guest's answer and a web address that is asked about in a private chat, Open and Decline | It is answered, or times out |
| Draft replies | `outbound_draft` | A mail that is held before it is sent | Send, Discard, Open | It is sent or discarded |
| Questions from others | `relay_question` | A [question](relay.md) from another user | Open chat, for a question in a room | It is answered, expires, fails or is cancelled |
| Relayed messages | `message_relay` | News of a question that you asked | | You see it, or the answer reaches you |
| Paused scheduled jobs | `cron_job` | A job that was switched off after five failures. `!cron enable <name>` switches it on again | | The job is no longer paused, or is deleted. For a module's own job, after a run that worked |
| Failed jobs | `job_failure` | A job or briefing that failed for good | Run now | A newer run exists, or the job is gone |
| Problems in CRON.md | `cron_entry` | An entry or a setting in your `CRON.md` that Istota cannot use. One item for each mistake, five at a time | Open scheduled jobs | The mistake is no longer in the file |
| WhatsApp number on hold | `whatsapp_hold` | Your number was [set up on another phone](messaging/whatsapp.md#a-number-on-another-phone), and Istota waits for you to say that it is still yours | It's my number | The number is confirmed, reset or removed |
| Egress refused | `egress_refused` | A job or assignment was refused a host or skill that is not approved for it. One item for each | Review | Nothing refused is left to decide, or the job is gone |
| Network access requests | `network_request` | For admins: a user [asks for a site](sandbox.md#sites-approved-for-a-users-chats) for their chats. It names the user and not the site | Review | An admin decides, or the user withdraws the request |
| Network access decisions | `network_request_answer` | An admin approved, denied or removed a site for your chats, or allowed one that you did not ask for. A block by itself does not tell you. The alert says who decided, and only the bell names the site and the admin's note | | You see it |
| Network access findings | `traffic_finding` | For admins: a task [sent something that looks odd](sandbox.md#findings), or was refused an address. It names the user and not the site. One item for each finding, and five at most for one run of a task. With [the scheduled review](configuration/scheduler.md#traffic) on, also that it failed, or that a way out in regular use has no records any more | Review | An admin marks the finding, or its user is removed. For the review: a later one works, or finds new records |
| Connected services | `connected_service` | Garmin, Nextcloud or Google no longer accepts the stored sign-in | Reconnect | It is connected again, or disconnected |
| Shared source | `shared_source` | A folder that somebody [offered from another server](sharing.md) | Review. Accept too, when there is one | No offer waits |
| Shared relics | `relic_share` | A [relic](../how-to/chat/make-a-small-app.md) that somebody on this server shared with you, by name or with a group you are in. Not one that is shared with All users | Open relics | You see it, or you can no longer open the relic |
| Rooms offered to your group | `room_offer` | The host of a Talk or WhatsApp room [offered it to a group](groups.md) that you own, and you are in the room | Accept, Open room | The offer is accepted, withdrawn or over, or you leave the group or the room |
| Assignments | `assignment` | A step for you, a pause, a proposed end, a low budget, a report, or the end of an [assignment](assignments.md) | Open assignment, Open in chat, Open folder | Its condition ends. A report, and the news that it ended, when you see it |
| Health reviews | `health_panel` | A lab report whose values were read and not checked | Review | It is checked or deleted |
| Group briefings | `group_briefing` | A new edition, or a source that waits for your approval | Open | You open the edition, or the request is decided |
| Invoice matches | `invoice_match` | A payment that fits several invoices, one that was matched, or matching that was skipped | Settle one, "Not an invoice payment" | You decide. The others, when you see them |
| Scheduled invoicing | `invoice_schedule` | Invoices that were made or failed, one that is coming up, or one that is overdue | Open invoices | You see it. An overdue one, when it is paid, voided or dismissed |
| Exchange rates | `money_fx` | Rates that could not be fetched | Open ledgers | You see it |
| VAT exemption limit | `money_vat_limit` | An exempt Polish entity at 80% of the limit, or past it | Open revenue register | You see it |
| Account changes | `admin_profile_change` | An admin changed your addresses, numbers or profile. It names the fields, not the values | | You see it |
| Briefing changes | `admin_briefing_change` | An admin paused, resumed or deleted your briefing | | You see it |
| Scheduled job changes | `admin_cron_change` | An admin disabled, enabled or deleted your job | | You see it |
| Configuration changes | `admin_config_change` | For the other admins: the configuration was changed, or a change failed | | You see it |
| Task alerts | `task_alert` | One-off alerts: a failed task, mail that was throttled, an approval that timed out, a forged sender, a sign-in from a new browser, mail to one of your alias addresses, mail that [was not answered](messaging/email.md#answering-people-the-user-does-not-know), or an answer that reached nobody | | You see it. Mail that was passed on to you, an answer that reached nobody, and a private note without a chat to go to, when you dismiss it |

An alert that the bot writes itself has one of three levels:

| Type | Level | Sent as an alert |
|---|---|---|
| `security` | Serious | Yes |
| `action_needed` | Warning | Yes |
| `note`, anything else, or none | Information | No, only in the list |

## Closing and keeping

| | |
|---|---|
| Answered elsewhere | The item closes here too. When you open the panel, each open item is compared with what it is about |
| The same thing again | The item counts up. No new alert |
| The same thing after it closed | It opens again, with an alert |
| News that nobody saw | Closed after 14 days |
| Closed items | Deleted after 30 days |
| Open questions and held mail | Kept, however old |

These times cannot be set.

## Items of another account

A mailbox nobody signs in to can [answer to you or to a group you are in](messaging/email.md#accounts-nobody-reads). Its items are then under your bell too, marked "From" with its name.

| | |
|---|---|
| Shown | Up to 20 of each account, questions first |
| Buttons | Approve and Decline for a question, Send, Discard and Dismiss for a held reply. The question is there in full, and the reply up to 12,000 characters. Anything else says "Sign in as" and the account's name, and can be dismissed |
| An answer | The first one counts for everybody. If the question or the reply changed since you opened it, Approve, Decline and Send do nothing and say so |
| Seen | Closes nothing. One person's Dismiss takes the item away for all |
| After 14 days | Notes and other news close |
| "no action taken" in the title | Mail the bot found nothing to do for. Not in the number, and not sent |
| Not possible | Stopping or repeating a task, opening the account's rooms, approving a job's network access or a post to a room |

You get the alerts by your own settings, with the account's name in front. The number on the app's icon counts these items by your own categories.

## Which items are sent as alerts

| Item | Sent |
|---|---|
| A question that waits for approval in a room | To ntfy and email only, since the room has it already. With neither set up, not at all |
| A question that is in no room | To everything that `alert` names |
| A relay question in a room | To everything that `alert` names, without the question. One by WhatsApp or SMS is not sent again |
| A note about an email thread, with a private chat in web chat only | To ntfy and email only |
| A lab report to check | Not sent |
| Most others | To everything that `alert` names |

This is apart from push to the iPhone app, which sends each new or reopened item in a category that is on.

## Push settings

In Settings > Notifications, for you alone.

| Setting | Effect |
|---|---|
| Inbox notifications | A box for each category, on unless you turn it off. Off means no alert and no part in the app's number. The bell does not change |
| Chat notifications | "Alerts and badge" (the value unless set), "Badge only" or "Off", for every room that has no choice of its own |
| Notifications, in a room's settings | The same for one room. It wins over the line above |
| Show message previews | On unless you turn it off. Off leaves out the text: a chat alert has the room's name, any other "Something needs your attention" |

What was held back while a setting was off is not sent when you turn it on. The number then counts it again.

The number on the app's icon counts open items in categories that are on, and unread messages in rooms that are neither off nor [archived](web-chat.md#archived-rooms). It can be out of date on a phone without a connection, until the app is opened.

| Chat alerts | |
|---|---|
| Delay | 15 seconds after the message. A message read in the web app before is not sent |
| Several messages | One alert for each room, with their number and the newest text |
| Older than five minutes | Counted, without an alert |
| Failed | Not sent again. The number is corrected later |
| Not sent | Rooms you [archived](web-chat.md#archived-rooms), and email threads that are not in your list |

The operator sets the times under [`[push]`](configuration/messaging.md#push).

## Push delivery

Two settings of the operator decide who can read an alert: its content, and the way it takes.

| `content` | Phone | Apple receives |
|---|---|---|
| `legacy` ("Standard previews") | Any | The title and up to 180 characters of text, the number, and where a tap leads. With previews off, the room's name or a fixed sentence instead of the text |
| `private` | iOS 17 or later, with a key ("Private previews") | "You have new activity." with the bot's name, the number, and an encrypted block that only the phone can open |
| `private` | Any other ("Private, no preview") | "You have new activity." with the bot's name, and the number |

With `private`, Apple still learns when each alert is sent, its size in coarse steps, the number, which device it goes to, and identifiers without meaning. It gets no room names and no text. If the server cannot read its signing key, every phone gets the fixed text until it can.

The phone shows the decrypted preview as its iOS settings say, on the lock screen too.

| `delivery` | Way |
|---|---|
| `direct` | From the server to Apple |
| `relay` | From the server to a push relay, which holds the key for the app, and from there to Apple. Only with `private`. The relay sees the encrypted block, the time, the number and the route to the device. It cannot read title, text or target |

Under `relay`, a phone with iOS 15 or 16 gets no push. Neither way sends an alert a second time.

The alert for a chat message that carries a one-use link never has the message's text in it, whatever the settings. That covers a link to enter a secret, to open or share a relic, to review a held mail and to approve a job's requests. The message with the address of a relic you shared is treated the same way.

The formats are [private push version 1](protocols/private-push-v1.md) and [version 2](protocols/private-push-v2.md), which also protects against a later quantum computer. A phone keeps the version it enrolled with.

## Devices

| Shown beside a device | Meaning |
|---|---|
| This iPhone, This iPad | The one you are holding |
| The server's notification key changed | It gets no previews until the app is opened there |
| Notifications to this device have stopped | Open the app there, which registers it again |
| The latest notification to this device failed | It goes when one is delivered |

A device is registered while iOS allows notifications, and again each time the app is opened. It ends with:

- logging out in the app, for the sign-in that registered it
- Remove, until the app is next opened there while signed in
- a changed password, "Sign out everywhere" by you or an admin, or a disabled sign-in: nothing more is sent to devices that signed in before
- deleting the app, once Apple reports it

A session that runs out does not end it.

An account can have 20 devices. Past that, a new one is not registered until another is removed; the ones in the list keep working. An account can send 60 registrations in ten minutes.

A phone belongs to the account that is signed in on it. When another user of the same server signs in there, it moves to their list.

That Apple took an alert does not say that the phone showed it.

## Used by

- [How to get notifications on your phone](../how-to/connect/get-notifications-on-your-phone.md)
- [About notifications](../explanation/notifications.md)
