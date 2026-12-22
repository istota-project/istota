# Private push, version 2

This page is the wire format for version 2 of the private push envelope: how an Istota installation seals a notification for one iOS device that enrolled a hybrid post-quantum key, and how a receiver must verify and open it. It is normative. "Must" means a receiver that does otherwise is wrong; there are no optional behaviours.

Version 2 sits beside [version 1](private-push-v1.md); it does not replace it. A device gets the version it enrolled for, and a device enrolled for version 1 keeps getting version 1. Version 2 differs in the key exchange, the AEAD, the padding sizes and three strings. Everything this page does not change is exactly as in version 1, and this page says where that applies.

The reference implementation is `src/istota/push/envelope.py` (`seal(..., version=2)` and `open_for_tests(..., version=2)`). The test vectors in `tests/fixtures/private_push_v2/vectors.json` are the contract between this repository and the iOS app.

## Why a second version

Version 1 encrypts to an X25519 key alone. Apple and any relay can keep the ciphertext, and a future quantum computer that can solve the discrete logarithm on X25519 could open what they kept. Version 2 encrypts with a hybrid KEM that combines ML-KEM-768 with X25519, so a recorded message stays closed unless both are broken. The signature stays Ed25519: a forged signature in the future cannot change what a phone already accepted.

## What changes from version 1

| | Version 1 | Version 2 |
|---|---|---|
| KEM | DHKEM(X25519, HKDF-SHA256), HPKE KEM ID `0x0020` | MLKEM768-X25519 (X-Wing), HPKE KEM ID `0x647a` |
| KDF | HKDF-SHA256 | HKDF-SHA256 |
| AEAD | AES-128-GCM | AES-256-GCM |
| Device public key | 32 bytes (X25519) | 1216 bytes (X-Wing) |
| `enc` | 32 bytes | 1120 bytes |
| Padding buckets | 512, 1024, 1536, 2048 | 512, 1024 |
| Header and inner `v` | `1` | `2` |
| `info` prefix | `istota-private-push-v1` | `istota-private-push-v2` |
| Signature prefix | `istota-private-push-sign-v1` | `istota-private-push-sign-v2` |

The collapse ID derivation keeps its `istota-push-collapse-v1` label, so a device's collapse IDs are the same in both versions.

## Suite

Version 2 fixes one suite. A receiver must never choose an algorithm from a field in the message; it opens with the version it enrolled for.

- Encryption: RFC 9180 HPKE, base mode, KEM MLKEM768-X25519, KDF HKDF-SHA256, AEAD AES-256-GCM. MLKEM768-X25519 is the X-Wing KEM as the HPKE working group's draft-ietf-hpke-pq defines it, KEM ID `0x647a`.
- Signature: Ed25519 (RFC 8032), as in version 1.
- Every notification is its own single-shot HPKE context at sequence number zero, as in version 1.

The HPKE identifiers are KEM `0x647a`, KDF `0x0001` and AEAD `0x0002`. In Python this is `Suite(KEM.MLKEM768_X25519, KDF.HKDF_SHA256, AEAD.AES_256_GCM)` from `cryptography.hazmat.primitives.hpke` (cryptography 50 or later). On iOS (26 and later) it is meant to be CryptoKit's `HPKE.Ciphersuite.XWingMLKEM768X25519_SHA256_AES_GCM_256`, whose name gives the same KEM, KDF and AEAD.

### Known-answer test

The suite was checked against published vectors before anything else in version 2 was built, and it matches: `cryptography`'s `KEM.MLKEM768_X25519` is X-Wing.

- Source: the HPKE working group's draft-ietf-hpke-pq test vectors, `test-vectors.json` at commit `6433c8fce0b8b749dfc86c1095081a88698ccfab` of `github.com/hpkewg/hpke-pq` (2026-07-06, the day revision -05 was posted), SHA-256 `35c59f4a0132e5631e50ac039d8ca3a72e99f5e92dfd94d45338d6ae243f613c`. The two vectors used are copied into `tests/fixtures/private_push_v2/xwing_hpke_kat.json` with that provenance, unchanged apart from leaving out their `shared_secret` and every message after the first.
- X-Wing: the vector for KEM `0x647a`, HKDF-SHA256 and ChaCha20-Poly1305. Its 32-byte private seed expands (as under Device key, below) to the published 1216-byte public key, and its first message opens with `cryptography`'s KEM and KDF and decrypts to the published plaintext.
- AES-256-GCM: the working group publishes no X-Wing vector with AES-256-GCM, so the AEAD is held by the ML-KEM-1024, HKDF-SHA384, AES-256-GCM vector, which also opens.

