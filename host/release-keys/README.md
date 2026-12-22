# Release key rotations

Each `NNNN.rotation` here is four lines naming the outgoing release key's fingerprint and the incoming key, signed by both keys in the `istota-key-rotation` namespace (`NNNN.rotation.from.sig`, `NNNN.rotation.to.sig`), and `istota-stack update` follows these records from the key an install trusts before it verifies a release tag. `scripts/rotate-release-key.sh` writes the next one; the format, the rules an install applies and the history it keeps are in `docs/reference/release-signing.md`.
