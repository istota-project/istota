"""`scripts/reading_preview.py`: a folder of mails as one page.

What matters: opening the page asks nobody for anything unless `--pictures` was
given, what a mail says stays text, the page is the only file written and only its
owner can read it, and one bad file costs itself alone.
"""

import base64
import importlib.util
import re
import stat
from html.parser import HTMLParser
from pathlib import Path

import pytest

from tests.test_reading_images import GIF, HOSTILE

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "reading_preview.py"
GIF_BYTES = base64.b64decode(GIF.partition(",")[2])


def _mail(subject, html=None, plain=None, headers="", plain_type="text/plain"):
    parts = ""
    if plain is not None:
        parts += f"--b\nContent-Type: {plain_type}; charset=utf-8\n\n{plain}\n"
    if html is not None:
        parts += f"--b\nContent-Type: text/html; charset=utf-8\n\n{html}\n"
    parts += (
        "--b\nContent-Type: image/gif\nContent-ID: <map@example.com>\n"
        f"Content-Transfer-Encoding: base64\n\n{base64.b64encode(GIF_BYTES).decode()}\n"
    )
    return (
        f"From: \"Jeanne <u>Mistral\" <jeanne@example.com>\nTo: tomas@example.com\nSubject: {subject}\n"
        f"Date: Mon, 5 Jan 2026 12:00:00 +0000\n{headers}MIME-Version: 1.0\n"
        f"Content-Type: multipart/related; boundary=b\n\n{parts}--b--\n"
    ).encode()


MAILS = {
    "1-letter.eml": _mail(
        "Re: The <harbour>",
        '<style>body{background:url(https://t.test/css.png)}</style><p style="color:red">Thursday works.</p>'
        '<script>alert(1)</script><img src="https://t.test/a.png?x=1&amp;y=%22" alt="The pier">'
        '<img src="cid:map@example.com" alt="A map">'
        '<div class="gmail_quote"><div class="gmail_attr">On Mon, 5 Jan 2026, Tomas wrote:</div>'
        "<blockquote>Shall we meet?</blockquote></div>",
    ),
    "2-news.eml": _mail(
        "The weekly post", '<h1>Ferries</h1><p>Three new lines. <a href="https://example.com/a">More</a></p>',
        headers="List-Unsubscribe: <https://example.com/u>\n",
    ),
    "3-plain.eml": _mail(
        "Plain", plain="One line that \ngoes on.", plain_type="text/plain; format=flowed",
    ),
}


