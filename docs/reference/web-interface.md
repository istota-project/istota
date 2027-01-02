---
sidebar_label: Web app
---

# The web app

The pages of the web app, their addresses, who sees them, and the sections of Settings and Admin. Each area has pages of its own, linked below.

## The app bar

At 1,024 pixels or wider, the bar at the top has a link for each area. Below that, and on a phone, they are under the menu button at the right.

| Link | Shown to |
|---|---|
| Chat | Everyone |
| Files | Everyone with a workspace, a Drive connection, folders shared from another server, or [relics](configuration/core.md#relics), which are on unless the operator turned them off |
| Groups | Members of a group, and admins |
| Briefings, Feeds, Location, Money, Health | Users with that [module](configuration/modules-and-users.md) |
| Admin | Admins |

At the right are your name, which opens Settings, [Search](search.md), the [bell](notifications.md#the-bell), the switch between light and dark, and Log out, which asks first. The theme is remembered for each browser.

The sections of a sidebar that fold, such as feed categories, accounts and places, stay as you left them. Each browser remembers its own.

When a new version of the app is on the server, a message offers to reload the page. It does not reload by itself.

## Addresses

All of them start with `/istota`. Without a sign-in, they lead to the sign-in page first.

| Address | Page | For |
|---|---|---|
| `/` | Dashboard, with a card for each area you can use, and unread counts if you turn them on in Preferences | Everyone |
| `/chat` | [Web chat](web-chat.md) | Everyone |
| `/files` | [Files](files/workspace.md#the-files-page) | Everyone with files |
| `/notes/new` | [New note](files/workspace.md#quick-notes) | Everyone |
| `/groups` | [Groups](groups.md) | Members and admins |
| `/relics` | Leads to Relics in [Files](files/workspace.md#the-files-page) | Everyone, with relics on |
| `/briefings` | The latest [briefings](briefings.md) and the archive | Briefings |
| `/briefings/settings` | Their content, schedule and delivery | Briefings |
| `/feeds` | [Feed](modules/feeds.md) reader | Feeds |
| `/feeds/settings` | Subscriptions, categories, import and export | Feeds |
| `/location` | [Location](modules/location.md): today and your places | Location |
| `/location/history` | Earlier days | Location |
| `/location/settings` | Trackers, place detection, deleting your history | Location |
| `/money` | Leads to `/money/transactions` | Money |
| `/money/transactions` | [Transactions](modules/money-transactions.md) | Money |
| `/money/transactions/import` | Import a statement | Money |
| `/money/transactions/review` | Transactions to check | Money |
| `/money/reports/income-statement` | Income statement | Money |
| `/money/reports/balance-sheet` | Balance sheet | Money |
| `/money/reports/cash-flow` | Cash flow | Money |
| `/money/business/work` | Work entries | Money |
| `/money/business/invoices` | Invoices | Money |
| `/money/business/revenue-register` | Revenue register, for an entity under Polish law | Money |
| `/money/business/clients` | Leads to `/money/settings/invoicing` | Money |
| `/money/business/settings` | Leads to `/money/settings/invoicing` | Money |
| `/money/taxes` | Tax estimates | Money |
| `/money/portfolio` | Leads to `/money/portfolio/overview` | Money |
| `/money/portfolio/overview` | Portfolio | Money |
| `/money/portfolio/history` | Its snapshots | Money |
| `/money/portfolio/import` | Import a snapshot | Money |
| `/money/settings` | Money settings, with the Monarch connection | Money |
| `/money/settings/ledgers` | Ledgers | Money |
| `/money/settings/ledgers/ledger` | One ledger | Money |
| `/money/settings/ledgers/convert` | Convert Monarch categories | Money |
| `/money/settings/ledgers/monarch` | Move Monarch into the store | Money |
| `/money/settings/categories` | Categories | Money |
| `/money/settings/transactions` | Transaction rules | Money |
| `/money/settings/invoicing` | Clients, entities and services | Money |
| `/money/settings/taxes` | Tax settings | Money |
| `/money/settings/portfolio` | Portfolio settings | Money |
| `/health` | Leads to `/health/stats` | Health |
| `/health/stats` | [Body measurements](modules/health.md) | Health |
| `/health/labs` | Lab values by date | Health |
| `/health/labs/marker` | One value over time | Health |
| `/health/labs/panel` | One lab report | Health |
| `/health/labs/upload` | Add a lab report | Health |
| `/health/bloodwork` | Old address of `/health/labs` | Health |
| `/health/bloodwork/marker` | Old address of `/health/labs/marker` | Health |
| `/health/bloodwork/panel` | Old address of `/health/labs/panel` | Health |
| `/health/bloodwork/upload` | Old address of `/health/labs/upload` | Health |
| `/health/medications` | Medications | Health |
| `/health/medications/detail` | One medication | Health |
| `/health/history` | Medical history | Health |
| `/health/history/diagnoses` | Conditions | Health |
| `/health/history/encounter` | One visit | Health |
| `/health/history/import` | Import a visit | Health |
| `/health/immunizations` | Immunizations | Health |
| `/health/immunizations/detail` | One immunization | Health |
| `/health/immunizations/vaccine` | One vaccine | Health |
| `/health/immunizations/import` | Import immunizations | Health |
| `/health/documents` | Documents | Health |
| `/health/settings` | Health settings | Health |
| `/settings` | [Settings](#settings), Account | Everyone |
| `/settings/preferences` | Preferences | Everyone |
| `/settings/email` | Email | Everyone |
| `/settings/notifications` | Notifications | Everyone |
| `/settings/delivery` | Delivery | Everyone |
| `/settings/credentials` | Credentials | Everyone |
| `/settings/wallet` | Wallet | Everyone |
| `/settings/jobs` | Scheduled jobs | Everyone |
| `/settings/network` | Leads to `/settings/jobs` | Everyone |
| `/settings/assignments` | Assignments | Admins, where the feature is on |
| `/settings/connections` | Connections | Everyone |
| `/settings/plugins` | Plugins | Everyone |
| `/settings/devices` | Devices | Everyone |
| `/admin` | [Admin](#admin), Status | Admins |
| `/admin/users` | Users | Admins |
| `/admin/groups` | Groups | Admins |
| `/admin/briefings` | Briefings | Admins |
| `/admin/jobs` | Scheduled jobs | Admins |
| `/admin/network` | Network access | Admins |
| `/admin/health` | Health | Admins |
| `/admin/config` | Configuration | Admins |
| `/admin/connections` | Connections | Admins |
| `/admin/languages` | Languages | Admins |
| `/admin/browsers` | Browsers | Admins |
| `/admin/logs` | Logs | Admins |
| `/admin/tasks` | [One task](#one-task), opened from Logs or Network access | Admins |
| `/admin/transcript` | [A transcript](#a-transcript), opened from a finding in Network access | Admins |
| `/login` | Sign-in | Signed out |
| `/auth/sign-in-code` | Enter an emailed code | Signed out |
| `/auth/reset` | Ask for a password link | Signed out |
| `/auth/set-password` | Set a password from a link | Signed out |
| `/auth/local` | Sign-in from the Mac app | Signed out |
| `/auth/error` | A Nextcloud or Google sign-in that failed, and why | Signed out |
| `/auth/mobile/authorize/[request]` | Approve a sign-in of the iPhone app | Whoever signs in |
| `/auth/mobile/complete` | The end of that sign-in | The app |
| `/secret` | [A one-use link](credentials.md#secret-links): enter a credential, connect Google, review a held mail, approve a job's requests, or open or share a relic | Whoever has the link |
| `/google/connected` | Google was connected from a link | Whoever has the link |
| `/setup` | [First setup](setup-questions.md), only while it runs | Whoever has the setup code |

A [relic](../how-to/chat/make-a-small-app.md) has an address of its own, `/istota/relics/<id>/`. It opens for its owner, in the browsers they let in, and for the people and groups they share it with, once those are signed in. One that has a public link is at `/r/<token>` too, without `/istota`, and opens there for anyone who has the address.

An address without its module leads to no data. A link in a notification, `/chat/r/<room>`, opens the room for its members and the chat page for others.

## Browser history

What you select on a page is in its address, so it survives a reload and can be bookmarked. Back returns to the last selection, except where a new choice replaces the old one. Search text, open windows and display choices are not in the address. An address gives nobody access: whoever opens it sees what they may see.

| Page | Selection | Parameter | Back returns to the last one |
|---|---|---|---|
| Chat | Room | `room` | Yes |
| Chat | All, Unread or Starred | `view` | Yes |
| Chat | A turn, a message | `room` with `task`, `msg` or `ts` | Yes |
| Briefings | One briefing | `id`, or `briefing` and `run` | Yes |
| Briefings | By name, by group | `name`, `group` | Yes |
| Feeds | Feed, category, Starred or Unread | `feed`, `category`, `view` | Yes |
| Feeds | One entry | `entry` | Yes |
| Files | Place and folder, or a list | `place` and `path`, or `view` | Yes |
| Groups, Admin groups | Group | `group` | Yes |
| Money transactions | Account | `account` | Yes |
| Money transactions | Ledger; year, or `all` | `ledger`, `year` | No |
| Health stats | Dates | `range` | No |
| Location history | Dates | `date`, or `start` and `end` | No |
| Location | Place | `place` | |
| Scheduled jobs in Settings | One job, or `new` | `job` | Yes |
| Assignments in Settings | One assignment | `assignment` | No |
| Admin logs | Source, one task | `source`, `task` | Yes |
| Admin browsers | User | `user` | Yes |
| Admin configuration | Section | `section` | |

An unknown value falls back to the page's own start. Opening Chat without a room opens the one you had last.

## Signing in

The sign-in page shows the [methods that the operator chose](configuration/core.md#sign-in-methods).

| Way | |
|---|---|
| Password | With "Forgot password?", which mails a link that works for one hour |
| Email code | Six digits, valid for 10 minutes, in the browser that asked for it. Five wrong tries end the code. After 20 wrong ones for an address in a day, in any browser, no code is taken until later, except one that the operator [prints](../how-to/operate/set-up-sign-in.md#help-somebody-whose-mail-does-not-arrive) |
| Log in with Nextcloud | At your Nextcloud |
| Code from another device | In the [iPhone app](../how-to/connect/connect-the-iphone-app.md) |

The times are the values unless the operator changed them. There are no passkeys. An address gets at most three mails with links or codes in an hour. The page answers the same for an address that nobody has.

**A browser that you signed in from stays known**, for 400 days from the last sign-in, also after you log out. A cookie marks it, which signs nobody in. A known browser has limits of its own for passwords, codes and mails, so somebody who tries your address elsewhere does not lock you out of it. All your known browsers share these limits. A new browser counts with everyone else's attempts and can be locked out by them: for 15 minutes for passwords, and up to a day for codes. "Sign out everywhere" and a changed password or login address make every browser new again, except the one in which you changed the password.

**A sign-in from a new browser is announced** with a notice under the bell and, where mail is set up, a mail to your sign-in address. It gives the time, the kind of browser and, where the server can tell, the address. If it was not you, sign out everywhere and change your password. Your first sign-in is not announced, nor is one from the Mac app, nor the app on a phone that you let in from a browser. A browser that deletes its cookies is new each time.

**A new browser can be asked for an emailed code after the password**, when the operator turned on [`auth_new_browser_code`](configuration/core.md#web). It does not apply to Nextcloud sign-in or to links that set a password.

A sign-in lasts seven days from the last use, and at most 30 days, however often you use it. On the iPhone app too, you then sign in again. A phone that you add with a code or through a browser counts from the sign-in in that browser. It ends early when you log out; when you choose "Sign out everywhere", or your password or login address changes, on every device; when an admin signs you out or disables your sign-in; and when the operator turns off the method that you used.

Log out ends the session of this browser only. Neither it nor "Sign out everywhere" signs you out of Nextcloud: whoever still uses your Nextcloud session in a browser can log in with it again. Messages that chat [stored in the browser](web-chat.md#without-a-connection) stay in it.

## Settings

On a narrow screen, the sections are behind the button at the top left.

| Section | Contents |
|---|---|
| Account | Profile picture, display name, full name, email addresses, timezone, [language](languages.md), [document languages](languages.md#document-languages). Security: "Sign out everywhere", and for users with an email sign-in the login address and password |
| Preferences | Theme and text size, [how you read posts](#reading-preferences), unread counts, whether reading in All and Unread marks chat messages read, modules and skills to turn off, how much of outside mail shows in chat, text messages, the [quick notes](files/workspace.md#quick-notes) folder |
| Email | Your address at Istota, [mail from people you do not know](../how-to/chat/let-istota-answer-people-you-dont-know.md), trusted and quiet senders, your [aliases](../how-to/connect/use-an-email-alias.md) where the install has them, whether [mail waits for your approval](messaging/email.md#which-outgoing-mail-waits), the [model for mail](messaging/email.md#the-model-for-mail), and your [mail accounts](../how-to/connect/connect-your-own-mail-account.md) |
| Notifications | [Push to the iPhone app](notifications.md#push-settings) |
| Delivery | [Where results, questions, alerts and logs go](delivery-routing.md) |
| Credentials | [What tasks may use](credentials.md), and import and export. Network access for chats: [ask for a site](../how-to/connect/let-your-chats-reach-a-site.md) that programs in your chats cannot reach. A site that an administrator blocked has the badge Blocked |
| Wallet | [Payment cards](wallet.md) |
| Scheduled jobs | [Your jobs](../how-to/automate/schedule-a-job.md), their runs and what each may reach |
| Assignments | [Your assignments](assignments.md), where the feature is on |
| Connections | Nextcloud, with its [calendars and address books](nextcloud.md#the-nextcloud-card), [Google](google-workspace.md), [Garmin](../how-to/connect/connect-garmin.md), Karakeep and ntfy. Your [Git accounts](../how-to/connect/connect-a-git-account.md) and the name on your commits, for those whom the bot may write code for. "Shared with Istota", for [calendars and folders](sharing.md). What you type into a field is stored encrypted and never shown again |
| Plugins | [Installed plugins](../how-to/extend/install-a-plugin.md#give-it-its-credentials) and their credentials |
| Devices | Add a phone. Phones that can send notes, voice or location, and other trackers, each with a button to take its access away |
| App settings | In the iPhone app only |

Changing your password and "Sign out everywhere" end every session, also the one you use, and stop notifications to your phones, and notes and recordings from them, until you sign in on them again. A field marked "Set by your administrator" can be changed only by the operator.

### Reading preferences

The card Reading in Preferences. A change applies at once and is stored with your account, so it is the same on all your devices.

| Setting | Choices | Default |
|---|---|---|
| Font | System, Serif, Monospace. No font is downloaded | System |
| Size | 90, 100, 110, 120, 135 or 150% | 100% |
| Line spacing | Tight, Normal, Loose | Normal |
| Column width | Narrow, Normal, Wide, Full | Normal |

The size is on top of Text size, which is for the whole app and for one device.

| Where | What applies |
|---|---|
| An open post in Feeds | All four |
| The list in Feeds | All but the column width |
| The cards of the grid in Feeds | Nothing |
| [Briefings](briefings.md#reading) in the web app | All but the column width. Briefings by mail do not change |

## Admin

| Section | Contents |
|---|---|
| Status | Whether the scheduler is running (Stale when it has not reported for a few minutes), tasks, workers, databases, models, the [limits of a Claude plan](usage.md#the-claude-plans-limits) and [token usage](usage.md). A banner shows when the main model service is down and another one or none is used |
| Users | Users, their sign-in and their [settings](#a-users-settings) |
| Groups | [Groups](groups.md) |
| Briefings | Every briefing, to pause or delete |
| Scheduled jobs | Every job, to pause or delete, and the modules' own |
| Network access | Sites that users asked for, to [approve or deny](../how-to/operate/review-network-requests.md), the [allowed and blocked sites](sandbox.md#allowed-and-blocked-sites) with who set each, to add or remove one, and the last 50 decisions. Below them, [where tasks sent something](sandbox.md#the-record-of-traffic), the findings about it, the [model review](#the-model-review), and how many addresses failed a [check](sandbox.md#checks-on-addresses), with whether those are only counted or held. A row or a finding about a site has Allow site and Block site in its menu |
| Health | The [checks](doctor-checks.md) as they last ran |
| Configuration | The [config editor](config-editor.md), with backup and restore |
| Connections | Whether WhatsApp, Google and other services are set up. Google's card has the callback address and the allowed access. It does not test the credentials |
| Languages | [Translations](languages.md) |
| Browsers | Running browsers of users. View shows and controls one, after the admin gives their password or a mailed code. "View only" takes no input. It closes after an hour, or when the admin's rights change. [A proxy of your own](../how-to/operate/set-up-ingress-and-tls.md#behind-a-reverse-proxy) has to pass WebSockets |
| Logs | The service's log and those of tasks, which hold parts of requests and answers. The arrow beside a task number opens [the task](#one-task) |

"Last active" in the list of users counts only what they did themselves, not their jobs and briefings. A cost is shown only where money was charged.

### One task

The page of one task shows the user it ran for, what started it, its times and its model, each step it took, and its answer. It is read-only, and opens from the arrow beside a task number in Logs or from a task number in Network access.

| Not shown | Why |
|---|---|
| The question a task asks its user for approval, and an answer that can quote it | It is the user's. The page says only that approval was asked for |
| Notes the user sent while it ran | They are the user's |
| The steps and output of a job that runs a command | No steps are recorded, and the output is the user's |
| A task in a group's room | Only to admins outside the group |
| A task that ended more than `[scheduler] task_retention_days` ago | It is deleted, unless [a finding keeps it](sandbox.md#findings) |

### A transcript

What one task did and read, opened from a finding in Network access. It shows the finding, what the task was asked, and each thing the model wrote, each tool it used and what came back. Text over 20 lines is folded. Everything is plain text, and no address in it can be clicked. Where a task left several copies, as after a retry, the newest opens first.

| Not shown | Why |
|---|---|
| The prompt around the request | It holds the user's memory and earlier messages |
| A summary the model made of a long run | It can repeat that prompt |
| Notes the user sent while it ran, and commands that ask the user something, with what came back | They are the user's |
| All of the model's words, where the task asked its user something | The question is among them |
| A task in a group's room | Only to admins outside the group |

An admin sees all but the first of these for a task of their own.

### The model review

A card in Network access, shown when [the scheduled review](sandbox.md#the-scheduled-review) is on or has made a report. It has the days that had traffic and the figures for them. With several reports, a list in its head opens an earlier one, up to 12.

| It says | Meaning |
|---|---|
| Running | The model is being asked. The figures are there already |
| Failed | The model could not be reached, its answer could not be read, or the review was cut off. Istota tries again after a day |
| Off | No more reviews are made, and the earlier reports stay |
| No longer recorded, though in use before | Ways out with nothing recorded in these days |

What the model wrote is not in the card. It is in the details of the finding it is about, under "Comment by the model", with the name of the model and the date. A finding has the newest comment only.

## Users

Admin > Users has a row for each user, with a badge beside the name where one applies. On a narrow screen the last sign-in is left out.

| Badge | Meaning |
|---|---|
| Admin | The user is on the list of admins |
| Delegated | Nobody signs in to read this [account](messaging/email.md#accounts-nobody-reads). Point at the badge to see who it answers to |
| Unattended | The same, but nobody is left who could answer, such as when the group was archived. Point at the badge for the reason, and choose somebody under "Answers to" in the user's settings |

## A user's settings

Admin > Users > Edit settings. [How to manage users](../how-to/operate/manage-users.md) shows its use.

| Part | Contents |
|---|---|
| Identity | Display name, full name, timezone. Whether they are an admin, to read only |
| Login | The login address. "Change login email" saves it, apart from the rest, and asks for the admin's own password or a mailed code. "Send invitation" mails the user a link. "Also add to email addresses" lists it for mail to the bot as well |
| Email | Addresses, trusted and quiet senders, and whether outgoing mail waits for approval. "Deployment default" follows [`outbound_approval_default`](configuration/messaging.md#email). A level below `outbound_approval_floor` is refused. Whether the bot [answers people they do not know](messaging/email.md#answering-people-the-user-does-not-know), the model for mail, and the [skills that other people's mail may reach](messaging/email.md#what-somebody-elses-mail-can-reach) |
| Answers to | For a [mailbox nobody reads](messaging/email.md#accounts-nobody-reads): the person or group who gets its notes, alerts and questions, the room for notes about its mail, and whether its mail leaves from its own address. Locked for an admin |
| Phone | SMS and WhatsApp numbers, as `+` with country code, shown where that service is on, and the [skills that a text message may reach](messaging/sms.md#what-a-text-can-reach). "Reset identity" forgets the phone and keeps the number, for a user who moved it to a new phone |
| Access and limits | Whether the bot may [write code](skills.md#repositories) for them, shown where `[developer]` is on; it is always on for an admin. Modules and skills to turn off, and how many tasks run at once (empty for the server's value) |
| Channels | Rooms for logs and alerts, to read only |

- All changed fields are saved, or none.
- **Changing the login address ends all of the user's sessions,** Nextcloud's too, and makes earlier invitation and reset links useless. The old address gets a mail about it, where mail is set up.
- An admin who has no login address of their own cannot set one here, for themselves or others. The operator does it with [`istota auth add`](cli/istota.md#web-login-identities).
- Changing a WhatsApp number that is in use forgets the enrolled phone and any opt-out.
- Taking away the right to write code stops the tasks the user has running. Their repositories stay on the server.
- An address or number that belongs to another user is refused. `istota doctor --only users.email_address_uniqueness` lists older duplicates.
- A field marked "Set by deployment" was set with `istota user ensure --managed`. `istota user ensure --name <id> --seed` makes it editable again.
- The user is told that an admin changed their addresses, numbers or login. The message names the fields, not the values.
- Changes work within seconds, without a restart.

## On a home screen

The web app can be added to the home screen of a phone, with its icon and in the theme you chose. On Android it stays upright, and the icon's menu has New note. It needs a connection to open.

## Used by

- [How to set up sign-in](../how-to/operate/set-up-sign-in.md)
- [How to connect the iPhone app](../how-to/connect/connect-the-iphone-app.md)
- [How to use web chat](../how-to/chat/use-web-chat.md)
