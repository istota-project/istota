# Encryption

This page lists every place Istota encrypts, hashes or signs something: the primitive, what a quantum computer would change, and the decision taken for each. It is the standing checklist. A change that adds a use of cryptography, or changes one, updates its row here.

## Reading the quantum column

Two attacks matter, and they matter differently.

- Shor's algorithm breaks X25519, ECDSA, Ed25519 and RSA. For encryption this is a "record now, decrypt later" risk: anyone who keeps a copy of ciphertext made with a classical public key today can open it once such a machine exists. For signatures it is not retroactive. A verifier that has already checked a signature is not affected by a later forgery.
- Grover's algorithm halves the effective strength of a symmetric key. AES-128 drops to NIST's category 1, which is still the bar the post-quantum standards set for their smallest parameter sets, and Grover does not parallelise well. AES-256, SHA-256 and HMAC are not meaningfully affected.

So the places that matter are where Istota encrypts to a classical public key and the result can be copied by a third party.

## At rest

| What | Where | Primitive | Quantum exposure | Decision |
|---|---|---|---|---|
| The `secrets` table (connected-service credentials, mail account passwords, Garmin tokens, OCM secrets, ICS feed URLs, sealed config change requests) and the Google OAuth tokens in their own table | `credentials/store.py`, `db.upsert_google_token` | Fernet (AES-128-CBC with HMAC-SHA256). The key is scrypt of `ISTOTA_SECRET_KEY` under a fixed salt, N=2^14, r=8, p=1 | None from Shor; Grover leaves AES-128 at category 1 | Unchanged. Doctor's `security.secret_key` warns on a master key that is not the generated 64-hex form, and `security.google_oauth_sealed` counts OAuth rows still in plain text |
| Web OAuth tokens, only with `[web] token_storage = "encrypted"` | `webui/tokens.py` | Fernet under a second key, `ISTOTA_WEB_TOKEN_KEY`, with the same scrypt parameters | As above | Unchanged |
| Credential backup archive | `credentials/backup_export.py` | The KeePass file and its `PASSWORD.txt` in a tar, encrypted with age to an X25519 recipient (pyrage) | Yes. X25519 alone protects the archive, and the user keeps the file wherever they like | Deferred until pyrage can encrypt to age's hybrid `age1pq1…` recipients. Existing X25519 recipients keep working, since the user holds the private key |
| KeePass export and installation backup | `credentials/kdbx_export.py`, `config_editor/backup.py` | KDBX 4, AES-256, Argon2id (256 MiB and 8 iterations for an interactive export, 64 MiB and 2 for a backup) | None | Unchanged |
| Database snapshots | `maintenance/db_backup.py` | With a master key: gzip, then age's scrypt passphrase recipient (pyrage), uploaded as `<name>.db.gz.age`, mode 0600, to the workspace's `Backups/db/snapshots`. The passphrase is HKDF-SHA256 of the master key with no salt and `info` `istota-db-backup-v1`, 32 bytes as 64 hex characters. Without a master key: gzip only, `<name>.db.gz` | None with a key: symmetric throughout. Without one the snapshots are not encrypted, and every column but the Fernet-sealed ones is readable wherever the workspace is synced | Encrypted whenever a master key is set, with no switch. A key the store refuses, or a failed seal, fails that database's backup rather than uploading it unencrypted. Restore and the importers read all three forms (plain, `.gz`, `.gz.age`) and need the master key for the last. A snapshot sealed under an older key is skipped for the next older one, or refused with `--date`. Readable with the stock `age -d` and the derived passphrase ([Opening an encrypted backup by hand](../deployment/running-the-stack.md#opening-an-encrypted-backup-by-hand)) |
| Config copies | `maintenance/db_backup.copy_config_files` | With a master key: `config.toml.age` and `admins.age` in `Backups/config/<date>/`, mode 0600, sealed with the same passphrase as the snapshots. Without one: plain `config.toml` and `admins`. Either way a credential already moved to its secret file is removed before the copy is written, and from every earlier day's copy, a sealed one by opening and sealing it again | None with a key. Without one, a credential still inline in `config.toml` leaves the host readable | Encrypted whenever a master key is set, with no switch. A key the store refuses, or a failed seal, writes no copy that day rather than a plain one. `istota migrate restore-workspace` opens the sealed copies with the key it is given and refuses one it cannot open. Readable with the stock `age -d` and the derived passphrase ([Opening an encrypted backup by hand](../deployment/running-the-stack.md#opening-an-encrypted-backup-by-hand)). Doctor's `security.inline_credentials` names inline credentials |
| Plaintext key files: the master key (`/data/.secret_key`), the web token key, the stack's secret files, the push signing key, the APNs key, the broker CA key, relay capability files, the paired WhatsApp session | various | Plain files, protected by mode and location | Not a cryptography question | Doctor checks their modes: `security.key_file_modes`, `push.signing_key`, `push.credentials`, `push.relay`, `security.credential_broker.ca`, `whatsapp.baileys_session` |
| `rclone.conf` password | `lib/rclone_conf.py` | rclone's "obscure": AES-256-CTR under a key published in rclone's source | Reversible by anyone who can read the file | Unchanged. The file is 0600 on the VM host, outside every container, so doctor cannot see it |
| Tokens and links (location ingest, calendar feed, web sign-in, secret links, one-use links) | `lib/tokens.py`, `webui/auth.py` | `secrets.token_urlsafe(32)`, 256 bits, stored as SHA-256 | None | Unchanged |
| Web passwords | `webui/auth.py` | scrypt, N=32768, r=8, p=1, a 16-byte salt, 32-byte output | None | Unchanged |

