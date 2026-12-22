"""The shape of `docs/`: page types by directory, the sidebar, and old addresses.

`docs/development/writing-documentation.md` has the rules these hold. Each rule
is a function over a root directory that returns what breaks it, so it runs
against the real tree and against a small bad one that proves it can fail.

Sections are not checked here. Their ids are only known in the built HTML,
which `docs-site/scripts/check-moved.mjs` reads after every site build; its
tests are at the end of this file.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from collections import Counter
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent

ALLOWED_DIRECTORIES = {
    "tutorials", "how-to", "reference", "explanation", "development", "agents",
}

#: The pages from before the restructure that no stage has sorted yet, by path
#: under `docs/` without `.md`. A listed page may sit outside the layout and is
#: not held to the title and issue-number rules. That is why the pages which
#: keep their path (`index`, `reference/commands`, `development/setup`) are here
#: too: the stage that cleans one up takes it off. The list only shrinks, and
#: goes when it is empty.
NOT_YET_MOVED = frozenset({
    "EXPERIMENTAL",
    "architecture/brain",
    "architecture/context",
    "architecture/database",
    "architecture/egress",
    "architecture/executor",
    "architecture/memory",
    "architecture/overview",
    "architecture/rooms",
    "architecture/scheduler",
    "architecture/task-lifecycle",
    "configuration/credentials",
    "configuration/declarative-settings",
    "configuration/models",
    "configuration/native-brain",
    "configuration/overview",
    "configuration/per-user",
    "configuration/persona",
    "configuration/reference",
    "configuration/web-editor",
    "deployment/ansible",
    "deployment/migrating-from-bare-metal",
    "deployment/migrating-group-briefings",
    "deployment/moving-the-bundled-nextcloud",
    "deployment/moving-to-a-local-workspace",
    "deployment/running-the-stack",
    "deployment/security",
    "development/adding-skills",
    "development/development-rules-user",
    "development/secret-scanning",
    "development/setup",
    "development/testing",
    "features/assignments",
    "features/briefings",
    "features/contacts",
    "features/email",
    "features/feeds",
    "features/files",
    "features/google-workspace",
    "features/groups",
    "features/health",
    "features/heartbeat",
    "features/languages",
    "features/location",
    "features/memory",
    "features/money",
    "features/nextcloud",
    "features/notifications",
    "features/relay",
    "features/room-veto",
    "features/scheduling",
    "features/search",
    "features/servarr",
    "features/shared-rooms",
    "features/sharing",
    "features/skills",
    "features/sms",
    "features/talk",
    "features/usage",
    "features/wallet",
    "features/web-chat",
    "features/web-interface",
    "features/whatsapp",
    "features/wordpress",
    "getting-started/local-install",
    "getting-started/mac-app",
    "getting-started/post-install",
    "getting-started/quickstart-server",
    "index",
    "plugins/installing",
    "plugins/overview",
    "plugins/security",
    "plugins/writing",
    "reference/cli",
    "reference/commands",
    "reference/doctor-checks",
    "reference/encryption",
    "reference/environment-variables",
    "reference/mobile-pairing-v1",
    "reference/private-push-v1",
    "reference/private-push-v2",
    "reference/skills-index",
})

#: Tracked files whose `docs/….md` paths are not pages of this tree.
PATH_REFERENCE_EXEMPT = (
    "CHANGELOG.md",                 # history
    "tests/fixtures/bare_metal/",   # a copy of an old install's config
    "tests/test_move_modules.py",   # invented paths
    "tests/test_docs_lost_tokens.py",  # invented paths
    "web/vite-mock-api.ts",         # an invented path in a mock task's trace
)


# -- reading the tree ---------------------------------------------------------


def pages(root: Path) -> set[str]:
    """Every page, as Docusaurus names it: the path under `docs/`, no suffix."""
    docs = root / "docs"
    return {
        path.relative_to(docs).with_suffix("").as_posix()
        for path in docs.rglob("*.md*")
        if path.suffix in {".md", ".mdx"}
    }


def read_page(root: Path, page: str) -> str:
    path = root / "docs" / f"{page}.md"
    return (path if path.exists() else path.with_suffix(".mdx")).read_text(encoding="utf-8")


def front_matter_and_body(text: str) -> tuple[dict, str]:
    if not text.startswith("---\n"):
        return {}, text
    front, _, body = text[4:].partition("\n---\n")
    return yaml.safe_load(front) or {}, body


def page_url(page: str) -> str:
    if page == "index":
        return "/"
    return "/" + page.removesuffix("/index")


def without_slash(url: str) -> str:
    return url.rstrip("/") or "/"


def sidebar_source(root: Path) -> str:
    """`sidebars.ts` with its comments cut, since they may name pages too."""
    text = (root / "docs-site" / "sidebars.ts").read_text(encoding="utf-8")
    string_or_comment = re.compile(r"""('[^'\n]*'|"[^"\n]*")|//[^\n]*|/\*.*?\*/""", re.DOTALL)
    return string_or_comment.sub(lambda match: match[1] or "", text)


