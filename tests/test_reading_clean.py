"""Cleaning a mail or a post before it is sanitized (`reading/clean.py`,
`render.py`). Without a profile a case is about a newsletter."""

import ast
import re
import time
from pathlib import Path

import pytest

from istota.feeds.image_urls import stored_fields
from istota.lib.mail_links import strip_tracking_params
from istota.reading import clean
from istota.reading.clean import clean_mail
from istota.reading.profiles import LETTER, NEWSLETTER, POST
from istota.reading.render import Body, Options, render
from istota.reading.sanitize import sanitize_html

SRC = Path(__file__).resolve().parent.parent / "src" / "istota"
READER = "reader@example.com"


def _html(html, plain="", **kwargs):
    return clean_mail(html, plain, own_address=READER, **kwargs).html


def _render(html, plain="", *, profile=NEWSLETTER, **kwargs):
    return render(Body(html, plain), Options(profile, own_address=READER, **kwargs))


def _stored(html, plain="", **kwargs):
    """The body as the reader gets it, after the steps an RSS body takes."""
    return stored_fields(_render(html, plain, **kwargs).html)


ISSUE = """<!DOCTYPE html PUBLIC "-//W3C//DTD XHTML 1.0 Transitional//EN" "x.dtd">
<html><head><title>Harbour Notes</title><style>td { color: red }</style></head>
<body style="margin:0">
<!--[if mso]><table><tr><td>For Outlook</td></tr></table><![endif]-->
<div style="display:none;max-height:0px;overflow:hidden">Boats, tides and a lost key &zwnj;&nbsp;&zwnj;&nbsp;</div>
<table role="presentation" width="100%"><tbody><tr><td align="center">
  <table width="600"><tbody>
    <tr><td>Trouble reading? <a href="https://click.example.net/x9">View this email in your browser</a></td></tr>
    <tr><td style="font-size:0px;padding:20px"><div style="font-size:15px">
      <h1>The tide table</h1>
      <p>Barbarella Kane walked the pier for a week, and wrote down what
      the water did. <a href="https://click.example.net/c?url=https%3A%2F%2Fexample.com%2Ftides%3Futm_source%3Dmail%26page%3D2">Read her notes</a> before the next spring tide.</p>
      <img src="https://example.com/pier.jpg" width="560" alt="The pier">
      <table><tr><th>Day</th><th>High</th></tr><tr><td>Monday</td><td>04:10</td></tr></table>
    </div></td></tr>
    <tr><td>&nbsp;</td></tr>
    <tr><td><p>Sent to reader@example.com by Harbour Notes, 1 Pier Road. <a href="https://click.example.net/u7">Unsubscribe</a></p></td></tr>
  </tbody></table>
</td></tr></tbody></table>
<img src="https://click.example.net/p/33" width="1" height="1">
</body></html>"""


class TestAnIssue:
    def test_what_is_left_is_the_article(self):
        cleaned = clean_mail(ISSUE, "", own_address=READER)
        body = _stored(ISSUE)
        assert body.content_text == (
            "The tide table Barbarella Kane walked the pier for a week, and wrote down what "
            "the water did. Read her notes before the next spring tide. Day High Monday 04:10"
        )
        assert 'href="https://example.com/tides?page=2"' in body.content_html
        assert body.image_urls == ["https://example.com/pier.jpg"]
        assert cleaned.web_url == "https://click.example.net/x9"

    def test_the_uncleaned_text_keeps_what_the_cleaning_took(self):
        text = clean_mail(ISSUE, "Plain  part\nhere", own_address=READER).text
        assert "Boats, tides and a lost key" in text
        assert "Sent to reader@example.com by Harbour Notes, 1 Pier Road. Unsubscribe" in text
        assert text.endswith("Plain part here")
        assert "color" not in text and "Outlook" not in text


class TestHidden:
    @pytest.mark.parametrize("attribute", [
        'style="display:none"', 'style="DISPLAY : NONE !important; color:red"',
        'style="visibility:hidden"', 'style="max-height:0"', 'style="max-height:0px"',
        'style="opacity:0"', 'style="opacity:0.0"', 'style="mso-hide:all"',
        'style="font-size:0"', 'style="font-size:0px"', "hidden", 'hidden=""',
    ])
    def test_hidden_text_is_removed(self, attribute):
        out = _html(f"<div {attribute}>preview <b>text</b></div><p>shown</p>")
        assert out == "<p>shown</p>"

    @pytest.mark.parametrize("style", [
        "display:block", "max-height:100px", "opacity:0.9", "font-size:10px", "opacity:",
    ])
    def test_shown_text_stays(self, style):
        assert "words" in _html(f'<div style="{style}">words</div>')

    def test_a_cell_of_font_size_zero_keeps_what_is_sized_in_it(self):
        """How common mail builders close the gaps between columns."""
        out = _html(
            '<table><tr><td style="font-size:0">gap'
            '<div style="font-size:100%">still none</div>'
            '<div style="font-size:16px">shown <b>too</b></div>'
            '<img src="https://example.com/a.jpg"></td></tr></table>'
        )
        assert "shown <b>too</b>" in out and "a.jpg" in out
        assert "gap" not in out and "still none" not in out

    def test_of_two_style_attributes_the_first_counts(self):
        assert _html('<p style="display:none" style="">a</p><p>b</p>') == "<p>b</p>"


class TestPixels:
    @pytest.mark.parametrize("attributes", [
        'src="https://example.com/a.gif" width="1"',
        'src="https://example.com/a.gif" height="1px" width="600"',
        'src="https://example.com/a.gif" width="32"',
        'src="https://example.com/a.gif" style="width:1px;height:1px"',
        'src="https://example.com/a.gif" style="height: 0"',
        'src="https://example.com/wf/open?upn=abc"',
        'src="https://example.com/track/open.php?u=1"',
        'src="https://example.com/open?token=abc"',
        'src="https://example.com/e/o/abcdef"',
        'src="https://example.com/images/spacer.gif"',
        'src=""', 'alt="no source"',
    ])
    def test_a_pixel_is_removed(self, attributes):
        assert _html(f"<p>words</p><img {attributes}>") == "<p>words</p>"

    @pytest.mark.parametrize("attributes", [
        'src="https://example.com/a.jpg"',
        'src="https://example.com/a.jpg" width="33" height="200"',
        'src="https://example.com/a.jpg" width="20%" style="width:100%;height:auto"',
        'src="https://example.com/open-water.jpg"',
        'src="https://example.com/open/harbour.jpg"',
        'src="https://example.com/photo/o.jpg"',
    ])
    def test_a_picture_stays(self, attributes):
        assert "<img" in _html(f"<p>words</p><img {attributes}>")


def _substack(transforms, name="a_1100x600.jpeg"):
    source = f"https%3A%2F%2Fsubstack-post-media.s3.amazonaws.com%2Fpublic%2Fimages%2F{name}"
    return f"https://substackcdn.com/image/fetch/$s_!AbCd!,{transforms},f_auto,q_auto:good/{source}"


