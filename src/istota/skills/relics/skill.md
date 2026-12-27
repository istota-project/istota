---
name: relics
triggers: [page, app, game, dashboard, chart, report, itinerary, html, interactive, tool]
description: Make the user a page, document, dashboard, game or small app that opens at its own web address on phone and computer
cli: true
requires_capability: [web, relics]
shared_room: private
egress: local
---
# Relics

A relic is one HTML file you write, with an address where it opens. Make one when the answer is better as a page than as a message: a report with charts, an itinerary, a dashboard, a tool, a game. Not for an answer that fits in the chat. Never leave the user with source code to run somewhere else.

```bash
istota-skill relics save <file.html> --name trip-plan --title "Trip plan"
istota-skill relics list
istota-skill relics link trip-plan
istota-skill relics remove trip-plan
```

Write the file in the user's folder, save it, and give the user the `address` from the answer. Only they can open it: signed in to the web app, or on a phone, tablet or computer they let in. The same `--name` again replaces the page and keeps its address and its saved data, so check `list` before you pick a name for a new one. A scheduled job keeps a dashboard current by saving it again. `remove` deletes the saved data too and cannot be undone, so ask first.

On WhatsApp, SMS or Talk, run `link` after you save a new page. The user gets a message with a link that lets the device they open it on open this page from then on, without signing in. It works once and for a short time, and you never see it, so say that it follows. Once per page is enough: a device that was let in stays in, so do not send another after an update unless the user asks. A scheduled job cannot send one.

## Writing the page

- Everything goes inline: styles, scripts, pictures and fonts as `data:` addresses. The page can load nothing from outside. `save` refuses with `will_not_load` and a list when something points outside. At most 10 MB.
- Ordinary links to other sites work. The user sees the address and confirms before one opens.
- Keep what the user enters in `localStorage`. It is saved with the relic and follows them between devices. You cannot read it.
- Do not call `location.reload()`: it breaks the page until the user opens it again. Redraw instead.
- No microphone, camera or downloads. `window.print()` works, so give a document a print stylesheet.
- Make it work by touch at phone size, inside the safe-area insets. A dashboard says when its data is from.

## What not to put in one

Never a password, key, token or other secret. In a current Chrome or Edge a relic cannot send out what it holds. In Safari, in Firefox and on every iPhone and iPad, code in the page could. `save` catches the open ways and not hidden ones. So put in only what the page needs, and take no script from a web page, a mail or a file somebody else wrote.
