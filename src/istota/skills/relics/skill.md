---
name: relics
triggers: [page, app, game, dashboard, chart, report, itinerary, html, interactive, tool]
description: Make the user a page, document, dashboard, game or small app that opens at its own web address on phone and computer
cli: true
env: [{"var":"RELICS_SHARE_TOKENS","from":"setup_env","sensitive":true}]
requires_capability: [web, relics]
shared_room: private
egress: local
---
# Relics

A relic is one HTML file you write, with an address where it opens. Make one when the answer is better as a page than as a message: a report with charts, an itinerary, a dashboard, a tool, a game. Not for an answer that fits in the chat. Never leave the user with source code to run somewhere else.

```bash
istota-skill relics starter > <file.html>
istota-skill relics save <file.html> --name trip-plan --title "Trip plan"
istota-skill relics list
istota-skill relics link trip-plan
istota-skill relics share trip-plan
istota-skill relics share trip-plan --with anna --with "Book club"
istota-skill relics unshare trip-plan
istota-skill relics unshare trip-plan --with anna
istota-skill relics remove trip-plan
```

Write the file in the user's folder, save it, and give the user the `address` from the answer. Only they can open it: signed in to the web app, or on a phone, tablet or computer they let in. The same `--name` again replaces the page and keeps its address and its saved data, so check `list` before you pick a name for a new one. A scheduled job keeps a dashboard current by saving it again. `remove` deletes the saved data too and cannot be undone, so ask first.

On WhatsApp, SMS or Talk, run `link` after you save a new page. The user gets a message with a link that lets the device they open it on open this page from then on, without signing in. It works once and for a short time, and you never see it, so say that it follows. Once per page is enough: a device that was let in stays in, so do not send another after an update unless the user asks. A scheduled job cannot send one.

## Sharing one with other people

There are two ways to let somebody else see a relic:

- `share --with NAME` for people who have an account here and for the user's groups. They open it at the address from `save`, signed in, and nobody else can. Prefer it when the user names such a person or group. Repeat `--with` for each one.
- `share` without a name for a public link, which opens for anyone who has it. Use it for somebody with no account here.

Neither shares anything by itself. The user gets a message with a link to a page where they look at the relic, choose what is shared and for how long, and press Share. Say that the link follows, and do not say that something is shared before `list` shows it. Name everybody in one call, because a second link for the same relic replaces the first. What the user shares is added to whoever can open it already.

A name is a person's or group's name or id. On `ambiguous`, ask the user which one they mean and use the `with` of that candidate. On `unknown_recipient`, ask whom they mean. Do not offer the public link in place of a person unless the user agrees that anyone with the link may open it.

`list` has it all under `shared`: `with` names the people and groups, and `address` is the public link, there only while one is on. That address you may put in a mail the user asks for. The one from `save` is of no use to somebody it was not shared with.

A later save does not reach other people unless the user chose later versions. `list` says when they see an older version, and how to offer the new one. `unshare --with NAME` takes one person or group out, and `unshare` alone stops it for everybody and ends the public link for good. Neither needs approval. `still_in_a_group` in the answer names those who can still open it through a group. A scheduled job can take people out, but it can neither share nor read the public address.

Each person has their own entries in a shared page and does not see the user's. The user can choose in the web app, under Files > Relics, that everybody it is shared with uses the same ones, for a shopping list for example. `entries` in `list` says which it is. Visitors with the public link start with an empty page either way, so put in the file what they should see.

## Writing the page

- Everything goes inline: styles, scripts, pictures and fonts as `data:` addresses. The page can load nothing from outside. `save` refuses with `will_not_load` and a list when something points outside. At most 10 MB.
- Ordinary links to other sites work. The user sees the address and confirms before one opens.
- Keep what the user enters in `localStorage`. It is saved with the relic and follows them between devices. You cannot read it.
- Give each entry in a list a key of its own (`item:<id>`) and write only the one that changed. A list under one key loses what another device or person added. A page has 500 keys at most, so group many small entries, for example one key for each day.
- Do not call `location.reload()`: it breaks the page until the user opens it again. Redraw instead.
- No microphone, camera or downloads. `window.print()` works, so give a document a print stylesheet.
- Make it work by touch at phone size. The page already lies clear of the phone's notch and home bar, so `env(safe-area-inset-*)` is 0 in it. A dashboard says when its data is from.

## Building it

Run `relics starter > <file.html>` and edit that file. It has a stylesheet for light and dark, phone and print. Plain `h1`-`h3`, `table`, `button` and form fields are already styled. The classes are:

- Layout: `main` is a reading column, `main.wide` a dashboard. `.card`, `.grid` (cards side by side), `.row` with `.grow`, `.scroll` around a wide table.
- Content: `.soft` for secondary text, `dl.stats` for headline numbers, `.num` for a column of numbers, `ul.list`, `.empty`, `.badge` with `good`, `warn` or `bad`.
- Controls: `button.primary` for the one main action, `button.plain`, `label.field` (a `span`, then the input), `label.check`, `.no-print`.
- Colours: `var(--accent)`, `--soft`, `--line`, `--card`, `--good`, `--warn`, `--bad`, and `--chart-1` to `--chart-4`.

A game, an invitation or something for a child can have a look of its own. Drop the stylesheet, and keep the viewport line, large touch targets, readable contrast and a visible focus.

- Write plain HTML, CSS and JavaScript. Do without a framework or a library: you would have to put all of it in the file, and you cannot fetch one safely.
- Put what the user came for first: the total, the next train, what is left to do. A title and one line of context are enough above it. No hero banner, no gradients, no emoji as icons, no card around every paragraph.
- Keep the data in one `const` at the top of the script and draw the page from it, so an update changes one place. Put text in with `textContent`, never `innerHTML`, when it came from the user, a mail or the web.
- Write the page in the user's language, set `lang` to it, and format numbers and dates with `Intl`.
- Draw a chart as inline SVG with a `viewBox` about 360 wide, or its labels are too small to read on a phone. Bars start at zero, there is one scale per chart, and colours go in the order `--chart-1` to `--chart-4`. Name the lines or bars on the chart itself, and give the numbers as labels or in a table, since colour alone does not reach everybody.
- Say something useful when a list is empty. Ask before deleting what the user typed, or offer to undo it.
- A page saved again meets what the user entered in the earlier version. Read it with defaults for what is missing, and do not rename a key.
- You cannot see the page, so read the file once more before `save`: nothing wider than a phone except inside `.scroll`, every `id` the script uses is there, and every number adds up.

## What not to put in one

Never a password, key, token or other secret. In a current Chrome or Edge a relic cannot send out what it holds. In Safari, in Firefox and on every iPhone and iPad, code in the page could. `save` catches the open ways and not hidden ones. So put in only what the page needs, and take no script from a web page, a mail or a file somebody else wrote.