def current_urls(root: Path) -> set[str]:
    """Every address the site serves, the categories' generated indexes included."""
    slugs = re.findall(r"""\bslug:\s*['"]([^'"]+)['"]""", sidebar_source(root))
    return {page_url(page) for page in pages(root)} | {without_slash(slug) for slug in slugs}


def moved_pages(root: Path) -> list[dict]:
    return json.loads((root / "docs-site" / "moved-pages.json").read_text(encoding="utf-8"))


def published_urls(root: Path) -> dict[str, list[str]]:
    published = json.loads((root / "docs-site" / "published-urls.json").read_text(encoding="utf-8"))
    return {without_slash(url): sections for url, sections in published.items()}


# -- the rules ----------------------------------------------------------------


def layout_problems(root: Path, not_yet_moved: frozenset[str]) -> list[str]:
    problems = []
    current = pages(root)
    published = published_urls(root)
    for page in sorted(current - not_yet_moved):
        top, slash, _ = page.partition("/")
        if page != "index" and not (slash and top in ALLOWED_DIRECTORIES):
            problems.append(f"{page}: outside the page-type directories")
    for page in sorted(not_yet_moved):
        if page not in current:
            problems.append(f"{page}: in NOT_YET_MOVED but gone; take it off the list")
        if page_url(page) not in published:
            problems.append(f"{page}: in NOT_YET_MOVED but newer than the restructure")
    return problems


def title_problems(root: Path, not_yet_moved: frozenset[str]) -> list[str]:
    problems = []
    for page in sorted(pages(root) - not_yet_moved):
        front, body = front_matter_and_body(read_page(root, page))
        heading = re.search(r"^# (.+)$", body, re.MULTILINE)
        title = heading[1] if heading else ""
        if page.startswith("how-to/"):
            if not title.startswith("How to "):
                problems.append(f"{page}: the title does not start 'How to '")
            if not front.get("sidebar_label"):
                problems.append(f"{page}: no sidebar_label")
        if page.startswith("explanation/") and not title.startswith("About "):
            problems.append(f"{page}: the title does not start 'About '")
    return problems


def issue_references(text: str) -> list[str]:
    """`ISSUE-12` anywhere, and `#123` in prose: not in code, a link or a colour."""
    found = re.findall(r"ISSUE-\d+", text)
    prose = re.sub(r"^\s*(```+|~~~+).*?^\s*\1\s*$", "", text, flags=re.MULTILINE | re.DOTALL)
    prose = re.sub(r"(`+)(?!`).+?(?<!`)\1(?!`)", "", prose)
    prose = re.sub(r"\[[^\]]*\]\([^)]*\)|<?https?://\S+", "", prose)
    prose = re.sub(r"colou?rs?\b\W{0,3}#[0-9a-fA-F]{3,8}\b", "", prose, flags=re.IGNORECASE)
    return found + re.findall(r"(?<![\w&/])#\d{3,4}(?![\w-])", prose)


def issue_reference_problems(root: Path, not_yet_moved: frozenset[str]) -> list[str]:
    return [
        f"{page}: names {reference}"
        for page in sorted(pages(root) - not_yet_moved)
        if not page.startswith("development/")
        for reference in issue_references(read_page(root, page))
    ]


def sidebar_problems(root: Path) -> list[str]:
    source = re.sub(
        r"""\b(label|title|description|slug|type)\s*:\s*('[^'\n]*'|"[^"\n]*")""", "",
        sidebar_source(root),
    )
    listed = Counter(a or b for a, b in re.findall(r"""'([^'\n]*)'|"([^"\n]*)\"""", source))
    return [
        f"{page}: in the sidebar {listed[page]} times, not once"
        for page in sorted(pages(root)) if listed[page] != 1
    ]


