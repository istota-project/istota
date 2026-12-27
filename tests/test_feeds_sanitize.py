"""Tests for feed HTML/image helpers in ``istota.feeds.sanitize``.

Covers the image-dedup + hero-strip helpers that keep the reader from
painting the same image twice (hero + body) or N times (resolution
variants), plus the inline-``<video>`` rules. Pure functions — no network,
no feedparser.
"""

import subprocess
import sys

import pytest

from istota.feeds.sanitize import (
    dedupe_image_variants,
    extract_images,
    html_to_text,
    image_identity,
    remove_images,
    sanitize_html,
)
from istota.lib import html_clean


class TestImageIdentity:
    def test_resolution_variants_share_identity(self):
        # Guardian serves the same photo at several widths; the width/signature
        # query params differ but the path is identical.
        a = "https://i.guim.co.uk/img/media/abc/master/3049.jpg?width=140&s=aaa"
        b = "https://i.guim.co.uk/img/media/abc/master/3049.jpg?width=700&s=ccc"
        assert image_identity(a) == image_identity(b)

    def test_distinct_images_differ(self):
        a = "https://cdn.example.com/one.jpg?width=700"
        b = "https://cdn.example.com/two.jpg?width=700"
        assert image_identity(a) != image_identity(b)

    def test_non_image_path_keeps_query(self):
        # A CDN that distinguishes images purely by query must NOT collapse.
        a = "https://cdn.example.com/image.php?id=1"
        b = "https://cdn.example.com/image.php?id=2"
        assert image_identity(a) != image_identity(b)


class TestTumblrImageIdentity:
    """Tumblr NPF media URLs vary by CDN shard and rendered size.

    ``https://64.media.tumblr.com/<media-key>/<post-key>-NN/s500x750/<hash>.jpg``
    — the leading ``64.`` is a shard and ``s500x750`` a size segment; the
    filename is a content hash. Neither the shard nor the size changes which
    picture it is (ISSUE-162).
    """

    BASE = "media.tumblr.com/aaa111/bbb222-01/{size}/deadbeef.jpg"

    def test_shard_and_size_variants_share_identity(self):
        a = "https://64." + self.BASE.format(size="s500x750")
        b = "https://72." + self.BASE.format(size="s1280x1920")
        assert image_identity(a) == image_identity(b)

    def test_shardless_host_matches_sharded(self):
        a = "https://64." + self.BASE.format(size="s500x750")
        b = "https://" + self.BASE.format(size="s500x750")
        assert image_identity(a) == image_identity(b)

    def test_distinct_content_hashes_differ(self):
        a = "https://64.media.tumblr.com/aaa111/bbb222-01/s500x750/deadbeef.jpg"
        b = "https://64.media.tumblr.com/aaa111/bbb222-01/s500x750/cafebabe.jpg"
        assert image_identity(a) != image_identity(b)

    def test_media_key_alone_does_not_merge(self):
        # Deliberate non-goal: same media-key, different content hash stays
        # distinct (could be a different crop/edit). See ISSUE-162.
        a = "https://64.media.tumblr.com/aaa111/bbb222-01/s500x750/deadbeef.jpg"
        b = "https://64.media.tumblr.com/aaa111/ccc333-02/s640x960/cafebabe.jpg"
        assert image_identity(a) != image_identity(b)

    def test_query_string_ignored(self):
        a = "https://64." + self.BASE.format(size="s500x750")
        b = "https://64." + self.BASE.format(size="s500x750") + "?v=2"
        assert image_identity(a) == image_identity(b)

    def test_non_tumblr_host_with_size_shaped_segment_untouched(self):
        # A path segment that merely *looks* like a tumblr size segment must
        # not be stripped on some other host.
        a = "https://cdn.example.com/s500x750/one.jpg"
        b = "https://cdn.example.com/s100x100/one.jpg"
        assert image_identity(a) != image_identity(b)


