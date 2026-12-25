/*
 * The WhatsApp sidecar: Baileys on one side, istota's line protocol on the
 * other.
 *
 * The daemon listens and this dials, which is what lets the socket's mode be
 * the daemon's to set (0600, owned by it, no network peer) — the whole trust
 * story for a link that carries no HMAC. `ISTOTA_BAILEYS_SOCKET` says where,
 * `ISTOTA_BAILEYS_SESSION_DIR` says where the paired credential lives; both
 * come from the environment rather than argv so neither shows up in `ps`, and
 * the argv stays the operator's to spell. Those two are required and the
 * program exits 2 without either. `ISTOTA_BAILEYS_MEDIA_DIR` is a third and
 * is *not* required: it is a fixed name beside the session directory, so
 * `deriveMediaDir` computes it when nobody said, and the variable is an
 * override. See that function for why the exception is only for this one.
 *
 * The wire format is `src/istota/transport/whatsapp/baileys_protocol.py`. This
 * is a reimplementation of it rather than a copy — the other end is Python, so
 * there is nothing to byte-compare — and the constants below are pinned
 * against that module by `tests/test_whatsapp_sidecar_vendoring.py`, which is
 * the arrangement `.claude/rules/devbox.md` already documents for
 * `istota_devbox_client.py`.
 *
 * Three rules this file lives under, each of them a property the Python side
 * depends on:
 *
 *   1. **Nothing is written to stdout or stderr.** The daemon spawns this with
 *      both on /dev/null, because Baileys' own logger is chatty about JIDs and
 *      message bodies and the daemon's stdout is the journal and the rotating
 *      log the admin Logs pane reads back. Diagnostics go to a file inside the
 *      0700 session directory, where the credential already is. The one
 *      exception is `refuseUnmovedState`'s fixed line, written before that
 *      directory may exist.
 *   2. **A line is a line.** `JSON.stringify` escapes an embedded newline, and
 *      every frame is capped at MAX_LINE_BYTES on this side as well as on the
 *      reader's — a cap only on the reader lets a writer build a frame it can
 *      never deliver.
 *   3. **A failure reason is a key, never prose.** Baileys' errors carry the
 *      destination JID and, on a Boom error, the whole request. The Python
 *      side maps `reason` through a fixed table, so anything sent must be one
 *      of that table's keys.
 *   4. **Nothing this process creates is wider than 0600.** The session files
 *      are a full-account WhatsApp credential and Baileys writes them, so the
 *      only thing that decides their mode at birth is this process's umask.
 *      `applyPrivateUmask` is what sets it; see that function for why it is
 *      set here rather than by whatever started the program.
 *
 * A real connection needs a real WhatsApp account, so none of this is in the
 * default test suite and none of it can be: what is covered here is the wire
 * constants and the module's shape. The connection itself is exercised by
 * hand at deployment. The operator-facing writeup is
 * `docs/reference/messaging/whatsapp.md`; `README.md` beside this file is the build and
 * run detail under it.
 */

'use strict';

const crypto = require('crypto');
const fs = require('fs');
const net = require('net');
const path = require('path');

// --- the wire format -------------------------------------------------------

const PROTOCOL_VERSION = 1;
const MAX_LINE_BYTES = 256 * 1024;

// ISSUE-666: inbound frames the link could not take are held and sent after
// the next `hello`, since Baileys has already acknowledged them to WhatsApp
// and nothing redelivers one dropped here. Memory only, like every other
// piece of message content this process keeps. The age bound stays well
// inside the daemon's `MEDIA_ORPHAN_SECONDS` (600 s), because a held frame
// can name a staged file that sweep would otherwise unlink first.
const HOLD_LIMIT = 100;
const HOLD_MAX_AGE_MS = 240_000;
// For the frames kept for as long as the daemon is away.
const HOLD_KEPT_LIMIT = 1000;

const MSG_HELLO = 'hello';
const MSG_READY = 'ready';
const MSG_QR = 'qr';
const MSG_INBOUND = 'inbound';
const MSG_RECEIPT = 'receipt';
const MSG_SEND_RESULT = 'send_result';
const MSG_FATAL = 'fatal';
const MSG_GROUP_ROSTER = 'group_roster';
// A contact's main phone changed (#1384). Additive: a daemon that predates it
// counts the line as unreadable and carries on.
const MSG_IDENTITY_CHANGED = 'identity_changed';
const MSG_SEND = 'send';
const MSG_SHUTDOWN = 'shutdown';
const MSG_LEAVE_GROUP = 'leave_group';
// Read a group's roster and send it again (#1403).
const MSG_FETCH_ROSTER = 'fetch_roster';
// React to an inbound message (ISSUE-655), answered with a `send_result`.
const MSG_REACT = 'react';
// Fetch the file of an inbound message still in `inboundMessages`, for a
// later turn that claims it (ISSUE-658), answered with a `media_result`.
const MSG_FETCH_MEDIA = 'fetch_media';
const MSG_MEDIA_RESULT = 'media_result';

// Every `reason` the daemon's fixed table knows. Anything else there renders
// as the generic sentence, which is a worse diagnostic rather than a leak —
// but sending a key outside this set is still a bug, so it is a set.
const SEND_REASONS = new Set([
  'not_connected',
  'logged_out',
  'not_on_whatsapp',
  'rejected',
  'timeout',
  'internal',
]);

// The permanent ones, which the bridge latches: a session in any of these
// states is gone until somebody re-pairs, so it stops respawning.
const FATAL_LOGGED_OUT = 'logged_out';
const FATAL_BAD_SESSION = 'bad_session';
// A `creds.json` that exists and cannot be read, with no usable backup
// (ISSUE-552). The session was paired and is lost; starting the library on it
// would begin a fresh pairing instead and say nothing.
const FATAL_CREDENTIAL_UNREADABLE = 'credential_unreadable';
// Another client logged in with the same credential and WhatsApp closed this
// connection with 440 (ISSUE-553). Transient while the sidecar is still
// reconnecting or probing, permanent once it has given up.
const FATAL_CONNECTION_REPLACED = 'connection_replaced';
// WhatsApp closed the handshake with 405: it no longer accepts the client
// version this process advertised. Transient; the sidecar reads the version
// again and reconnects on a backoff.
const FATAL_CLIENT_REFUSED = 'client_refused';
// Any other close the sidecar reconnects from (428, 503, 408, ...) (#1008).
const FATAL_DISCONNECTED = 'disconnected';

// --- inbound media ---------------------------------------------------------

/*
 * What one inbound file may weigh, and **the fetcher owns this bound** — the
 * daemon only ever sees a file that already exists, so on this path the cap
 * has to be enforced here or nowhere. `collectMediaChunk` is where it lives,
 * so the download aborts partway rather than measuring a buffer that is
 * already in memory.
 *
 * It is `media.MAX_MEDIA_BYTES` and the vendoring guard executes both sides
 * to say so. `stage_to_attachment` re-checks the staged file against the same
 * number, which is the funnel both adapters reach; a drift there makes the
 * daemon refuse what this accepted, which is an image fetched, written and
 * then discarded with nobody told.
 */
const MAX_MEDIA_BYTES = 16 * 1024 * 1024;

/*
 * Every `media_error` the daemon's fixed table knows. Rule 3 applies here as
 * it does to `SEND_REASONS`, and for a sharper reason: a download failure
 * carries the media URL, which carries the recipient's identifiers, and a
 * Boom error carries the whole request. So the key crosses and the sentence
 * is the daemon's.
 */
const MEDIA_ERRORS = new Set([
  'download_failed',
  'over_the_cap',
  'write_failed',
]);

/*
 * The suffix a staged file wears, from the *declared* mimetype.
 *
 * **Advisory, and trusted by nothing.** `stage_to_attachment` sniffs the
 * bytes and names the inbox copy from its own answer, because the sender
 * chose what they uploaded and the declared type is theirs to spell. What
 * this is for is that the staged stem in `sidecar.log` and the inbox copy
 * agree in the ordinary case, so the two logs read side by side — and that a
 * declared type cannot become a path component, which is why anything
 * unrecognised is `bin` rather than something derived from the string.
 */
const MEDIA_EXTENSIONS = {
  'image/png': 'png',
  'image/jpeg': 'jpg',
  'image/gif': 'gif',
  'image/webp': 'webp',
  'image/heic': 'heic',
  'image/heif': 'heif',
  'audio/ogg': 'ogg',
  'audio/mpeg': 'mp3',
  'audio/mp4': 'm4a',
  'audio/aac': 'aac',
  'audio/wav': 'wav',
  'audio/flac': 'flac',
  'audio/webm': 'weba',
  'video/mp4': 'mp4',
};
const MEDIA_EXTENSION_FALLBACK = 'bin';

// --- outbound media ---------------------------------------------------------

/*
 * The image half of a send (ISSUE-639). The daemon stages a re-encoded copy in
 * the media directory and names it; this side reads it and hands Baileys the
 * bytes. Held to inbound's strictness: the name is one ordinary component of
 * `media.STAGED_NAME_RE`'s shape joined under this process's own staging
 * root, opened without following a link, a regular file under the same per
 * file cap, and one of the two types a WhatsApp image message carries. The
 * daemon only ever produces JPEG and PNG, so anything else is not its file.
 */
const OUTBOUND_MEDIA_TYPES = new Set(['image/jpeg', 'image/png']);
const STAGED_NAME_RE = /^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/;

// WhatsApp's own cap on an image caption. A longer reply goes as the image
// followed by the text, still inside one `send` and one ledger row.
const CAPTION_LIMIT = 1024;

function outboundMedia(media) {
  if (!media || typeof media !== 'object') return null;
  if (media.kind !== 'image') return null;
  const { name, mimetype } = media;
  if (typeof name !== 'string' || !STAGED_NAME_RE.test(name)) return null;
  if (typeof mimetype !== 'string' || !OUTBOUND_MEDIA_TYPES.has(mimetype)) return null;
  const caption = typeof media.caption === 'string' ? media.caption : '';
  return { name, mimetype, caption };
}

function readOutboundMedia(dir, name) {
  if (!dir || typeof name !== 'string' || !STAGED_NAME_RE.test(name)) return null;
  let fd;
  try {
    fd = fs.openSync(
      path.join(dir, name),
      fs.constants.O_RDONLY | (fs.constants.O_NOFOLLOW || 0),
    );
    const info = fs.fstatSync(fd);
    if (!info.isFile() || info.size === 0 || info.size > MAX_MEDIA_BYTES) return null;
    return fs.readFileSync(fd);
  } catch (err) {
    return null;
  } finally {
    if (fd !== undefined) {
      try { fs.closeSync(fd); } catch (err) { /* already closed */ }
    }
  }
}

/*
 * The Baileys contents one send becomes, in order. `text` is the reply with
 * the picture written as its alt text, and `media.caption` the reply without
 * it. An image with no bytes is no image, so the text goes alone: the reply
 * with the picture's description rather than no reply at all.
 */
function outboundContents(text, media, bytes) {
  if (!media || !bytes) {
    const body = typeof text === 'string' ? text : '';
    return body ? [{ text: body }] : [];
  }
  const body = media.caption || '';
  const image = { image: bytes, mimetype: media.mimetype };
  if (body.length <= CAPTION_LIMIT) {
    if (body) image.caption = body;
    return [image];
  }
  return [image, { text: body }];
}

// How long one media download may take before it is abandoned. The inbound
// path is serialized — order within a conversation is meaning — so an
// unbounded fetch holds every message behind it, which is a surface that has
// gone quiet rather than one message that failed.
const MEDIA_DOWNLOAD_TIMEOUT_MS = 60_000;

// How many `messages.upsert` batches may wait on the serialized inbound
// chain. Bounded and dropped loudly rather than allowed to grow, which is the
// rule the daemon's own inbound worker follows: with a per-download bound of
// a minute, an unbounded chain turns a burst of photos into head-of-line
// delay measured in hours, and the messages at the back are stale by the time
// they are read. Dropping the newest is the honest half of that trade and is
// the one thing a counter can report.
const MAX_INBOUND_QUEUE = 64;

const SOCKET_PATH = process.env.ISTOTA_BAILEYS_SOCKET || '';
const SESSION_DIR = process.env.ISTOTA_BAILEYS_SESSION_DIR || '';

// The fixed name `media.MEDIA_DIR_NAME` carries on the daemon's side.
const MEDIA_DIR_NAME = 'whatsapp-media';

// The fixed name `state_dir.MOVED_MARKER` carries on the daemon's side: the
// daemon writes it beside the socket once an older install's session and
// media have been moved into this directory, or there was nothing to move.
const STATE_MOVED_MARKER = '.moved-from-state-root';

/*
 * Where a staged image goes when nobody said, derived from where the session
 * lives.
 *
 * **The one variable of the three this side derives, and the exception is
 * argued rather than assumed** (ISSUE-508). The socket and the session
 * directory are genuinely the daemon's to choose — each has a config override
 * and no sibling to compute from — so for those the rule stands: the daemon
 * resolves it and hands it over. The media directory has neither. It is
 * `media.default_media_dir`, which is `{db_path.parent}/whatsapp/whatsapp-media`,
 * and the session directory's own default is
 * `{db_path.parent}/whatsapp/whatsapp-baileys-session`, so the second names the
 * first outright.
 *
 * Requiring it anyway cost a whole-surface outage. The two-minute update cron
 * ships `docker/whatsapp-baileys/` and restarts this unit, but it is a shell
 * script and cannot re-render `istota-whatsapp-baileys.service.j2` — so the
 * new program met the old unit, exited 2 on every start, `Restart=always`
 * brought it straight back, and the journal was empty because `log` writes
 * inside the session directory and swallows its own failure. Messages sat on
 * one checkmark. Text as well as images, for a directory none of them needed.
 *
 * Sibling, **never** child, even though the session directory is the one path
 * this program holds outright: it carries a full-account credential,
 * `harden_session_files` narrows everything in it to 0600, and
 * `dir_holds_a_session` counts any file it does not recognise — so a staged
 * photo in there would make a media-only directory read as a paired session
 * and break `restore-session`'s newest-good rule.
 *
 * **The sibling rule is enforced here rather than asserted.** `path.dirname`
 * alone does not give it, which two reviewers established by running this:
 * `/a/b/.` has dirname `/a/b` and *is* `/a/b`, so the join lands inside the
 * session directory; `/a/b/..` does the same one level up; and a session
 * directory already named `whatsapp-media` derives to itself. So the path is
 * resolved first and the result is refused when it is the session directory
 * or underneath it.
 *
 * A relative value is refused outright. `path.dirname('sess')` is `'.'`, so
 * the join would stage into the process cwd — which under the Ansible unit is
 * `WorkingDirectory={{ istota_repo_dir }}/docker/whatsapp-baileys`, the
 * checkout the update cron `git reset --hard`s. Staging somebody's
 * photographs there is worse than not staging at all. The filesystem root is
 * refused for the same reason it has no sibling: everything is inside it.
 *
 * Empty is the answer to all of those, and `main()` turns it into a refusal
 * with a reason. See the note there for why that is not the refusal ISSUE-508
 * removed.
 */
function deriveMediaDir(sessionDir) {
  if (typeof sessionDir !== 'string' || !sessionDir) return '';
  if (!path.isAbsolute(sessionDir)) return '';
  const session = path.resolve(sessionDir);
  const parent = path.dirname(session);
  if (parent === session) return '';
  const derived = path.join(parent, MEDIA_DIR_NAME);
  if (derived === session || derived.startsWith(session + path.sep)) return '';
  return derived;
}

// Where a staged image is written. `media.default_media_dir` is the rule that
// picks it, and the daemon still hands it over on the spawned shape and in
// both deployment literals — this stays an override, so an operator who wants
// the directory elsewhere keeps that, and the daemon's spawn env is unchanged.
const MEDIA_DIR = process.env.ISTOTA_BAILEYS_MEDIA_DIR || deriveMediaDir(SESSION_DIR);

// --- diagnostics -----------------------------------------------------------

const LOG_LEVELS = { error: 0, warn: 1, info: 2, debug: 3 };
const LOG_LEVEL = LOG_LEVELS[process.env.ISTOTA_BAILEYS_LOG_LEVEL] ?? LOG_LEVELS.info;
const LOG_PATH = SESSION_DIR ? path.join(SESSION_DIR, 'sidecar.log') : '';

/*
 * One line to a file inside the session directory, appended, never to stdio.
 *
 * The directory is 0700 and `applyPrivateUmask` has run, so the log is as
 * private as the credential beside it — which it has to be, because
 * a WhatsApp diagnostic is about somebody's conversation. What still must not
 * go in it is a message body or a QR: this takes a fixed message and a small
 * bag of labels, never an arbitrary object, so there is no shape that quietly
 * carries one.
 */
function log(level, message, labels) {
  if ((LOG_LEVELS[level] ?? 99) > LOG_LEVEL || !LOG_PATH) return;
  const parts = [new Date().toISOString(), level.toUpperCase(), message];
  for (const [key, value] of Object.entries(labels || {})) {
    parts.push(`${key}=${String(value).slice(0, 120)}`);
  }
  try {
    fs.appendFileSync(LOG_PATH, parts.join(' ') + '\n', { mode: 0o600 });
  } catch (err) {
    // Nowhere left to report it. Never to stdio.
  }
}

// --- framing ---------------------------------------------------------------

function encode(type, fields) {
  const line = JSON.stringify(Object.assign({ type }, fields || {}));
  const raw = Buffer.from(line + '\n', 'utf8');
  if (raw.length > MAX_LINE_BYTES) {
    throw new Error(`${type} message exceeds ${MAX_LINE_BYTES} bytes`);
  }
  return raw;
}

// --- the link --------------------------------------------------------------

class Link {
  constructor(socketPath) {
    this.socketPath = socketPath;
    this.socket = null;
    this.buffer = '';
    // Whether `hello` has gone on the current connection. The daemon refuses
    // a connection whose first line is anything else, so a frame written to a
    // socket that is still connecting gets the link dropped rather than
    // delivered.
    this.greeted = false;
    this.onMessage = () => {};
    this.onClose = () => {};
    // Called after every `hello`. The daemon clears `ready` whenever the link
    // drops, and only a `ready` frame sets it back — so a session that never
    // closed has to say so again, or the bridge reports `connected` and not
    // `ready` for ever and `istota whatsapp pair` can never finish.
    this.onReady = () => {};
    // Frames `hold` could not send yet, oldest first: `{type, fields,
    // onDelivered, at}`. Survives a reconnect; not a sidecar restart.
    this.held = [];
    this.now = () => Date.now();
  }

  connect() {
    const socket = net.createConnection(this.socketPath);
    this.socket = socket;
    socket.setEncoding('utf8');
    socket.on('connect', () => {
      log('info', 'connected to the daemon');
      this.greet();
    });
    socket.on('data', (chunk) => this.feed(chunk));
    socket.on('error', (err) => log('warn', 'socket error', { code: err.code }));
    socket.on('close', () => {
      this.socket = null;
      this.buffer = '';
      this.greeted = false;
      this.onClose();
    });
  }

