# Mobile pairing, version 1

This page is the contract for signing in the iOS app by scanning a QR code: the payload the web UI shows, the routes that mint and spend it, and what the app must check. It is normative. "Must" means a reader or client that does otherwise is wrong.

The server is the one encoder (`mobile_auth.pairing_payload` and `mobile_auth.pairing_server` in `src/istota/webui/mobile_auth.py`). The test vectors in `tests/fixtures/mobile_pairing_v1/` are the contract between this repository and the iOS app, which keeps a copy naming the commit it came from. A change to this page, the encoder or the vectors is a change to both.

## What a code is

A pairing code is a bearer credential. Whoever holds it can sign in as the user who showed it, once, within five minutes. It carries the same authority as the session that minted it and nothing more: an ordinary web session for that user, by the same sign-in method and credential epoch. It does not enrol push, location or a device token; those stay separate actions with their own consent.

The server stores only a SHA-256 digest of the code. The raw code leaves the server once, in the mint response, and is never logged.

## Flow

1. A signed-in browser calls `POST /istota/api/mobile/pairings` and shows the returned payload as a QR code, polling `GET /istota/api/mobile/pairings/{id}` for the phone's progress.
2. The app scans the payload and runs ordinary discovery against `server` (`<server>api/mobile/config`). The manifest must list `1` in `auth.pairing.versions`.
3. After the user confirms, the app generates a verifier, challenge and state exactly as for browser sign-in and posts `{pairing, challenge, state}` to `<server>auth/mobile/pair`.
4. The server spends the code and, in the same transaction, creates an already-approved handoff request for the minting user. It answers `{request_id, code, state}`.
5. The app runs the existing exchange (`POST /istota/auth/mobile/exchange`) and receipt (`GET /istota/api/mobile/session`), unchanged from [browser sign-in](../../development/internals/web.md#ios-browser-sign-in).

The pair route replaces only the browser half of the handoff. The request row it writes is the one a browser approval would leave, so the exchange cannot tell them apart.

## Payload

Compact JSON with no whitespace, in this key order:

```json
{"istota":"pair","v":1,"server":"https://example.com/istota/","code":"<43 characters>"}
```

| Key | Value |
| --- | --- |
| `istota` | The string `pair`. This is what tells a pairing payload apart from a location provisioning code (`{v, endpoint, token}`) or a plain address. |
| `v` | The integer `1`. |
| `server` | The installation's canonical base URL, built from `[site] public_hostname`, or without one from `[site] hostname`, never from `Host` or `X-Forwarded-Host`: `https`, the host in ASCII (an internationalized name in its `xn--` form), the port only when it is not 443, and the path `/istota/` with its trailing slash. |
| `code` | 32 random bytes as unpadded, canonical base64url: 43 characters. |

The payload is JSON rather than a URL so that a generic scanner, including the iPhone Camera app, does not offer to open it, which would put the code in a browser's history.

A reader must:

- treat a string that is not a JSON object with `"istota": "pair"` as not a pairing payload, and pass it to its other scanners;
- refuse a pairing payload longer than 1024 characters;
- refuse duplicate keys, unknown keys and missing keys;
- refuse a `v` that is not the integer `1` (`1.0` and `true` included);
- refuse a `server` that is not already canonical: not `https`, carrying userinfo, a query or a fragment, an explicit `:443`, a non-ASCII host, or a path without exactly one trailing slash;
- refuse a `code` that is not 43 characters of canonical unpadded base64url;
- accept the keys in any order.

`valid.json` holds what the server emits, `accepted` inside it holds payloads a reader must accept that the server never emits, and `invalid.json` holds payloads a reader must refuse, each with its reason.

## Routes

| Route | Who | Behaviour |
| --- | --- | --- |
| `POST /istota/api/mobile/pairings` | Signed-in session, origin-checked | Mints a code for the session's user, sign-in method and credential epoch. No body is read. Returns 201 `{id, payload, server, expires_in}`, where `expires_in` is 300; count down from receipt rather than comparing clocks. |
| `GET /istota/api/mobile/pairings/{id}` | Signed-in session | Returns `{status}` for one of the caller's own codes. |
| `DELETE /istota/api/mobile/pairings/{id}` | Signed-in session, origin-checked | Cancels a live, unspent code. 204 whether or not there was one to cancel. |
| `POST /istota/auth/mobile/pair` | Anonymous | JSON `{pairing, challenge, state}`, each 43 characters of canonical base64url. Returns 200 `{request_id, code, state}`, with `state` echoed. |

The pair route sits under `/istota/auth/mobile/` with the other anonymous handoff routes, because the API prefix refuses an anonymous request body before routing. It takes the handoff routes' body rules: at most 4 KiB, including a streamed body with no Content-Length; the content type must be `application/json`; any `Origin` must match the configured scheme, host and effective port; content type and Origin are checked before the body is read.

Every response from these routes carries `Cache-Control: no-store`. An anonymous `POST` or `DELETE` to the API routes is refused with 401 by the API body guard before the route runs.

### Status

| Status | Meaning |
| --- | --- |
| `pending` | Shown and not yet scanned. |
| `signing_in` | Spent by a phone, whose exchange has not happened yet and can still happen: the handoff code from the spend is under 60 seconds old. |
| `connected` | The phone's exchange consumed the handoff request: it holds a session. |
| `expired` | Not spent within five minutes, or spent and the handoff code then lapsed unused. |
| `cancelled` | Cancelled by the browser before it was spent. |

`expired` and `cancelled` are final. `connected` is final for a caller that stops reading at it, as the web dialog does: once the consumed handoff request is pruned, up to ten minutes after the spend, the same code reads `expired`.

### Errors

API routes answer `{"error": <name>}`:

| Status | `error` | When |
| --- | --- | --- |
| 401 | `unauthorized` | No live session, or the session's credential is no longer valid. |
| 403 | `forbidden` | The origin check failed. |
| 404 | `not_found` | The id is malformed, unknown, or another user's. |
| 429 | `too_many_codes` | The user already has three live codes. |
| 503 | `pairing_unavailable` | There is no `[site] public_hostname`, and `[site] hostname` is unset, local plaintext HTTP, not a bare host, an IPv6 literal, or an internationalized name whose IDNA 2003 form names a different domain than browsers resolve (`ß`, joiners, width variants), so there is no canonical `server`. Discovery returns 503 for the first two as well. |
| 503 | `unavailable` | The database could not be read or written. |

The pair route answers `{"error": "mobile_handoff_failed"}`, as the other handoff routes do, and never echoes what was sent:

| Status | When |
| --- | --- |
| 400 | Malformed body or proofs, an unknown code, or the minting credential is no longer valid (password changed, "Sign out everywhere", identity disabled or removed, the sign-in method turned off). |
| 403 | A cross-site `Origin`. |
| 409 | The code was already spent. |
| 410 | The code expired or was cancelled. |
| 413 | The body is over 4 KiB. |
| 415 | Wrong content type. |
| 429 | Too many attempts from this source. |
| 503 | The database could not be read or written. |

## Limits and lifetimes

| What | Value |
| --- | --- |
| Code lifetime | 300 seconds from minting (`PAIRING_TTL_SECONDS`). |
| Uses | One. A second spend is 409, including a retry after a lost response. |
| Live codes per user | 3 (`MAX_LIVE_PAIRINGS`). Cancelling one frees its slot. |
| Pair attempts per source | 10 per 10 minutes (`MAX_PAIR_ATTEMPTS`), counted in `web_auth_attempts` with kind `mobile_pair`. An attempt is counted before the code is looked up, so failed guesses spend the budget. The source is the forwarded client address when `web.trusted_proxy_hops` is set, and the connecting address otherwise, as for the other handoff routes. All of an IPv6 /64 network is one source. With it at 0 behind a reverse proxy, every phone shares the proxy's address and one client's attempts spend everyone's budget. |
| Handoff request created by a spend | Lives 600 seconds; its approval code lives 60 seconds, which the app spends at once on the exchange. |

The code stays valid if the browser that showed it signs out, because it carries the credential's epoch, not the browser's session. "Sign out everywhere" and a password change bump the epoch and kill it. The app's session keeps the time of the browser's sign-in, so its maximum age (`auth_session_max_days`) counts from there.

## What the app checks

- Discovery for a scanned code must refuse a redirect to another origin outright, with no prompt, since the code must never be sent elsewhere. A same-origin redirect is followed as usual.
- If the manifest does not list `1` in `auth.pairing.versions`, the app drops the code and falls back to browser sign-in with the address filled in.
- The pair POST uses an ephemeral session with no cookie storage, credential storage or cache, refuses every redirect, and sends at most 4 KiB.
- The pair response must be 200 `application/json`, at most 4 KiB, with exactly the keys `request_id`, `code` and `state`, each 43 characters of canonical base64url, and `state` equal to the value sent.
- The code is held in memory for one attempt only: never written to disk, preferences, the Keychain or a log, and dropped on cancel or failure.

## Logging

The server logs one line per mint (`mobile_pairing_created user=<id> id=<n>`), spend (`mobile_pairing_redeemed user=<id> id=<n>`) and refused spend (`mobile_pairing_refused reason=<invalid|expired|replay|throttled> source=<first 8 hex characters of the source digest>`). No line carries the code, the challenge, the state or the payload.
