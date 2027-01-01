# Encryption

This page lists every place Istota encrypts, hashes or signs something, with the primitive and what a quantum computer would change. [Choices about encryption](../explanation/security.md#choices-about-encryption) has the reasons.

## Reading the quantum column

Two attacks matter, and they matter differently.

- Shor's algorithm breaks X25519, ECDSA, Ed25519 and RSA. For encryption this is a "record now, decrypt later" risk: anyone who keeps a copy of ciphertext made with a classical public key today can open it once such a machine exists. For signatures it is not retroactive. A verifier that has already checked a signature is not affected by a later forgery.
- Grover's algorithm halves the effective strength of a symmetric key. AES-128 drops to NIST's category 1, which is still the bar the post-quantum standards set for their smallest parameter sets, and Grover does not parallelise well. AES-256, SHA-256 and HMAC are not meaningfully affected.

So what matters most is where Istota encrypts to a classical public key and someone else can copy the result.

## At rest

| What | Primitive | Quantum exposure |
|---|---|---|
| Stored credentials: connected services, Git accounts, mail account passwords, Garmin tokens, Open Cloud Mesh secrets, calendar feed addresses, the public links of relics, config changes waiting to be applied, and the Google OAuth tokens in their own table | Fernet (AES-128-CBC with HMAC-SHA256). The key is scrypt of `ISTOTA_SECRET_KEY` under a fixed salt, N=2^14, r=8, p=1 | None from Shor. Grover leaves AES-128 at category 1 |
| Web OAuth tokens, only with `[web] token_storage = "encrypted"` | Fernet under a second key, `ISTOTA_WEB_TOKEN_KEY`, with the same scrypt parameters | As above |
| Credential backup archive | The KeePass file and its `PASSWORD.txt` in a tar, encrypted with age to an X25519 recipient | Yes. X25519 alone protects the archive, and the user keeps the file wherever they like |
| KeePass export and installation backup | KDBX 4, ChaCha20 with a 256-bit key, Argon2id: 256 MiB and 8 iterations for an interactive export, 64 MiB and 2 for a backup | None |
| Database snapshots, with a master key | gzip, then age with a passphrase, mode 0600. The passphrase is HKDF-SHA256 of the master key with no salt and the info string `istota-db-backup-v1`, 32 bytes as 64 hex characters | None |
| Database snapshots, without a master key | gzip only. Every column but the Fernet-sealed ones is readable wherever the workspace is synced | Not encrypted |
| Config copies, with a master key | age with the same passphrase, mode 0600 | None |
| Config copies, without a master key | None. A credential still written in `config.toml` leaves the machine readable | Not encrypted |
| Key files: the master key, the web token key, the stack's secret files, the push signing key, the APNs key, the credential broker's CA key, relay capability files, the paired WhatsApp session | Plain files, protected by mode and location | Does not apply |
| The password in `rclone.conf` | rclone's "obscure": AES-256-CTR under a key published in rclone's source, so anyone who can read the file can reverse it. The file is 0600 on the machine, outside every container, where doctor cannot see it | Does not apply |
| Tokens and links: location ingest, calendar feed, web sign-in, secret links, one-use links, devices that open a relic, public links of relics | 256 random bits, stored as SHA-256 | None |
| Two addresses of a relic: the one its icon on a home screen opens, and the one the page inside a public link is loaded from | HMAC-SHA256 of the device's or link's token, stored as SHA-256 | None |
| Web passwords | scrypt, N=32768, r=8, p=1, a 16-byte salt, 32-byte output | None |

Snapshots and config copies are encrypted whenever a master key is set, and there is no switch. When the key is refused or a file cannot be encrypted, that copy is not made, and no plain one is written in its place. A snapshot made under an older master key is skipped for the next older one, or refused when a restore names its `--date`. [Backups](backups.md#encryption) shows how to open one by hand.

## In transit

| Hop | What it uses |
|---|---|
| Browser to nginx | `ssl_ecdh_curve X25519MLKEM768:X25519:prime256v1:secp384r1`, so the hybrid ML-KEM group is offered first. No HSTS `includeSubDomains`, since your other services may share the parent domain |
| The daemon to mail servers, Nextcloud, model providers, APNs and the push relay | Python's `ssl` with OpenSSL 3.5, whose default groups put `X25519MLKEM768` first. Certificates are verified everywhere |
| rclone to Nextcloud | Go's TLS defaults, which have offered `X25519MLKEM768` since Go 1.24 |
| The Baileys sidecar to WhatsApp | Node 24 with OpenSSL 3.5, which offers the hybrid ML-KEM group. WhatsApp's own Noise protocol inside the connection is classical |
| Push notification content, to the device | Version 1: HPKE with DHKEM(X25519, HKDF-SHA256), HKDF-SHA256 and AES-128-GCM. Version 2: HPKE with the X-Wing hybrid KEM (ML-KEM-768 and X25519), HKDF-SHA256 and AES-256-GCM. Both carry an Ed25519 signature, and the collapse id is HMAC-SHA256. A device that enrolls for version 2 gets it, directly or through the relay. Apple and the relay can keep version 1's ciphertext. Wire format: [version 1](protocols/private-push-v1.md), [version 2](protocols/private-push-v2.md) |
| A task to a host the credential broker intercepts | A P-256 CA valid ten years, and P-256 certificates valid 24 hours by default. TLS 1.2 or later toward the task. It protects nothing beyond the machine |
| The browser console's port | A self-signed P-256 certificate, new at every container start and valid one year. Its key is in memory-backed storage, never on the profile volume. Nothing verifies the certificate, so a browser shows a warning. VNC authentication is a DES challenge that reads only the first eight characters of the password. The password is on no process's command line |
| The console in the web UI, to the browser | A Unix socket with no TLS. The web service answers the VNC challenge itself |
| nginx to the web service, and the daemon to the browser's API | Plain HTTP on internal networks on one machine |
| Public certificates | Let's Encrypt through certbot, whose default key type is ECDSA P-256. The self-signed fallback is P-256 |

## Authentication and signing

| What | Primitive | Set by |
|---|---|---|
| APNs provider token | ES256 JWT | Apple |
| Session cookie | HMAC-SHA1, signed and not encrypted | Istota |
| Release tags and the image manifest | SSH signatures with RSA-4096 since v0.56.0. v0.44.0 to v0.55.0 were signed with Ed25519, and [rotation record](release-signing.md#rotation-records) 0001 moves an install from one key to the other. Git objects are SHA-1 | Istota |
| Open Cloud Mesh requests | RSA PKCS#1 v1.5 HTTP signatures with SHA-256 or SHA-512 | The peer |
| Webhooks | Twilio HMAC-SHA1, Telnyx Ed25519, Meta HMAC-SHA256 | Each provider |
| TOTP | RFC 6238 HMAC with SHA-1, SHA-256 or SHA-512 | The entry |

Every random value that security depends on comes from the operating system's generator.

## What doctor checks

`istota doctor --only security.` covers the parts an operator can fix:

- `security.secret_key`: the master key is present, past the length floor and in the generated form of 64 hex characters. A shorter passphrase passes the floor but carries far less than 256 bits behind a fixed salt. With no key and backups on, it says the snapshots and config copies leave the host unencrypted, since both are encrypted only under a master key.
- `security.google_oauth_sealed`: Google OAuth rows that are not sealed. They are sealed at start only when the master key is there.
- `security.inline_credentials`: credentials written inline in `config.toml`, which the config copies take off the host, encrypted under the master key when there is one.
- `security.key_file_modes`: the master key, the web token key, the stack's secret files and `istota.env` are not open to group or others.

The modes of the other key files are checked by `push.signing_key`, `push.credentials`, `push.relay`, `security.credential_broker.ca` and `whatsapp.baileys_session`. The full list is in [doctor checks](doctor-checks.md).

## Used by

- [How to back up the stack](../how-to/operate/back-up-the-stack.md)
- [How to recover a lost installation](../how-to/operate/recover-a-lost-installation.md)