@pytest.fixture
def script(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("reading_preview", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    if not (module.MINOT / "tokens.css").is_file():
        # A checkout without the web app's packages. Only the real sheets can show
        # that none of them loads anything.
        stand_in = tmp_path / "minot"
        stand_in.mkdir()
        (stand_in / "tokens.css").write_text(":root{--a:0}\n:root[data-theme='light'] {--a:1}\n")
        (stand_in / "primitives.css").write_text("a{color:red}\n")
        monkeypatch.setattr(module, "MINOT", stand_in)
    return module


@pytest.fixture
def folder(tmp_path):
    made = tmp_path / "mails"
    made.mkdir()
    for name, raw in MAILS.items():
        (made / name).write_bytes(raw)
    return made


class _Page(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.tags = []
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, dict(attrs)))

    def all(self, name):
        return [attrs for tag, attrs in self.tags if tag == name]


def _read(html):
    """Every tag of the page and of the documents in its frames."""
    page = _Page(html)
    frames = [_Page(frame["srcdoc"]) for frame in page.all("iframe")]
    return page, frames


def _what_loads(html):
    page, frames = _read(html)
    found = [url for url in re.findall(r"url\(([^)]*)\)", html) if not url.startswith("data:")]
    for tag, attrs in [item for document in (page, *frames) for item in document.tags]:
        # A link waits for a click, and the frame's document was read above.
        for name in set(attrs) - {"href", "srcdoc"} if tag == "a" else set(attrs) - {"srcdoc"}:
            if re.match(r"\s*(?:https?:|//|cid:|/istota)", attrs[name] or "", re.I):
                found.append(attrs[name])
    return found


def _run(script, folder, *extra):
    out = folder.parent / "out.html"
    assert script.main([str(folder), str(out), *extra]) == 0
    return out.read_text(encoding="utf-8")


def test_shows_the_three_views_and_loads_nothing(script, folder):
    html = _run(script, folder)
    page, frames = _read(html)
    assert _what_loads(html) == []
    assert len(page.all("article")) == 3 and len(frames) == 2
    assert "Re: The &lt;harbour&gt;" in html and "<harbour>" not in html
    assert "Jeanne &lt;u&gt;Mistral &lt;jeanne@example.com&gt;" in html and "<u>" not in html
    assert "letter · quoted text folded · pictures blocked: 2 · blocked in the Original: 2" in html
    assert '<p class="caption">newsletter</p>' in html
    assert "One line that goes on." in html  # Flowed.
    assert "no Original" in html
    assert page.all("details") and "Shall we meet?" in html
    assert {"alt": "The pier"} in page.all("img")
    assert "data-theme='light'" not in html and ":root:has(#light:checked)" in html


def test_no_script_runs_and_a_policy_comes_before_all_else(script, folder):
    page, frames = _read(_run(script, folder))
    assert page.all("script") == [] and all(frame.all("script") == [] for frame in frames)
    for document in (page, *frames):
        names = [tag for tag, _ in document.tags]
        metas = document.all("meta")
        given = next(meta["content"] for meta in metas if meta.get("http-equiv") == "Content-Security-Policy")
        assert given == (
            "default-src 'none'; style-src 'unsafe-inline'; img-src data:; form-action 'none'; base-uri 'none'"
        )
        before = names[:next(i for i, (_, attrs) in enumerate(document.tags) if attrs.get("content") == given)]
        assert set(before) <= {"html", "head", "meta"}
    for frame in page.all("iframe"):
        assert frame["sandbox"] == "allow-popups allow-popups-to-escape-sandbox"


def test_the_hostile_cases_load_nothing_either(script, folder):
    for number, html in enumerate(HOSTILE):
        (folder / f"hostile-{number}.eml").write_bytes(_mail("x", html))
    assert _what_loads(_run(script, folder)) == []


def test_pictures_are_shown_when_asked_for(script, folder):
    page, frames = _read(_run(script, folder, "--pictures"))
    addresses = ["https://t.test/a.png?x=1&y=%22", GIF]
    for document in (page, frames[0]):
        assert [image["src"] for image in document.all("img")] == addresses
    for document in (page, *frames):
        policies = [meta["content"] for meta in document.all("meta") if "http-equiv" in meta]
        assert "img-src data: http: https:;" in policies[0]


def test_a_mail_cannot_name_the_place_of_a_picture(script, folder, monkeypatch):
    monkeypatch.setattr(script.secrets, "token_hex", lambda size: "0" * 2 * size)
    place = f"/istota/api/preview/{'0' * 32}/"
    found = script._Pictures({})
    assert found.image_url('https://t.test/"><script>') == f"{place}0"
    assert found.put_in(f'<img src="{place}0">{place}0') == (
        f'<img src="https://t.test/&quot;&gt;&lt;script&gt;">{place}0'
    )
    assert found.image_url("cid:nothing@example.com") is None


def test_writes_one_private_file(script, folder, capsys):
    out = folder.parent / "out.html"
    out.write_text("x" * 5_000_000)
    out.chmod(0o644)
    before = set(folder.parent.rglob("*"))
    assert _run(script, folder).endswith("</body></html>\n")
    assert set(folder.parent.rglob("*")) == before
    assert stat.S_IMODE(out.stat().st_mode) == 0o600
    assert "3 of 3 mails" in capsys.readouterr().out


def test_a_file_that_cannot_be_read_costs_itself_alone(script, folder, capsys):
    (folder / "0-folder.eml").mkdir()
    html = _run(script, folder)
    assert "Could not be read (IsADirectoryError)" in html and "Thursday works." in html
    captured = capsys.readouterr()
    assert "0-folder.eml" in captured.err and "3 of 4 mails" in captured.out


@pytest.mark.parametrize("out, why", [
    (SCRIPT.parents[1] / "preview.html", "checkout"),
    (SCRIPT.parents[1] / "docs/preview.html", "checkout"),
    ("mail.eml", "must end in .html"),
    ("missing/out.html", "not a folder"),
])
def test_refuses_a_place_for_the_page(script, folder, out, why, capsys):
    target = folder / out
    with pytest.raises(SystemExit):
        script.main([str(folder), str(target)])
    assert not target.exists()
    assert why in capsys.readouterr().err