`tests/test_push_envelope_v2.py` runs both on every test run, against the KEM, KDF and AEAD constants `envelope.py` seals with. No CryptoKit runs in this repository. Outside it, macOS 26 CryptoKit opened every positive vector in `vectors.json` with `HPKE.Ciphersuite.XWingMLKEM768X25519_SHA256_AES_GCM_256`, rebuilt each device public key from its 32-byte seed, and refused `decrypt_failure`. That is the framework iOS 26 ships, but it was not a device run, and it did not check signatures or the other negative vectors. The app's own test run on iOS is part of istota-mobile#3.

## Device key

The device generates an X-Wing key pair per enrollment. Only the public half leaves the device.

- The private key is a 32-byte seed. `SHAKE256(seed, 96 bytes)` expands it: bytes 0 to 63 are the ML-KEM-768 seed (`d || z`), bytes 64 to 95 the X25519 private key.
- The public key is 1216 bytes: the 1184-byte ML-KEM-768 encapsulation key, then the 32-byte X25519 public key.
- The key ID (`kid`) is base64url of SHA-256 over the 1216-byte public key: 43 characters, as in version 1.

Every other key and identifier (sender key, `sid`, `binding`, `generation`, `mid`, collapse IDs) is exactly as in version 1, and so are the encodings: strict unpadded base64url, strict UTF-8 JSON, the header and inner plaintext serialized compactly with sorted keys.

## Enrollment

The server offers version 2 in mobile discovery (`GET /istota/api/mobile/config`): `push.private.versions` is `[1, 2]` under both direct and relay delivery. A device advertises that it wants version 2 by registering with it. The registration is the same `POST /istota/api/push/devices` as version 1, with these differences inside the `private` object:

- `version` is the integer `2`.
- `encryption_public_key` is the raw 1216-byte X-Wing public key, encoded as unpadded base64url (1622 characters).
- `encryption_key_id` is that key's key ID.

`content`, `sender_key_id`, `generation` and the fields outside `private` are as in version 1. The web page sends the registration for the app (`web/src/lib/platform/pushEnrollment.ts`). It passes discovery's `private.versions` to the app's prepare as `versions` and registers the version the app returns as `version`, reading an absent one as 1 (an app before 0.17.0). It refuses, before posting, a version discovery did not offer and a generic enrollment for version 2. The whole body is still bounded at 4096 bytes; the largest valid version 2 registration (a 200-character token and a 100-character app version) fits, and a test holds that.

A registration names one key and one version. Version 1 and version 2 keys are not enrolled together: a version 2 registration replaces whatever the same token had before, and the latest registration for a token wins, so an app that re-enrolls for version 1 gets version 1 from then on. A device that has never re-enrolled stays on version 1. The sender key endpoint (`GET /istota/api/push/sender-key`) is unchanged; its `version: 1` is the version of that response, not of the envelope.

The server stores the version with the device and refuses, with 400 `invalid private enrollment`, a key whose length does not match the version, an X25519 half that is a low-order point, an ML-KEM half that cannot be encapsulated to, a key ID that does not match, and any version other than 1 or 2.

There is no fallback. A device enrolled for version 2 is only ever sent version 2; if its envelope cannot be built, that delivery fails and the device records `private_payload`, as in version 1.

### Relay delivery

