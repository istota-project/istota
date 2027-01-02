---
paths:
  - "src/istota/reading/**"
  - "src/istota/lib/html_clean.py"
  - "src/istota/webui/reading_routes.py"
  - "web/src/lib/reading/**"
  - "web/src/lib/components/reading/**"
  - "web/src/lib/components/settings/ReadingCard.svelte"
  - "web/src/lib/components/briefings/briefingText.css"
  - "web/src/lib/styles/reading.css"
  - "web/vite-mock-reading.ts"
  - "web/src/reading-preview/**"
  - "scripts/reading_preview.py"
  - "tests/test_reading_*.py"
  - "tests/test_web_reading_prefs.py"
---

# The reading engine

Somebody else's HTML, or a mail's plain text, as something the web UI shows in one look. `src/istota/reading/` makes it, `ReadingBody.svelte` draws it, and one set of preferences applies to it. Feeds use it today. It is written for mail as well: the `LETTER` profile, the Text view, folded quotes, blocked pictures and the Original have no caller in the app yet, only the mock dev server and `scripts/reading_preview.py`.

| Module | Holds |
|---|---|
| `render.py` | `render(Body, Options) -> Reading`, the one way in |
| `profiles.py` | `POST`, `NEWSLETTER`, `LETTER`: the rules that help one kind of body and would take content out of another |
| `clean.py`, `blocks.py`, `publishers/` | The structure: what is hidden, a tracking pixel, layout, or a publisher's own part (the publishers are in `feeds.md`) |
| `rows.py` | The short rows of a mail's layout tables, as a table or a line |
| `plain.py` | A letter's plain text: quotes, links, `format=flowed`, aligned text |
| `quotes.py`, `folding.py` | Where the quoted history starts, in text and in an HTML tree |
| `text_view.py` | A sanitized body as one column of words |
| `sanitize.py` | The allowlist every body ends in, over `lib/html_clean.py` (`leaf-modules.md`) |
| `original.py`, `css.py` | A mail as its sender designed it, and the sender's CSS without addresses |

## One engine, one way in

- **One engine with profiles, not a cleaner for each module.** The same newsletters arrive in a feed and in a mailbox, and two cleaners would drift. A new difference between kinds of bodies is a field of `Profile`, not an `if` on who calls. A new publisher is a module in `publishers/`.
- **`render` is the only function a caller needs**, with `original_document` and `sanitize_html`. It ends in the sanitizer on every path and does not raise. HTML that cannot be read gives the plain part with `fell_back`, and without one the words. A `POST` has no plain part, so it is sanitized uncleaned and `fell_back` stays false.
- **The cleaner decides nothing about safety.** What needs `style`, `width` or `height` is decided there, because the sanitizer keeps none of them. It may be wrong about layout and the result is still safe.
- **Every pass is linear**, over hostile input of up to 2 MiB, and there are no CSS selectors. `clean.py`'s docstring has the rules, and `test_reading_clean.py` the time bounds. `is_tangled` turns markup that `nh3` would take quadratic time over into text.
- **The package imports `istota.lib` and itself alone** (`test_package_layout.py`). `nh3` and `bs4` come with the `feeds` extra, and `transport/email/threads.py` is core code that imports `quotes.py`. So only `clean.py` and `folding.py` import `bs4` at the top, `render.py` and `original.py` import `clean` inside a function, and a subprocess test blocks both packages. Without them `render` gives escaped text, and `original_document` raises `OriginalUnavailable`.
- **Pass the subject.** Outlook writes the same header over a reply and a forward, and only the subject tells them apart. Without it a forward is folded away like a reply's history.

## Tables in mail

Mail is laid out in tables, and a table of data looks like one of them: a receipt has a table for each row and another for each value. So `clean.py` keeps a table only when it is one for certain, and `rows.py` finds the others by what they show. Posts keep the older rule, in which a `<th>` or two rows by two columns are enough.