## In transit

| Hop | Where | What it uses | Decision |
|---|---|---|---|
| Browser to nginx | `docker/nginx/tls.conf` | `ssl_ecdh_curve X25519MLKEM768:X25519:prime256v1:secp384r1`, so the hybrid ML-KEM group is offered first. The pinned nginx image is built with OpenSSL 3.5 | Pinned in config rather than left to the library default. The image tier asks the running nginx for `X25519MLKEM768` alone and requires it; its negative control (`scripts/test-image-negative-control.sh tls-groups`) is the same test against `X25519` only. No HSTS `includeSubDomains`, since an operator's other services may share the parent domain |
| Daemon outbound: mail, Nextcloud, model providers, APNs, the push relay | `mail/connect.py`, the httpx clients | Python 3.12's `ssl` with OpenSSL 3.5 in the image, whose default groups put `X25519MLKEM768` first. Certificate verification is on everywhere | Library default, because Python 3.12 has no way to set groups. The image tier asserts the `ssl` module is OpenSSL 3.5 or later, so a base image that drops it fails a test |
| rclone to Nextcloud | `host/provision.sh` | The pinned rclone release. Go's TLS has offered `X25519MLKEM768` by default since Go 1.24. Measured with rclone 1.76.0 (Go 1.27): it completed a handshake with a server accepting only the hybrid group, and failed with `GODEBUG=tlsmlkem=0`. The pinned 1.75.2 itself has not been measured | Library default |
| Baileys sidecar to WhatsApp | `docker/whatsapp-baileys` | Node 24 with OpenSSL 3.5, which offers the hybrid ML-KEM group. Node 20, which the sidecar ran until ISSUE-1217, had OpenSSL 3.0 and no ML-KEM. WhatsApp's own Noise protocol inside the connection is classical either way | Library default. Moved to Node 24 once Baileys 7 was pinned; the handshake from the sidecar itself has not been measured |
| Push notification content, through APNs or the relay to the device | `push/envelope.py` | Version 1: HPKE with DHKEM(X25519, HKDF-SHA256), HKDF-SHA256 and AES-128-GCM. Version 2: HPKE with the X-Wing hybrid KEM (ML-KEM-768 and X25519), HKDF-SHA256 and AES-256-GCM. Both carry an Ed25519 signature; the collapse id is HMAC-SHA256 | Hardened for devices that enroll for version 2, which direct and relay delivery both offer; every other device keeps version 1, whose ciphertext Apple and the relay can keep. A known-answer test holds version 2's suite to the HPKE working group's X-Wing vectors. The signature stays Ed25519. Wire format: [private push v1](private-push-v1.md), [private push v2](private-push-v2.md) |
| Credential broker interception | `credentials/broker/ca.py` | A P-256 CA valid ten years; P-256 leaves valid 24 hours by default; TLS 1.2 or later toward the task | Unchanged. It authenticates inside one host and protects nothing in transit beyond it |
| Browser console VNC | `docker/browser/entrypoint.sh`, `docker/browser/pool.py` | The loopback noVNC port's TLS: a self-signed P-256 certificate made at every container start and valid one year, its key in a 0700 directory on the container's `/dev/shm` tmpfs, never on the profile volume. Every install generates the VNC password (`secrets/istota_browser_vnc_password`, eight letters and digits; a `VNC_PASSWORD` in `.env` wins), which the entrypoint reads as root. x11vnc reads it from a 0600 file in the same directory, removed once x11vnc is listening, so the password is on no process's command line. VNC authentication is the RFB protocol's DES challenge, which reads only the password's first eight characters. The admin console's relay (`src/istota/webui/admin_browser_console.py`) answers that challenge itself from the web service's read-only copy of the secret file, and offers the page no authentication | Hardened: the key no longer outlives the container and the password is out of `ps`. Nothing pins or verifies the certificate: the admin console reaches x11vnc through a Unix socket with no TLS, and the loopback port is reached through an SSH tunnel past a browser warning. A password x11vnc's file format would read differently (a leading `#`, a line break, its `__SKIP__`-style markers) refuses the launch rather than starting x11vnc without one. The image tier holds the key type, the new key at each start, the argv and the authentication offered |
| nginx to web, daemon to the browser API | compose networks | Plain HTTP on internal networks on one host | Unchanged. Anyone who can read those can read the containers' memory |
| Public certificates | `host/istota-certbot`, `host/provision.sh` | Let's Encrypt through certbot, whose default key type is ECDSA P-256; the self-signed fallback is P-256 | Unchanged (see signatures below) |