class TestDedupeImageVariants:
    def test_collapses_tumblr_size_variants_keeping_largest(self):
        small = "https://64.media.tumblr.com/aaa/bbb-01/s250x400/hash.jpg"
        large = "https://72.media.tumblr.com/aaa/bbb-01/s1280x1920/hash.jpg"
        assert dedupe_image_variants([small, large]) == [large]
        # Order of arrival must not change which one wins.
        assert dedupe_image_variants([large, small]) == [large]

    def test_collapses_variants_keeping_widest(self):
        urls = [
            "https://i.guim.co.uk/img/media/abc/master/3049.jpg?width=140&s=aaa",
            "https://i.guim.co.uk/img/media/abc/master/3049.jpg?width=460&s=bbb",
            "https://i.guim.co.uk/img/media/abc/master/3049.jpg?width=700&s=ccc",
        ]
        out = dedupe_image_variants(urls)
        assert out == [
            "https://i.guim.co.uk/img/media/abc/master/3049.jpg?width=700&s=ccc"
        ]

    def test_keeps_distinct_images_in_order(self):
        urls = [
            "https://cdn.example.com/a.jpg?width=100",
            "https://cdn.example.com/b.jpg?width=100",
        ]
        assert dedupe_image_variants(urls) == urls

    def test_empty(self):
        assert dedupe_image_variants([]) == []


class TestRemoveImages:
    def test_removes_matching_img_and_empty_wrappers(self):
        html = (
            '<p class="feature-image"><a href="https://p.com/a">'
            '<img src="https://p.com/cover.jpg"></a></p>'
            "<p>Looking to save on gear</p>"
        )
        out = remove_images(html, ["https://p.com/cover.jpg"])
        assert "cover.jpg" not in out
        assert "Looking to save on gear" in out
        # The now-empty <a>/<p> wrappers are cleaned up, no dangling link.
        assert "https://p.com/a" not in out

    def test_matches_by_identity_ignoring_resolution_query(self):
        html = '<p><img src="https://x.com/lead.jpg?width=1600"></p><p>body</p>'
        out = remove_images(html, ["https://x.com/lead.jpg?width=700"])
        assert "lead.jpg" not in out
        assert "body" in out

    def test_preserves_non_hero_inline_images(self):
        html = (
            '<p><img src="https://x.com/lead.jpg"></p><p>intro</p>'
            '<figure><img src="https://x.com/mid.jpg"></figure><p>more</p>'
        )
        out = remove_images(html, ["https://x.com/lead.jpg"])
        assert "lead.jpg" not in out
        assert "mid.jpg" in out
        assert extract_images(out) == ["https://x.com/mid.jpg"]

    def test_noop_without_targets(self):
        html = '<p><img src="https://x.com/a.jpg"></p>'
        assert remove_images(html, []) == html


class TestVideoPlayability:
    """A stored ``<video>`` must be startable.

    ``video`` has been an allowed tag for a while, but the attribute allowlist
    dropped everything that makes one usable: ``controls`` survived only if the
    author happened to set it, and ``loop``/``muted`` were stripped outright. A
    Tumblr GIF-as-mp4 — authored as an autoplaying muted loop with no controls,
    precisely so it does not look like a video player — therefore stored as a
    tag with no way to start it: a dead black box in the card and the reader.

    So ``controls`` is added when the author left it off, and the two
    attributes describing how it should play once started are kept.
    """

    def test_adds_controls_when_absent(self):
        out = sanitize_html('<video src="https://x.test/clip.mp4"></video>')
        assert "controls" in out
        assert 'src="https://x.test/clip.mp4"' in out

    def test_keeps_existing_controls_without_duplicating(self):
        out = sanitize_html('<video controls src="https://x.test/clip.mp4"></video>')
        assert out.count("controls") == 1

    def test_source_child_video_gets_controls(self):
        out = sanitize_html('<video><source src="https://x.test/clip.mp4"></video>')
        assert '<video controls="">' in out

    def test_preserves_loop_and_muted(self):
        out = sanitize_html('<video loop muted src="https://x.test/clip.mp4"></video>')
        assert "loop" in out
        assert "muted" in out

    def test_video_mentioned_in_text_is_untouched(self):
        # Escaped markup is prose, not a tag; it must not sprout an attribute.
        out = sanitize_html("<p>Use the &lt;video&gt; element</p>")
        assert "controls" not in out


