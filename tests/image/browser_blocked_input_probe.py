"""A console viewer that leaves the display in a state that blocks Chrome.

Runs in a live browser container with no VNC password, on the first display.
Prints what is held or open before and after each repair, as JSON.
"""
import ctypes
import json
import socket
import struct
import subprocess
import sys
import time

sys.path.insert(0, "/app")
import xdotool  # noqa: E402  (the image's own)

DISPLAY = ":100"
CTRL, SUPER = 0xFFE3, 0xFFEB


class Viewer:
    def __init__(self):
        self.sock = socket.create_connection(("127.0.0.1", 5900), timeout=20)
        read = self.sock.makefile("rb").read
        read(12)
        self.sock.sendall(b"RFB 003.008\n")
        assert 1 in read(read(1)[0]), "x11vnc wants a password"
        self.sock.sendall(b"\x01")
        assert read(4) == bytes(4)
        self.sock.sendall(b"\x01")
        read(20)
        read(struct.unpack(">I", read(4))[0])

    def key(self, keysym, down):
        self.sock.sendall(struct.pack(">BBHI", 4, down, 0, keysym))
        time.sleep(0.1)

    def pointer(self, x, y, buttons=0):
        self.sock.sendall(struct.pack(">BBHH", 5, buttons, x, y))
        time.sleep(0.1)

    def drop(self):
        time.sleep(1)
        self.sock.close()


def held():
    """[keycodes down, whether the left button is]."""
    x = ctypes.CDLL("libX11.so.6")
    x.XOpenDisplay.restype = ctypes.c_void_p
    x.XDefaultRootWindow.restype = ctypes.c_ulong
    display = ctypes.c_void_p(x.XOpenDisplay(DISPLAY.encode()))
    keymap = ctypes.create_string_buffer(32)
    x.XQueryKeymap(display, keymap)
    keys = [i * 8 + bit for i in range(32) for bit in range(8) if keymap.raw[i] >> bit & 1]
    out = [ctypes.c_ulong() for _ in range(6)]
    mask = ctypes.c_uint()
    x.XQueryPointer(display, ctypes.c_ulong(x.XDefaultRootWindow(display)),
                    *[ctypes.byref(value) for value in out], ctypes.byref(mask))
    x.XCloseDisplay(display)
    return [keys, bool(mask.value & 0x100)]


def wait_for(read, wanted, seconds=15):
    deadline = time.monotonic() + seconds
    while (value := read()) != wanted and time.monotonic() < deadline:
        time.sleep(0.3)
    return value


def dialogs():
    main = xdotool.chrome_wid(display=DISPLAY)
    return len(xdotool._open_dialogs(main, display=DISPLAY))


def menu():
    return xdotool._menu_open(xdotool.chrome_wid(display=DISPLAY), display=DISPLAY)


def main():
    out = {"idle": [held(), dialogs(), menu()]}

    viewer = Viewer()
    viewer.key(SUPER, 1)
    viewer.pointer(700, 500)
    viewer.pointer(700, 500, 1)
    time.sleep(1)
    keys, button = held()
    out["holding"] = [len(keys), button]
    viewer.drop()
    out["dropped"] = wait_for(held, [[], False])

    subprocess.run(["xdotool", "mousedown", "1"], env={"DISPLAY": DISPLAY, "PATH": "/usr/bin"}, check=True)
    out["held_again"] = held()
    xdotool.clear_blocked_input(display=DISPLAY)
    out["cleared"] = held()

    viewer = Viewer()
    viewer.pointer(700, 500)
    viewer.pointer(700, 500, 4)
    viewer.pointer(700, 500)
    out["menu"] = wait_for(menu, True)
    viewer.drop()
    xdotool.clear_blocked_input(display=DISPLAY)
    out["menu_kept"] = menu()
    xdotool.clear_blocked_input(menus=True, display=DISPLAY)
    out["menu_cleared"] = wait_for(menu, False)

    viewer = Viewer()
    viewer.pointer(700, 500, 1)
    viewer.pointer(700, 500)
    for keysym, down in ((CTRL, 1), (ord("o"), 1), (ord("o"), 0), (CTRL, 0)):
        viewer.key(keysym, down)
    out["dialog"] = wait_for(dialogs, 1)
    viewer.drop()
    xdotool.clear_blocked_input(display=DISPLAY)
    out["dialog_cleared"] = wait_for(dialogs, 0)

    viewer = Viewer()
    for keysym, down in ((CTRL, 1), (ord("p"), 1), (ord("p"), 0), (CTRL, 0)):
        viewer.key(keysym, down)
    time.sleep(3)
    out["print_dialog"] = dialogs()
    viewer.drop()
    print(json.dumps(out))


if __name__ == "__main__":
    main()
