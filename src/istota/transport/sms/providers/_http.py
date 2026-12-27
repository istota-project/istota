"""The one POST a send is.

A second attempt could text somebody twice, so nothing here retries and no
redirect is followed. The client is made for the send and closed after it:
a proxy setting httpx cannot use then costs that send, and not the adapter
that also receives webhooks.
"""

from __future__ import annotations

import os
import ssl
from collections.abc import Mapping

import certifi
import httpx

_CA_VARIABLES = ("SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE")


def trusted_roots() -> ssl.SSLContext:
    """The public roots, and every CA file or directory the environment names."""
    context = ssl.create_default_context(cafile=certifi.where())
    for name in _CA_VARIABLES:
        value = os.environ.get(name, "")
        # OpenSSL reads SSL_CERT_DIR as a list of directories.
        for path in value.split(os.pathsep) if name == "SSL_CERT_DIR" else [value]:
            if os.path.isdir(path):
                context.load_verify_locations(capath=path)
            elif os.path.isfile(path):
                context.load_verify_locations(cafile=path)
    return context


def post_once(
    url: str,
    *,
    timeout: float,
    headers: Mapping[str, str] | None = None,
    auth: tuple[str, str] | None = None,
    form: Mapping[str, str] | None = None,
    json: Mapping[str, object] | None = None,
) -> httpx.Response:
    """POST once and return the whole answer, or raise."""
    with httpx.Client(
        timeout=timeout, follow_redirects=False, verify=trusted_roots(),
    ) as client:
        return client.post(
            url,
            headers={"Accept": "application/json", "User-Agent": "istota-sms", **(headers or {})},
            auth=auth, data=form, json=json,
        )


__all__ = ["post_once", "trusted_roots"]