class TestVideoStripping:
    """What deliberately does *not* survive."""

    def test_strips_autoplay(self):
        # A grid of feed cards that all start playing on scroll is a different
        # request from "let me play this one".
        out = sanitize_html('<video autoplay src="https://x.test/clip.mp4"></video>')
        assert "autoplay" not in out

    def test_strips_intrinsic_dimensions(self):
        # The card and the reader bound a video with CSS; stored dimensions
        # would fight that and are what made a clip overflow its container.
        out = sanitize_html('<video width="1920" height="1080" src="https://x.test/c.mp4"></video>')
        assert "1920" not in out
        assert "1080" not in out

    def test_a_boolean_attribute_keeps_no_value(self):
        out = sanitize_html('<video controls="x" loop="loop" src="/c.mp4"></video>')
        assert out == '<video controls="" loop="" src="/c.mp4"></video>'

    def test_strips_event_handlers(self):
        out = sanitize_html('<video onerror="alert(1)" src="https://x.test/c.mp4"></video>')
        assert "onerror" not in out
        assert "alert(1)" not in out

    def test_content_without_video_is_unchanged(self):
        html = '<p>Hello <a href="https://example.com">link</a></p>'
        assert sanitize_html(html) == html


class TestBodyLinkProtocols:
    """ISSUE-780. ``data:`` is for media sources, never for a link.

    A navigated ``data:`` document is a phishing page in any engine that
    still allows top-level ``data:`` navigation from page content.
    """

    def test_data_href_is_dropped(self):
        out = sanitize_html('<a href="data:text/html,<h1>x</h1>">x</a>')
        assert "data:" not in out
        assert ">x</a>" in out

    def test_data_href_spellings_are_dropped(self):
        for href in (" DaTa:text/html,x", "&#100;ata:text/html,x", "da\tta:text/html,x"):
            out = sanitize_html(f'<a href="{href}">x</a>')
            assert "href" not in out, href

    def test_ordinary_links_are_kept(self):
        for href in ("https://example.com/a", "http://example.com/a",
                     "mailto:a@example.com", "/relative/path", "#anchor"):
            out = sanitize_html(f'<a href="{href}">x</a>')
            assert f'href="{href}"' in out, href

    def test_data_media_sources_are_kept(self):
        out = sanitize_html('<img src="data:image/png;base64,AAAA" alt="a">')
        assert 'src="data:image/png;base64,AAAA"' in out
        out = sanitize_html(
            '<video poster="data:image/png;base64,AAAA">'
            '<source src="data:video/mp4;base64,AAAA"></video>'
        )
        assert 'poster="data:image/png;base64,AAAA"' in out
        assert 'src="data:video/mp4;base64,AAAA"' in out

    def test_other_link_attributes_survive(self):
        out = sanitize_html('<a href="https://example.com" title="t" rel="nofollow">x</a>')
        assert 'title="t"' in out
        assert 'rel="nofollow"' in out

    def test_resanitising_stored_output_is_stable(self):
        html = (
            '<p>Hi <a href="https://example.com/?a=1&amp;b=2" title="t">link</a></p>'
            '<figure><img src="https://x.test/a.jpg" alt="a &amp; b"></figure>'
            '<video src="https://x.test/c.mp4"></video>'
        )
        once = sanitize_html(html)
        assert sanitize_html(once) == once


class TestScriptAndStyleContent:
    """ISSUE-1515. A script or a stylesheet is not part of what a post says."""

    @pytest.mark.parametrize("html", [
        "<p>Hello</p><style>.a{color:red}</style><script>var x=1;</script>",
        "<p>Hello</p><SCRIPT type=module>var x=1;</SCRIPT >",
        "<p>Hello</p><svg><style>.a{color:red}</style></svg>",
        "<p>Hello</p><script>var a='<script>';</script>",
    ])
    def test_contents_are_dropped(self, html):
        assert sanitize_html(html) == "<p>Hello</p>"

    def test_a_tag_that_is_never_closed_does_not_take_the_rest(self):
        # What a post that names the tag without escaping it looks like.
        out = sanitize_html("<p>Put a <script> in the head.</p><p>Then a <style>.</p>")
        assert out == "<p>Put a  in the head.</p><p>Then a .</p>"
        out = sanitize_html("<script>a()</script><p>Use <script> once.</p>")
        assert out == "<p>Use  once.</p>"

    def test_escaped_script_in_prose_is_kept(self):
        html = "<pre><code>&lt;script src=x&gt;&lt;/script&gt;</code></pre>"
        assert sanitize_html(html) == html