def address_problems(root: Path) -> list[str]:
    problems = []
    urls = current_urls(root)
    moved = moved_pages(root)
    published = published_urls(root)

    froms = Counter(without_slash(entry["from"]) for entry in moved)
    problems += [f"{url}: {count} entries in moved-pages.json" for url, count in froms.items() if count > 1]
    for url in published:
        if url not in urls and url not in froms:
            problems.append(f"{url}: was published, and is now neither a page nor moved")

    destination = {url: url for url in published if url in urls}
    for entry in moved:
        old, new = without_slash(entry["from"]), without_slash(entry["to"])
        destination[old] = new
        if new not in urls:
            problems.append(f"{old}: moved to {new}, which is not a page")
        if old != new and old in urls:
            problems.append(f"{old}: moved to {new}, but is still a page")

    # The browser knows only the address it landed on and the hash, so it cannot
    # tell which of two old pages a reader came from. That is harmless only when
    # both entries send the section to one place.
    anchors = {without_slash(entry["from"]): entry.get("anchors", {}) for entry in moved}
    arrivals: dict[tuple[str, str], list[str]] = {}
    for old, new in destination.items():
        for section in published.get(old, []):
            arrivals.setdefault((new, section), []).append(old)
    for (new, section), olds in arrivals.items():
        targets = {anchors.get(old, {}).get(section) for old in olds}
        if len(olds) > 1 and (None in targets or len(targets) > 1):
            problems.append(f"{new}#{section}: ambiguous, {' and '.join(sorted(olds))} both had it")
    return problems


def dead_path_references(root: Path, files: list[str]) -> list[str]:
    """`docs/….md` in these files, plain, relative or as an install's or GitHub's path."""
    prefix = r"(?:(?:\.\./)+|\./|(?:file://)?/srv/app/istota/src/|https://github\.com/istota-project/istota/\w+/main/)?"
    path_reference = re.compile(rf"(?<![\w/.~-]){prefix}(docs/[\w./-]+\.mdx?)\b")
    dead = []
    for name in files:
        path = root / name
        if name.startswith(PATH_REFERENCE_EXEMPT) or path.is_symlink() or not path.is_file():
            continue
        content = path.read_bytes()
        if b"docs/" not in content:
            continue
        for reference in path_reference.findall(content.decode("utf-8", errors="replace")):
            if not (root / reference).is_file():
                dead.append(f"{name}: names {reference}, which does not exist")
    return dead


# -- the real tree ------------------------------------------------------------


def test_every_page_is_in_the_layout_or_waiting_to_move():
    assert layout_problems(ROOT, NOT_YET_MOVED) == []


def test_titles_follow_the_page_type():
    assert title_problems(ROOT, NOT_YET_MOVED) == []


def test_no_issue_references_outside_development():
    assert issue_reference_problems(ROOT, NOT_YET_MOVED) == []


def test_every_page_is_in_the_sidebar_once():
    assert sidebar_problems(ROOT) == []


def test_every_published_address_still_resolves():
    assert address_problems(ROOT) == []


def test_every_docs_path_named_in_the_tree_exists():
    listing = subprocess.run(
        ["git", "-C", str(ROOT), "ls-files", "-z"], capture_output=True, text=True, check=False,
    )
    if listing.returncode != 0:
        pytest.skip("not a git checkout")
    files = [name for name in listing.stdout.split("\0") if name]
    assert dead_path_references(ROOT, files) == []


# -- each rule can fail -------------------------------------------------------

NONE_WAITING: frozenset[str] = frozenset()


def tree(root: Path, docs: dict[str, str] | None = None, sidebar: str = "",
         moved: list | None = None, published: dict | None = None) -> Path:
    site = root / "docs-site"
    site.mkdir(parents=True)
    (root / "docs").mkdir()
    for page, text in (docs or {}).items():
        path = root / "docs" / f"{page}.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    (site / "sidebars.ts").write_text(sidebar, encoding="utf-8")
    (site / "moved-pages.json").write_text(json.dumps(moved or []), encoding="utf-8")
    (site / "published-urls.json").write_text(json.dumps(published or {}), encoding="utf-8")
    return root


def test_layout_reports_a_stray_page_and_a_stale_list(tmp_path):
    root = tree(
        tmp_path,
        docs={"index": "", "stray": "", "features/new": "", "features/old": "", "how-to/chat/fine": ""},
        published={"/features/old/": [], "/features/gone/": []},
    )
    assert layout_problems(root, frozenset({"features/old", "features/gone", "how-to/chat/fine"})) == [
        "features/new: outside the page-type directories",
        "stray: outside the page-type directories",
        "features/gone: in NOT_YET_MOVED but gone; take it off the list",
        "how-to/chat/fine: in NOT_YET_MOVED but newer than the restructure",
    ]


