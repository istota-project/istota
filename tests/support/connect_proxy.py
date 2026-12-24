"""A stand-in for the VPN container's HTTP proxy: it answers CONNECT and relays.

Whatever address a client asks for, an accepted tunnel goes to one listener on
loopback, so a test can name a public address and still have a far end.
"""

from __future__ import annotations

import socket
import threading

ACCEPTED = b"HTTP/1.1 200 OK\r\n\r\n"
UNAVAILABLE = b"HTTP/1.1 503 Service Unavailable\r\nContent-Length: 0\r\n\r\n"


class ConnectProxy:
    """``reply`` is sent as it is, bytes past the head included; None never answers.

    ``replies`` gives an address its own answer. ``heads`` has every request head.
    """

    def __init__(self, far_port=None, reply=ACCEPTED, replies=None):
        self.far_port = far_port
        self.reply = reply
        self.replies = replies or {}
        self.heads = []
        self._held = []
        self._sock = socket.create_server(("127.0.0.1", 0))
        self.address = self._sock.getsockname()[:2]
        threading.Thread(target=self._serve, daemon=True).start()

    @property
    def asked(self):
        """The CONNECT targets, in order."""
        return [head.split(b" ", 2)[1].decode() for head in self.heads]

    def _serve(self):
        while True:
            try:
                client, _ = self._sock.accept()
            except OSError:
                return
            self._held.append(client)
            threading.Thread(target=self._answer, args=(client,), daemon=True).start()

    def _answer(self, client):
        try:
            head = b""
            while not head.endswith(b"\r\n\r\n"):
                data = client.recv(1)
                if not data:
                    return
                head += data
            self.heads.append(head)
            reply = self.replies.get(self.asked[-1].rsplit(":", 1)[0], self.reply)
            if reply is None:
                return
            client.sendall(reply)
            if not reply.startswith(b"HTTP/1.1 200") or self.far_port is None:
                client.close()
                return
            # Not create_connection, which a test may have replaced to watch its subject.
            far = socket.socket()
            self._held.append(far)
            far.connect(("127.0.0.1", self.far_port))
            threading.Thread(target=_pump, args=(client, far), daemon=True).start()
            _pump(far, client)
        except OSError:
            pass

    def close(self):
        self._sock.close()
        for sock in self._held:
            sock.close()


def _pump(source, sink):
    try:
        while data := source.recv(65536):
            sink.sendall(data)
        sink.shutdown(socket.SHUT_WR)
    except OSError:
        pass