class TestSubstack:
    PHOTO = _substack("x", "photo_400x400.jpeg").replace(",x,", ",")
    LOGO = _substack("w_72,h_72,c_fill")
    BANNER = _substack("w_1100,c_limit", "banner_1100x220.png")
    FIRST = _substack("w_1100,c_limit", "first.jpeg")
    SECOND = _substack("w_1100,c_limit", "second.jpeg")
    BUTTON = (
        "https://substackcdn.com/image/fetch/$s_!AbCd!,w_366,c_limit,f_auto/"
        "https%3A%2F%2Fsubstack.com%2Fimg%2Femail%2Fstart-your-substack-button%402x.png"
    )
    TITLE = (
        '<h1><a href="https://substack.com/app-link/post?publication_id=1&amp;post_id=2">'
        "The tide table</a></h1>"
    )

    def _post(self, *pictures, above=(), end="", **kwargs):
        body = "".join(f'<div><img src="{src}"></div><p>words</p>' for src in pictures)
        head = "".join(f'<div><a href="https://example.com/"><img src="{src}"></a></div>' for src in above)
        byline = f'<a href="https://substack.com/@kane"><img src="{self.PHOTO}"></a>'
        foot = f'<p><a href="https://example.com/start"><img src="{self.BUTTON}"></a></p>'
        head += '<div>Forwarded this email? <a href="https://example.com/s">Subscribe here</a> for more</div>'
        app = '<div><a href="https://open.substack.com/pub/kane/p/tide">READ IN APP</a></div>'
        bar = "".join(
            f'<div><a href="https://substack.com/app-link/post?post_id=2">{label}</a></div>'
            for label in ("Like", "Comment")
        )
        html = f"{head}{self.TITLE}<h3>A subtitle</h3><div>{byline}</div><div>Dec 25</div>{app}{body}{end}{bar}"
        return _stored(html + "<p>© 2026 Barbarella Kane</p><p>1 Pier Road</p>" + foot, **kwargs)

    @pytest.mark.parametrize("above", ["", "LOGO", "BANNER"])
    def test_the_first_picture_of_the_text_leads(self, above):
        post = self._post(self.FIRST, self.SECOND, above=[getattr(self, above)] if above else [])
        assert post.image_urls == [self.FIRST]
        assert post.content_html.count("<img") == 1
        assert self.SECOND in post.content_html

    def test_the_text_starts_below_the_title(self):
        post = self._post(self.FIRST, above=[self.BANNER])
        assert post.content_text == "The tide table A subtitle words"
        assert self._post(self.FIRST, subject="The tide table").content_text == "A subtitle words"

    @pytest.mark.parametrize("end", [
        '<p>You\'re currently a free subscriber to <a href="https://example.com/">Harbour Notes</a>. '
        'For the full experience, <a href="https://example.com/u">upgrade your subscription.</a></p>'
        '<p><a href="https://example.com/u"><span>Upgrade to paid</span></a></p>',
        "<h3>Invite your friends and earn rewards</h3><p>If you enjoy Harbour Notes, share it with "
        "your friends and earn rewards when they subscribe.</p>",
        "<p>Thanks for reading Harbour Notes! Subscribe for free to receive new posts and support my work.</p>",
    ])
    def test_an_offer_is_left_out(self, end):
        post = self._post(self.FIRST, subject="The tide table", end=end)
        assert post.content_text == "A subtitle words"
        assert "<p></p>" not in post.content_html and "<h3></h3>" not in post.content_html

    @pytest.mark.parametrize("line", [
        "Subscribe to Harbour Notes to unlock the rest.", "Keep reading with a 7-day free trial",
    ])
    def test_a_post_cut_off_says_so(self, line):
        end = (
            f'<h2>{line}</h2><p>Become a paying subscriber.</p><p><a href="https://example.com/u">'
            "Start trial</a></p><h3>A subscription gets you:</h3><ul><li>All posts</li></ul>"
        )
        post = self._post(self.FIRST, subject="The tide table", end=end)
        assert post.content_text == f"A subtitle words {line}"

    def test_the_words_of_the_author_stay(self):
        end = (
            '<p>Please <a href="https://example.com/s">share</a> this, or '
            '<a href="https://example.com/p">subscribe</a>.</p><p>I read in app stores.</p>'
        )
        post = self._post(self.FIRST, subject="The tide table", end=end)
        assert post.content_text == "A subtitle words Please share this, or subscribe . I read in app stores."

    def test_a_chat_thread_is_its_message(self):
        html = (
            "<div><p>Barbarella Kane just started a thread</p></div>"
            '<p>Join the chat for <a href="https://example.com/">Harbour Notes</a> now in the '
            '<a href="https://substack.com/app/app-store-redirect">Substack app</a>.</p>'
            "<div>From the Harbour Notes chat</div>"
            "<div><strong>Barbarella Kane</strong> <span>High water at noon.</span></div>"
            '<div><a href="https://open.substack.com/chat/posts/1">Join chat</a></div>'
        )
        assert _html(html) == "<div> <span>High water at noon.</span></div>"

    def test_another_publisher_keeps_its_words(self):
        html = '<p>Kane just started a thread</p><p><a href="https://example.com/">Share</a></p>'
        assert _html(html) == html

    def test_a_post_with_no_picture_has_none(self):
        post = self._post(above=[self.LOGO])
        assert post.image_urls == []
        assert "<img" not in post.content_html

    def test_the_only_picture_leads_from_above_the_title(self):
        assert self._post(above=[self.BANNER]).image_urls == [self.BANNER]

    def test_a_picture_before_a_heading_of_the_text_stays(self):
        html = f'<img src="{self.FIRST}"><h1>Part one</h1><img src="{self.SECOND}">'
        assert _html(html) == html

    @pytest.mark.parametrize("src", [
        _substack("w_188,c_limit"), _substack("w_1300,h_650,c_fill"), _substack("w_140,c_limit"),
        "https://substackcdn.com/image/youtube/w_728,c_limit/l_play,w_120/abc",
        "https://substackcdn.com/image/fetch/",
        "https://example.com/image/fetch/f_auto/a.jpg",
    ])
    def test_a_picture_of_the_text_stays(self, src):
        assert "<img" in _html(f'<p>words</p><img src="{src}">')


class TestSemafor:
    PICTURE = "https://img.semafor.com/0a1b-1340x760.png?w=1152"
    SHARE = "".join(
        f'<div><a href="https://semafor.com/s/a"><img src="https://static.semafor.com/_app/static/images/{name}.png"></a></div>'
        for name in ("x-post", "email-link", "link")
    )
    AD = (
        '<div><a href="https://sli.semafor.com/click?s=1"><img src="https://sli.semafor.com/imp?s=1"></a></div>'
    )
    MASTHEAD = (
        '<div><img src="https://img.semafor.com/0c0d-1200x195.png"></div><div>Oslo</div><div>December 17, 2026</div>'
        '<div><a href="https://semafor.com/s/b"><span>Sign up for our free email briefings</span><span>→</span></a></div>'
    )
    FOOTER = (
        "<div>You’re receiving this email because you signed up for briefings.</div>"
        '<div><a href="https://www.liveintent.com/ad-choices/"><img src="https://c.licasd.com/ads/1/2.png"></a></div>'
    )

    def _item(self, label, text):
        return f"<div><span>↓</span></div><div><span>{label}</span></div>{text}{self.SHARE}"

    def test_the_items_are_left(self):
        post = _stored(
            f'{self.MASTHEAD}{self.AD}<h2>The World Today</h2><img src="{self.PICTURE}">'
            + self._item("1", "<h2>High water</h2><p>The pier flooded.</p>"
                "<p>For the latest from the coast, subscribe to Semafor’s "
                '<a href="https://semafor.com/s/c">Energy briefing</a>. →</p>')
            + self.AD + self._item("Plug", "<p>Read a magazine.</p>")
            + self._item("Flagging", "<p>12</p><p>A vote on Monday.</p>") + self.FOOTER
        )
        assert post.image_urls == [self.PICTURE]
        assert post.content_text == (
            "The World Today High water The pier flooded. Flagging 12 A vote on Monday."
        )
        assert "<img" not in post.content_html and "<p></p>" not in post.content_html

    def test_another_publisher_keeps_its_words(self):
        html = "<div>↓</div><div>1</div><p>You’re receiving this email because you asked.</p>"
        assert _html(html) == html

    @pytest.mark.parametrize("src", [
        "https://img.semafor.com/0a1b-5320x3992.png?rect=0,1,5320,3990",
        "https://img.semafor.com/0a1b.png", "https://example.com/0a1b-1200x100.png",
    ])
    def test_a_picture_of_the_text_stays(self, src):
        assert "<img" in _html(f'<p>words</p><img src="{src}">')


