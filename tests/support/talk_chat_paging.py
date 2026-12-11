"""Talk's chat read, paged the way `ChatController::receiveMessages` pages it.

It reads up to `limit` comments past `lastKnownMessageId` (forward with
`lookIntoFuture=1`, backward without), drops the expired and invisible ones from
the body, and names the last comment it read in `X-Chat-Last-Given`. An empty
window is a 304. A body can therefore come back short, or empty, with more
comments after it, which is what ISSUE-1235 turned on.
"""

import httpx

from istota.config import Config
from istota.nextcloud.talk import TalkClient


def chat_handler(comments: list[int], hidden: set[int]):
    """An `httpx.MockTransport` handler over comment ids, some of them hidden."""
    def handler(request: httpx.Request) -> httpx.Response:
        params = request.url.params
        limit = min(200, int(params["limit"]))
        last_known = params.get("lastKnownMessageId")
        if params["lookIntoFuture"] == "1":
            window = [c for c in comments if c > int(last_known)][:limit]
        else:
            older = [c for c in comments if last_known is None or c < int(last_known)]
            window = sorted(older, reverse=True)[:limit]
        if not window:
            return httpx.Response(304)
        visible = [
            {"id": c, "actorId": "alice", "actorType": "users",
             "message": f"m{c}", "messageType": "comment", "messageParameters": {}}
            for c in window if c not in hidden
        ]
        return httpx.Response(
            200,
            json={"ocs": {"meta": {"status": "ok", "statuscode": 200}, "data": visible}},
            headers={"X-Chat-Last-Given": str(window[-1])},
        )
    return handler


def client_over(config: Config, comments: list[int], hidden: set[int]) -> TalkClient:
    """A real `TalkClient` whose chat reads go to `chat_handler`."""
    talk = TalkClient(config)
    talk._client = httpx.AsyncClient(
        transport=httpx.MockTransport(chat_handler(comments, hidden)),
    )
    return talk