def test_titles_report_the_wrong_opening_and_a_missing_label(tmp_path):
    root = tree(tmp_path, docs={
        "how-to/good": "---\nsidebar_label: Do a thing\n---\n\n# How to do a thing\n",
        "how-to/bad": "# Doing a thing\n",
        "explanation/good": "# About things\n",
        "explanation/bad": "# Things\n",
        "reference/free": "# Things\n",
    })
    assert title_problems(root, NONE_WAITING) == [
        "explanation/bad: the title does not start 'About '",
        "how-to/bad: the title does not start 'How to '",
        "how-to/bad: no sidebar_label",
    ]
    assert title_problems(root, frozenset({"explanation/bad", "how-to/bad"})) == []


def test_issue_references_are_reported_outside_development(tmp_path):
    text = "Fixed in #1234, see ISSUE-12.\n"
    root = tree(tmp_path, docs={"reference/a": text, "reference/old": text, "development/a": text})
    assert issue_reference_problems(root, frozenset({"reference/old"})) == [
        "reference/a: names ISSUE-12", "reference/a: names #1234",
    ]


@pytest.mark.parametrize("text", [
    "`#1234` in code",
    "```css\ncolour: #123;\n```",
    "    ```\n    see #1234\n    ```",
    "[a section](page.md#123) and [#123](https://example.com/123)",
    "https://example.com/x#123",
    "the colour #333, or #123456",
    "&#123; and #12 and #12345",
])
def test_these_are_not_issue_references(text):
    assert issue_references(text) == []


def test_the_sidebar_reports_a_page_missing_or_listed_twice(tmp_path):
    root = tree(
        tmp_path,
        docs={"index": "", "reference/once": "", "reference/twice": "", "reference/missing": ""},
        sidebar="""
            // 'reference/missing' is only named in a comment that doesn't list it
            const sidebars = {docs: ['index', {
                type: 'category', label: 'reference/once', items: [
                    'reference/once', 'reference/twice', "reference/twice",
                ]}]};
        """,
    )
    assert sidebar_problems(root) == [
        "reference/missing: in the sidebar 0 times, not once",
        "reference/twice: in the sidebar 2 times, not once",
    ]


def test_addresses_report_a_lost_page_and_a_bad_move(tmp_path):
    root = tree(
        tmp_path,
        docs={"index": "", "reference/new": "", "reference/configuration/index": "", "features/still": ""},
        sidebar="{link: {type: 'generated-index', slug: '/messaging'}}",
        moved=[
            {"from": "/features/a", "to": "/reference/new"},
            {"from": "/features/b", "to": "/features/a"},
            {"from": "/features/still", "to": "/reference/configuration"},
            {"from": "/reference/new", "to": "/reference/new", "anchors": {"x": "/"}},
        ],
        published={"/": [], "/features/a/": [], "/features/lost/": [], "/messaging/": []},
    )
    assert address_problems(root) == [
        "/features/lost: was published, and is now neither a page nor moved",
        "/features/b: moved to /features/a, which is not a page",
        "/features/still: moved to /reference/configuration, but is still a page",
    ]


def test_addresses_report_two_old_pages_with_one_section_name(tmp_path):
    root = tree(
        tmp_path,
        docs={"reference/new": "", "reference/stays": ""},
        moved=[
            {"from": "/features/a", "to": "/reference/new"},
            {"from": "/features/b", "to": "/reference/new"},
            {"from": "/features/c", "to": "/reference/stays"},
            {"from": "/features/c", "to": "/reference/stays"},
        ],
        published={
            "/features/a/": ["settings", "a"], "/features/b/": ["settings", "b"],
            "/features/c/": ["limits"], "/reference/stays/": ["limits"],
        },
    )
    assert address_problems(root) == [
        "/features/c: 2 entries in moved-pages.json",
        "/reference/stays#limits: ambiguous, /features/c and /reference/stays both had it",
        "/reference/new#settings: ambiguous, /features/a and /features/b both had it",
    ]


def test_two_old_pages_may_send_one_section_name_to_one_place(tmp_path):
    def moves(first: str, second: str) -> list:
        return [
            {"from": "/features/a", "to": "/reference/new", "anchors": {"settings": first}},
            {"from": "/features/b", "to": "/reference/new", "anchors": {"settings": second}},
        ]

    published = {"/features/a/": ["settings"], "/features/b/": ["settings"]}
    docs = {"reference/new": "", "reference/other": ""}
    same = tree(tmp_path / "same", docs=docs, published=published,
                moved=moves("/reference/other#settings", "/reference/other#settings"))
    differ = tree(tmp_path / "differ", docs=docs, published=published,
                  moved=moves("/reference/other#settings", "/reference/other"))
    assert address_problems(same) == []
    assert address_problems(differ) == [
        "/reference/new#settings: ambiguous, /features/a and /features/b both had it",
    ]


