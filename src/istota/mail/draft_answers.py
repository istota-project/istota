"""Answering a held outbound draft away from its card: the review link's digest.

The review page (`webui/app.py`, the ``draft_review`` secret link) shows a
draft and posts back the digest of what it showed. The POST sends or discards
only when the draft still digests the same, so an edit between the page load
and the press refuses rather than sending text the user never read.
"""

from __future__ import annotations

import json

from istota.relay.requests import text_hash


def review_digest(draft) -> str:
    """The digest of what the review page shows for ``draft``, and what release sends.

    Every field that decides the mail is in it, Bcc and the account included,
    so the page's GET and its POST compare the same thing.
    """
    shown = {
        "to": list(draft.to_addrs),
        "cc": list(draft.cc_addrs),
        "bcc": list(draft.bcc_addrs),
        "subject": draft.subject,
        "body": draft.body,
        "html": bool(draft.html),
        "attachments": list(draft.attachments),
        "account_id": draft.account_id,
    }
    return text_hash(json.dumps(shown, sort_keys=True, ensure_ascii=True, separators=(",", ":")))
