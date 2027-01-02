"""Which feed a message belongs to, and which mail is left out."""

from datetime import datetime, timezone

import pytest

from istota.feeds import db as feeds_db
from istota.feeds.mail.clean import clean_mail
from istota.feeds.mail.identity import (
    SKIP_AUTH,
    SKIP_TRANSACTIONAL,
    Identity,
    is_confirmation,
    mail_identity,
    skip_reason,
)
from istota.feeds.sources import add_source, list_mail_feeds, route_identity, split_mail_feed

NOW = datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc)


def _headers(**values):
    return {name.replace("_", "-"): [value] for name, value in values.items()}


class TestIdentity:
    @pytest.mark.parametrize("list_id, expected", [
        ("Harbour Notes <harbour.example.com>", Identity("list:harbour.example.com", "Harbour Notes")),
        ('"Harbour, Notes" <Harbour.Example.COM>', Identity("list:harbour.example.com", "Harbour, Notes")),
        ("harbour <harbour.example.com>", Identity("list:harbour.example.com", "harbour")),
        ("5280 Tides <5280.example.com>", Identity("list:5280.example.com", "5280 Tides")),
        # Folded, as a header parser may leave it.
        ("Harbour\r\n Notes <harbour.\r\n example.com>", Identity("list:harbour.example.com", "Harbour Notes")),
    ])
    def test_a_list_id_with_a_phrase(self, list_id, expected):
        assert mail_identity(_headers(list_id=list_id, **{"from": "x@example.com"})) == expected

    @pytest.mark.parametrize("list_id", [
        "<8b7a1e2f1fmc.1234567.list-id.example.net>",
        "8b7a1e2f1fmc list <8b7a1e2f1fmc.1234567.list-id.example.net>",
        "8b7a1e2f1fmc.1234567.list-id.example.net <8b7a1e2f1fmc.1234567.list-id.example.net>",
        "news-2024-08a1 <8b7a1e2f1fmc.1234567.list-id.example.net>",
        "news@example.net <8b7a1e2f1fmc.1234567.list-id.example.net>",
        "8b7a1e2f1fmc.1234567.list-id.example.net",
    ])
    def test_a_phrase_that_is_an_id_is_not_a_title(self, list_id):
        found = mail_identity(_headers(
            list_id=list_id, **{"from": '"Harbour Notes" <news@example.com>'},
        ))
        assert found == Identity("list:8b7a1e2f1fmc.1234567.list-id.example.net", "Harbour Notes")

    def test_mailchimp_adds_letters_to_the_id_in_the_phrase(self):
        found = mail_identity(_headers(
            list_id="8b7a1e2f1fmc list <8b7a1e2f1f.1234567.list-id.example.net>",
            **{"from": '"Harbour Notes" <news@example.com>'},
        ))
        assert found == Identity("list:8b7a1e2f1f.1234567.list-id.example.net", "Harbour Notes")

    def test_substack_is_one_mail_feed_under_varying_from_names(self):
        found = {
            mail_identity(_headers(
                list_id="<slowcinema.substack.com>", **{"from": f"{name} <slowcinema@substack.com>"},
            ))
            for name in ("Slow Cinema", "Barbarella Kane from Slow Cinema", "Slow Cinema Podcast")
        }
        assert {identity.value for identity in found} == {"list:slowcinema.substack.com"}

    @pytest.mark.parametrize("name, text, title", [
        ("Slow Cinema", "", "Slow Cinema"),
        ("Barbarella Kane from Slow Cinema", "", "Slow Cinema"),
        ('Barbarella Kane from \\"Slow Cinema...\\"', "", "Slow Cinema..."),
        ("Barbarella Kane", "You're currently a free subscriber to Slow Cinema.... For the full experience, upgrade",
         "Slow Cinema..."),
        ("Barbarella Kane", "Join the chat for Slow Cinema now in the Substack app", "Slow Cinema"),
        ("Barbarella Kane", "the end. Subscribe to Slow Cinema to unlock the rest. Become", "Slow Cinema"),
        ("kane@example.com", "", "slowcinema"),
        ("", "", "slowcinema"),
    ])
    def test_a_substack_feed_has_the_name_of_the_newsletter(self, name, text, title):
        headers = _headers(
            list_id="<slowcinema.substack.com>", **{"from": f'"{name}" <slowcinema@substack.com>'},
        )
        assert mail_identity(headers, text).title == title

    def test_a_newsletter_with_from_in_its_name(self):
        headers = _headers(
            list_id="<lettersfromtheharbour.substack.com>",
            **{"from": "Letters from the Harbour <x@substack.com>"},
        )
        assert mail_identity(headers).title == "Letters from the Harbour"

    @pytest.mark.parametrize("sender, expected", [
        ('"Harbour Notes" <News@Example.com>', Identity("from:news@example.com", "Harbour Notes")),
        ("news@example.com", Identity("from:news@example.com", "news@example.com")),
        ("", Identity("from:unknown sender", "unknown sender")),
    ])
    def test_without_a_list_id_the_sender(self, sender, expected):
        assert mail_identity(_headers(**{"from": sender})) == expected

    def test_an_empty_list_id_is_none(self):
        found = mail_identity(_headers(list_id=" <> ", **{"from": "news@example.com"}))
        assert found.value == "from:news@example.com"

    def test_no_headers(self):
        assert mail_identity({}).value == "from:unknown sender"