class TestTheServicesThatSendNewsletters:
    """Mailchimp, Buttondown and beehiiv (``publishers/platforms.py``)."""

    ADDRESS = "<p>Harbour Notes</p><p>12 Quay Street</p><p>Port Example</p>"

    def _text(self, html, subject="Low tide"):
        return " | ".join(_stored(html, subject=subject).content_text.split("\n"))

    def _post(self, html, subject="Low tide"):
        return _stored(html, subject=subject)

    def test_mailchimp(self):
        post = self._post(
            '<p>NOTE: This may be cut short. <a href="https://mailchi.mp/harbour/12">View it in full</a>.</p>'
            '<p>If a friend forwarded it to you, <a href="https://harbour.us2.list-manage.com/subscribe">'
            "subscribe here</a>.</p>"
            "<p>The water was low.</p>"
            "<p><em>Copyright © 2026 Harbour Notes</em></p><p>Our mailing address is:</p>" + self.ADDRESS +
            "<p>Want to change how you receive these emails?</p>"
            '<img src="https://cdn-images.mailchimp.com/monkey_rewards/a.png">')
        assert post.content_text.strip() == "The water was low."
        assert post.image_urls == []

    def test_a_long_reason_for_the_mail_starts_the_footer(self):
        text = self._text(
            '<p>The <a href="https://us.list-manage.com/a">water</a> was low.</p>'
            f"<p>You're receiving this email because you subscribed. {'It comes on Sundays. ' * 30}</p>"
            + self.ADDRESS)
        assert text.strip() == "The water was low."

    def test_buttondown(self):
        text = self._text(
            "<h1>Harbour Notes</h1><p>A blog about tides.</p><h2>Low tide</h2><p>The water was low.</p>"
            "<h2>Share and subscribe:</h2>"
            '<p>Received this email from a friend? <a href="https://buttondown.com/harbour">Subscribe here.</a></p>'
            '<p>Powered by <a href="https://buttondown.com/refer/harbour">Buttondown</a>.</p>',
            subject="[Harbour Notes] Low tide")
        assert text.strip() == "The water was low."

    def test_beehiiv(self):
        link = "https://link.mail.beehiiv.com/ss/c/1"
        picture = "https://media.beehiiv.com/uploads/asset/file/tide.jpg"
        post = self._post(
            '<img src="https://media.beehiiv.com/uploads/asset/file/logo.png"><h1>Low tide</h1>'
            f'<p>In partnership with</p><p><a href="{link}"><img src="https://media.beehiiv.com/ad.png"></a></p>'
            f'<p>The water was low.</p><img src="{picture}"><p>Yours, Barbarella</p>'
            f'<p>Update your email preferences or unsubscribe <a href="{link}">here</a></p>'
            f'<p>© 2026 Harbour Notes</p>{self.ADDRESS}<p><a href="{link}">Powered by beehiiv</a></p>')
        assert " ".join(post.content_text.split()) == "The water was low. Yours, Barbarella"
        assert post.image_urls == [picture] and "ad.png" not in post.content_html

    def test_the_only_picture_is_kept_above_the_title(self):
        picture = "https://media.beehiiv.com/uploads/asset/file/tide.jpg"
        assert self._post(f'<img src="{picture}"><h1>Low tide</h1><p>words</p>').image_urls == [picture]

    def test_a_footer_line_with_a_paragraph_below_it_is_no_footer(self):
        text = self._text(
            '<p><a href="https://mailchi.mp/a">Tides</a></p><p>Our mailing address is new.</p>'
            f"<p>{'The harbour office moved. ' * 20}</p>")
        assert "Our mailing address is new." in text and "The harbour office moved." in text

    def test_other_mail_keeps_the_same_words(self):
        assert "Our mailing address is new." in self._text("<p>words</p><p>Our mailing address is new.</p>")


def test_an_ad_slot_is_not_the_hero():
    picture = "https://harbour.example.com/tide.jpg"
    post = _stored(
        f'<img src="https://sli.harbour.example.com/imp?s=1&amp;li=2"><p>words</p><img src="{picture}">')
    assert post.image_urls == [picture] and "/imp" not in post.content_html


def test_the_senders_photo_of_buy_me_a_coffee_is_not_the_hero():
    photo = "https://cdn.buymeacoffee.com/uploads/profile_pictures/2026/01/a.jpg@300w_0e.jpg"
    picture = "https://cdn.buymeacoffee.com/uploads/project_updates/2026/01/b.jpg"
    post = _stored(f'<img src="{photo}"><p>words</p><img src="{picture}">')
    assert post.image_urls == [picture]


class TestARepeatedTitle:
    @pytest.mark.parametrize("heading", [
        "<h1>Grand tour: part 2</h1>",
        '<h2><a href="https://example.com/2"> Grand <b>Tour</b>: Part&nbsp;2 </a></h2>',
    ])
    def test_the_first_heading_is_left_out(self, heading):
        out = _html(f"<div>{heading}<p>Hello</p></div>", subject="\U0001f30a Grand Tour: Part 2")
        assert out == "<div><p>Hello</p></div>"

    @pytest.mark.parametrize("html", [
        "<h1>Grand Tour: Part 1</h1><p>Hello</p>",
        "<h1>Harbour Notes</h1><h2>Grand Tour: Part 2</h2><p>Hello</p>",
        '<h1><img src="https://example.com/a.jpg">Grand Tour: Part 2</h1><p>Hello</p>',
        "<p>Grand Tour: Part 2</p>",
    ])
    def test_anything_else_stays(self, html):
        assert _html(html, subject="Grand Tour: Part 2") == html

    def test_a_subject_of_signs_matches_nothing(self):
        assert _html("<h1>***</h1><p>Hello</p>", subject="!!!") == "<h1>***</h1><p>Hello</p>"


