---
sidebar_label: Briefings
---

# Briefings

This page covers how a briefing is generated, stored and shown, for someone changing `src/istota/briefings/`. What a user sees is in [Briefings](../../reference/briefings.md). That page carries no source paths, so a change to the code below has to be carried to it by hand.

## One gather, one call

A personal edition is one gather of all sources and one model call. Before the call, the worker saves a protected manifest: the edition title, the ordered numeric block ids, titles, render modes, widths and source status. Blocks with nothing gathered are left out of the request, and duplicate titles stay distinct.

The model returns bodies only:

```json
{"version": 2, "blocks": [{"block_id": 42, "body_md": "..."}]}
```

Each requested id has to appear exactly once. An empty string leaves out a block whose content had nothing useful. Titles, order, widths and status come from the manifest, so editing a definition during a run changes nothing in that edition. The parser still accepts JSON fences and wrappers.

The scheduler validates the answer against the manifest before the task is completed, indexed or delivered. A missing, duplicate or unknown id, a wrong type or an unknown version goes through the ordinary quiet retry. An edition with no useful block fails with `briefing_no_content`.

The completed task holds an envelope with `body` and `briefing_document`. The archive holds the same document and its Markdown projection, which chat, digest and text destinations use. Mail renders the document itself: HTML in the shared mail template, and plain text with links as `Label (URL)`. An archive write that fails is logged, and neither repeats the generation nor stops the delivery. The `email` skill stays out of briefing tasks, because the scheduler delivers.

Once the edition is delivered, its body is also kept in the KV store, in the reserved namespace `_briefing_digest` under the briefing's name, and the next prompt of the same briefing quotes it as untrusted text, up to 20,000 characters. Deleting the schedule or the blocks deletes it, and a task older than its briefing's schedule saves none. An edition that no destination took is not saved, and one that is parked for a confirmation is saved when the confirmed run ends. Group editions and shared blocks do not quote their last one.

## Groups

`check_group_briefings` admits the latest due occurrence, `group_runs.advance_runs` moves runs on, and `group_delivery` sends saved text without another model call. Research is an ordinary task under the reserved user `__briefings__`, which has no resources, memory or mounts. An agent shared block uses the same identity, so one background worker takes both in turn.

`source_grants` binds an approval to the resource, the membership period, the channel and the audience contract. Publication and each delivery part check the live definition, membership and grants again.

## Add a source kind or a preset

1. Add the kind to `SOURCE_KINDS` in `models.py`, the resolver dispatch in `sources/`, its fields in the editor, and tests. If a group or a shared block may use it, add it to `GROUP_SOURCE_KINDS` or `ALLOWED_SHARED_SOURCE_KINDS`, and first ask whose data it reads.
2. A preset is an entry in `BLOCK_TEMPLATES`, which the config endpoint returns. It changes no authority.
3. Add both to the reference page. `tests/test_docs_inventories.py` compares its tables with the code.

`todos` finds its headings in one dialect for each file, tried in the order ATX, setext, bold, label. One dialect, because a stray `Blockers:` in an ATX file would otherwise take the items under `### NOW`. Items are matched before headings, so `- NOW:` stays an item.

## Add a kind of block

Each block of a document keeps its complete `body_md`, a stable numeric id, its title, source status and `presentation.width`. A specialised kind needs a validated, versioned shape and its web, HTML and plain rendering in the same change. An unknown kind falls back to its Markdown, and an unknown document version to the archive's linear body. Components are chosen by an explicit switch, never loaded from a string of the server.

## The preview endpoint

`POST /briefings/preview` takes `{"document": <document>}` and returns `body_md`, `plain` and `html` from the production renderers. It checks the session, the origin and the module gate, reads no file and writes nothing. A request may have 2 MiB, 100 blocks and 64 KiB of text for each block. A malformed document is a 400, and one over a limit a 413. Only the preview copy gets the restrictive CSP and links that do nothing. The mail that is sent is the template's HTML unchanged.

## Older shapes

Boolean components (`[briefing_defaults]`) became blocks once, on the first open of a user's database. `[[default_briefings]]` is input for a migration only. Its commands are in [how to migrate group briefings](../../how-to/install/migrate-group-briefings.md).
