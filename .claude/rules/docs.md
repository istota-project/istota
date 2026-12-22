---
paths:
  - "docs/**"
  - "docs-site/**"
---

# Documentation: the page types and the checks

`docs/development/writing-documentation.md` is the authority: the four Diátaxis types and what each must be, where a page goes, and how to move, split or merge one. Read it before writing or moving a page. This file says only what the checks refuse.

`tests/test_docs_structure.py`, in the default suite. Each rule is a function over a root directory, with a failing example beside it:

- A page outside the allowed directories, or in one of the old ones without being in `NOT_YET_MOVED`. That is `PAGES_BEFORE_THE_RESTRUCTURE`, a list held by a digest so that no newer page can join it, less `SORTED`, where the stage that sorts a page puts it, whether it moved or kept its path. An old page that is gone from the tree and not in `SORTED` fails.
- A page in `how-to/` whose H1 does not start "How to ", or with no `sidebar_label`; a page in `explanation/` whose H1 does not start "About ".
- An issue reference outside `development/`. Pages in `NOT_YET_MOVED` are exempt from this and from the title rule.
- A page that is not in `docs-site/sidebars.ts` exactly once.
- A URL in `docs-site/published-urls.json` that is neither a page nor a `from` in `docs-site/moved-pages.json`; a `to` that is not a page; a `from` that still is one, unless it equals its `to`; two old pages that land on one page and had a section of the same name, unless both entries send it to the same place.
- A page that is not in `published-urls.json`, that file changed other than by `check-moved.mjs --record` (its digest is in `published-urls.sha256`), and an entry it lacks that `main` had where this checkout branched off.
- A `docs/….md` path named in a tracked file that does not exist.

`npm --prefix docs-site run build` refuses a broken link, anchor or redirect target, then runs `docs-site/scripts/check-moved.mjs` as `postbuild`. That reads the built HTML and refuses a published `##` section that is not on its page, not on the page it moved to, and has no `anchors` entry. It refuses a page or `##` section that is not in `published-urls.json`; `node docs-site/scripts/check-moved.mjs --record` adds it. It also refuses an entry whose target does not exist, one the page's own heading id hides, and two entries that send one section of one page to different places.

A section redirect happens in the browser: the redirect plugin's page keeps the hash, and `docs-site/src/clientModules/movedAnchors.ts` sends the reader on when the page has no such id. No test runs that file, so a change to it is tried in a browser against `npm --prefix docs-site run serve`.

`published-urls.json` only grows, so an address first published by a later change is kept alive like the ones from before the restructure. `--record` adds and never removes. Two things guard against a removal by hand. The digest needs no git, so it holds in an exported tree and a shallow clone, but someone can edit both files. The comparison with `main` catches that, and is skipped where there is no `main` or `origin/main`, or no common commit. What neither catches is an entry removed with the digest rewritten and already merged. A redirect's own address is not recorded.

`scripts/docs-lost-tokens.py BASE` lists code spans and command lines that were in `docs/` at `BASE` and are gone. It is an aid, and it always exits 0 with its list.
