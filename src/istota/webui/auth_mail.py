"""Auth-link and sign-in code messages and synchronous delivery for CLI and web callers."""

from __future__ import annotations

from datetime import datetime, timezone
from html import escape
import logging
from typing import TYPE_CHECKING

from istota.mail.html_template import open_tag, wrap_document

if TYPE_CHECKING:
    from istota.config import Config

logger = logging.getLogger(__name__)

_CODE_STYLE = "font-size:1.5em;letter-spacing:0.2em"


def _p(inner: str, extra_style: str = "") -> str:
    """One paragraph; ``inner`` must already be escaped."""
    return open_tag("p", extra_style) + inner + "</p>"


def _message(bot_name: str, display_name: str, link: str, action: str, detail: str) -> tuple[str, str, str]:
    subject = f"{bot_name}: {action}"
    greeting = f"Hello {display_name}," if display_name else "Hello,"
    plain = f"{greeting}\n\n{action} for {bot_name}:\n\n{link}\n\n{detail}\n"
    html = wrap_document("\n".join([
        _p(escape(greeting)),
        _p(f"{escape(action)} for {escape(bot_name)}:"),
        _p(f'<a href="{escape(link, quote=True)}">{escape(action)}</a>'),
        _p(escape(detail)),
    ]))
    return subject, plain, html


def build_enrol_email(bot_name: str, display_name: str, link: str, ttl_hours: int) -> tuple[str, str, str]:
    return _message(bot_name, display_name, link, "Set your password",
                    f"This link expires in {ttl_hours} hours. If you did not expect this invitation, you can ignore it.")


def build_reset_email(bot_name: str, display_name: str, link: str, ttl_hours: int) -> tuple[str, str, str]:
    unit = "hour" if ttl_hours == 1 else "hours"
    return _message(bot_name, display_name, link, "Reset your password",
                    f"This link expires in {ttl_hours} {unit}. If you did not request it, you can ignore it.")


def build_sign_in_code_email(bot_name: str, display_name: str, code: str, ttl_minutes: int) -> tuple[str, str, str]:
    """A code, never a link: it opens wherever the mail is read and is useless there (ISSUE-574).

    The code sits in the subject and alone on its own line, which is what lets
    Apple's one-time-code autofill offer it from Mail.
    """
    subject = f"{code} is your {bot_name} sign-in code"
    greeting = f"Hello {display_name}," if display_name else "Hello,"
    detail = (f"Enter it on the {bot_name} sign-in screen where you asked for it. It expires in "
              f"{ttl_minutes} minutes and works only there. Never type it into a page you did not "
              "open yourself. If you did not request it, you can ignore this email.")
    plain = f"{greeting}\n\nYour {bot_name} sign-in code is:\n\n{code}\n\n{detail}\n"
    html = wrap_document("\n".join([
        _p(escape(greeting)),
        _p(f"Your {escape(bot_name)} sign-in code is:"),
        _p(f"<strong>{escape(code)}</strong>", _CODE_STYLE),
        _p(escape(detail)),
    ]))
    return subject, plain, html


def can_send(config: Config) -> bool:
    """Whether this install can mail an auth message at all: the rule `send_auth_email` applies."""
    return bool(config.email.enabled)


def send_auth_email(config: Config, to: str, subject: str, plain: str, html: str) -> bool:
    """Send both parts; never log recipient, token or SMTP exception text.

    Every auth mail goes out here, marked (`mail.marks`) so that no task reads it
    out of the mailbox it arrives in.
    """
    if not can_send(config):
        logger.warning("Auth email is not configured")
        return False
    try:
        from istota.mail.marks import AUTH_HEADER
        from istota.mail.send import OutboundMail, bot_sender, deliver
        from istota.mail.support import get_email_config
        from istota.skills.email import _address_domain, _generate_message_id

        email_config = get_email_config(config)
        message_id = _generate_message_id(_address_domain(email_config.bot_email))
        _record_sent_id(config, message_id)
        # Sent before an identity has a user, so the seam is given none.
        deliver(
            config, user_id="", sender=bot_sender(email_config),
            mail=OutboundMail(to=(to,), subject=subject, body=plain, html_body=html,
                              message_id=message_id, headers=((AUTH_HEADER, "1"),)),
            origin="system", limited=False, system_caller="auth_mail",
        )
        return True
    except Exception:
        logger.warning("Auth email could not be sent")
        return False


