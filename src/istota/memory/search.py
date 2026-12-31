"""Semantic memory search — hybrid BM25 + vector search over conversations and memory files.

Gracefully degrades to BM25-only if sqlite-vec or the embedding model is unavailable.
"""

import hashlib
import json
import logging
import os
import re
import sqlite3
import stat
import struct
import threading
import time
from collections.abc import Collection, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from istota.lib import local_models
from istota.lib.date_parse import stored_utc_bound
from istota.lib.text_match import fts5_quote, only_punctuation

logger = logging.getLogger("istota.memory_search")

# Lazy-loaded embedding model singleton, and the lock that keeps concurrent
# worker threads from each building their own copy of it (ISSUE-273).
_model = None
_model_lock = threading.Lock()
_vec_available = None
# (state, reason) once a load was tried and failed: "not_installed" or "failed".
_vec_failure: tuple[str, str] | None = None
_vec_lock = threading.Lock()


@dataclass
class MemoryChunk:
    id: int
    user_id: str
    source_type: str
    source_id: str
    chunk_index: int
    content: str
    content_hash: str
    metadata: dict = field(default_factory=dict)
    created_at: str = ""


@dataclass
class SearchResult:
    chunk_id: int
    content: str
    score: float
    source_type: str
    source_id: str
    metadata: dict = field(default_factory=dict)
    bm25_rank: int | None = None
    vec_rank: int | None = None
    created_at: str = ""
    # Empty on a result built by hand rather than read out of a row; the
    # dedup in `search()` falls back to the content itself there.
    content_hash: str = ""


# ---------------------------------------------------------------------------
# Embedding helpers (lazy-loaded)
# ---------------------------------------------------------------------------

# The model reads at most this many tokens of a text; the rest is cut.
_EMBED_MAX_TOKENS = 256
_EMBED_BATCH_SIZE = 32


@dataclass(frozen=True)
class _EmbeddingModel:
    session: object  # onnxruntime.InferenceSession
    tokenizer: object  # tokenizers.CompiledTokenizer


@contextmanager
def _native_stderr_discarded():
    """Drop what is written straight to file descriptor 2, in a one-thread process.

    The redirect is process-wide, so in the daemon it would lose other threads'
    log lines; there this does nothing.
    """
    if threading.active_count() > 1:
        yield
        return
    saved = os.dup(2)
    try:
        with open(os.devnull, "wb") as devnull:
            os.dup2(devnull.fileno(), 2)
        yield
    finally:
        os.dup2(saved, 2)
        os.close(saved)


def _quiet_model_libraries():
    """Turn off the Hub's and onnxruntime's progress bars and warnings.

    `memory_search` runs in a fresh process per call, so whatever the load
    prints reaches the model as tool output (ISSUE-1277). A failed load still
    raises, and `_get_model` logs that itself. The switches are process-wide, so
    the daemon's log loses these libraries' warnings too; nothing else in the
    daemon uses either library. Best effort: a library that moved these switches
    costs noise, never the load.
    """
    try:
        import onnxruntime

        local_models.quiet_hub()
        onnxruntime.set_default_logger_severity(3)  # errors only
    except Exception as e:
        logger.debug("Could not quiet the embedding model's libraries: %s", e)


def _load_model() -> _EmbeddingModel:
    # On a CPU it does not know, an arm64 VM on a Mac among them, onnxruntime
    # warns while it is imported, before its log level can be set.
    with _native_stderr_discarded():
        import onnxruntime
    from tokenizers import Padding, Tokenizer, Truncation

    _quiet_model_libraries()
    files = local_models.fetch_model(local_models.EMBEDDING)
    # The file carries settings of its own, a fixed 128 tokens for both.
    tokenizer = Tokenizer.from_file(str(files["tokenizer.json"]))
    tokenizer.truncation = Truncation(max_length=_EMBED_MAX_TOKENS)
    tokenizer.padding = Padding()

    options = onnxruntime.SessionOptions()
    # With the arena on, the daemon keeps the memory of its largest batch.
    options.enable_cpu_mem_arena = False
    # Left to itself onnxruntime pins one thread to each of the machine's CPUs,
    # and prints an error for each one a container may not use.
    options.intra_op_num_threads = local_models.model_threads()
    session = onnxruntime.InferenceSession(
        str(files["onnx/model.onnx"]), options, providers=["CPUExecutionProvider"],
    )
    return _EmbeddingModel(session, tokenizer.compile())


def _get_model():
    """Load the embedding model on first call. Returns None if unavailable.

    Serialized, because `WorkerPool` workers are threads in the daemon and
    several tasks routinely finish memory-indexing in the same second. Without
    the lock each of them saw `_model is None` and built its own copy; the last
    assignment won and the rest stayed resident with nothing referencing them
    (ISSUE-273).

    The unlocked read in front of the lock is the fast path — every call after
    the first takes it, and the assignment below happens only once the model is
    fully constructed. A load that fails still returns None *without* caching
    the failure, so a transient error doesn't disable vector search until the
    next restart.

    Serializing does mean the cold load blocks the other callers, and on a host
    with no cached copy of the model that load includes a download. That is
    the intended trade: concurrent loads are the defect, not a fast path worth
    keeping, and the alternative — build outside the lock and compare-and-set —
    reintroduces exactly the duplicate resident copies this exists to remove.
    The log line below is what makes the resulting stall legible, since a
    blocked worker thread otherwise looks like a hung task.
    """
    global _model
    if _model is not None:
        return _model
    with _model_lock:
        if _model is not None:
            return _model
        logger.info("Loading embedding model (first use; other callers wait here)")
        try:
            _model = _load_model()
            logger.info("Loaded embedding model: %s", local_models.EMBEDDING.name)
            return _model
        except ImportError as e:
            logger.warning("Embedding packages not installed, vector search unavailable: %s", e)
            return None
        except Exception as e:
            logger.warning("Failed to load embedding model: %s", e)
            return None


def _embed(model: _EmbeddingModel, texts: list[str]) -> list[list[float]]:
    """One unit-length vector per text: the mean of its token vectors."""
    import numpy as np

    vectors: list[list[float]] = [[] for _ in texts]
    # Every text in a batch is padded to its longest, so batch like with like.
    order = sorted(range(len(texts)), key=lambda i: len(texts[i]))
    for start in range(0, len(order), _EMBED_BATCH_SIZE):
        batch = order[start:start + _EMBED_BATCH_SIZE]
        encoded = model.tokenizer.encode_batch([texts[i] for i in batch])
        ids = np.array([e.ids for e in encoded], dtype=np.int64)
        mask = np.array([e.attention_mask for e in encoded], dtype=np.int64)
        hidden = model.session.run(None, {
            "input_ids": ids, "attention_mask": mask, "token_type_ids": np.zeros_like(ids),
        })[0]
        weights = mask[..., None].astype(np.float32)
        pooled = (hidden * weights).sum(axis=1) / weights.sum(axis=1)
        pooled /= np.linalg.norm(pooled, axis=1, keepdims=True)
        for i, vector in zip(batch, pooled.astype(np.float32)):
            vectors[i] = vector.tolist()
    return vectors


def embed_text(text: str) -> list[float] | None:
    """Embed a single text string. Returns None if model unavailable."""
    model = _get_model()
    if model is None:
        return None
    return _embed(model, [text])[0]


def embed_batch(texts: list[str]) -> list[list[float]] | None:
    """Embed a batch of texts. Returns None if model unavailable."""
    if not texts:
        return []
    model = _get_model()
    if model is None:
        return None
    return _embed(model, texts)


def _serialize_embedding(embedding: list[float]) -> bytes:
    """Serialize embedding to bytes for sqlite-vec storage."""
    return struct.pack(f"{len(embedding)}f", *embedding)


# ---------------------------------------------------------------------------
# sqlite-vec helpers
# ---------------------------------------------------------------------------

def _mark_vec_unavailable(state: str, reason: str) -> None:
    """Cache a failure for the process, warning once if it was a failed load."""
    global _vec_available, _vec_failure
    with _vec_lock:
        if _vec_available is False:
            return
        _vec_available = False
        _vec_failure = (state, reason)
    if state == "not_installed":
        logger.debug("sqlite-vec not installed, vector search unavailable")
    else:
        logger.warning(
            "sqlite-vec is installed but failed to load, so memory search is BM25 only "
            "for this process: %s", reason,
        )


def _mark_vec_available() -> None:
    global _vec_available, _vec_failure
    with _vec_lock:
        _vec_available = True
        _vec_failure = None


def _has_vec_extension(conn: sqlite3.Connection) -> bool:
    try:
        conn.execute("SELECT vec_version()").fetchone()
    except sqlite3.Error:
        return False
    return True


def enable_vec_extension(conn: sqlite3.Connection) -> bool:
    """Load sqlite-vec into `conn`, once. Returns True if it is there.

    A failure is cached for the process. A failed load, as opposed to a
    missing package, is logged once at WARNING (ISSUE-1096).
    """
    if _vec_available is False:
        return False
    # A second load registers the same functions again, which SQLite refuses
    # while a statement is open, and FTS5 holds one until its writes commit.
    if _has_vec_extension(conn):
        _mark_vec_available()
        return True

    try:
        import sqlite_vec
    except ImportError:
        _mark_vec_unavailable("not_installed", "sqlite-vec is not installed")
        return False
    try:
        # sqlite3 refuses load_extension until it is enabled on the connection
        # (macOS's library defaults it off), and it goes off again so no SQL
        # statement can load a library afterwards.
        conn.enable_load_extension(True)
        try:
            sqlite_vec.load(conn)
        finally:
            conn.enable_load_extension(False)
    except Exception as e:
        reason = " ".join(str(e).split())[:300] or type(e).__name__
        _mark_vec_unavailable("failed", reason)
        return False
    _mark_vec_available()
    return True


def _missing_embedding_packages() -> list[str]:
    import importlib.util

    return [
        name for name in ("onnxruntime", "tokenizers", "huggingface_hub", "numpy")
        if importlib.util.find_spec(name) is None
    ]


def vector_search_status() -> tuple[str, str]:
    """Whether memory search has its vector half in this process, for doctor.

    ``("loaded", version)``, ``("failed", reason)``, ``("not_installed",
    reason)`` or ``("no_embeddings", reason)``. Goes through
    `enable_vec_extension`, so it answers with the loader search uses.
    """
    conn = sqlite3.connect(":memory:")
    try:
        if not enable_vec_extension(conn):
            failure = _vec_failure or ("failed", "sqlite-vec did not load")
            return failure
        version = conn.execute("SELECT vec_version()").fetchone()[0]
    except Exception as e:
        return "failed", " ".join(str(e).split())[:300] or type(e).__name__
    finally:
        conn.close()
    missing = _missing_embedding_packages()
    if missing:
        return "no_embeddings", f"not installed: {', '.join(missing)}"
    return "loaded", str(version)


VEC_TABLE_DDL = (
    "CREATE VIRTUAL TABLE IF NOT EXISTS memory_chunks_vec "
    "USING vec0(chunk_id INTEGER PRIMARY KEY, embedding FLOAT[384])"
)


def ensure_vec_table(conn: sqlite3.Connection) -> bool:
    """Create vec0 virtual table if missing. Returns True if table exists after call."""
    if not enable_vec_extension(conn):
        return False

    try:
        conn.execute(VEC_TABLE_DDL)
        conn.commit()
        return True
    except Exception as e:
        logger.warning("Failed to create vec table: %s", e)
        return False


# ---------------------------------------------------------------------------
# Chunking
# ---------------------------------------------------------------------------

def _content_hash(text: str) -> str:
    """SHA-256 hash of text content for dedup."""
    return hashlib.sha256(text.encode()).hexdigest()