class TestLinks:
    def test_a_redirect_is_unwrapped_and_tracking_dropped(self):
        out = _html(
            '<p><a href="https://click.example.net/?u=https%3A%2F%2Fexample.com%2Fa%3Futm_medium%3Demail%26id%3D7%26mc_eid%3Dabc">a</a></p>'
        )
        assert out == '<p><a href="https://example.com/a?id=7">a</a></p>'

    @pytest.mark.parametrize("link", [
        '<a href="https://click.example.net/1">Unsubscribe</a>',
        '<a href="https://click.example.net/1"> Unsubscribe » </a>',
        '<a href="https://example.com/unsubscribe/1">here</a>',
        '<a href="mailto:leave@example.com?subject=unsubscribe">here</a>',
        '<a href="https://example.com/preferences">Settings</a>',
        '<a href="https://click.example.net/1">Update your preferences</a>',
        '<a href="https://click.example.net/1">View in browser</a>',
        '<a href="https://www.facebook.com/sharer/sharer.php?u=https://example.com"><img src="https://example.com/fb.png" alt="f"></a>',
        '<a href="https://click.example.net/1"><img src="https://example.com/b.png" alt="Unsubscribe"></a>',
    ])
    def test_chrome_goes_with_the_short_block_around_it(self, link):
        assert _html(f"<p>Article</p><p>Not for you? {link}.</p>") == "<p>Article</p>"

    def test_a_long_block_loses_the_link_and_stays(self):
        words = "The harbour office answers letters on the first Tuesday of the month, and closes in winter."
        out = _html(f'<p>{words} <a href="https://click.example.net/1">Unsubscribe</a></p>')
        assert words in out and "nsubscribe" not in out

    def test_in_a_long_block_a_link_known_by_its_address_keeps_its_words(self):
        words = "The harbour office answers letters on the first Tuesday of the month, and closes in winter."
        out = _html(f'<p>{words} See <a href="https://example.com/why-people-unsubscribe">this essay</a> too.</p>')
        assert out == f"<p>{words} See this essay too.</p>"

    def test_the_limit_is_80_characters_of_other_text(self):
        link = '<a href="https://click.example.net/1">Unsubscribe</a>'
        assert _html(f"<p>x</p><p>{'a' * 80}{link}</p>") == "<p>x</p>"
        assert "a" * 81 in _html(f"<p>x</p><p>{'a' * 81}{link}</p>")

    def test_only_the_nearest_block_goes(self):
        out = _html(
            '<div>Short<div><a href="https://click.example.net/1">Unsubscribe</a></div></div>'
        )
        assert out == "<div>Short</div>"

    def test_a_block_with_a_picture_stays(self):
        out = _html(
            '<td><img src="https://example.com/hero.jpg">'
            '<a href="https://click.example.net/1">View in browser</a></td>'
        )
        assert "hero.jpg" in out and "browser" not in out

    def test_a_link_nobody_closed_does_not_take_the_issue(self):
        out = _html(
            '<div><a href="https://example.com/unsubscribe">Unsubscribe <p>First.</p>'
            + "<p>Another paragraph of the issue.</p>" * 5 + "</div>"
        )
        assert "First." in out and out.count("Another") == 5
        assert "href" not in out

    def test_a_link_to_the_reader_is_not_a_link(self):
        out = _html(f'<p>Dear <a href="mailto:{READER}">you</a>, hello</p>')
        assert out == "<p>Dear you, hello</p>"

    def test_an_ampersand_in_an_address_is_not_a_reference(self):
        out = _html('<p><a href="https://example.com/?a=1&copy=2&reg=3">a</a></p>')
        assert out == '<p><a href="https://example.com/?a=1&amp;copy=2&amp;reg=3">a</a></p>'

    def test_params_that_are_kept_are_kept_as_written(self):
        url = "https://example.com/a?q=a%20b+c&sig=%2f%2F&utm_source=x&empty=&flag#part?utm_x=1"
        assert strip_tracking_params(url) == (
            "https://example.com/a?q=a%20b+c&sig=%2f%2F&empty=&flag#part?utm_x=1"
        )

    def test_an_address_with_only_tracking_params_loses_its_question_mark(self):
        assert strip_tracking_params("https://example.com/a?utm_source=x&UTM_Term=y") == (
            "https://example.com/a"
        )


class TestWebVersion:
    @pytest.mark.parametrize("label", [
        "View in browser", "View this email in your browser", "view it in your browser",
        "View online", "Read online", "Read Online »", "Open in browser", "Web version",
        "View web version", "View as a web page", "View as webpage", "Read on the web",
        "Trouble reading this? View it in your browser", "Click here to view online",
    ])
    def test_from_the_label(self, label):
        html = f'<p>words of the issue</p><p><a href="https://example.com/p/1?utm_source=m">{label}</a></p>'
        cleaned = clean_mail(html, "", own_address=READER)
        assert cleaned.web_url == "https://example.com/p/1"
        assert cleaned.html == "<p>words of the issue</p>"

    @pytest.mark.parametrize("label", [
        "Read the full story", "Online", "View the pictures", "The browser wars",
        "Read our post on the website redesign", "How to view the web",
    ])
    def test_not_from_another_link(self, label):
        html = f'<p><a href="https://example.com/p/1">{label}</a></p>'
        cleaned = clean_mail(html, "", own_address=READER)
        assert cleaned.web_url is None
        assert label in cleaned.html

    def test_the_first_one_counts_and_must_be_a_web_address(self):
        html = (
            '<p>words</p><a href="mailto:a@example.com">View online</a>'
            '<a href="https://example.com/1">View online</a>'
            '<a href="https://example.com/2">View online</a>'
        )
        assert clean_mail(html, "", own_address=READER).web_url == "https://example.com/1"

    def test_list_post_comes_first(self):
        html = '<p>words</p><a href="https://example.com/1">View online</a>'
        post = "<mailto:post@example.com>, <https://example.com/p/tides?utm_source=x>"
        cleaned = clean_mail(html, "", own_address=READER, list_post=post)
        assert cleaned.web_url == "https://example.com/p/tides"

    @pytest.mark.parametrize("post", [None, "", "NO", "<mailto:post@example.com>", "<javascript:x>"])
    def test_a_list_post_that_is_no_web_address(self, post):
        html = '<p>words</p><a href="https://example.com/1">View online</a>'
        cleaned = clean_mail(html, "", own_address=READER, list_post=post)
        assert cleaned.web_url == "https://example.com/1"


class TestTables:
    def test_layout_becomes_blocks(self):
        one, two = "a column of words " * 8 + "one", "a column of words " * 8 + "two"
        out = _html(
            f"<table><tbody><tr><td><p>{one}</p></td><td><p>{two}</p></td></tr>"
            "<tr><td><p>three</p></td></tr></tbody></table>"
        )
        assert out == (
            f"<div><div><div><p>{one}</p></div><div><p>{two}</p></div></div>"
            "<div><div><p>three</p></div></div></div>"
        )

    @pytest.mark.parametrize("table", [
        "<table><tr><th>a</th><th>b</th></tr><tr><td><p>c</p></td><td>d</td></tr></table>",
        "<table><caption>c</caption><tr><td>a</td><td>b</td></tr><tr><td>c</td><td>d</td></tr></table>",
        "<table><tbody><tr><td>a</td><td><b>b</b></td></tr><tr><td>c</td><td>d</td></tr></tbody></table>",
    ])
    def test_a_data_table_is_kept(self, table):
        assert _html(table) == table

    @pytest.mark.parametrize("table", [
        "<table><tr><td>a</td><td>b</td></tr></table>",
        "<table><tr><td>a</td></tr><tr><td>b</td></tr></table>",
        "<table><tr><th>a</th></tr><tr><td>b</td></tr></table>",
        "<table><tr><td>a</td><td>b</td></tr><tr hidden><td>c</td><td>d</td></tr></table>",
    ])
    def test_one_row_or_one_column_is_layout(self, table):
        assert "<table" not in _html(table) and "<td" not in _html(table)

    def test_a_data_table_inside_layout(self):
        data = "<table><tr><th>a</th><th>b</th></tr><tr><td>c</td><td>d</td></tr></table>"
        assert _html(f"<table><tr><td>{data}</td></tr></table>") == (
            f"<div><div><div>{data}</div></div></div>"
        )

    def test_an_empty_cell_of_data_keeps_its_place(self):
        out = _html(
            "<table><tr><th>a</th><th>b</th></tr><tr><td></td><td>1</td></tr>"
            '<tr><td><a href="https://click.example.net/1">Unsubscribe</a></td><td>2</td></tr></table>'
        )
        assert out.count("<td></td>") == 2

    def test_a_table_with_a_table_in_it_is_layout_whatever_its_cells_are(self):
        out = _html(
            "<table><tr><th>x</th><th></th></tr><tr><th><table><tr><th><p>words</p></th></tr></table>"
            "</th><th>y</th></tr></table>"
        )
        assert "<t" not in out