class TestAttributeAllowlist:
    def test_title_is_dropped_on_a_tag_that_does_not_allow_it(self):
        out = sanitize_html(
            '<p title="t">a</p><td title="t">b</td><video title="t" src="/c.mp4"></video>'
        )
        assert "title" not in out

    def test_no_rel_is_added_to_a_link(self):
        assert sanitize_html('<a href="https://x.test/">t</a>') == '<a href="https://x.test/">t</a>'


_JAVASCRIPT = [
    "javascript:alert(1)", "JaVaScRiPt:alert(1)", " javascript:alert(1)",
    "java\tscript:alert(1)", "java\nscript:alert(1)", "\x01javascript:alert(1)",
    "&#1;javascript:alert(1)", "java\x7fscript:alert(1)", "java\0script:alert(1)",
    "\x85javascript:alert(1)", "\xa0javascript:alert(1)", "&#106;avascript:alert(1)",
    "javascript&colon;alert(1)", "java&Tab;script:alert(1)", "javascript :alert(1)",
    "`javascript:alert(1)`", "&#0000106avascript:alert(1)", "&amp;#106;avascript:alert(1)",
]


class TestJavascriptAddresses:
    @pytest.mark.parametrize("address", _JAVASCRIPT)
    @pytest.mark.parametrize("html, attribute", [
        ('<a href="{}">t</a>', "href"),
        ('<img src="{}" alt="a">', "src"),
        ('<video src="{}"></video>', "src"),
        ('<video><source src="{}"></video>', "src"),
        ('<video poster="{}"></video>', "poster"),
        ('<img alt="a" srcset="{}">', "srcset"),
        ('<img alt="a" srcset="{} 2x">', "srcset"),
        ('<picture><source srcset="{} 2x"></picture>', "srcset"),
    ])
    def test_the_attribute_is_dropped(self, html, attribute, address):
        out = sanitize_html(html.format(address))
        assert attribute not in out
        assert "script" not in out

    def test_the_other_srcset_candidates_are_kept(self):
        out = sanitize_html(
            '<img srcset="https://x.test/a.jpg 1x, javascript:alert(1) 2x, /b.jpg 3x">'
        )
        assert out == '<img srcset="https://x.test/a.jpg 1x, /b.jpg 3x">'

    @pytest.mark.parametrize("srcset", [
        "https://x.test/a.jpg 1x, https://x.test/b.jpg 2x",
        "https://x.test/a.jpg 480w,https://x.test/b.jpg 800w",
        "https://x.test/w_1,h_2/a.jpg 1x,//x.test/w_3,h_4/a.jpg 2x",
        "data:image/png;base64,AA 1x, b.jpg 2x",
        "/a/b:c.jpg 1x", "a.jpg", "", ",,", "a.jpg (x, y) 1x, b.jpg",
        "10:30-notes.jpg 2x, b.jpg",
    ])
    def test_an_ordinary_srcset_is_untouched(self, srcset):
        assert f'srcset="{srcset}"' in sanitize_html(f'<img srcset="{srcset}">')


    def test_a_long_srcset_is_linear(self):
        import time
        started = time.monotonic()
        for part in ("a (,", "a,", ",", "a (", "(a"):
            sanitize_html(f'<img srcset="{part * 50000}">')
        assert time.monotonic() - started < 5