  /*
   * Split on newlines and refuse an over-long line rather than buffering it.
   *
   * Unbounded, a peer that never sends a newline grows this string until the
   * process dies — and the process holds the account credential, so it dying
   * is an outage rather than a tidy failure. The daemon's reader applies the
   * same bound from the other side.
   */
  feed(chunk) {
    this.buffer += chunk;
    if (this.buffer.length > MAX_LINE_BYTES && !this.buffer.includes('\n')) {
      log('error', 'over-long line from the daemon; dropping the link');
      this.buffer = '';
      if (this.socket) this.socket.destroy();
      return;
    }
    let index = this.buffer.indexOf('\n');
    while (index >= 0) {
      const line = this.buffer.slice(0, index);
      this.buffer = this.buffer.slice(index + 1);
      if (line.trim()) this.dispatch(line);
      index = this.buffer.indexOf('\n');
    }
  }

  dispatch(line) {
    let parsed;
    try {
      parsed = JSON.parse(line);
    } catch (err) {
      log('warn', 'malformed line from the daemon');
      return;
    }
    if (!parsed || typeof parsed.type !== 'string' || !parsed.type) {
      log('warn', 'line from the daemon has no message type');
      return;
    }
    this.onMessage(parsed.type, parsed);
  }

  // `hello`, then everything held, then `ready`: a frame held during the gap
  // goes ahead of anything sent after it, and a group's roster ahead of the
  // message that needs its room.
  greet() {
    this.send(MSG_HELLO, { protocol_version: PROTOCOL_VERSION });
    this.greeted = true;
    this.flushHeld();
    this.onReady();
  }

  // `writable` turns false when the daemon's FIN arrives, a few ticks before
  // `close` destroys the socket; a write in that gap is lost.
  writable() {
    return Boolean(
      this.socket && !this.socket.destroyed && this.socket.writable !== false
      && this.greeted,
    );
  }

  /*
   * Send a frame now, or hold it for the next `hello` if the link cannot take
   * it. True when written, false when held, null when dropped (over the
   * limit, or a frame that cannot be encoded). `onDelivered` runs when the
   * frame is written, whichever of the two calls writes it; `onDropped` when
   * it is refused, or expires while held.
   *
   * Over the limit the new frame is refused rather than the oldest evicted,
   * because evicting from the front could drop a roster and keep the message
   * that needs it.
   *
   * `keep` frames expire never and have a limit of their own: a notice that a
   * number is on another phone is what stops the daemon sending to it, and
   * WhatsApp does not repeat it (#1384).
   */
  hold(type, fields, onDelivered = null, onDropped = null, keep = false) {
    this.pruneHeld();
    if (this.writable() && this.held.length === 0) {
      if (!this.send(type, fields)) {
        if (onDropped) onDropped();
        return null;
      }
      if (onDelivered) onDelivered();
      return true;
    }
    const alike = this.held.filter((entry) => entry.keep === keep).length;
    if (alike >= (keep ? HOLD_KEPT_LIMIT : HOLD_LIMIT)) {
      log('warn', 'an inbound frame reached nobody', {
        frame: type, why: 'hold_full', held: this.held.length,
      });
      if (onDropped) onDropped();
      return null;
    }
    this.held.push({ type, fields, onDelivered, onDropped, keep, at: this.now() });
    log('info', 'an inbound frame is held for the daemon', {
      frame: type, held: this.held.length,
    });
    return false;
  }

  pruneHeld() {
    const cutoff = this.now() - HOLD_MAX_AGE_MS;
    const expired = this.held.filter((entry) => !entry.keep && entry.at < cutoff);
    const dropped = expired.length;
    if (dropped) this.held = this.held.filter((entry) => !expired.includes(entry));
    for (const entry of expired) {
      if (entry.onDropped) entry.onDropped();
    }
    if (dropped) {
      log('warn', 'held inbound frames reached nobody', {
        why: 'hold_expired', count: dropped,
      });
    }
  }

  // A daemon that refuses this connection's `hello` loses what was flushed
  // into it, as any frame written to a link that then drops is lost: there is
  // no acknowledgement on this protocol to hold a frame against.
  flushHeld() {
    this.pruneHeld();
    let sent = 0;
    while (this.held.length && this.writable()) {
      const entry = this.held.shift();
      if (!this.send(entry.type, entry.fields)) {
        if (entry.onDropped) entry.onDropped();
        continue;
      }
      sent += 1;
      if (entry.onDelivered) entry.onDelivered();
    }
    if (sent) log('info', 'held inbound frames sent', { count: sent });
  }

  // `false` for a link that cannot take a frame — none, destroyed, or not yet
  // past `hello`. A frame written to a socket still connecting would reach
  // the daemon ahead of `hello`, which it answers by dropping the link.
  send(type, fields) {
    if (!this.socket || this.socket.destroyed || this.socket.writable === false) {
      return false;
    }
    if (!this.greeted && type !== MSG_HELLO) return false;
    let raw;
    try {
      raw = encode(type, fields);
    } catch (err) {
      // Never the payload, and never the error's own text: an encode failure
      // here is almost always an over-long message body.
      log('error', 'could not encode a frame', { frame: type });
      return false;
    }
    this.socket.write(raw);
    return true;
  }
}

// --- the WhatsApp session --------------------------------------------------

/*
 * `makeWASocket` and its neighbours are required lazily so this file can be
 * loaded — and its constants read — without the dependency installed. The
 * drift guard does exactly that, and a sidecar that cannot be loaded without
 * `node_modules` is a sidecar nothing in the default suite can check.
 */
async function loadBaileys() {
  // **`import()` rather than `require`, and that is the v7 upgrade's one
  // structural cost.** Baileys 7 is ESM-only, which a CommonJS program cannot
  // `require` at all. Converting this file to ESM was the alternative and is
  // the worse trade: `module.exports` is what lets the default suite load the
  // program with no `node_modules` present and execute its pure functions,
  // and a dynamic import keeps both that and the laziness the drift guard
  // depends on — the specifier is resolved when a session opens, not when the
  // module loads.
  return import('@whiskeysockets/baileys');
}

const USER_JID_DOMAIN = '@s.whatsapp.net';
const GROUP_JID_DOMAIN = '@g.us';
// Not a forwardable domain of its own — `chatAddress` translates a chat in it
// to the phone JID beside it. A LID crosses the socket only as `sender_lid`
// and in rosters and mentions, never as the sender's address.
const LID_JID_DOMAIN = '@lid';

function isGroupJid(jid) {
  return typeof jid === 'string' && jid.endsWith(GROUP_JID_DOMAIN);
}

// A chat this surface models at all. `status@broadcast` and `@newsletter`
// arrive through `messages.upsert` like any other message and on an active
// account they never stop, so forwarding them costs a queue slot, a thread
// and a write transaction each, every one of which then fails to resolve a
// sender. A group crosses: it is a room on the daemon's side (multiplayer D6).
function isForwardableJid(jid) {
  return typeof jid === 'string' &&
    (jid.endsWith(USER_JID_DOMAIN) || jid.endsWith(GROUP_JID_DOMAIN));
}

// The domain half of a JID, and nothing else. A dropped message has to be
// explicable — silence is what made a whole surface look dead — but the local
// part is the correspondent, so only the part after the last `@` is ever
// logged. An unparseable value reports its shape rather than its content.
function jidDomain(jid) {
  if (typeof jid !== 'string') return 'not-a-string';
  const at = jid.lastIndexOf('@');
  return at === -1 ? 'no-domain' : jid.slice(at + 1, at + 33);
}

/*
 * The address an inbound message is attributed to, or `''` for one this
 * surface cannot place.
 *
 * **WhatsApp addresses an ordinary one-to-one chat by LID.** A LID is a
 * durable per-contact id in a namespace of its own and it carries no phone
 * number, so `remoteJid` on a live account is routinely `<lid>@lid` — which
 * is not a thing the daemon can resolve: `identity.normalize_jid` accepts
 * `@s.whatsapp.net` alone, `jid_number` takes the E.164 out of it to compare
 * against the operator's configured bootstrap number, and
 * `address_for_binding` renders that same spelling back as a destination.
 * Forwarding the LID would move the silent drop one layer down rather than
 * fix it.
 *
 * The number is not missing, it is on a different field: Baileys stamps the
 * sender's phone JID onto the key as `senderPn`, from the server's own
 * `sender_pn` stanza attribute. That is the same channel and the same
 * authenticator `remoteJid` always came from, so trusting it changes which
 * field the resolution reads and not how far the resolution trusts the
 * stanza.
 *
 * **Substituted only for `@lid`**, deliberately: a chat WhatsApp still
 * addresses by number keeps `remoteJid`, so every path that worked before is
 * byte for byte the path it was. And **selection only** — the spelling stays
 * the daemon's to own, device suffix included, because one spelling rule in
 * one place is what `normalize_jid` exists to be.
 */
function chatAddress(key) {
  const jid = key && key.remoteJid;
  if (typeof jid !== 'string') return '';
  if (!jid.endsWith(LID_JID_DOMAIN)) return isForwardableJid(jid) ? jid : '';
  // `remoteJidAlt` is Baileys 7's name for it and is the *other* namespace's
  // address for the same correspondent — the phone JID when the chat is
  // LID-addressed, which is this branch. `senderPn` is 6.7.x's spelling and is
  // kept as a fallback so the function does not depend on which version is
  // installed; a downgrade is then a version change rather than a silent
  // return to the bug this was written for.
  const pn = key.remoteJidAlt || key.senderPn;
  return typeof pn === 'string' && pn.endsWith(USER_JID_DOMAIN) ? pn : '';
}

/*
 * The LID of a direct chat's correspondent, or `''` when the key names none.
 * It is the chat's own address or the alternate one, whichever way round
 * WhatsApp addressed the chat. `chatAddress` gives the daemon a number, and a
 * number can pass to somebody else; this is what tells the two accounts apart
 * (#1384).
 */
function chatLid(key) {
  const jid = key && key.remoteJid;
  if (typeof jid !== 'string') return '';
  if (jid.endsWith(LID_JID_DOMAIN)) return jid;
  const alt = key.remoteJidAlt;
  return typeof alt === 'string' && alt.endsWith(LID_JID_DOMAIN) ? alt : '';
}

/*
 * The fingerprint of the identity key of an account's main phone, or `''` for
 * one this side does not hold (#1384). The key's private half never leaves
 * that phone, so a new holder of the number cannot have it.
 *
 * Read by LID only. Baileys keys a contact by LID once it knows the pair, and
 * a row left under the number from before that is the old phone's for good.
 * Device 0 is the main phone; a linked computer has a key of its own.
 */
async function senderKeyFingerprint(keys, lid) {
  const bare = bareJid(lid);
  if (!keys || !bare.endsWith(LID_JID_DOMAIN)) return '';
  const id = `${bare.slice(0, -LID_JID_DOMAIN.length)}_1.0`;
  try {
    const stored = (await keys.get('identity-key', [id]))[id];
    if (!(stored instanceof Uint8Array)) return '';
    // The same key is stored with or without its type byte.
    const key = stored.length === 33 && stored[0] === 5 ? stored.subarray(1) : stored;
    return key.length === 32 ? crypto.createHash('sha256').update(key).digest('hex') : '';
  } catch (err) {
    log('warn', 'a contact key could not be read', { kind: err && (err.code || err.name) });
    return '';
  }
}

/*
 * The contact named by WhatsApp's notice that a main phone changed, as
 * `{jid, lid, timestamp}`, or null for any other notification: a linked
 * computer's change, or the paired account's own.
 */
function identityNotice(node, botIds, now) {
  const attrs = (node && node.attrs) || {};
  if (attrs.type !== 'encrypt' || !Array.isArray(node.content)) return null;
  if (!node.content.some((child) => child && child.tag === 'identity')) return null;
  const from = typeof attrs.from === 'string' ? attrs.from : '';
  const device = /:(\d+)@/.exec(from);
  if (device && Number(device[1]) !== 0) return null;
  const jid = bareJid(from);
  if ((botIds || []).some((own) => bareJid(own) === jid)) return null;
  const isLid = jid.endsWith(LID_JID_DOMAIN);
  if (!isLid && !jid.endsWith(USER_JID_DOMAIN)) return null;
  return {
    jid: isLid ? '' : jid,
    lid: isLid ? jid : '',
    timestamp: Number(attrs.t) || Math.floor(now / 1000),
  };
}

/*
 * A JID with its device suffix dropped: `123:4@s.whatsapp.net` is the same
 * account as `123@s.whatsapp.net`, and the paired session's own id carries
 * one. `''` for anything that is not a string with a domain.
 */
function bareJid(jid) {
  if (typeof jid !== 'string') return '';
  const at = jid.lastIndexOf('@');
  if (at <= 0) return '';
  return `${jid.slice(0, at).split(':')[0]}@${jid.slice(at + 1)}`.toLowerCase();
}

/*
 * Who posted a group message: `{jid, lid}`, either of which may be `''`.
 *
 * `key.participant` is the sender inside the group, and on a LID-addressed
 * group it is a LID. Its phone JID is `participantAlt` (Baileys 7) or
 * `participantPn` (6.7.x), the same server-stamped field `chatAddress` reads
 * for a direct chat, and failing those the group's own roster (`lidToPn`,
 * from the last `groupMetadata` read). On a phone-addressed group the two are
 * the other way round. A sender WhatsApp shows only by LID
 * crosses with `lid` alone and is a guest on the daemon's side (D1).
 */
function groupSender(key, lidToPn) {
  const participant = key && key.participant;
  if (typeof participant !== 'string') return { jid: '', lid: '' };
  if (participant.endsWith(USER_JID_DOMAIN)) {
    const alt = key.participantAlt;
    return {
      jid: participant,
      lid: typeof alt === 'string' && alt.endsWith(LID_JID_DOMAIN) ? alt : '',
    };
  }
  if (!participant.endsWith(LID_JID_DOMAIN)) return { jid: '', lid: '' };
  let pn = key.participantAlt || key.participantPn;
  if (!(typeof pn === 'string' && pn.endsWith(USER_JID_DOMAIN)) && lidToPn) {
    pn = lidToPn.get(bareJid(participant));
  }
  return {
    jid: typeof pn === 'string' && pn.endsWith(USER_JID_DOMAIN) ? pn : '',
    lid: participant,
  };
}

function mentionedJids(message) {
  const context = contentContext(message);
  const mentioned = context && context.mentionedJid;
  return Array.isArray(mentioned) ? mentioned : [];
}

/*
 * Whether a message @-mentions the paired account (D5). Only this side knows
 * the account's own JIDs, phone and LID, so the answer crosses as a bit.
 */
function mentionsBot(message, botIds) {
  if (!Array.isArray(botIds)) return false;
  const mine = new Set(botIds.map(bareJid).filter(Boolean));
  return mentionedJids(message).some((jid) => mine.has(bareJid(jid)));
}

// A mention list longer than this is cut; the rest keep their tokens.
const MAX_MENTIONS = 32;

/*
 * The mentions a group message's body carries, as `[{token, jid, lid, bot}]`
 * (ISSUE-601).
 *
 * WhatsApp writes `@<user part of the JID>` into the body and the phone
 * renders the name from `mentionedJid`, so on a LID-addressed group the body
 * holds a LID and on a phone-addressed one a member's number. The daemon owns
 * the names, so the list crosses and the daemon rewrites each token. The
 * list is whatever the sender's client put in `mentionedJid`, not limited to
 * the roster, so the daemon names a mention only from the room's own
 * participants. The paired account's entry is `bot: true` with both ids
 * empty; its token is the user part the body already carried. A mention whose
 * token the body does not carry is left out.
 */
function groupMentions(message, botIds, lidToPn) {
  // The frame's words, an unsupported file's caption included: it is
  // recorded beside its stand-in and its tokens need names too.
  const text = inboundContent(message).text;
  if (typeof text !== 'string') return [];
  const mine = new Set((botIds || []).map(bareJid).filter(Boolean));
  const seen = new Set();
  const out = [];
  for (const mentioned of mentionedJids(message)) {
    const bare = bareJid(mentioned);
    if (!bare) continue;
    const token = `@${bare.slice(0, bare.lastIndexOf('@'))}`;
    if (seen.has(token) || !text.includes(token)) continue;
    seen.add(token);
    if (mine.has(bare)) {
      out.push({ token, jid: '', lid: '', bot: true });
    } else if (bare.endsWith(USER_JID_DOMAIN)) {
      out.push({ token, jid: bare, lid: '', bot: false });
    } else if (bare.endsWith(LID_JID_DOMAIN)) {
      const pn = lidToPn && lidToPn.get(bare);
      out.push({
        token,
        jid: typeof pn === 'string' && pn.endsWith(USER_JID_DOMAIN) ? pn : '',
        lid: bare,
        bot: false,
      });
    }
    if (out.length >= MAX_MENTIONS) break;
  }
  return out;
}

// WhatsApp caps a group at 1,024 members; the daemon refuses a longer roster.
const MAX_GROUP_MEMBERS = 1024;

/*
 * A `groupMetadata` participant list as the roster frame carries it, the bot
 * left out: `[{jid, lid}]`, each naming the phone JID WhatsApp shows and the
 * LID, either possibly `''`. Baileys 7 reports a LID-addressed participant's
 * number as `phoneNumber`; an entry naming neither is dropped.
 */
function rosterParticipants(participants, botIds) {
  if (!Array.isArray(participants)) return [];
  const mine = new Set((botIds || []).map(bareJid).filter(Boolean));
  const out = [];
  for (const entry of participants) {
    if (!entry || typeof entry !== 'object') continue;
    const ids = [entry.id, entry.phoneNumber, entry.jid, entry.lid]
      .filter((value) => typeof value === 'string');
    const jid = ids.find((value) => value.endsWith(USER_JID_DOMAIN)) || '';
    const lid = ids.find((value) => value.endsWith(LID_JID_DOMAIN)) || '';
    if (!jid && !lid) continue;
    if ((jid && mine.has(bareJid(jid))) || (lid && mine.has(bareJid(lid)))) continue;
    out.push({ jid, lid });
    if (out.length >= MAX_GROUP_MEMBERS) break;
  }
  return out;
}

/*
 * Whether `rosterParticipants` could carry everyone on the list. False when an
 * entry names neither id it reads or the list is over the cap: the daemon then
 * takes nobody's absence from the roster as their having left (#1367).
 */
function rosterIsComplete(participants) {
  return participants.length <= MAX_GROUP_MEMBERS && participants.every((entry) => (
    entry && typeof entry === 'object'
    && [entry.id, entry.phoneNumber, entry.jid, entry.lid].some((value) => (
      typeof value === 'string'
      && (value.endsWith(USER_JID_DOMAIN) || value.endsWith(LID_JID_DOMAIN))))));
}

/*
 * Keys that ride *alongside* a message's content and are never content
 * themselves. A stanza carrying nothing but these was received but not read.
 */
const NON_CONTENT_KEYS = new Set([
  'messageContextInfo',
  'senderKeyDistributionMessage',
]);

/*
 * Whether this is a message at all, as opposed to a placeholder for one.
 *
 * **A linked device that cannot decrypt a stanza is handed a stub, not
 * nothing.** Baileys emits it through `messages.upsert` with
 * `messageStubType = CIPHERTEXT` and no content, then asks WhatsApp to resend
 * — and WhatsApp re-sends *the same message id*, re-encrypted. The stub is
 * therefore a promise of a delivery still to come.
 *
 * Forwarding one is wrong twice, and the second is what makes it expensive.
 * The daemon has no content to read, so it answers "that WhatsApp message
 * type is not supported yet" about an ordinary text message. And it claims
 * the id in `processed_whatsapp` on the way past, so every retry behind it —
 * the ones carrying the decrypted text — is refused as a duplicate and the
 * message is lost for good. Measured on a live deployment: one claim at
 * `unsupported_type`, three duplicates behind it, nothing delivered.
 *
 * So a stub is dropped and the retry is what gets forwarded. That direction
 * fails safe: the cost is silence on a message WhatsApp never redelivered,
 * against a guaranteed loss the other way.
 *
 * **An unsupported *type* is a different thing and still crosses.** A video
 * or a sticker was received and read; the daemon answers for it and is
 * right to claim the id. What is withheld here is only a message that has not
 * arrived yet.
 */