Relay delivery offers version 2 as well. istota-relay (from commit `2392343`, istota-relay#2) enrolls each route for one envelope version and verifies every send on it with that version's checks only:

- The app enrolls with the relay directly. The enrollment body's `version` stays the relay API version, 1; the envelope version is the optional `envelope_version`, 1 or 2, and 1 when absent. A version 2 enrollment adds `"envelope_version": 2` to the canonical tuple the relay's challenge hashes, so the device's check covers the version it asked for; a version 1 tuple leaves the field out.
- Before forwarding, the relay's `envelope.verify` checks the header `v`, the `sealed` length and the signature prefix against the route's version. The two versions' sealed lengths do not overlap, so a route refuses the other version's envelope at the first check.
- The relay takes the device key's key ID, never the key, and builds the APNs body itself under Apple's 4096-byte cap with the fixed outer title `Istota`.

The registration's `relay` object may carry `envelope_version`, the version the app enrolled the route for. The server refuses, with 400 `invalid private enrollment`, a value that is not 1 or 2 and one that differs from `private.version`, since that route would refuse every envelope sealed for the device's key. An absent `envelope_version` claims nothing. The web page forwards the field when the app reports it and refuses the same mismatch before posting.

If the relay refuses an alert anyway with 400 `invalid_payload` and no `apns_status`, the server records `relay_envelope_refused` on the device. The relay gives that answer for any envelope check it fails, including an envelope past its `exp` or a clock more than 60 seconds behind its `iat`, so the device stays active and the next alert is still sent: holding it would make a passing cause permanent. An alert whose `exp` has already passed when the server comes to send it is recorded as `relay_envelope_expired` and not sent. Either error shows as a warning on the device card and in `istota doctor` (`push.delivery`) until an alert to that device is delivered. A 400 carrying `apns_status`, and a 409 or 413, concern one send and are recorded as `invalid_payload`.

The server sends a version 2 device's envelope through its route unchanged; nothing on this side depends on the transport. A device enrolled for version 2 under direct delivery has no relay route, so after a switch to relay delivery it is marked for repair and gets nothing until it enrolls again, as a version 1 device does.

## The APNs payload

As in version 1: exactly `aps` and `istota_private`, the fixed outer alert, `mutable-content: 1`, `sound: default`, `aps.badge` only when the header's `badge` is not null, and `istota_private` with exactly `h`, `c` and `s`. The serialized body is at most 4096 bytes.

## Header

As in version 1, with `v` the integer `2` and `kid` the key ID of the device's X-Wing public key. The decoded header is at most 1024 bytes.

## Inner plaintext

As in version 1, with `v` the integer `2`.

## Padding

The padded plaintext is `uint32_be(len(json)) || json || random bytes`, padded to the smallest of 512 and 1024 bytes that holds it. The JSON is therefore at most 1020 bytes.

The 1120-byte `enc` leaves no room for larger buckets: with 1024 the largest APNs body is 3875 bytes, measured on the `multibyte_at_caps` vector, which has four-byte characters at every text cap, the largest badge and an 80-character outer title. `tests/test_push_envelope_v2.py` requires the worst case to stay at least 128 bytes under 4096. Text that does not fit is cut as in version 1.

A receiver must refuse a padded plaintext whose length is not one of the two buckets, whose length prefix exceeds the padded length minus 4, or which would fit the smaller bucket.

## Encryption and signature

```
info      = "istota-private-push-v2" || 0x00 || header_bytes
sealed    = HPKE.SealBase(device_public_key, info, aad = "", padded)   -- enc (1120 bytes) || ciphertext
signed    = "istota-private-push-sign-v2" || 0x00 || uint32_be(len(header_bytes)) || header_bytes || sealed
signature = Ed25519.Sign(sender_private_key, signed)                   -- 64 bytes
```

The `info` prefix is the 22 ASCII bytes `istota-private-push-v2` followed by one zero byte, and the signature prefix is the 27 ASCII bytes `istota-private-push-sign-v2` followed by one zero byte. The AAD is empty. `sealed` is the 1120-byte encapsulated key, then the padded plaintext plus a 16-byte AES-GCM tag, so its length is 1648 or 2160 bytes. A receiver opens it with the first 1120 bytes as the encapsulated key, the rest as the ciphertext and empty AAD.

## Sealing

As in version 1, with 1020 bytes as the limit in step 2: cut the body, then the title, and if it still does not fit, replace the target with `{"kind": "inbox"}` and cut again from the original text. Over 4096 bytes, the build fails and nothing is sent.

## Opening

A receiver enrolled for version 2 performs version 1's checks in the same order and with the same reasons, with these values:

- Step 1: `sealed` is 1648 or 2160 bytes (`malformed`). A version 1 envelope, whose `sealed` is 560 to 2096 bytes, fails here.
- Step 2: the header's `v` is the integer 2 (`version`).
- Step 4: `kid` is the key ID of the receiver's 1216-byte public key (`device_key`).
- Step 5: the signature verifies over `signed` with the version 2 prefix (`signature`).
- Step 9: HPKE opens `sealed` with the version 2 suite, the device's X-Wing private key and `info` with the version 2 prefix (`decrypt`).
- Step 10: the padding is as described above (`padding`).

Steps 3, 6, 7, 8 and 11 are unchanged. A receiver that refuses a message shows the fixed outer alert and attaches no target.

## Other payloads

The generic alert and the badge-only update are unchanged, and carry no version.

## Test vectors

`tests/fixtures/private_push_v2/vectors.json` has the same layout as version 1's file:

- `keys`: the test keys, each `SHA-256(label)` of a public label. A device key (`type: "xwing"`) carries its private key as the 32-byte X-Wing seed in `private_raw`, never the expanded form, and the 1216-byte public key it derives in `public_raw`, both unpadded base64url, with its key ID.
- `positive`: six messages that must open, covering both padding buckets, four-byte text at the caps (the largest APNs body), the inbox fallback, a null collapse and a null badge. `enc_b64` is the first 1120 bytes of `enc_ciphertext_b64`.
- `negative`: fourteen messages that must be refused at the check their `expected_error` names: altered header, ciphertext or signature, the wrong device or sender key, expiry, a lifetime over 300 seconds, a version 2 message whose header says `v: 1`, a valid version 1 envelope, a duplicated header key, an inconsistent length prefix, a padding bucket larger than needed, an inner field that disagrees with the header, and a message signed for the device but encrypted to another key.

`tests/fixtures/private_push_v2/README.md` says how the file is generated. `tests/test_push_envelope_v2.py` opens every vector, so a regenerated file that no longer opens fails there.