def chunk_text(text: str, max_tokens: int = 512, overlap_tokens: int = 50) -> list[str]:
    """Split text into chunks respecting paragraph and sentence boundaries.

    Token approximation: 1 token ~ 0.75 words.
    """
    if not text or not text.strip():
        return []

    max_words = int(max_tokens * 0.75)
    overlap_words = int(overlap_tokens * 0.75)

    words = text.split()
    if len(words) <= max_words:
        return [text.strip()]

    # Split on paragraph boundaries first
    paragraphs = re.split(r"\n\s*\n", text)

    chunks = []
    current_words = []

    for para in paragraphs:
        para_words = para.split()
        if not para_words:
            continue

        # If adding this paragraph exceeds limit, finalize current chunk
        if current_words and len(current_words) + len(para_words) > max_words:
            chunks.append(" ".join(current_words))
            # Overlap: keep last N words
            current_words = current_words[-overlap_words:] if overlap_words else []

        # If a single paragraph exceeds limit, split by sentences then words
        if len(para_words) > max_words:
            sentences = re.split(r"(?<=[.!?])\s+", para)
            for sentence in sentences:
                sent_words = sentence.split()
                # If a single sentence exceeds limit, split by words
                while len(sent_words) > max_words:
                    space = max_words - len(current_words) if current_words else max_words
                    if space <= 0:
                        chunks.append(" ".join(current_words))
                        current_words = current_words[-overlap_words:] if overlap_words else []
                        space = max_words
                    current_words.extend(sent_words[:space])
                    sent_words = sent_words[space:]
                if current_words and len(current_words) + len(sent_words) > max_words:
                    chunks.append(" ".join(current_words))
                    current_words = current_words[-overlap_words:] if overlap_words else []
                current_words.extend(sent_words)
        else:
            current_words.extend(para_words)

    if current_words:
        chunks.append(" ".join(current_words))

    return [c.strip() for c in chunks if c.strip()]


# ---------------------------------------------------------------------------
# Who reads a row
# ---------------------------------------------------------------------------

def _reads_sql(namespaces: Sequence[str], alias: str = "") -> tuple[str, list[str]]:
    """The condition for "one of `namespaces` reads this row", and its params.

    A row is read by its `user_id` and by its `room_namespace`, so a query that
    asks `user_id` alone misses the turns a room shares with their author.
    `alias` is the table's, with its dot. `db._indexed_for_room` states the
    same rule for itself.
    """
    marks = ", ".join("?" for _ in namespaces)
    return (
        f"({alias}user_id IN ({marks}) OR {alias}room_namespace IN ({marks}))",
        [*namespaces, *namespaces],
    )


# ---------------------------------------------------------------------------
# Indexing
# ---------------------------------------------------------------------------

def _insert_unread(
    conn: sqlite3.Connection, namespace: str, room: str | None, content_hash: str, row: tuple,
) -> int:
    """Insert `row` for `namespace` unless it already reads this text, joined to
    `room` unless the room does. Returns the rows inserted.

    One statement, so that no other writer gets between the check and the
    insert: the unique indexes cover each column and not the two together.
    """
    reads, reads_params = _reads_sql([namespace])
    joined, joined_params = "NULL", []
    if room is not None:
        room_reads, room_params = _reads_sql([room])
        joined = (
            "CASE WHEN NOT EXISTS "
            f"(SELECT 1 FROM memory_chunks WHERE content_hash = ? AND {room_reads}) THEN ? END"
        )
        joined_params = [content_hash, *room_params, room]
    return conn.execute(
        "INSERT INTO memory_chunks "
        "(user_id, room_namespace, source_type, source_id, chunk_index, content, content_hash, "
        "metadata_json, topic, entities, valid_from, valid_until, created_at) "
        f"SELECT ?, {joined}, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, COALESCE(?, datetime('now')) "
        f"WHERE NOT EXISTS (SELECT 1 FROM memory_chunks WHERE content_hash = ? AND {reads}) "
        "ON CONFLICT DO NOTHING",
        (namespace, *joined_params, *row, content_hash, *reads_params),
    ).rowcount


def _add_missing_vectors(
    conn: sqlite3.Connection, readers: Sequence[str], content_hash: str, embedding: list[float],
) -> None:
    """Give each row `readers` have of this text a vector, where it has none.

    A row can predate this write, indexed while sqlite-vec could not load
    (ISSUE-1096).
    """
    reads, params = _reads_sql(readers)
    row_ids = [r[0] for r in conn.execute(
        f"SELECT id FROM memory_chunks WHERE content_hash = ? AND {reads}",
        (content_hash, *params),
    ).fetchall()]
    for row_id in row_ids:
        if conn.execute(
            "SELECT 1 FROM memory_chunks_vec WHERE chunk_id = ?", (row_id,),
        ).fetchone() is None:
            conn.execute(
                "INSERT INTO memory_chunks_vec (chunk_id, embedding) VALUES (?, ?)",
                (row_id, _serialize_embedding(embedding)),
            )


def _insert_chunks(
    conn: sqlite3.Connection,
    user_id: str,
    source_type: str,
    source_id: str,
    chunks: list[str],
    metadata: dict | None = None,
    topic: str | None = None,
    entities: list[str] | None = None,
    topic_per_chunk: list[str | None] | None = None,
    valid_from: str | None = None,
    valid_until: str | None = None,
    valid_until_per_chunk: list[str | None] | None = None,
    *,
    room_namespace: str | None = None,
    created_at: str | None = None,
) -> int:
    """Insert chunks with embeddings. Returns number of rows inserted.

    `room_namespace` (``channel:<token>``) is the room that reads the chunks
    too, normally through the same row. A reader that already has a chunk's
    text keeps the row it has, so the other one's new row is its own then: a
    row names one source, and joining a room to the row of an earlier turn
    would say that turn ran in it.

    `topic_per_chunk`, when provided, overrides `topic` per-chunk. The list
    must have the same length as `chunks`. Entries may be None for chunks
    whose topic could not be determined; NULL-topic chunks are still
    returned in topic-filtered searches by design.

    `valid_from`/`valid_until` set an episode window on every chunk (ISSUE-109
    #2); a chunk whose `valid_until` has passed is suppressed from recall.
    `valid_until_per_chunk`, when provided, overrides the scalar `valid_until`
    per-chunk (same length contract as `topic_per_chunk`); `valid_from` stays
    scalar.

    `created_at` is when the text is from, a day or a UTC timestamp. None, or
    one that cannot be read, is now.
    """
    if not chunks:
        return 0
    if topic_per_chunk is not None and len(topic_per_chunk) != len(chunks):
        raise ValueError(
            f"topic_per_chunk length {len(topic_per_chunk)} != chunks length {len(chunks)}"
        )
    if valid_until_per_chunk is not None and len(valid_until_per_chunk) != len(chunks):
        raise ValueError(
            f"valid_until_per_chunk length {len(valid_until_per_chunk)} != chunks length {len(chunks)}"
        )

    metadata_json = json.dumps(metadata) if metadata else None
    entities_json = json.dumps(entities) if entities else None
    has_vec = ensure_vec_table(conn)

    # Batch embed all chunks
    embeddings = None
    if has_vec:
        embeddings = embed_batch(chunks)

    readers = [user_id] if room_namespace is None else [user_id, room_namespace]
    inserted = 0
    for i, chunk in enumerate(chunks):
        ch = _content_hash(chunk)
        chunk_topic = topic_per_chunk[i] if topic_per_chunk is not None else topic
        chunk_valid_until = (
            valid_until_per_chunk[i] if valid_until_per_chunk is not None else valid_until
        )
        row = (source_type, source_id, i, chunk, ch, metadata_json,
               chunk_topic, entities_json, valid_from, chunk_valid_until,
               stored_utc_bound(created_at))
        try:
            inserted += _insert_unread(conn, user_id, room_namespace, ch, row)
            if room_namespace is not None:
                inserted += _insert_unread(conn, room_namespace, None, ch, row)
            if has_vec and embeddings and embeddings[i]:
                _add_missing_vectors(conn, readers, ch, embeddings[i])
        except Exception as e:
            logger.debug("Failed to insert chunk %d for %s/%s: %s", i, source_type, source_id, e)

    conn.commit()
    return inserted


def _delete_source_chunks(
    conn: sqlite3.Connection,
    user_id: str,
    source_type: str,
    source_id: str,
) -> int:
    """Take a source out of what `user_id` reads. Returns the rows it loses."""
    reads, params = _reads_sql([user_id])
    rows = conn.execute(
        f"SELECT id FROM memory_chunks WHERE {reads} AND source_type = ? AND source_id = ?",
        (*params, source_type, source_id),
    ).fetchall()

    if not rows:
        return 0

    chunk_ids = [r[0] for r in rows]
    release_chunk_ids(conn, user_id, chunk_ids)
    conn.commit()
    return len(chunk_ids)


_DELETE_BATCH = 500


def delete_chunk_ids(conn: sqlite3.Connection, chunk_ids: list[int]) -> None:
    """Delete chunks by id, with their vectors. Leaves the commit to the caller.

    The FTS rows go through the `AFTER DELETE` trigger on `memory_chunks`; the
    vec table has no trigger, so its rows are deleted here, one at a time so a
    failure on one does not skip the rest. Batched under SQLite's variable limit.
    """
    if not chunk_ids:
        return
    if enable_vec_extension(conn):
        for cid in chunk_ids:
            try:
                conn.execute("DELETE FROM memory_chunks_vec WHERE chunk_id = ?", (cid,))
            except Exception:
                pass  # vec table may not exist on older deployments
    for start in range(0, len(chunk_ids), _DELETE_BATCH):
        batch = chunk_ids[start:start + _DELETE_BATCH]
        marks = ",".join("?" * len(batch))
        conn.execute(f"DELETE FROM memory_chunks WHERE id IN ({marks})", batch)


def release_chunk_ids(conn: sqlite3.Connection, namespace: str, chunk_ids: list[int]) -> None:
    """Take chunks out of what `namespace` reads. Leaves the commit to the caller.

    A row with another reader becomes that reader's alone, its id, source and
    vector unchanged; any other goes through `delete_chunk_ids`. Rows the
    namespace does not read are left alone.
    """
    unread: list[int] = []
    for start in range(0, len(chunk_ids), _DELETE_BATCH):
        batch = chunk_ids[start:start + _DELETE_BATCH]
        marks = ",".join("?" * len(batch))
        conn.execute(
            f"UPDATE memory_chunks SET room_namespace = NULL "
            f"WHERE id IN ({marks}) AND room_namespace = ?", (*batch, namespace),
        )
        # OR IGNORE: a room that has this text in a row of its own keeps that
        # one, and this row, still under `namespace`, is deleted below.
        conn.execute(
            f"UPDATE OR IGNORE memory_chunks SET user_id = room_namespace, room_namespace = NULL "
            f"WHERE id IN ({marks}) AND user_id = ? AND room_namespace IS NOT NULL",
            (*batch, namespace),
        )
        unread.extend(row[0] for row in conn.execute(
            f"SELECT id FROM memory_chunks WHERE id IN ({marks}) AND user_id = ?",
            (*batch, namespace),
        ))
    delete_chunk_ids(conn, unread)


# Default ephemeral source types swept by cleanup_old_chunks. user_memory,
# skill_overlay and any future channel-durable type are intentionally excluded
# — those refresh on file edit, not by age. Ageing a skill overlay out would
# be worse than ageing out USER.md: an overlay only reaches a prompt on a task
# that selected its skill, so search is the one surface that can find a rule
# for the skills a user rarely uses, which is exactly where a stale index bites.
EPHEMERAL_SOURCE_TYPES: tuple[str, ...] = ("conversation", "memory_file", "channel_memory")

# Rows of dated files, which start their file's day at 00:00:00.
_DATED_FILE_TYPES_SQL = "('memory_file', 'channel_memory')"


