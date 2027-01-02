"""The quoted history of a mail (`reading/quotes.py`, `folding.py`)."""

import time
from pathlib import Path

import pytest

from istota.reading.profiles import LETTER, NEWSLETTER, POST
from istota.reading.quotes import new_text, split_new_text
from istota.reading.render import Body, Options, render
from istota.reading.sanitize import html_to_text

MAILS = Path(__file__).parent / "fixtures/mail_html"
CLIENTS = [
    "gmail", "apple_mail", "outlook_desktop", "outlook_web", "thunderbird", "yahoo", "proton",
]

OLD = "Zorg, when did we last meet them?"


class TestAttributionLines:
    """What is above the cut authorizes sends, so a wrong cut matters both ways."""

    @pytest.mark.parametrize("attribution", [
        "W dniu 5.01.2026 o 12:00, Jan Morgen pisze:",
        "W dniu pon., 5 sty 2026 o 12:00 Jan Morgen <jan@example.com> napisał(a):",
        "W dniu poniedziałek Hanna <hanna@example.com> napisała:",
        "pon., 5 sty 2026 o 12:00 Jan Morgen <jan@example.com> napisał(a):",
        "El lun, 5 ene 2026 a las 12:00, Carmen Sol (<carmen@example.com>) escribió:",
        "EL 5/1/26 A LAS 12:00, CARMEN SOL ESCRIBIÓ:",
        "Il giorno lun 5 gen 2026 alle ore 12:00 Gina Lollo <gina@example.com> ha scritto:",
        "Il 05/01/2026 12:00, Gina Lollo ha scritto: ",
        # Wrapped, the evidence on either line.
        "W dniu 5.01.2026 r.\nJan Morgen pisze:",
        "W dniu poniedziałek, Jan Morgen\n<jan@example.com>\nnapisał(a):",
        "pon., 5 sty 2026 o 12:00 Jan Morgen\n<jan@example.com> napisał(a):",
        "2026-01-05 12:00 Jan Morgen\nnapisał:",
        "El lun, 5 ene 2026 a las 12:00 p. m.\nCarmen Sol escribió:",
        "Il lunedì, Gina Lollo\n<gina@example.com> ha scritto:",
    ])
    def test_the_history_below_one_is_cut(self, attribution):
        body = f"Ok.\n\n{attribution}\n{OLD}"
        assert new_text(body) == "Ok.\n"
        assert split_new_text(body) == ("Ok.", f"{attribution}\n{OLD}")

    @pytest.mark.parametrize("body", [
        "Il medico ha scritto:", "El profesor escribió:", "Mama napisała:", "W dniu ślubu Jan pisze:",
        "W sprawie faktury 12/2026 Anna napisała:", "O 12:00 Jan napisał:",
        # No line above is where one of these began.
        "Il 5 maggio siamo usciti.\nPoi Gina ha scritto:",
        "El lunes 5 fuimos al puerto.\nCarmen escribió:",
        "El 5 de enero\nEl profesor escribió:",
        "Spotkanie jest 5 maja\nMama napisała:", "12 osób przyszło, a\nMama napisała:",
        # Another language's first line.
        "On 5 May we met\nGina ha scritto:", "Il 5 maggio\nCarmen escribió:",
        "> Il 5 maggio\nGina ha scritto:",
    ])
    def test_an_ordinary_sentence_cuts_nothing(self, body):
        body = f"{body}\n{OLD}"
        assert split_new_text(body) == (body, "")

    def test_one_inside_a_quote_does_not_end_the_answers(self):
        body = "> pon., 5 sty 2026 Jan napisał(a):\n> Kiedy?\nJutro."
        assert new_text(body) == "Jutro."

    @pytest.mark.parametrize("line", [
        "Am " + "schrieb " * 100_000, "a" + " " * 800_000 + "x:", "W dniu " + "napisał (a) " * 60_000 + ":",
        "El 5\n" * 100_000, "-" * 800_000, "_" * 800_000 + "x",
    ], ids=lambda line: line[:8])
    def test_a_long_line_is_linear(self, line):
        started = time.monotonic()
        split_new_text(line)
        assert time.monotonic() - started < 4


def _letter(html, subject="Re: Harbour"):
    return render(Body(html, None), Options(LETTER, subject=subject))


def _fixture(name):
    return (MAILS / f"{name}.html").read_text(encoding="utf-8")