def test_a_path_to_a_page_that_is_gone_is_reported(tmp_path):
    root = tree(tmp_path, docs={"reference/real": ""})
    # Built here, so that this file does not itself name a page that is gone.
    gone, real = "docs/" + "features/gone.md", "docs/" + "reference/real.md"
    (root / "code.py").write_text(
        f"# See {gone}, {real} and /somebody/elses/{gone}\n# [x](../{gone}#section)\n"
        f"# file:///srv/app/istota/src/{gone}\n",
    )
    (root / "CHANGELOG.md").write_text(gone)
    assert dead_path_references(root, ["code.py", "CHANGELOG.md"]) == [
        f"code.py: names {gone}, which does not exist",
    ] * 3


# -- check-moved.mjs ----------------------------------------------------------


def built_site(root: Path, built: dict[str, str], moved: list, published: dict | None) -> Path:
    for page, html in built.items():
        path = root / "build" / page / "index.html"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(html, encoding="utf-8")
    (root / "moved-pages.json").write_text(json.dumps(moved), encoding="utf-8")
    if published is not None:
        (root / "published-urls.json").write_text(json.dumps(published), encoding="utf-8")
    return root


def check_moved(site: Path, *args: str) -> subprocess.CompletedProcess[str]:
    node = shutil.which("node")
    if not node:
        pytest.skip("node is needed to run check-moved.mjs")
    return subprocess.run(
        [node, str(ROOT / "docs-site" / "scripts" / "check-moved.mjs"), "--site", str(site), *args],
        capture_output=True, text=True, check=False,
    )


STUB = '<meta http-equiv="refresh" content="0; url=/docs/new/">'
BUILT = {
    "": '<h2 class="anchor" id="start">Start</h2>',
    "old": STUB,
    "new": '<h2 class="anchor" id="kept">Kept</h2><h3 id="demoted">Demoted</h3>',
    "other": '<h2 class="anchor" id="arrived">Arrived</h2>',
}


def test_check_moved_accepts_sections_that_resolve(tmp_path):
    site = built_site(
        tmp_path, BUILT,
        moved=[{"from": "/old", "to": "/new", "anchors": {"went": "/other#arrived", "deleted": "/other"}}],
        published={"/": ["start"], "/old/": ["kept", "demoted", "went", "deleted"]},
    )
    result = check_moved(site)
    assert (result.returncode, result.stderr) == (0, "")


def test_check_moved_reports_each_section_that_does_not(tmp_path):
    site = built_site(
        tmp_path, BUILT,
        moved=[{"from": "/old", "to": "/new", "anchors": {
            "kept": "/other", "bad-page": "/nowhere", "bad-hash": "/other#nothing", "stub": "/old",
        }}],
        published={"/": ["start", "cut"], "/old/": ["lost"], "/gone/": ["x"]},
    )
    result = check_moved(site)
    assert result.returncode == 1
    assert result.stderr.splitlines() == [
        "check-moved: /old#kept has an entry, but /new has a section with that id, so the entry is never used",
        "check-moved: /old#bad-page is sent to /nowhere: no such page",
        "check-moved: /old#bad-hash is sent to /other#nothing: no such section on that page",
        "check-moved: /old#stub is sent to /old: no such page",
        "check-moved: /#cut: not on /, and moved-pages.json does not say where it went",
        "check-moved: /old/#lost: not on /new/, and moved-pages.json does not say where it went",
        "check-moved: /gone/: the page is gone and moved-pages.json does not say where",
    ]


def test_check_moved_reports_one_section_sent_to_two_places(tmp_path):
    site = built_site(
        tmp_path, {**BUILT, "older": STUB},
        moved=[
            {"from": "/old", "to": "/new", "anchors": {"same": "/other", "split": "/other#arrived"}},
            {"from": "/older", "to": "/new", "anchors": {"same": "/other", "split": "/other"}},
        ],
        published={},
    )
    result = check_moved(site)
    assert result.returncode == 1
    assert result.stderr.splitlines() == [
        "check-moved: /new/#split is sent to both /other#arrived and /other, and only the last would apply",
    ]


def test_check_moved_records_the_baseline_only_once(tmp_path):
    site = built_site(tmp_path, BUILT, moved=[], published=None)
    assert check_moved(site, "--record").returncode == 0
    recorded = json.loads((site / "published-urls.json").read_text())
    assert recorded == {"/": ["start"], "/new/": ["kept"], "/old/": [], "/other/": ["arrived"]}
    assert check_moved(site, "--record").returncode == 1