def _rows(*rows, cell="td"):
    return "".join(
        "<tr>" + "".join(f"<{cell}>{c}</{cell}>" for c in cells) + "</tr>" for cells in rows
    )


class TestRowsOfLayout:
    """What stood side by side in a layout table."""

    TOTALS = (
        "<table><tr><td>Total</td><td>12.50</td></tr><tr><td>Paid</td><td>10.00</td></tr></table>"
    )

    def _tables(self, html, profile=LETTER):
        out = clean_mail(html, None, own_address="", profile=profile).html
        return re.sub(r"</?div>|\s+(?=<)|(?<=>)\s+", "", out)

    @pytest.mark.parametrize("profile", [LETTER, NEWSLETTER])
    @pytest.mark.parametrize("html", [
        # Each row in a table of its own, with gaps and columns of space.
        "<table><tr><td><table>{one}</table><table><tr><td height=9>&nbsp;</td></tr></table>"
        "<table>{two}</table></td></tr></table>",
        # Each value in a table of its own.
        "<table><tr><td>\u00a0</td><td><table><tr><td><span>Total</span></td></tr></table></td>"
        "<td>&nbsp;</td><td><table><tr><td> </td><td>12.50</td></tr></table></td></tr>"
        "<tr><td></td><td><p>Paid</p></td><td></td><td><div>10.00</div></td></tr></table>",
        "<table>{one}<tr><td colspan=2><img src='https://x.test/open.gif' width=1 height=1></td></tr>{two}"
        "<tr><td><table><tr><td></td></tr></table></td></tr></table>",
        # A label without its value, and the rows of a <th> layout.
        "<table><tr><th><table>{one}{two}</table></th></tr></table>",
    ])
    def test_short_rows_are_one_table(self, html, profile):
        one, two = _rows(["Total", "12.50"]), _rows(["Paid", "10.00"])
        html = html.replace("{one}", one).replace("{two}", two)
        found = self._tables(html, profile).replace("<span>", "").replace("</span>", "")
        assert found == self.TOTALS

    def test_an_empty_value_keeps_its_row(self):
        out = self._tables("<table><tr><td><table></table>" + "<table>" + _rows(
            ["<p>Old</p>", "<p>a</p>"], ["<p>New</p>", ""], ["<p>By</p>", "<p>b</p>"],
        ) + "</table></td></tr></table>")
        assert out == (
            "<table><tr><td>Old</td><td>a</td></tr><tr><td>New</td><td></td></tr>"
            "<tr><td>By</td><td>b</td></tr></table>"
        )

    def test_a_cell_of_short_lines(self):
        rows = _rows(["<p>Visits</p>", "<p>Time</p>"], ["<p>12K</p><p>-10%</p>", "59s<br>+4%"])
        assert self._tables(f"<table>{rows}</table>") == (
            "<table><tr><td>Visits</td><td>Time</td></tr>"
            "<tr><td>12K<br>-10%</td><td>59s<br>+4%</td></tr></table>"
        )

    def test_one_row_is_a_line(self):
        row = '<tr><td>Sum</td><td> </td><td><a href="https://x.test/">12.50</a></td></tr>'
        out = clean_mail(f"<p>a</p><table>{row}</table>", None, own_address="", profile=LETTER).html
        assert out.replace("<div>", "").replace("</div>", "") == '<p>a</p><p>Sum \u00b7 <a href="https://x.test/">12.50</a></p>'

    @pytest.mark.parametrize("cell", [
        "<h2>Tides</h2>", '<img src="https://x.test/a.jpg">', "<ul><li>a</li></ul>", "word " * 30,
        "<p>A headline of some length</p><p>and a remark that goes on below it for a while</p>",
        "<p>a</p><p>b</p><p>c</p><p>d</p>",
    ])
    def test_a_column_of_content_stays_blocks(self, cell):
        out = self._tables(f"<table>{_rows([cell, '<p>b</p>'], [cell, '<p>c</p>'])}</table>")
        assert "<table" not in out and " \u00b7 " not in out

    def test_rows_with_words_between_them_are_lines(self):
        row = "<table>" + _rows(["a", "b"]) + "</table>"
        assert self._tables(f"{row}words{row}") == "<p>a \u00b7 b</p>words<p>a \u00b7 b</p>"
        # Nor across the edge of what holds only one of them.
        out = self._tables(f"<blockquote>{row}</blockquote>{row}")
        assert out == "<blockquote><p>a \u00b7 b</p></blockquote><p>a \u00b7 b</p>"

    def test_the_tags_stay_paired(self):
        row = "<table>" + _rows(["a", "b"]) + "</table>"
        for html in (f"<div>{row}</div>{row}", f"{row}<div>{row}", f"<div><div>{row}</div></div><div>{row}{row}"):
            out = clean_mail(html, None, own_address="", profile=LETTER).html
            assert sanitize_html(out).replace("<tbody>", "").replace("</tbody>", "") == out

    def test_a_cell_keeps_its_direction(self):
        rows = '<tr><td dir="rtl">a</td><td>b</td></tr><tr><td>c</td><td>d</td></tr>'
        out = self._tables(f"<table><tr><td><table></table></td></tr>{rows}</table>")
        assert '<td dir="rtl">a</td>' in out

    def test_a_post_is_left_alone(self):
        out = self._tables("<table>" + _rows(["a", "b"]) + "</table>", POST)
        assert out == "ab"

    @pytest.mark.parametrize("padding, tag", [
        ("padding:12px 0", "p"), ("padding-top: 8px", "p"), ("padding:0 20px", "div"), ("padding:2px", "div"),
    ])
    def test_a_cell_the_sender_set_apart_is_a_paragraph(self, padding, tag):
        """The cells of a signature are not, and stay lines."""
        html = f'<table><tr><td style="{padding}">a</td></tr></table>'
        assert f"<{tag}>a</{tag}>" in clean_mail(html, None, own_address="", profile=LETTER).html


class TestGaps:
    @pytest.mark.parametrize("html, expected", [
        ("<p>a</p><br><p>b</p>", "<p>a</p><p>b</p>"),
        ("<div>a<br><br></div><p>b</p>", "<div>a</div><p>b</p>"),
        ("a<br><br><br><br>b", "a<br><br>b"),
        ("<pre>a<br><br><br><br>b</pre>", "<pre>a<br><br><br><br>b</pre>"),
        ("<div>a</div><div><div><br></div><div><div><br></div>b</div></div>",
         "<div>a</div><div><div><br></div><div>b</div></div>"),
    ])
    def test_one_blank_line_at_most_and_none_beside_a_block_with_a_gap(self, html, expected):
        assert clean_mail(html, None, own_address="", profile=LETTER).html == expected

    def test_a_post_keeps_its_own(self):
        assert _render("<p>a</p><br><p>b</p>", profile=POST).html == "<p>a</p><br><p>b</p>"