def cleanup_old_chunks(
    conn: sqlite3.Connection,
    user_id: str,
    retention_days: int,
    source_types: tuple[str, ...] | None = None,
) -> int:
    """Take ephemeral chunks older than `retention_days` out of what `user_id`
    reads. Returns the rows it loses.

    Through `release_chunk_ids`, so a room and its members each keep a shared
    turn for their own retention. `retention_days <= 0` is a no-op (matches the
    existing convention used by `cleanup_old_memory_files`).

    A dated file is deleted by its name in its user's time zone, which can be a
    day behind UTC, and its rows go with it in `reindex_dated_files`. Rows of
    those types therefore get until the day before the cutoff here, or a file
    that is still there would lose its rows and be indexed again.
    """
    if retention_days <= 0:
        return 0
    if source_types is None:
        source_types = EPHEMERAL_SOURCE_TYPES
    if not source_types:
        return 0

    # SQLite's `datetime('now')` (used by the `created_at` column default)
    # produces `'YYYY-MM-DD HH:MM:SS'` — SPACE separator, second precision.
    # Python's `isoformat()` would use a `'T'` separator with microseconds,
    # which lex-compares as GREATER than the space form for any same-date row
    # (`' '` < `'T'`), so up to 24 hours of rows on the cutoff day get
    # incorrectly classified as "old". Use `strftime` to match SQLite exactly.
    oldest = (datetime.now(timezone.utc) - timedelta(days=retention_days)).replace(tzinfo=None)
    cutoff = oldest.strftime("%Y-%m-%d %H:%M:%S")
    file_cutoff = (oldest.date() - timedelta(days=1)).isoformat()

    placeholders = ",".join("?" * len(source_types))
    reads, params = _reads_sql([user_id])
    rows = conn.execute(
        f"SELECT id FROM memory_chunks "
        f"WHERE {reads} AND source_type IN ({placeholders}) "
        f"AND created_at < CASE WHEN source_type IN {_DATED_FILE_TYPES_SQL} THEN ? ELSE ? END",
        (*params, *source_types, file_cutoff, cutoff),
    ).fetchall()
    chunk_ids = [r[0] for r in rows]
    if not chunk_ids:
        return 0

    release_chunk_ids(conn, user_id, chunk_ids)
    conn.commit()
    return len(chunk_ids)


def channel_chunk_tokens(conn: sqlite3.Connection) -> list[str]:
    """The room tokens with rows a `channel:<token>` namespace reads.

    For the channel retention pass, which must reach a room that has indexed
    turns but no memory folder (ISSUE-1079).
    """
    rows = conn.execute(
        "SELECT substr(user_id, 9) FROM memory_chunks "
        "WHERE user_id LIKE 'channel:%' AND length(user_id) > 8 "
        "UNION SELECT substr(room_namespace, 9) FROM memory_chunks "
        "WHERE room_namespace LIKE 'channel:%' AND length(room_namespace) > 8"
    ).fetchall()
    return [r[0] for r in rows]


_PURGE_COMMIT_SOURCES = 1000


def _program_output_arms(conn: sqlite3.Connection) -> dict[str, list[str]]:
    """The conversation sources each purge arm matches, as ``source_id``.

    ``program_task``: the source's task row still exists and ran a skill or a
    command. ``feeds_envelope``: the first chunk is the feeds poller's JSON
    envelope and no surviving row says a model wrote it; this is how the many
    sources whose rows task retention has deleted are found.
    """
    from .. import db

    program = conn.execute(
        "SELECT DISTINCT m.source_id FROM memory_chunks m "
        "WHERE m.source_type = 'conversation' AND EXISTS ("
        "SELECT 1 FROM tasks t WHERE t.id = CAST(m.source_id AS INTEGER) "
        f"AND NOT {db.answered_by_model_sql('t')}) "
        "ORDER BY m.source_id",
    ).fetchall()
    envelope = conn.execute(
        "SELECT DISTINCT m.source_id FROM memory_chunks m "
        "WHERE m.source_type = 'conversation' AND m.chunk_index = 0 "
        "AND m.content LIKE 'Bot: {%' "
        "AND m.content LIKE '%\"polled\":%' AND m.content LIKE '%\"new_entries\":%' "
        "AND NOT EXISTS ("
        "SELECT 1 FROM tasks t WHERE t.id = CAST(m.source_id AS INTEGER) "
        f"AND {db.answered_by_model_sql('t')}) "
        "ORDER BY m.source_id",
    ).fetchall()
    return {
        "program_task": [r[0] for r in program],
        "feeds_envelope": [r[0] for r in envelope],
    }


def purge_program_output(
    conn: sqlite3.Connection, *, apply: bool, samples: int = 3,
) -> dict:
    """Find, and with ``apply`` delete, conversation chunks holding a program's output.

    ISSUE-987: releases before it indexed skill and command tasks' results, the
    feeds poller's JSON above all. A matched source is a task, and loses every
    chunk in every namespace: a long envelope's continuation chunks go with its
    first, also where the room holds one in a row of its own. Without ``apply``
    nothing is written, and the report gives counts per arm and a few chunk
    heads to check the match against before a real run. The file keeps its size
    until a `VACUUM`; the freed pages are reused by later inserts.
    """
    arms = _program_output_arms(conn)
    # Insertion order is the order they are deleted in.
    stats: dict[str, list[tuple[int, int]]] = {s: [] for sources in arms.values() for s in sources}
    # One scan rather than a read per source: no index leads on `source_id`.
    for chunk_id, source_id, size in conn.execute(
        "SELECT id, source_id, LENGTH(content) FROM memory_chunks "
        "WHERE source_type = 'conversation' AND source_id IN (SELECT value FROM json_each(?)) "
        "ORDER BY chunk_index, id",
        (json.dumps(list(stats)),),
    ):
        stats[source_id].append((chunk_id, size or 0))

    report: dict = {"applied": apply, "arms": {}}
    for arm, sources in arms.items():
        heads = []
        for source_id in sources[:max(samples, 0)]:
            # Empty where a running daemon deleted the source since it matched.
            first_id = stats[source_id][0][0] if stats[source_id] else None
            row = conn.execute(
                "SELECT user_id, content FROM memory_chunks WHERE id = ?", (first_id,),
            ).fetchone()
            if row is None:
                continue
            head = " ".join(row[1].split())[:120]
            heads.append({"namespace": row[0], "source_id": source_id, "head": head})
        report["arms"][arm] = {
            "sources": len(sources),
            "chunks": sum(len(stats[s]) for s in sources),
            "text_bytes": sum(size for s in sources for _id, size in stats[s]),
            "samples": heads,
        }
    report["sources"] = len(stats)
    report["chunks"] = sum(len(chunks) for chunks in stats.values())
    report["text_bytes"] = sum(size for chunks in stats.values() for _id, size in chunks)

    deleted = 0
    if apply:
        pending: list[int] = []
        for done, chunks in enumerate(stats.values(), start=1):
            pending.extend(chunk_id for chunk_id, _size in chunks)
            # Committed in batches so the daemon's writers are not held off
            # for the whole run.
            if done % _PURGE_COMMIT_SOURCES == 0:
                delete_chunk_ids(conn, pending)
                conn.commit()
                deleted += len(pending)
                pending = []
        delete_chunk_ids(conn, pending)
        conn.commit()
        deleted += len(pending)
    report["deleted_chunks"] = deleted
    return report


def index_conversation(
    conn: sqlite3.Connection,
    user_id: str,
    task_id: int | str,
    prompt: str,
    result: str,
    metadata: dict | None = None,
    topic: str | None = None,
    entities: list[str] | None = None,
    valid_until: str | None = None,
    speaker: str = "User",
    *,
    room_namespace: str | None = None,
    created_at: str | None = None,
) -> int:
    """Index a conversation (prompt + result) into memory chunks.

    Returns number of rows inserted.

    `room_namespace` (``channel:<token>``) is the room that reads the turn too.
    Pass it rather than indexing the turn a second time under the room.

    `valid_until` sets an episode window on the conversation's chunks
    (ISSUE-109 #2) — pass it when the exchange is about a time-boxed episode.

    `speaker` labels the prompt half. It defaults to the user because that is
    what a prompt normally is, but an email turn may have been written by an
    external contact — an indexed chunk is recalled straight back into a later
    prompt, so a wrong label here is the ISSUE-226 defect with a longer half-life.

    `created_at` is when the turn ended. Pass it for a turn that is not indexed
    as it ends; None is now.
    """
    source_id = str(task_id)

    # Combine prompt and result into indexable text
    parts = []
    if prompt:
        parts.append(f"{speaker}: {prompt}")
    if result:
        parts.append(f"Bot: {result}")
    text = "\n\n".join(parts)

    chunks = chunk_text(text)
    meta = metadata or {}
    meta["task_id"] = source_id
    return _insert_chunks(conn, user_id, "conversation", source_id, chunks, meta,
                          topic=topic, entities=entities, valid_until=valid_until,
                          room_namespace=room_namespace, created_at=created_at)


def turn_readers(
    conn: sqlite3.Connection, config, task,
) -> tuple[str | None, str | None, str]:
    """Which namespaces read ``task``'s turn, and who its prompt is labelled as.

    ``(user, room, speaker)``, each reader None where it must not hold the turn.
    A guest's or a correspondent's turn is the host's by authority only, never
    by memory (multiplayer D2): nothing they wrote is recalled back into the
    host's own private tasks. A correspondent's text stays in the thread room's
    namespace, for the host's later turns there; their own later turns recall
    nothing. A job answering a stranger's mail is recalled nowhere.
    """
    from ..mail.support import own_addresses
    from ..rooms.scopes import in_job_mail_posture, turn_author
    from .sleep_cycle import speaker_labels

    # An indexed chunk is recalled into a later prompt, so it must not label an
    # external contact's mail as the user's own words (ISSUE-226).
    speaker = speaker_labels(conn, config, [task]).get(task.id, "User")
    author = turn_author(conn, task, own_addresses=own_addresses(config, task.user_id))
    if in_job_mail_posture(conn, task):
        return None, None, speaker
    room = None
    if task.conversation_token and author != "guest":
        room = f"channel:{task.conversation_token}"
    return (task.user_id if author == "own" else None), room, speaker


def turn_answer(conn: sqlite3.Connection, task_id: int, result: str | None) -> str:
    """What a turn answered, with the answers it asked for approval in."""
    from .. import db
    from ..confirmations import indexed_answer

    parked = db.parked_answers(conn, [task_id]).get(task_id, ())
    return indexed_answer(parked, result)


def _index_closed_question(conn: sqlite3.Connection, config, task_id: int) -> bool:
    from .. import db
    from ..executor import without_transcript_notes

    answer = turn_answer(conn, task_id, None)
    task = db.get_task(conn, task_id) if answer else None
    if task is None:
        return False
    if task.conversation_token and db.room_is_deleted(conn, task.conversation_token):
        return False
    reader, room, speaker = turn_readers(conn, config, task)
    namespace = reader or room
    if namespace is None:
        return False
    return index_conversation(
        conn, namespace, task_id, without_transcript_notes(task.prompt), answer,
        speaker=speaker, room_namespace=room if reader else None,
        created_at=task.completed_at,
    ) > 0