def test_one_address_with_two_mail_feeds_splits_on_a_footer_line(tmp_path):
    """The line that tells them apart is one the cleaning removes."""
    def issue(letter):
        return clean_mail(
            f"<p>Words of this issue.</p><p>You get <b>{letter}</b>&nbsp;weekly. "
            '<a href="https://click.example.net/1">Unsubscribe</a></p>',
            "", own_address="reader@example.com",
        )

    path = tmp_path / "feeds.db"
    feeds_db.init_db(path)
    who = mail_identity(_headers(**{"from": "Pier Press <news@example.com>"}))
    with feeds_db.connect(path) as conn:
        source = add_source(conn, "gmail:Newsletters")

        def route(letter):
            return route_identity(
                conn, source.id, identity=who.value, title=who.title, subject="This week",
                text=issue(letter).text, now=NOW,
            )

        first = route("Harbour Notes")
        [mail_feed] = list_mail_feeds(conn, source.id)
        split_mail_feed(conn, mail_feed.id, match_text="You get The Weekly Ledger weekly", title="The Weekly Ledger")
        assert route("Harbour Notes") == first
        assert route("The Weekly Ledger") != first
    assert "Weekly Ledger" not in issue("The Weekly Ledger").html


AUTH = [
    "Sign in to Example", "Log in to Example", "Your login link", "Your Example sign-in link",
    "Here is your magic link", "Your verification code", "Example verification code: 123456",
    "123456 is your Example code", "Your one-time password", "Reset your password",
    "Password reset request", "Confirm your email address", "Verify your account",
    "[Example] Your security code", "Re: Your login code", "Finish signing in to Example",
]
TRANSACTIONAL = [
    "Your receipt from Example", "Your receipt from Example #1234-5678", "Your Example receipt",
    "Your invoice is ready", "Receipt #1234", "Receipt for your payment to Example",
    "Invoice", "Invoice INV-0042", "Invoice from Example", "New invoice from Example", "Payment failed",
    "Payment failed for Example", "Your payment was declined", "Payment received",
    "Order confirmation", "Payment confirmation", "Thank you for your purchase",
    "Your card was declined", "Update your payment method",
    "Your Example subscription will renew soon", "[Example] Your receipt from Example",
]
ISSUES = [
    "Receipts of the week", "Receipts", "The receipts are in", "What your receipt says about you",
    "Your receipts, please", "Invoice of the month", "Invoices and other love letters",
    "Invoice from the future", "Receipt for a lost decade", "Payment is political",
    "How payment failed the ferry", "Payments, explained", "The invoice nobody sent",
    "Signs in to the harbour", "How to sign in to a hotel that has no desk", "Code of the sea",
    "Verification is hard", "Your password is a poem", "Magic links between the islands",
    "Log in the fire", "In order: confirmation bias", "2026 is your year", "This week", "",
]


class TestSkipReason:
    @pytest.mark.parametrize("subject", AUTH)
    @pytest.mark.parametrize("skip_transactional", [True, False])
    def test_sign_in_mail_is_skipped_unless_the_source_keeps_it(self, subject, skip_transactional):
        headers = _headers(subject=subject)
        assert skip_reason(headers, skip_transactional=skip_transactional) == SKIP_AUTH
        assert skip_reason(
            headers, skip_auth=False, skip_transactional=skip_transactional) is None

    @pytest.mark.parametrize("subject", [
        "$30.00 payment to Example Inc. was unsuccessful", "30,00 € payment to Example was unsuccessful again",
        "Your payment for Harbour Notes was unsuccessful",
    ])
    def test_a_failed_payment_is_skipped_from_a_mailing_list_too(self, subject):
        headers = _headers(subject=subject, list_id="<harbour.example.com>")
        assert skip_reason(headers) == SKIP_TRANSACTIONAL
        assert skip_reason(headers, skip_transactional=False) is None

    @pytest.mark.parametrize("subject", TRANSACTIONAL)
    def test_receipts_are_skipped_unless_the_source_keeps_them(self, subject):
        headers = _headers(subject=subject)
        assert skip_reason(headers) == SKIP_TRANSACTIONAL
        assert skip_reason(headers, skip_transactional=False) is None

    @pytest.mark.parametrize("subject", ISSUES)
    def test_near_misses_are_issues(self, subject):
        assert skip_reason(_headers(subject=subject)) is None

    @pytest.mark.parametrize("subject", AUTH + TRANSACTIONAL)
    def test_mail_with_a_list_id_is_always_an_issue(self, subject):
        headers = _headers(subject=subject, list_id="<harbour.example.com>")
        assert skip_reason(headers) is None
        assert skip_reason(_headers(subject=subject, list_id="Harbour Notes")) is None

    def test_no_subject(self):
        assert skip_reason({}) is None


class TestConfirmations:
    @pytest.mark.parametrize("subject", [
        "Confirm your subscription",
        "Please confirm your subscription to Harbour Notes",
        "please, confirm your Harbour Notes subscription",
        "Re: [Harbour] Confirm your subscription",
        "Verify your email",
        "Verify your e-mail address",
        "Confirm your new email address",
        "Activate your registration",
        "Complete your sign-up",
        "Complete your Harbour Notes sign up",
    ])
    @pytest.mark.parametrize("list_id", ["", "Harbour Notes <harbour.example.com>"])
    def test_a_mail_that_asks_for_a_click(self, subject, list_id):
        assert is_confirmation(_headers(subject=subject, list_id=list_id))

    @pytest.mark.parametrize("subject", [
        "Confirm nothing",
        "Your subscription, explained",
        "How to confirm your subscription",
        "Confirm your sign-in",
        "Confirm your seat at the harbour dinner",
        "Complete your collection of tide tables with a subscription",
        "Activate your inner emailer",
        "Confirmed: your subscription",
        "",
    ])
    def test_any_other_is_an_issue(self, subject):
        assert not is_confirmation(_headers(subject=subject))

    def test_no_subject(self):
        assert not is_confirmation({})
