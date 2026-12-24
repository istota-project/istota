"""Which of the stack's nginx locations compress, and what.

Compression is switched on per location, so one carrying a credential in its
URL or body (a secret link, a sign-in call, the calendar feed) is uncompressed
unless somebody adds it to `COMPRESSED` here. A length that varies with what
else is in a compressed body can give away a secret in it.

These read the template. What nginx makes of it needs nginx.
"""

from __future__ import annotations

import re
from pathlib import Path

from tests.test_nginx_starting_page import _locations

REPO = Path(__file__).resolve().parent.parent
NGINX = REPO / "docker" / "nginx"
TEMPLATE = NGINX / "istota.conf.template"

COMPRESSED = {"/istota/", "/istota/api/chat/"}


def _directives(text: str) -> str:
    return "\n".join(line for line in text.splitlines() if not line.strip().startswith("#"))


def test_only_the_web_ui_and_chat_compress():
    locations = _locations(_directives(TEMPLATE.read_text()))
    assert {name for name, body in locations.items() if "gzip on;" in body} == COMPRESSED


def test_nothing_switches_compression_on_for_every_location():
    server_level = re.sub(r"^location\s.*?^\}", "", _directives(TEMPLATE.read_text()), flags=re.M | re.S)
    assert "gzip_types" in server_level  # the locations are out and the rest is not
    assert not re.search(r"^\s*gzip on;", server_level, re.M)
    others = [path for path in NGINX.iterdir() if path.suffix in {".conf", ".sh"}]
    assert others
    for path in others:
        assert "gzip" not in path.read_text(), path.name


def test_json_over_a_kilobyte_is_compressed_and_a_stream_never_is():
    """`gzip_types` is the whole list beside text/html, which nginx always adds."""
    conf = _directives(TEMPLATE.read_text())
    assert re.findall(r"gzip_types\s+([^;]+);", conf) == ["application/json"]
    assert re.findall(r"gzip_min_length\s+([^;]+);", conf) == ["1024"]
    # A request through a reverse proxy carries Via, which nginx refuses by default.
    assert re.findall(r"gzip_proxied\s+([^;]+);", conf) == ["any"]
    assert re.findall(r"gzip_vary\s+([^;]+);", conf) == ["on"]