- **A table that holds another one is layout**, whatever its cells are. Google's alerts are made of `<th>`, and as a table they were boxes in boxes with every word bold.
- **A row whose cells are short is kept together.** Rows that follow each other with only gaps and table edges between them become one `<table>`, without the columns that are empty in all of them. One row alone becomes a line with a dot between its cells. A picture, a list, a heading or more than a few words in a cell makes the row blocks again.
- **The marks are `str` subclasses in the list `clean.py` writes** (`Row`, `RowOfOne`, `EmptyCell`), read after the publishers' modules had it, so a part they took out does not come back. Only a row with two filled cells starts a read, which keeps it linear.
- **A cell with 8 px or more of padding above or below is a paragraph.** The other cells stay lines, as those of a signature are.
- **One blank line at most, and none beside a block that has a margin** (`_with_single_gaps`), whether spacer rows, empty blocks or `<br>` made it. Posts are not touched.
- In the Text view the rows of a table are the lines of one paragraph.

## Posts keep their identity

An RSS item without a guid is identified by a hash of its text. **That hash is made from the sanitized and uncleaned body** (`poller._content_guid`), or a change to the cleaning would give every such item still in its feed a new identity, and it would arrive again as unread. `FetchedItem.legacy_text` carries the same uncleaned text, because `_rekey_legacy_rows` compares it with rows stored under their title. Only the stored text is the cleaned one. The test pins a guid made before the cleaning existed.

A stored post is sanitized again when it is served, not cleaned again. An RSS or Are.na entry still in its feed is rewritten by the next poll. A mail is read once.

## Quoted history

`quotes.py` is the one copy of the patterns. `threads.new_text` and `split_new_text` are calls into it, so a pattern added for the fold also changes what the mail poller reads as new text, and with that `outbound/origin.py`, `transport/email/answers.py` and `rooms/private_replies.py`. Run their tests with it.

- **English, German, French, Polish, Spanish and Italian attribution lines are known.** In the last three a line counts only with a digit or an email address, since "Il medico ha scritto:" is an ordinary sentence and everything under a match is cut. Gmail's Polish line has no first word of its own, so it must open with the day or the date, or hold an address.
- **A letter's blank lines are kept, as `<div><br></div>`.** People type mail as `div` lines with a blank one between paragraphs (Gmail, Apple Mail), or as Outlook paragraphs without a margin, which become `div` lines when one of them is blank. The Text view joins such lines with `<br>` and starts a paragraph at a blank one or at the edge of a group. Posts and newsletters lose every empty block (`Profile.keep_lines`).
- **A mail's link with no site loses its tag and keeps its words** (`Profile.drop_relative_links`, newsletters and letters), since it could only point into our own app. One to a place in the text (`#note-1`) stays: `lib/feeds/footnotes.ts` pairs footnotes by it.
- **An end tag that was left out does not nest what follows.** `html.parser` puts the second of `<p>a<p>b` inside the first, so one hidden paragraph would hide the rest of the post. `_Parser` closes the innermost element as a browser does, but never through an open link or emphasis.
- **Only trailing history is folded.** A quote with the sender's words under it is an inline reply and stays. A signature under the quote does not count as words.
- **A forward is never folded**, and nor is anything when no words or pictures would be left above. Hiding too little costs a scroll. Hiding the message loses it.
- Both halves are sanitized on their own, so each is well formed.

## Pictures

`Options.image_url` decides each picture: an address below `/istota/api/`, or `None` to block it. **Without one the pictures keep their remote addresses**, as feeds want, so a mail caller has to pass a callback.

- **The answer is checked in `map_images`** and everything else counts as blocked, since nothing downstream checks an address that a filter wrote. Keep that check as it is. `scripts/reading_preview.py` needs remote addresses, so it has the engine write a placeholder with a random token and puts the real address in afterwards.
- A blocked picture is an `<img>` with its `alt` and no `src`. **Without a letter in its `alt` it goes**, with the link and the blocks that held nothing else (`map_pictures`), since an empty box tells a reader nothing. It still counts. `blocked_images` counts the pictures the callback was asked about and gave no address for. The Text view has no pictures and never asks.
- `ReadingBody` draws boxes for them only with `blockedPictures`, because an old feed post can hold an `<img>` that never had an address.

