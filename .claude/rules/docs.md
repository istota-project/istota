---
paths:
  - "docs/**"
  - "docs-site/**"
---

# Documentation: the page types and the checks

`docs/development/writing-documentation.md` is the authority: the four Diátaxis types and what each must be, where a page goes, and how to move, split or merge one. Read it before writing or moving a page. This file says only what the checks refuse.

`tests/test_docs_structure.py`, in the default suite. Each rule is a function over a root directory, with a failing example beside it:

- A page outside the allowed directories. `docs/index.md` is the one page that belongs to none.
- A page in `how-to/` whose H1 does not start "How to ", or with no `sidebar_label`; a page in `explanation/` whose H1 does not start "About ".
- An issue reference outside `development/`.
- A page that is not in `docs-site/sidebars.ts` exactly once.
- A URL in `docs-site/published-urls.json` that is neither a page nor a `from` in `docs-site/moved-pages.json`; a `to` that is not a page; a `from` that still is one, unless it equals its `to`; two old pages that land on one page and had a section of the same name, unless both entries send it to the same place. `OLD_PAGES`, held by a digest, says which pages count as old for that last rule; a page written since is not added to it.
- A page that is not in `published-urls.json`, that file changed other than by `check-moved.mjs --record` (its digest is in `published-urls.sha256`), and an entry it lacks that `main` had where this checkout branched off.
- A `docs/….md` path named in a tracked file that does not exist.

`npm --prefix docs-site run build` refuses a broken link, anchor or redirect target, then runs `docs-site/scripts/check-moved.mjs` as `postbuild`. That reads the built HTML and refuses a published `##` section that is not on its page, not on the page it moved to, and has no `anchors` entry. It refuses a page or `##` section that is not in `published-urls.json`; `node docs-site/scripts/check-moved.mjs --record` adds it. It also refuses an entry whose target does not exist, one the page's own heading id hides, and two entries that send one section of one page to different places.

A section redirect happens in the browser: the redirect plugin's page keeps the hash, and `docs-site/src/clientModules/movedAnchors.ts` sends the reader on when the page has no such id. No test runs that file, so a change to it is tried in a browser against `npm --prefix docs-site run serve`.

`published-urls.json` only grows, so an address first published by a later change is kept alive like the oldest ones. `--record` adds and never removes. Two things guard against a removal by hand. The digest needs no git, so it holds in an exported tree and a shallow clone, but someone can edit both files. The comparison with `main` catches that, and is skipped where there is no `main` or `origin/main`, or no common commit. What neither catches is an entry removed with the digest rewritten and already merged. A redirect's own address is not recorded.

No check reports a fact lost in a move, or a section sent to a page that has another section of the same name. Look for both by eye.
