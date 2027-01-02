---
sidebar_label: Reading
---

# The reading engine

This page covers `src/istota/reading/`, which turns somebody else's HTML or plain text into something the web UI can show, and the component and preferences that show it. Feeds use it for every post. It can also render a mail from a person, which no page in the app does yet.

## Rendering a body

```python
from istota.reading.profiles import POST
from istota.reading.render import Body, Options, render

reading = render(Body(html, None), Options(POST))
reading.html       # Cleaned and sanitized
```

`render` is the one way in. It cleans by the profile, ends in the sanitizer, and does not raise. Input over 2 MiB, 50,000 elements or a depth of 200 is not cleaned.

| Profile | For | What it does beside the common cleaning |
|---|---|---|
| `POST` | RSS, Atom and Are.na | Splits text without markup into paragraphs. Keeps data tables and small pictures |
| `NEWSLETTER` | Mail to a list | Takes out unsubscribe links, the publisher's own parts, a heading that repeats the subject, the reader's address and small pictures |
| `LETTER` | Any other mail | Folds the quoted history at the end, reads quotes and links in plain text, and takes out no sentence and no web link |

For all three, hidden text and tracking pixels go, and so do empty blocks, except the blank lines of a letter, a link through a redirect leads to its target where the address names it, campaign parameters are dropped, and an emoji sent as a picture becomes the character.

In mail, a layout table becomes blocks. Rows of short cells in it, such as the labels and amounts of a receipt, become a table, and one such row alone becomes a line with dots between its cells.

| Field of `Options` | |
|---|---|
| `view` | `clean`, or `text`: one column of paragraphs, lists, quotes and links, with no pictures |
| `subject` | Needed to tell a mail forwarded with Outlook from a reply |
| `own_address`, `list_post` | For newsletters: the address to take out, and the `List-Post` header, which some publishers point at the web version |
| `image_url` | Asked about each picture. Answers with an address below `/istota/api/`, or `None` to block it. A blocked picture leaves its description, or nothing when it has none. Without `image_url`, pictures keep their own addresses |

| Field of `Reading` | |
|---|---|
| `html` | The body |
| `quoted_html` | The folded history, or empty |
| `text` | All words, before the cleaning |
| `blocked_images` | How many pictures `image_url` gave no address for, also those that left nothing |
| `fell_back` | The HTML could not be read, and the plain part is shown |

The packages it needs come with the `feeds` extra. Without them the result is escaped text.

## The Original

`original_document` in `original.py` gives a mail as its sender designed it, as a complete document. Serve it from a route of its own with the policy from `original_csp`, and show it with `ReadingOriginal.svelte`, which has the matching sandbox. It holds no script, form or frame, and its CSS names no address. The policy allows no script either, and pictures only from the address you name. Never add `allow-scripts` to the sandbox.

## Showing it

`ReadingBody.svelte` takes `html`, `quoted` and `view`. `compact` is for an excerpt on a card, and `blockedPictures` draws a box for each picture that was held back. The type is in `web/src/lib/styles/reading.css`, where every size grows with the [reading preferences](../../reference/web-interface.md#reading-preferences). Those are stored in `reading_prefs`, arrive with `/me`, and are set on the document root as `--reading-font`, `--reading-size`, `--reading-leading` and `--reading-width`.

## Look at real mails

`scripts/reading_preview.py` renders a folder of `.eml` files into one page, with Clean, Text and Original side by side. It needs the web app's packages (`npm ci` in `web/`).

```bash
uv run python scripts/reading_preview.py ~/mails ~/preview.html
```

The switch at the top changes the theme. Above each mail are its profile, whether quoted text was folded, and how many pictures were blocked. A file that cannot be read is named on the page, and the others are shown.

- Opening the page loads nothing. With `--pictures` your browser gets the remote pictures straight from the senders, who then see that the mail was opened. Pictures attached to a mail are shown only then, too.
- The page holds the mail. It is written for your user alone, and not inside a checkout of this repository. Delete it when you are done.
- The Original is in a frame of fixed height and scrolls by itself. In the app the frame is as high as the mail.

For the components with made-up mail, run the dev server with the mock API and open `/istota/mock/reading/`.

The reasons behind the rules are in `.claude/rules/reading.md`.