class TestEachClient:
    @pytest.mark.parametrize("client", CLIENTS)
    def test_the_trailing_history_of_a_reply_is_folded(self, client):
        mail = _letter(_fixture(f"{client}_reply"))
        assert "Thursday works for me." in mail.html
        assert "Shall we meet" in mail.quoted_html and "Shall we meet" not in mail.html
        # With the line that says whose it is.
        assert "Tomas Belmondo" in mail.quoted_html and "Tomas Belmondo" not in mail.html
        assert "Shall we meet" in mail.text
        # A signature on either side of the quote is the sender's.
        assert "Jeanne Mistral" in mail.html or client not in ("gmail", "outlook_web", "thunderbird")

    @pytest.mark.parametrize("client", CLIENTS)
    def test_an_inline_reply_keeps_what_it_answers(self, client):
        mail = _letter(_fixture(f"{client}_inline"))
        assert mail.quoted_html == ""
        words = html_to_text(mail.html)
        assert words.index("See below") < words.index("Shall we meet") < words.index("After eight")

    @pytest.mark.parametrize("client", CLIENTS)
    def test_a_forward_is_the_message(self, client):
        # Outlook has the same header over a reply, so there the subject tells.
        subject = "FW: Timetable" if client.startswith("outlook") else "Timetable"
        mail = _letter(_fixture(f"{client}_forward"), subject)
        assert mail.quoted_html == "" and "The boat leaves at nine." in mail.html

    @pytest.mark.parametrize("profile", [NEWSLETTER, POST], ids=lambda p: p.name)
    def test_a_newsletter_and_a_post_keep_theirs(self, profile):
        mail = render(Body(_fixture("gmail_reply"), None), Options(profile))
        assert mail.quoted_html == "" and "Shall we meet" in mail.html


QUOTE = '<blockquote type="cite">old</blockquote>'
ATTRIBUTION = "On 5 Jan, Tomas wrote:"


class TestWhatIsFolded:
    @pytest.mark.parametrize("html, above, quoted", [
        (f"<p>new</p>{QUOTE}", "<p>new</p>", "<blockquote>old</blockquote>"),
        # The attribution in the middle of a line's markup, and wrapped.
        (f"<div>new<br><br>On 5 Jan, <a href='mailto:t@x.test'>Tomas</a> wrote:<br>{QUOTE}</div>",
         "<div>new<br><br><br></div>", f"<div>{ATTRIBUTION}</div><blockquote>old</blockquote>"),
        (f"<p>new</p><div>On 5 Jan, Tomas</div><div>wrote:</div>{QUOTE}", "<p>new</p>",
         "<div>On 5 Jan, Tomas</div><div>wrote:</div><blockquote>old</blockquote>"),
        # A client nobody marked its quote, known by the line above it.
        (f"<p>new</p><p>{ATTRIBUTION}</p><blockquote>old</blockquote>", "<p>new</p>",
         f"<div>{ATTRIBUTION}</div><blockquote>old</blockquote>"),
        ("<p>new</p><p>-----Original Message-----</p><blockquote>old</blockquote>", "<p>new</p>",
         "<div>-----Original Message-----</div><blockquote>old</blockquote>"),
        # Two at the end, and the signature goes above them.
        (f"<p>new</p>{QUOTE}<div>{ATTRIBUTION}</div>{QUOTE}", "<p>new</p>",
         f"<blockquote>old</blockquote><div>{ATTRIBUTION}</div><blockquote>old</blockquote>"),
        (f"<p>new</p>{QUOTE}<div>-- <br>Jeanne<br><img src='https://x.test/l.png'></div>",
         '<p>new</p><div>-- <br>Jeanne<br><img src="https://x.test/l.png"></div>',
         "<blockquote>old</blockquote>"),
        (f"<p>new</p>{QUOTE}<div class='moz-signature'>Jeanne</div>",
         "<p>new</p><div>Jeanne</div>", "<blockquote>old</blockquote>"),
        # Nothing anybody sees comes after it.
        (f"<p>new</p>{QUOTE}<p>&nbsp;</p><p hidden>x</p><img src='https://x.test/p' width=1 height=1>",
         "<p>new</p>", "<blockquote>old</blockquote>"),
        # A picture is a message.
        (f"<img src='https://x.test/a.jpg'>{QUOTE}", '<img src="https://x.test/a.jpg">',
         "<blockquote>old</blockquote>"),
        # Answered line by line above, and the rest left at the end.
        (f"<p>see</p>{QUOTE}<p>new</p><blockquote type=cite>rest</blockquote>",
         "<p>see</p><blockquote>old</blockquote><p>new</p>", "<blockquote>rest</blockquote>"),
    ])
    def test_the_trailing_quote(self, html, above, quoted):
        mail = _letter(html)
        assert (mail.html, mail.quoted_html) == (above, quoted)

    def test_outlooks_first_element_is_enough(self):
        history = (
            '<div id="appendonsend"></div><div style="border-top:1px solid"><b>From:</b> Tomas<br>'
            "<b>Date:</b> Monday</div><p>old</p>"
        )
        mail = _letter(f"<p>new</p>{history}")
        assert mail.html == "<p>new</p>" and mail.quoted_html.endswith("<p>old</p>")

    def test_a_reply_to_a_forward_is_a_reply(self):
        html = f"<p>new</p>{ATTRIBUTION}<blockquote type=cite>---------- Forwarded message ---------<br>old</blockquote>"
        assert _letter(html, "Re: Fwd: Harbour").html == "<p>new</p>"


