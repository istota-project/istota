# Private push v2 test vectors

`vectors.json` is the shared contract for the private push envelope described in `docs/reference/protocols/private-push-v2.md`. This repository and the iOS app test against it.

Every key in it is a test key. Each one is `SHA-256(label)` of the public label stored beside it (for example `istota private push v2 test device key`), so anyone can rederive it, and none is used by any installation or device. For an `xwing` key that 32-byte value is the X-Wing seed, and `public_raw` is the 1216-byte public key it expands to. The binding, generation, room token and names in the messages are made up.

`xwing_hpke_kat.json` is not ours: it holds two vectors from the HPKE working group's draft-ietf-hpke-pq test vectors, unchanged apart from leaving out their shared secrets and every message after the first, with the URL, commit and SHA-256 of the file they came from. `tests/test_push_envelope_v2.py` runs the suite version 2 seals with against them, so a `cryptography` release whose `MLKEM768_X25519` is not X-Wing fails there.

## Regenerating

```
uv run python tests/fixtures/private_push_v2/generate.py
uv run pytest tests/test_push_envelope_v2.py -q --no-header
```

`generate.py` seals the positive vectors with `istota.push.envelope.seal(..., version=2)` and builds each negative vector from correctly signed and encrypted parts, so it fails at the check its `expected_error` names and not earlier. HPKE and the padding are randomized: a run keeps the keys, headers and plaintexts and changes `enc`, the ciphertexts and the signatures. The iOS app copies the file, so regenerate only when the protocol changes, and update its copy in the same change.

`tests/test_push_envelope_v2.py` opens every positive vector and requires every negative vector to fail with its stated reason. It also checks that the keys match their labels, that the file covers both padding buckets, multibyte text, the inbox fallback, a null collapse and a null badge, and that the largest APNs body in it is at least 128 bytes under 4096.
