"""The headers Gmail writes above a message it received."""

from __future__ import annotations


def gmail_block(domain, results=None):
    """What Gmail writes above a message it received, in its order. The layout is
    that of real messages in public mail corpora; ``results`` replaces the
    checks, which pass for ``domain``."""
    if results is None:
        results = (
            f'dkim=pass header.i=@{domain} header.s=s1 header.b="aB1/c";       '
            f"spf=pass (google.com: domain of lee@{domain} designates 192.0.2.7 as "
            f"permitted sender) smtp.mailfrom=lee@{domain};       "
            f"dmarc=pass (p=NONE sp=NONE dis=NONE) header.from={domain}"
        )
    return [
        {"name": "Delivered-To", "value": "alice@gmail.example"},
        {"name": "Received", "value": "by 2002:a05:612c:711:b0:381:73ac:3a65 with SMTP id "
                                      "ft17csp1; Mon, 01 Jun 2026 00:00:00 -0700 (PDT)"},
        {"name": "X-Received", "value": "by 2002:a17:906:7e0e:b0:7c0:d6b6:1ee9 with SMTP id e14"},
        {"name": "ARC-Authentication-Results", "value": f"i=1; mx.google.com;       {results}"},
        {"name": "Return-Path", "value": f"<lee@{domain}>"},
        {"name": "Received", "value": f"from mail.{domain} (mail.{domain}. [192.0.2.7])        "
                                      "by mx.google.com with ESMTPS id a1        for "
                                      "<alice@gmail.example>; Mon, 01 Jun 2026 00:00:00 -0700"},
        {"name": "Received-SPF", "value": "pass (google.com: domain of ...) client-ip=192.0.2.7;"},
        {"name": "Authentication-Results", "value": f"mx.google.com;       {results}"},
    ]


def received_by_gmail(message, domain="example.org", results=None):
    message["payload"]["headers"][:0] = gmail_block(domain, results)
    return message
