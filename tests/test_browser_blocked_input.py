"""What a person on the VNC console can leave behind that stops every page load.

A held button, an open menu and a dialog each keep Chrome from taking the typed
address, and each outlives the console. The X server here is a fake that knows
windows and what is held; `tests/image/test_browser_image.py` asks a real one.
"""
import subprocess
import sys
import types
from pathlib import Path

import pytest

from .support.sleep_spy import sleep_spy

_BROWSER_DIR = Path(__file__).resolve().parent.parent / "docker" / "browser"
if str(_BROWSER_DIR) not in sys.path:
    sys.path.insert(0, str(_BROWSER_DIR))

import xdotool  # noqa: E402  (import after the path insert)

ROOT, MAIN = "543", "100"


class Display:
    """Windows by id: (class, type, area), at the root level."""

    def __init__(self):
        self.windows = {MAIN: ("chrome", "NORMAL", (1439, 899))}
        self.held = set()
        self.focus = MAIN
        self.log = []

    def run(self, argv, **_kwargs):
        out = ""
        if argv[0] == "xprop":
            kind = self.windows[argv[2]][1]
            out = f"_NET_WM_WINDOW_TYPE(ATOM) = _NET_WM_WINDOW_TYPE_{kind}\n"
        elif argv[1] == "search":
            out = "\n".join(self._search(argv[2:]))
        elif argv[1] == "getwindowgeometry":
            width, height = self.windows[argv[3]][2]
            out = f"WIDTH={width}\nHEIGHT={height}\n"
        elif argv[1] == "mouseup":
            self.held.clear()
        elif argv[1] == "windowfocus":
            self.focus = argv[3]
            if argv[4:] == ["key", "Escape"]:
                self._escape()
        else:
            self.log.append(tuple(argv[1:]))
        return types.SimpleNamespace(stdout=out, stderr="", returncode=0)

    def _search(self, args):
        if "--class" in args:
            return [w for w, (cls, _, _) in self.windows.items() if cls == "chrome"]
        if args[args.index("--maxdepth") + 1] == "0":
            return [ROOT]
        return [ROOT, *self.windows]

    def _escape(self):
        self.log.append(("escape", self.focus))
        menus = [w for w, (cls, _, _) in self.windows.items() if not cls]
        if menus:
            del self.windows[menus[0]]
        elif self.windows[self.focus][1] == "DIALOG":
            del self.windows[self.focus]


@pytest.fixture
def display(monkeypatch):
    fake = Display()
    monkeypatch.setattr(xdotool.subprocess, "run", fake.run)
    sleep_spy(monkeypatch, xdotool, record=False)
    return fake


def test_a_clean_display_gets_no_keystroke(display):
    xdotool.clear_blocked_input(menus=True, display=":100")
    assert display.log == []


def test_held_input_is_released(display):
    display.held = {"button1", "Super_L"}
    xdotool.clear_blocked_input(display=":100")
    assert display.held == set()


def test_every_button_and_keycode_is_named():
    argv = xdotool.RELEASE_ALL_ARGV
    assert [argv[i + 1] for i, word in enumerate(argv) if word == "mouseup"] == ["1", "2", "3"]
    assert set(map(str, range(10, 256))) <= set(argv[argv.index("keyup"):])


@pytest.mark.parametrize("menus", [True, False])
def test_a_dialog_is_closed_with_the_focus_on_it(display, menus):
    display.windows["200"] = ("chrome", "DIALOG", (635, 516))
    xdotool.clear_blocked_input(menus=menus, display=":100")
    assert display.log == [("escape", "200")]
    assert list(display.windows) == [MAIN]


def test_a_window_a_site_opened_is_left_alone(display):
    display.windows["200"] = ("chrome", "NORMAL", (500, 600))
    xdotool.clear_blocked_input(menus=True, display=":100")
    assert display.log == []


def test_only_a_navigation_closes_a_menu(display):
    display.windows["300"] = ("", "MENU", (423, 335))
    xdotool.clear_blocked_input(display=":100")
    assert display.log == []
    xdotool.clear_blocked_input(menus=True, display=":100")
    assert display.log == [("escape", MAIN)]


def test_a_navigation_clears_before_it_types(display, monkeypatch):
    monkeypatch.setattr(xdotool, "window_title", lambda **_kw: "Example")
    display.windows["300"] = ("", "MENU", (423, 335))
    display.windows["200"] = ("chrome", "DIALOG", (635, 516))
    xdotool.navigate("https://example.com", display=":100")
    assert display.log[:2] == [("escape", MAIN), ("escape", "200")]
    typed = [i for i, call in enumerate(display.log) if call[0] == "type"]
    assert typed and typed[0] > 1


@pytest.mark.parametrize("error", [
    subprocess.TimeoutExpired("xdotool", 5), FileNotFoundError("xprop"),
])
def test_a_failed_repair_does_not_fail_the_action(monkeypatch, error):
    def run(*_args, **_kwargs):
        raise error

    monkeypatch.setattr(xdotool.subprocess, "run", run)
    xdotool.clear_blocked_input(menus=True, display=":100")