## Authentication and signing

| What | Where | Primitive | Decision |
|---|---|---|---|
| APNs provider token | `push/apns.py` | ES256 JWT | Apple's requirement |
| Session cookie | Starlette's `SessionMiddleware` | itsdangerous `TimestampSigner`, HMAC-SHA1. Signed, not encrypted | Unchanged. HMAC-SHA1 is not broken, and changing it means replacing Starlette's middleware and signing every user out. Revisit if the middleware is replaced for another reason |
| Release tags and the image manifest | `host/istota-stack`, `scripts/sign-images-manifest.sh` | SSH signatures with RSA-4096 (`host/release-signing-key.pub`) since v0.56.0; v0.44.0 to v0.55.0 were signed with Ed25519, and rotation record 0001 in `host/release-keys/` moves an install from one key to the other. Git objects are SHA-1 | Unchanged until OpenSSH ships ML-DSA keys. Moving git to SHA-256 object names is a separate change with its own cost |
| Open Cloud Mesh requests | `sharing/ocm.py` | RSA PKCS#1 v1.5 HTTP signatures with SHA-256 or SHA-512, as the peer chooses | Set by the peer |
| Webhooks | the SMS and WhatsApp providers | Twilio HMAC-SHA1, Telnyx Ed25519, Meta HMAC-SHA256 | Set by each provider |
| TOTP | `lib/totp.py` | RFC 6238 HMAC with SHA-1, SHA-256 or SHA-512, as the entry says | Unchanged |

Randomness: every security value comes from `secrets` or `os.urandom`. Python's `random` is used only for retry and poll jitter, the order of briefing reminders and the wording of progress messages.

## Decisions

- **Fernet stays.** Migrating the sealed columns to AES-256-GCM was rejected. The gain against a quantum attacker is theoretical, and the migration touches every stored secret.
- **No post-quantum signatures yet.** RSA-4096 release signing, Ed25519 push signing, ECDSA certificates and the broker CA are authentication, and a later forgery does not reach a signature already checked. Revisit when OpenSSH ships ML-DSA keys and Let's Encrypt issues ML-DSA certificates.
- **Algorithms a third party sets are not changed here**: Twilio, Telnyx and Meta webhooks, OCM peers' RSA, APNs ES256, WhatsApp's Noise protocol.
- **No TLS between containers on one host.**
- **Backups use a key derived from the master key**, not a separate backup key. A separate key is one more secret that must survive a lost VM, and every restore path already needs the master key. Backup encryption has no off switch: it follows the master key.
- **age's passphrase recipient for backups**, not a custom AES-GCM chunk format. A hand-rolled streaming format is where encryption bugs live, and age has a command-line tool for recovery.
- **The credential backup's hybrid recipient waits for pyrage.** Shipping a pinned `age` binary in the image for one export, and building the hybrid layer on `cryptography`'s ML-KEM by hand, were both rejected.
- **Push version 2 sits beside version 1**, so devices on older app versions keep receiving.

## What doctor checks

`istota doctor --only security.` covers the parts an operator can fix:

- `security.secret_key`: the master key is present, past the length floor and in the generated form of 64 hex characters. A shorter passphrase passes the floor but carries far less than 256 bits behind a fixed salt. With no key and backups on, it says the snapshots and config copies leave the host unencrypted, since both are encrypted only under a master key.
- `security.google_oauth_sealed`: Google OAuth rows that are not sealed. They are sealed at start only when the master key is there.
- `security.inline_credentials`: credentials written inline in `config.toml`, which the config copies take off the host, encrypted under the master key when there is one.
- `security.key_file_modes`: the master key, the web token key, the stack's secret files and `istota.env` are not open to group or others.

The full list is in [doctor checks](doctor-checks.md).