def index_closed_questions(
    conn: sqlite3.Connection,
    config,
    *,
    since_days: int,
    user_id: str | None = None,
    tried: set[int] | None = None,
) -> int:
    """Index the turns that ended on a question nobody approved.

    The auto-index runs when a task completes, and these never do. Returns the
    number of turns indexed. A turn that already has chunks is passed over, and
    so is one in ``tried``, which collects every turn looked at: identical text
    is stored once, so a turn can be indexed and still have no chunk. One that
    raised is not collected, and does not stop the turns after it.
    """
    from .. import db

    only_user = "" if user_id is None else "AND user_id = ? "
    rows = conn.execute(
        "SELECT id FROM tasks WHERE status IN ('cancelled', 'failed') "
        "AND confirmation_prompt IS NOT NULL AND private_park = 0 "
        "AND completed_at >= datetime('now', ?) "
        f"{only_user}AND incognito = 0 AND heartbeat_silent = 0 "
        f"AND {db.TURN_KEPT_SQL} AND {db.answered_by_model_sql()} "
        "AND NOT EXISTS (SELECT 1 FROM memory_chunks WHERE source_type = 'conversation' "
        "AND source_id = CAST(tasks.id AS TEXT)) ORDER BY id",
        (f"-{int(since_days)} days", *(() if user_id is None else (user_id,))),
    ).fetchall()
    indexed = 0
    for (task_id,) in rows:
        if tried is not None and task_id in tried:
            continue
        try:
            indexed += _index_closed_question(conn, config, task_id)
        except Exception as e:
            conn.rollback()
            logger.debug("Task %d: closed question not indexed: %s", task_id, type(e).__name__)
            continue
        if tried is not None:
            tried.add(task_id)
    return indexed


def source_path(file_path: str | os.PathLike[str]) -> str:
    """The one spelling a file gets as a ``source_id``.

    ``index_file`` keys both its insert and the delete that makes the insert a
    *replacement* on this string, so two callers naming one file two ways
    record two keys for it and neither pass can replace what the other wrote
    (ISSUE-452). They did: the ``memory_search`` CLI resolves its argument
    before dispatch, while ``reindex_all`` and the sleep cycle build paths from
    the configured mount, and a mount reached through a symlink — a supported
    shape — makes those different strings for the same bytes. Resolving here
    rather than at the call sites is what keeps the next caller honest.

    A symlink at the *leaf* collapses onto its target's key, so two names for
    one file are one source and the last pass to index either wins. That is the
    same rule one level down and is intended; nothing here reads through a link
    it would not already have read, since the content arrives as an argument.

    ``os.path.realpath`` rather than ``Path.resolve``, for
    ``repos_relocate._real``'s reasons: it resolves the components that exist
    and keeps the rest, so a file the caller is about to write indexes under
    the same spelling as one already on disk. Both of its failures return the
    path as given rather than raising — ``OSError``, and ``ValueError`` on an
    embedded NUL — because a raise here would take out a whole reindex pass
    over one bad name, and ``resolve`` additionally raises ``RuntimeError`` on
    a symlink loop, which is two commands to make inside a workspace that is
    bound read-write into the user's own sandbox.
    """
    if not str(file_path):
        # `realpath("")` is the process cwd, which is nobody's memory file and
        # which `executor`'s last-use stamp would later `os.utime`.
        return ""
    try:
        return os.path.realpath(file_path)
    except (OSError, ValueError):
        return str(file_path)


def index_file(
    conn: sqlite3.Connection,
    user_id: str,
    file_path: str,
    content: str,
    source_type: str = "memory_file",
    topic: str | None = None,
    entities: list[str] | None = None,
    topic_per_chunk: list[str | None] | None = None,
    valid_until_per_chunk: list[str | None] | None = None,
    *,
    created_at: str | None = None,
) -> int:
    """Index a file's content, replacing any existing chunks for that source.

    Returns number of chunks inserted.

    `topic_per_chunk` (when provided) overrides `topic` per-chunk. Length
    must match the chunk count produced by `chunk_text(content)` — callers
    that build per-chunk topics should chunk first, then pass the resulting
    aligned list. Used by the sleep cycle to attach per-task topics derived
    from `ref:N` markers to their containing chunks.

    `valid_until_per_chunk` (same length contract) sets a per-chunk episode
    window (ISSUE-109 #2) so a chunk whose episode has closed self-suppresses
    from recall. Used by the sleep cycle to propagate episodic facts' close
    dates to the bullets they were extracted from.

    `created_at` is the day the file is about, for a dated memory: the day in
    its name. None is now.

    ``file_path`` is recorded as its :func:`source_path`, whatever spelling the
    caller passed, and the file's old rows go first through
    :func:`delete_file_chunks`.
    """
    delete_file_chunks(conn, user_id, file_path, source_type)
    file_path = source_path(file_path)

    chunks = chunk_text(content)
    meta = {"file_path": file_path}
    return _insert_chunks(
        conn, user_id, source_type, file_path, chunks, meta,
        topic=topic, entities=entities, topic_per_chunk=topic_per_chunk,
        valid_until_per_chunk=valid_until_per_chunk, created_at=created_at,
    )


def delete_file_chunks(
    conn: sqlite3.Connection, user_id: str, file_path: str, source_type: str,
) -> int:
    """Delete every row `index_file` keeps for one file. Returns the count.

    Also the whole of the work for a durable file that is gone or blank
    (USER.md, CHANNEL.md): those types are outside EPHEMERAL_SOURCE_TYPES, so
    nothing else ever removes their rows (ISSUE-1094).

    Two deletes rather than one: the first clears the file's rows under its
    :func:`source_path`, and the second — conditional, see the comment on it —
    clears rows an older version wrote under the caller's own spelling.
    """
    given = str(file_path)
    file_path = source_path(file_path)
    deleted = _delete_source_chunks(conn, user_id, source_type, file_path)
    if given != file_path and os.path.isabs(given):
        # Any rows under the caller's own spelling — which on a deployment that
        # predates ISSUE-452 is where this file's rows are. Nothing writes that
        # key now, so the delete above misses them and no later pass can reach
        # them: the next edit inserts the new version beside a superseded one
        # that is searchable for good. Clearing it here heals each file as it is
        # reindexed, which is what makes a one-off pass over the table
        # unnecessary. Measured on an upgrade: without this, one stale row
        # survives every subsequent reindex.
        #
        # "Any rows" is the literal behaviour and it is wider than the upgrade
        # case: where a directory holds both a link and its target, the link's
        # own rows go when either is indexed. That follows from one file having
        # one key, which is the whole point above.
        #
        # Only for an absolute `given`, where `realpath` makes the two spellings
        # the same file as a fact about the filesystem. A relative one resolves
        # against the process cwd, so rows under it may name something else.
        deleted += _delete_source_chunks(conn, user_id, source_type, given)
    return deleted


def reindex_skill_overlays(
    conn: sqlite3.Connection, config, user_id: str
) -> tuple[int, int]:
    """Reindex a user's per-skill overlays. Returns `(files, chunks)`.

    A rule that moved out of USER.md and into `config/skills/<name>.md` is in
    the prompt only on a task that selected that skill, so without these rows
    "why does the bot always do X" returns nothing and the rule is effectively
    lost. Durable, like `user_memory` — deliberately outside
    EPHEMERAL_SOURCE_TYPES, since it refreshes on edit rather than aging out.

    Three properties this has to keep, each of which was a defect found in
    review of the first version.

    **Containment.** The directory sits under `{mount}/Users/{user_id}`, which
    `build_bwrap_cmd` binds read-write into that user's own sandbox, so
    `config` and `skills` are both entries a task can replace with a symlink.
    `read_overlay_bytes`' `O_NOFOLLOW` covers only the overlay file, and the
    files at the far end of a redirected directory are ordinary regular files
    that pass it — measured indexing a file from outside the mount, which
    `!search` then reads straight back. `contained_overlay_dir` is the same
    rule the loader and the memory CLI apply, and the resolved path is what is
    walked.

    **Only what binds is indexed — with one deliberate exception.** A file
    named for a skill that does not exist, one for a denylisted skill, or one
    past the loading cap reaches no prompt at all, so indexing it would have
    search return a rule that is not in any prompt — the failure the
    delete-on-empty path exists to prevent, arrived at from the other side.
    `doctor`'s `config.skill_overlays` is what reports such a file; search
    declines to pretend it is live.

    The exception is `effective_disabled_skills`, which is **not** passed to
    `inspect_overlay` here, so an overlay for a skill the operator or the user
    switched off stays indexed while `skills overlays` reports it
    `binds: false, reason: skill_disabled`. That is ISSUE-341 item 1 and it is
    left standing on purpose: a disabled skill is a reversible state, and a
    user who asks "why does the bot always do X" about a rule they wrote should
    find it rather than be told nothing exists. The three gates above are
    permanent properties of the file; this one is a setting.

    **This is the only automatic indexing an overlay gets** (ISSUE-343). The
    memory CLI used to re-index on each of its own writes, and that seam went
    with the write verbs — it never covered the authoring mode the file is
    actually for, since a user editing `config/skills/<name>.md` in a text
    editor called no CLI. A full directory pass covers both by construction,
    which is why the two callers are `reindex_all` and the nightly sleep cycle
    rather than anything on a write path.

    **Rows for a vanished file go.** Unlike USER.md, an overlay is a file the
    workflow deletes — the memory CLI removes one whose last bullet goes, and a
    user can delete or rename one over Nextcloud, where nothing calls the CLI.
    `skill_overlay` is outside EPHEMERAL_SOURCE_TYPES, so `cleanup_old_chunks`
    will never reclaim those rows and they would stay searchable forever.

    The import is function-local because only this function needs the skill
    loader, and this module is on the executor's recall path.
    """
    from istota.skills._loader import (
        OVERLAY_MAX_BYTES,
        OVERLAY_UNREADABLE,
        contained_overlay_dir,
        inspect_overlay,
        load_skill_index,
        open_overlay_dir,
        read_overlay_bytes,
    )
    from istota.storage import workspace_mount_problem  # noqa: PLC0415 - import cycle

    # `has_workspace` before the join, not after: `workspace_path` is None
    # without a workspace and `None / "Users/…"` is a TypeError. This
    # was survivable while the only caller was a hand-run `memory_search
    # reindex`; it is now on a scheduler cadence, where the raise would be
    # swallowed by the caller's own `except Exception` and reported nowhere.
    if not getattr(config, "has_workspace", False):
        return 0, 0
    bot_dir = getattr(config, "bot_dir_name", "")
    if not bot_dir:
        return 0, 0
    user_root = config.workspace_path / f"Users/{user_id}"
    if workspace_mount_problem(config) is not None:
        return 0, 0
    overlay_dir = contained_overlay_dir(
        user_root / bot_dir / "config" / "skills", user_root
    )
    if overlay_dir is None:
        return 0, 0
    if not overlay_dir.is_dir():
        if _overlay_folder_is_gone(user_root, bot_dir):
            for stale in _stale_overlay_sources(conn, user_id, set()):
                _delete_source_chunks(conn, user_id, "skill_overlay", stale)
        return 0, 0

    try:
        known = load_skill_index(
            config.skills_dir, bundled_dir=getattr(config, "bundled_skills_dir", None)
        )
    except Exception as e:  # noqa: BLE001 - a reindex is best-effort per source
        logger.warning("skill overlay reindex skipped, no skill index: %s", e)
        return 0, 0

    # The containment answer above is a comparison of resolved paths, and it
    # stops being true the moment anything moves. Everything from here reads
    # through an fd instead, so the directory that passed is the directory that
    # is walked (ISSUE-341 item 3). `overlay_dir` stays in use below and is no
    # longer the security gate: it is the *path spelling* the index keys on.
    # It is the `realpath`. There is no per-write path left to agree with —
    # ISSUE-343 retired the overlay write verbs and this pass is now the only
    # writer of `skill_overlay` rows — but the spelling still matters across
    # runs of this function, since a row keyed on the raw configured path
    # would be reaped as stale by the next pass on a symlinked mount.
    dir_fd = open_overlay_dir(user_root, bot_dir, "config", "skills")
    if dir_fd is None:
        # `contained_overlay_dir` just passed and this did not, so the two
        # disagree — which they can, deliberately: it resolves symlinks and
        # accepts one landing inside the user root, while the fd walk refuses a
        # symlink at any component. The prompt loader takes the permissive
        # answer, so on that layout an overlay reaches every prompt for its
        # skill and is invisible to `!search` for good, and the reap below is
        # skipped so old rows persist too. Say so once rather than going quiet.
        logger.warning(
            "skill overlay reindex skipped for %s: the overlay directory passed "
            "containment but could not be opened without following a symlink",
            user_id,
        )
        return 0, 0

    files = chunks = 0
    live: set[str] = set()
    try:
        try:
            # No dotfile filter: `Path.glob("*.md")`, which this replaced and
            # which `doctor` and `skills overlays` still use, matches them, and
            # three listings of one directory disagreeing is the drift this
            # module keeps being bitten by. A dotfile cannot bind anyway
            # (`.developer.md` is the skill `.developer`), so it changes
            # nothing beyond keeping the three the same.
            with os.scandir(dir_fd) as entries:
                names = sorted(e.name for e in entries if e.name.endswith(".md"))
        except OSError:
            return 0, 0
        for name in names:
            path = overlay_dir / name
            found = inspect_overlay(
                path, known_skills=known, max_read_bytes=OVERLAY_MAX_BYTES,
                dir_fd=dir_fd,
            )
            if found.reason == OVERLAY_UNREADABLE:
                # "This pass could not read it", which is not "it is gone".
                # An EACCES or an EIO here would otherwise drop the file out
                # of `live` and have the reap below delete rules the user can
                # still see on disk, permanently — the file is not rewritten,
                # so nothing indexes it again. Held rather than reindexed:
                # there are no bytes to index either.
                live.add(str(path))
                continue
            if not found.binds:
                continue
            raw, refusal, _size = read_overlay_bytes(
                path, max_bytes=OVERLAY_MAX_BYTES, dir_fd=dir_fd
            )
            if refusal == OVERLAY_UNREADABLE:
                live.add(str(path))  # as above: it read a moment ago
                continue
            if refusal is not None or not raw:
                continue
            try:
                content = raw.decode("utf-8")
            except UnicodeDecodeError:
                continue
            live.add(str(path))
            n = index_file(conn, user_id, str(path), content, "skill_overlay")
            if n > 0:
                files += 1
                chunks += n
    finally:
        os.close(dir_fd)

    for stale in _stale_overlay_sources(conn, user_id, live):
        _delete_source_chunks(conn, user_id, "skill_overlay", stale)
    return files, chunks


