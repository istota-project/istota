"""Auth message content and the shared SMTP boundary."""

import html
import logging

import pytest

from istota.config import Config
from tests.support.mail_sends import capture_sends


@pytest.mark.parametrize("builder,ttl,unit", [("build_enrol_email", 168, "hours"),
                                               ("build_reset_email", 1, "hour")])
def test_bodies_carry_same_link_and_escape_html(builder, ttl, unit):
    from istota.webui import auth_mail as web_auth_mail
    link = "https://bot.example.com/istota/auth/set-password?token=example&other=value"
    subject, plain, rich = getattr(web_auth_mail, builder)("Example bot", "<Alice>", link, ttl)
    assert "Example bot" in subject
    assert link in plain and html.escape(link, quote=True) in rich
    assert "<Alice>" in plain and "&lt;Alice&gt;" in rich
    assert f"{ttl} {unit}" in plain


def test_sign_in_code_mail_carries_a_code_and_no_link():
    from istota.webui import auth_mail as web_auth_mail
    subject, plain, rich = web_auth_mail.build_sign_in_code_email("Example <bot>", "<Alice>", "042917", 10)
    # In the subject and alone on a line: what one-time-code autofill reads from Mail.
    assert subject == "042917 is your Example <bot> sign-in code"
    assert "\n042917\n" in plain and "042917" in rich
    assert "http" not in plain and "href" not in rich
    assert "10 minutes" in plain and "ignore" in plain.lower()
    assert "<Alice>" in plain and "&lt;Alice&gt;" in rich and "Example &lt;bot&gt;" in rich


def test_every_auth_mail_uses_the_shared_template():
    from istota.mail.html_template import STYLES
    from istota.webui import auth_mail as web_auth_mail
    from tests.support.html_mail import TEMPLATE_STYLES, style_values
    link = "https://bot.example.com/istota/auth/set-password?token=example"
    bodies = {
        "enrol": web_auth_mail.build_enrol_email("Bot", "Alice", link, 168)[2],
        "reset": web_auth_mail.build_reset_email("Bot", "Alice", link, 1)[2],
        "code": web_auth_mail.build_sign_in_code_email("Bot", "Alice", "042917", 10)[2],
        "step_up": web_auth_mail.build_step_up_email("Bot", "Alice", "042917", "export", 10, None)[2],
        "export": web_auth_mail.build_export_notice_email("Bot", "Alice", "now", None, "")[2],
    }
    code_style = f"{STYLES['p']};{web_auth_mail._CODE_STYLE}"
    for name, rich in bodies.items():
        assert rich.startswith("<!DOCTYPE html>"), name
        assert set(style_values(rich)) <= TEMPLATE_STYLES | {code_style}, name
    # Both code mails set the code apart the same way.
    for name in ("code", "step_up"):
        assert f'<p style="{code_style}"><strong>042917</strong></p>' in bodies[name]


def test_disabled_mail_returns_false_and_logs(caplog):
    from istota.webui.auth_mail import send_auth_email
    config = Config()
    config.email.enabled = False
    with capture_sends() as sends:
        assert not send_auth_email(config, "alice@example.com", "Subject", "Plain", "HTML")
    assert len(sends) == 0
    assert "not configured" in caplog.text and "alice@example.com" not in caplog.text


def test_send_is_system_mail_from_the_bot_with_both_parts(caplog):
    from istota.webui.auth_mail import send_auth_email
    config = Config()
    config.email.enabled = True
    config.email.bot_email = "bot@example.com"
    with caplog.at_level(logging.INFO, logger="istota.mail.send"), capture_sends() as sends:
        assert send_auth_email(config, "alice@example.com", "Subject", "Plain", "HTML")
    assert sends.mail.to == ("alice@example.com",)
    assert (sends.mail.body, sends.mail.html_body) == ("Plain", "HTML")
    assert sends.sender.kind == "bot" and sends.sender.from_addr == "bot@example.com"
    assert "mail.send system caller=auth_mail recipients=1" in caplog.text


def test_a_failed_send_is_false_and_logs_nothing_private(caplog):
    from istota.webui.auth_mail import send_auth_email
    config = Config()
    config.email.enabled = True
    config.email.bot_email = "bot@example.com"
    with capture_sends(side_effect=RuntimeError("private token or address")):
        assert not send_auth_email(config, "alice@example.com", "Subject", "Plain", "HTML")
    assert "private token" not in caplog.text and "alice@example.com" not in caplog.text