## The Original

The sender's styles are kept, so it is never part of a page. It is a document of its own in an `<iframe sandbox>`, from a route of the caller's that sends `original_csp`. Two layers, and each has to hold alone:

1. **What is written.** `clean_html` with a wider allowlist and no script, form, frame, `link` or `meta`, and `css.without_addresses` over every `<style>` and `style`. That reads CSS tokens and removes `@import`, `@font-face`, `@namespace` and every function that loads, wherever they stand, so it need not know which property a browser accepts. Embedded PNG, JPEG, GIF and WebP stay. Nothing is taken out without something in its place, or the parts on both sides could join into a new name.
2. **The policy and the sandbox.** No scripts, and pictures only from the address the caller names. `original_csp` takes one address below `/istota/api/` and refuses `'self'`: if an address did get through the CSS, it could send a request with the user's cookies to whatever that allows. Name a path as narrow as possible, with no route under it that changes anything or redirects.

- **Never `allow-scripts`.** The frame has `allow-same-origin`, so that the page can read its height, and with both it could take its own sandbox off.
- `ORIGINAL_SANDBOX` is in `original.py` and in `web/src/lib/reading/original.ts`. A browser applies both the attribute and the policy, so a word that only one of them has is lost without a sign. `test_reading_original.py` holds them equal.
- A policy in a `<meta>` ignores `frame-ancestors` and `sandbox`, and holds only for what follows it. So a `srcdoc` needs the attribute, and the `<meta>` first in the head.
- A background picture is never shown, and a tracking pixel counts as a blocked picture.
- `ReadingOriginal.svelte` measures at 150 px and never because the height changed, or a mail as high as its window would grow with each measurement.

To check a change here in a browser, have a control page where the same hostile fixture runs without either layer. Requests that do not show up prove nothing until they have shown up there.

## The reading preferences

Font, size, line spacing and column width, one row per user in `reading_prefs`, no row for the defaults. `webui/reading_routes.py` has the lists (`CHOICES`, `DEFAULTS`) and `GET` and `PUT /settings/reading`; `/me` carries the record, so the first paint is right. `test_web_reading_prefs.py` holds the TypeScript type and defaults to the lists.

**They reach the page as four custom properties on the document root, and a default is no property.** `preferences.svelte.ts` alone sets them. Each reader has a fallback that is the look it had before, so an unset preference changes nothing.

| Property | Value | Read by |
|---|---|---|
| `--reading-font` | A font family | `reading.css`, `briefingText.css`, the reader's title |
| `--reading-size` | A factor without a unit, `1.2` for 120 % | The same |
| `--reading-leading` | A line height | `reading.css`, `briefingText.css` |
| `--reading-width` | A length, or `none` | The column a page puts the text in: the feed reader's `article`. Never the body, since the title and the lead picture are in that column too |

- **Every size in `reading.css` is a multiple of `--reading-scale`.** A rem size would stay where it is while the text grows past it.
- **`compact` ignores them all**, by setting the properties to `initial`. That is a grid card, which keeps its density. The list view shows whole posts and follows them.
- **Briefings follow font, size and spacing and not the width**, since an edition is a grid of cards. Their text is Istota's own `.markdown`, so they do not use `ReadingBody`. A preview in an editor takes `preview`, which unsets them. Briefing mails are not affected.
- "Text size" is another setting, for the whole app on one device. The size here is on top of it.

## Looking at it

- `/istota/mock/reading/` on the mock dev server shows the components, with bodies from the real engine.
- `uv run python scripts/reading_preview.py DIR OUT.html` shows a folder of `.eml` files, each in its three views. Nothing in the page loads without `--pictures`. It runs no script, so the theme is a radio button and the Original's frame has a fixed height. Real mail belongs to its owner: run it on invented mail, and leave a user's own folder to them.