function hasReadableContent(message) {
  const content = message && message.message;
  if (!content || typeof content !== 'object') return false;
  return Object.keys(content).some((key) => !NON_CONTENT_KEYS.has(key));
}

// Message keys that carry media this surface fetches, in precedence order.
// A third element is a test the node must pass: a `videoMessage` is fetched
// only when it plays as a GIF (ISSUE-647), and a plain video stays
// unsupported.
const MEDIA_KINDS = [
  ['imageMessage', 'image'],
  ['audioMessage', 'audio'],
  ['videoMessage', 'gif', (node) => node.gifPlayback === true],
];

/*
 * The media this surface will fetch, as `{ kind, node }`, or null.
 *
 * **`imageMessage`, `audioMessage`, and a `videoMessage` that plays as a
 * GIF, and nothing else.** The kind is the frame's `message_type`, and the
 * daemon sniffs the bytes against that kind only. A voice note and a
 * forwarded audio file are both `audioMessage` and are treated alike,
 * whatever `ptt` says. A GIF is an MP4 with `gifPlayback`, which the daemon
 * turns into one still of its frames (ISSUE-647). Other video (round video
 * notes included), documents and stickers keep the unsupported reply, and a sticker is the
 * case that says why the gate is here rather than at the sniff: a sticker is
 * WebP, so it would pass a signature test cleanly. What excludes it is its
 * message type, which is a thing WhatsApp said rather than a thing the bytes
 * say.
 *
 * Top level only, matching `messageText` — a wrapper (a disappearing or an
 * edited message) carries its real content one level down and is left for
 * whoever has a reason to walk it. `messageShape` already reports the
 * wrapper in the log line, so such a message is explicable rather than
 * silent.
 *
 * A content object holding a second media key is not a shape WhatsApp sends;
 * if one ever appears this returns the image and the rest is ignored, which
 * is the singular answer the daemon's record is shaped for.
 */
function mediaPart(message) {
  const content = message && message.message;
  if (!content || typeof content !== 'object') return null;
  for (const [key, kind, admits] of MEDIA_KINDS) {
    const node = content[key];
    if (node && typeof node === 'object' && (!admits || admits(node))) {
      return { kind, node };
    }
  }
  return null;
}

/*
 * The words a user typed, including the caption on a photo.
 *
 * The caption rides the same field as any other message, deliberately: every
 * text gate on the daemon's side then applies to it with no new code, so
 * `STOP` means the same thing whether it was typed alone or under a picture.
 * A separate `caption` field would have needed each of those gates written
 * twice.
 *
 * `videoMessage` and `documentMessage` carry captions too and are **not**
 * read here: those types keep the unsupported reply, and a caption read as
 * text would be answered as if no file had come with it. `inboundContent`
 * carries such a caption on the `unsupported` frame instead, where a group
 * records it beside a stand-in naming the type.
 */
function messageText(message) {
  const content = message && message.message;
  if (!content) return null;
  if (typeof content.conversation === 'string') return content.conversation;
  if (content.extendedTextMessage && typeof content.extendedTextMessage.text === 'string') {
    return content.extendedTextMessage.text;
  }
  // Audio carries no caption, so only an image's or a GIF's is read.
  const media = mediaPart(message);
  if (media && media.kind !== 'audio' && typeof media.node.caption === 'string') {
    return media.node.caption;
  }
  return null;
}

/*
 * What a message this surface cannot open was, as the label the daemon names
 * it by (`media.UNSUPPORTED_LABELS`), in precedence order. A video that plays
 * as a GIF never reaches here: `mediaPart` fetches it (ISSUE-647).
 */
const UNSUPPORTED_KINDS = [
  ['videoMessage', 'video'],
  ['ptvMessage', 'video_note'],
  ['stickerMessage', 'sticker'],
  ['documentMessage', 'document'],
  ['documentWithCaptionMessage', 'document'],
  ['locationMessage', 'location'],
  ['liveLocationMessage', 'location'],
  ['contactMessage', 'contact'],
  ['contactsArrayMessage', 'contact'],
  ['pollCreationMessage', 'poll'],
  ['pollCreationMessageV2', 'poll'],
  ['pollCreationMessageV3', 'poll'],
];

// The unsupported types whose node can carry a caption a person typed.
const CAPTIONED_UNSUPPORTED = new Set([
  'videoMessage', 'documentMessage', 'documentWithCaptionMessage',
]);

/*
 * The `message_type`s of a change to a message that already had its turn,
 * which the daemon records and answers with silence (`webhook.SILENT_TYPES`).
 */
const SILENT_TYPES = ['reaction', 'edited', 'revoked'];

// `protocolMessage.type` values, as the decoded proto carries them.
const PROTOCOL_TYPES = new Map([
  [0, 'revoked'], ['REVOKE', 'revoked'],
  [14, 'edited'], ['MESSAGE_EDIT', 'edited'],
]);

// A protocol message that is none of the above (a disappearing-messages
// setting, a key share, a history sync notice), or a change the daemon has no
// name for: a pin, a keep-in-chat, a poll vote. No turn, so no frame.
const PROTOCOL_ONLY = 'protocol';
const UNNAMED_CHANGES = ['pinInChatMessage', 'keepInChatMessage', 'pollUpdateMessage'];

/*
 * Whether a message is a change to an earlier one rather than a turn
 * (ISSUE-1214): one of `SILENT_TYPES`, `PROTOCOL_ONLY`, or null.
 *
 * Baileys emits every decrypted stanza through `messages.upsert` before it
 * turns a reaction, an edit or a delete into `messages.reaction` /
 * `messages.update`, so all three arrive here. Called `unsupported`, each was
 * answered "that WhatsApp message type is not supported yet". An edit can
 * arrive wrapped in a top-level `editedMessage`, which is an edit whatever it
 * holds.
 */
function messageChange(message) {
  const content = message && message.message;
  if (!content || typeof content !== 'object') return null;
  const isNode = (node) => Boolean(node) && typeof node === 'object';
  if (isNode(content.reactionMessage) || isNode(content.encReactionMessage)) {
    return 'reaction';
  }
  if (isNode(content.editedMessage)) return 'edited';
  if (isNode(content.protocolMessage)) {
    return PROTOCOL_TYPES.get(content.protocolMessage.type) || PROTOCOL_ONLY;
  }
  if (UNNAMED_CHANGES.some((key) => isNode(content[key]))) return PROTOCOL_ONLY;
  return null;
}

/*
 * What one inbound message becomes on the frame: its `message_type`, its
 * words, the media part to fetch, and for an unsupported message what it was.
 *
 * **The same answer in a group and a direct chat** (ISSUE-646). A group
 * branch here used to drop every group photo and its caption; the daemon now
 * decides, because only it knows whether the sender is a member and whether
 * the bot was asked. An unsupported message carries its caption: a group
 * records it beside a stand-in naming the type, and a direct chat answers the
 * type and reads no text, so a caption cannot be answered as if the file
 * were not there.
 */
function inboundContent(message) {
  const change = messageChange(message);
  if (SILENT_TYPES.includes(change)) {
    return { messageType: change, text: null, part: null, unsupportedKind: null };
  }
  const part = mediaPart(message);
  if (part) {
    return { messageType: part.kind, text: messageText(message), part, unsupportedKind: null };
  }
  const text = messageText(message);
  if (text !== null) {
    return { messageType: 'text', text, part: null, unsupportedKind: null };
  }
  const content = message && message.message;
  let unsupportedKind = null;
  let caption = null;
  if (content && typeof content === 'object') {
    for (const [key, kind] of UNSUPPORTED_KINDS) {
      const node = content[key];
      if (!node || typeof node !== 'object') continue;
      unsupportedKind = typeof kind === 'function' ? kind(node) : kind;
      // A `documentWithCaptionMessage` wraps its document one level down.
      const captioned = key === 'documentWithCaptionMessage'
        ? node.message && node.message.documentMessage
        : node;
      if (CAPTIONED_UNSUPPORTED.has(key) && captioned && typeof captioned.caption === 'string') {
        caption = captioned.caption;
      }
      break;
    }
  }
  return { messageType: 'unsupported', text: caption, part: null, unsupportedKind };
}

/*
 * The `contextInfo` of the node a message's content was read from, or null
 * (ISSUE-1222). WhatsApp carries mentions and the quoted stanza there, on
 * whichever node holds the content: `extendedTextMessage` for text, but
 * `imageMessage`, `audioMessage` or `videoMessage` for a photo, a voice note
 * or a GIF, and an unsupported type's own node for its caption. Reading only
 * the text node left every captioned photo that named the bot, and every
 * voice note sent as a reply, unaddressed.
 */
function contentContext(message) {
  const content = message && message.message;
  if (!content || typeof content !== 'object') return null;
  const isNode = (node) => Boolean(node) && typeof node === 'object';
  let node = null;
  const part = mediaPart(message);
  if (part) {
    node = part.node;
  } else if (isNode(content.extendedTextMessage)) {
    node = content.extendedTextMessage;
  } else {
    for (const [key] of UNSUPPORTED_KINDS) {
      if (!isNode(content[key])) continue;
      node = key === 'documentWithCaptionMessage'
        ? content[key].message && content[key].message.documentMessage
        : content[key];
      break;
    }
  }
  return isNode(node) && isNode(node.contextInfo) ? node.contextInfo : null;
}

/*
 * A bounded, advisory suffix for a declared mimetype.
 *
 * The parameters after `;` are dropped and the lookup is exact, so nothing a
 * sender writes reaches the filename: an unrecognised or hostile value is
 * `bin`, never a slice of the string. See `MEDIA_EXTENSIONS` for why this is
 * advisory at all.
 */
function mediaExtension(mimetype) {
  if (typeof mimetype !== 'string') return MEDIA_EXTENSION_FALLBACK;
  const bare = mimetype.split(';')[0].trim().toLowerCase();
  return MEDIA_EXTENSIONS[bare] || MEDIA_EXTENSION_FALLBACK;
}

/*
 * What a staged file is called.
 *
 * **Nothing off the wire is a path component**, so this is random and the
 * suffix above is the only part anything declared. The daemon's own
 * `media.staged_name` puts a message fingerprint in front of the random half
 * and this cannot: the fingerprint's salt is the daemon's, which is exactly
 * why `media.is_staged_name` validates a *component* rather than that format.
 * Correlating a staged file with a log line is done on the stem, which both
 * sides print.
 *
 * 32 hex characters plus a dot plus at most four is well inside the 64 the
 * daemon's validator allows, and the leading character is a hex digit, which
 * its charset requires.
 */
function stagedMediaName(ext) {
  return `${crypto.randomBytes(16).toString('hex')}.${ext}`;
}

/*
 * A collector for a media download, bounded by `MAX_MEDIA_BYTES`.
 *
 * **This is where the per-file cap lives, and the cap is read from the module
 * constant rather than taken as a parameter.** A parameter with a default is
 * a second place for the number to sit, and it lets a test pass while the
 * download loop passes something else entirely.
 *
 * Past the cap it drops what it was holding as well as refusing the rest: a
 * collector that flags and keeps is still a 16 MiB buffer the caller may
 * concatenate, so the refusal would cost the memory it exists to bound.
 */
function newMediaCollector() {
  return { chunks: [], received: 0, overCap: false };
}

function collectMediaChunk(collector, chunk) {
  if (!collector || collector.overCap) return false;
  const length = chunk && chunk.length ? chunk.length : 0;
  if (collector.received + length > MAX_MEDIA_BYTES) {
    collector.chunks = [];
    collector.received = 0;
    collector.overCap = true;
    return false;
  }
  collector.chunks.push(chunk);
  collector.received += length;
  return true;
}

/*
 * Write one staged file, 0600, under `MEDIA_DIR`. Throws on anything else.
 *
 * `O_EXCL` so the name is claimed rather than written through — which also
 * refuses a symlink planted at it, since `O_CREAT | O_EXCL` fails on an
 * existing symlink rather than following it — and `O_NOFOLLOW` beside it
 * because both are free. The mode argument applies only to a file the call
 * creates, which with `O_EXCL` is every file this writes.
 *
 * The name is held to one ordinary component here as well as on the daemon's
 * side. Validating only at the reader would mean a bug in this file could put
 * bytes outside the staging directory before any frame was built, and the
 * daemon's later refusal would be about a file that already escaped.
 */
function writeStaged(name, buffer) {
  if (!MEDIA_DIR) throw new Error('no media directory is configured');
  if (typeof name !== 'string' || !name || name === '.' || name === '..' ||
      name !== path.basename(name) || name.includes('\0')) {
    throw new Error('staged media name is not a single ordinary component');
  }
  const fd = fs.openSync(
    path.join(MEDIA_DIR, name),
    fs.constants.O_CREAT | fs.constants.O_EXCL | fs.constants.O_WRONLY |
      fs.constants.O_NOFOLLOW,
    0o600,
  );
  try {
    // `writeFileSync` on a descriptor loops until the buffer is gone.
    // `writeSync` issues one `write(2)` and *returns* the count, so a partial
    // write is not an error — and a truncated image still sniffs correctly off
    // its header, so it would be copied into somebody's inbox and fail the
    // decode with the model told the fetch succeeded.
    fs.writeFileSync(fd, buffer);
  } finally {
    fs.closeSync(fd);
  }
}

// What an `inbound` frame carries when the message had no media at all. One
// object rather than four literals at the send site, so the shape of "no
// media" cannot drift between the two branches that produce it.
const NO_MEDIA = Object.freeze({
  media_name: null, media_mime: null, media_bytes: 0, media_error: null,
});

/*
 * The **shape** of a message this side could find no text in — the protobuf
 * field names WhatsApp used, and nothing else.
 *
 * A message typed `unsupported` reaches the user as "that WhatsApp message
 * type is not supported yet", which names no type and leaves nobody able to
 * say which one it was: the body is the one thing that must never be logged,
 * so the answer cannot be read out of the transcript afterwards either. The
 * field names are the message's schema rather than its content, so they can
 * be. One level of nesting is walked because WhatsApp wraps rather than
 * replaces — a disappearing or edited message carries the real content under
 * its own key — and a wrapper reported as a wrapper says nothing useful.
 *
 * Every name is bounded and the count is capped: these come off the wire.
 */
function messageShape(message) {
  const content = message && message.message;
  if (!content || typeof content !== 'object') return 'none';
  const describe = (node, depth) => {
    const keys = Object.keys(node).slice(0, 8);
    return keys.map((key) => {
      const label = key.slice(0, 40);
      const child = node[key];
      if (depth > 0 && child && typeof child === 'object' && child.message &&
          typeof child.message === 'object') {
        return `${label}(${describe(child.message, depth - 1)})`;
      }
      return label;
    }).join(',');
  };
  return describe(content, 1) || 'empty';
}

function quotedId(message) {
  const context = contentContext(message);
  return context && typeof context.stanzaId === 'string' ? context.stanzaId : null;
}

/*
 * The last few message bodies this process sent, so a recipient that could not
 * decrypt one can be answered.
 *
 * **Signal encryption is per device and per session, and the first message
 * after a session goes stale routinely fails on the far side.** WhatsApp's
 * remedy is a retry receipt: the recipient asks for the message again, and the
 * sender re-encrypts it against a fresh session. Baileys implements the
 * receiving half of that and delegates the one thing only the caller has — the
 * body — to `getMessage`, whose default is `async () => undefined` and whose
 * source carries the matching TODO. With no hook, `sendMessagesAgain` logs
 * "message not available" and relays nothing, so the recipient's client sits
 * on "Waiting for this message. This may take a while." for ever.
 *
 * Measured on a live deployment across three sidecar restarts in ten minutes:
 * the two replies sent on sessions fresh from pairing reached `read`, and
 * every reply after them stuck at `accepted` with nothing delivered. The
 * self-heal WhatsApp designed for that state was simply switched off.
 *
 * **In memory and nowhere else.** The value is a person's message body, and
 * the session directory holds a full-account credential rather than a
 * transcript — nothing in this program writes content to disk and a resend
 * cache is not the place to start. The cost is that a retry arriving after a
 * restart finds an empty cache and that message stays unreadable; the
 * alternative is a plaintext message store beside the credential.
 *
 * 256 is Baileys' own number, from the TODO this implements. A `Map` keeps
 * insertion order, so eviction is the oldest key.
 */
const SENT_CACHE_LIMIT = 256;

const sentMessages = new Map();

function rememberSent(id, content) {
  if (typeof id !== 'string' || !id || !content) return;
  // Delete before set so a resend of a known id refreshes its position rather
  // than keeping the original one — otherwise a retry loop against a single
  // message ages out everything sent after it.
  sentMessages.delete(id);
  sentMessages.set(id, content);
  while (sentMessages.size > SENT_CACHE_LIMIT) {
    sentMessages.delete(sentMessages.keys().next().value);
  }
}

function recallSent(id) {
  if (typeof id !== 'string' || !id) return undefined;
  return sentMessages.get(id);
}

/*
 * The last few inbound messages, so an answer can quote the one it answers
 * (ISSUE-641).
 *
 * **A quoted reply needs the whole original `WAMessage`**, which only this
 * process ever held: the daemon has the id and the text, not the message the
 * library builds the quote from, and a synthetic `{key: {id}}` stub is a shape
 * the library was not given and may refuse — spending `unknown` on a message
 * that never left, for a cosmetic marker. So the quote is applied only when
 * the original is here, and a miss sends unquoted, decided before the send.
 *
 * In memory only, for the reason `sentMessages` is: the value is somebody's
 * message, and this program writes no content to disk. A restart empties it,
 * and the answers after one go unquoted. Each entry keeps the chat it arrived
 * in, so an id can only ever be quoted back into that chat.
 */
const INBOUND_CACHE_LIMIT = 256;

const inboundMessages = new Map();

function rememberInbound(chat, message) {
  const id = message && message.key && message.key.id;
  if (typeof id !== 'string' || !id || typeof chat !== 'string' || !chat) return;
  inboundMessages.delete(id);
  inboundMessages.set(id, { chat: bareJid(chat), message });
  while (inboundMessages.size > INBOUND_CACHE_LIMIT) {
    inboundMessages.delete(inboundMessages.keys().next().value);
  }
}

// The content of a reaction to `original`, a message `recallInbound` gave
// back, or null when there is nothing to react to. The key is the original's
// own, which is why only a cached message can be reacted to.
function reactionContent(original, reaction) {
  if (!original || !original.key || typeof original.key.id !== 'string') return null;
  if (typeof reaction !== 'string' || !reaction) return null;
  return { react: { text: reaction, key: original.key } };
}

function recallInbound(id, chat) {
  if (typeof id !== 'string' || !id || typeof chat !== 'string') return undefined;
  const entry = inboundMessages.get(id);
  if (!entry || !entry.chat || entry.chat !== bareJid(chat)) return undefined;
  const message = entry.message;
  // A LID-addressed chat's message keeps its `@lid` key while the send goes to
  // the phone JID, and the library marks a quote whose key names another chat
  // as quoted from elsewhere. The copy names the chat the answer goes to.
  if (message.key && message.key.remoteJid !== chat) {
    return Object.assign({}, message, {
      key: Object.assign({}, message.key, { remoteJid: chat }),
    });
  }
  return message;
}

