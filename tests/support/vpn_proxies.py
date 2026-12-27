"""The two hops of a named exit: the VPN's HTTP proxy, and SOCKS5 on each relay.

`VpnProxies` is a `ConnectProxy` whose CONNECT to a relay's address on port 1080
reaches a SOCKS5 server for that relay, which carries what it accepts to the one
far end on loopback. Any other CONNECT goes there directly, as a read by the
default exit does.

What a relay does comes from ``relays`` at each connection, so a test can change
it between two reads.
"""

from __future__ import annotations

import ipaddress
import socket
import threading
import time

from istota.sandbox import vpn_route
from istota.sandbox.vpn_route import RELAY_PROXY_PORT, relay_proxy_host
from tests.support.connect_proxy import ACCEPTED, UNAVAILABLE, ConnectProxy, _pump, stop_listening

WORKS = "works"
DEAD = "dead"  # no relay on that address: the VPN's proxy says 503 at once
STALLED = "stalled"  # the VPN's proxy never answers for it
NOT_SOCKS = "not socks"  # something else listens there
REFUSED_SITE = "refused site"  # SOCKS5 error 6, a relay's answer for a closed port
SILENT_SITE = "silent site"  # nothing after `05 00`, as for an address with no route

_UNSET_ADDRESS = b"\x01" + bytes(6)


def forget_relays(monkeypatch):
    """No relay looked up or marked yet, in this process's memory."""
    monkeypatch.setattr(vpn_route, "_relay_addresses", {})
    monkeypatch.setattr(vpn_route, "_relay_failures", {})


class VpnProxies(ConnectProxy):
    """``relays`` is what each relay does, by its name in ``[vpn.exits]``.

    ``sites`` has ``(relay, "host:port")`` for each site a relay was asked for.
    ``resolve`` is a resolver for the relays' names, each lookup taking
    ``lookup_seconds``. With that longer than ``silence``, a caller that connects
    before it looks up loses its connection.
    """

    def __init__(self, far_port=None, relays=None, *, silence=1.0, lookup_seconds=0.0, **options):
        self.relays = dict(relays or {})
        self.lookup_seconds = lookup_seconds
        self.looked_up = []
        self.sites = []
        self._addresses = {name: f"10.124.0.{number}" for number, name in enumerate(self.relays, 1)}
        self._listeners = {}
        for name in self.relays:
            listener = socket.create_server(("127.0.0.1", 0))
            self._listeners[name] = listener
            threading.Thread(target=self._serve_relay, args=(name, listener), daemon=True).start()
        super().__init__(far_port, silence=silence, **options)

    def relay_target(self, name):
        """What the VPN's proxy is asked for when a read goes by this relay."""
        return f"{self._addresses[name]}:{RELAY_PROXY_PORT}"

    def resolve(self, host, port):
        self.looked_up.append(host)
        time.sleep(self.lookup_seconds)
        return [address for name, address in self._addresses.items() if relay_proxy_host(name) == host]

    def _relay_at(self, target):
        return next((name for name in self.relays if self.relay_target(name) == target), None)

    def reply_to(self, target):
        if not target.startswith("10."):
            return super().reply_to(target)
        does = self.relays.get(self._relay_at(target), DEAD)
        if does == DEAD:
            return UNAVAILABLE
        return None if does == STALLED else ACCEPTED

    def port_for(self, target):
        relay = self._relay_at(target)
        return super().port_for(target) if relay is None else self._listeners[relay].getsockname()[1]

    def _serve_relay(self, name, listener):
        while True:
            try:
                client, _ = listener.accept()
            except OSError:
                return
            self._held.append(client)
            threading.Thread(target=self._speak_socks, args=(name, client), daemon=True).start()

    def _speak_socks(self, name, client):
        try:
            greeting = _exactly(client, 3)
            if self.relays[name] == NOT_SOCKS:
                client.sendall(b"HTTP/1.1 400 Bad Request\r\n\r\n")
                client.close()
                return
            if greeting != b"\x05\x01\x00":
                client.sendall(b"\x05\xff")
                client.close()
                return
            client.sendall(b"\x05\x00")
            self.sites.append((name, _asked_for(client)))
            if self.relays[name] == SILENT_SITE:
                return
            if self.relays[name] == REFUSED_SITE or self.far_port is None:
                client.sendall(b"\x05\x06\x00" + _UNSET_ADDRESS)
                client.close()
                return
            far = socket.socket()
            self._held.append(far)
            far.connect(("127.0.0.1", self.far_port))
            client.sendall(b"\x05\x00\x00" + _UNSET_ADDRESS)
            threading.Thread(target=_pump, args=(client, far), daemon=True).start()
            _pump(far, client)
        except OSError:
            pass

    def close(self):
        for listener in self._listeners.values():
            stop_listening(listener)
        super().close()


def _asked_for(client):
    """``host:port`` out of a SOCKS5 connect request, a name written as it came."""
    kind = _exactly(client, 4)[3]
    if kind == 3:
        host = _exactly(client, _exactly(client, 1)[0]).decode("latin-1")
    else:
        host = str(ipaddress.ip_address(_exactly(client, 4 if kind == 1 else 16)))
    return f"{host}:{int.from_bytes(_exactly(client, 2), 'big')}"


def _exactly(client, count):
    data = b""
    while len(data) < count:
        more = client.recv(count - len(data))
        if not more:
            raise ConnectionError("the client hung up")
        data += more
    return data