class TestWhatTheParserMustNotLose:
    """Markup nh3 on its own reads as text, or drops with its contents."""

    def test_a_lazy_loaded_picture_inside_noscript(self):
        out = sanitize_html(
            '<figure><img src="data:image/gif;base64,R0">'
            '<noscript><img src="https://x.test/r.jpg"></noscript></figure>'
        )
        assert out == (
            '<figure><img src="data:image/gif;base64,R0">'
            '<img src="https://x.test/r.jpg"></figure>'
        )

    @pytest.mark.parametrize("tag", [
        "iframe", "noembed", "noframes", "noscript", "textarea", "title", "xmp",
        "template", "TEMPLATE",
    ])
    def test_markup_inside_a_removed_element(self, tag):
        out = sanitize_html(f'<{tag} x="1"><b>kept</b></{tag}><p>after</p>')
        assert out == "<b>kept</b><p>after</p>"

    @pytest.mark.parametrize("space", ["\xa0", "\x85", "\u2003"])
    def test_a_script_whose_end_tag_has_another_name(self, space):
        out = sanitize_html(f"<p>one</p><script>x</script{space}><p>two</p>")
        assert out.endswith("<p>two</p>")

    def test_text_in_svg_and_math(self):
        assert sanitize_html("<p><svg><text>label</text></svg></p>") == "<p>label</p>"
        assert sanitize_html(
            "<p><math><mi>x</mi><mo>=</mo><mn>2</mn></math></p>"
        ) == "<p>x=2</p>"
        assert sanitize_html("<p>a <text>b</text> <mi>c</mi></p>") == "<p>a b c</p>"

    def test_the_blank_line_a_code_block_starts_with(self):
        html = "<pre>\n\n  a</pre>"
        assert sanitize_html(html) == html

    def test_a_tag_name_quoted_in_an_attribute(self):
        out = sanitize_html('<img src="/a.png" alt="the <title> and </iframe> tags">')
        assert out == '<img src="/a.png" alt="the &lt;title&gt; and &lt;/iframe&gt; tags">'

    def test_removed_blocks_keep_their_words_apart(self):
        out = sanitize_html("<section>one</section><SECTION class=x>two</SECTION>")
        assert html_to_text(out) == "one two"

    @pytest.mark.parametrize("html, text", [
        ("if a <b then c", "if a <b then c"),
        ("I </3 you<p>more</p>", "I </3 you more"),
        ("</3</3 <b>x</b>", "</3</3 x"),
        ("a < b && c > d", "a < b && c > d"),
        ('for (i=0;i<n;i++) s="a"; done', 'for (i=0;i<n;i++) s="a"; done'),
        ("if (a<b) x = 'q'; return", "if (a<b) x = 'q'; return"),
        ("https://x.test/?a=1&copy=2&section=3&notit;", "https://x.test/?a=1&copy=2&section=3&notit;"),
        ("AT&T &copy; &#8212; &hellip;", "AT&T \u00a9 \u2014 \u2026"),
    ])
    def test_plain_text_with_markup_characters(self, html, text):
        assert html_to_text(sanitize_html(html)) == text

    def test_a_tag_cut_off_inside_its_attributes_is_dropped(self):
        assert sanitize_html('<p>a</p><img src="https://x.test/a') == "<p>a</p>"
        assert sanitize_html("<p>a</p><img src=") == "<p>a</p>"
        assert sanitize_html('<p>a</p><img src="https://x.test/a.jpg" ') == "<p>a</p>"

    def test_control_characters_do_not_reach_the_text(self):
        assert sanitize_html("a\x01b\x02<b>c\x1b</b>") == "a?b?<b>c?</b>"
        assert sanitize_html("a&#1;b&#x0B;c&#031;d&#9;e&#33;") == "abcd\te!"

    def test_a_lone_surrogate_does_not_raise(self):
        assert "b" in sanitize_html("<p>a\ud800b</p>")

    def test_a_block_holding_only_a_raw_no_break_space_is_still_empty(self):
        html = sanitize_html('<p><img src="https://x.test/a.jpg">\xa0</p><p>t</p>')
        assert remove_images(html, ["https://x.test/a.jpg"]) == "<p>t</p>"

    def test_the_authors_own_spacing_outlives_a_removed_image(self):
        html = sanitize_html(
            '<p><img src="https://x.test/a.jpg"></p><p>a</p><p>&nbsp;</p>'
            '<p>b&nbsp;<img src="https://x.test/a.jpg">&nbsp;c</p>'
        )
        assert remove_images(html, ["https://x.test/a.jpg"]) == (
            "<p>a</p><p>&nbsp;</p><p>b&nbsp;&nbsp;c</p>"
        )