class TestOwnAddress:
    def test_removed_from_text_in_any_case(self):
        assert _html("<p>For Reader@Example.com only, %72 reader%40example.com.</p>") == (
            "<p>For  only, %72 .</p>"
        )

    def test_another_address_stays(self):
        out = _html("<p>From a.reader@example.com and editor@example.com</p>")
        assert out == "<p>From a.reader@example.com and editor@example.com</p>"

    @pytest.mark.parametrize("value", [
        READER, "reader%40example.com", "READER%40example.com", "reader%2540example.com",
    ])
    def test_removed_from_link_params(self, value):
        out = _html(f'<p><a href="https://example.com/a?who={value}&amp;id=1">a</a></p>')
        assert 'href="https://example.com/a?id=1"' in out

    def test_removed_from_the_web_version_and_the_plain_part(self):
        cleaned = clean_mail(
            "", f"For {READER}: hello", own_address=READER,
            list_post=f"<https://example.com/p?to={READER}>",
        )
        assert cleaned.web_url == "https://example.com/p"
        assert cleaned.html == "<p>For : hello</p>"

    def test_no_address_removes_nothing(self):
        assert clean_mail("<p>a@example.com</p>", "", own_address="").html == "<p>a@example.com</p>"


class TestEmptyBlocks:
    def test_blocks_that_show_nothing_are_removed(self):
        out = _html(
            "<p>a</p><p></p><div><p>&nbsp;</p><br></div><ul><li>\u200b</li></ul>"
            '<p><a href="https://example.com"></a></p><blockquote><hr></blockquote>'
        )
        assert out == "<p>a</p><blockquote><hr></blockquote>"

    def test_words_around_an_empty_span_stay_apart(self):
        assert _html("<p>a<span> </span>b<i></i>c</p>") == "<p>a bc</p>"

    def test_unknown_elements_keep_their_words(self):
        assert _html("<section>a <font color=red>b</font><o:p>c</o:p></section>") == "<div>a bc</div>"

    def test_text_that_looks_like_markup_stays_text(self):
        out = _stored("<p>if a &lt;script&gt; is b &amp;amp; c</p>").content_html
        assert out == "<p>if a &lt;script&gt; is b &amp;amp; c</p>"


class TestEndTagsLeftOut:
    @pytest.mark.parametrize("profile", [POST, NEWSLETTER, LETTER])
    @pytest.mark.parametrize("html, expected", [
        ("<p>a<p style='display:none'>x<p>b<p>c", "<p>a</p><p>b</p><p>c</p>"),
        ("<p>a<p hidden>x<div>b</div>", "<p>a</p><div>b</div>"),
        ("<ul><li>a<li style='display:none'>x<li>b</ul><p>c", "<ul><li>a</li><li>b</li></ul><p>c</p>"),
        ("<ul><li>a<ul><li>b<li>c</ul><li>d</ul>",
         "<ul><li>a<ul><li>b</li><li>c</li></ul></li><li>d</li></ul>"),
        ("<dl><dt hidden>x<dd>a<dt>b</dl>", "<dl><dd>a</dd><dt>b</dt></dl>"),
        # A link around blocks keeps both.
        ('<p><a href="https://x.test/a">a<div>b</div></a></p>',
         '<p><a href="https://x.test/a">a<div>b</div></a></p>'),
    ])
    def test_a_hidden_element_does_not_take_what_follows(self, profile, html, expected):
        cleaned = clean_mail(html, "", own_address="", profile=profile)
        assert "".join(cleaned.html.split()) == "".join(expected.split())

    def test_a_table(self):
        out = _html(
            "<table><thead><tr><th>a<th hidden>x<tbody><tr><td>b<td>c<tr hidden><td>x<tr><td>d<td>e</table>"
        )
        assert "x" not in out
        assert [word for word in "abcde" if word in out] == list("abcde")
        assert out.count("<tr>") == 3

    def test_many_are_not_deep(self):
        cleaned = clean_mail("<p>a" * 1000, "", own_address="", profile=LETTER)
        assert cleaned.was_read
        assert cleaned.html.count("</p><p>") == 999


class TestFallback:
    PLAIN = "One <b>\r\nline\r\n\r\nTwo & more\n\n\n"
    AS_HTML = "<p>One &lt;b&gt;<br>line</p><p>Two &amp; more</p>"

    @pytest.mark.parametrize("html", [
        "", None, "  ", "<html><body><style>x</style></body></html>",
        "<p hidden>preview</p>", "<title>never closed <p>x</p>",
    ])
    def test_no_html_worth_showing(self, html):
        assert _html(html, self.PLAIN) == self.AS_HTML

    def test_too_big(self):
        html = "<p>" + "x" * clean.MAX_INPUT_CHARS + "</p>"
        cleaned = clean_mail(html, self.PLAIN, own_address=READER)
        assert cleaned.html == self.AS_HTML
        assert cleaned.text == "One <b> line Two & more"

    def test_too_deep(self):
        def nested(levels):
            return "<div>" * levels + "x" + "</div>" * levels
        assert _html(nested(clean.MAX_DEPTH), self.PLAIN) == nested(clean.MAX_DEPTH)
        assert _html(nested(clean.MAX_DEPTH + 1), self.PLAIN) == self.AS_HTML

    def test_too_many_elements(self):
        assert _html("<b>x</b>" * (clean.MAX_ELEMENTS + 1), self.PLAIN) == self.AS_HTML

    def test_a_recursion_error(self, monkeypatch):
        def fail(*args):
            raise RecursionError
        monkeypatch.setattr(clean, "_write_children", fail)
        assert _html("<p>x</p>", self.PLAIN) == self.AS_HTML

    def test_a_reference_of_thousands_of_digits(self):
        assert _html(f"<p>x&#{'1' * 5000};</p>", self.PLAIN) == self.AS_HTML

    def test_neither_part(self):
        cleaned = clean_mail(None, None, own_address=READER)
        assert (cleaned.html, cleaned.text, cleaned.web_url) == (None, "", None)

    def test_an_unclosed_style_does_not_take_the_rest(self):
        assert _html("<p>a</p><style>.x{} <p>b</p>", self.PLAIN).endswith("<p>b</p>")

    def test_a_malformed_reference_does_not_turn_the_rest_into_text(self):
        assert _html("<p>a &#; b &#; c</p><p>d</p>") == "<p>a &amp;#; b &amp;#; c</p><p>d</p>"


