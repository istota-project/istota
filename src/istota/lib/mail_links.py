"""What the links of a newsletter are: chrome, tracking wrappers, or articles.

One set of rules for the two readers of newsletter mail: the briefings source,
which turns it into markdown for a prompt (``briefings/sources/_html.py``), and
the feeds module, which keeps it as HTML (``feeds/newsletters/clean.py``).
Best effort on purpose. A rule here decides what a reader is shown and never
what is safe to open.
"""

import re
from urllib.parse import parse_qsl, unquote, unquote_plus, urlparse

HTTP_URL_RE = re.compile(r"^https?://", re.IGNORECASE)

# Destinations that are newsletter chrome rather than content.
NOISE_URL_RE = re.compile(
    r"unsubscribe|opt[-_]?out|"
    r"(?:email[-_]?)?preferences|manage[-_]?(?:your[-_]?)?(?:subscription|email)|"
    r"view[-_a-z0-9]{0,12}browser|web[-_]?version|"
    r"twitter\.com/intent|x\.com/intent|facebook\.com/sharer|"
    r"linkedin\.com/(?:share|shareArticle)|reddit\.com/submit|"
    r"t\.me/share|api\.whatsapp\.com/send|pinterest\.[a-z]+/pin/create",
    re.IGNORECASE,
)
# The same chrome recognised by its label, for the redirect-wrapped case where
# the URL is opaque.
NOISE_LABEL_RE = re.compile(
    r"^(?:"
    r"unsubscribe|un-?subscribe.*|view (?:this )?(?:in|on) (?:your )?browser|"
    r"view (?:in|as) web.*|web version|manage (?:your )?(?:preferences|subscription|email).*|"
    r"(?:email |notification )?preferences|update (?:your )?preferences|"
    r"share on \w+|tweet this|forward to a friend|privacy policy|terms(?: of \w+)?|"
    r"advertise|sponsor this newsletter"
    r")$",
    re.IGNORECASE,
)

# A label that leads to the web version of the message it is in: "View in
# browser", "Trouble reading this? View it online", "Read online".
WEB_VERSION_LABEL_RE = re.compile(
    r"^(?:[^?]{1,60}\?\s+)?"
    r"(?:(?:please )?click (?:here )?to )?"
    r"(?:"
    r"(?:view|read|see|open)"
    r"(?: (?:this|it|the|our|full|e-?mail|message|newsletter|issue|post|edition|version)){0,4}"
    r"(?: online| (?:in|on|with|as) (?:(?:your|a|an|the) )?"
    r"(?:(?:web|internet) ?)?(?:browser|web|page))"
    r"|(?:(?:view|read|see|open) )?(?:the )?(?:web|online|browser)[- ]?version"
    r")$",
    re.IGNORECASE,
)

# Query params that conservatively carry the real destination of a redirect
# wrapper. Only unwrapped when the value is an absolute http(s) URL, which is
# what keeps `?u=<user-id>` from being mistaken for a target.
_REDIRECT_PARAMS = (
    "url", "u", "redirect", "redirect_url", "redirect_uri", "redirecturl",
    "target", "dest", "destination", "link",
)
_MAX_UNWRAP_HOPS = 3

# Query params that name the campaign or the reader and never the page. Only
# names that mean nothing else: `e`, `r` or `id` can be what the page is.
_TRACKING_PREFIXES = ("utm_",)
_TRACKING_PARAMS = frozenset({
    "mc_cid", "mc_eid", "_hsenc", "_hsmi", "_hsfp", "__hstc", "__hssc",
    "mkt_tok", "vero_id", "vero_conv", "ck_subscriber_id", "oly_enc_id",
    "oly_anon_id", "ml_subscriber", "ml_subscriber_hash", "_bhlid", "__s",
    "email", "email_address", "emailaddress", "recipient", "recipient_id",
    "subscriber", "subscriber_id", "subscriberid",
})


def unwrap_redirect(url: str) -> str:
    """Resolve a tracking wrapper to the destination it carries, if it does.

    Conservative on purpose: only an allowlisted query param whose value is an
    absolute ``http(s)`` URL is unwrapped. Anything else — an opaque
    ``/click/<hash>``, a ``u=<user-id>``, a non-http target — is returned
    unchanged, on the reasoning that a working tracked link still lands the
    reader on the article, while a wrong guess sends them somewhere else.
    """
    current = url
    for _ in range(_MAX_UNWRAP_HOPS):
        try:
            query = urlparse(current).query
        except ValueError:
            return current
        if not query:
            return current
        params = dict(parse_qsl(query, keep_blank_values=False))
        target = None
        for key in _REDIRECT_PARAMS:
            raw = params.get(key)
            if not raw:
                continue
            candidate = unquote(raw)
            if HTTP_URL_RE.match(candidate):
                target = candidate
                break
        if target is None or target == current:
            return current
        current = target
    return current


def strip_tracking_params(url: str, *, own_address: str = "") -> str:
    """``url`` without the params that name the campaign or the reader.

    With ``own_address``, a param whose value holds that address goes too,
    plain or percent-encoded. What is kept is kept byte for byte: a site may
    sign its query as written. Never raises.
    """
    page, mark, fragment = url.partition("#")
    base, asked, query = page.partition("?")
    if not asked:
        return url
    address = own_address.strip().lower()
    kept = []
    for param in query.split("&"):
        name, _, value = param.partition("=")
        name = unquote_plus(name).lower()
        if name.startswith(_TRACKING_PREFIXES) or name in _TRACKING_PARAMS:
            continue
        # Twice, for an address inside a URL that is itself a value.
        if address and address in unquote(unquote(value)).lower():
            continue
        kept.append(param)
    query = "&".join(kept)
    return base + ("?" + query if query else "") + mark + fragment
