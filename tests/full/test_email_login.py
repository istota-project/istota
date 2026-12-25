"""Email sign-in through nginx, delivered SMTP mail, and the shipped CLI."""

from __future__ import annotations

import re
import secrets
import subprocess
import time
import tomllib

import httpx
import pytest

from testbed.services import mail
from testbed.stack import CONTAINER_CONFIG
from tests.support import web_sign_in as page

pytestmark = pytest.mark.full


def _delivered_code(service, since: int, recipient: str) -> str:
    deadline = time.monotonic() + 45
    while time.monotonic() < deadline:
        with service.session(mail.EXTERNAL_ADDRESS) as inbox:
            for message in inbox.fetch_new_since(since):
                if recipient not in message.recipients or not message.subject.endswith(" sign-in code"):
                    continue
                # A multipart sign-in mail's text part arrives with CRLF line ends.
                codes = re.findall(r"^(\d{6})\r?$", message.body_text, re.M)
                assert len(codes) == 1, "Delivered sign-in mail must carry one code on its own line"
                assert "http" not in message.body_text, "A sign-in mail must not carry a link (ISSUE-574)"
                assert message.subject.startswith(codes[0])
                return codes[0]
        time.sleep(0.5)
    pytest.fail("No sign-in email delivered to the recipient over Maddy IMAP")


@pytest.mark.profile("full")
def test_delivered_sign_in_code_and_password_login(stack):
    # Distinct recipient plus an IMAP watermark exclude background mail and
    # messages left by another scenario on the session-scoped full stack.
    user_id = "email-login-" + secrets.token_hex(4)
    address = f"{user_id}@ext.test"
    command = ["uv", "run", "istota", "-c", CONTAINER_CONFIG, "auth"]
    seeded = stack.exec(command + ["add", user_id, "--email", address, "--create-user"])
    assert seeded.returncode == 0, seeded.stderr

    port = stack.published_port("nginx", 80)
    origin = f"http://127.0.0.1:{port}"
    # The pages post with the site's own origin, which `_verify_origin` compares with `Host`.
    site = "http://" + tomllib.loads(stack.exec(["cat", CONTAINER_CONFIG]).stdout)["site"]["hostname"]
    host = {"Host": site.removeprefix("http://")}
    service = stack.service("mail")
    with service.session(mail.EXTERNAL_ADDRESS) as inbox:
        since = max(inbox.uids(), default=0)

    try:
        with httpx.Client(base_url=origin, timeout=30, trust_env=False, headers=host) as browser:
            context = browser.get(page.CONTEXT, params={"page": "login"})
            assert context.status_code == 200
            assert {"nextcloud", "email"} <= set(context.json()["methods"])
            requested = page.request_code_sync(browser, address, site)
            assert requested.status_code == 200 and requested.json()["state"] == "sent"
            assert browser.get("/istota/auth/sign-in-code").status_code == 200
            assert browser.get("/istota/api/me").status_code == 401
            code = _delivered_code(service, since, address)

            # The code is bound to the browser that asked: another client that
            # started its own request cannot spend it.
            with httpx.Client(base_url=origin, timeout=30, trust_env=False, headers=host) as other:
                assert page.request_code_sync(other, "someone-else@ext.test", site).json()["state"] == "sent"
                stolen = page.enter_code_sync(other, code, site)
                assert stolen.status_code == 400
                assert other.get("/istota/api/me").status_code == 401

            signed_in = page.enter_code_sync(browser, code, site)
            assert page.redirected(signed_in), signed_in.text
            me = browser.get("/istota/api/me")
            assert me.status_code == 200
            assert me.json()["username"] == user_id
            assert me.json()["auth"] == {"method": "email", "email": address, "can_change_password": False,
                                         "can_set_password": True}
            replayed = page.enter_code_sync(browser, code, site)
            assert replayed.status_code in (400, 403)

        # Operator recovery: the CLI prints a code for the user's own pending
        # request, which still works only in the browser that made it.
        with httpx.Client(base_url=origin, timeout=30, trust_env=False, headers=host) as browser:
            requested = page.request_code_sync(browser, address, site)
            assert requested.status_code == 200
            printed = stack.exec(command + ["sign-in-code", user_id])
            assert printed.returncode == 0, printed.stderr
            code = re.search(r"code=(\d{6})", printed.stdout)[1]
            signed_in = page.enter_code_sync(browser, code, site)
            assert page.redirected(signed_in), signed_in.text
            assert browser.get("/istota/api/me").status_code == 200

            password = secrets.token_urlsafe(24)
            changed = subprocess.run(
                stack.args + ["exec", "-T", "daemon", "istota-drop", *command, "set-password", user_id, "--password-stdin"],
                input=password + "\n", text=True, capture_output=True, timeout=60,
            )
            assert changed.returncode == 0, changed.stderr
            assert browser.get("/istota/api/me").status_code == 401

        with httpx.Client(base_url=origin, timeout=30, trust_env=False, headers=host) as browser:
            signed_in = page.sign_in_sync(browser, address, password, site)
            assert page.redirected(signed_in), signed_in.text
            me = browser.get("/istota/api/me")
            assert me.status_code == 200
            assert me.json()["username"] == user_id
            assert me.json()["auth"] == {"method": "email", "email": address, "can_change_password": True,
                                         "can_set_password": False}
    finally:
        removed = stack.exec(command + ["remove", user_id])
        assert removed.returncode == 0, removed.stderr