// How many consecutive failures to *construct* a session before calling the
// credential unusable. One is a transient fault — a half-written auth file
// mid-rotation, a DNS blip inside the library — and declaring that permanent
// refuses every send and pages the operator to re-pair a session that is fine.
const MAX_START_FAILURES = 5;
const START_RETRY_MS = 5000;

// --- the logged-out backoff ------------------------------------------------

/*
 * Spacing out the doomed logins a de-paired session would otherwise make for
 * ever.
 *
 * The `loggedOut` branch below exits, and on both shipped deployment shapes
 * something starts the program again at a fixed interval — `Restart=always`
 * with `RestartSec=30` on the systemd unit, Docker's own backoff capped at
 * 60s on compose. Neither can tell an unlinked device from a crash, and both
 * must keep restarting promptly for the second, so the bound cannot live
 * there. Nothing bounded it here either: `MAX_START_FAILURES` gates
 * `reportStartFailure`, which covers a session that could not be
 * *constructed*, and the `loggedOut` branch is upstream of that counter.
 *
 * What that cost is an account, not a log file. Every cycle is a real
 * websocket and a real authentication attempt against a number WhatsApp has
 * already unlinked once — roughly 2,400 a day on the unit — and this is a
 * client WhatsApp does not sanction, whose maintainers removed delivery ACKs
 * because accounts were being banned for them.
 *
 * So the wait goes *before* the exit, which is also what keeps a re-pair
 * prompt: the supervisor's own interval is untouched, so the start that
 * finally works is not the one being delayed. The count has to outlive a
 * process that exits, and the session directory is the only place state
 * survives one, so it goes in a 0600 file beside `sidecar.log` holding a
 * count and two timestamps and nothing else.
 */
const LOGOUT_STATE_PATH =
  SESSION_DIR ? path.join(SESSION_DIR, 'logout-backoff.json') : '';
const CREDS_PATH = SESSION_DIR ? path.join(SESSION_DIR, 'creds.json') : '';

// Long enough for the `fatal` frame to leave the socket before the process
// goes. It is a floor rather than a rung, so the first logout of a run still
// behaves exactly as it did before there was a backoff at all.
const FATAL_FLUSH_MS = 500;

// Indexed by the run length, clamped at the last entry. These are *sleeps*
// and not effective intervals: the supervisor's own interval is added on top
// and is deliberately not written down here, because a copy of `RestartSec`
// in this file would be a second place for one deployment shape's number to
// live and would be wrong for the other one.
const LOGOUT_BACKOFF_MS = [0, 30_000, 300_000, 900_000, 1_800_000, 3_600_000];

// How often the wait looks up to see whether the credential changed under it.
const CREDENTIAL_POLL_MS = 30_000;

/*
 * The rung to wait when the run could not be recorded at all (ISSUE-501).
 *
 * A run *length* rather than a duration, so a change to the ladder moves this
 * with it instead of leaving a literal here that used to be mid-ladder. It is
 * not an array index — `logoutExitDelayMs` reads `LOGOUT_BACKOFF_MS[run - 1]`
 * — so 3 is the ladder's third rung, five minutes, and "correcting" it to 2
 * would halve the fallback. Five minutes takes the unbounded case from 2,880
 * logins a day to about 290 — a bound rather than a cure, which is the right
 * size for a guess: the count is genuinely unknown on this path, so a rung
 * near the top would be asserting a long outage on no evidence.
 *
 * It cannot hold a working session down, and that is what licenses guessing
 * at all. A session that opens deletes the file, and a re-pair ends the wait
 * through the credential watch within one poll — including the documented
 * `--reset` remedy, which moves the whole directory and so changes the stamp
 * even where the directory itself is what cannot be written.
 */
const LOGOUT_UNKNOWN_RUN = 3;

function logoutExitDelayMs(count) {
  const n = Number(count);
  const run =
    Number.isFinite(n) && n >= 1
      ? Math.min(Math.floor(n), LOGOUT_BACKOFF_MS.length)
      : 1;
  // `Math.max` rather than a special case for run 1: it is also what stops a
  // shortened ladder rung from cutting the frame flush, and an index past the
  // end — `setTimeout(fn, undefined)` fires immediately, switching the
  // backoff off at exactly the run length where it matters most — is refused
  // by the clamp above rather than here.
  return Math.max(FATAL_FLUSH_MS, LOGOUT_BACKOFF_MS[run - 1]);
}

/*
 * Read a recorded run out of the file's text. Never raises.
 *
 * Anything it cannot read is nought runs, and the direction is the decision:
 * a truncated write, a hand-edited file or a half-written one on a full disk
 * degrades to today's prompt retry rather than to an hour of silence. A wait
 * this file lengthens by mistake is a working session held down.
 */
function parseLogoutState(text) {
  let parsed;
  try {
    parsed = JSON.parse(text);
  } catch (err) {
    return { count: 0, first_at: '' };
  }
  if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
    return { count: 0, first_at: '' };
  }
  const n = Number(parsed.count);
  return {
    count: Number.isFinite(n) && n > 0 ? Math.floor(n) : 0,
    first_at: typeof parsed.first_at === 'string' ? parsed.first_at : '',
  };
}

// `first_at` is carried rather than restamped, so the file says how long the
// session has been unlinked and not merely when it last tried. Nothing reads
// it yet; `doctor` reporting a duration is the obvious second reader and is
// why the field is here rather than added later as a schema change.
function nextLogoutState(previous, nowIso) {
  const prev = previous || { count: 0, first_at: '' };
  return {
    count: prev.count + 1,
    first_at: prev.first_at || nowIso,
    at: nowIso,
  };
}

/*
 * Read the recorded run, and say whether the answer is a fact or a guess.
 *
 * `ENOENT` is the healthy first logout of a run: nought is the true count and
 * 500ms is the right wait for it. Every other errno means the rung is
 * *unknowable*, which is a different answer from zero — and reporting it as
 * zero is half of what pinned the ladder at its floor for ever (ISSUE-501).
 * A read that succeeds and then fails to *parse* is not unknown: the bytes
 * were reachable, so the file is one this program can replace, and the write
 * below will.
 */
function readLogoutState() {
  // Not `unknown`: no session directory is a configuration fact rather than a
  // filesystem failure, and nothing was read badly. The wait is floored all
  // the same, by the write half — with no path there is nothing to store — so
  // labelling it here would only attribute it to the wrong cause.
  if (!LOGOUT_STATE_PATH) return { count: 0, first_at: '', unknown: false };
  try {
    return parseLogoutState(fs.readFileSync(LOGOUT_STATE_PATH, 'utf8'));
  } catch (err) {
    return {
      count: 0, first_at: '', unknown: !err || err.code !== 'ENOENT',
    };
  }
}

/*
 * Advance the run and return it. Never raises.
 *
 * The caller waits on what this returns, so a failed write still has to hand
 * back a usable run — a read-only directory or a full disk must not make the
 * answer `undefined`, which `setTimeout` fires immediately on. That would
 * switch the backoff off through the one failure mode most likely to be
 * permanent. The in-memory increment stands either way; what a failed write
 * costs is that the *next* process starts the run again.
 */
function recordLogout(nowIso) {
  const previous = readLogoutState();
  const state = nextLogoutState(
    previous, nowIso || new Date().toISOString(),
  );
  let stored = false;
  if (LOGOUT_STATE_PATH) {
    try {
      fs.writeFileSync(
        LOGOUT_STATE_PATH, JSON.stringify(state) + '\n', { mode: 0o600 },
      );
      stored = true;
    } catch (err) {
      log('warn', 'the logged-out run could not be recorded', {
        kind: err && err.code,
      });
    }
  }
  /*
   * Whether the count this returns can be believed by the *next* process.
   *
   * The two halves are a union rather than a conjunction, and each covers a
   * shape the other leaves unbounded (ISSUE-501). A write that did not land
   * means the next process reads what this one read, so a run that started
   * from nought never leaves the floor — which is the read-only directory
   * with no file, where the read is a perfectly ordinary `ENOENT`. An
   * unknowable *read* means the count is a guess even when the write lands,
   * which is the unreadable file in a writable directory, rewritten to `1` on
   * every cycle for ever.
   *
   * Set after the write and never before: this is a fact about the process's
   * filesystem rather than about the run, so serializing it would let a
   * deployment that has since recovered read a stale one back.
   */
  if (!stored || previous.unknown) state.unrecorded = true;
  return state;
}

/*
 * How long to wait before exiting, given what `recordLogout` could establish.
 *
 * `Math.max` rather than a branch, so the fallback is a floor under the
 * ladder and never a replacement for it: five recorded logouts and an
 * unwritable file is still a run five long, and taking the fallback rung
 * there would cut an hour to five minutes at exactly the run length where the
 * wait matters most.
 */
function logoutWaitMs(state) {
  const recorded = logoutExitDelayMs(state && state.count);
  if (!state || !state.unrecorded) return recorded;
  return Math.max(recorded, logoutExitDelayMs(LOGOUT_UNKNOWN_RUN));
}

function clearLogoutState() {
  if (!LOGOUT_STATE_PATH) return;
  try {
    fs.unlinkSync(LOGOUT_STATE_PATH);
  } catch (err) {
    // The file is absent on every healthy start, so that is the common case
    // rather than the exception and is not worth a line.
    if (err && err.code !== 'ENOENT') {
      log('warn', 'the logged-out run could not be cleared', {
        kind: err && err.code,
      });
    }
  }
}

/*
 * A fingerprint of the paired credential, not its contents.
 *
 * What it has to separate is "the file a re-pair just replaced" from "the
 * file that was refused a minute ago", and mtime with size does that without
 * reading a full-account credential into this process for no other reason.
 *
 * The two failure strings are distinct on purpose. A credential that is
 * *removed* — the documented remedy for this state, and ISSUE-496's `--reset`
 * — is as much evidence that the next start is not the doomed one as a
 * replacement is, so it has to compare unequal to a present file rather than
 * collapsing into one constant with the no-session-directory case.
 */
function credentialStamp() {
  if (!CREDS_PATH) return 'unconfigured';
  try {
    const info = fs.statSync(CREDS_PATH);
    return `${info.mtimeMs}:${info.size}`;
  } catch (err) {
    return 'absent';
  }
}

/*
 * Wait out the backoff, then exit — unless the credential changes first.
 *
 * A plain `setTimeout` is the version that does not keep the property the
 * backoff is supposed to keep. Nothing in the re-pair flow restarts the
 * systemd unit: `istota whatsapp pair` spawns a sidecar of its own against
 * the same directory, so a session re-paired partway through an hour-long
 * wait would sit out the remainder before its first working login — a
 * working session held down by the machinery meant to protect a dead one.
 * A changed `creds.json` is exactly the evidence that the next login is no
 * longer the doomed one, so it ends the wait. Removal counts too, since
 * moving the directory aside is the documented remedy.
 *
 * **The baseline is taken at the first poll rather than here**, and that is
 * the one subtle thing in this function. `saveCreds` runs off a
 * `creds.update` event, so one raised by the login that has just failed can
 * land *after* this is called — and a baseline taken before it lands reads our own write as a
 * re-pair, ends the wait at the first poll on every rung, and leaves a
 * `logout-backoff.json` whose climbing count says the backoff is working.
 * That is the whole defect wearing a label. What the later baseline costs is
 * a blind window of one `CREDENTIAL_POLL_MS`: a credential replaced before
 * the first tick is adopted *as* the baseline, so it is never noticed at all
 * and the rung runs to its full length. Rungs 1 and 2 have no watch whatever,
 * since `min(delayMs, poll)` makes their single tick also their exit. Against
 * the rungs where the wait is long enough to matter that window is minutes
 * out of tens of minutes, and the alternative is the silent defect above.
 *
 * A top-level function taking its exit and its interval rather than a method
 * on `Session`, because `Session` is not exported and a wait loop nothing can
 * execute is pinned by substring presence alone — under which a deadline
 * computed wrongly, an inverted comparison and a tick that never reschedules
 * all stay green.
 */
function scheduleLogoutExit(delayMs, onExit, pollMs) {
  watchCredential(delayMs, onExit, onExit, pollMs);
}

/*
 * The wait behind `scheduleLogoutExit`, with the two endings kept apart.
 *
 * `onDeadline` runs when `delayMs` has passed and `onChange` when the
 * credential's stamp moved first; the logout wait exits on either, while the
 * replaced-connection hold probes on the first and exits on the second.
 * `baseline`, when given, is compared from the first poll rather than
 * adopted there. The replaced hold passes the stamp it recorded after its own
 * last save, so a change landing before the first poll is still seen. The
 * logout wait passes none, for the reason above. An infinite `delayMs` is a
 * wait with no deadline. Returns a cancel function.
 */
function watchCredential(delayMs, onDeadline, onChange, pollMs, baseline) {
  const poll = pollMs || CREDENTIAL_POLL_MS;
  const deadline = Date.now() + delayMs;
  let seen = typeof baseline === 'string' ? baseline : null;
  let cancelled = false;
  let timer = null;
  const tick = () => {
    if (cancelled) return;
    const stamp = credentialStamp();
    if (seen === null) {
      seen = stamp;
    } else if (stamp !== seen) {
      log('info', 'the credential changed during the wait');
      onChange();
      return;
    }
    const left = deadline - Date.now();
    if (left <= 0) {
      onDeadline();
      return;
    }
    timer = setTimeout(tick, Math.min(left, poll));
  };
  // Not `unref()`ed: the wait is the only thing holding this process open,
  // and an unreferenced timer would let Node exit immediately instead.
  timer = setTimeout(tick, Math.min(delayMs, poll));
  return () => {
    cancelled = true;
    if (timer !== null) clearTimeout(timer);
  };
}

// --- a replaced connection -------------------------------------------------

/*
 * Two clients on one credential (ISSUE-553).
 *
 * WhatsApp closes a connection with 440 (`connectionReplaced`) when another
 * client logs in with the same credential. The sidecar used to reconnect
 * three seconds later like any transient close, so two clients knocked each
 * other off every few seconds for hours, each reopen a credential save. Every
 * local guard against a second client (the socket probe, the role's refusal)
 * is blind to a copy of the session directory on another machine, and 440 is
 * the only signal that reaches this one.
 *
 * So the sidecar yields. A single 440 waits `REPLACED_RECONNECT_MS` before
 * reconnecting. `REPLACED_LATCH_COUNT` of them inside `REPLACED_WINDOW_MS`
 * latch: the sidecar stops reconnecting, tells the daemon, and probes at most
 * `REPLACED_PROBE_DELAYS_MS.length` times on that schedule. A probe that meets
 * a 440 before `REPLACED_STABLE_MS` of open connection re-latches at once.
 * After the last failed probe the fault is permanent and a re-pair from Admin,
 * Connections is what brings the session back, as for a logged-out one.
 * Nothing is moved or deleted here.
 *
 * The run lives in `connection-replaced.json` beside `logout-backoff.json`,
 * so a supervisor restart neither resumes reconnecting nor earns a free
 * probe. It ends on a stable open, and on a `creds.json` stamp this process
 * did not write: a replaced or restored credential is a different session,
 * and the run was about the old one.
 */
const REPLACED_STATE_PATH =
  SESSION_DIR ? path.join(SESSION_DIR, 'connection-replaced.json') : '';
const REPLACED_LATCH_COUNT = 5;
const REPLACED_WINDOW_MS = 600_000;
const REPLACED_RECONNECT_MS = 30_000;
const REPLACED_PROBE_DELAYS_MS = [900_000, 3_600_000, 3_600_000];
const REPLACED_STABLE_MS = 300_000;
const TRANSIENT_RECONNECT_MS = 3000;
// So a long outage of any kind is not a login every three seconds (#1008).
const TRANSIENT_RECONNECT_MAX_MS = 300_000;

function transientReconnectDelayMs(count) {
  const n = Number.isFinite(count) && count >= 1 ? Math.floor(count) : 1;
  return Math.min(TRANSIENT_RECONNECT_MS * 2 ** Math.min(n - 1, 20), TRANSIENT_RECONNECT_MAX_MS);
}

/*
 * The WhatsApp Web version a socket advertises.
 *
 * Baileys ships a version constant, and WhatsApp closes every handshake
 * advertising one it has retired with 405. On 2026-12-01 that happened to
 * 7.0.0-rc14's, and the sidecar reconnected every three seconds for a day.
 * So the version is read from WhatsApp Web itself (`fetchLatestWaWebVersion`,
 * which never throws) before a socket opens, kept for `WA_VERSION_MAX_AGE_MS`,
 * and read again after a 405. A read that fails leaves the last good version,
 * or the library's own when there is none.
 */
const WA_VERSION_MAX_AGE_MS = 6 * 3_600_000;
const WA_VERSION_READ_TIMEOUT_MS = 10_000;
const CLIENT_REFUSED_STATUS = 405;
const CLIENT_REFUSED_BASE_MS = 30_000;
const CLIENT_REFUSED_MAX_MS = 900_000;

function clientRefusedDelayMs(count) {
  const n = Number.isFinite(count) && count >= 1 ? Math.floor(count) : 1;
  return Math.min(CLIENT_REFUSED_BASE_MS * 2 ** Math.min(n - 1, 20), CLIENT_REFUSED_MAX_MS);
}

function usableWaVersion(version) {
  return Array.isArray(version) && version.length === 3 &&
    version.every((part) => Number.isSafeInteger(part) && part >= 0);
}

// Add a replacement at `nowMs` to the recent ones, drop those outside the
// window, and say whether the run has reached the latch.
function recordReplacement(times, nowMs) {
  const recent = (Array.isArray(times) ? times : [])
    .filter((t) => Number.isFinite(t) && nowMs - t < REPLACED_WINDOW_MS);
  recent.push(nowMs);
  return {
    times: recent,
    count: recent.length,
    latched: recent.length >= REPLACED_LATCH_COUNT,
  };
}

/*
 * Read the run out of the file's text, or `null`. Never raises.
 *
 * Anything unreadable is no run, which errs toward reconnecting: the cost of
 * a wrong `null` is at most five more replaced connections before the next
 * latch, and the cost of a wrong hold is a working session kept down.
 */
function parseReplacedState(text) {
  let parsed;
  try {
    parsed = JSON.parse(text);
  } catch (err) {
    return null;
  }
  if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) return null;
  const count = (value) => {
    const n = Number(value);
    return Number.isFinite(n) && n > 0 ? Math.floor(n) : 0;
  };
  const announced = count(parsed.announced);
  return {
    times: Array.isArray(parsed.times)
      ? parsed.times.filter((t) => Number.isFinite(t))
      : [],
    total: count(parsed.total),
    latched_at: Number.isFinite(parsed.latched_at) ? parsed.latched_at : null,
    probes: count(parsed.probes),
    next_probe_at: Number.isFinite(parsed.next_probe_at) ? parsed.next_probe_at : null,
    probe_opened_at: Number.isFinite(parsed.probe_opened_at) ? parsed.probe_opened_at : null,
    given_up: parsed.given_up === true,
    stamp: typeof parsed.stamp === 'string' ? parsed.stamp : '',
    announced: Math.min(announced, 2),
  };
}

