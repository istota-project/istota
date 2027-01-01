"""Whether a text asks for something public: a link, a post, a published page.

`public` has no name that the user's words could hold, so this looks for what people say
when they want it, in the languages `[i18n] languages` offers. All are tried whatever the
user's language, since people mix them. It errs towards the user. A language with no stem
here is "not known", and a share then opens a finding that an admin closes.
"""

from __future__ import annotations

import re

from istota.lib.text_match import fold_text

#: How words begin that ask for something public.
STEMS = (
    "publi", "pubbli", "offentlig", "offentlich", "veroffentlich", "openbaar", "openbare",
    "opubliku", "upubliczn", "zverejn", "verejn", "публі", "опублік", "оприлюдн",
    "blog", "блог", "wordpress", "website", "webseite",
)
#: How words for a link begin. In a text with a URL they mean that one.
LINKS = ("link", "enlace", "lien", "odkaz", "lank", "odnosnik", "collegament", "посиланн", "лінк")

_PUBLIC = re.compile(r"\b(?:%s)" % "|".join(map(fold_text, STEMS)))
# Not "linked", nor a service with that in its name.
_LINK = re.compile(r"\b(?:%s)(?!ed)" % "|".join(map(fold_text, LINKS)))
_URL_REST = re.compile(r"://\S*")


def asked(text: str) -> bool:
    # What stands in a URL is the name of a page, and no word of the user's.
    folded = fold_text(_URL_REST.sub(" ", text))
    return bool(_PUBLIC.search(folded) or "://" not in text and _LINK.search(folded))
