#!/bin/sh
# Nextcloud post-installation provisioning for Istota.
# Mounted into /docker-entrypoint-hooks.d/post-installation/ in the NC container.
# Runs as www-data after first install (NC entrypoint drops privileges).
#
# This script handles occ commands only. API-based provisioning (Talk rooms,
# app passwords) runs from the istota container after NC is fully up.

set -eu

PROVISION_FLAG="/mnt/shared/.istota-provisioned"

if [ -f "$PROVISION_FLAG" ]; then
    echo "[istota-provision] Already provisioned, skipping."
    exit 0
fi

echo "[istota-provision] Starting Nextcloud provisioning..."

OCC="php /var/www/html/occ"

# --- Users ---

echo "[istota-provision] Creating bot user: ${BOT_USER}"
OC_PASS="$BOT_PASSWORD" $OCC user:add "${BOT_USER}" --password-from-env --display-name "${ISTOTA_BOT_NAME:-Istota}" || true

echo "[istota-provision] Creating human user: ${USER_NAME}"
DISPLAY_NAME="${USER_DISPLAY_NAME:-$USER_NAME}"
OC_PASS="$USER_PASSWORD" $OCC user:add "${USER_NAME}" --password-from-env --display-name "${DISPLAY_NAME}" || true

# --- Apps ---

echo "[istota-provision] Enabling required apps..."
$OCC app:enable spreed || true
$OCC app:enable calendar || true
$OCC app:enable files_external || true

# --- Talk signaling server (the high-performance backend) ---
#
# Registering one puts Talk in `external` signaling mode, which is what makes
# `helloAuthParams` available to a client and therefore what istota's inbound
# event stream depends on. Skipped entirely when either value is empty, which
# is the default and the shape of every deployment that does not run the
# `signaling` compose profile.
#
# The secret is Talk's own credential for the server and must match the
# server's `[backend] secret`; compose hands both ends the same value. It is
# not istota's — the daemon authenticates to the signaling server as its own
# Nextcloud user and holds no shared secret.
#
# Baked in here, at first install, like the OAuth2 client below: this hook runs
# only when the image performs the install. Changing the server later means
# `occ talk:signaling:add` by hand.
#
# `|| true` like every other occ call in this script, and the consequence is
# worth naming: a failure here leaves Talk in `internal` mode, which the daemon
# reports through `doctor`'s `talk.signaling_auth` check and refuses to start
# on when `[talk.signaling] enabled` is true. It does not fail quietly.
if [ -n "${ISTOTA_TALK_SIGNALING_SERVER:-}" ] && [ -n "${ISTOTA_TALK_SIGNALING_SECRET:-}" ]; then
    echo "[istota-provision] Registering Talk signaling server: ${ISTOTA_TALK_SIGNALING_SERVER}"
    $OCC talk:signaling:add --verify -- "${ISTOTA_TALK_SIGNALING_SERVER}" "${ISTOTA_TALK_SIGNALING_SECRET}" || true
else
    echo "[istota-provision] No Talk signaling server configured; Talk stays in internal signaling mode."
fi

# --- External storage ---

echo "[istota-provision] Configuring external storage..."

SHARED="/mnt/shared"
USER_BASE="${SHARED}/Users/${USER_NAME}"
# Bot workspace dir name. Must match Config.bot_dir_name (lowercase, spaces→_,
# disallowed chars stripped) so the human user's mount below targets the very
# same folder the istota container seeds via ensure_user_directories_v2() — no
# rename-stray. Derived with tr/sed since this hook runs in the PHP container.
BOT_DIR=$(printf '%s' "${ISTOTA_BOT_NAME:-Istota}" \
    | tr '[:upper:]' '[:lower:]' \
    | sed -E 's/^[[:space:]]+//; s/[[:space:]]+$//; s/[[:space:]]+/_/g; s/[^a-z0-9_-]//g')
[ -n "$BOT_DIR" ] || BOT_DIR=istota

# Bot user: the full shared volume. The bot owns everything under it —
# inbox/, memories/, shared/ (its holding space for Nextcloud shares users send
# it), the bot dir, and Channels — all bot-internal.
#
# The mount point is also the prefix the daemon puts in front of every logical
# path before it becomes a DAV or OCS one: `/Users/alice` on the volume is
# `/${SHARED_MOUNT_NAME}/Users/alice` in the bot's Nextcloud tree. compose owns
# the value and passes it here and to the istota container as
# ISTOTA_NEXTCLOUD_DAV_PREFIX, so the two cannot drift; the fallback keeps this
# script provisioning if it is ever run outside compose.
SHARED_MOUNT_NAME="${ISTOTA_NC_SHARED_MOUNT_NAME:-Shared Files}"
MOUNT_ID=$($OCC files_external:create "${SHARED_MOUNT_NAME}" local null::null \
    -c datadir=/mnt/shared 2>&1 | grep -o '[0-9]*$') || true