function emptyReplacedState() {
  return {
    times: [], total: 0, latched_at: null, probes: 0, next_probe_at: null,
    probe_opened_at: null, given_up: false, stamp: '', announced: 0,
  };
}

// What the daemon should have alerted on: 2 once the sidecar has given up,
// 1 while it is latched, 0 otherwise.
function replacedLevel(state) {
  if (!state) return 0;
  if (state.given_up) return 2;
  return state.latched_at !== null ? 1 : 0;
}

// The delay before probe `n` (1-based), or `null` when there is none left.
function replacedProbeDelayMs(n) {
  const k = Number(n);
  if (!Number.isInteger(k) || k < 1 || k > REPLACED_PROBE_DELAYS_MS.length) {
    return null;
  }
  return REPLACED_PROBE_DELAYS_MS[k - 1];
}

function readReplacedState() {
  if (!REPLACED_STATE_PATH) return null;
  try {
    return parseReplacedState(fs.readFileSync(REPLACED_STATE_PATH, 'utf8'));
  } catch (err) {
    if (err && err.code !== 'ENOENT') {
      log('warn', 'the replaced-connection run could not be read', {
        kind: err && err.code,
      });
    }
    return null;
  }
}

// Returns whether the run reached disk. A failed write keeps the in-memory
// run, so this process still behaves; a restart then starts the run afresh.
function writeReplacedState(state) {
  if (!REPLACED_STATE_PATH) return false;
  try {
    writeFileAtomic(REPLACED_STATE_PATH, JSON.stringify(state) + '\n');
    return true;
  } catch (err) {
    log('warn', 'the replaced-connection run could not be recorded', {
      kind: err && err.code,
    });
    return false;
  }
}

function clearReplacedState() {
  if (!REPLACED_STATE_PATH) return;
  try {
    fs.unlinkSync(REPLACED_STATE_PATH);
  } catch (err) {
    if (err && err.code !== 'ENOENT') {
      log('warn', 'the replaced-connection run could not be cleared', {
        kind: err && err.code,
      });
    }
  }
}

// --- the auth state --------------------------------------------------------

/*
 * The paired credential and its Signal keys, written so that a stop at any
 * instant leaves either the old file or the new one (ISSUE-554).
 *
 * Baileys' `useMultiFileAuthState` writes each file with `writeFile` in
 * place, which truncates and then writes. `creds.json` is rewritten on every
 * connection open, so a process stopped between the two left a 0-byte file,
 * and the library reads an unparseable file as no credential at all: a fresh,
 * unregistered one, a QR, and a session that is simply gone. Observed once,
 * 7ms after an open, during a replaced-connection loop that was opening every
 * few seconds.
 *
 * This is that function's logic with the one change it needs: every write
 * goes to a temp file in the same directory, is fsynced, and is renamed over
 * the target, and the directory is fsynced after. The file names are
 * Baileys' own (`authFileName`), so a directory written by the library reads
 * back unchanged. Writes are synchronous, which is what makes the library's
 * per-file mutex unnecessary: nothing can interleave inside one.
 *
 * The three library helpers it needs are passed in rather than imported, so
 * the default suite can drive it with no `node_modules` present.
 */
const AUTH_TEMP_PREFIX = '.istota-tmp-';
const CREDS_FILE = 'creds.json';
const CREDS_BACKUP_FILE = 'creds.json.bak';
// Key types never written to disk. Baileys 7.2 stores one `message-secret` per
// message and never expires it. Only poll votes and encrypted edits read them,
// which this surface ignores, and Baileys keeps the recent ones in memory.
const UNSTORED_KEY_TYPES = new Set(['message-secret']);