def _record_sent_id(config: Config, message_id: str) -> None:
    """Record the id before the send, so no copy arrives ahead of it. A failure
    costs one of the two marks, not the mail: the header is still set."""
    from istota import db
    from istota.mail import marks

    if not db.database_present(config.db_path):
        return
    longest_link_hours = max(config.web.auth_enrol_ttl_hours, config.web.auth_reset_ttl_hours)
    keep_days = max(marks.AUTH_ID_KEEP_DAYS, longest_link_hours // 24 + 1)
    try:
        with db.get_db(config.db_path, busy_timeout_ms=5000) as conn:
            marks.record_auth_mail(conn, message_id, keep_days=keep_days)
    except Exception as e:
        logger.warning("Auth email id could not be recorded: %s", type(e).__name__)


def build_step_up_email(bot_name: str, display_name: str, code: str, action_label: str,
                        ttl_minutes: int, ip: str | None) -> tuple[str, str, str]:
    greeting = f"Hello {display_name}," if display_name else "Hello,"
    detail = (f"Use this code to {action_label}. It expires in {ttl_minutes} minutes. "
              f"Requested from {ip or 'an unknown address'}. "
              "If you did not ask for this, someone is signed in as you: sign out everywhere in Settings → Account.")
    return (f"{code} is your {bot_name} confirmation code",
            f"{greeting}\n\n{code}\n\n{detail}\n",
            wrap_document("\n".join([
                _p(escape(greeting)),
                _p(f"<strong>{escape(code)}</strong>", _CODE_STYLE),
                _p(escape(detail)),
            ])))


def build_number_hold_email(bot_name: str, display_name: str, code: str,
                            ttl_minutes: int) -> tuple[str, str, str]:
    """The code that says a held WhatsApp number is still its user's (#1384)."""
    greeting = f"Hello {display_name}," if display_name else "Hello,"
    lead = (f"The WhatsApp number {bot_name} knows you by was set up on another phone or account, "
            f"so {bot_name} has stopped answering it. If that was you, reply with this code in your "
            f"WhatsApp chat with {bot_name}:")
    detail = (f"It expires in {ttl_minutes} minutes. Do not give the code to anyone who asks for it. "
              "If you did not set up a new phone, the number may belong to somebody else now: do not "
              "use the code, and tell the person who runs this install.")
    return (f"{code} is your {bot_name} code to confirm your WhatsApp number",
            f"{greeting}\n\n{lead}\n\n{code}\n\n{detail}\n",
            wrap_document("\n".join([
                _p(escape(greeting)),
                _p(escape(lead)),
                _p(f"<strong>{escape(code)}</strong>", _CODE_STYLE),
                _p(escape(detail)),
            ])))


def build_address_change_email(bot_name: str, display_name: str, changed_by: str, when: str,
                               ip: str | None) -> tuple[str, str, str]:
    """For the address that was replaced. The new one is left out: the reader may be somebody else."""
    greeting = f"Hello {display_name}," if display_name else "Hello,"
    source = f" from {ip}" if ip else ""
    detail = (f"The email address you sign in to {bot_name} with was changed by {changed_by} at {when}{source}. "
              "This address does not sign in any more. "
              f"If you did not expect this, tell the person who runs this {bot_name} right away.")
    return (f"{bot_name}: Your sign-in address was changed", f"{greeting}\n\n{detail}\n",
            wrap_document(_p(escape(greeting)) + "\n" + _p(escape(detail))))


def notify_address_changed(config: Config, old_address: str, display_name: str, *, changed_by: str,
                           ip: str | None = None) -> bool:
    """Tell ``old_address`` that it stopped being a sign-in address; quiet where no mail is set up."""
    if not can_send(config):
        return False
    when = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    return send_auth_email(config, old_address, *build_address_change_email(
        config.bot_name, display_name, changed_by, when, ip))


def build_new_browser_email(bot_name: str, display_name: str, detail: str) -> tuple[str, str, str]:
    greeting = f"Hello {display_name}," if display_name else "Hello,"
    return (f"{bot_name}: New sign-in to your account", f"{greeting}\n\n{detail}\n",
            wrap_document(_p(escape(greeting)) + "\n" + _p(escape(detail))))


def build_export_notice_email(bot_name: str, display_name: str, when: str,
                              ip: str | None, user_agent: str) -> tuple[str, str, str]:
    greeting = f"Hello {display_name}," if display_name else "Hello,"
    detail = (f"Your credentials were exported at {when} from {ip or 'an unknown address'}. "
              f"Browser: {user_agent or 'unknown'}. "
              "If this was not you, sign out everywhere in Settings → Account and change the passwords in the export.")
    return (f"{bot_name}: Your credentials were exported", f"{greeting}\n\n{detail}\n",
            wrap_document(_p(escape(greeting)) + "\n" + _p(escape(detail))))