def _overlay_folder_is_gone(user_root: Path, bot_dir: str) -> bool:
    """Whether ``config/skills`` was deleted, rather than not reachable: absent
    from a ``config`` folder that opens."""
    from istota.storage import open_walked_dir  # noqa: PLC0415 - import cycle

    fd, _absent = open_walked_dir(user_root, bot_dir, "config")
    if fd is None:
        return False
    os.close(fd)
    fd, absent = open_walked_dir(user_root, bot_dir, "config", "skills")
    if fd is not None:
        os.close(fd)
    return absent


def _stale_overlay_sources(
    conn: sqlite3.Connection, user_id: str, live: set[str]
) -> list[str]:
    """Indexed `skill_overlay` sources for `user_id` that no longer bind.

    Scoped by ``source_type`` and ``user_id`` and compared against the set just
    walked, so a row is dropped only when this pass positively established that
    its file is gone, or is there and reaches no prompt. A pass that walked
    nothing — no mount, no directory, an unreadable skill index — returns
    before reaching here rather than arriving with an empty ``live`` set, which
    would read as "every overlay was deleted".

    "Positively established" is doing real work and the caller keeps its half:
    a file whose *read* failed this pass is added to ``live`` anyway, because
    an ``EACCES`` or an ``EIO`` is a fact about the pass and not about the
    file, and reaping on one deletes rules the user can still see on disk with
    nothing left to index them again.
    """
    rows = conn.execute(
        "SELECT DISTINCT source_id FROM memory_chunks "
        "WHERE user_id = ? AND source_type = 'skill_overlay'",
        (user_id,),
    ).fetchall()
    return [r[0] for r in rows if r[0] not in live]


def delete_turn_chunks(conn: sqlite3.Connection, task_id: int) -> None:
    """Every namespace's chunks of one task's exchange. Leaves the commit to
    the caller."""
    rows = conn.execute(
        "SELECT id FROM memory_chunks "
        "WHERE source_type = 'conversation' AND source_id = ?",
        (str(task_id),),
    ).fetchall()
    delete_chunk_ids(conn, [r[0] for r in rows])


def delete_room_chunks(
    conn: sqlite3.Connection,
    refs: list[str],
    *,
    turn_ids: Collection[int] = (),
    shown_ids: Collection[int] = (),
) -> int:
    """Every chunk of a deleted room. Leaves the commit to the caller.

    ``refs`` are the room's tokens: everything their ``channel:`` namespaces
    read goes, and so does each turn indexed there or named by ``turn_ids``,
    under whichever user it was indexed, a former member included
    (ISSUE-1407). Whole rows go, for their other reader too. ``shown_ids`` are
    turns the room's transcript holds whose task row is gone, so nothing says
    outright which room they ran in; one indexed for another room stays.

    One scan rather than a delete per turn, since no index leads on
    ``source_id``.
    """
    namespaces = {f"channel:{ref}" for ref in refs}
    turns = conn.execute(
        "SELECT id, source_id, user_id, room_namespace FROM memory_chunks "
        "WHERE source_type = 'conversation'",
    ).fetchall()
    here: set[str] = set()
    elsewhere: set[str] = set()
    for _id, source_id, *readers in turns:
        for reader in readers:
            if reader in namespaces:
                here.add(source_id)
            elif reader and reader.startswith("channel:"):
                elsewhere.add(source_id)
    gone = here | {str(i) for i in turn_ids} | ({str(i) for i in shown_ids} - elsewhere)
    chunk_ids = {r[0] for r in turns if r[1] in gone}
    for namespace in namespaces:
        reads, params = _reads_sql([namespace])
        chunk_ids.update(r[0] for r in conn.execute(
            f"SELECT id FROM memory_chunks WHERE {reads}", params,
        ))
    delete_chunk_ids(conn, sorted(chunk_ids))
    return len(chunk_ids)


def forget_deleted_rooms(conn: sqlite3.Connection) -> int:
    """Remove what rooms deleted before ISSUE-1407 left in the index, and what
    a turn indexed while its room was being deleted. Returns chunks removed.

    Only rooms `db.room_is_deleted` is certain of. Their own namespace names
    their turns, which is how the members' copies are found; one whose room
    copy retention has already pruned cannot be told from any other old turn
    and stays.
    """
    from .. import db

    deleted = [t for t in channel_chunk_tokens(conn) if db.room_is_deleted(conn, t)]
    if not deleted:
        return 0
    removed = delete_room_chunks(conn, deleted)
    conn.commit()
    logger.info("Dropped %d chunks of %d deleted room(s)", removed, len(deleted))
    return removed


def forget_unposted_jobs(conn: sqlite3.Connection) -> int:
    """Take each job and briefing a shared room was not given the answer of out
    of what the room reads. Returns the rows it loses.

    The scheduler gives the room no such turn; these are from an earlier
    release, or from when the room was one person's own. Only the room's
    namespace: its owner still reads it. One whose task row retention deleted
    cannot be told from a conversation turn and stays too, for
    `db.drop_unshown_turns` to hide.
    """
    from .. import db

    unposted: dict[str, list[int]] = {}
    for token in channel_chunk_tokens(conn):
        # A room whose people could not be read counts as shared, and may not be.
        if db.roster_unknown(conn, token) or not db.others_read_room(conn, token):
            continue
        namespace = f"channel:{token}"
        reads, params = _reads_sql([namespace])
        by_task: dict[int, list[int]] = {}
        for chunk_id, source_id in conn.execute(
            f"SELECT id, source_id FROM memory_chunks "
            f"WHERE {reads} AND source_type = 'conversation'", params,
        ):
            if str(source_id).isdigit():
                by_task.setdefault(int(source_id), []).append(chunk_id)
        task_ids = sorted(by_task)
        for start in range(0, len(task_ids), _DELETE_BATCH):
            batch = task_ids[start:start + _DELETE_BATCH]
            for task_id in db.unposted_jobs(
                conn, token, batch, source_types=db.JOB_SOURCE_TYPES,
            ):
                unposted.setdefault(namespace, []).extend(by_task[task_id])
    if not unposted:
        return 0
    for namespace, chunk_ids in unposted.items():
        release_chunk_ids(conn, namespace, sorted(chunk_ids))
    conn.commit()
    removed = sum(len(chunk_ids) for chunk_ids in unposted.values())
    logger.info("Dropped %d chunks of jobs shared rooms were not shown", removed)
    return removed


_FOLD_BATCH = 200
# A writer waiting for the lock looks again every 100 ms, so a shorter gap
# between two batches could pass it by until it gives up.
_FOLD_PAUSE_SECONDS = 0.12

# `user_row` and `room_row` are one chunk of one turn, and `fold_room_copies`
# may join them.
_TWINS_SQL = """
    user_row.source_type = 'conversation' AND room_row.source_type = 'conversation'
    AND room_row.user_id LIKE 'channel:%' AND user_row.user_id NOT LIKE 'channel:%'
    AND user_row.room_namespace IS NULL AND room_row.room_namespace IS NULL
    AND user_row.source_id = room_row.source_id
    AND user_row.chunk_index = room_row.chunk_index
    AND user_row.content_hash = room_row.content_hash
    AND user_row.topic IS room_row.topic
    AND user_row.entities IS room_row.entities
    AND user_row.valid_from IS room_row.valid_from
    AND user_row.valid_until IS room_row.valid_until
    AND user_row.metadata_json IS room_row.metadata_json
    AND ABS(strftime('%s', user_row.created_at) - strftime('%s', room_row.created_at)) <= 3600
    AND NOT EXISTS (
        SELECT 1 FROM memory_chunks AS other
        WHERE other.room_namespace = room_row.user_id AND other.content_hash = room_row.content_hash)
"""


def _vector_of(conn: sqlite3.Connection, chunk_id: int) -> bytes | None:
    row = conn.execute(
        "SELECT embedding FROM memory_chunks_vec WHERE chunk_id = ?", (chunk_id,),
    ).fetchone()
    return row[0] if row else None


def _fold_pair(conn: sqlite3.Connection, user_row: int, room_row: int, has_vec: bool) -> bool:
    """Fold one pair if it still is one. Inside the batch's transaction."""
    twins = conn.execute(
        "SELECT room_row.user_id FROM memory_chunks AS user_row, memory_chunks AS room_row "
        f"WHERE user_row.id = ? AND room_row.id = ? AND {_TWINS_SQL}", (user_row, room_row),
    ).fetchone()
    if twins is None:
        return False
    if has_vec and _vector_of(conn, user_row) is None:
        vector = _vector_of(conn, room_row)
        if vector is not None:
            conn.execute(
                "INSERT INTO memory_chunks_vec (chunk_id, embedding) VALUES (?, ?)",
                (user_row, vector))
    delete_chunk_ids(conn, [room_row])
    # `delete_chunk_ids` passes over a vector it could not delete.
    if has_vec and _vector_of(conn, room_row) is not None:
        raise sqlite3.OperationalError("a folded row's vector could not be deleted")
    conn.execute("UPDATE memory_chunks SET room_namespace = ? WHERE id = ?", (twins[0], user_row))
    return True