def _filled(piece, *, head="", tail=""):
    room = clean.MAX_INPUT_CHARS - len(head) - len(tail)
    return head + piece * (room // len(piece)) + tail


EVERY_PROFILE = pytest.mark.parametrize("profile", [POST, NEWSLETTER, LETTER], ids=lambda p: p.name)


class TestEmojiPictures:
    @EVERY_PROFILE
    @pytest.mark.parametrize("emoji", [
        "\U0001f600", "\u2764\ufe0f", "\U0001f44d\U0001f3fd", "1\ufe0f\u20e3", "\U0001f1f3\U0001f1f4",
        "\U0001f468\u200d\U0001f469\u200d\U0001f467\u200d\U0001f466",
        "\U0001f3f4\U000e0067\U000e0062\U000e0065\U000e006e\U000e0067\U000e007f",
    ])
    def test_a_small_one_is_its_character(self, profile, emoji):
        out = _render(f'<p>Tide <img src="https://x.test/e.png" alt="{emoji}" width="20">!</p>', profile=profile)
        assert out.html == f"<p>Tide {emoji}!</p>"

    @pytest.mark.parametrize("attributes", [
        'src="https://x.test/e.png" style="height: 1em; max-height: 1em"',
        'src="https://x.test/e.png" style="width:1.5EM"',
        'src="https://x.test/e.png" height="32"',
        'src="https://x.test/e.png" class="wp-smiley"', 'src="https://x.test/e.png" class="a Emoji"',
        'src="https://s.w.org/images/core/emoji/15.0.3/72x72/1f600.png"',
        'src="//s.w.org/images/core/emoji/15.0.3/svg/1f600.svg"',
    ])
    def test_how_one_is_known(self, attributes):
        post = _stored(f'<p>Tide <img alt="\U0001f600" {attributes}></p>', profile=POST)
        assert (post.content_html, post.image_urls) == ("<p>Tide \U0001f600</p>", [])

    @pytest.mark.parametrize("attributes", [
        'alt="\U0001f600" src="https://x.test/e.png"',
        'alt="\U0001f600" src="https://x.test/e.png" height="33" style="width:3em"',
        'alt="\U0001f600" src="https://x.test/images/core/emoji/1f600.png"',
        'alt="\U0001f600 hi" src="https://x.test/e.png" class="emoji"',
        'alt="\U0001f600\U0001f600" src="https://x.test/e.png" class="emoji"',
        'alt="12" src="https://x.test/e.png" class="emoji"',
        'alt="\U0001f1f3" src="https://x.test/e.png" class="emoji"',
        'alt="\u200d" src="https://x.test/e.png" class="emoji"',
    ])
    def test_another_picture_stays(self, attributes):
        assert "<img" in _render(f"<p>Tide <img {attributes}></p>", profile=POST).html


class TestPost:
    @pytest.mark.parametrize("html", [
        '<p>So <img src="https://x.test/f.svg" alt="x^2"> holds.</p>'.replace("alt", 'width="68" height="18" alt'),
        '<p>a</p><img src="https://x.test/line.png" width="600" height="2">',
        '<p>a</p><img src="https://x.test/a.jpg" width="1" height="1" style="width:100%;height:auto">',
        '<p>a</p><img srcset="https://x.test/a.jpg 1x, https://x.test/b.jpg 2x">',
        '<picture><source srcset="https://x.test/a.webp"><img alt="Pier"></picture>',
    ])
    def test_a_picture_stays(self, html):
        out = _render(html, profile=POST).html
        assert out.count("<img") == 1 and "x.test" in out

    @pytest.mark.parametrize("attributes", [
        'width="1" height="1"', 'width="3" style="height:0"', 'src="https://x.test/open.gif?id=1"',
    ])
    def test_a_pixel_goes(self, attributes):
        assert _render(f'<p>a</p><img {attributes} src="https://x.test/p.gif">', profile=POST).html == "<p>a</p>"

    def test_a_table_of_paragraphs_stays_a_table(self):
        html = (
            "<table><tbody><tr><td><p>one</p></td><td><p>two</p></td></tr>"
            "<tr><td><p>three</p></td><td><p>four</p></td></tr></tbody></table>"
        )
        assert _render(html, profile=POST).html == html
        assert "<p>" not in _render(html, profile=LETTER).html

    @pytest.mark.parametrize("table", [
        "<table role=Presentation><tr><td>a</td><td>b</td></tr><tr><td>c</td><td>d</td></tr></table>",
        "<table><tr><td>a</td><td>b</td></tr></table>",
        "<table><tr><td>a</td></tr><tr><td>b</td></tr></table>",
    ])
    def test_a_layout_table_does_not(self, table):
        assert "<table" not in _render(table, profile=POST).html

    def test_what_is_chrome_in_a_newsletter_is_what_a_post_says(self):
        html = (
            '<h1>Low tide</h1><p>How to <a href="https://x.test/unsubscribe">Unsubscribe</a></p>'
            f'<p>Write to <a href="mailto:{READER}">{READER}</a></p><p><a href="/about">About</a></p>'
        )
        assert _render(html, profile=POST, subject="Low tide").html == html

    def test_a_link_loses_its_tracking(self):
        html = '<p><a href="https://x.test/a?id=7&amp;utm_source=rss">a</a></p>'
        assert _render(html, profile=POST).html == '<p><a href="https://x.test/a?id=7">a</a></p>'

    @pytest.mark.parametrize("text, expected", [
        ("AT&amp;T is\ndown", "AT&amp;T is\ndown"),
        ("One &lt;3\nline\r\n \r\nTwo", "<p>One &lt;3\nline</p><p>Two</p>"),
    ])
    def test_text_without_markup(self, text, expected):
        assert _render(text, profile=POST).html == expected

    @pytest.mark.parametrize("html", [
        "<p hidden>a</p>" + "<b>x</b>" * (clean.MAX_ELEMENTS + 1),
        "<div>" * (clean.MAX_DEPTH + 1) + "x" + "</div>" * (clean.MAX_DEPTH + 1),
    ], ids=["elements", "depth"])
    def test_one_past_the_limits_is_only_sanitized(self, html):
        post = _render(html, profile=POST)
        assert post.html == sanitize_html(html) and "x" in post.html
        assert not post.fell_back and "x" in post.text

    def test_one_whose_whole_body_is_hidden_is_only_sanitized(self):
        post = _render('<div style="display:none"><p>Low tide</p></div>', profile=POST)
        assert post.html == "<div><p>Low tide</p></div>"
        assert post.text == "Low tide" and not post.fell_back
        assert _render('<img src="https://x.test/p" width="1" height="1">', profile=POST).html == ""


class TestBlankLines:
    @pytest.mark.parametrize("html, expected", [
        ('<div dir="ltr">Hi,<div><br></div><div>one</div><div>two</div><div><br></div><div>three</div></div>',
         '<div dir="ltr">Hi,<div><br></div><div>one</div><div>two</div><div><br></div><div>three</div></div>'),
        # Several are one, and there is none at an end or beside a list.
        ("<div><br></div><div>a</div><div><span>&nbsp;</span></div><div><div><br></div></div><div>b</div><div><br></div>",
         "<div>a</div><div><br></div><div>b</div>"),
        ("<div>a</div><div><br></div><ul><li>b</li></ul><div><br></div><div>c</div>",
         "<div>a</div><ul><li>b</li></ul><div>c</div>"),
        # Outlook's lines are paragraphs, and a blank one says so.
        ("<p class=MsoNormal>a<o:p></o:p></p><p class=MsoNormal>b</p><p class=MsoNormal><o:p>&nbsp;</o:p></p>"
         "<p class=MsoNormal>c</p>", "<div>a</div><div>b</div><div><br></div><div>c</div>"),
        ("<p style='margin:0in 0in .0001pt'>a</p><p style='margin:0'><br></p><p style='margin:0 0 9px'>b</p>",
         "<div>a</div><p>b</p>"),
        ("<p class=MsoNormal>a</p><p class=MsoNormal>b</p>", "<p>a</p><p>b</p>"),
        ("<p>a</p><p><br></p><p>b</p><div></div><div> </div>", "<p>a</p><p>b</p>"),
    ])
    def test_a_letter_keeps_them(self, html, expected):
        assert clean_mail(html, "", own_address="", profile=LETTER).html == expected

    def test_a_newsletter_does_not(self):
        assert _html("<div>a</div><div><br></div><div>b</div>") == "<div>a</div><div>b</div>"

    def test_none_is_left_above_a_folded_history(self):
        html = (
            '<div>Yes<div><br></div></div><br><div class="gmail_quote"><div class="gmail_attr">On Mon, Jill wrote:</div>'
            '<blockquote class="gmail_quote"><div>a</div><div><br></div><div>b</div></blockquote></div>'
        )
        cleaned = clean_mail(html, "", own_address="", profile=LETTER)
        assert cleaned.html == "<div>Yes</div>"
        assert cleaned.quoted.endswith("<blockquote><div>a</div><div><br></div><div>b</div></blockquote>")


@pytest.mark.parametrize("profile", [NEWSLETTER, LETTER])
def test_a_mails_link_into_our_own_app_keeps_its_words_alone(profile):
    html = (
        '<p><a href="/settings">one</a> <a href="#">two</a> <a href="a.html">three</a> '
        '<a href="//x.test/a">four</a> <a href="#note-1">5</a></p>'
    )
    assert _render(html, profile=profile).html == (
        '<p>one two three <a href="//x.test/a">four</a> <a href="#note-1">5</a></p>')


class TestLetter:
    def test_no_link_and_no_sentence_goes(self):
        html = (
            '<h1>Low tide</h1><p>To <a href="https://x.test/unsubscribe">Unsubscribe</a>, write.</p>'
            f'<p><a href="https://x.test/1">View in browser</a></p><p>For {READER}</p>'
        )
        letter = _render(html, profile=LETTER, subject="Low tide")
        assert letter.html == html
        assert letter.web_url == "https://x.test/1"

    def test_img_is_the_only_media(self):
        html = (
            '<picture><source srcset="https://x.test/a.webp"><img src="https://x.test/a.jpg"></picture>'
            '<video src="https://x.test/a.mp4"><img src="https://x.test/b.jpg"></video>'
        )
        assert _render(html, profile=LETTER).html == (
            '<img src="https://x.test/a.jpg"><img src="https://x.test/b.jpg">')


@EVERY_PROFILE
def test_the_direction_of_the_page_is_kept(profile):
    html = '<html><body dir="RTL"><section dir="auto"><p dir="ltr">a</p></section></body></html>'
    assert _render(html, profile=profile).html == (
        '<div dir="rtl"><div dir="auto"><p dir="ltr">a</p></div></div>')


class TestRender:
    @pytest.mark.parametrize("profile", [NEWSLETTER, LETTER], ids=lambda p: p.name)
    def test_html_that_cannot_be_read_is_the_plain_part_or_its_words(self, profile):
        html = "<style>p{}</style><div>" * (clean.MAX_DEPTH + 1) + "High <b>water</b>"
        for plain, expected in (("One\n\nTwo", "<p>One</p><p>Two</p>"), (" ", "<p>High water</p>")):
            mail = _render(html, plain, profile=profile)
            assert (mail.html, mail.fell_back) == (expected, True)
        assert not _render("<p hidden>a</p>", "One", profile=profile).fell_back
        assert not _render(None, "One", profile=profile).fell_back

    @EVERY_PROFILE
    def test_a_failure_shows_the_body_and_logs_its_type_alone(self, profile, monkeypatch, caplog):
        def fail(*args):
            raise KeyError("words of the mail")
        monkeypatch.setattr(clean, "_survey", fail)
        reading = _render("<p>a<script>x</script></p>", "<b>", profile=profile)
        assert reading.html == ("<p>a</p>" if profile is POST else "<p>&lt;b&gt;</p>")
        assert reading.fell_back == (profile is not POST)
        assert "KeyError" in caplog.text and "words" not in caplog.text

        monkeypatch.setattr(clean, "read_tree", fail)
        monkeypatch.setattr(clean, "_plain_as_html", fail)
        assert _render("<p>a</p>", "<b>\ud800\x01", profile=profile).html in ("<p>a</p>", "&lt;b&gt;??")


class TestHostileInput:
    """At the size limit, where a pass that is not linear takes minutes.

    The comment over a case names what is slow on it without its guard. Taking
    out the parser's, the declarations', the cut tag's or the marks in
    ``clean_html`` runs past 25 seconds.
    """

    @pytest.mark.parametrize("html", [
        # `<br>`: bs4 searches a list of them for every end tag. Under the
        # element limit, with as many end tags as fit.
        _filled("</p>", head="<p>x</p>" + "<br>" * 49_000),
        # `Tag.extract` searches the parent's children for the one to remove.
        "<p>x</p>" + "<i hidden>x</i>" * 49_000,
        "<p>x</p>" + '<a href="https://example.com/1">Unsubscribe</a>' * 40_000,
        # `get_text` for each of 190 links around the same content.
        "<a href=x>" * 190 + "<i>a</i>" * 40_000,
        # The standard parser looks for the end of each to the end of the input.
        _filled("<!--"), _filled("<![if x "), _filled("<?x "), _filled("<a "), _filled("</a "),
        _filled("<!--", head="<p>x</p>", tail=">"),
        _filled('<a b="'), _filled("<a b='>\""), _filled("&#"), _filled("&a"),
        # nh3 searches the rest of the text for each of these.
        _filled("& ", head="<p>"), _filled("&nbsp;", head="<p>x"), _filled("<", tail=">"),
        # Nesting, which the parser's tree has no limit on.
        _filled("<div>"), _filled("<p>x"), "<p>x" * 49_000, "<div><br></div>" * 24_000 + "x",
        _filled("=" , head="<p a", tail=">x</p>"), _filled(" ", head="<p a", tail=">x</p>"),
        _filled("0", head='<p style="opacity:', tail='!">x</p>'),
        _filled("view-", head='<p><a href="', tail='">x</a></p>'),
        _filled("view ", head="<a href=x>", tail="</a>"),
        # A row is read ahead for its cells, and the next ones for a table.
        "<table>" + "<tr><td>a</td><td>b</td></tr>" * 16_000,
        ("<table><tr><td>a</td><td>" * 60 + "</td></tr></table>" * 60) * 200,
        ("<table><tr><td></td><td>" * 60 + "a" + "</td></tr></table>" * 60) * 200,
        "<table><tr><td>a</td><td>b</td></tr></table></div>" * 9_000,
    ], ids=lambda html: html[:12] + "..." + html[-8:])
    def test_time_grows_with_the_size_only(self, html):
        for profile in (NEWSLETTER, POST, LETTER):
            started = time.monotonic()
            _stored(html, profile=profile)
            # A second or two alone; the rest is room for a busy machine.
            assert time.monotonic() - started < 20, profile.name

    def test_a_plain_part_of_only_ampersands_is_kept(self):
        out = _stored("", "& " * 100_000).content_html
        assert out.count("&amp;") == 100_000

    def test_the_size_limit_holds_for_the_plain_part(self):
        out = _html("", "x" * (clean.MAX_INPUT_CHARS + 10))
        assert len(out) == clean.MAX_INPUT_CHARS + len("<p></p>")


def test_no_module_runs_a_css_selector_on_a_parsed_document():
    """`soupsieve`, which runs them, is not safe on a hostile document."""
    users = [
        path for path in SRC.rglob("*.py")
        if "from bs4" in (text := path.read_text(encoding="utf-8")) or "import bs4" in text
    ]
    assert SRC / "reading/clean.py" in users
    selectors = {"select", "select_one", "css", "soupsieve"}
    for path in users:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        used = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
        used |= {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
        used |= {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
        assert not used & selectors, path


def test_a_link_whose_target_holds_the_readers_address_keeps_its_target():
    link = ("https://click.example.net/c?url=https%3A%2F%2Fexample.com%2Fa%3Fid%3D7%26u%3D"
            + READER.replace("@", "%2540"))
    html = clean_mail(f'<p><a href="{link}">Read it</a></p>', "", own_address=READER).html
    assert 'href="https://example.com/a?id=7"' in html
