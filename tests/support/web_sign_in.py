"""Signing in through the sign-in pages' JSON calls, as the pages do.

The pages are SvelteKit routes (`web/src/routes/(public)/login`, `auth/sign-in-code`,
`auth/reset`, `auth/set-password`, `auth/local`, and the iOS app's approve page
`auth/mobile/authorize/[request]`); each reads its CSRF token from
the signed-out context call and posts JSON with it and the page's own origin. The plain functions take an async
httpx client on the ASGI app, whose base URL is the site's origin; the `*_sync`
ones take the deployment tiers' sync clients, which reach nginx at a published
port and so are handed the site's origin by the caller.
"""

from __future__ import annotations

CONTEXT = "/istota/public/api/context"
SIGN_IN = "/istota/public/api/sign-in"
CODE_REQUEST = "/istota/public/api/sign-in-code/request"
CODE = "/istota/public/api/sign-in-code"
RESET = "/istota/public/api/reset"
SET_PASSWORD = "/istota/public/api/set-password"
LOCAL_SIGN_IN = "/istota/public/api/local-sign-in"
MOBILE_APPROVE = "/istota/public/api/mobile-approve"


def origin(client) -> dict[str, str]:
    url = client.base_url
    return {"Origin": f"{url.scheme}://{url.netloc.decode('ascii')}"}


async def context(client, page: str = "login"):
    return await client.get(CONTEXT, params={"page": page})


async def csrf(client, page: str = "login", key: str = "csrf") -> str:
    return (await context(client, page)).json()[key]


async def post(client, path: str, body: dict, token: str):
    return await client.post(path, json=body, headers={**origin(client), "X-CSRF-Token": token})


async def sign_in(client, email: str, password: str, *, params: dict | None = None):
    """Open the sign-in page (``params`` its query), then post the password form."""
    await client.get("/istota/login", params=params or {})
    return await post(client, SIGN_IN, {"email": email, "password": password}, await csrf(client))


async def request_code(client, email: str, *, params: dict | None = None):
    await client.get("/istota/login", params=params or {})
    token = await csrf(client, "login", "code_csrf")
    return await post(client, CODE_REQUEST, {"email": email}, token)


async def enter_code(client, code: str):
    return await post(client, CODE, {"code": code}, await csrf(client, "sign-in-code"))


async def request_reset(client, email: str):
    return await post(client, RESET, {"email": email}, await csrf(client, "reset"))


async def peek_link(client, token: str):
    """An emailed set-password link's view: ``pending`` with its ``purpose``, or ``dead``."""
    return await client.get(SET_PASSWORD, params={"token": token})


async def set_password(client, token: str, password: str, confirm: str | None = None):
    """Post the set-password form for ``token``; the answer is ``redirect`` on success."""
    body = {"token": token, "password": password,
            "confirm_password": password if confirm is None else confirm}
    return await post(client, SET_PASSWORD, body, await csrf(client, "set-password"))


async def local_sign_in(client, code: str, *, page_origin: str | None = None):
    """The Mac app's page: its token from the context, then the fragment's code.

    The app opens ``http://localhost:<port>``, so a client whose base URL says
    https passes that page's own origin as ``page_origin``.
    """
    token = await csrf(client, "local")
    headers = {"Origin": page_origin} if page_origin else origin(client)
    return await client.post(LOCAL_SIGN_IN, json={"code": code}, headers={**headers, "X-CSRF-Token": token})


async def mobile_approval(client, request_id: str):
    """The iOS app's approve page's view: who is signed in, for which installation."""
    return await client.get(MOBILE_APPROVE, params={"request": request_id})


async def approve_mobile(client, request_id: str, *, page_origin: str | None = None):
    """The iOS app's approve page: its token from the context, then the approval."""
    token = await csrf(client, "mobile-approve")
    headers = {"Origin": page_origin} if page_origin else origin(client)
    return await client.post(MOBILE_APPROVE, json={"request": request_id},
                             headers={**headers, "X-CSRF-Token": token})


def post_sync(client, path: str, body: dict, token: str, origin: str):
    return client.post(path, json=body, headers={"Origin": origin, "X-CSRF-Token": token})


def csrf_sync(client, page: str = "login", key: str = "csrf") -> str:
    answer = client.get(CONTEXT, params={"page": page})
    assert answer.status_code == 200, answer.text
    return answer.json()[key]


def sign_in_sync(client, email: str, password: str, origin: str):
    """Open the sign-in page and post the password form; the answer is ``redirect`` on success."""
    assert client.get("/istota/login").status_code == 200
    return post_sync(client, SIGN_IN, {"email": email, "password": password}, csrf_sync(client), origin)


def request_code_sync(client, email: str, origin: str):
    assert client.get("/istota/login").status_code == 200
    return post_sync(client, CODE_REQUEST, {"email": email}, csrf_sync(client, "login", "code_csrf"), origin)


def enter_code_sync(client, code: str, origin: str):
    return post_sync(client, CODE, {"code": code}, csrf_sync(client, "sign-in-code"), origin)


def redirected(response) -> bool:
    """Whether a sign-in answered with the page's navigation, as a success does."""
    return response.status_code == 200 and response.json().get("state") == "redirect"


async def step_up(client, action: str, password: str) -> dict:
    """The ``step_up`` proof a signed-in user's account password gives for ``action``."""
    response = await client.post("/istota/api/settings/step-up", json={"action": action, "method": "password"},
                                 headers=origin(client))
    assert response.status_code == 200, response.text
    return {"request_id": response.json()["request_id"], "password": password}
