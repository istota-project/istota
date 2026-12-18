"""An ``httpx.AsyncClient`` stand-in for the provider suites.

Set on a provider's ``_client``. ``FakeClient.stream`` hands back one canned
``FakeStreamResponse`` (or raises the given exception) and records every
request body and path it was given, so a test can read what went on the wire.
"""

import httpx


class FakeStreamResponse:
    def __init__(self, status_code, body=b"", lines=None, headers=None):
        self.status_code = status_code
        self._body = body
        self._lines = lines or []
        self.headers = httpx.Headers(headers or {})

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def aread(self):
        return self._body

    async def aiter_lines(self):
        for line in self._lines:
            yield line


class FakeClient:
    def __init__(self, response=None, raise_exc=None):
        self._response = response
        self._raise = raise_exc
        self.bodies: list[dict] = []
        self.paths: list[str] = []

    def stream(self, *a, **k):
        self.bodies.append(k.get("json"))
        self.paths.append(a[1] if len(a) > 1 else k.get("url"))
        if self._raise:
            raise self._raise
        return self._response