if [ -n "$MOUNT_ID" ] && [ "$MOUNT_ID" -gt 0 ] 2>/dev/null; then
    $OCC files_external:applicable --add-user "${BOT_USER}" "${MOUNT_ID}"
    # files_external mounts default to enable_sharing=false, which refuses every
    # share of everything under /mnt/shared — the bot's whole workspace. Without
    # this the bot cannot share a file it produced with anyone and the nextcloud
    # skill's `share link` verb is dead on this deployment.
    $OCC files_external:option "${MOUNT_ID}" enable_sharing true \
        || echo "[istota-provision] Warning: could not enable sharing on mount ${MOUNT_ID}; the bot will not be able to share its own files."
    # A mount made through occ is never checked for changes on disk, so a folder
    # Nextcloud has scanned once would not show what the daemon writes later.
    $OCC files_external:option "${MOUNT_ID}" filesystem_check_changes 1 \
        || echo "[istota-provision] Warning: could not turn on change checks for mount ${MOUNT_ID}; files the bot writes may not appear."
    echo "[istota-provision] External storage mount ${MOUNT_ID} created for ${BOT_USER}"
else
    echo "[istota-provision] Warning: could not create external storage mount for bot."
fi

# Human user: ONLY the bot workspace dir — never the user base. The base holds
# bot-internal folders (inbox/, memories/, shared/) that must stay invisible to
# the user, and mounting the base would also nest any future bot→user share
# inside the user's own tree. Pre-create the dir so the mount resolves; the
# istota container reuses the same derived name. Mirrors the bare-metal deploy,
# where the bot shares just the bot dir over Nextcloud.
mkdir -p "${USER_BASE}/${BOT_DIR}"
USER_MOUNT_ID=$($OCC files_external:create "${ISTOTA_BOT_NAME:-Istota}" local null::null \
    -c "datadir=${USER_BASE}/${BOT_DIR}" 2>&1 | grep -o '[0-9]*$') || true

if [ -n "$USER_MOUNT_ID" ] && [ "$USER_MOUNT_ID" -gt 0 ] 2>/dev/null; then
    $OCC files_external:applicable --add-user "${USER_NAME}" "${USER_MOUNT_ID}"
    # Same default, same reason, other direction: without it the user cannot
    # share anything out of their own view of the bot workspace.
    $OCC files_external:option "${USER_MOUNT_ID}" enable_sharing true \
        || echo "[istota-provision] Warning: could not enable sharing on mount ${USER_MOUNT_ID}; ${USER_NAME} will not be able to share out of the workspace."
    $OCC files_external:option "${USER_MOUNT_ID}" filesystem_check_changes 1 \
        || echo "[istota-provision] Warning: could not turn on change checks for mount ${USER_MOUNT_ID}; files the bot writes may not appear."
    echo "[istota-provision] External storage mount ${USER_MOUNT_ID} created for ${USER_NAME}"
fi

# --- Directory structure on shared volume ---

echo "[istota-provision] Creating directory structure..."

# inbox/, memories/, shared/ and the bot dir's contents are created (and
# migrated) by the istota container's ensure_user_directories_v2() — don't seed
# them here. An empty base scripts/ in particular would dodge that migration's
# non-empty check and linger as a stray next to the real <bot_dir>/scripts. The
# bot dir itself was pre-created above only so the user mount resolves; Channels
# holds group-room workspaces.
mkdir -p "${SHARED}/Channels"

# --- OAuth2 client for the web UI ---
# Stock NC's oauth2 app exposes only `ImportLegacyOcClient` via occ — there is
# no `oauth2:add-client` / `:list-clients` / `:remove-client`. Admin UI is the
# only documented path (Settings → Security → OAuth 2.0 clients).
#
# For unattended provisioning we replicate what SettingsController::addClient()
# does: generate plaintext client_id and secret via NC's SecureRandom, hash the
# secret with NC's ICrypto::calculateHMAC(), and INSERT into oauth2_clients via
# the QueryBuilder. Using NC's own crypto API means the resulting row is
# byte-identical to one created from the admin UI — no schema/encryption drift
# across NC versions.

OAUTH_CLIENT_NAME="istota-web"
OAUTH_REDIRECT_URI="${ISTOTA_WEB_CALLBACK_URL:-http://localhost:8766/istota/callback}"
OAUTH_CLIENT_ID=""
OAUTH_CLIENT_SECRET=""

echo "[istota-provision] Registering OAuth2 client '${OAUTH_CLIENT_NAME}' -> ${OAUTH_REDIRECT_URI}"

