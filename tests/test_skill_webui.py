"""The `webui` skill: the web UI's address, its capability, and its page map.

The page map is prose a model reads, so nothing else stops it naming a page or
a query parameter the SvelteKit app no longer has. The drift tests hold every
address in the body to a route under `web/src/routes` and every parameter to
one that route's `createUrlSelection` reads.
"""

import argparse
import re
from pathlib import Path

import pytest

from istota.config import Config, SiteConfig, UserConfig, WebConfig
from istota.webui.origin import web_ui_url

REPO = Path(__file__).resolve().parents[1]
ROUTES = REPO / "web" / "src" / "routes"
BODY = REPO / "src" / "istota" / "skills" / "webui" / "skill.md"


def _config(tmp_path=None, *, enabled=True, hostname="app.example.com", **kw):
    if tmp_path is not None:
        kw.setdefault("db_path", tmp_path / "istota.db")
        kw.setdefault("temp_dir", tmp_path / "tmp")
        kw.setdefault("workspace_path", tmp_path)
    return Config(web=WebConfig(enabled=enabled), site=SiteConfig(hostname=hostname), **kw)


class TestTheAddress:
    def test_a_public_host_is_https_under_the_app_base(self):
        assert web_ui_url(_config()) == "https://app.example.com/istota"

    def test_loopback_is_http(self):
        assert web_ui_url(_config(hostname="localhost:8766")) == "http://localhost:8766/istota"

    @pytest.mark.parametrize("kw", [{"enabled": False}, {"hostname": ""}],
                             ids=["web_off", "no_hostname"])
    def test_no_address_without_a_web_ui_and_a_hostname(self, kw):
        assert web_ui_url(_config(**kw)) is None
        assert "web" not in _config(**kw).available_capabilities()

    def test_the_capability_follows_the_address(self):
        assert "web" in _config().available_capabilities()


class TestSkillsShow:
    """`skills show webui`: the path a menu skill's body reaches the model by."""

    def _show(self, tmp_path, monkeypatch, capsys, config, user=None):
        from istota.skills.skills import cmd_show

        config.bundled_skills_dir = BODY.parents[1]
        config.skills_dir = tmp_path / "operator_skills"
        config.users = {"alice": user or UserConfig()}
        monkeypatch.setattr("istota.config.load_config", lambda *a, **kw: config)
        monkeypatch.setenv("ISTOTA_USER_ID", "alice")
        monkeypatch.delenv("ISTOTA_EXPERIMENTAL_FEATURES", raising=False)
        try:
            cmd_show(argparse.Namespace(name="webui"))
        except SystemExit:
            pass
        return capsys.readouterr().out

    def test_the_body_carries_the_address(self, tmp_path, monkeypatch, capsys):
        out = self._show(tmp_path, monkeypatch, capsys, _config(tmp_path))
        assert "https://app.example.com/istota/groups?group=" in out
        assert "{web_url}" not in out
        assert "Users/alice/" in out

    def test_only_the_modules_on_for_the_user_are_listed(self, tmp_path, monkeypatch, capsys):
        out = self._show(tmp_path, monkeypatch, capsys, _config(tmp_path), user=UserConfig(
            disabled_modules=["health"],
        ))
        assert "https://app.example.com/istota/feeds" in out
        assert "/health" not in out
        assert "{web_module_pages}" not in out

    def test_every_module_off_says_so(self, tmp_path, monkeypatch, capsys):
        from istota.modules import MODULE_NAMES

        out = self._show(tmp_path, monkeypatch, capsys, _config(tmp_path), user=UserConfig(
            disabled_modules=sorted(MODULE_NAMES),
        ))
        assert "every module is switched off" in out
        assert "/feeds" not in out and "/briefings" not in out

    def test_refused_without_a_web_ui(self, tmp_path, monkeypatch, capsys):
        out = self._show(tmp_path, monkeypatch, capsys, _config(tmp_path, enabled=False))
        assert "/groups?group=" not in out


def _full_body() -> str:
    """The body with every module's pages listed, the rest left as written."""
    from istota.skills._loader import WEB_MODULE_PAGES

    return BODY.read_text().replace("{web_module_pages}", "\n".join(WEB_MODULE_PAGES.values()))


def _addresses() -> list[tuple[str, list[str]]]:
    """Each `{web_url}/<page>?<params>` in the body, as (page, param names)."""
    found = []
    for match in re.finditer(r"\{web_url\}(/[A-Za-z0-9/_-]*)(\?[^`\s)]*)?", _full_body()):
        page = match.group(1).rstrip("/")
        query = (match.group(2) or "").lstrip("?")
        names = [part.split("=", 1)[0] for part in query.split("&") if part]
        found.append((page, names))
    return found


def _url_params(page: str) -> set[str]:
    """Parameters a page's `createUrlSelection`, or an enclosing layout's, reads."""
    names: set[str] = set()
    directory = ROUTES / page.lstrip("/")
    while True:
        for name in ("+page.svelte", "+layout.svelte"):
            source = directory / name
            if source.is_file():
                for listed in re.findall(r"params:\s*\[([^\]]*)\]", source.read_text()):
                    names.update(re.findall(r"'([^']+)'", listed))
        if directory == ROUTES:
            return names
        directory = directory.parent


class TestThePageMapMatchesTheApp:
    def test_the_body_names_pages(self):
        assert len(_addresses()) > 20

    @pytest.mark.parametrize("page, params", _addresses(), ids=lambda v: str(v))
    def test_each_address_is_a_page_and_each_parameter_is_read(self, page, params):
        if page.startswith("/api/"):
            return
        assert (ROUTES / page.lstrip("/") / "+page.svelte").is_file(), f"no page at {page}"
        missing = set(params) - _url_params(page)
        assert not missing, f"{page} reads no {sorted(missing)}"

    def test_the_drift_check_can_fail(self):
        # Control: a page and a parameter the app does not have.
        assert not (ROUTES / "nowhere" / "+page.svelte").is_file()
        assert "folder" not in _url_params("/groups")