def fold_room_copies(conn: sqlite3.Connection) -> int:
    """Make one row of each room turn that is still stored as two, its user's
    and its room's. Returns the rows folded.

    Releases before `room_namespace` wrote every room turn that way, and
    `reindex_all` still can. The user's row stays and the room reads it, so no
    namespace gains or loses a turn. A pair that `_TWINS_SQL` refuses stays as
    two rows, which every reader handles: rows that differ in what recall shows
    or filters on, rows written more than an hour apart (one was indexed again
    later, and its reader would lose the turn on the other's date), and a text
    the room reads through another row already, which an older release run on
    this table leaves and the unique index would refuse.

    `conn` must have no transaction open. Each batch reads its rows again under
    the write lock and commits on its own; an error rolls back its batch and is
    raised, and the next run goes on from there.
    """
    has_vec = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE name = 'memory_chunks_vec'").fetchone() is not None
    # Without it a row could go and its vector would stay.
    if has_vec and not enable_vec_extension(conn):
        return 0
    pairs = [tuple(r) for r in conn.execute(
        "SELECT user_row.id, room_row.id FROM memory_chunks AS user_row, memory_chunks AS room_row "
        f"WHERE {_TWINS_SQL} ORDER BY room_row.id, user_row.id")]
    folded = 0
    try:
        for start in range(0, len(pairs), _FOLD_BATCH):
            if start:
                time.sleep(_FOLD_PAUSE_SECONDS)
            conn.execute("BEGIN IMMEDIATE")
            try:
                done = sum(
                    _fold_pair(conn, user_row, room_row, has_vec)
                    for user_row, room_row in pairs[start:start + _FOLD_BATCH])
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
            folded += done
    finally:
        if folded:
            logger.info("Folded %d room copies into their users' rows in the memory index", folded)
    return folded


def reindex_durable_file(
    conn: sqlite3.Connection,
    user_id: str,
    file_path: str,
    source_type: str,
    content: str | None,
    refusal: str | None,
) -> int:
    """Re-index USER.md or CHANNEL.md from a hardened read's ``(text, refusal)``.

    A missing or blank file clears its rows, since nothing ages a durable type
    out (ISSUE-1094). A refused read — a link, a FIFO, a file too large — is
    not an absence: the rows stay and the refusal is logged.
    """
    if refusal is not None:
        logger.warning(
            "memory reindex skipped %s for %s: read refused (%s), old rows kept",
            file_path, user_id, refusal,
        )
        return 0
    if not (content and content.strip()):
        delete_file_chunks(conn, user_id, file_path, source_type)
        return 0
    return index_file(conn, user_id, file_path, content, source_type)


def prune_other_sources(
    conn: sqlite3.Connection,
    user_id: str,
    source_type: str,
    keep_source_id: str | None,
) -> int:
    """Delete one user's chunks of a single-file source type, except one source.

    ``None`` keeps nothing. For a type with one file per namespace (a room's
    CHANNEL.md), so rows under another key cannot outlive the file.
    """
    rows = conn.execute(
        "SELECT id FROM memory_chunks WHERE user_id = ? AND source_type = ? "
        "AND (? IS NULL OR source_id != ?)",
        (user_id, source_type, keep_source_id, keep_source_id),
    ).fetchall()
    if not rows:
        return 0
    chunk_ids = [r[0] for r in rows]
    delete_chunk_ids(conn, chunk_ids)
    conn.commit()
    return len(chunk_ids)


def reindex_channel_memory(conn: sqlite3.Connection, user_id: str, channel_md: Path) -> int:
    """Re-index a room's CHANNEL.md under ``user_id`` (``channel:<token>``).

    A room has one durable file, and a task in the room can put a link at its
    name. `source_path` keys a link by its target, so rows indexed through a
    link before reads refused one sit under that target's path, outside
    retention and outside `delete_file_chunks`' keys, and stay searchable from
    the room (#1061). So every durable row not under the room's own key goes
    first. That key resolves the room's folder and not the leaf, so a link at
    the name cannot choose it; the room's own rows survive a refused read, as
    `reindex_durable_file` intends. Then `reindex_durable_file` as for USER.md.
    """
    from istota.storage import read_regular_file  # noqa: PLC0415 - import cycle

    content, refusal = read_regular_file(channel_md)
    own_key = os.path.join(os.path.realpath(channel_md.parent), channel_md.name)
    prune_other_sources(conn, user_id, "channel_memory_durable", own_key)
    return reindex_durable_file(
        conn, user_id, str(channel_md), "channel_memory_durable", content, refusal,
    )


def reindex_user_memory(conn: sqlite3.Connection, config, user_id: str) -> int:
    """Re-index one user's USER.md under ``user_memory``, as `reindex_all` and
    the daily `maintain_user_memory` pass do. Returns the chunks indexed.

    The memory CLI and a hand edit write the file and touch no index, and
    nothing ages a durable type out, so this is what takes a removed line out
    of search (ISSUE-1186).
    """
    from istota.storage import read_user_config_text  # noqa: PLC0415 - import cycle

    user_md = config.workspace_path / f"Users/{user_id}/{config.bot_dir_name}/config/USER.md"
    content, reason = read_user_config_text(config, user_id, "USER.md")
    return reindex_durable_file(
        conn, user_id, str(user_md), "user_memory", content, reason,
    )


def reindex_dated_files(
    conn: sqlite3.Connection,
    namespace: str,
    source_type: str,
    root: Path | None,
    parts: tuple[str, ...],
    *,
    index: bool = True,
    force: bool = False,
) -> tuple[int, int]:
    """Bring the rows of one ``memories/`` folder in line with its files.
    Returns ``(files, chunks)`` indexed.

    Search serves the rows, not the files, and the nightly write indexes only
    the file it wrote, so a dated memory deleted or corrected by hand kept its
    old text (ISSUE-1406). As `sleep_cycle.reindex_playbook_files` does: the
    rows of a file that is gone or blank are deleted, then, with ``index``, a
    file whose text differs from its rows is indexed again; ``force`` indexes
    every file. Deletes go first because rows are unique per ``content_hash``.

    Only what this pass established is gone goes. ``root`` has to open, the
    folder has to be there or absent rather than unopenable, and a file the
    listing leaves out is looked up by name. A file that cannot be stat'd or
    read keeps its rows. Whether the workspace itself can be trusted is the
    caller's question (`storage.workspace_mount_problem`).

    Rows of the same type under any other path, as `memory_search index file`
    makes, are not looked at.

    A row has the date in its file's name. One dated more than two days later
    has the day of a reindex, from an older release or `memory_search index
    file`, and gets the file's date, whatever ``index`` says (#1634).
    """
    from istota.storage import (  # noqa: PLC0415 - import cycle
        is_dated_memory_name,
        open_walked_dir,
        read_regular_file,
    )

    if root is None:
        return 0, 0
    folder = root.joinpath(*parts)
    real = source_path(folder)
    # Before the listing, so a file written and indexed while this runs is not
    # taken for a stale one. By name: rows can sit under either spelling.
    indexed: dict[str, set[str]] = {}
    for (source_id,) in conn.execute(
        "SELECT DISTINCT source_id FROM memory_chunks WHERE user_id = ? AND source_type = ?",
        (namespace, source_type),
    ).fetchall():
        parent, name = os.path.split(source_id)
        if parent in (real, str(folder)) and is_dated_memory_name(name):
            indexed.setdefault(name, set()).add(source_id)

    texts: dict[str, str] = {}
    held: set[str] = set()
    dir_fd, absent = open_walked_dir(root, *parts)
    if dir_fd is None:
        root_fd, _absent = open_walked_dir(root)
        if root_fd is None or not absent:
            if root_fd is not None:
                os.close(root_fd)
            return 0, 0
        os.close(root_fd)
    else:
        try:
            with os.scandir(dir_fd) as entries:
                names = {e.name for e in entries if is_dated_memory_name(e.name)}
            for name in sorted(names | set(indexed)):
                try:
                    st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                except OSError:
                    held.add(name)
                    continue
                if not stat.S_ISREG(st.st_mode):
                    continue
                text, refusal = read_regular_file(Path(name), dir_fd=dir_fd)
                if refusal is not None:
                    held.add(name)
                elif text and text.strip():
                    texts[name] = text
        except OSError as e:
            logger.warning("dated memory reindex skipped for %s: %s", namespace, e)
            return 0, 0
        finally:
            os.close(dir_fd)

    stale = [name for name in indexed if name not in texts and name not in held]
    for name in stale:
        for source_id in indexed[name]:
            _delete_source_chunks(conn, namespace, source_type, source_id)
    if stale:
        logger.info("Dropped %d dated memory file(s) gone from disk for %s", len(stale), namespace)
    _date_rows_by_file(
        conn, namespace, source_type,
        [s for name, sources in indexed.items() if name not in stale for s in sources],
    )
    if not index:
        return 0, 0

    # An edited file's rows go before any file is indexed: one of them can be
    # the only row of text another file still has.
    chunked = {name: chunk_text(text) for name, text in texts.items()}
    attached: dict[str, dict[str, tuple[str | None, str | None]]] = {}
    for name, chunks in chunked.items():
        rows = [
            row for source_id in indexed.get(name, ())
            for row in conn.execute(
                "SELECT content, topic, valid_until FROM memory_chunks "
                "WHERE user_id = ? AND source_type = ? AND source_id = ?",
                (namespace, source_type, source_id),
            )
        ]
        # The night's topic and episode end belong to a chunk's text, so a
        # chunk that is still there keeps them.
        attached[name] = {r[0]: (r[1], r[2]) for r in rows}
        if not set(attached[name]) <= set(chunks):
            for source_id in indexed.get(name, ()):
                _delete_source_chunks(conn, namespace, source_type, source_id)

    files = total = 0
    for name, chunks in sorted(chunked.items()):
        if not force and all(_is_indexed(conn, namespace, chunk) for chunk in chunks):
            continue
        marks = [attached[name].get(chunk, (None, None)) for chunk in chunks]
        n = index_file(
            conn, namespace, str(folder / name), texts[name], source_type,
            topic_per_chunk=[m[0] for m in marks],
            valid_until_per_chunk=[m[1] for m in marks],
            created_at=_file_day(name),
        )
        if n > 0:
            files += 1
            total += n
    return files, total


def _file_day(name: str) -> str:
    """The day in a ``YYYY-MM-DD.md`` name, which need not be a real one."""
    return name.removesuffix(".md")


def _date_rows_by_file(
    conn: sqlite3.Connection, namespace: str, source_type: str, sources: list[str],
) -> None:
    """Give rows of these dated files that are dated more than two days after
    their file the file's date. Commits, also when there are none."""
    # SQLite would read 2026-02-30 as a day in March.
    dated = [s for s in sources if _parse_day(_file_day(os.path.basename(s)))]
    if not dated:
        return
    moved = conn.execute(
        "UPDATE memory_chunks SET created_at = substr(source_id, -13, 10) || ' 00:00:00' "
        "WHERE user_id = ? AND source_type = ? AND source_id IN (SELECT value FROM json_each(?)) "
        "AND date(created_at) > date(substr(source_id, -13, 10), '+2 days')",
        (namespace, source_type, json.dumps(dated)),
    ).rowcount
    conn.commit()
    if moved:
        logger.info("Dated %d dated-memory rows by their file for %s", moved, namespace)


def _is_indexed(conn: sqlite3.Connection, namespace: str, chunk: str) -> bool:
    reads, params = _reads_sql([namespace])
    return conn.execute(
        f"SELECT 1 FROM memory_chunks WHERE content_hash = ? AND {reads}",
        (_content_hash(chunk), *params),
    ).fetchone() is not None


def reindex_room_dated_files(
    conn: sqlite3.Connection, config, token: str, *, index: bool = True, force: bool = False,
) -> tuple[int, int]:
    """`reindex_dated_files` for one room's ``Channels/<token>/memories``."""
    return reindex_dated_files(
        conn, f"channel:{token}", "channel_memory",
        config.workspace_path / "Channels", (token, "memories"),
        index=index, force=force,
    )