# A pair handed in is registered as given, so the operator (or the testbed) can
# give the same pair to `istota setup`: istota's config is an input, and
# nothing copies a minted client into it any more. With neither set, one is
# minted and recorded in the flag below, as before.
OAUTH_OUT=$(OAUTH_NAME="$OAUTH_CLIENT_NAME" OAUTH_REDIRECT="$OAUTH_REDIRECT_URI" \
    OAUTH_GIVEN_ID="${ISTOTA_WEB_OAUTH2_CLIENT_ID:-}" \
    OAUTH_GIVEN_SECRET="${ISTOTA_WEB_OAUTH2_CLIENT_SECRET:-}" \
    php <<'PHP' 2>&1 || true
<?php
$name = getenv('OAUTH_NAME');
$redirect = getenv('OAUTH_REDIRECT');
$_SERVER['HTTP_HOST'] = 'localhost';
require '/var/www/html/lib/base.php';
\OC_App::loadApp('oauth2');
$crypto = \OC::$server->get(\OCP\Security\ICrypto::class);
$random = \OC::$server->get(\OCP\Security\ISecureRandom::class);
$db = \OC::$server->get(\OCP\IDBConnection::class);

// Idempotency: any existing row with the same name is replaced. NC stores the
// secret hashed, so we cannot recover the plaintext for an existing row —
// delete and recreate. Reached only when /mnt/shared/.istota-provisioned is
// missing, so this is not per-boot churn.
$qb = $db->getQueryBuilder();
$rows = $qb->select('id')->from('oauth2_clients')
    ->where($qb->expr()->eq('name', $qb->createNamedParameter($name)))
    ->executeQuery()->fetchAll();
foreach ($rows as $row) {
    $qb2 = $db->getQueryBuilder();
    $qb2->delete('oauth2_clients')
        ->where($qb2->expr()->eq('id', $qb2->createNamedParameter((int)$row['id'])))
        ->executeStatement();
    fwrite(STDERR, "[oauth2] Deleted stale client id=" . $row['id'] . "\n");
}

// Match SettingsController::addClient() exactly: 64 chars from the same alphabet,
// HMAC-hashed secret stored hex-encoded.
$validChars = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789';
$plain = getenv('OAUTH_GIVEN_SECRET') ?: '';
$cid = getenv('OAUTH_GIVEN_ID') ?: '';
if ($plain === '' || $cid === '') {
    $plain = $random->generate(64, $validChars);
    $cid = $random->generate(64, $validChars);
}
$hash = bin2hex($crypto->calculateHMAC($plain));

$qb = $db->getQueryBuilder();
$qb->insert('oauth2_clients')->values([
    'name' => $qb->createNamedParameter($name),
    'redirect_uri' => $qb->createNamedParameter($redirect),
    'client_identifier' => $qb->createNamedParameter($cid),
    'secret' => $qb->createNamedParameter($hash),
])->executeStatement();

echo "OAUTH_CLIENT_ID=" . $cid . "\n";
echo "OAUTH_CLIENT_SECRET=" . $plain . "\n";
PHP
)

OAUTH_CLIENT_ID=$(printf '%s\n' "$OAUTH_OUT" | sed -n 's/^OAUTH_CLIENT_ID=\(.*\)$/\1/p' | head -1)
OAUTH_CLIENT_SECRET=$(printf '%s\n' "$OAUTH_OUT" | sed -n 's/^OAUTH_CLIENT_SECRET=\(.*\)$/\1/p' | head -1)

if [ -n "$OAUTH_CLIENT_ID" ] && [ -n "$OAUTH_CLIENT_SECRET" ]; then
    echo "[istota-provision] OAuth2 client created (id=${OAUTH_CLIENT_ID})."
else
    echo "[istota-provision] Warning: OAuth2 client registration failed. Web UI auth will be unavailable."
    echo "[istota-provision] PHP output was:"
    printf '%s\n' "$OAUTH_OUT" | sed 's/^/[istota-provision]   /'
    OAUTH_CLIENT_ID=""
    OAUTH_CLIENT_SECRET=""
fi

# --- Write provisioning flag ---
# API-based provisioning (Talk room, app password) happens in the istota container.

cat > "$PROVISION_FLAG" <<ENDOFFILE
# Istota provisioning results
USER_NAME=${USER_NAME}
BOT_USER=${BOT_USER}
OAUTH_CLIENT_ID=${OAUTH_CLIENT_ID}
OAUTH_CLIENT_SECRET=${OAUTH_CLIENT_SECRET}
OAUTH_REDIRECT_URI=${OAUTH_REDIRECT_URI}
ENDOFFILE

chmod 644 "$PROVISION_FLAG"

echo "[istota-provision] Nextcloud provisioning complete."