class TestCleaningTwice:
    @pytest.mark.parametrize("html", [
        '<video src="https://x.test/c.mp4"></video>',
        '<video><source src="https://x.test/c.mp4"></video>',
        '<video src="https://x.test/c.mp4" controls="controls" muted loop></video>',
        "<p>a\xa0b &nbsp; &copy; &amp;lt; &unknown; \x01 <b x",
        "<p>a<section><p>b</section>c<table>x<tr><td>d",
        "<ul><li>a<article><li>b</article></ul>",
        '<a href="/1">one <a href="/2">two</a></a>',
        '<a href="/1">a<table><tr><td>b<a href="/2">c</a></table>d',
        "<svg><title><b>x</b></title></svg><noscript><p>y</noscript>",
        '<img alt="<iframe> &quot;q&quot; it\'s > <" src="/a?b=1&copy=2">',
        "<b><i>x</b>y</i><pre>\n\n a</pre>",
    ])
    def test_changes_nothing(self, html):
        once = sanitize_html(html)
        assert sanitize_html(once) == once


class TestManyEscapes:
    """ISSUE-1527. nh3 searches the rest of a text again after each "&" and
    after each character from U+0080 to U+00BF, so clean_html marks them."""

    @pytest.mark.parametrize("body", [
        "&amp;" * 20_000 + "a" * 8_000_000,
        "word &amp; " * 300_000,
        "\xa0" * 500_000,
        "\u00a9 " * 500_000,
        "&copy; " * 500_000,
    ], ids=["then text", "between words", "nbsp", "sign", "reference"])
    @pytest.mark.parametrize("wrap", [
        "<p>{}</p>", '<img src="/a.png" alt="{}">', '<a href="/a?{}">x</a>',
    ], ids=["text", "alt", "href"])
    def test_are_linear(self, wrap, body):
        import time
        started = time.monotonic()
        sanitize_html(wrap.format(body))
        assert time.monotonic() - started < 4

    @pytest.mark.parametrize("html", [
        # An end tag with nothing open does not end the text around it.
        "<p>" + ("&amp;" * 300 + "</b x='>&amp;'>") * 2_000,
        # The filter drops the first candidate, and what is left moves forward.
        f'<img srcset="javascript:{"a" * 8_000_000} 1x, /{"&amp;b" * 600_000} 2x">',
    ], ids=["stray tags", "shortened srcset"])
    def test_are_linear_wherever_they_end_up(self, html):
        import time
        started = time.monotonic()
        sanitize_html(html)
        assert time.monotonic() - started < 4

    @pytest.mark.parametrize("before", [0, 254, 255])
    def test_a_host_among_the_first_keeps_its_link(self, before):
        html = "x" + "&nbsp;" * before + '<a href="https://col\xb7legi.test/?a=1&amp;b=2">x</a>'
        assert sanitize_html(html) == html

    def test_nothing_is_lost(self):
        link = '<a href="https://x.test/?a=1&amp;b=\xb72">\xabone\xbb &amp; two&nbsp;\xa9</a>'
        html = f"<p>{link * 1000}</p>"
        assert sanitize_html(html) == html

    @pytest.mark.parametrize("html", [
        "<p>a\xa0b &nbsp; &copy; &amp;lt; &unknown; \x01 <b x",
        "&AMP;&#38;&#x26;&#0038;&#xA0;&#160;&NonBreakingSpace;&#150;&#x81;&raquo;",
        "<p>&amp;&lt;&amp;&gt;&amp;&quot;</p>",
        "<table>&amp;<tr>\xa9<td>&nbsp;</table>",
        "<pre>\n\n&amp;a</pre><pre>&copy;\n</pre>",
        "<section>&amp;</section><section>\xbb</section>",
        '<img alt="<iframe> &quot;q&quot; & \xab it\'s > <" src="/a?b=1&copy=2&amp;c">',
        "<img alt=a&amp;b\xa9 src=/a?b&amp;c>",
        '<a href="/1?a&b">one&amp;<a href="/2?\xa9">two\xa9</a></a>',
        "<a&amp;b>x</a&amp;b><p a&amp;b='&amp;'>&copy</p><!-- &amp; -->&amp;",
        '<img srcset="/a?b&amp;c 1x, javascript:&amp; 2x" src="/a.jpg">',
        "<script>a && b</script>&amp;<style>\xa9</style><script>&amp;",
        "if a &amp; <b then \xa9",
        "<p>one</p><script>x</script\xa0><p>two</p>",
    ])
    def test_marked_or_not_the_result_is_the_same(self, monkeypatch, html):
        from istota.feeds.sanitize import _clean
        monkeypatch.setattr(html_clean, "_MAX_BARE", 10**9)
        bare = _clean(html)
        monkeypatch.setattr(html_clean, "_MAX_BARE", 0)
        assert _clean(html) == bare
        assert "\ufdd0" not in bare

    @pytest.mark.parametrize("mark", [
        "&gt;\ufdd0", ">\ufdd0", "&gt;&#xFDD0;", "&#62;&#0064976;", ">\ufdd0\ufdd0",
    ])
    @pytest.mark.parametrize("limit", [0, 10**9])
    def test_an_author_cannot_write_the_mark(self, monkeypatch, limit, mark):
        """Taking it out would join up an address nh3 did not see."""
        monkeypatch.setattr(html_clean, "_MAX_BARE", limit)
        out = html_clean.clean_html(
            f'<a href="java{mark}script:alert(1)">x{mark}&amp;</a>',
            tags={"a"}, attributes={"a": {"href"}}, url_schemes={"https"},
        )
        assert "javascript" not in out
        assert "\ufdd0" not in out
        assert "&gt;\ufffd" in out

    @pytest.mark.parametrize("spelling", [
        "java&#115;cript:alert(1)", "java&#x73;cript:alert(1)", "javascript&colon;alert(1)",
        "&#106;avascript:alert(1)", "java&Tab;script:alert(1)", "java&#10;script:alert(1)",
    ])
    def test_a_scheme_spelled_with_references_is_still_judged(self, monkeypatch, spelling):
        monkeypatch.setattr(html_clean, "_MAX_BARE", 0)
        assert html_clean.clean_html(
            f'<a href="{spelling}">x</a>',
            tags={"a"}, attributes={"a": {"href"}}, url_schemes={"https"},
        ) == "<a>x</a>"


