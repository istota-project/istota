"""An X server with no window manager, as `docker/browser`'s xdotool calls see one.

It knows the windows in stacking order, their titles, which one has the focus and
which one a click reached, so the real helpers run against it.
"""

import types

ROOT = "543"
SIZE = (1440, 900)


class Screen:
    def __init__(self):
        #: Bottom first, as `xdotool search` lists them.
        self.stack = []
        self.windows = {}
        self.focus = ROOT
        self.pointer = (720, 300)
        #: (window, x, y) of each button press.
        self.clicks = []
        self.on_click = lambda window, x, y: None
        #: Windows the server does not restack.
        self.stuck = set()
        #: What Chrome adds to a page's title.
        self.suffix = " - Google Chrome"

    def open(self, wid, title, size=(1439, 899)):
        """`title` is called when it is read, as a page changes its window's."""
        self.windows[wid] = (title, size)
        self.stack.append(wid)

    def close(self, wid):
        self.stack.remove(wid)
        del self.windows[wid]
        if self.focus == wid:
            self.focus = ROOT

    def run(self, argv, **_kwargs):
        out, status = "", 0
        verb, rest = argv[1], list(argv[2:])
        if argv[0] == "xprop":
            out = "_NET_WM_WINDOW_TYPE(ATOM) = _NET_WM_WINDOW_TYPE_NORMAL\n"
        elif verb == "search":
            if "--class" in rest:
                out = "\n".join(self.stack)
            else:
                depth = rest[rest.index("--maxdepth") + 1]
                out = "\n".join([ROOT] if depth == "0" else [ROOT, *self.stack])
        elif verb == "getwindowgeometry":
            if rest[-1] in self.windows:
                width, height = self.windows[rest[-1]][1]
                out = f"WINDOW={rest[-1]}\nX=0\nY=0\nWIDTH={width}\nHEIGHT={height}\nSCREEN=0\n"
        elif verb == "getwindowname":
            if rest[-1] in self.windows:
                out = f"{self.windows[rest[-1]][0]()}{self.suffix}\n"
        elif verb == "getdisplaygeometry":
            out = f"WIDTH={SIZE[0]}\nHEIGHT={SIZE[1]}\n"
        elif verb == "getmouselocation":
            out = f"X={self.pointer[0]}\nY={self.pointer[1]}\nSCREEN=0\nWINDOW={self.stack[-1]}\n"
        elif verb == "mousemove":
            self.pointer = (int(rest[-2]), int(rest[-1]))
        elif verb == "mousedown":
            click = (self.stack[-1], *self.pointer)
            self.clicks.append(click)
            self.on_click(*click)
        elif verb in ("windowraise", "windowfocus"):
            status = self._restack([verb, *rest])
        return types.SimpleNamespace(stdout=out, stderr="", returncode=status)

    def _restack(self, words):
        while words:
            verb = words.pop(0)
            wid = next(word for word in words if word != "--sync")
            words = words[words.index(wid) + 1:]
            if wid not in self.windows:
                return 1
            if verb == "windowfocus":
                self.focus = wid
            elif verb == "windowraise" and wid not in self.stuck:
                self.stack.remove(wid)
                self.stack.append(wid)
        return 0
