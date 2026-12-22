# Writing documentation

The documentation follows [Diátaxis](https://diataxis.fr/): every page is a tutorial, a how-to guide, reference or explanation, and never two of them. This page has the rules for each type, where a page goes, how to move one, and how to build the site.

The older pages are still being sorted. Until that is done, some directories hold pages organised by feature. In `tests/test_docs_structure.py`, `PAGES_BEFORE_THE_RESTRUCTURE` lists the pages there were and `SORTED` the ones that are done. A new page follows the rules below from the start, whatever its neighbours look like.

## Which type a passage is

Ask two questions. Does it direct action, or describe something? Does it serve someone who is learning, or someone who is working?

| | Serves study | Serves work |
| --- | --- | --- |
| Directs action | Tutorial ("Can you teach me to…?") | How-to guide ("How do I…?") |
| Describes | Explanation ("Why…?") | Reference ("What is…?") |

Ask them of a passage, not only of a page. A settings row with a paragraph of reasoning does two jobs: the fact belongs in the row, and the reasoning belongs in an explanation page, or nowhere.

## Where a page goes

The top-level directory is the type.

| Directory | Holds |
| --- | --- |
| `tutorials/` | Lessons |
| `how-to/install/` | Getting a running system, or moving one |
| `how-to/operate/` | Keeping it running: updating, backing up, recovering, configuring |
| `how-to/connect/` | Accounts, services, message channels and credentials |
| `how-to/chat/` | Rooms, sharing, asking and answering |
| `how-to/automate/` | Briefings, jobs, assignments and checks |
| `how-to/records/` | Money, health, location, feeds, files and memory |
| `how-to/extend/` | Skills, plugins and the persona |
| `reference/configuration/` | `config.toml`, one page per group of tables |
| `reference/cli/` | One page per program |
| `reference/files/` | `CRON.md`, `HEARTBEAT.md`, `TASKS.md` and the workspace layout |
| `reference/modules/` | What each module stores and accepts |
| `reference/messaging/` | Limits, states and routing for each channel |
| `reference/protocols/` | Private push and mobile pairing |
| `reference/` | Everything else to look up |
| `explanation/` | Reasons, trade-offs and background |
| `development/` | Pages for people changing Istota's code, with `internals/` for how the code works |
| `agents/` | How-to guides written for a coding agent, fetched as raw markdown |

Create a directory with its first real page. Do not add a placeholder page or an empty sidebar category.

`development/` is for contributors only. Its pages follow the same type rules, but their titles are free. A plugin author is an operator or user who writes code and does not need the source tree, so plugin guides go in `how-to/extend/`.

## What each type must be

### Tutorial

A lesson with a guaranteed good ending.

- The title names what the reader makes: "Build your first morning briefing".
- Open with what we will build and what is needed first. Do not write "In this tutorial you will learn".
- Use the first person plural and the imperative: "We will…", "Now open…".
- Give each step a visible result, and say what to expect. Where a model writes the reply, say what must be true of it ("the reply names a time tomorrow"). Never quote it as exact text.
- Offer no options or alternatives. Explain in one sentence at most, with a link.
- Make it repeatable from the start without cleanup, or say how to clean up. Use made-up data that the page supplies.

### How-to guide

Directions for someone who knows what they want.

- The title is "How to" plus a verb and its object: "How to recover a lost installation". The front matter `sidebar_label` drops the "How to".
- The first line is "This guide shows you how to…". Prerequisites follow, if there are any.
- Use numbered steps, or conditional imperatives ("If the mailbox is on Gmail, …"). Branch where real situations differ.
- End when the job is done, with how to check that it worked.
- Leave out teaching, history and full lists of options. Link to reference for options and to explanation for reasons. A warning the reader needs to act safely stays, in one or two sentences.

### Reference

Facts to look up.

- The title is the name of the thing: "`[whatsapp]` settings", "`istota-stack`".
- The structure follows the product. Configuration pages follow the TOML tables, CLI pages follow the command tree, and entries on one page all have the same shape.
- State what is: name, type, default, range, effect and errors. Short usage examples are fine. Leave out reasons and steps.
- Constraints and warnings belong here, stated as facts.

### Explanation

Something to read away from the keyboard.

- The title starts with "About": "About shared rooms and whose reach a turn runs with".
- Cover context, reasons, trade-offs, rejected alternatives and accepted risks. Opinion is allowed.
- Keep to one topic that answers one "why". Leave out steps and settings tables.

## On every page

Outside `development/`, do not write issue numbers, merge requests, spec names, test names or source paths. Where a test backs a security claim, the claim stays in the explanation page and the contributor page names the test. A source path is fine in two cases: a file the reader is told to open or run, and a protocol page's pointer to its test vectors.

Link between types, and do not repeat what the other page says:

- A how-to guide ends with up to three links under `## Related`.
- A reference page links the guides that use it.
- An explanation page links the reference for the facts it discusses.

A page of more than about 3,000 words that is not reference probably still does more than one job. Split it.

## Add a page

1. Choose the type and the directory from the tables above.
2. Write the page as `.md`. That is CommonMark here, not MDX, so `{BOT_NAME}` and `<your-token>` are ordinary text. A page that needs JSX takes the `.mdx` extension.
3. List it in `docs-site/sidebars.ts`. The order there is chosen by hand, and Docusaurus publishes an unlisted page without saying so.
4. [Record its address](#record-new-addresses), then run the checks under [Build and check the site](#build-and-check-the-site).

## Record new addresses

`docs-site/published-urls.json` holds every page and `##` section the site has ever published, and the checks read it to prove that each still resolves. It only grows. The site build fails when it has a page or section that the file lacks, so after adding either, run:

```bash
npm --prefix docs-site run build                  # Fails, naming what is not recorded
node docs-site/scripts/check-moved.mjs --record   # Adds it from the build
```

Commit `published-urls.json` together with `published-urls.sha256`, the digest `--record` leaves beside it. Do not edit either by hand: an entry taken out would let an address die with nothing to report it, and the digest is how the checks notice. The test suite also compares the file with the one on `main` where your branch started.

An address that is only on your branch has not been published. To drop one, for example after renaming a heading you added, restore both files from the commit your branch started from, build, and run `--record` again. If the two files conflict in a merge, take both from `main` and do the same.

## Move, split or merge a page

Installed releases link to the site, so an old address has to keep working for good.

1. Use `git mv` for the page that keeps most of the text, so its history follows. Sort the rest into the other pages, one passage at a time.
2. If the same fact is already stated elsewhere, keep it in the reference page and link to it. Drop history, unless a reader who upgrades today still has to act on it.
3. Record the move in `docs-site/moved-pages.json`:

    ```json
    {
      "from": "/old/page",
      "to": "/how-to/operate/new-page",
      "anchors": {
        "a-section-that-went-elsewhere": "/reference/other-page#its-new-heading"
      }
    }
    ```

    `to` is a page that exists, never another moved page. `anchors` has an entry for each `##` section that is not on the `to` page under its old id. If the section was deleted, point its entry at the page that now covers the topic, without a hash.

4. If the page stays where it is but loses a section, add an entry with `from` equal to `to`. It adds no page redirect and only carries `anchors`.
5. If the `to` of an existing entry, or the target of one of its `anchors`, has moved, change it to the new address.

    Two old pages can share a `to`. If both had a section of the same name, the browser cannot tell which one a reader came from, so give both entries the same `anchors` target for it. That target can be the section of that name on the new page, if it holds what both had. If the sections went to different places, give the two pages different `to` pages.
6. Update `docs-site/sidebars.ts`, add the old page to `SORTED` in `tests/test_docs_structure.py` (also when it keeps its path), and change every mention of the old path in the tree. The structure test lists each mention of a full `docs/….md` path. Search by hand for mentions of a directory, such as `docs/deployment/`, and for site addresses in `web/`.
7. Run `scripts/docs-lost-tokens.py <commit>` with the commit you started from. It lists every setting, flag, path and command that was in the docs then and is not now. Restore each one or be able to say why it went.
8. [Record the new addresses](#record-new-addresses). They are kept alive from then on, as the old ones are.

If your branch changed a page that has since been split, git reports a conflict or a deleted file. Look the old page up in `moved-pages.json` to see where its sections went, then put your new text in the page of its type. Do not bring the old file back.

## Build and check the site

The site is [Docusaurus](https://docusaurus.io/), in `docs-site/`. The markdown is at the repository root in `docs/`.

```bash
npm --prefix docs-site ci
npm --prefix docs-site start      # Local preview at http://localhost:3000/docs/
npm --prefix docs-site run build  # Static site to docs-site/build/
uv run pytest tests/test_docs_structure.py tests/test_docs_inventories.py -q --no-header
```

The preview does not serve whole-page redirects. To try one, build and then run `npm --prefix docs-site run serve`.

The build fails on a relative link or heading anchor that does not resolve, and on a redirect to a page that does not exist. It then runs `docs-site/scripts/check-moved.mjs`, which prints each published section that no longer resolves and each new one that is not recorded.

`tests/test_docs_structure.py` checks the directories, titles, sidebar, moved pages and issue numbers, and that every `docs/` path named elsewhere in the tree exists. `tests/test_docs_inventories.py` compares the reference pages with the code. For the pages of `reference/configuration/` that is every key, under its own table, and every default. For `reference/cli/` it is every command and option of `istota`, in the section that the Commands table links, and every verb in the usage text of the two `istota-stack` scripts. `reference/commands.md` and `reference/doctor-checks.md` are held to their registries. Tables of other pages are held too, such as the Google scopes, the commands of the arr apps and who may use them, and the states and refusals of a purchase.
