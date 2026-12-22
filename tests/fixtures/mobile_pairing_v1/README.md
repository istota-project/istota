# Mobile pairing v1 test vectors

`valid.json` and `invalid.json` are the shared contract for the QR sign-in payload described in `docs/reference/protocols/mobile-pairing-v1.md`. This repository encodes the payload and the iOS app reads it; both test against these files, and the app keeps a copy with a header naming the commit it came from.

Every code is `base64url(SHA-256(label))` of a public label (`istota mobile pairing v1 test code 1` and so on), so none is a code any installation issued. The host names are `example.com`, `example.org` and `.example` names.

- `valid` holds what the server emits: `hostname` is `[site] hostname`, `server` the canonical base built from it, and `payload` the exact QR string for that server and `code`.
- `accepted` holds payloads the server never emits that a reader must still accept, with the server and code it should read.
- `invalid` holds strings a reader must not sign in with. `not_pairing` means the string is not a pairing payload at all and goes on to the reader's other scanners (a plain address, a location code); every other reason is a pairing payload the reader refuses.

## Regenerating

```
uv run python tests/fixtures/mobile_pairing_v1/generate.py
uv run pytest tests/test_mobile_pairing_vectors.py -q --no-header
```

`generate.py` writes the payload strings out by hand rather than calling the encoder, so the files stay an independent statement of the format. `tests/test_mobile_pairing_vectors.py` requires the server to reproduce every valid vector byte for byte, and checks the invalid ones against a small reference reader so each fails for the reason it states. The app copies these files, so regenerate only when the format changes, and update its copy in the same change.