function authFileName(file) {
  return String(file).replace(/\//g, '__').replace(/:/g, '-');
}

/*
 * Write `text` to `target` so that no reader ever sees a partial file.
 *
 * `O_EXCL` with `O_NOFOLLOW` on the temp name, so the create cannot land on
 * something planted there, and `rename(2)` replaces a symlink at `target`
 * rather than writing through it. 0600 at creation, whatever the umask. A
 * failure before the rename removes the temp file and raises; the target is
 * untouched. The directory fsync is what makes the rename itself survive a
 * power loss, and its failure is logged rather than raised because by then
 * the new contents are already in place.
 *
 * `durable: false` keeps the temp-and-rename and skips both fsyncs. The
 * Signal keys take it: Baileys writes 812 pre-keys in one batch at pairing,
 * and two synchronous fsyncs each would hold the event loop, and with it the
 * WhatsApp socket, for seconds. The rename alone is what protects a key file
 * from a process stopped mid-write, which is the failure that was observed;
 * `creds.json` and its backup keep the full sync, since losing either is
 * losing the session.
 */
function writeFileAtomic(target, text, options) {
  const durable = !options || options.durable !== false;
  const dir = path.dirname(target);
  const temp = path.join(
    dir,
    `${AUTH_TEMP_PREFIX}${path.basename(target)}.${crypto.randomBytes(6).toString('hex')}`,
  );
  const flags =
    fs.constants.O_WRONLY | fs.constants.O_CREAT | fs.constants.O_EXCL |
    (fs.constants.O_NOFOLLOW || 0);
  const fd = fs.openSync(temp, flags, 0o600);
  try {
    fs.writeFileSync(fd, text);
    if (durable) fs.fsyncSync(fd);
  } catch (err) {
    try { fs.closeSync(fd); } catch (ignored) {}
    try { fs.unlinkSync(temp); } catch (ignored) {}
    throw err;
  }
  fs.closeSync(fd);
  try {
    fs.renameSync(temp, target);
  } catch (err) {
    try { fs.unlinkSync(temp); } catch (ignored) {}
    throw err;
  }
  if (!durable) return;
  try {
    const dirFd = fs.openSync(dir, 'r');
    try { fs.fsyncSync(dirFd); } finally { fs.closeSync(dirFd); }
  } catch (err) {
    log('warn', 'the session directory could not be synced', { kind: err && err.code });
  }
}

/*
 * Read one stored credential. `absent`, `unreadable` or `ok`, never a raise.
 *
 * `unreadable` covers empty, whitespace, truncated JSON and a value that is
 * not an object, which are the shapes an interrupted write or a full disk
 * leaves. It is kept apart from `absent` because the two mean opposite
 * things: no file is a session that has never paired, and a broken one is a
 * session that did and was lost.
 */
function readStoredJson(file, reviver) {
  let text;
  try {
    text = fs.readFileSync(file, 'utf8');
  } catch (err) {
    if (err && err.code === 'ENOENT') return { status: 'absent' };
    return { status: 'unreadable', kind: (err && err.code) || 'read_failed' };
  }
  try {
    return { status: 'ok', value: JSON.parse(text, reviver) };
  } catch (err) {
    return { status: 'unreadable', kind: text.trim() ? 'unparseable' : 'empty' };
  }
}

function readStoredCreds(file, reviver) {
  const stored = readStoredJson(file, reviver);
  if (stored.status !== 'ok') return stored;
  const value = stored.value;
  if (!value || typeof value !== 'object' || Array.isArray(value)) {
    return { status: 'unreadable', kind: 'not_an_object' };
  }
  return stored;
}

// Temp files a killed writer left behind. They hold a half-written copy of a
// full-account credential and are never read, so they go at load.
function sweepAuthTempFiles(folder) {
  let names = [];
  try {
    names = fs.readdirSync(folder);
  } catch (err) {
    return;
  }
  for (const name of names) {
    if (!name.startsWith(AUTH_TEMP_PREFIX)) continue;
    try {
      fs.unlinkSync(path.join(folder, name));
    } catch (err) {
      log('warn', 'a stray auth temp file could not be removed', { kind: err && err.code });
    }
  }
}

/*
 * What the stored credential is, read before anything is opened: `absent`,
 * `ok`, `backup` (the main file is broken and the backup is usable) or
 * `unreadable` (broken, and no usable backup), with `kind` saying how the
 * main file failed — an errno for a read that failed, or `empty`,
 * `unparseable`, `not_an_object`. Plain `JSON.parse`, so it needs no
 * library: the reviver only turns encoded Buffers back into Buffers, and a
 * file that parses without it parses with it.
 */
function storedCredentialVerdict(folder) {
  if (!folder) return { verdict: 'absent' };
  const main = readStoredCreds(path.join(folder, CREDS_FILE));
  if (main.status === 'ok') return { verdict: 'ok' };
  if (main.status === 'absent') return { verdict: 'absent' };
  const backup = readStoredCreds(path.join(folder, CREDS_BACKUP_FILE));
  return {
    verdict: backup.status === 'ok' ? 'backup' : 'unreadable',
    kind: main.kind,
  };
}

// How long a process holding an unreadable credential waits before exiting.
// It opens nothing while it waits, so the wait costs no login; it bounds how
// long a repaired directory goes unnoticed if the credential watch misses it.
const CREDENTIAL_UNREADABLE_WAIT_MS = 3_600_000;

/*
 * Baileys' `useMultiFileAuthState`, with atomic writes and a backup.
 *
 * `source` says where the credential came from: `main`, `backup`, `fresh`
 * (nothing on disk, a first pairing) or `unreadable` (a credential that
 * existed and cannot be read, with no usable backup). The backup is written
 * after every save, so it is the last credential that saved successfully;
 * it is read when `creds.json` is broken, and restored over it at
 * once so the daemon's `session_is_registered` reads what the sidecar is
 * acting on.
 */
async function useAtomicAuthState(folder, lib) {
  const { initAuthCreds, BufferJSON, proto } = lib || {};
  // Refused rather than degraded: without the library's replacer and reviver
  // the Buffers in a credential are written in a form nothing revives, which
  // corrupts the session quietly instead of failing.
  if (
    typeof initAuthCreds !== 'function' ||
    !BufferJSON || typeof BufferJSON.replacer !== 'function' ||
    typeof BufferJSON.reviver !== 'function' ||
    !proto || !proto.Message || !proto.Message.AppStateSyncKeyData
  ) {
    throw new Error('the Baileys auth helpers are missing');
  }
  const replacer = BufferJSON.replacer;
  const reviver = BufferJSON.reviver;

  let info = null;
  try {
    info = fs.statSync(folder);
  } catch (err) {
    info = null;
  }
  if (info && !info.isDirectory()) {
    throw new Error('the session path is not a directory');
  }
  if (!info) fs.mkdirSync(folder, { recursive: true, mode: 0o700 });
  sweepAuthTempFiles(folder);

  const fileFor = (name) => path.join(folder, authFileName(name));
  const writeData = (value, name, options) => {
    writeFileAtomic(fileFor(name), JSON.stringify(value, replacer), options);
  };
  const readData = (name) => {
    // Whatever the file parses to, as the library did: a key's value is not
    // always an object.
    const stored = readStoredJson(fileFor(name), reviver);
    return stored.status === 'ok' ? stored.value : null;
  };
  const removeData = (name) => {
    try {
      fs.unlinkSync(fileFor(name));
    } catch (err) {
      // Absent is the goal.
    }
  };

  const main = readStoredCreds(fileFor(CREDS_FILE), reviver);
  let creds;
  let source;
  if (main.status === 'ok') {
    creds = main.value;
    source = 'main';
  } else if (main.status === 'absent') {
    // Not the backup. The writer never leaves `creds.json` missing once it
    // has written one, so an absent file beside a backup is somebody's
    // deliberate removal, and restoring the credential they removed would
    // undo it.
    creds = initAuthCreds();
    source = 'fresh';
  } else {
    const backup = readStoredCreds(fileFor(CREDS_BACKUP_FILE), reviver);
    if (backup.status === 'ok') {
      creds = backup.value;
      source = 'backup';
      log('warn', 'creds.json is unreadable; starting from creds.json.bak', {
        main: main.status,
      });
      try {
        writeData(creds, CREDS_FILE);
      } catch (err) {
        log('warn', 'creds.json could not be restored from the backup', {
          kind: err && err.code,
        });
      }
    } else {
      log('error', 'creds.json is unreadable and there is no usable backup', {
        backup: backup.status,
      });
      creds = initAuthCreds();
      source = 'unreadable';
    }
  }

  return {
    source,
    state: {
      creds,
      keys: {
        get: async (type, ids) => {
          const data = {};
          for (const id of ids) {
            let value = readData(`${type}-${id}.json`);
            if (type === 'app-state-sync-key' && value) {
              value = proto.Message.AppStateSyncKeyData.fromObject(value);
            }
            data[id] = value;
          }
          return data;
        },
        set: async (data) => {
          for (const category of Object.keys(data)) {
            if (UNSTORED_KEY_TYPES.has(category)) continue;
            for (const id of Object.keys(data[category])) {
              const value = data[category][id];
              const name = `${category}-${id}.json`;
              if (value) writeData(value, name, { durable: false });
              else removeData(name);
            }
          }
        },
      },
    },
    saveCreds: async () => {
      writeData(creds, CREDS_FILE);
      // Second, so a stop between the two leaves a new main and an old
      // backup, both readable.
      writeData(creds, CREDS_BACKUP_FILE);
    },
  };
}

class Session {
  constructor(link) {
    this.link = link;
    this.sock = null;
    this.stopping = false;
    this.startFailures = 0;
    this.starting = false;
    // Whether WhatsApp is connected *now*, as distinct from whether the
    // daemon has been told. `ready` used to be sent on the `open` transition
    // alone, so a daemon restart — or any link blip — left the bridge
    // reporting `connected` and never `ready`, permanently, because no second
    // `open` fires for a session that never closed. `announceReady` is what
    // closes that, and it is why this flag exists rather than being derived
    // from `this.sock`, which is non-null for a socket that is reconnecting.
    this.open = false;
    // Whether WhatsApp has unlinked the device. Distinct from `stopping`,
    // which is also what a deliberate shutdown sets: the daemon link has to
    // keep reconnecting through a logout wait and must not through a
    // shutdown, and only one of the two states has a verdict to re-announce.
    this.loggedOut = false;
    // Whether the run behind the wait below reached disk. Carried on the
    // re-announced verdict as well as on the frame that first reported it,
    // because the daemon's latch is in memory: a scheduler that restarted
    // during the wait would otherwise re-learn the logout and not that the
    // backoff behind it is running on a guess.
    this.runUnrecorded = false;
    // Whether the stored credential is lost (ISSUE-552). Like `loggedOut`, a
    // verdict to re-announce on every daemon-link reconnect, since the
    // daemon's latch is in memory.
    this.credentialUnreadable = false;
    // The replaced-connection run (ISSUE-553), mirrored to
    // `connection-replaced.json`, or `null` when there is none.
    this.replaced = null;
    // Whether the current connection attempt is a probe out of a latched run.
    this.probing = false;
    // The timer that ends a latched run once a probe has stayed open for
    // `REPLACED_STABLE_MS`, and the cancel handle of the hold's wait.
    this.stableTimer = null;
    // Set by a restore that resumes an open probe: what is left of its
    // stable window for the next open.
    this.stableRemainingMs = null;
    this.cancelReplacedWait = null;
    // Seams for the tests, which drive a whole run without real timers or a
    // real exit.
    this.watch = watchCredential;
    this.exit = (code) => process.exit(code);
    // The tail of the serialized inbound chain. See `onMessages`: a batch is
    // appended to it rather than handled where it arrives, so a photo's
    // download cannot be overtaken by the text message behind it.
    this.inbound = Promise.resolve();
    this.inboundDepth = 0;
    this.inboundDropped = 0;
    // Group JID → its LID-to-phone map from the last `groupMetadata` read.
    // Presence is also "this process has sent the group's roster", which is
    // what makes the first message of an unseen group fetch it first.
    this.groupRosters = new Map();
    // The last WhatsApp Web version read, `{version, atMs}`, and the run of
    // 405 closes since the last open.
    this.waVersion = null;
    this.clientRefusals = 0;
    // Transient closes since the last open, and when the first of them
    // happened. Monotonic: a guest clock stepped after a sleep would inflate
    // `down_ms` and alert the daemon at once (#1008).
    this.transientCloses = 0;
    this.downSince = null;
    this.now = () => performance.now();
  }

  // How long the session has been down, for the frames that report it.
  downMs(nowMs) {
    if (this.downSince === null) return 0;
    return Math.max(0, Math.floor(nowMs - this.downSince));
  }

  async waVersionFor(baileys, nowMs) {
    const known = this.waVersion;
    if (known && nowMs - known.atMs < WA_VERSION_MAX_AGE_MS) return known.version;
    if (typeof baileys.fetchLatestWaWebVersion !== 'function') return undefined;
    let answer = null;
    try {
      answer = await baileys.fetchLatestWaWebVersion({
        signal: AbortSignal.timeout(WA_VERSION_READ_TIMEOUT_MS),
      });
    } catch (err) {
      answer = null;
    }
    // `isLatest: false` is the library handing back its own constant.
    if (answer && answer.isLatest === true && usableWaVersion(answer.version)) {
      this.waVersion = { version: answer.version, atMs: nowMs };
      log('info', 'read the WhatsApp Web version', { version: answer.version.join('.') });
      return answer.version;
    }
    log('warn', 'could not read the WhatsApp Web version', {
      using: known ? known.version.join('.') : 'library default',
    });
    return known ? known.version : undefined;
  }

  // Whether this process is holding a verdict the daemon must be told on
  // every reconnect: a logged-out device, an unreadable credential, or a
  // latched or abandoned replaced connection. The daemon link keeps
  // reconnecting for these and not for a deliberate shutdown.
  holdsVerdict() {
    return this.loggedOut || this.credentialUnreadable || replacedLevel(this.replaced) > 0;
  }

  announceReady() {
    if (this.credentialUnreadable) {
      this.link.send(MSG_FATAL, {
        reason: FATAL_CREDENTIAL_UNREADABLE, permanent: true,
      });
      return;
    }
    if (this.loggedOut) {
      // **The verdict, not the readiness.** The daemon's permanent-fatal
      // latch is in memory and is set only by this frame, so a scheduler that
      // restarted during the wait has none — and with the wait now lasting up
      // to an hour rather than 500ms, `doctor` and the admin alert would
      // report "no sidecar connected" instead of "logged out, re-pair" for
      // all of it. Re-sending is what keeps the reason on the daemon's side
      // for as long as this process is the thing holding the session.
      this.link.send(MSG_FATAL, {
        reason: FATAL_LOGGED_OUT,
        permanent: true,
        run_unrecorded: this.runUnrecorded,
      });
      return;
    }
    if (!this.open && replacedLevel(this.replaced) > 0) {
      this.sendReplaced();
      return;
    }
    if (this.open) {
      this.link.send(MSG_READY, {});
      return;
    }
    // A run of closes in progress: a daemon that restarted during it would
    // otherwise hear nothing until the session opened again.
    if (this.downSince !== null && !this.stopping) {
      this.link.send(MSG_FATAL, {
        reason: this.clientRefusals > 0 ? FATAL_CLIENT_REFUSED : FATAL_DISCONNECTED,
        permanent: false,
        down_ms: this.downMs(this.now()),
      });
    }
  }

  /*
   * Tell the daemon where the replaced-connection run stands.
   *
   * `announce` asks the daemon to raise an alert, and is set only for a level
   * the run has not yet announced: 1 when it latches, 2 when it gives up. The
   * level is persisted once the frame is written, so a scheduler restart
   * (which re-reads the verdict through `announceReady`) or a sidecar restart
   * does not page anybody twice for one outage. The bridge alerts on
   * `announce` alone, never on the frame's arrival.
   */
  sendReplaced() {
    const state = this.replaced;
    if (!state || !this.link.greeted) return;
    const level = replacedLevel(state);
    const announce = level > state.announced ? level : 0;
    const sent = this.link.send(MSG_FATAL, {
      reason: FATAL_CONNECTION_REPLACED,
      permanent: state.given_up,
      replacements: state.total,
      latched: level > 0,
      announce: announce,
    });
    if (sent && announce) {
      state.announced = announce;
      writeReplacedState(state);
    }
  }

  async start() {
    // Two `connection: close` events before the reconnect timer fires would
    // otherwise schedule two `start()`s, and two live sockets both write
    // `SESSION_DIR` through `creds.update` — the auth-state corruption the
    // pair command refuses a whole running daemon to avoid, reached from
    // inside one process. The `mine()` guard below handles a *late* event
    // from an orphan; this handles the overlap.
    if (this.starting || this.stopping) return;
    this.starting = true;
    try {
      await this.open_();
    } finally {
      this.starting = false;
    }
  }

  async open_() {
    // **Before the library is loaded or anything is opened.** The library
    // would read the broken file as no credential and offer a QR, and its
    // first save would rename a fresh credential over the evidence.
    const stored = storedCredentialVerdict(SESSION_DIR);
    if (stored.verdict === 'unreadable') {
      this.refuseUnreadableCredential(stored.kind);
      return;
    }
    const baileys = await loadBaileys();
    const auth = await useAtomicAuthState(SESSION_DIR, baileys);
    if (auth.source === 'unreadable') {
      // The file broke between the check above and the read. Same answer.
      this.refuseUnreadableCredential('changed_during_load');
      return;
    }
    const { state, saveCreds } = auth;
    const version = await this.waVersionFor(baileys, Date.now());
    if (this.stopping) return;
    const logger = silentLogger();
    const sock = baileys.makeWASocket({
      ...(version ? { version } : {}),
      // **Not `auth: state` directly.** The auth state reads each
      // Signal key back off the disk on demand, so a key written and then
      // immediately read again can miss — and a session that reads as absent
      // is a session Baileys re-establishes with a fresh PreKey handshake it
      // did not need, which is one of the ways the far side ends up unable to
      // decrypt. The wrapper is Baileys' own answer to that race and is what
      // its README passes.
      auth: {
        creds: state.creds,
        keys: baileys.makeCacheableSignalKeyStore(state.keys, logger),
      },
      // Off, and this is the point of rule 1 rather than a preference:
      // Baileys' default logger writes JIDs and message content to stdout.
      printQRInTerminal: false,
      logger,
      // Answering a retry receipt. Without this Baileys has the protocol and
      // not the body, so it relays nothing and the recipient waits for ever.
      getMessage: async (key) => {
        const found = recallSent(key && key.id);
        log('info', 'a recipient asked for a message again', {
          served: Boolean(found),
        });
        return found;
      },
      // The daemon composes and bounds its own bodies; nothing here should
      // mark a conversation read on the account's behalf.
      markOnlineOnConnect: false,
    });
    this.sock = sock;
    this.keys = state.keys;

    // Every handler is bound to the socket that installed it and bails once
    // that is no longer the live one. A closed socket can still deliver a
    // queued event, and an orphan's `connection: close` scheduling a second
    // reconnect is how one process ends up holding two Baileys clients
    // against one auth state — the corruption `istota whatsapp pair` refuses
    // a whole running daemon to avoid.
    const mine = () => this.sock === sock;

    // Guarded like its three siblings, which it was not. Two reasons, and the
    // second is new: an orphan socket writing the auth state is the same
    // two-writers hazard `mine()` exists for, and after a logout `this.sock`
    // is nulled — so this guard is what stops a late save from moving
    // `creds.json` under a wait that fingerprints it to notice a re-pair.
    sock.ev.on('creds.update', () => {
      if (mine()) {
        saveCreds()
          .then(() => this.refreshReplacedStamp())
          .catch((err) => this.onSaveFailed(err));
      }
    });
    sock.ev.on('connection.update', (update) => {
      if (mine()) this.onConnection(update, baileys);
    });
    sock.ev.on('messages.upsert', (event) => {
      if (mine()) this.onMessages(event);
    });
    sock.ev.on('messages.update', (updates) => {
      if (mine()) this.onReceipts(updates);
    });
    // Baileys refreshes its session on this notice and tells nobody (#1384),
    // so it is read off the raw stanza. Chained, to stay ahead of the first
    // message the changed phone sends.
    sock.ws.on('CB:notification', (node) => {
      if (!mine()) return;
      const notice = identityNotice(node, this.botIds(), Date.now());
      if (notice) this.chainInbound(() => this.onIdentityNotice(notice));
    });
    // Group membership (multiplayer D6), on the serialized inbound chain so
    // a roster lands in order with the messages around it.
    sock.ev.on('group-participants.update', (event) => {
      if (mine()) this.chainInbound(() => this.onGroupParticipants(event));
    });
    sock.ev.on('groups.upsert', (groups) => {
      if (!mine() || !Array.isArray(groups)) return;
      for (const meta of groups) {
        if (meta && isGroupJid(meta.id)) {
          // A group created with the bot in it arrives here and not as an
          // `add`, so its creator is who added the bot.
          const addedBy = meta.author || meta.owner || '';
          this.chainInbound(() => this.sendGroupRoster(meta.id, { metadata: meta, addedBy }));
        }
      }
    });
  }

  /*
   * Report a lost credential and hold, opening nothing (ISSUE-552).
   *
   * Permanent, so the daemon latches it, refuses every send definitely and
   * alerts once, through the path an unlinked device already takes; the
   * remedy is the same `istota whatsapp pair --reset`, which moves the
   * damaged directory aside rather than deleting it. Sent here only on a
   * link that has already said `hello`: on a cold start this runs before the
   * link connects, and a frame written ahead of `hello` gets the connection
   * refused. `announceReady` sends it on every connect instead.
   *
   * `kind` is logged because "cannot be read" covers a permission or type
   * error as well as a lost file, and the fix for those is a `chown`.
   *
   * Then it waits rather than exiting, so a supervisor does not restart it
   * every thirty seconds into the same answer. The wait watches `creds.json`
   * as the logged-out one does, so a re-pair or a restore ends it early.
   */
  refuseUnreadableCredential(kind) {
    if (this.credentialUnreadable) return;
    this.credentialUnreadable = true;
    // Outranks a replaced-connection run (ISSUE-553): a mode or owner change
    // moves no stamp, so the run would otherwise survive, spend its probes
    // on refusals and give up for the wrong cause.
    this.endReplacedRun('the stored credential cannot be read');
    this.stopping = true;
    this.sock = null;
    log('error', 'creds.json cannot be read and there is no usable backup; '
      + 'nothing will be opened until it is repaired or re-paired', {
      kind: kind || 'unknown',
    });
    if (this.link.greeted) {
      this.link.send(MSG_FATAL, {
        reason: FATAL_CREDENTIAL_UNREADABLE, permanent: true,
      });
    }
    scheduleLogoutExit(CREDENTIAL_UNREADABLE_WAIT_MS, () => process.exit(1));
  }

  // A save that failed leaves the previous `creds.json` in place, which is
  // the point of writing it atomically; the next `creds.update` tries again.
  // Caught because an unhandled rejection ends a Node process.
  onSaveFailed(err) {
    log('warn', 'the credential could not be saved', { kind: err && err.code });
  }

  onConnection(update, baileys) {
    const { connection, lastDisconnect, qr } = update;
    if (qr) {
      // The pairing credential. It crosses the socket and is written nowhere
      // else — not to the log, not to stdout.
      this.link.send(MSG_QR, { qr });
    }
    if (connection === 'open') {
      log('info', 'the WhatsApp session is open');
      // A session that opened is evidence the credential is usable, so the
      // run of construction failures below starts again from zero — and so
      // does the recorded run of logouts, for the same reason one level out.
      this.startFailures = 0;
      this.clientRefusals = 0;
      this.transientCloses = 0;
      this.downSince = null;
      clearLogoutState();
      this.open = true;
      this.link.send(MSG_READY, {});
      this.armStableTimer();
      return;
    }
    // **Below the guard, not above it.** `connection.update` is a partial:
    // it fires with no `connection` key at all for a QR rotation and for
    // `receivedPendingNotifications` after the session opens. Clearing the
    // flag there marks a live session closed, so the next daemon-link
    // reconnect finds it false, announces nothing, and the bridge reports
    // connected-and-never-ready — the state this flag exists to prevent,
    // reached by another route.
    if (connection !== 'close') return;
    this.open = false;
    if (this.downSince === null) this.downSince = this.now();
    this.cancelStableTimer();

    const status =
      lastDisconnect &&
      lastDisconnect.error &&
      lastDisconnect.error.output &&
      lastDisconnect.error.output.statusCode;
    const loggedOut = status === baileys.DisconnectReason.loggedOut;
    log('warn', 'the WhatsApp session closed', { status: status ?? 'unknown' });
    if (loggedOut) {
      // **One-shot.** `if (this.stopping) return;` sits below this branch, so
      // it does not guard it, and `mine()` still passes for the socket that
      // has just closed — so a repeated close carrying the same status would
      // re-enter. That was harmless when the branch was one `setTimeout`, and
      // is not now that it writes a persisted count: one duplicate event
      // would cost a rung, permanently advancing the ladder on the evidence
      // of a single unlink, which is the direction this whole mechanism must
      // not fail in.
      if (this.loggedOut) return;
      this.loggedOut = true;
      // A probe meeting a 401 is an unlinked device, not the other client,
      // and the unlink's remedy is the one that works (ISSUE-553).
      this.endReplacedRun('the device was logged out');
      // Permanent: the credential on disk names a device WhatsApp has
      // unlinked, and reconnecting with it will be refused for ever. The
      // daemon latches this, refuses every send definitely and alerts.
      this.link.send(MSG_FATAL, { reason: FATAL_LOGGED_OUT, permanent: true });
      // **And then it exits.** Staying alive leaves a process holding the
      // session directory with a dead socket, reporting `connected` and not
      // `ready` — and after a re-pair it never re-runs `start()`, so it is
      // useless until somebody restarts it by hand. Exiting is also what the
      // bridge's own supervisor docstring assumes on the external-unit shape:
      // systemd restarts the unit, it reconnects, and its `ready` clears the
      // latch.
      this.stopping = true;
      // **Dropped, not merely stopped.** `send`'s `connected()` guard is
      // the only thing that answers a send with a definite `not_connected`;
      // with the socket left in place a send reaches `sendMessage` on a dead
      // one and settles the ledger `unknown`, the one state an operator
      // cannot resolve. The daemon's own latch should stop a send ever
      // arriving, but that window was 500ms and is now up to an hour, so it
      // should not be the only thing standing there. Nulling also makes
      // `mine()` false for every handler this socket installed, which is what
      // stops a late `creds.update` writing the credential the wait below
      // fingerprints.
      this.sock = null;
      // Recorded *before* the wait, not after it: a `systemctl restart` or a
      // SIGTERM partway through a half-hour one must not lose the increment,
      // or an operator's own intervention resets the ladder to its first rung
      // and the loop is unbounded again. The frame above has already gone, so
      // the daemon latches the fatal and alerts at the moment the session
      // died rather than at the end of the wait.
      const run = recordLogout();
      const delay = logoutWaitMs(run);
      // **The marker is reported, not just acted on** (ISSUE-501). The only
      // other signal this condition has is the `warn` line `recordLogout`
      // writes, and `log()` appends to `sidecar.log` *inside* the directory
      // that cannot be written — so on the most likely trigger it goes
      // nowhere at all. A second `fatal` rather than a field on the first,
      // because the first one's position is load-bearing: it has to leave
      // before any filesystem work, which on a hung mount could block for
      // ever. The healthy path sends exactly one frame as before, and the
      // daemon's once-per-outage alert has already fired on it, so this
      // updates `doctor`'s answer without paging anybody twice.
      this.runUnrecorded = run.unrecorded === true;
      if (this.runUnrecorded) {
        this.link.send(MSG_FATAL, {
          reason: FATAL_LOGGED_OUT, permanent: true, run_unrecorded: true,
        });
      }
      log('warn', 'the device link ended; waiting before exiting', {
        run: run.count, wait_ms: delay, unrecorded: this.runUnrecorded,
      });
      scheduleLogoutExit(delay, () => process.exit(1));
      return;
    }
    if (this.stopping) return;
    if (status === baileys.DisconnectReason.connectionReplaced) {
      this.onReplaced(Date.now());
      return;
    }
    if (status === CLIENT_REFUSED_STATUS) {
      // Not transient: reconnecting on the same version is refused for ever.
      // The socket is dropped so a send in the wait is a definite
      // `not_connected`, and the version is read again on the next open.
      this.sock = null;
      this.waVersion = null;
      this.clientRefusals += 1;
      const delay = clientRefusedDelayMs(this.clientRefusals);
      log('warn', 'WhatsApp refused the client version', {
        refusals: this.clientRefusals, wait_ms: delay,
      });
      this.link.send(MSG_FATAL, {
        reason: FATAL_CLIENT_REFUSED, permanent: false,
        down_ms: this.downMs(this.now()),
      });
      setTimeout(() => {
        this.start().catch((err) => this.reportStartFailure(err));
      }, delay);
      return;
    }
    // Transient. Reconnecting is this process's job, not the daemon's: the
    // daemon's supervisor respawns a sidecar that *exits*, and exiting here
    // would throw away a live socket and a warm session for a blip. The
    // closed socket stays `this.sock` until `start()` replaces it, so its
    // late events still pass `mine()` and `botIds()` still names the paired
    // account; `connected()` is what refuses a send in the meantime
    // (ISSUE-1227).
    this.transientCloses += 1;
    const delay = transientReconnectDelayMs(this.transientCloses);
    this.link.send(MSG_FATAL, {
      reason: FATAL_DISCONNECTED, permanent: false,
      status: Number.isSafeInteger(status) ? status : 0,
      down_ms: this.downMs(this.now()),
    });
    setTimeout(() => {
      this.start().catch((err) => this.reportStartFailure(err));
    }, delay);
  }

  // --- a replaced connection (ISSUE-553) ---------------------------------

  /*
   * Another client took the connection. See `REPLACED_STATE_PATH`.
   *
   * The socket is dropped as the logged-out branch drops it, so a send in
   * the gap is answered `not_connected` definitely rather than reaching a
   * socket WhatsApp has closed, and a late event from it is ignored.
   */
  onReplaced(nowMs) {
    this.sock = null;
    const state = this.replaced || emptyReplacedState();
    this.replaced = state;
    const wasProbe = this.probing;
    this.probing = false;
    if (state.latched_at !== null) {
      // A probe met the other client again before the session held: the run
      // is still on, so re-latch without counting to five again.
      state.total += 1;
      state.stamp = credentialStamp();
      // Measured from this close. The time `probe` recorded is only for a
      // restart that lands mid-probe.
      state.next_probe_at = null;
      log('warn', 'a probe was replaced by the other client again', {
        probes: state.probes, probe: wasProbe,
      });
      this.holdOrGiveUp(nowMs);
      return;
    }
    const run = recordReplacement(state.times, nowMs);
    state.times = run.times;
    state.total = run.count;
    state.stamp = credentialStamp();
    if (!run.latched) {
      writeReplacedState(state);
      log('warn', 'another client replaced this WhatsApp connection', {
        replacements: run.count,
      });
      this.sendReplaced();
      setTimeout(() => {
        this.start().catch((err) => this.reportStartFailure(err));
      }, REPLACED_RECONNECT_MS);
      return;
    }
    state.latched_at = nowMs;
    state.probes = 0;
    log('error', 'another client keeps replacing this WhatsApp connection; '
      + 'no longer reconnecting', { replacements: run.count });
    this.holdOrGiveUp(nowMs);
  }

  /*
   * Hold until the next probe, or give up once the probes are spent.
   *
   * `stopping` is what keeps every other reconnect path (a transient close's
   * timer, a start failure's retry) from opening a connection during the
   * hold. The wait watches `creds.json` from the stamp this run recorded,
   * so a foreign change ends the process and the next start clears the run.
   */
  holdOrGiveUp(nowMs) {
    const state = this.replaced;
    this.stopping = true;
    this.sock = null;
    const delay = replacedProbeDelayMs(state.probes + 1);
    if (delay === null) {
      this.giveUp();
      return;
    }
    if (state.next_probe_at === null || state.next_probe_at < nowMs) {
      state.next_probe_at = nowMs + delay;
    }
    writeReplacedState(state);
    this.sendReplaced();
    this.waitThen(Math.max(0, state.next_probe_at - nowMs), () => this.probe());
  }

  giveUp() {
    const state = this.replaced;
    state.given_up = true;
    state.next_probe_at = null;
    this.stopping = true;
    this.sock = null;
    writeReplacedState(state);
    log('error', 'another client still holds this WhatsApp session after '
      + 'every probe; not reconnecting until it is re-paired', {
      probes: state.probes,
    });
    this.sendReplaced();
    this.waitThen(Infinity, () => {});
  }

  waitThen(delayMs, onDeadline) {
    if (this.cancelReplacedWait) this.cancelReplacedWait();
    this.cancelReplacedWait = this.watch(
      delayMs,
      onDeadline,
      () => {
        log('info', 'the credential changed during a replaced-connection '
          + 'hold; exiting so the next start reads it');
        this.exit(1);
      },
      undefined,
      this.replaced.stamp,
    );
  }

  /*
   * One attempt at the connection, out of a latched run.
   *
   * The probe is counted and the following probe's time recorded *before*
   * anything is opened, so a restart partway through spends the probe rather
   * than earning a free one. A 440 before the session has been open for
   * `REPLACED_STABLE_MS` re-latches through `onReplaced`.
   */
  probe() {
    const state = this.replaced;
    if (!state || state.given_up) return;
    this.cancelReplacedWait = null;
    state.probes += 1;
    const following = replacedProbeDelayMs(state.probes + 1);
    state.next_probe_at = following === null ? null : Date.now() + following;
    writeReplacedState(state);
    log('info', 'probing whether the other client has gone', {
      probe: state.probes,
    });
    this.probing = true;
    this.stopping = false;
    this.start().catch((err) => this.reportStartFailure(err));
  }

  armStableTimer() {
    this.cancelStableTimer();
    if (replacedLevel(this.replaced) === 0) return;
    // A restart during an open probe resumes the time it had left rather
    // than starting over; otherwise the full window, from this open.
    const wait = this.stableRemainingMs !== null
      ? this.stableRemainingMs : REPLACED_STABLE_MS;
    this.stableRemainingMs = null;
    this.replaced.probe_opened_at = Date.now() - (REPLACED_STABLE_MS - wait);
    writeReplacedState(this.replaced);
    this.stableTimer = setTimeout(() => {
      this.stableTimer = null;
      if (this.open) this.endReplacedRun('the session stayed open');
    }, wait);
  }

  cancelStableTimer() {
    if (this.stableTimer !== null) {
      clearTimeout(this.stableTimer);
      this.stableTimer = null;
    }
    if (this.replaced && this.replaced.probe_opened_at !== null) {
      this.replaced.probe_opened_at = null;
      writeReplacedState(this.replaced);
    }
  }

  endReplacedRun(why) {
    if (!this.replaced) return;
    log('info', 'the replaced-connection run is over', { why });
    this.replaced = null;
    this.probing = false;
    clearReplacedState();
  }

  // After our own save: the credential stamp moved because of this process,
  // so the run records it and only a change this process did not make ends
  // the run.
  refreshReplacedStamp() {
    if (!this.replaced) return;
    if (replacedLevel(this.replaced) === 0) {
      const now = Date.now();
      this.replaced.times = this.replaced.times.filter(
        (t) => now - t < REPLACED_WINDOW_MS,
      );
      if (!this.replaced.times.length) {
        this.endReplacedRun('the recent closes have aged out');
        return;
      }
    }
    this.replaced.stamp = credentialStamp();
    writeReplacedState(this.replaced);
  }

  /*
   * Pick up a run a previous process left on disk. Returns whether this
   * process is now holding rather than opening a connection.
   *
   * A stamp that differs from the one the run recorded means the credential
   * was replaced or restored by something other than this sidecar, and the
   * run ends. A latched run resumes its hold until the recorded probe time;
   * one whose probes are spent gives up, since the last probe's outcome is
   * unknown and a restart must not buy another. An unlatched run keeps its
   * recent closes, so a restart does not reset the count toward the latch.
   */
  restoreReplacedRun(nowMs) {
    const now = nowMs === undefined ? Date.now() : nowMs;
    const state = readReplacedState();
    if (!state) return false;
    // The credential's own verdict first: an unreadable one is reported by
    // `start()`, and a hold resumed ahead of it would hide it.
    if (storedCredentialVerdict(SESSION_DIR).verdict === 'unreadable') {
      clearReplacedState();
      return false;
    }
    if (state.stamp !== credentialStamp()) {
      log('info', 'the credential changed since the replaced-connection run '
        + 'was recorded; ending the run');
      clearReplacedState();
      return false;
    }
    this.replaced = state;
    if (state.given_up) {
      this.giveUp();
      return true;
    }
    if (state.latched_at !== null && state.probe_opened_at !== null) {
      // The previous process died with a probe open. That probe has not
      // failed: reconnect and give it the rest of its stable window, rather
      // than counting it spent. Past the window, it already held.
      const elapsed = now - state.probe_opened_at;
      if (elapsed >= REPLACED_STABLE_MS) {
        this.endReplacedRun('the probe had stayed open before the restart');
        return false;
      }
      this.probing = true;
      this.stableRemainingMs = REPLACED_STABLE_MS - Math.max(0, elapsed);
      return false;
    }
    if (state.latched_at !== null) {
      this.holdOrGiveUp(now);
      return true;
    }
    state.times = state.times.filter((t) => now - t < REPLACED_WINDOW_MS);
    if (!state.times.length) {
      this.endReplacedRun('the recent closes have aged out');
    }
    return false;
  }

  reportStartFailure(err) {
    if (this.stopping) return;
    // **A missing dependency tree is not an unlinked device.** `loadBaileys`
    // is lazy, so a checkout with node and no `npm ci` fails here — and
    // reporting that permanent pages every admin that "the device link ended"
    // on a deployment that has never paired. It exits instead, which the
    // daemon's supervisor reports as a sidecar that will not stay up.
    // Both spellings: `require` says `MODULE_NOT_FOUND` and the dynamic
    // `import()` in `loadBaileys` says `ERR_MODULE_NOT_FOUND`, so matching the
    // first alone left this branch unreachable once the library became ESM.
    if (err && (err.code === 'MODULE_NOT_FOUND' || err.code === 'ERR_MODULE_NOT_FOUND')) {
      log('error', 'the Baileys library is not installed', { kind: err.code });
      process.exit(3);
    }
    this.startFailures += 1;
    // One failure is a transient fault — a half-written auth file mid-
    // rotation, a blip inside the library — and calling that permanent
    // refuses every send and asks an operator to re-pair a session that is
    // fine. A *run* of them is the credential problem the state names.
    if (this.startFailures < MAX_START_FAILURES) {
      log('warn', 'the WhatsApp session could not be started; retrying', {
        kind: err && err.name, attempt: this.startFailures,
      });
      setTimeout(() => {
        this.start().catch((again) => this.reportStartFailure(again));
      }, START_RETRY_MS);
      return;
    }
    log('error', 'the WhatsApp session could not be started', {
      kind: err && err.name, attempts: this.startFailures,
    });
    if (this.probing && replacedLevel(this.replaced) > 0) {
      // A probe that cannot even start has not shown the other client is
      // gone, and a hold is what keeps the run on its schedule. Reporting
      // `bad_session` here left no hold and no timer (ISSUE-553).
      this.startFailures = 0;
      this.probing = false;
      this.replaced.next_probe_at = null;
      this.holdOrGiveUp(Date.now());
      return;
    }
    this.endReplacedRun('the session could not be started');
    this.link.send(MSG_FATAL, { reason: FATAL_BAD_SESSION, permanent: true });
  }

  /*
   * Hand a batch to the serialized inbound chain.
   *
   * **Serialized because fetching an image is an `await` and reading a text
   * message is not.** Handling batches concurrently would let a short text
   * message overtake the photo sent before it, which reorders a conversation
   * at the source — and the daemon's own inbound worker is serial precisely
   * because order within a conversation is meaning. Doing it here rather than
   * there is the only place it can be done: the daemon sees whatever order
   * the socket delivers.
   *
   * The `catch` is not tidiness. Without it one rejected batch becomes the
   * chain's tail and every later message is dropped for the life of the
   * process, silently, which is the whole-surface failure this file's filters
   * are written to avoid one message at a time.
   */
  onMessages(event) {
    if (!event || !Array.isArray(event.messages)) return;
    if (this.inboundDepth >= MAX_INBOUND_QUEUE) {
      this.inboundDropped += 1;
      log('warn', 'inbound batch dropped', {
        why: 'queue_full', dropped: this.inboundDropped,
      });
      return;
    }
    this.inboundDepth += 1;
    this.inbound = this.inbound
      .then(() => this.handleMessages(event))
      .catch((err) => {
        log('error', 'an inbound batch escaped', { kind: err && err.name });
      })
      // After the catch, so it runs on both paths: a depth that only
      // decremented on success would ratchet to the bound and stay there.
      .then(() => { this.inboundDepth -= 1; });
  }

  // Append work to the serialized inbound chain, under the same bound and
  // the same never-break-the-chain rule `onMessages` keeps.
  chainInbound(work) {
    if (this.inboundDepth >= MAX_INBOUND_QUEUE) {
      this.inboundDropped += 1;
      log('warn', 'inbound batch dropped', {
        why: 'queue_full', dropped: this.inboundDropped,
      });
      return;
    }
    this.inboundDepth += 1;
    this.inbound = this.inbound
      .then(work)
      .catch((err) => {
        log('error', 'an inbound batch escaped', { kind: err && err.name });
      })
      .then(() => { this.inboundDepth -= 1; });
  }

  async onIdentityNotice(notice) {
    let { jid } = notice;
    if (!jid) {
      try {
        jid = bareJid(await this.sock.signalRepository.lidMapping.getPNForLID(notice.lid));
      } catch (err) {
        jid = '';
      }
    }
    log('info', 'a contact changed their main phone', { number_known: Boolean(jid) });
    this.link.hold(MSG_IDENTITY_CHANGED, {
      jid: jid.endsWith(USER_JID_DOMAIN) ? jid : '',
      lid: notice.lid,
      timestamp: notice.timestamp,
    }, null, null, true);
  }

  // The LID this side has for a number whose message named none. Local only:
  // Baileys decrypts under the same mapping, so the key found by it is the
  // one that just signed.
  async knownLid(jid) {
    try {
      const lidMapping = this.sock.signalRepository.lidMapping;
      return (await lidMapping.getLIDForPN(jid, { useUSync: false })) || '';
    } catch (err) {
      return '';
    }
  }

  // The paired account's own JIDs, phone and LID, as Baileys reports them.
  botIds() {
    const user = this.sock && this.sock.user;
    if (!user) return [];
    return [user.id, user.lid].filter((value) => typeof value === 'string');
  }

  /*
   * Read a group's roster and send it to the daemon (D6).
   *
   * `metadata` is used as given when the event carried it; otherwise it is
   * fetched. `addedBy` names whoever added the bot, which is what makes them
   * the room's host. A fetch that fails sends nothing: a roster that is not
   * the group's would end the presence of everyone left out of it.
   */
  async sendGroupRoster(jid, { metadata = null, addedBy = '', botRemoved = false } = {}) {
    if (!isGroupJid(jid)) return;
    let participants = [];
    let complete = true;
    let subject = null;
    let adder = '';
    if (botRemoved) {
      this.groupRosters.delete(jid);
    } else {
      let meta = metadata;
      if (!meta || !Array.isArray(meta.participants)) {
        if (!this.sock) return;
        try {
          meta = await this.sock.groupMetadata(jid);
        } catch (err) {
          log('warn', 'a group roster could not be read', { kind: err && err.name });
          return;
        }
      }
      // A read roster names at least the bot. An empty one was not read, and
      // sent on it would tell the daemon that everyone left (#1367).
      if (!meta || !Array.isArray(meta.participants) || meta.participants.length === 0) {
        log('warn', 'a group roster came back empty');
        return;
      }
      participants = rosterParticipants(meta.participants, this.botIds());
      complete = rosterIsComplete(meta.participants);
      const lidToPn = new Map();
      for (const entry of participants) {
        if (entry.lid && entry.jid) lidToPn.set(bareJid(entry.lid), entry.jid);
      }
      this.groupRosters.set(jid, lidToPn);
      adder = typeof addedBy === 'string' ? addedBy : '';
      if (adder.endsWith(LID_JID_DOMAIN)) adder = lidToPn.get(bareJid(adder)) || '';
      if (!adder.endsWith(USER_JID_DOMAIN)) adder = '';
      subject = meta && typeof meta.subject === 'string' ? meta.subject.slice(0, 256) : null;
    }
    this.link.hold(MSG_GROUP_ROSTER, {
      group_jid: jid,
      subject,
      participants,
      complete,
      added_by: adder,
      bot_present: !botRemoved,
    }, null, () => {
      // Never reached the daemon: forget it, so the group's next message
      // fetches and sends the roster again.
      if (!botRemoved) this.groupRosters.delete(jid);
    });
  }

  async onGroupParticipants(event) {
    if (!event || !isGroupJid(event.id)) return;
    const ids = (Array.isArray(event.participants) ? event.participants : [])
      .map((entry) => (typeof entry === 'string'
        ? entry : entry && (entry.id || entry.phoneNumber)))
      .filter((value) => typeof value === 'string');
    const mine = new Set(this.botIds().map(bareJid).filter(Boolean));
    const botInvolved = ids.some((value) => mine.has(bareJid(value)));
    if (event.action === 'remove' && botInvolved) {
      await this.sendGroupRoster(event.id, { botRemoved: true });
      return;
    }
    await this.sendGroupRoster(event.id, {
      addedBy: event.action === 'add' && botInvolved ? event.author : '',
    });
  }

  // ISSUE-655: react to an inbound message instead of replying. Only one this
  // process still holds can be reacted to; a miss is a definite refusal, and
  // the daemon then replies.
  async react(payload) {
    const requestId = payload && payload.request_id;
    if (typeof requestId !== 'string' || !requestId) {
      log('warn', 'a reaction arrived with no request id');
      return;
    }
    if (!this.connected()) {
      this.answer(requestId, { ok: false, reason: 'not_connected', definite: true });
      return;
    }
    const content = reactionContent(
      recallInbound(payload.message_id, payload.to), payload.reaction,
    );
    if (!content) {
      this.answer(requestId, { ok: false, reason: 'rejected', definite: true });
      return;
    }
    try {
      const sent = await this.sock.sendMessage(payload.to, content);
      const id = sent && sent.key && sent.key.id;
      if (typeof id !== 'string' || !id) {
        // Possibly sent; the daemon replies as well, which costs a duplicate
        // acknowledgement rather than a missed one.
        this.answer(requestId, { ok: false, reason: 'internal', definite: false });
        return;
      }
      this.answer(requestId, { ok: true, message_id: id });
    } catch (err) {
      log('warn', 'a reaction failed', { kind: err && err.name });
      this.answer(requestId, { ok: false, reason: sendFailureReason(err), definite: false });
    }
  }

  /*
   * Fetch an earlier inbound message's file for a later turn that claims it
   * (ISSUE-658). Only a message this process still holds can be fetched,
   * from the same in-memory cache a quote and a reaction read, so nothing new
   * is kept: the message object already carries its media key, and
   * `downloadMedia`'s `reuploadRequest` covers a URL that has expired. A miss
   * answers `ok: false` and the daemon claims nothing.
   */
  async fetchMedia(payload) {
    const requestId = payload && payload.request_id;
    if (typeof requestId !== 'string' || !requestId) {
      log('warn', 'a media fetch arrived with no request id');
      return;
    }
    const reply = (fields) => this.link.send(
      MSG_MEDIA_RESULT, Object.assign({ request_id: requestId }, fields),
    );
    const original = recallInbound(payload.message_id, payload.chat);
    const part = original ? mediaPart(original) : null;
    if (!this.sock || !part) {
      reply({ ok: false });
      return;
    }
    const media = await this.downloadMedia(original);
    reply(Object.assign({ ok: true, message_type: part.kind }, media));
  }

  // D14: the daemon asks the bot to leave a group whose host left it.
  async leaveGroup(jid) {
    if (!isGroupJid(jid) || !this.sock) return;
    try {
      await this.sock.groupLeave(jid);
      log('info', 'left a group');
    } catch (err) {
      log('warn', 'leaving a group failed', { kind: err && err.name });
    }
  }

  async handleMessages(event) {
    // Both filters below drop a message and return nothing, so a surface that
    // is receiving and discarding everything is indistinguishable from one
    // receiving nothing at all — on either side of the socket. The arrival
    // itself is therefore recorded before any of them run.
    log('info', 'messages.upsert arrived', {
      count: event.messages.length, kind: event.type || 'none',
    });
    for (const message of event.messages) {
      // `fromMe` is our own send echoed back. Ingesting it would put the
      // bot's own answer into the user's task history as their next request.
      // Debug rather than info: this fires once per outbound message, for
      // ever, and it explains nothing a reader of this log wants explained.
      if (!message || !message.key) continue;
      if (message.key.fromMe) {
        log('debug', 'inbound dropped', { why: 'from_me' });
        continue;
      }
      const jid = chatAddress(message.key);
      if (!jid) {
        log('info', 'inbound dropped', {
          why: 'no_usable_address', domain: jidDomain(message.key.remoteJid),
        });
        continue;
      }
      if (!hasReadableContent(message)) {
        // Not a message yet. Baileys has already asked WhatsApp to resend it,
        // and the retry carries the same id — which is exactly why this must
        // not cross: the daemon would claim that id and refuse the retry.
        log('info', 'inbound withheld until it decrypts', {
          shape: messageShape(message),
          stub: message.messageStubType === undefined
            ? 'none' : String(message.messageStubType).slice(0, 40),
        });
        continue;
      }
      if (messageChange(message) === PROTOCOL_ONLY) {
        log('debug', 'inbound dropped', { why: 'protocol' });
        continue;
      }
      const group = isGroupJid(jid);
      const content = inboundContent(message);
      const { part, text } = content;
      if (content.messageType === 'unsupported') {
        log('info', 'inbound has no text this side can read', {
          shape: messageShape(message),
        });
      }
      const media = part ? await this.downloadMedia(message) : NO_MEDIA;
      // A group's roster goes ahead of its first message: that message needs
      // the room the roster registers.
      if (group && !this.groupRosters.has(jid)) await this.sendGroupRoster(jid);
      const sender = group
        ? groupSender(message.key, this.groupRosters.get(jid))
        : { jid: '', lid: chatLid(message.key) };
      // The `group` flag is read off the chat rather than inferred from the
      // JID's spelling on the daemon's side, which is why it is sent. A group
      // message names its sender beside the chat, and whether it mentions
      // the paired account.
      //
      // Media is typed by its kind (`image` or `audio`) whether or not the
      // fetch worked: a failed one carries `media_error` and the daemon
      // answers "that image (or voice message) could not be fetched", which
      // is a different and better answer from "that message type is not
      // supported yet".
      // ISSUE-666: held, not dropped, while the daemon link is down.
      const outcome = this.link.hold(MSG_INBOUND, {
        message_id: message.key.id,
        jid,
        username: message.pushName || null,
        message_type: content.messageType,
        text,
        callback_data: null,
        reply_to_message_id: quotedId(message),
        group,
        sender_jid: sender.jid,
        sender_lid: sender.lid,
        sender_key: await senderKeyFingerprint(
          this.keys, sender.lid || await this.knownLid(group ? sender.jid : jid),
        ),
        mentions_bot: group ? mentionsBot(message, this.botIds()) : false,
        mentions: group
          ? groupMentions(message, this.botIds(), this.groupRosters.get(jid))
          : [],
        timestamp: Number(message.messageTimestamp) || Math.floor(Date.now() / 1000),
        media_name: media.media_name,
        media_mime: media.media_mime,
        media_bytes: media.media_bytes,
        media_error: media.media_error,
        unsupported_kind: content.unsupportedKind,
      }, () => rememberInbound(jid, message));
      if (outcome === null) {
        log('warn', 'an inbound message reached nobody', {
          why: 'not_held', staged: Boolean(media.media_name),
        });
      }
    }
  }

  /*
   * Fetch one image or audio file onto disk and describe it, or say why not.
   *
   * **No media bytes cross the socket.** The frame names a file the daemon
   * can open; the daemon sniffs it, copies it into the sender's workspace and
   * unlinks the staged copy. This side downloads because it already holds the
   * decryption keys and nothing else does.
   *
   * Streamed rather than buffered, which is what makes the cap an abort:
   * `collectMediaChunk` refuses partway through and the stream is destroyed,
   * where `'buffer'` would hand back a file of any size already in memory.
   *
   * `reuploadRequest` is what lets WhatsApp re-serve media whose URL has
   * expired instead of the download simply failing — the spec's "expired
   * Baileys media" case landing on the happier branch where it can.
   *
   * Every failure is a key out of `MEDIA_ERRORS` and nothing more: a download
   * error carries the media URL, which carries the recipient's identifiers,
   * and a Boom error carries the whole request.
   */
  async downloadMedia(message) {
    const part = mediaPart(message);
    const failure = (raw) => {
      // The same guard `answer` puts in front of `SEND_REASONS`, and for the
      // same reason: a key outside the daemon's table renders as the generic
      // sentence for ever, so a typo at a call site below would cost the
      // diagnostic silently. This is the only producer of a `media_error`.
      const key = MEDIA_ERRORS.has(raw) ? raw : 'download_failed';
      log('warn', 'inbound media was not staged', { kind: part.kind, why: key });
      return {
        media_name: null, media_mime: null, media_bytes: 0, media_error: key,
      };
    };
    const mime = typeof part.node.mimetype === 'string' ? part.node.mimetype : null;
    const collector = newMediaCollector();
    let stream = null;
    // The connect, the `reuploadRequest` round trip and the body all sit
    // inside one deadline. An earlier shape armed the timer *after*
    // `downloadMediaMessage` resolved, which left the CDN connect and the
    // reupload — the two slowest things here, and the ones that hang —
    // bounded by nothing at all.
    const fetchAll = async () => {
      const baileys = await loadBaileys();
      stream = await baileys.downloadMediaMessage(
        message,
        'stream',
        {},
        {
          logger: silentLogger(),
          // Wrapped rather than passed as a bare property reference: a method
          // read off the socket is called by Baileys with no receiver. The
          // wrapper is correct whether or not the library happens to close
          // over its own state, and `undefined` is what its own guard expects
          // when there is no socket — after a logout `this.sock` is null.
          reuploadRequest: this.sock
            ? (media) => this.sock.updateMediaMessage(media)
            : undefined,
        },
      );
      await new Promise((resolve, reject) => {
        const settle = (err) => { if (err) reject(err); else resolve(); };
        stream.on('data', (chunk) => {
          if (!collectMediaChunk(collector, chunk)) settle(null);
        });
        stream.on('end', () => settle(null));
        stream.on('error', (err) => settle(err));
      });
    };
    let deadline = null;
    try {
      // Bounded, because the inbound chain is serial: a hung fetch holds
      // every message behind it, which is a surface gone quiet rather than
      // one message lost. Racing releases the chain; it cannot cancel a fetch
      // already inside the library, so `destroy` below is what stops the
      // bytes still arriving.
      await Promise.race([
        fetchAll(),
        new Promise((resolve, reject) => {
          deadline = setTimeout(
            () => reject(new Error('media download timed out')),
            MEDIA_DOWNLOAD_TIMEOUT_MS,
          );
        }),
      ]);
    } catch (err) {
      return failure('download_failed');
    } finally {
      clearTimeout(deadline);
      // Whether the cap fired, the deadline did, or the stream ended: the
      // reader is detached either way and a stream abandoned mid-body would
      // otherwise keep its socket.
      try { if (stream && stream.destroy) stream.destroy(); } catch (err) {}
    }
    if (collector.overCap) return failure('over_the_cap');
    // A fetch that yielded nothing is a failure rather than a zero-byte
    // image: staging one costs a file the daemon sniffs, refuses and sweeps,
    // and reports success on the frame while doing it.
    if (collector.received === 0) return failure('download_failed');
    const name = stagedMediaName(mediaExtension(mime));
    try {
      writeStaged(name, Buffer.concat(collector.chunks));
    } catch (err) {
      return failure('write_failed');
    }
    log('info', 'inbound media staged', {
      kind: part.kind, file: name, bytes: collector.received,
    });
    return {
      media_name: name,
      media_mime: mime,
      media_bytes: collector.received,
      media_error: null,
    };
  }

  onReceipts(updates) {
    if (!Array.isArray(updates)) return;
    for (const item of updates) {
      // **The inverse of `onMessages`' filter, and it has to be here.**
      // `messages.update` fires in both directions — a message we marked
      // read, a revoked incoming one — and a receipt for somebody else's
      // message matches no ledger row, so the daemon *parks* it against the
      // next send that is mid-flight and prunes it later as foreign traffic.
      // An id collision with a real row would be worse than the noise.
      if (!item || !item.key || !item.key.fromMe) continue;
      const id = item.key.id;
      const status = item.update && item.update.status;
      if (typeof id !== 'string' || !id || status === undefined) continue;
      const mapped = receiptStatus(status);
      if (!mapped) continue;
      // Held for the same reason as an inbound message: Baileys has consumed
      // the status, and a lost `failed` leaves the ledger row wrong.
      this.link.hold(MSG_RECEIPT, {
        message_id: id,
        status: mapped,
        timestamp: Math.floor(Date.now() / 1000),
      });
    }
  }

  /*
   * Whether a send can reach WhatsApp now. A socket alone is not enough: a
   * transient close keeps the closed one through the reconnect backoff, and
   * one `start()` has just made is not open yet. Baileys refuses a send on
   * either with 428 before writing anything (ISSUE-1227). Refusing here is a
   * definite `not_connected`, which the ledger records as `failed`; the
   * library's throw would be ambiguous and settle `unknown`.
   */
  connected() {
    return Boolean(this.sock) && this.open;
  }

  async send(payload) {
    const requestId = payload && payload.request_id;
    if (typeof requestId !== 'string' || !requestId) {
      log('warn', 'a send arrived with no request id');
      return;
    }
    // A `kind` this side cannot express is refused rather than downgraded: the
    // ledger records which rendering it claimed, and sending a service message
    // for a row that says `template` is a ledger that lies. Definite, because
    // nothing was attempted.
    if (payload.kind !== 'service') {
      this.answer(requestId, { ok: false, reason: 'rejected', definite: true });
      return;
    }
    if (!this.connected()) {
      this.answer(requestId, { ok: false, reason: 'not_connected', definite: true });
      return;
    }
    // `reply_to_message_id` quotes only an original this process still holds
    // (`recallInbound`); a miss sends unquoted. Decided here, before the
    // send, so a missing original can never become an ambiguous failure.
    const quoted = recallInbound(payload.reply_to_message_id, payload.to);
    // A media part this side cannot read sends the text alone; a send that is
    // then empty was never anything, so it is refused before trying.
    const media = outboundMedia(payload.media);
    const bytes = media ? readOutboundMedia(MEDIA_DIR, media.name) : null;
    if (payload.media && !bytes) {
      log('warn', 'an outbound image could not be read; sending the text alone');
    }
    const contents = outboundContents(payload.text, media, bytes);
    if (!contents.length) {
      this.answer(requestId, { ok: false, reason: 'rejected', definite: true });
      return;
    }
    try {
      // The last id is the one the ledger keeps: with a long reply split
      // after its image, that is the text a member quotes back.
      let id = '';
      for (const [index, content] of contents.entries()) {
        // Only the first message of a split send carries the quote.
        const sent = index === 0 && quoted
          ? await this.sock.sendMessage(payload.to, content, { quoted })
          : await this.sock.sendMessage(payload.to, content);
        id = sent && sent.key && sent.key.id;
        // `sent.message` is the generated content, which is what
        // `relayMessage` re-encrypts on a retry — the content handed in is not.
        rememberSent(id, sent && sent.message);
      }
      if (typeof id !== 'string' || !id) {
        // Sent, and we cannot name what. Not definite — the message may be on
        // somebody's phone, and the daemon settles that as `unknown`, which is
        // the honest record.
        this.answer(requestId, { ok: false, reason: 'internal', definite: false });
        return;
      }
      this.answer(requestId, { ok: true, message_id: id });
    } catch (err) {
      // **The error's own text never crosses.** It carries the destination JID
      // and, on a Boom error, the whole request.
      log('warn', 'a send failed', { kind: err && err.name });
      this.answer(requestId, {
        ok: false,
        reason: sendFailureReason(err),
        // Ambiguous by default: the socket may have carried it before the
        // failure. Only a refusal this side made before trying is definite,
        // and those are the two branches above.
        definite: false,
      });
    }
  }

  answer(requestId, fields) {
    if (fields.reason && !SEND_REASONS.has(fields.reason)) {
      fields = Object.assign({}, fields, { reason: 'internal' });
    }
    this.link.send(MSG_SEND_RESULT, Object.assign({ request_id: requestId }, fields));
  }

  async stop() {
    this.stopping = true;
    if (!this.sock) return;
    try {
      // `logout()` is deliberately never called: it unlinks the device, which
      // destroys the paired credential and makes an ordinary restart a
      // re-pair. Closing the websocket leaves the session on disk intact.
      this.sock.end(undefined);
    } catch (err) {
      log('warn', 'closing the WhatsApp socket raised', { kind: err && err.name });
    }
  }
}

// `proto.WebMessageInfo.Status`, mapped onto the ledger's own vocabulary here
// rather than on the daemon's side, which should not learn a library's enum.
//
// **0 is ERROR and dropping it is a delivery that failed and was never
// reported.** `byNumber[0]` was absent, `undefined` fell through the caller's
// falsy guard, and the row stayed `accepted` — the exact class the parked
// status table was built for, with no alert behind it. The string branch has
// always mapped `error`; the numeric branch is the live one.
//
// 1 is PENDING, which is *before* the server acknowledged anything, so it maps
// to nothing: calling it `sent` advances the monotonic ladder ahead of the
// fact. 5 is PLAYED, which this surface does not model past `read`.
const RECEIPT_BY_NUMBER = {
  0: 'failed',
  2: 'sent',
  3: 'delivered',
  4: 'read',
  5: 'read',
};
const RECEIPT_BY_NAME = ['sent', 'delivered', 'read', 'failed'];

function receiptStatus(status) {
  // `|| null` would be wrong here even with 0 mapped, since the map's own
  // values are all truthy strings — but the explicit test is what says the
  // zero key is deliberate.
  if (typeof status === 'number') {
    return Object.prototype.hasOwnProperty.call(RECEIPT_BY_NUMBER, status)
      ? RECEIPT_BY_NUMBER[status]
      : null;
  }
  if (typeof status !== 'string') return null;
  const name = status.toLowerCase();
  if (name === 'error') return 'failed';
  return RECEIPT_BY_NAME.includes(name) ? name : null;
}

function sendFailureReason(err) {
  const status = err && err.output && err.output.statusCode;
  if (status === 401 || status === 403) return 'logged_out';
  if (status === 408) return 'timeout';
  if (err && err.message && /not.*on whatsapp/i.test(err.message)) return 'not_on_whatsapp';
  return 'internal';
}

function silentLogger() {
  // Pino's shape, answering nothing. Baileys calls `.child()` on it.
  const noop = () => {};
  const logger = {
    level: 'silent',
    fatal: noop, error: noop, warn: noop, info: noop, debug: noop, trace: noop,
  };
  logger.child = () => logger;
  return logger;
}

// --- entry point -----------------------------------------------------------

/*
 * Make every file this process creates private to the account running it.
 *
 * The session directory holds a **full-account WhatsApp credential**: anything
 * that can read it can send and read as the paired number, with no second
 * factor and nothing the account holder would see. Baileys writes those files,
 * so the daemon cannot create them at the right mode — the umask of the
 * process Baileys runs in is the only thing that decides it at birth, and
 * `harden_session_files` on the Python side runs once when the bridge starts
 * and so can only narrow what is already there. A live session writes a new
 * pre-key every few messages.
 *
 * Set **here** because the program is the one place all three launch shapes
 * pass through. The daemon's own spawn already passes `umask=0o077` and covers
 * exactly one of them: on Ansible this is a systemd unit, whose default
 * `UMask` is 0022, and on compose it is a service of its own — and a compose
 * service cannot express a umask at all. Both of those were writing 0644, and
 * `doctor`'s `whatsapp.baileys_session` check is what said so.
 *
 * The unit sets `UMask=0077` as well. That is defence in depth and the half an
 * operator reading the unit can see; this is the mechanism.
 */
function applyPrivateUmask() {
  process.umask(0o077);
}

/*
 * Exit before touching anything when the daemon has not yet moved the old
 * state into this directory (ISSUE-1216). Started first, this program would
 * create an empty session directory and pair into it, and the daemon's move
 * would then refuse over it, leaving the real session behind.
 *
 * **The one write to a standard stream in this file.** Rule 1 keeps Baileys'
 * output out of the journal; this line carries no payload, and at this point
 * the session directory, where the log goes, must not be created. On compose
 * `docker logs` is then the only place an operator can read why the
 * container keeps restarting, which it does until the marker appears.
 */
function refuseUnmovedState() {
  process.stderr.write(
    `whatsapp-baileys: not starting: ${STATE_MOVED_MARKER} is missing in ` +
    `${path.dirname(SOCKET_PATH)}; the istota daemon writes it once the ` +
    'WhatsApp session has been moved there, and logs ' +
    'whatsapp.state_move_failed when it cannot\n',
  );
  process.exit(4);
}

function main() {
  applyPrivateUmask();
  if (!SOCKET_PATH || !SESSION_DIR) {
    // No log destination either — the session directory is where the log
    // lives. Exiting non-zero is the only channel left, and the daemon's
    // supervisor reports it as a spawn that did not stay up.
    //
    process.exit(2);
  }
  if (!fs.existsSync(path.join(path.dirname(SOCKET_PATH), STATE_MOVED_MARKER))) {
    refuseUnmovedState();
  }
  if (!MEDIA_DIR) {
    // **Not the refusal ISSUE-508 removed, and the difference is what it is
    // keyed on.** That one fired whenever `ISTOTA_BAILEYS_MEDIA_DIR` was
    // absent, which is every unit rendered before the variable existed — so
    // an update cron that ships this program and cannot re-render the unit
    // took the whole surface down. This fires only when the variable is
    // absent *and* `SESSION_DIR` is one `deriveMediaDir` refuses to work
    // from: relative, the filesystem root, or the media directory itself.
    // Both shipped shapes pass an absolute canonical literal and every stale
    // unit passes the same one it always did, so no deployment reaches this;
    // it takes a hand-edited value, and naming the variable is the fix.
    //
    // Refusing rather than staging somewhere wrong is the right direction
    // here: the alternatives `deriveMediaDir` rejected are the process cwd
    // (the checkout the cron resets) and a directory inside the session
    // directory, where `dir_holds_a_session` would read staged photographs as
    // a paired session and break `restore-session`'s newest-good rule.
    log('error', 'the session directory yields no media directory beside it', {
      variable: 'ISTOTA_BAILEYS_MEDIA_DIR',
    });
    process.exit(2);
  }
  try {
    // The daemon's `media.ensure_media_dir` is authoritative for the mode and
    // runs when the bridge starts; this only has to make the directory exist.
    // On Ansible and compose the sidecar is a unit of its own with no ordering
    // guarantee against the daemon, so without this a boot in the other order
    // answers `write_failed` for every image until the daemon catches up —
    // and `recursive: true` makes an existing directory a no-op, so the
    // daemon stays the only thing that ever narrows one.
    fs.mkdirSync(MEDIA_DIR, { recursive: true, mode: 0o700 });
  } catch (err) {
    log('error', 'the media staging directory could not be created', {
      kind: err && err.code,
    });
    process.exit(2);
  }
  const link = new Link(SOCKET_PATH);
  const session = new Session(link);

  link.onMessage = (type, payload) => {
    if (type === MSG_SEND) {
      session.send(payload).catch((err) => {
        log('error', 'a send escaped', { kind: err && err.name });
      });
      return;
    }
    if (type === MSG_REACT) {
      session.react(payload).catch((err) => {
        log('error', 'a reaction escaped', { kind: err && err.name });
      });
      return;
    }
    if (type === MSG_FETCH_MEDIA) {
      session.fetchMedia(payload).catch((err) => {
        log('error', 'a media fetch escaped', { kind: err && err.name });
      });
      return;
    }
    if (type === MSG_LEAVE_GROUP) {
      session.leaveGroup(payload && payload.group_jid).catch((err) => {
        log('error', 'a group leave escaped', { kind: err && err.name });
      });
      return;
    }
    if (type === MSG_FETCH_ROSTER) {
      // On the inbound chain, so it is ordered with the group's messages.
      session.chainInbound(() => session.sendGroupRoster(payload && payload.group_jid));
      return;
    }
    if (type === MSG_SHUTDOWN) {
      log('info', 'the daemon asked the sidecar to stop');
      session.stop().finally(() => process.exit(0));
      return;
    }
    log('warn', 'unexpected message from the daemon', { frame: type });
  };
  // The daemon's listener outlives any one sidecar, so a dropped link is a
  // reconnect rather than an exit — and reconnecting keeps the WhatsApp
  // session, which an exit would throw away along with its warm state.
  link.onReady = () => session.announceReady();
  link.onClose = () => {
    // `stopping` alone would stop reconnecting through a logout wait, which
    // now lasts up to an hour — long enough for a scheduler restart to land
    // inside one and leave a sidecar that neither reconnects nor exits, with
    // the unlinked-device verdict reaching nobody. A logout wait reconnects
    // and re-announces the fatal; a deliberate shutdown still does not.
    if (session.stopping && !session.holdsVerdict()) return;
    log('warn', 'the daemon link closed; reconnecting');
    setTimeout(() => link.connect(), 2000);
  };

  link.connect();
  // A replaced-connection run left by the previous process holds here rather
  // than opening a connection the other client would knock off again.
  if (!session.restoreReplacedRun()) {
    session.start().catch((err) => session.reportStartFailure(err));
  }

  for (const signal of ['SIGTERM', 'SIGINT']) {
    process.on(signal, () => {
      session.stop().finally(() => process.exit(0));
    });
  }
}

if (require.main === module) {
  main();
}

module.exports = {
  applyPrivateUmask,
  PROTOCOL_VERSION,
  MAX_LINE_BYTES,
  HOLD_LIMIT,
  HOLD_MAX_AGE_MS,
  Link,
  MSG_HELLO,
  MSG_READY,
  MSG_QR,
  MSG_INBOUND,
  MSG_RECEIPT,
  MSG_SEND_RESULT,
  MSG_FATAL,
  MSG_GROUP_ROSTER,
  MSG_IDENTITY_CHANGED,
  MSG_SEND,
  MSG_SHUTDOWN,
  MSG_LEAVE_GROUP,
  MSG_FETCH_ROSTER,
  MSG_REACT,
  MSG_FETCH_MEDIA,
  MSG_MEDIA_RESULT,
  MAX_GROUP_MEMBERS,
  SEND_REASONS,
  MAX_MEDIA_BYTES,
  MEDIA_ERRORS,
  MEDIA_EXTENSIONS,
  MEDIA_KINDS,
  OUTBOUND_MEDIA_TYPES,
  CAPTION_LIMIT,
  outboundMedia,
  readOutboundMedia,
  outboundContents,
  bareJid,
  chatAddress,
  chatLid,
  senderKeyFingerprint,
  identityNotice,
  collectMediaChunk,
  groupSender,
  groupMentions,
  MAX_MENTIONS,
  mentionsBot,
  rosterParticipants,
  rosterIsComplete,
  deriveMediaDir,
  encode,
  hasReadableContent,
  mediaExtension,
  mediaPart,
  messageText,
  inboundContent,
  contentContext,
  messageChange,
  SILENT_TYPES,
  UNSUPPORTED_KINDS,
  newMediaCollector,
  stagedMediaName,
  writeStaged,
  rememberSent,
  recallSent,
  SENT_CACHE_LIMIT,
  rememberInbound,
  recallInbound,
  reactionContent,
  INBOUND_CACHE_LIMIT,
  AUTH_TEMP_PREFIX,
  authFileName,
  writeFileAtomic,
  readStoredCreds,
  useAtomicAuthState,
  storedCredentialVerdict,
  logoutExitDelayMs,
  LOGOUT_UNKNOWN_RUN,
  logoutWaitMs,
  parseLogoutState,
  nextLogoutState,
  readLogoutState,
  recordLogout,
  clearLogoutState,
  credentialStamp,
  scheduleLogoutExit,
  watchCredential,
  Session,
  FATAL_CONNECTION_REPLACED,
  REPLACED_LATCH_COUNT,
  REPLACED_WINDOW_MS,
  REPLACED_RECONNECT_MS,
  TRANSIENT_RECONNECT_MS,
  TRANSIENT_RECONNECT_MAX_MS,
  transientReconnectDelayMs,
  FATAL_DISCONNECTED,
  WA_VERSION_MAX_AGE_MS,
  CLIENT_REFUSED_BASE_MS,
  CLIENT_REFUSED_MAX_MS,
  clientRefusedDelayMs,
  FATAL_CLIENT_REFUSED,
  REPLACED_PROBE_DELAYS_MS,
  REPLACED_STABLE_MS,
  recordReplacement,
  parseReplacedState,
  replacedLevel,
  replacedProbeDelayMs,
  readReplacedState,
  messageShape,
  receiptStatus,
  sendFailureReason,
};