class TestLeadingBlanks:
    @pytest.mark.parametrize("html, expected", [
        ("\n  <p>words</p>", "<p>words</p>"),
        ("<div>&nbsp;<div><span>&nbsp;</span></div><h2>Today</h2></div>", "<div><h2>Today</h2></div>"),
        ("<br><br><p>\u200b\u034f &nbsp;</p><p>&nbsp;words<br>more</p>", "<p>words<br>more</p>"),
        ("<ul><li></li><li>one</li></ul>", "<ul><li>one</li></ul>"),
        ("<div>&nbsp;</div>", ""),
        ("words <br><br> more &nbsp;", "words <br><br> more &nbsp;"),
        ("<p>one</p><p>&nbsp;</p><p>two</p>", "<p>one</p><p>&nbsp;</p><p>two</p>"),
        ("<pre>  indented</pre>", "<pre>  indented</pre>"),
        ('<p> <img src="https://example.com/a.png"></p>', '<p><img src="https://example.com/a.png"></p>'),
        ("<table><tbody><tr><td></td><td>1</td></tr></tbody></table>",
         "<table><tbody><tr><td></td><td>1</td></tr></tbody></table>"),
    ])
    def test_a_body_starts_with_its_first_words(self, html, expected):
        assert sanitize_html(html) == expected
        assert (sanitize_html(expected) or "") == expected

    def test_a_link_with_a_bracket_in_its_address(self):
        html = sanitize_html('<p>&nbsp;<a href="https://example.com/?a=1>2" title="a > b">words</a></p>')
        assert html.startswith("<p><a ") and html.endswith(">words</a></p>")