def room_folder_is_under_another_name(conn: sqlite3.Connection, config, token: str) -> bool:
    """Whether ``Channels/<token>`` is missing only because the room's folder
    has not been renamed yet.

    A renamed room's rows move to its new token before its folder does
    (`room_mount_reconcile`), so the missing folder is no deletion then. Once
    the folder has the new name, rows under an old one describe files that are
    not there, and recall reads them, so they are not held.
    """
    from .. import db
    from istota.storage import open_walked_dir  # noqa: PLC0415 - import cycle

    channels = config.workspace_path / "Channels"

    def is_there(name: str) -> bool:
        fd, absent = open_walked_dir(channels, name)
        if fd is not None:
            os.close(fd)
        return not absent

    row = conn.execute(
        "SELECT new_token FROM room_token_migration WHERE old_token = ?", (token,),
    ).fetchone()
    if is_there(token) or (row is not None and is_there(row[0])):
        return False
    return any(is_there(ref) for ref in db.room_ref_tokens(conn, token, include_surface_refs=False))


def reindex_all(
    conn: sqlite3.Connection,
    config,
    user_id: str,
    lookback_days: int = 90,
) -> dict:
    """Reindex completed tasks and memory files for a user.

    Only the user's own turns go under their namespace, as in the scheduler's
    auto-index: a guest's or a correspondent's text would be recalled back into
    their private tasks.
    A skill or command task's result is a program's output and is left out, as
    there too (ISSUE-987).

    Returns stats dict with counts.
    """
    from .. import db
    from ..mail.support import own_addresses
    from ..rooms.scopes import in_job_mail_posture, turn_author

    stats = {"conversations": 0, "memory_files": 0, "chunks": 0}

    # Reindex completed tasks
    # `created_at` is `datetime('now')`'s space form; see cleanup's cutoff.
    since = (
        (datetime.now(timezone.utc) - timedelta(days=lookback_days))
        .strftime("%Y-%m-%d %H:%M:%S")
    )
    rows = conn.execute(
        "SELECT id, prompt, result FROM tasks "
        "WHERE user_id = ? AND status = 'completed' AND created_at >= ? "
        f"AND incognito = 0 AND {db.TURN_KEPT_SQL} "
        f"AND {db.answered_by_model_sql()} ORDER BY id",
        (user_id, since),
    ).fetchall()

    addresses = own_addresses(config, user_id)
    for row in rows:
        task_id, prompt, result = row[0], row[1], row[2]
        if prompt or result:
            task = db.get_task(conn, task_id)
            if task is None or turn_author(conn, task, own_addresses=addresses) != "own":
                continue
            if in_job_mail_posture(conn, task):
                continue
            n = index_conversation(
                conn, user_id, task_id, prompt or "", turn_answer(conn, task_id, result),
                created_at=task.completed_at)
            if n > 0:
                stats["conversations"] += 1
                stats["chunks"] += n

    stats["conversations"] += index_closed_questions(
        conn, config, since_days=lookback_days, user_id=user_id)

    forget_deleted_rooms(conn)

    if not config.workspace_path:
        return stats

    from istota.storage import (  # noqa: PLC0415 - import cycle
        validate_conversation_token,
        workspace_mount_problem,
    )

    problem = workspace_mount_problem(config)
    if problem is not None:
        # An empty stand-in, where every memory file would read as deleted.
        logger.warning("memory files not reindexed: %s", problem)
        stats["files_skipped"] = problem
        return stats

    # Every read below is the hardened one, through a directory walked with no
    # link followed: these trees are written from the user's own sandbox, and a
    # plain `read_text` by name indexed whatever a planted link pointed at,
    # another user's memory included, where recall then served it (ISSUE-981).
    from istota.sandbox.user_scope import scoped_user_dir  # noqa: PLC0415

    # Before USER.md: rows are unique per content hash, and that pass always
    # runs, so it restores a chunk whose row a stale dated file held.
    files, n = reindex_dated_files(
        conn, user_id, "memory_file",
        scoped_user_dir(config.workspace_path / "Users", user_id), ("memories",), force=True,
    )
    stats["memory_files"] += files
    stats["chunks"] += n

    stats["chunks"] += reindex_user_memory(conn, config, user_id)

    n_files, n_chunks = reindex_skill_overlays(conn, config, user_id)
    stats["skill_overlays"] = n_files
    stats["chunks"] += n_chunks

    # Channel memory files, dated and durable
    channels_dir = config.workspace_path / "Channels"
    if channels_dir.is_dir():
        stats["channel_memories"] = 0
        stats["channel_durable"] = 0
        tokens = {d.name for d in channels_dir.iterdir() if d.is_dir()}
        # And rooms with rows and no folder, whose files are what is gone.
        for token in channel_chunk_tokens(conn):
            try:
                tokens.add(validate_conversation_token(token))
            except ValueError:
                continue
        for token in sorted(tokens):
            if db.room_is_incognito(conn, token) or db.room_is_deleted(conn, token):
                continue
            if room_folder_is_under_another_name(conn, config, token):
                continue
            files, n = reindex_room_dated_files(conn, config, token, force=True)
            stats["channel_memories"] += files
            stats["chunks"] += n
            # The leaf `O_NOFOLLOW`: no task can rename the room's folder.
            n = reindex_channel_memory(
                conn, f"channel:{token}", channels_dir / token / "CHANNEL.md",
            )
            if n > 0:
                stats["channel_durable"] += 1
                stats["chunks"] += n

    return stats


# ---------------------------------------------------------------------------
# Search
# ---------------------------------------------------------------------------

def _escape_fts5_query(query: str, *, prefix: bool = False, match_mode: str = "and") -> str:
    """Escape a user query for safe FTS5 MATCH usage.

    Quotes each term to neutralize FTS5 operators (AND, OR, NOT, NEAR, etc.),
    with `text_match`'s quoting rule, so a stray ``"`` in a prompt or a query
    still being typed cannot make the whole query a syntax error (ISSUE-1150).
    A term that is only punctuation is dropped, as `parse_query` drops one.

    ``prefix`` appends ``*`` to each quoted term (``"falcon"*``) so a term
    matches longer words (``falcon`` → ``falcons``). ``match_mode`` joins the
    terms as an implicit AND (default — every term must match) or an explicit
    ``OR`` (any term matches, the interactive-search forgiveness path).
    """
    terms = [t for t in query.split() if not only_punctuation(t)]
    if not terms:
        return '""'
    suffix = "*" if prefix else ""
    quoted = [fts5_quote(t) + suffix for t in terms]
    joiner = " OR " if match_mode == "or" else " "
    return joiner.join(quoted)


def _build_user_filter(user_id: str, include_user_ids: list[str] | None = None) -> tuple[str, list[str]]:
    """`_reads_sql` over `mc`, for a user and the namespaces searched with theirs."""
    all_ids = [user_id]
    if include_user_ids:
        for uid in include_user_ids:
            if uid not in all_ids:
                all_ids.append(uid)

    return _reads_sql(all_ids, "mc.")


def _since_filter(since: str) -> tuple[str, list[str]]:
    """Text from `since` on. A dated memory has no time of day, so its whole
    day counts."""
    return (
        f" AND mc.created_at >= CASE WHEN mc.source_type IN {_DATED_FILE_TYPES_SQL} THEN ? ELSE ? END",
        [since[:10], since],
    )


def _search_bm25(
    conn: sqlite3.Connection,
    user_id: str,
    query: str,
    limit: int,
    source_types: list[str] | None = None,
    include_user_ids: list[str] | None = None,
    since: str | None = None,
    topics: list[str] | None = None,
    entities: list[str] | None = None,
    now: str | None = None,
    include_expired: bool = False,
    match_mode: str = "and",
    prefix: bool = False,
) -> list[SearchResult]:
    """Full-text BM25 search via FTS5."""
    escaped = _escape_fts5_query(query, prefix=prefix, match_mode=match_mode)

    user_filter, user_params = _build_user_filter(user_id, include_user_ids)

    sql = (
        "SELECT mc.id, mc.content, mc.source_type, mc.source_id, mc.metadata_json, "
        "rank AS score, mc.created_at, mc.content_hash "
        "FROM memory_chunks_fts fts "
        "JOIN memory_chunks mc ON mc.id = fts.rowid "
        f"WHERE fts.content MATCH ? AND {user_filter}"
    )
    params: list = [escaped, *user_params]

    if source_types:
        placeholders = ",".join("?" for _ in source_types)
        sql += f" AND mc.source_type IN ({placeholders})"
        params.extend(source_types)

    if since:
        since_sql, since_params = _since_filter(since)
        sql += since_sql
        params.extend(since_params)

    if not include_expired:
        sql += " AND (mc.valid_until IS NULL OR mc.valid_until > ?)"
        params.append(now or date.today().isoformat())

    if topics:
        placeholders = ",".join("?" for _ in topics)
        sql += f" AND (mc.topic IS NULL OR mc.topic IN ({placeholders}))"
        params.extend(topics)

    if entities:
        entity_clauses = " OR ".join(
            "EXISTS (SELECT 1 FROM json_each(mc.entities) WHERE json_each.value = ?)"
            for _ in entities
        )
        sql += f" AND ({entity_clauses})"
        params.extend(e.lower() for e in entities)

    sql += " ORDER BY rank LIMIT ?"
    params.append(limit)

    results = []
    try:
        for row in conn.execute(sql, params):
            meta = json.loads(row[4]) if row[4] else {}
            results.append(SearchResult(
                chunk_id=row[0],
                content=row[1],
                score=row[5],
                source_type=row[2],
                source_id=row[3],
                metadata=meta,
                created_at=row[6] or "",
                content_hash=row[7] or "",
            ))
    except Exception as e:
        logger.debug("BM25 search failed: %s", e)

    return results


_VEC_MAX_K = 1000


def _search_vec(
    conn: sqlite3.Connection,
    user_id: str,
    query: str,
    limit: int,
    source_types: list[str] | None = None,
    include_user_ids: list[str] | None = None,
    since: str | None = None,
    topics: list[str] | None = None,
    entities: list[str] | None = None,
    now: str | None = None,
    include_expired: bool = False,
) -> list[SearchResult]:
    """Vector similarity search via sqlite-vec with adaptive k.

    KNN returns the k nearest candidates, then SQL post-filters by
    user_id/source_type/since/topic/entity. When filters eliminate most
    candidates, a fixed k can yield fewer than `limit` results (or zero).
    This runs the query with a growing k until enough rows survive the
    post-filter, the candidate pool is exhausted, or `k` hits `_VEC_MAX_K`.
    """
    if not enable_vec_extension(conn):
        return []

    embedding = embed_text(query)
    if embedding is None:
        return []

    serialized = _serialize_embedding(embedding)

    user_filter, user_params = _build_user_filter(user_id, include_user_ids)

    has_post_filter = bool(source_types or since or topics or entities or not include_expired)
    # Post-filter narrows the pool — start wider so the first pass has room.
    base_multiplier = 10 if has_post_filter else 5
    k = max(limit * base_multiplier, 10)

    base_sql = (
        "SELECT v.chunk_id, v.distance, mc.content, mc.source_type, mc.source_id, "
        "mc.metadata_json, mc.created_at, mc.content_hash "
        "FROM memory_chunks_vec v "
        "JOIN memory_chunks mc ON mc.id = v.chunk_id "
        f"WHERE v.embedding MATCH ? AND k = ? "
        f"AND {user_filter}"
    )
    filter_sql = ""
    filter_params: list = []

    if source_types:
        placeholders = ",".join("?" for _ in source_types)
        filter_sql += f" AND mc.source_type IN ({placeholders})"
        filter_params.extend(source_types)

    if since:
        since_sql, since_params = _since_filter(since)
        filter_sql += since_sql
        filter_params.extend(since_params)

    if not include_expired:
        filter_sql += " AND (mc.valid_until IS NULL OR mc.valid_until > ?)"
        filter_params.append(now or date.today().isoformat())

    if topics:
        placeholders = ",".join("?" for _ in topics)
        filter_sql += f" AND (mc.topic IS NULL OR mc.topic IN ({placeholders}))"
        filter_params.extend(topics)

    if entities:
        entity_clauses = " OR ".join(
            "EXISTS (SELECT 1 FROM json_each(mc.entities) WHERE json_each.value = ?)"
            for _ in entities
        )
        filter_sql += f" AND ({entity_clauses})"
        filter_params.extend(e.lower() for e in entities)

    sql = base_sql + filter_sql

    results: list[SearchResult] = []
    seen_chunk_ids: set[int] = set()

    while True:
        effective_k = min(k, _VEC_MAX_K)
        params: list = [serialized, effective_k, *user_params, *filter_params]

        new_rows_seen = 0
        try:
            for row in conn.execute(sql, params):
                chunk_id = row[0]
                if chunk_id in seen_chunk_ids:
                    continue
                seen_chunk_ids.add(chunk_id)
                new_rows_seen += 1
                meta = json.loads(row[5]) if row[5] else {}
                results.append(SearchResult(
                    chunk_id=chunk_id,
                    content=row[2],
                    score=1.0 - row[1],  # Convert distance to similarity
                    source_type=row[3],
                    source_id=row[4],
                    metadata=meta,
                    created_at=row[6] or "",
                    content_hash=row[7] or "",
                ))
        except Exception as e:
            logger.debug("Vector search failed: %s", e)
            break

        if len(results) >= limit:
            break
        if effective_k >= _VEC_MAX_K:
            break
        if new_rows_seen == 0:
            # Enlarging k produced no new candidates — pool exhausted.
            break

        k *= 2

    return results[:limit]


