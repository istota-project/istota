"""A stand-in for the VPN container's HTTP proxy: it answers CONNECT and relays.

Whatever address a client asks for, an accepted tunnel goes to one listener on
loopback, so a test can name a public address and still have a far end.
"""

from __future__ import annotations

import socket
import threading
import time

ACCEPTED = b"HTTP/1.1 200 OK\r\n\r\n"
UNAVAILABLE = b"HTTP/1.1 503 Service Unavailable\r\nContent-Length: 0\r\n\r\n"


class ConnectProxy:
    """``reply`` is sent as it is, bytes past the head included; None never answers.

    ``replies`` gives an address its own answer. ``heads`` has every request head.
    A connection whose head has not arrived ``silence`` seconds after it opened is
    closed without an answer, as gluetun does after one, and counted in ``dropped``.
    """

    def __init__(self, far_port=None, reply=ACCEPTED, replies=None, silence=None):
        self.far_port = far_port
        self.reply = reply
        self.replies = replies or {}
        self.silence = silence
        self.heads = []
        self.dropped = 0
        self._held = []
        self._sock = socket.create_server(("127.0.0.1", 0))
        self.address = self._sock.getsockname()[:2]
        threading.Thread(target=self._serve, daemon=True).start()

    @property
    def asked(self):
        """The CONNECT targets, in order."""
        return [head.split(b" ", 2)[1].decode() for head in self.heads]

    def reply_to(self, target):
        return self.replies.get(target.rsplit(":", 1)[0], self.reply)

    def port_for(self, target):
        """The loopback port an accepted tunnel to ``target`` goes to, or None."""
        return self.far_port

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
            head = self._read_head(client)
            if not head:
                return
            self.heads.append(head)
            target = head.split(b" ", 2)[1].decode()
            reply, far_port = self.reply_to(target), self.port_for(target)
            if reply is None:
                return
            client.sendall(reply)
            if not reply.startswith(b"HTTP/1.1 200") or far_port is None:
                client.close()
                return
            # Not create_connection, which a test may have replaced to watch its subject.
            far = socket.socket()
            self._held.append(far)
            far.connect(("127.0.0.1", far_port))
            threading.Thread(target=_pump, args=(client, far), daemon=True).start()
            _pump(far, client)
        except OSError:
            pass

    def _read_head(self, client):
        deadline = None if self.silence is None else time.monotonic() + self.silence
        head = b""
        try:
            while not head.endswith(b"\r\n\r\n"):
                if deadline is not None:
                    client.settimeout(max(0.001, deadline - time.monotonic()))
                data = client.recv(1)
                if not data:
                    return b""
                head += data
        except TimeoutError:
            self.dropped += 1
            client.close()
            return b""
        client.settimeout(None)
        return head

    def close(self):
        stop_listening(self._sock)
        for sock in self._held:
            sock.close()


def stop_listening(sock):
    """Close a listener another thread is blocked on in `accept`."""
    # On Linux a close alone leaves that `accept` to take one more connection.
    # macOS refuses the shutdown, and does not need it.
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    sock.close()


def _pump(source, sink):
    try:
        while data := source.recv(65536):
            sink.sendall(data)
    except OSError:
        pass
    # After a reset too, or the other end waits out its own timeout.
    try:
        sink.shutdown(socket.SHUT_WR)
    except OSError:
        pass