class TestHtmlToText:
    """ISSUE-957. ``content_text`` is plain text, so character references
    in the HTML are decoded rather than stored as literal ``&#x27;``."""

    def test_entities_are_decoded(self):
        html = "<p>The patient&#x27;s &quot;supply disruption&quot; &amp; more</p>"
        assert html_to_text(html) == 'The patient\'s "supply disruption" & more'

    def test_escaped_markup_becomes_text_not_a_stripped_tag(self):
        assert html_to_text("<p>use &lt;b&gt;bold&lt;/b&gt;</p>") == "use <b>bold</b>"

    def test_decoded_once_only(self):
        assert html_to_text("<p>&amp;lt;tag&amp;gt;</p>") == "&lt;tag&gt;"

    def test_whitespace_from_entities_collapses(self):
        assert html_to_text("<p>a&nbsp;&nbsp;b&#10;c</p>") == "a b c"


class TestWithoutNh3:
    """ISSUE-780. With nh3 missing, no HTML is stored at all.

    The old fallback was a regex blacklist that passed an unquoted or
    entity-encoded ``javascript:`` href straight through.
    """

    def _no_nh3(self, monkeypatch):
        import istota.feeds.sanitize as mod
        monkeypatch.setattr(mod, "_HAS_NH3", False)

    def test_unquoted_javascript_href_leaves_no_markup(self, monkeypatch):
        self._no_nh3(monkeypatch)
        out = sanitize_html("<a href=javascript:alert(1)>x</a>")
        assert "<" not in out
        assert "href" not in out
        assert "x" in out

    def test_entity_encoded_javascript_href_leaves_no_markup(self, monkeypatch):
        self._no_nh3(monkeypatch)
        out = sanitize_html('<a href="&#106;avascript:alert(1)">y</a>')
        assert "<" not in out
        assert "href" not in out
        assert "y" in out

    def test_text_is_escaped_and_script_bodies_dropped(self, monkeypatch):
        self._no_nh3(monkeypatch)
        out = sanitize_html(
            "<p>1 &lt; 2 &amp; <b>bold</b></p><script>steal()</script>"
            "<style>p{}</style>&lt;img src=x onerror=alert(1)&gt;"
        )
        assert "<" not in out
        assert "steal" not in out
        assert "1 &lt; 2 &amp; bold" in out
        assert "&lt;img src=x onerror=alert(1)&gt;" in out
        assert "p{}" not in out

    def test_escaped_entity_text_is_not_decoded_twice(self, monkeypatch):
        self._no_nh3(monkeypatch)
        assert sanitize_html("<p>&amp;lt;tag&amp;gt; it&#x27;s</p>") == "&amp;lt;tag&amp;gt; it's"

    def test_markup_only_input_is_none(self, monkeypatch):
        self._no_nh3(monkeypatch)
        assert sanitize_html('<img src="https://x.test/a.jpg">') is None

    def test_unclosed_script_tags_are_linear(self, monkeypatch):
        # A lazy regex over unclosed tags took about ten seconds on this.
        import time
        self._no_nh3(monkeypatch)
        started = time.monotonic()
        out = sanitize_html("<p>kept</p>" + "<script>" * 20000)
        assert time.monotonic() - started < 2
        assert out == "kept"

    def test_closed_script_and_style_with_text_after(self, monkeypatch):
        self._no_nh3(monkeypatch)
        out = sanitize_html("a<SCRIPT type=x>bad()</Script >b<style>p{}</style>c")
        assert out == "a b c"

    def test_an_install_that_lacks_the_package(self):
        code = (
            "import sys; sys.modules['nh3'] = None\n"
            "from istota.feeds.sanitize import sanitize_html\n"
            "from istota.briefings.sources._html import html_to_markdown\n"
            "print(sanitize_html('<b>a</b><script>x</script>'))\n"
            "print(html_to_markdown('<p><a href=\"https://x.test/1\">b</a></p><style>x</style>'))\n"
        )
        out = subprocess.run(
            [sys.executable, "-c", code], capture_output=True, text=True, check=True,
        )
        assert out.stdout.splitlines() == ["a", "[b](https://x.test/1)"]