class TestWhatIsNotFolded:
    """Each of these would hide words that are the message."""

    @pytest.mark.parametrize("html", [
        # Nothing of the sender's above it, or only a signature.
        QUOTE, f"<p>&nbsp;</p><hr>{QUOTE}", f"<div>{ATTRIBUTION}</div>{QUOTE}",
        f"<div class='gmail_signature'>Jeanne</div>{QUOTE}", f"<p>-- </p><p>Jeanne</p>{QUOTE}",
        f"<p hidden>new</p>{QUOTE}", f"<p style='font-size:0'>new</p>{QUOTE}",
        # Words or a picture after it.
        f"<p>new</p>{QUOTE}<p>answer</p>", f"<p>new</p>{QUOTE}answer",
        f"<p>new</p>{QUOTE}<img src='https://x.test/a.jpg'>",
        f"<p>-- </p><p>new</p>{QUOTE}<p>answer</p>",
        # A passage the sender cites.
        "<p>new</p><blockquote>old</blockquote>",
        "<p>new</p><p>On the pier Tomas wrote:</p><blockquote>old</blockquote>",
        "<p>new</p><p>________________</p><blockquote>old</blockquote>",
        # A forward in an element that marks a quote, in other words too.
        "<p>new</p><blockquote type=cite><div>Anfang der weitergeleiteten Nachricht:</div>old</blockquote>",
        "<p>new</p><div class=gmail_quote><div class=gmail_attr>---- Mensaje reenviado ----</div>old</div>",
        "<p>new</p><div class=gmail_quote><div class=gmail_attr>Od: Jan</div>old</div>",
        "<p>new</p><p>---------- Forwarded message ---------</p><p>old</p>" + QUOTE,
        # Not a header, only a rule or a frame around the sender's own words.
        "<p>new</p><div style='border-top:1px solid'>From: here to there</div><p>old</p>",
        "<p>new</p><div style='border:1px solid'>From: Tomas<br>Sent: Monday</div><p>old</p>",
        "<p>new</p><div id=appendonsend></div><p>Harbour Ltd, 1 Pier Road</p>",
    ])
    def test_it_all_stays(self, html):
        mail = _letter(html)
        assert mail.quoted_html == ""
        unseen = "hidden" in html or "font-size:0" in html
        for word in ("new", "old", "answer", "Jeanne", "Harbour Ltd"):
            assert word in mail.html or word not in html or (word == "new" and unseen)

    @pytest.mark.parametrize("subject", [
        "FW: x", "Fwd: x", "fwd: Re: x", "WG: x", "TR : x", "RV: x", "PD: x", "I: x", "[EXT] FW: x",
    ])
    @pytest.mark.parametrize("name", ["outlook_desktop_forward", "outlook_web_forward", "apple_mail_reply"])
    def test_a_forwards_subject(self, name, subject):
        assert _letter(_fixture(name), subject).quoted_html == ""


@pytest.mark.parametrize("html", [
    "<blockquote>" * 190 + "x" + "</blockquote>" * 190 + "<blockquote>y</blockquote>" * 40_000,
    "<p>x</p>" + "<div class=gmail_quote>y" * 190 + "<blockquote>z</blockquote>" * 40_000,
    "<p>x</p>" + "<div class=yahoo_quoted><blockquote></blockquote>y" * 90 + "<i>z</i>" * 40_000,
    "<p>x</p>" + "<div style='border-top:1px solid'>" * 190 + "From:<br>" * 40_000,
    "<p>x</p>" + "<div><div id=divRplyFwdMsg></div></div>" * 20_000,
    "<div>" * 190 + "<div id=divRplyFwdMsg></div>" + "</div>" * 190 + "<i></i>" * 40_000,
    "<p>x</p>" + "<i>On 5</i>" * 40_000 + "<blockquote>y</blockquote>",
    "<p>x</p>" + "<div id=appendonsend>y</div>" * 40_000,
], ids=range(8))
def test_folding_is_linear(html):
    started = time.monotonic()
    _letter(html)
    # A second alone; the rest is room for a busy machine.
    assert time.monotonic() - started < 20
