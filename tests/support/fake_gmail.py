"""One Gmail mailbox, behind the read half of its REST API.

It follows what Gmail documents: ``history.list`` names the records after an id
and answers 404 when that id is too old, ``messages.list`` answers newest first
and leaves out the trash and spam, and a label nobody has is a 400. Anything
that is not a GET fails the test that sent it.
"""

from __future__ import annotations

import base64
import re
import threading
from contextlib import contextmanager
from email.message import EmailMessage
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx

OWNER = "alice@mailbox.example"


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def newsletter(
    *, sender="Harbour Notes <notes@harbour.example.com>", subject="Issue 12",
    html="<p>Good morning from the harbour.</p>", plain="", headers=(),
) -> EmailMessage:
    message = EmailMessage()
    message["From"], message["To"], message["Subject"] = sender, OWNER, subject
    for name, value in headers:
        message[name] = value
    if plain or not html:
        message.set_content(plain)
        if html:
            message.add_alternative(html, subtype="html")
    else:
        message.set_content(html, subtype="html")
    return message


class FakeGmail:
    page_size = 100

    def __init__(self, address: str = OWNER) -> None:
        self.address = address
        self.labels = [
            {"id": "INBOX", "name": "INBOX", "type": "system"},
            {"id": "Label_1", "name": "Newsletters", "type": "user"},
            {"id": "Label_2", "name": "Private", "type": "user"},
        ]
        self.messages: dict[str, dict] = {}
        self.attachments: dict[str, bytes] = {}
        self.history: list[dict] = []
        self.history_id = 1000
        self.oldest_history = 0
        self.calls: list[httpx.Request] = []
        # Path suffix to a status, or to a function of the request.
        self.failures: dict[str, object] = {}

    # -- the mailbox

    def add(self, message, *, labels=("INBOX", "Label_1"), at=1_772_362_800, mid=None) -> str:
        """Deliver a message, by default under the Newsletters label."""
        mid = mid or f"{0x18c000 + len(self.messages):x}"
        self.messages[mid] = {
            "id": mid, "threadId": mid, "labelIds": list(labels), "snippet": "",
            "sizeEstimate": 1000, "internalDate": str(at * 1000),
            "payload": self._payload(message),
        }
        self._record(messagesAdded=[{"message": self._ref(mid)}])
        return mid

    def label(self, mid: str, label: str = "Label_1") -> None:
        self.messages[mid]["labelIds"].append(label)
        self._record(labelsAdded=[{"message": self._ref(mid), "labelIds": [label]}])

    def unlabel(self, mid: str, label: str = "Label_1") -> None:
        self.messages[mid]["labelIds"].remove(label)

    def expire_history(self) -> None:
        self.history_id += 1
        self.oldest_history = self.history_id

    def _record(self, **change) -> None:
        self.history_id += 10
        self.history.append({"id": str(self.history_id), **change})

    def _ref(self, mid: str) -> dict:
        return {"id": mid, "threadId": mid, "labelIds": list(self.messages[mid]["labelIds"])}

    def _payload(self, part) -> dict:
        found = {
            "mimeType": part.get_content_type(), "filename": part.get_filename() or "",
            "headers": [{"name": k, "value": str(v)} for k, v in part.items()], "body": {},
        }
        if part.is_multipart():
            found["parts"] = [self._payload(p) for p in part.get_payload()]
            return found
        data = part.get_payload(decode=True) or b""
        if found["filename"]:
            name = f"att{len(self.attachments)}"
            self.attachments[name] = data
            found["body"] = {"attachmentId": name, "size": len(data)}
        else:
            found["body"] = {"data": _b64(data), "size": len(data)}
        return found

    # -- the API

    def client(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self.answer))

    @contextmanager
    def served(self):
        """The same mailbox on loopback, for a poll in another process. Yields
        what stands in for ``gmail_api.API_BASE``."""
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                answer = fake.answer(httpx.Request(
                    "GET", f"http://127.0.0.1{self.path}", headers=dict(self.headers)))
                self.send_response(answer.status_code)
                self.send_header("Content-Length", str(len(answer.content)))
                self.end_headers()
                self.wfile.write(answer.content)

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/gmail/v1/users/me/"
        finally:
            server.shutdown()
            server.server_close()
            worker.join(5)

    def asked(self, what: str) -> list[httpx.Request]:
        """The requests to ``history``, ``labels``, ``profile``, ``messages``
        (a listing) or ``message`` (one, attachments included)."""
        pattern = {"message": r"/me/messages/.+"}.get(what, rf"/me/{what}")
        return [c for c in self.calls if re.search(pattern + "$", c.url.path)]

    def answer(self, request: httpx.Request) -> httpx.Response:
        assert request.method == "GET", f"{request.method} {request.url.path}"
        assert request.headers["authorization"].startswith("Bearer ")
        self.calls.append(request)
        path = request.url.path.removeprefix("/gmail/v1/users/me/")
        for suffix, failure in self.failures.items():
            if path.endswith(suffix):
                failure = failure(request) if callable(failure) else failure
                if failure is not None:
                    return httpx.Response(failure, text=f"backend error for {self.address}")
        params = request.url.params
        if path == "profile":
            return self._json(emailAddress=self.address, historyId=str(self.history_id))
        if path == "labels":
            return self._json(labels=self.labels)
        if path == "history":
            return self._history(params)
        if path == "messages":
            return self._list(params)
        _, mid, *rest = path.split("/")
        if mid not in self.messages:
            return httpx.Response(404)
        if rest:
            data = self.attachments[rest[1]]
            return self._json(size=len(data), data=_b64(data))
        return self._json(**self.messages[mid])

    @staticmethod
    def _json(**body) -> httpx.Response:
        return httpx.Response(200, json=body)

    def _knows(self, label: str) -> bool:
        return any(known["id"] == label for known in self.labels)

    def _history(self, params) -> httpx.Response:
        start, label = int(params["startHistoryId"]), params["labelId"]
        if start < self.oldest_history:
            return httpx.Response(404)
        if not self._knows(label):
            return httpx.Response(400)
        kinds = {"messageAdded": "messagesAdded", "labelAdded": "labelsAdded"}
        wanted = [kinds[kind] for kind in params.get_list("historyTypes")]
        records = [
            record for record in self.history
            if int(record["id"]) > start and any(
                label in change["message"]["labelIds"]
                for kind in wanted for change in record.get(kind, [])
            )
        ]
        return self._page(params, "history", records, historyId=str(self.history_id))

    def _list(self, params) -> httpx.Response:
        [label] = params.get_list("labelIds")
        if not self._knows(label):
            return httpx.Response(400)
        after = re.fullmatch(r"after:(\d+)", params.get("q", ""))
        since = int(after.group(1)) if after else 0
        found = [
            {"id": mid, "threadId": mid} for mid, message in reversed(self.messages.items())
            if label in message["labelIds"] and not {"TRASH", "SPAM"} & set(message["labelIds"])
            and int(message["internalDate"]) // 1000 >= since
        ]
        return self._page(params, "messages", found)

    def _page(self, params, name, items, **more) -> httpx.Response:
        at = int(params.get("pageToken") or 0)
        end = at + min(self.page_size, int(params.get("maxResults") or self.page_size))
        body = {name: items[at:end], **more}
        if not body[name]:
            del body[name]
        if end < len(items):
            body["nextPageToken"] = str(end)
        return self._json(**body)