def _parse_day(value: str | None) -> date | None:
    """Parse the date prefix of a timestamp string (``YYYY-MM-DD...``).

    Tolerates the space- and ``T``-separated forms and bare dates; returns
    None for empty/malformed input so callers can no-op gracefully.
    """
    if not value:
        return None
    try:
        return datetime.strptime(value[:10], "%Y-%m-%d").date()
    except (ValueError, TypeError):
        return None


def passage_day(result: SearchResult) -> str | None:
    """The day a passage is from, or None for a file without one.

    USER.md, CHANNEL.md, overlays and playbooks are indexed again as a whole,
    so their rows' date is the last index run and says nothing of the text.
    """
    if result.source_type not in EPHEMERAL_SOURCE_TYPES:
        return None
    day = _parse_day(result.created_at)
    return day.isoformat() if day else None


def _apply_recency_decay(
    results: list[SearchResult],
    half_life_days: float,
    now: str | None = None,
) -> list[SearchResult]:
    """Down-weight results by chunk age and re-sort (ISSUE-109 #1).

    Each score is multiplied by ``0.5 ** (age_days / half_life_days)`` so a
    chunk one half-life old counts for half its raw relevance. This counters
    the "frequency != relevance" gravity well where a dense old cluster
    outranks current context on sheer mass. ``half_life_days <= 0`` is a no-op.
    Chunks with a missing/malformed or future timestamp get no penalty.
    """
    if half_life_days <= 0:
        return results
    now_date = _parse_day(now) or date.today()
    for r in results:
        chunk_date = _parse_day(r.created_at)
        if chunk_date is None:
            continue
        age_days = (now_date - chunk_date).days
        if age_days <= 0:
            continue
        r.score *= 0.5 ** (age_days / half_life_days)
    results.sort(key=lambda r: r.score, reverse=True)
    return results


def _rrf_fusion(
    bm25_results: list[SearchResult],
    vec_results: list[SearchResult],
    k: int = 60,
) -> list[SearchResult]:
    """Reciprocal Rank Fusion to combine BM25 and vector results."""
    scores: dict[int, float] = {}
    results_by_id: dict[int, SearchResult] = {}
    bm25_ranks: dict[int, int] = {}
    vec_ranks: dict[int, int] = {}

    for rank, r in enumerate(bm25_results, 1):
        scores[r.chunk_id] = scores.get(r.chunk_id, 0) + 1.0 / (k + rank)
        results_by_id[r.chunk_id] = r
        bm25_ranks[r.chunk_id] = rank

    for rank, r in enumerate(vec_results, 1):
        scores[r.chunk_id] = scores.get(r.chunk_id, 0) + 1.0 / (k + rank)
        if r.chunk_id not in results_by_id:
            results_by_id[r.chunk_id] = r
        vec_ranks[r.chunk_id] = rank

    # Sort by fused score descending
    sorted_ids = sorted(scores, key=lambda cid: scores[cid], reverse=True)

    fused = []
    for cid in sorted_ids:
        r = results_by_id[cid]
        r.score = scores[cid]
        r.bm25_rank = bm25_ranks.get(cid)
        r.vec_rank = vec_ranks.get(cid)
        fused.append(r)

    return fused


def _dedup_by_content(results: list[SearchResult]) -> list[SearchResult]:
    """Collapse results that are the same text, keeping the highest-ranked one.

    A turn in a room is one row that its user and its room both read, but one
    text can still be two rows where `_recall_memories` searches both: a text
    the user repeats in another room, two people's turns with the same words,
    and the turns an older release wrote twice. The rows fuse to near-identical
    scores because they *are* the same text, so once either ranks at all the
    other lands beside it and one memory takes two slots of a small fixed
    recall budget (ISSUE-471).

    `results` is already in descending relevance order at every call site, so
    the first occurrence is the highest-ranked one; which namespace it came
    from is not information. Runs before the `[:limit]` truncation, or a
    duplicate still consumes a slot a third memory could have had.

    The key is the content alone, with no source component, so the collapse
    is wider than the case above: identical text reaching two `source_type`s
    is also one memory. That only arises across namespaces, since one
    namespace reads a text at most once (`_insert_unread`).

    Falls back to the content itself where `content_hash` is empty — a
    `SearchResult` built by hand rather than read out of a row — so distinct
    text is never collapsed for want of a key.
    """
    seen: set[str] = set()
    deduped: list[SearchResult] = []
    for r in results:
        key = r.content_hash or r.content
        if key in seen:
            continue
        seen.add(key)
        deduped.append(r)
    return deduped


def search(
    conn: sqlite3.Connection,
    user_id: str,
    query: str,
    limit: int = 10,
    source_types: list[str] | None = None,
    rrf_k: int = 60,
    include_user_ids: list[str] | None = None,
    since: str | None = None,
    topics: list[str] | None = None,
    entities: list[str] | None = None,
    exclude_conversation_task_ids: set[int] | None = None,
    recency_half_life_days: float = 0.0,
    now: str | None = None,
    include_expired: bool = False,
    match_mode: str = "and",
    allow_or_fallback: bool = False,
    prefix: bool = False,
    *,
    vector: bool = True,
) -> list[SearchResult]:
    """Hybrid search: BM25 + vector with RRF fusion.

    Falls back to BM25-only if vector search is unavailable or ``vector=False``.

    Args:
        include_user_ids: Additional user_ids to include in search (e.g., channel IDs).
            The primary user_id is always included.
        since: ISO date string (e.g., "2026-03-25"). Only return chunks whose text is from this date or later.
        topics: Filter to chunks with these topics (NULL-topic chunks always included).
        entities: Filter to chunks mentioning these entities (JSON array containment).
        exclude_conversation_task_ids: Task IDs already injected as conversation
            history. Chunks with source_type="conversation" whose source_id matches
            one of these are dropped from the results so recall doesn't duplicate
            the context selection. source_id is stored as a string; ints are
            cast to str for comparison.
        recency_half_life_days: When > 0, multiply fused scores by a time-decay
            factor (ISSUE-109 #1) so old dense clusters can't dominate on mass.
            0 (default) = no decay; callers opt in (the recall path passes the
            configured value).
        now: Reference date (``YYYY-MM-DD``) for episode-window suppression and
            recency decay; defaults to today. Injectable for tests.
        include_expired: When True, skip the episode-window filter and return
            chunks whose ``valid_until`` has passed (ISSUE-109 #2). Default False.
        match_mode: FTS join for the BM25 pass — "and" (implicit AND of every
            term, the precise default) or "or" (any term). Vector search is
            unaffected (it's semantic, not lexical).
        prefix: When True, BM25 terms become prefix queries (``"falcon"*``) so a
            near-miss token still matches. Interactive search opts in.
        allow_or_fallback: When True and the strict (AND) BM25 pass returns no
            rows, retry the BM25 pass once in OR mode before fusing. The recall
            path leaves this False — a whole-prompt OR query floods recall with
            low-precision noise injected into every task.
    """
    # Fetch more from each source for fusion
    fetch_limit = limit * 3

    bm25_results = _search_bm25(conn, user_id, query, fetch_limit, source_types,
                                 include_user_ids, since=since, topics=topics, entities=entities,
                                 now=now, include_expired=include_expired,
                                 match_mode=match_mode, prefix=prefix)
    if not bm25_results and allow_or_fallback and match_mode != "or":
        # Strict AND found nothing — relax to OR so a partial-term match still
        # returns something (interactive-search forgiveness).
        bm25_results = _search_bm25(conn, user_id, query, fetch_limit, source_types,
                                     include_user_ids, since=since, topics=topics, entities=entities,
                                     now=now, include_expired=include_expired,
                                     match_mode="or", prefix=prefix)
    vec_results = _search_vec(conn, user_id, query, fetch_limit, source_types,
                               include_user_ids, since=since, topics=topics, entities=entities,
                               now=now, include_expired=include_expired) if vector else []

    if vec_results:
        fused = _rrf_fusion(bm25_results, vec_results, k=rrf_k)
        results = fused
    else:
        # BM25-only fallback. Convert the raw FTS5 `rank` (negative, lower =
        # better) into a positive rank-based score (higher = better) so `score`
        # semantics match the RRF path — required for recency decay to compose
        # correctly rather than invert the order.
        for rank, r in enumerate(bm25_results, 1):
            r.bm25_rank = rank
            r.score = 1.0 / (rrf_k + rank)
        results = bm25_results

    if recency_half_life_days and recency_half_life_days > 0:
        results = _apply_recency_decay(results, recency_half_life_days, now=now)

    if exclude_conversation_task_ids:
        excluded = {str(tid) for tid in exclude_conversation_task_ids}
        results = [
            r for r in results
            if not (r.source_type == "conversation" and r.source_id in excluded)
        ]

    return _dedup_by_content(results)[:limit]


def get_stats(
    conn: sqlite3.Connection,
    user_id: str,
    include_user_ids: list[str] | None = None,
) -> dict:
    """Get chunk counts by source_type and vec count for a user."""
    user_filter, user_params = _build_user_filter(user_id, include_user_ids)

    rows = conn.execute(
        f"SELECT mc.source_type, COUNT(*) FROM memory_chunks mc WHERE {user_filter} GROUP BY mc.source_type",
        user_params,
    ).fetchall()

    by_type = {row[0]: row[1] for row in rows}
    total = sum(by_type.values())

    vec_count = 0
    if enable_vec_extension(conn):
        try:
            row = conn.execute(
                "SELECT COUNT(*) FROM memory_chunks_vec v "
                f"JOIN memory_chunks mc ON mc.id = v.chunk_id "
                f"WHERE {user_filter}",
                user_params,
            ).fetchone()
            vec_count = row[0] if row else 0
        except Exception:
            pass

    return {
        "user_id": user_id,
        "total_chunks": total,
        "by_source_type": by_type,
        "vec_chunks": vec_count,
        "vec_available": _vec_available is True,
    }
