"""Tests for the memory search core module."""

import json
import logging
import os
import sqlite3
import sys
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from types import SimpleNamespace

from istota.memory.search import (
    EPHEMERAL_SOURCE_TYPES,
    SearchResult,
    _apply_recency_decay,
    _content_hash,
    _escape_fts5_query,
    _insert_chunks,
    _delete_source_chunks,
    _rrf_fusion,
    _serialize_embedding,
    _VEC_MAX_K,
    chunk_text,
    embed_batch,
    embed_text,
    fold_room_copies,
    get_stats,
    index_closed_questions,
    index_conversation,
    index_file,
    passage_day,
    reindex_all,
    reindex_dated_files,
    search,
    _search_bm25,
    _search_vec,
    cleanup_old_chunks,
)


def _init_db(db_path: Path) -> sqlite3.Connection:
    """Initialize a test database with the memory_chunks schema."""
    schema_path = Path(__file__).parent.parent / "schema.sql"
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.row_factory = sqlite3.Row
    conn.executescript(schema_path.read_text())
    return conn


class TestChunking:
    def test_empty_text(self):
        assert chunk_text("") == []
        assert chunk_text("   ") == []

    def test_short_text_single_chunk(self):
        text = "Hello world, this is a short text."
        chunks = chunk_text(text)
        assert len(chunks) == 1
        assert chunks[0] == text.strip()

    def test_long_text_multiple_chunks(self):
        # Create text with many paragraphs
        paragraphs = [f"Paragraph {i}. " + "word " * 100 for i in range(10)]
        text = "\n\n".join(paragraphs)
        chunks = chunk_text(text, max_tokens=200, overlap_tokens=20)
        assert len(chunks) > 1
        # Each chunk should not exceed approximate max words
        max_words = int(200 * 0.75)
        for chunk in chunks:
            # Allow some slack since paragraph splitting isn't exact
            assert len(chunk.split()) <= max_words + 50

    def test_paragraph_boundaries(self):
        text = "First paragraph here.\n\nSecond paragraph here.\n\nThird paragraph here."
        chunks = chunk_text(text, max_tokens=1000)
        assert len(chunks) == 1  # All fits in one chunk

    def test_sentence_splitting_for_long_paragraphs(self):
        # Single paragraph with many sentences
        sentences = [f"Sentence number {i} with some words." for i in range(50)]
        text = " ".join(sentences)
        chunks = chunk_text(text, max_tokens=100, overlap_tokens=10)
        assert len(chunks) > 1

    def test_overlap_words_present(self):
        # Create text that forces multiple chunks
        words = [f"word{i}" for i in range(200)]
        text = " ".join(words)
        chunks = chunk_text(text, max_tokens=100, overlap_tokens=20)
        assert len(chunks) > 1
        # Some overlap should exist between consecutive chunks
        if len(chunks) >= 2:
            words_1 = set(chunks[0].split()[-15:])
            words_2 = set(chunks[1].split()[:20])
            overlap = words_1 & words_2
            assert len(overlap) > 0


class TestContentHash:
    def test_deterministic(self):
        assert _content_hash("hello") == _content_hash("hello")

    def test_different_texts(self):
        assert _content_hash("hello") != _content_hash("world")


class TestEscapeFTS5Query:
    def test_simple_terms(self):
        assert _escape_fts5_query("hello world") == '"hello" "world"'

    def test_fts5_operators_escaped(self):
        escaped = _escape_fts5_query("NOT AND OR NEAR")
        assert '"NOT"' in escaped
        assert '"AND"' in escaped

    def test_empty_query(self):
        assert _escape_fts5_query("") == '""'

    def test_single_term(self):
        assert _escape_fts5_query("hello") == '"hello"'

    def test_prefix_appends_star(self):
        assert _escape_fts5_query("falcon timeline", prefix=True) == '"falcon"* "timeline"*'

    def test_or_mode_joins_with_or(self):
        assert _escape_fts5_query("falcon timeline", match_mode="or") == '"falcon" OR "timeline"'

    def test_prefix_and_or_combined(self):
        assert _escape_fts5_query("a b", prefix=True, match_mode="or") == '"a"* OR "b"*'

    def test_prefix_empty_query(self):
        assert _escape_fts5_query("", prefix=True) == '""'

    def test_an_embedded_quote_is_doubled(self):
        assert _escape_fts5_query('30" wide') == '"30""" "wide"'
        assert _escape_fts5_query('"falcon', prefix=True) == '"""falcon"*'

    def test_a_punctuation_only_term_is_dropped(self):
        assert _escape_fts5_query('falcon " -') == '"falcon"'
        assert _escape_fts5_query('"') == '""'


class TestStrayDoubleQuotes:
    """ISSUE-1150: an odd number of `"` made the BM25 query a syntax error,
    which `_search_bm25` swallowed as "no matches"."""

    @staticmethod
    def _seeded(tmp_path):
        conn = _init_db(tmp_path / "test.db")
        with patch("istota.memory.search.ensure_vec_table", return_value=False):
            _insert_chunks(
                conn, "alice", "memory_file", "/m.md", ["the falcon desk is 30 wide"], None,
            )
        return conn

    def test_a_recall_prompt_with_one_double_quote_still_recalls(self, tmp_path):
        conn = self._seeded(tmp_path)
        with patch("istota.memory.search.enable_vec_extension", return_value=False):
            assert len(search(conn, "alice", "falcon desk 30 wide")) == 1
            assert len(search(conn, "alice", 'falcon desk 30" wide')) == 1
        conn.close()

    def test_an_unclosed_quote_in_web_search_finds_the_note(self, tmp_path):
        conn = self._seeded(tmp_path)
        with patch("istota.memory.search.enable_vec_extension", return_value=False):
            # What search/framework.memory passes for a query typed as `"falcon`.
            assert len(search(conn, "alice", '"falcon', prefix=True, match_mode="and")) == 1
        conn.close()


class TestSerializeEmbedding:
    def test_roundtrip(self):
        import struct
        embedding = [0.1, 0.2, 0.3]
        serialized = _serialize_embedding(embedding)
        assert len(serialized) == 3 * 4  # 3 floats * 4 bytes
        unpacked = struct.unpack("3f", serialized)
        assert abs(unpacked[0] - 0.1) < 1e-6
        assert abs(unpacked[1] - 0.2) < 1e-6
        assert abs(unpacked[2] - 0.3) < 1e-6


class TestEmbedding:
    @patch("istota.memory.search._get_model")
    def test_embed_text_returns_none_when_no_model(self, mock_model):
        mock_model.return_value = None
        assert embed_text("hello") is None

    @patch("istota.memory.search._get_model")
    def test_embed_batch_returns_none_when_no_model(self, mock_model):
        mock_model.return_value = None
        assert embed_batch(["hello", "world"]) is None

    @patch("istota.memory.search._get_model")
    def test_embed_batch_empty_list(self, mock_model):
        assert embed_batch([]) == []


class TestVecExtensionLoad:
    """ISSUE-1096.

    sqlite-vec 0.1.6's linux aarch64 wheel ships a 32-bit `vec0.so`, so on every
    arm64 image the load failed, was logged at DEBUG and cached, and memory
    search ran BM25 only with nothing saying so. The real wheel is not installed
    in the test extra, so a stand-in module is injected.
    """

    ELF_ERROR = "/venv/sqlite_vec/vec0.so: wrong ELF class: ELFCLASS32"

    @pytest.fixture(autouse=True)
    def _reset_cache(self, monkeypatch):
        from istota.memory import search as search_mod

        monkeypatch.setattr(search_mod, "_vec_available", None)
        monkeypatch.setattr(search_mod, "_vec_failure", None, raising=False)
        return search_mod

    def _fake_sqlite_vec(self, load):
        import types

        module = types.ModuleType("sqlite_vec")
        module.load = load
        return module

    def _broken(self):
        def load(conn):
            raise sqlite3.OperationalError(self.ELF_ERROR)

        return self._fake_sqlite_vec(load)

    def test_a_failed_load_warns_once_per_process(self, _reset_cache, caplog):
        search_mod = _reset_cache
        caplog.set_level(logging.DEBUG, logger="istota.memory_search")

        with patch.dict(sys.modules, {"sqlite_vec": self._broken()}):
            first = search_mod.enable_vec_extension(sqlite3.connect(":memory:"))
            second = search_mod.enable_vec_extension(sqlite3.connect(":memory:"))

        assert first is False and second is False
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1, [r.getMessage() for r in warnings]
        assert "ELFCLASS32" in warnings[0].getMessage()
        assert "BM25" in warnings[0].getMessage()

    def test_concurrent_first_callers_warn_once(self, _reset_cache, caplog):
        search_mod = _reset_cache
        caplog.set_level(logging.DEBUG, logger="istota.memory_search")
        start = threading.Barrier(8)

        def load(conn):
            raise sqlite3.OperationalError(self.ELF_ERROR)

        def worker():
            start.wait(timeout=10)
            search_mod.enable_vec_extension(sqlite3.connect(":memory:", check_same_thread=False))

        with patch.dict(sys.modules, {"sqlite_vec": self._fake_sqlite_vec(load)}):
            threads = [threading.Thread(target=worker) for _ in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=30)

        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1, [r.getMessage() for r in warnings]

    def test_not_installed_is_not_a_warning(self, _reset_cache, caplog):
        search_mod = _reset_cache
        caplog.set_level(logging.DEBUG, logger="istota.memory_search")

        with patch.dict(sys.modules, {"sqlite_vec": None}):
            assert search_mod.enable_vec_extension(sqlite3.connect(":memory:")) is False

        assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
        assert search_mod.vector_search_status()[0] == "not_installed"

    def test_loading_is_allowed_for_the_load_and_refused_after(self, _reset_cache):
        """Python's sqlite3 refuses `load_extension` on a connection until it is
        enabled there. Debian's library happens to allow the C call by default and
        macOS's does not, so the load has to enable it itself, and turn it off
        again so no SQL can load a library afterwards."""
        search_mod = _reset_cache
        seen = []

        def load(conn):
            try:
                conn.execute("SELECT load_extension('/nonexistent/vec0')")
            except sqlite3.OperationalError as exc:
                seen.append(str(exc))

        conn = sqlite3.connect(":memory:")
        with patch.dict(sys.modules, {"sqlite_vec": self._fake_sqlite_vec(load)}):
            assert search_mod.enable_vec_extension(conn) is True

        assert seen and "not authorized" not in seen[0], seen
        with pytest.raises(sqlite3.OperationalError, match="not authorized"):
            conn.execute("SELECT load_extension('/nonexistent/vec0')")

    def test_status_names_a_failed_load_and_its_reason(self, _reset_cache):
        search_mod = _reset_cache
        with patch.dict(sys.modules, {"sqlite_vec": self._broken()}):
            state, detail = search_mod.vector_search_status()

        assert state == "failed"
        assert "ELFCLASS32" in detail

    def test_status_says_loaded_with_the_version(self, _reset_cache, monkeypatch):
        search_mod = _reset_cache
        monkeypatch.setattr(search_mod, "_missing_embedding_packages", list)

        def load(conn):
            conn.create_function("vec_version", 0, lambda: "v0.1.9")

        with patch.dict(sys.modules, {"sqlite_vec": self._fake_sqlite_vec(load)}):
            assert search_mod.vector_search_status() == ("loaded", "v0.1.9")

    def test_status_without_the_embedding_packages(self, _reset_cache, monkeypatch):
        search_mod = _reset_cache
        monkeypatch.setattr(search_mod, "_missing_embedding_packages", lambda: ["tokenizers"])

        def load(conn):
            conn.create_function("vec_version", 0, lambda: "v0.1.9")

        with patch.dict(sys.modules, {"sqlite_vec": self._fake_sqlite_vec(load)}):
            state, detail = search_mod.vector_search_status()

        assert state == "no_embeddings"
        assert "tokenizers" in detail

    def test_a_connection_that_has_it_is_not_loaded_again(self, _reset_cache):
        search_mod = _reset_cache
        loads = []

        def load(conn):
            loads.append(conn)
            conn.create_function("vec_version", 0, lambda: "v0.1.9")

        first, second = sqlite3.connect(":memory:"), sqlite3.connect(":memory:")
        with patch.dict(sys.modules, {"sqlite_vec": self._fake_sqlite_vec(load)}):
            for conn in (first, first, second):
                assert search_mod.enable_vec_extension(conn) is True

        assert loads == [first, second]
        assert search_mod._vec_available is True

    def test_two_deletes_in_one_transaction_leave_no_vector(self, _reset_cache, tmp_path):
        """FTS5 holds a statement open while its writes are uncommitted, and
        SQLite then refuses to register sqlite-vec's functions a second time."""
        pytest.importorskip("sqlite_vec")
        search_mod = _reset_cache
        conn = _init_db(tmp_path / "test.db")
        assert search_mod.ensure_vec_table(conn)
        ids = [
            conn.execute(
                "INSERT INTO memory_chunks (user_id, source_type, source_id, chunk_index, "
                "content, content_hash) VALUES ('alice', 'conversation', ?, 0, ?, ?)",
                (word, word, word),
            ).lastrowid
            for word in ("cottonwood", "heronstone")
        ]
        conn.executemany(
            "INSERT INTO memory_chunks_vec (chunk_id, embedding) VALUES (?, ?)",
            [(i, _serialize_embedding([1.0] + [0.0] * 383)) for i in ids],
        )
        conn.commit()

        for chunk_id in ids:
            search_mod.delete_chunk_ids(conn, [chunk_id])
        conn.commit()

        assert conn.execute("SELECT COUNT(*) FROM memory_chunks").fetchone()[0] == 0
        assert search_mod._vec_available is True, search_mod._vec_failure
        assert conn.execute("SELECT COUNT(*) FROM memory_chunks_vec").fetchone()[0] == 0
        conn.close()


class _FakeTokenizer:
    """One token per word, its id the word's length. Padded to the batch's longest."""

    def __init__(self):
        self.truncation = None
        self.padding = None
        self.batches = []

    def compile(self):
        assert self.padding is not None
        return self

    def encode_batch(self, texts):
        self.batches.append(list(texts))
        rows = [[len(word) for word in text.split()][:self.truncation] for text in texts]
        width = max(len(row) for row in rows)
        return [
            SimpleNamespace(
                ids=row + [0] * (width - len(row)),
                attention_mask=[1] * len(row) + [0] * (width - len(row)),
            )
            for row in rows
        ]


def _fake_model_libraries(calls, *, build=None):
    """onnxruntime, tokenizers and the Hub's switches, recording each call.

    Injected so the loader never imports the real libraries in the default suite.
    `build` runs in place of a session's construction.
    """
    import types

    hub = types.ModuleType("huggingface_hub")
    hub_utils = types.ModuleType("huggingface_hub.utils")
    hub_logging = types.ModuleType("huggingface_hub.utils.logging")
    hub_utils.disable_progress_bars = lambda: calls.append("hub_bars_off")
    hub_logging.set_verbosity_error = lambda: calls.append("hub_quiet")
    hub_utils.logging = hub_logging
    hub.utils = hub_utils

    ort = types.ModuleType("onnxruntime")
    ort.set_default_logger_severity = lambda level: calls.append("ort_quiet")
    ort.SessionOptions = SimpleNamespace

    class InferenceSession:
        def __init__(self, path, options, providers):
            calls.append(("load", path))
            self.options = options
            if build is not None:
                build()

        def run(self, _outputs, feeds):
            # Each token's vector is (its id, 1). Padding gets a value that a
            # mean without the mask would pick up.
            ids = feeds["input_ids"][..., None]
            hidden = ids.repeat(2, axis=2).astype("float32")
            hidden[..., 1] = 1.0
            hidden[feeds["attention_mask"] == 0] = 1000.0
            return [hidden]

    ort.InferenceSession = InferenceSession

    tok = types.ModuleType("tokenizers")
    tok.Tokenizer = SimpleNamespace(from_file=lambda path: _FakeTokenizer())
    tok.Truncation = lambda max_length: max_length
    tok.Padding = object

    return {
        "huggingface_hub": hub,
        "huggingface_hub.utils": hub_utils,
        "huggingface_hub.utils.logging": hub_logging,
        "onnxruntime": ort,
        "tokenizers": tok,
    }


@pytest.fixture
def _fresh_model(monkeypatch):
    """The search module with no model loaded and its files standing by."""
    from istota.memory import search as search_mod

    monkeypatch.setattr(search_mod, "_model", None)
    monkeypatch.setattr(
        search_mod.local_models, "fetch_model",
        lambda model: {file.path: Path("/models") / file.path for file in model.files},
    )
    return search_mod


def _loads(calls):
    return [c for c in calls if isinstance(c, tuple)]


class TestModelLoadIsSerialized:
    """ISSUE-273.

    `WorkerPool` workers are threads in the daemon, so several tasks can finish
    memory-indexing in the same second. With no lock they all saw `_model is
    None` and all built a copy. The orphaned ones are unreachable, so nothing
    ever frees them.
    """

    def test_concurrent_callers_construct_the_model_once(self, _fresh_model):
        calls = []
        # Slow enough that a second caller would overlap without the lock.
        fakes = _fake_model_libraries(calls, build=lambda: time.sleep(0.05))
        start = threading.Barrier(8)
        results = []

        def worker():
            start.wait(timeout=10)
            results.append(_fresh_model._get_model())

        with patch.dict(sys.modules, fakes):
            threads = [threading.Thread(target=worker) for _ in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=30)

        assert len(_loads(calls)) == 1, f"model built {len(_loads(calls))} times"
        assert len(results) == 8 and results[0] is not None
        assert all(r is results[0] for r in results), "callers got different model objects"

    def test_a_failed_load_does_not_wedge_later_callers(self, _fresh_model, caplog):
        """The lock must not turn a transient failure into a permanent one."""
        def broken():
            raise RuntimeError("no weights")

        with patch.dict(sys.modules, _fake_model_libraries([], build=broken)), \
                caplog.at_level(logging.WARNING, "istota.memory_search"):
            assert _fresh_model._get_model() is None
        assert "no weights" in caplog.text

        with patch.dict(sys.modules, _fake_model_libraries([])):
            assert _fresh_model._get_model() is not None

    def test_a_model_that_cannot_be_fetched_leaves_search_without_vectors(
        self, _fresh_model, monkeypatch, caplog,
    ):
        def offline(model):
            raise OSError("cannot reach the Hub")

        monkeypatch.setattr(_fresh_model.local_models, "fetch_model", offline)
        with patch.dict(sys.modules, _fake_model_libraries([])), \
                caplog.at_level(logging.WARNING, "istota.memory_search"):
            assert _fresh_model.embed_text("hello") is None
            assert _fresh_model.embed_batch(["hello"]) is None
        assert "cannot reach the Hub" in caplog.text

    def test_an_install_without_the_packages_has_no_model(self, _fresh_model):
        with patch.dict(sys.modules, {"onnxruntime": None}):
            assert _fresh_model._get_model() is None


class TestModelLoadIsQuiet:
    """ISSUE-1277: each `memory_search` call is a fresh process, so whatever the
    load prints goes into the model's tool output every time."""

    def test_bars_and_library_warnings_are_off_before_the_load(self, _fresh_model, monkeypatch):
        calls = []
        fetch = _fresh_model.local_models.fetch_model
        monkeypatch.setattr(
            _fresh_model.local_models, "fetch_model",
            lambda model: calls.append("fetch") or fetch(model),
        )
        with patch.dict(sys.modules, _fake_model_libraries(calls)):
            assert _fresh_model._get_model() is not None
        assert set(calls[:calls.index("fetch")]) == {"hub_bars_off", "hub_quiet", "ort_quiet"}
        assert _loads(calls) == [("load", "/models/onnx/model.onnx")]

    @staticmethod
    def _write_during_the_discard(*, threads):
        import subprocess

        code = (
            "import os, sys, threading\n"
            "from istota.memory.search import _native_stderr_discarded\n"
            "done = threading.Event()\n"
            f"for _ in range({threads}): threading.Thread(target=done.wait).start()\n"
            "with _native_stderr_discarded(): os.write(2, b'during ')\n"
            "os.write(2, b'after')\n"
            "done.set()\n"
        )
        return subprocess.run(
            [sys.executable, "-c", code], capture_output=True, text=True, timeout=180,
        ).stderr

    def test_a_library_writing_past_python_is_discarded_in_a_one_shot_process(self):
        assert self._write_during_the_discard(threads=0) == "after"

    def test_a_process_with_other_threads_keeps_its_stderr(self):
        assert self._write_during_the_discard(threads=1) == "during after"

    @pytest.mark.ml
    def test_a_fresh_process_search_prints_nothing_to_stderr(self, tmp_path):
        """The real libraries, one load in a new process, as the CLI does it."""
        import subprocess

        pytest.importorskip("tokenizers")
        code = "from istota.memory.search import embed_text; assert len(embed_text('hello')) == 384"
        env = {k: v for k, v in os.environ.items() if k == "HF_HOME" or not k.startswith("HF_")}
        proc = subprocess.run(
            [sys.executable, "-c", code], capture_output=True, text=True, env=env, timeout=300,
        )
        assert proc.returncode == 0, proc.stderr[-2000:]
        assert proc.stderr == ""


class TestEmbeddingVectors:
    """What istota does around the model: cut, pad, average, normalise."""

    @pytest.fixture
    def embed(self, _fresh_model, monkeypatch):
        # Not `patch.dict`: on exit it would also drop numpy, first imported
        # inside, and numpy cannot be imported twice in one process.
        for name, module in _fake_model_libraries([]).items():
            monkeypatch.setitem(sys.modules, name, module)
        return _fresh_model

    @staticmethod
    def _expected(*ids):
        mean = sum(ids) / len(ids)
        length = (mean**2 + 1) ** 0.5
        return pytest.approx([mean / length, 1 / length], abs=1e-6)

    def test_a_vector_is_the_unit_mean_of_the_texts_own_tokens(self, embed):
        assert embed.embed_text("a bbb") == self._expected(1, 3)

    def test_padding_does_not_reach_a_shorter_texts_vector(self, embed):
        long, short = embed.embed_batch(["aaaa " * 9, "bb"])
        assert long == self._expected(4)
        assert short == self._expected(2)

    def test_more_than_one_batch_keeps_the_callers_order(self, embed):
        texts = ["x" * (1 + (i * 7) % 70) for i in range(70)]
        assert embed.embed_batch(texts) == [self._expected(len(t)) for t in texts]
        batches = embed._get_model().tokenizer.batches
        assert [len(b) for b in batches] == [32, 32, 6]

    def test_a_text_is_cut_at_the_models_limit(self, embed):
        assert embed.embed_text("a " * 256 + "bbbbbbbbb " * 300) == self._expected(1)

    def test_the_session_keeps_no_arena_and_names_its_threads(self, embed):
        options = embed._get_model().session.options
        assert options.enable_cpu_mem_arena is False
        assert 1 <= options.intra_op_num_threads <= 4

    @pytest.mark.ml
    def test_vectors_match_the_ones_already_stored(self):
        """Against sentence-transformers, which made the vectors in every index
        built before onnxruntime. A wrong mask or cut-off raises nothing and
        only makes search worse."""
        import base64
        import struct

        pytest.importorskip("tokenizers")
        path = Path(__file__).parent / "fixtures" / "embedding_reference" / "minilm_l6_v2.json"
        reference = json.loads(path.read_text())
        texts = reference["texts"]

        def assert_same(name, vector, stored):
            want = struct.unpack("<384f", base64.b64decode(stored))
            assert vector == pytest.approx(want, abs=1e-5), name

        for name, text in texts.items():
            assert_same(name, embed_text(text), reference["single"][name])
        for name, vector in zip(texts, embed_batch(list(texts.values())), strict=True):
            assert_same(name, vector, reference["batch"][name])


class TestInsertAndSearch:
    """Tests using real SQLite with FTS5 (BM25 search)."""

    def test_insert_and_bm25_search(self, tmp_path):
        conn = _init_db(tmp_path / "test.db")
        with patch("istota.memory.search.ensure_vec_table", return_value=False):
            _insert_chunks(conn, "alice", "conversation", "1", ["Hello world from Alice"], {"task_id": "1"})
            _insert_chunks(conn, "alice", "conversation", "2", ["Python programming is fun"], {"task_id": "2"})

        results = _search_bm25(conn, "alice", "Python programming", 10)
        assert len(results) > 0
        assert "Python" in results[0].content
        conn.close()

    def test_dedup_by_content_hash(self, tmp_path):
        conn = _init_db(tmp_path / "test.db")
        with patch("istota.memory.search.ensure_vec_table", return_value=False):
            n1 = _insert_chunks(conn, "alice", "conversation", "1", ["Hello world"], None)
            n2 = _insert_chunks(conn, "alice", "conversation", "2", ["Hello world"], None)  # same content

        assert n1 == 1
        assert n2 == 0  # dedup
        row = conn.execute("SELECT COUNT(*) FROM memory_chunks WHERE user_id = 'alice'").fetchone()
        assert row[0] == 1
        conn.close()

    def test_user_isolation(self, tmp_path):
        conn = _init_db(tmp_path / "test.db")
        with patch("istota.memory.search.ensure_vec_table", return_value=False):
            _insert_chunks(conn, "alice", "conversation", "1", ["Alice secret data"], None)
            _insert_chunks(conn, "bob", "conversation", "2", ["Bob private info"], None)

        alice_results = _search_bm25(conn, "alice", "secret data", 10)
        bob_results = _search_bm25(conn, "bob", "secret data", 10)

        assert len(alice_results) == 1
        assert len(bob_results) == 0
        conn.close()

    def test_source_type_filter(self, tmp_path):
        conn = _init_db(tmp_path / "test.db")
        with patch("istota.memory.search.ensure_vec_table", return_value=False):
            _insert_chunks(conn, "alice", "conversation", "1", ["Machine learning topic"], None)
            _insert_chunks(conn, "alice", "memory_file", "/mem.md", ["Machine learning notes"], None)

        conv_only = _search_bm25(conn, "alice", "machine learning", 10, source_types=["conversation"])
        assert len(conv_only) == 1
        assert conv_only[0].source_type == "conversation"
        conn.close()

    def test_delete_source_chunks(self, tmp_path):
        conn = _init_db(tmp_path / "test.db")
        with patch("istota.memory.search.ensure_vec_table", return_value=False), \
             patch("istota.memory.search.enable_vec_extension", return_value=False):
            _insert_chunks(conn, "alice", "memory_file", "/f.md", ["Chunk one", "Chunk two"], None)

        count = conn.execute("SELECT COUNT(*) FROM memory_chunks WHERE user_id = 'alice'").fetchone()[0]
        assert count == 2

        with patch("istota.memory.search.enable_vec_extension", return_value=False):
            deleted = _delete_source_chunks(conn, "alice", "memory_file", "/f.md")
        assert deleted == 2

        count = conn.execute("SELECT COUNT(*) FROM memory_chunks WHERE user_id = 'alice'").fetchone()[0]
        assert count == 0
        conn.close()


class TestSearchForgiveness:
    """Prefix matching + gated AND→OR fallback (interactive-search forgiveness)."""

    def _no_vec(self):
        # Force BM25-only so the FTS behaviour is what's under test.
        return patch("istota.memory.search.enable_vec_extension", return_value=False)

    def test_prefix_matches_longer_word(self, tmp_path):
        conn = _init_db(tmp_path / "test.db")
        with patch("istota.memory.search.ensure_vec_table", return_value=False):
            _insert_chunks(conn, "alice", "conversation", "1", ["the falcons are migrating"], {"task_id": "1"})

        with self._no_vec():
            # Bare term (no prefix) misses the plural.
            strict = search(conn, "alice", "falcon")
            assert strict == []
            # Prefix query matches "falcons".
            loose = search(conn, "alice", "falcon", prefix=True)
        assert len(loose) == 1
        conn.close()

    def test_or_fallback_returns_partial_matches(self, tmp_path):
        conn = _init_db(tmp_path / "test.db")
        with patch("istota.memory.search.ensure_vec_table", return_value=False):
            _insert_chunks(conn, "alice", "conversation", "1", ["falcon nesting habits"], {"task_id": "1"})

        with self._no_vec():
            # Only "falcon" matches; "helicopter" doesn't. Strict AND → zero.
            strict = search(conn, "alice", "falcon helicopter", allow_or_fallback=False)
            assert strict == []
            # OR fallback recovers the partial match.
            loose = search(conn, "alice", "falcon helicopter", allow_or_fallback=True)
        assert len(loose) == 1
        conn.close()

    def test_or_fallback_off_by_default(self, tmp_path):
        """The recall path default (no fallback) keeps precision — a partial
        multi-term query returns nothing rather than flooding recall."""
        conn = _init_db(tmp_path / "test.db")
        with patch("istota.memory.search.ensure_vec_table", return_value=False):
            _insert_chunks(conn, "alice", "conversation", "1", ["falcon nesting habits"], {"task_id": "1"})

        with self._no_vec():
            default = search(conn, "alice", "falcon helicopter")
        assert default == []
        conn.close()

    def test_strict_and_still_ands_when_both_present(self, tmp_path):
        conn = _init_db(tmp_path / "test.db")
        with patch("istota.memory.search.ensure_vec_table", return_value=False):
            _insert_chunks(conn, "alice", "conversation", "1", ["falcon and heron nesting"], {"task_id": "1"})
            _insert_chunks(conn, "alice", "conversation", "2", ["only a falcon here"], {"task_id": "2"})

        with self._no_vec():
            # Strict AND: both terms must appear — only chunk 1 qualifies.
            strict = search(conn, "alice", "falcon heron")
        assert len(strict) == 1
        assert "heron" in strict[0].content
        conn.close()


class TestVectorBackfill:
    """ISSUE-1096 review: chunks indexed while sqlite-vec could not load have
    no vec row, and the vec write followed only a fresh `memory_chunks` insert,
    so reindexing them after the fix left them BM25-only for good."""

    def _vec_table(self, conn):
        # A plain table stands in for the vec0 one: the test extra has no
        # sqlite-vec, and the insert and the lookup are ordinary SQL.
        conn.execute("CREATE TABLE memory_chunks_vec (chunk_id INTEGER PRIMARY KEY, embedding BLOB)")

    def _insert(self, conn, chunks, *, vec):
        with patch("istota.memory.search.ensure_vec_table", return_value=vec), \
             patch("istota.memory.search.embed_batch",
                   side_effect=lambda texts: [[0.5] * 384 for _ in texts]):
            return _insert_chunks(conn, "alice", "conversation", "1", chunks, None)

    def test_a_reindex_fills_in_the_missing_vector(self, tmp_path):
        conn = _init_db(tmp_path / "test.db")
        self._vec_table(conn)
        assert self._insert(conn, ["the heron came back"], vec=False) == 1
        assert conn.execute("SELECT COUNT(*) FROM memory_chunks_vec").fetchone()[0] == 0

        assert self._insert(conn, ["the heron came back"], vec=True) == 0

        chunk_id = conn.execute("SELECT id FROM memory_chunks").fetchone()[0]
        rows = conn.execute("SELECT chunk_id FROM memory_chunks_vec").fetchall()
        assert [r[0] for r in rows] == [chunk_id]
        conn.close()

    def test_a_second_reindex_adds_nothing(self, tmp_path):
        conn = _init_db(tmp_path / "test.db")
        self._vec_table(conn)
        self._insert(conn, ["the heron came back"], vec=True)
        self._insert(conn, ["the heron came back"], vec=True)
        assert conn.execute("SELECT COUNT(*) FROM memory_chunks_vec").fetchone()[0] == 1
        conn.close()


class TestIndexConversation:
    def test_basic_indexing(self, tmp_path):
        conn = _init_db(tmp_path / "test.db")
        with patch("istota.memory.search.ensure_vec_table", return_value=False):
            n = index_conversation(conn, "alice", 42, "What is Python?", "Python is a programming language.")

        assert n > 0
        results = _search_bm25(conn, "alice", "Python programming", 10)
        assert len(results) > 0
        conn.close()

    def test_empty_prompt_and_result(self, tmp_path):
        conn = _init_db(tmp_path / "test.db")
        with patch("istota.memory.search.ensure_vec_table", return_value=False):
            n = index_conversation(conn, "alice", 99, "", "")
        assert n == 0
        conn.close()


class TestIndexFile:
    def test_file_indexing_replaces_existing(self, tmp_path):
        conn = _init_db(tmp_path / "test.db")
        with patch("istota.memory.search.ensure_vec_table", return_value=False), \
             patch("istota.memory.search.enable_vec_extension", return_value=False):
            index_file(conn, "alice", "/mem.md", "Original content about cats")
            index_file(conn, "alice", "/mem.md", "Replacement content about dogs")

        results = _search_bm25(conn, "alice", "cats", 10)
        assert len(results) == 0  # old content gone

        results = _search_bm25(conn, "alice", "dogs", 10)
        assert len(results) > 0  # new content present
        conn.close()


class TestOneSpellingPerFile:
    """ISSUE-452: a file's chunks are keyed on its resolved path, whoever indexes it.

    The callers disagreed. `memory_search index file` hands `index_file` a
    fully resolved path (ISSUE-447 resolves the argument before dispatch);
    `reindex_all` hands it the path as constructed from the configured mount.
    Where any ancestor of the mount is a symlink — a supported shape — the two
    spellings name one file, and the delete that makes an index pass a
    *replacement* only cleared rows under the spelling it was given. A
    superseded version stayed searchable under the other one with no pass able
    to reach it.

    The entry's first symptom is wrong and the second is the real one. Two
    passes over identical content do not duplicate rows: `memory_chunks` is
    `UNIQUE(user_id, content_hash)`, so the second insert is dropped. What the
    disagreement produces is a stale version living beside the current one.
    """

    def _symlinked_mount(self, tmp_path):
        real = tmp_path / "real"
        (real / "Users" / "alice" / "memories").mkdir(parents=True)
        link = tmp_path / "mount"
        link.symlink_to(real)
        return link

    def _config(self, mount):
        config = MagicMock()
        config.workspace_path = mount
        config.workspace_mount_path = None
        # Overlays have their own pass, their own path rule and their own
        # tests; this is about the two callers that disagreed.
        config.has_workspace = False
        return config

    def _sources(self, conn, source_type="memory_file"):
        rows = conn.execute(
            "SELECT DISTINCT source_id FROM memory_chunks "
            "WHERE user_id = 'alice' AND source_type = ?",
            (source_type,),
        ).fetchall()
        return [r[0] for r in rows]

    def test_a_reindex_replaces_what_the_skill_cli_indexed(self, tmp_path):
        conn = _init_db(tmp_path / "test.db")
        mount = self._symlinked_mount(tmp_path)
        note = mount / "Users" / "alice" / "memories" / "2026-09-07.md"

        # The control the entry asks for: on a host with no symlink in the
        # path the two spellings are equal and everything below passes against
        # any implementation, so assert they differ before relying on it.
        note.write_text("ferrets were the topic of version one")
        assert str(note) != str(note.resolve())

        with patch("istota.memory.search.ensure_vec_table", return_value=False), \
             patch("istota.memory.search.enable_vec_extension", return_value=False):
            index_file(conn, "alice", str(note.resolve()), note.read_text(), "memory_file")
            note.write_text("badgers are the topic of version two")
            reindex_all(conn, self._config(mount), "alice", lookback_days=1)

            assert _search_bm25(conn, "alice", "ferrets", 10) == []
            assert len(_search_bm25(conn, "alice", "badgers", 10)) == 1

        assert self._sources(conn) == [str(note.resolve())]
        conn.close()

    def test_the_skill_cli_replaces_what_a_reindex_indexed(self, tmp_path):
        conn = _init_db(tmp_path / "test.db")
        mount = self._symlinked_mount(tmp_path)
        note = mount / "Users" / "alice" / "memories" / "2026-09-07.md"
        note.write_text("ferrets were the topic of version one")
        assert str(note) != str(note.resolve())

        with patch("istota.memory.search.ensure_vec_table", return_value=False), \
             patch("istota.memory.search.enable_vec_extension", return_value=False):
            reindex_all(conn, self._config(mount), "alice", lookback_days=1)
            note.write_text("badgers are the topic of version two")
            index_file(conn, "alice", str(note.resolve()), note.read_text(), "memory_file")

            assert _search_bm25(conn, "alice", "ferrets", 10) == []
            assert len(_search_bm25(conn, "alice", "badgers", 10)) == 1

        assert self._sources(conn) == [str(note.resolve())]
        conn.close()

    def test_rows_from_before_the_fix_are_cleared_by_the_next_index(self, tmp_path):
        # An upgrade finds rows under the spelling the old code wrote. Nothing
        # writes that key now, so leaving them makes them unreachable rather
        # than merely stale — measured on this fixture before `index_file`
        # cleared them: the unchanged reindex inserted nothing (the content
        # hash was already taken, `UNIQUE(user_id, content_hash)`), and the
        # first edit afterwards left the superseded version searchable beside
        # the current one with no pass able to delete either.
        #
        # `user_memory` rather than `memory_file` on purpose: it is outside
        # EPHEMERAL_SOURCE_TYPES, so `cleanup_old_chunks` never reclaims it.
        conn = _init_db(tmp_path / "test.db")
        mount = self._symlinked_mount(tmp_path)
        note = mount / "Users" / "alice" / "USER.md"
        note.write_text("ferrets were the topic of version one")
        assert str(note) != str(note.resolve())

        with patch("istota.memory.search.ensure_vec_table", return_value=False), \
             patch("istota.memory.search.enable_vec_extension", return_value=False):
            _insert_chunks(
                conn, "alice", "user_memory", str(note),
                chunk_text(note.read_text()), {"file_path": str(note)},
            )
            note.write_text("badgers are the topic of version two")
            index_file(conn, "alice", str(note), note.read_text(), "user_memory")

            assert _search_bm25(conn, "alice", "ferrets", 10) == []
            assert len(_search_bm25(conn, "alice", "badgers", 10)) == 1

        assert self._sources(conn, "user_memory") == [str(note.resolve())]
        conn.close()

    def test_a_relative_spelling_does_not_take_rows_with_it(self, tmp_path):
        # The false branch of the guard on that second delete. A relative path
        # resolves against whatever the process cwd was at the time, so rows
        # under it are not established to name the file being indexed and are
        # left alone — only the resolved key is written and cleared.
        conn = _init_db(tmp_path / "test.db")
        with patch("istota.memory.search.ensure_vec_table", return_value=False), \
             patch("istota.memory.search.enable_vec_extension", return_value=False):
            _insert_chunks(
                conn, "alice", "memory_file", "notes.md",
                chunk_text("ferrets from some other working directory"),
                {"file_path": "notes.md"},
            )
            index_file(conn, "alice", "notes.md", "badgers here", "memory_file")

        assert "notes.md" in self._sources(conn)
        assert os.path.join(os.getcwd(), "notes.md") in self._sources(conn)
        conn.close()

    def test_a_path_that_does_not_exist_keeps_its_own_spelling(self, tmp_path):
        # Most callers index a file they just read, but the sleep cycle writes
        # and indexes inside one transaction and the tests index paths that
        # were never created. Resolution must not depend on the file being
        # there, and must not invent a parent that is not in the path.
        conn = _init_db(tmp_path / "test.db")
        with patch("istota.memory.search.ensure_vec_table", return_value=False), \
             patch("istota.memory.search.enable_vec_extension", return_value=False):
            index_file(conn, "alice", "/gone/mem.md", "content about otters", "memory_file")

        assert self._sources(conn) == ["/gone/mem.md"]
        conn.close()


class TestRRFFusion:
    def test_fusion_basic(self):
        bm25 = [
            SearchResult(chunk_id=1, content="a", score=-1.0, source_type="c", source_id="1"),
            SearchResult(chunk_id=2, content="b", score=-2.0, source_type="c", source_id="2"),
            SearchResult(chunk_id=3, content="c", score=-3.0, source_type="c", source_id="3"),
        ]
        vec = [
            SearchResult(chunk_id=2, content="b", score=0.9, source_type="c", source_id="2"),
            SearchResult(chunk_id=4, content="d", score=0.8, source_type="c", source_id="4"),
            SearchResult(chunk_id=1, content="a", score=0.7, source_type="c", source_id="1"),
        ]

        fused = _rrf_fusion(bm25, vec, k=60)
        # chunk_id 2 appears at rank 2 in bm25 and rank 1 in vec => highest combined
        # chunk_id 1 appears at rank 1 in bm25 and rank 3 in vec
        ids = [r.chunk_id for r in fused]
        assert 1 in ids
        assert 2 in ids
        assert 3 in ids
        assert 4 in ids

    def test_fusion_with_no_overlap(self):
        bm25 = [SearchResult(chunk_id=1, content="a", score=-1.0, source_type="c", source_id="1")]
        vec = [SearchResult(chunk_id=2, content="b", score=0.9, source_type="c", source_id="2")]

        fused = _rrf_fusion(bm25, vec)
        assert len(fused) == 2
        ids = [r.chunk_id for r in fused]
        assert 1 in ids
        assert 2 in ids

    def test_fusion_empty_inputs(self):
        assert _rrf_fusion([], []) == []

    def test_bm25_only_gets_ranks(self):
        bm25 = [
            SearchResult(chunk_id=1, content="a", score=-1.0, source_type="c", source_id="1"),
        ]
        fused = _rrf_fusion(bm25, [])
        assert len(fused) == 1
        assert fused[0].bm25_rank == 1
        assert fused[0].vec_rank is None


class TestSearch:
    def test_bm25_only_fallback(self, tmp_path):
        """When vec search returns empty, falls back to BM25-only."""
        conn = _init_db(tmp_path / "test.db")
        with patch("istota.memory.search.ensure_vec_table", return_value=False):
            _insert_chunks(conn, "alice", "conversation", "1", ["Quantum computing research"], None)

        with patch("istota.memory.search._search_vec", return_value=[]):
            results = search(conn, "alice", "quantum computing", limit=5)

        assert len(results) > 0
        assert results[0].bm25_rank == 1
        conn.close()

    def test_hybrid_search_with_mock_vec(self, tmp_path):
        """When vec results are available, RRF fusion is used."""
        conn = _init_db(tmp_path / "test.db")
        with patch("istota.memory.search.ensure_vec_table", return_value=False):
            _insert_chunks(conn, "alice", "conversation", "1", ["Neural network training"], None)

        # Get the chunk_id that was inserted
        row = conn.execute("SELECT id FROM memory_chunks LIMIT 1").fetchone()
        chunk_id = row[0]

        mock_vec_result = SearchResult(
            chunk_id=chunk_id, content="Neural network training",
            score=0.95, source_type="conversation", source_id="1",
        )
        with patch("istota.memory.search._search_vec", return_value=[mock_vec_result]):
            results = search(conn, "alice", "neural network", limit=5)

        assert len(results) > 0
        conn.close()

    def test_exclude_conversation_task_ids_drops_matching(self, tmp_path):
        """Conversation chunks already in context are filtered out of recall."""
        conn = _init_db(tmp_path / "test.db")
        with patch("istota.memory.search.ensure_vec_table", return_value=False):
            _insert_chunks(conn, "alice", "conversation", "100", ["Recurrent neural networks"], None)
            _insert_chunks(conn, "alice", "conversation", "101", ["Convolutional neural networks"], None)

        with patch("istota.memory.search._search_vec", return_value=[]):
            results = search(
                conn, "alice", "neural networks", limit=5,
                exclude_conversation_task_ids={100},
            )

        assert all(r.source_id != "100" for r in results)
        assert any(r.source_id == "101" for r in results)
        conn.close()

    def test_exclude_conversation_task_ids_keeps_other_source_types(self, tmp_path):
        """Exclude only applies to conversation chunks, not memory_file."""
        conn = _init_db(tmp_path / "test.db")
        with patch("istota.memory.search.ensure_vec_table", return_value=False):
            _insert_chunks(conn, "alice", "conversation", "100", ["Quantum entanglement"], None)
            _insert_chunks(conn, "alice", "memory_file", "100", ["Quantum entanglement notes"], None)

        with patch("istota.memory.search._search_vec", return_value=[]):
            results = search(
                conn, "alice", "quantum entanglement", limit=5,
                exclude_conversation_task_ids={100},
            )

        # The memory_file chunk with source_id "100" should still appear.
        kinds = {(r.source_type, r.source_id) for r in results}
        assert ("memory_file", "100") in kinds
        assert ("conversation", "100") not in kinds
        conn.close()


class TestCrossNamespaceDedup:
    """ISSUE-471 — the user- and channel-namespace copies of one exchange are one memory.

    An older release indexed a completed task under the user *and* under
    `channel:<token>`, and a text repeated in another room still makes two rows.
    `_recall_memories` searches both namespaces in one call, so for the task's
    own author both rows are in scope for the same query. They are
    byte-identical text, so they fuse to adjacent scores and both land in the
    result — spending two slots of a small fixed recall budget on one memory.
    """

    def _index_both(self, conn, prompt, result, task_id="500"):
        with patch("istota.memory.search.ensure_vec_table", return_value=False):
            index_conversation(conn, "alice", task_id, prompt, result)
            index_conversation(conn, "channel:room1", task_id, prompt, result)

    def test_the_two_namespace_copies_collapse_to_one_result(self, tmp_path):
        conn = _init_db(tmp_path / "test.db")
        self._index_both(conn, "where is the permit filed", "in the cottonwood folder")

        with patch("istota.memory.search._search_vec", return_value=[]):
            results = search(
                conn, "alice", "cottonwood permit",
                limit=5, include_user_ids=["channel:room1"],
            )

        assert len(results) == 1, [r.content for r in results]
        # Both rows are still in the store — the collapse is at read time.
        assert conn.execute(
            "SELECT COUNT(*) FROM memory_chunks WHERE content_hash = ?",
            (results[0].content_hash,),
        ).fetchone()[0] == 2
        conn.close()

    def test_a_distinct_memory_still_comes_back_alongside(self, tmp_path):
        """Guards the assertion above against being satisfied by returning nothing."""
        conn = _init_db(tmp_path / "test.db")
        self._index_both(conn, "where is the permit filed", "in the cottonwood folder")
        with patch("istota.memory.search.ensure_vec_table", return_value=False):
            _insert_chunks(conn, "alice", "conversation", "501",
                           ["the cottonwood survey is due friday"], None)

        with patch("istota.memory.search._search_vec", return_value=[]):
            results = search(
                conn, "alice", "cottonwood",
                limit=5, include_user_ids=["channel:room1"],
            )

        assert len(results) == 2
        assert len({r.content for r in results}) == 2
        conn.close()

    def test_distinct_content_is_never_collapsed(self, tmp_path):
        """Same source, same namespace, different text — two memories, two slots.

        Green before the fix as well as after: it is the over-dedup control,
        not a regression test.
        """
        conn = _init_db(tmp_path / "test.db")
        with patch("istota.memory.search.ensure_vec_table", return_value=False):
            _insert_chunks(conn, "alice", "conversation", "1", ["heron sighting at dawn"], None)
            _insert_chunks(conn, "alice", "conversation", "2", ["heron sighting at dusk"], None)

        with patch("istota.memory.search._search_vec", return_value=[]):
            results = search(conn, "alice", "heron sighting", limit=5)

        assert len(results) == 2
        conn.close()

    def test_the_higher_ranked_copy_is_the_one_kept(self, tmp_path):
        """Which namespace won is not information; the fused rank decides."""
        conn = _init_db(tmp_path / "test.db")
        self._index_both(conn, "where is the permit filed", "in the cottonwood folder")

        channel_id, content, chash = conn.execute(
            "SELECT id, content, content_hash FROM memory_chunks "
            "WHERE user_id = 'channel:room1' LIMIT 1"
        ).fetchone()

        # Only the channel copy is in the vector pass, so it fuses strictly
        # higher than its user-namespace twin whatever the BM25 order was.
        vec_hit = SearchResult(
            chunk_id=channel_id, content=content, score=0.99,
            source_type="conversation", source_id="500", content_hash=chash,
        )
        with patch("istota.memory.search._search_vec", return_value=[vec_hit]):
            results = search(
                conn, "alice", "cottonwood permit",
                limit=5, include_user_ids=["channel:room1"],
            )

        assert len(results) == 1
        assert results[0].chunk_id == channel_id
        conn.close()

    def test_dedup_runs_before_the_limit_truncation(self, tmp_path):
        """A duplicate must not consume a slot a third memory could have had.

        Both copies are put in the vector pass so they fuse to ranks 1 and 2,
        which is what makes `limit=2` discriminating: truncating first hands
        back one memory in two slots.
        """
        conn = _init_db(tmp_path / "test.db")
        self._index_both(conn, "where is the permit filed", "in the cottonwood folder")
        with patch("istota.memory.search.ensure_vec_table", return_value=False):
            _insert_chunks(conn, "alice", "conversation", "501",
                           ["the cottonwood survey is due friday"], None)

        pair = [
            SearchResult(chunk_id=cid, content=content, score=0.99,
                         source_type="conversation", source_id="500",
                         content_hash=chash)
            for cid, content, chash in conn.execute(
                "SELECT id, content, content_hash FROM memory_chunks "
                "WHERE source_id = '500'"
            ).fetchall()
        ]
        assert len(pair) == 2

        with patch("istota.memory.search._search_vec", return_value=pair):
            results = search(
                conn, "alice", "cottonwood",
                limit=2, include_user_ids=["channel:room1"],
            )

        assert len(results) == 2
        assert len({r.content for r in results}) == 2
        conn.close()

    def test_both_sql_paths_carry_the_content_hash(self, tmp_path):
        """The dedup key is the stored column, so both readers must select it."""
        conn = _init_db(tmp_path / "test.db")
        with patch("istota.memory.search.ensure_vec_table", return_value=False):
            _insert_chunks(conn, "alice", "conversation", "1", ["osprey nesting platform"], None)
        stored = conn.execute("SELECT content_hash FROM memory_chunks").fetchone()[0]

        bm25 = _search_bm25(conn, "alice", "osprey nesting", limit=5)
        assert [r.content_hash for r in bm25] == [stored]

        row = conn.execute(
            "SELECT id, content, content_hash FROM memory_chunks"
        ).fetchone()
        vec_conn = MagicMock()
        vec_conn.execute.return_value = iter([
            (row[0], 0.1, row[1], "conversation", "1", None, "2026-01-01", row[2]),
        ])
        with patch("istota.memory.search.enable_vec_extension", return_value=True), \
             patch("istota.memory.search.embed_text", return_value=[0.0] * 384):
            vec = _search_vec(vec_conn, "alice", "osprey", limit=5)
        # The row is hand-written, so it pins the index and not the column
        # list. Assert the statement too, or dropping `mc.content_hash` from
        # the SELECT leaves this green — and the real cost of that is not a
        # lost dedup: `row[7]` would raise inside the fetch loop, which the
        # surrounding `except Exception` swallows at debug level, so the whole
        # vector pass returns [] and search silently degrades to BM25-only.
        assert "mc.content_hash" in vec_conn.execute.call_args[0][0]
        assert [r.content_hash for r in vec] == [stored]
        conn.close()

    def test_the_key_is_the_content_alone_not_content_per_source(self, tmp_path):
        """Identical text indexed by two paths is one memory, whatever the source.

        The key has no source component, so the collapse is wider than the
        two-namespace case that motivated it — a line that reached the room's
        notes and a conversation is still one thing to read. It is only ever
        wider *across* namespaces: `UNIQUE(user_id, content_hash)` already
        makes a second copy under one user impossible, which is why both rows
        here are needed to make the case at all.
        """
        conn = _init_db(tmp_path / "test.db")
        line = "the kestrel box needs a new lid"
        with patch("istota.memory.search.ensure_vec_table", return_value=False):
            _insert_chunks(conn, "alice", "conversation", "1", [line], None)
            _insert_chunks(conn, "channel:room1", "channel_memory", "/notes.md",
                           [line], None)
        assert conn.execute("SELECT COUNT(*) FROM memory_chunks").fetchone()[0] == 2

        with patch("istota.memory.search._search_vec", return_value=[]):
            results = search(
                conn, "alice", "kestrel box",
                limit=5, include_user_ids=["channel:room1"],
            )

        assert len(results) == 1
        conn.close()


class TestGetStats:
    def test_stats_with_data(self, tmp_path):
        conn = _init_db(tmp_path / "test.db")
        with patch("istota.memory.search.ensure_vec_table", return_value=False):
            _insert_chunks(conn, "alice", "conversation", "1", ["chunk one"], None)
            _insert_chunks(conn, "alice", "conversation", "2", ["chunk two"], None)
            _insert_chunks(conn, "alice", "memory_file", "/f.md", ["chunk three"], None)

        with patch("istota.memory.search.enable_vec_extension", return_value=False):
            stats = get_stats(conn, "alice")

        assert stats["total_chunks"] == 3
        assert stats["by_source_type"]["conversation"] == 2
        assert stats["by_source_type"]["memory_file"] == 1
        assert stats["user_id"] == "alice"
        conn.close()

    def test_stats_empty(self, tmp_path):
        conn = _init_db(tmp_path / "test.db")
        with patch("istota.memory.search.enable_vec_extension", return_value=False):
            stats = get_stats(conn, "alice")
        assert stats["total_chunks"] == 0
        conn.close()


class TestReindexAll:
    def test_reindex_conversations(self, tmp_path):
        conn = _init_db(tmp_path / "test.db")

        # Insert a completed task directly
        conn.execute(
            "INSERT INTO tasks (user_id, source_type, prompt, result, status, created_at) "
            "VALUES (?, ?, ?, ?, 'completed', datetime('now'))",
            ("alice", "talk", "What is AI?", "AI is artificial intelligence."),
        )
        conn.commit()

        config = MagicMock()
        config.workspace_path = None

        with patch("istota.memory.search.ensure_vec_table", return_value=False):
            stats = reindex_all(conn, config, "alice", lookback_days=1)

        assert stats["conversations"] >= 1
        assert stats["chunks"] >= 1
        conn.close()

    def test_a_task_later_on_the_lookback_boundary_day_is_reindexed(self, tmp_path):
        """`created_at` is `datetime('now')`, space-separated; an `isoformat()`
        bound's `T` sorted above every row of its own day (ISSUE-1193)."""
        from datetime import datetime, timedelta, timezone

        conn = _init_db(tmp_path / "test.db")
        boundary_day = datetime.now(timezone.utc) - timedelta(days=1)
        created = boundary_day.replace(hour=23, minute=59, second=59)
        conn.execute(
            "INSERT INTO tasks (user_id, source_type, prompt, result, status, created_at) "
            "VALUES (?, ?, ?, ?, 'completed', ?)",
            ("alice", "talk", "What is AI?", "AI is artificial intelligence.",
             created.strftime("%Y-%m-%d %H:%M:%S")),
        )
        conn.commit()

        config = MagicMock()
        config.workspace_path = None

        with patch("istota.memory.search.ensure_vec_table", return_value=False):
            stats = reindex_all(conn, config, "alice", lookback_days=1)

        assert stats["conversations"] == 1
        conn.close()

    def test_reindex_memory_files(self, tmp_path):
        conn = _init_db(tmp_path / "test.db")

        # Create mock memory files
        memories_dir = tmp_path / "mount" / "Users" / "alice" / "memories"
        memories_dir.mkdir(parents=True)
        (memories_dir / "2026-02-01.md").write_text("Learned about Python decorators today.")

        config = MagicMock()
        config.workspace_path = tmp_path / "mount"
        config.workspace_mount_path = None

        with patch("istota.memory.search.ensure_vec_table", return_value=False), \
             patch("istota.memory.search.enable_vec_extension", return_value=False):
            stats = reindex_all(conn, config, "alice", lookback_days=1)

        assert stats["memory_files"] >= 1
        conn.close()

    def test_reindex_channel_memory_files(self, tmp_path):
        conn = _init_db(tmp_path / "test.db")

        # Create channel memory files
        channel_memories = tmp_path / "mount" / "Channels" / "room123" / "memories"
        channel_memories.mkdir(parents=True)
        (channel_memories / "2026-02-07.md").write_text("- Decided to use GraphQL (alice)")

        config = MagicMock()
        config.workspace_path = tmp_path / "mount"
        config.workspace_mount_path = None

        with patch("istota.memory.search.ensure_vec_table", return_value=False), \
             patch("istota.memory.search.enable_vec_extension", return_value=False):
            stats = reindex_all(conn, config, "alice", lookback_days=1)

        assert stats.get("channel_memories", 0) >= 1
        conn.close()


class TestOnlyTheUsersOwnTurnsAreReindexed:
    @staticmethod
    def _turns(conn):
        """The user's own task and mail, and one task each by somebody else."""
        from istota import db

        def _completed(prompt, **columns):
            task_id = db.create_task(conn, prompt=prompt, user_id="alice", **columns)
            db.update_task_status(conn, task_id, "completed", result="the answer")
            return task_id

        own = _completed("own talk turn", source_type="talk", conversation_token="r1")
        own_mail = _completed("own mail turn", source_type="email")
        db.mark_email_processed(conn, "uid-own", "alice@example.com", user_id="alice",
                                task_id=own_mail, routing_method="sender_match")
        labelled = _completed("labelled turn", source_type="email", conversation_token="r2")
        db.add_message(conn, "r2", role="user", body="b", origin_surface="email",
                       task_id=labelled, author_label="carol@example.com")
        roomless = _completed("roomless turn", source_type="email")
        db.mark_email_processed(conn, "uid-stranger", "carol@example.com", user_id="alice",
                                task_id=roomless, routing_method="plus_address")
        guest = _completed("guest turn", source_type="talk", conversation_token="r3")
        conn.execute("UPDATE tasks SET guest_participant_id = 1 WHERE id = ?", (guest,))
        conn.commit()
        return {"own": own, "labelled": labelled, "guest": guest}

    def test_a_correspondents_and_a_guests_text_stay_out(self, tmp_path):
        conn = _init_db(tmp_path / "test.db")
        self._turns(conn)
        config = MagicMock()
        config.workspace_path = None

        with patch("istota.memory.search.ensure_vec_table", return_value=False):
            stats = reindex_all(conn, config, "alice", lookback_days=1)

        blob = "\n".join(
            r["content"] for r in conn.execute("SELECT content FROM memory_chunks").fetchall()
        )
        assert "own talk turn" in blob and "own mail turn" in blob
        assert stats["conversations"] == 2
        for text in ("labelled turn", "roomless turn", "guest turn"):
            assert text not in blob
        conn.close()

    def test_the_index_verb_refuses_somebody_elses_turn(self, tmp_path, monkeypatch):
        from istota.skills.memory_search import cmd_index_conversation

        conn = _init_db(tmp_path / "test.db")
        ids = self._turns(conn)
        conn.close()
        monkeypatch.setenv("ISTOTA_DB_PATH", str(tmp_path / "test.db"))
        monkeypatch.setenv("ISTOTA_USER_ID", "alice")

        with patch("istota.memory.search.ensure_vec_table", return_value=False):
            for name in ("labelled", "guest"):
                out = cmd_index_conversation(SimpleNamespace(task_id=ids[name]))
                assert out["reason"] == "not_owner_turn"
            out = cmd_index_conversation(SimpleNamespace(task_id=ids["own"]))

        assert out["status"] == "ok" and out["chunks_inserted"] > 0


class TestIncludeUserIds:
    """Tests for multi-user search support (include_user_ids parameter)."""

    def test_search_bm25_includes_channel(self, tmp_path):
        conn = _init_db(tmp_path / "test.db")
        with patch("istota.memory.search.ensure_vec_table", return_value=False):
            _insert_chunks(conn, "alice", "conversation", "1", ["user data"], None)
            _insert_chunks(conn, "channel:room123", "channel_memory", "f1", ["channel decision"], None)

        with patch("istota.memory.search._search_vec", return_value=[]):
            results = search(
                conn, "alice", "decision",
                limit=5, include_user_ids=["channel:room123"],
            )

        contents = [r.content for r in results]
        assert "channel decision" in contents
        conn.close()

    def test_search_bm25_without_include_user_ids(self, tmp_path):
        """Without include_user_ids, only user's own chunks are returned."""
        conn = _init_db(tmp_path / "test.db")
        with patch("istota.memory.search.ensure_vec_table", return_value=False):
            _insert_chunks(conn, "alice", "conversation", "1", ["user data"], None)
            _insert_chunks(conn, "channel:room123", "channel_memory", "f1", ["channel decision"], None)

        with patch("istota.memory.search._search_vec", return_value=[]):
            results = search(conn, "alice", "decision", limit=5)

        contents = [r.content for r in results]
        assert "channel decision" not in contents
        conn.close()

    def test_stats_includes_channel(self, tmp_path):
        conn = _init_db(tmp_path / "test.db")
        with patch("istota.memory.search.ensure_vec_table", return_value=False):
            _insert_chunks(conn, "alice", "conversation", "1", ["user chunk"], None)
            _insert_chunks(conn, "channel:room123", "channel_memory", "f1", ["channel chunk"], None)

        with patch("istota.memory.search.enable_vec_extension", return_value=False):
            stats = get_stats(conn, "alice", include_user_ids=["channel:room123"])

        assert stats["total_chunks"] == 2
        assert stats["by_source_type"].get("channel_memory") == 1
        conn.close()

    def test_stats_without_include_user_ids(self, tmp_path):
        conn = _init_db(tmp_path / "test.db")
        with patch("istota.memory.search.ensure_vec_table", return_value=False):
            _insert_chunks(conn, "alice", "conversation", "1", ["user chunk"], None)
            _insert_chunks(conn, "channel:room123", "channel_memory", "f1", ["channel chunk"], None)

        with patch("istota.memory.search.enable_vec_extension", return_value=False):
            stats = get_stats(conn, "alice")

        assert stats["total_chunks"] == 1
        conn.close()


class TestChunkMetadata:
    """Tests for topic and entities metadata on chunks."""

    def test_insert_with_topic(self, tmp_path):
        conn = _init_db(tmp_path / "test.db")
        with patch("istota.memory.search.ensure_vec_table", return_value=False):
            _insert_chunks(conn, "alice", "conversation", "1",
                          ["Python programming"], None, topic="tech")

        row = conn.execute("SELECT topic FROM memory_chunks WHERE user_id = 'alice'").fetchone()
        assert row[0] == "tech"
        conn.close()

    def test_insert_with_entities(self, tmp_path):
        conn = _init_db(tmp_path / "test.db")
        with patch("istota.memory.search.ensure_vec_table", return_value=False):
            _insert_chunks(conn, "alice", "conversation", "1",
                          ["Carol uses Python"], None, entities=["carol", "python"])

        row = conn.execute("SELECT entities FROM memory_chunks WHERE user_id = 'alice'").fetchone()
        assert json.loads(row[0]) == ["carol", "python"]
        conn.close()

    def test_insert_without_metadata_defaults_null(self, tmp_path):
        conn = _init_db(tmp_path / "test.db")
        with patch("istota.memory.search.ensure_vec_table", return_value=False):
            _insert_chunks(conn, "alice", "conversation", "1", ["plain chunk"], None)

        row = conn.execute("SELECT topic, entities FROM memory_chunks WHERE user_id = 'alice'").fetchone()
        assert row[0] is None
        assert row[1] is None
        conn.close()

    def test_index_conversation_with_metadata(self, tmp_path):
        conn = _init_db(tmp_path / "test.db")
        with patch("istota.memory.search.ensure_vec_table", return_value=False):
            n = index_conversation(conn, "alice", 1, "What is FastAPI?", "A web framework",
                                  topic="tech", entities=["fastapi"])

        assert n >= 1
        row = conn.execute("SELECT topic, entities FROM memory_chunks WHERE user_id = 'alice'").fetchone()
        assert row[0] == "tech"
        conn.close()

    def test_index_file_with_metadata(self, tmp_path):
        conn = _init_db(tmp_path / "test.db")
        with patch("istota.memory.search.ensure_vec_table", return_value=False), \
             patch("istota.memory.search.enable_vec_extension", return_value=False):
            n = index_file(conn, "alice", "/path/mem.md", "Some content",
                          topic="personal", entities=["carol"])

        assert n >= 1
        row = conn.execute("SELECT topic FROM memory_chunks WHERE user_id = 'alice'").fetchone()
        assert row[0] == "personal"
        conn.close()


class TestFilteredSearch:
    """Tests for topic and entity filtering in search."""

    def test_search_filter_by_topic(self, tmp_path):
        conn = _init_db(tmp_path / "test.db")
        with patch("istota.memory.search.ensure_vec_table", return_value=False):
            _insert_chunks(conn, "alice", "conversation", "1",
                          ["Python web framework discussion"], None, topic="tech")
            _insert_chunks(conn, "alice", "conversation", "2",
                          ["Python for data analysis at work"], None, topic="work")

        with patch("istota.memory.search._search_vec", return_value=[]):
            results = search(conn, "alice", "Python", topics=["tech"])

        # Should get tech chunk + not the work chunk (unless it has NULL topic)
        topics = [r.source_id for r in results]
        assert "1" in topics
        assert "2" not in topics
        conn.close()

    def test_search_topic_filter_includes_null(self, tmp_path):
        """Chunks with NULL topic are always included in filtered searches."""
        conn = _init_db(tmp_path / "test.db")
        with patch("istota.memory.search.ensure_vec_table", return_value=False):
            _insert_chunks(conn, "alice", "conversation", "1",
                          ["Python programming guide"], None, topic="tech")
            _insert_chunks(conn, "alice", "conversation", "2",
                          ["Python legacy chunk without topic"], None)  # NULL topic

        with patch("istota.memory.search._search_vec", return_value=[]):
            results = search(conn, "alice", "Python", topics=["tech"])

        source_ids = [r.source_id for r in results]
        assert "1" in source_ids  # tech topic matches
        assert "2" in source_ids  # NULL topic included
        conn.close()

    def test_search_filter_by_entity(self, tmp_path):
        conn = _init_db(tmp_path / "test.db")
        with patch("istota.memory.search.ensure_vec_table", return_value=False):
            _insert_chunks(conn, "alice", "conversation", "1",
                          ["Carol works on Istota project"], None,
                          entities=["carol", "istota"])
            _insert_chunks(conn, "alice", "conversation", "2",
                          ["Alice works on Hermes project"], None,
                          entities=["alice", "hermes"])

        with patch("istota.memory.search._search_vec", return_value=[]):
            results = search(conn, "alice", "works on", entities=["carol"])

        source_ids = [r.source_id for r in results]
        assert "1" in source_ids
        assert "2" not in source_ids
        conn.close()

    def test_search_no_filter_returns_all(self, tmp_path):
        conn = _init_db(tmp_path / "test.db")
        with patch("istota.memory.search.ensure_vec_table", return_value=False):
            _insert_chunks(conn, "alice", "conversation", "1",
                          ["tech stuff"], None, topic="tech")
            _insert_chunks(conn, "alice", "conversation", "2",
                          ["work stuff"], None, topic="work")

        with patch("istota.memory.search._search_vec", return_value=[]):
            results = search(conn, "alice", "stuff")

        assert len(results) == 2
        conn.close()

    def test_bm25_topic_filter(self, tmp_path):
        """Direct test of _search_bm25 with topic filter."""
        conn = _init_db(tmp_path / "test.db")
        with patch("istota.memory.search.ensure_vec_table", return_value=False):
            _insert_chunks(conn, "alice", "conversation", "1",
                          ["Machine learning project"], None, topic="tech")
            _insert_chunks(conn, "alice", "conversation", "2",
                          ["Machine learning salary discussion"], None, topic="finance")

        results = _search_bm25(conn, "alice", "machine learning", 10, topics=["tech"])

        source_ids = [r.source_id for r in results]
        assert "1" in source_ids
        assert "2" not in source_ids
        conn.close()


class TestVecAdaptiveK:
    """Tests for ISSUE-041 — adaptive KNN k in _search_vec."""

    def _make_row(self, chunk_id, distance=0.1):
        # Matches the column order returned by _search_vec's SELECT
        # (..., mc.metadata_json, mc.created_at, mc.content_hash).
        return (chunk_id, distance, f"content {chunk_id}", "conversation",
                str(chunk_id), None, "2026-01-01", f"hash{chunk_id}")

    def _capture_execute(self, batches):
        """Build a fake conn.execute that yields one batch per call and records k."""
        call_ks: list[int] = []
        idx = {"i": 0}

        def fake_execute(sql, params):
            # k is the 2nd positional param (after serialized embedding).
            call_ks.append(params[1])
            i = idx["i"]
            idx["i"] = i + 1
            return iter(batches[i] if i < len(batches) else [])

        conn = MagicMock()
        conn.execute.side_effect = fake_execute
        return conn, call_ks

    def test_starts_wider_with_filters(self):
        """When any post-filter is active, initial k is limit*10 (vs limit*5 without).

        The episode-window filter (ISSUE-109 #2) is itself a post-filter and is
        on by default, so the no-filter baseline opts out via include_expired."""
        conn_no, ks_no = self._capture_execute([[self._make_row(i) for i in range(10)]])
        conn_filt, ks_filt = self._capture_execute([[self._make_row(i) for i in range(10)]])

        with patch("istota.memory.search.enable_vec_extension", return_value=True), \
             patch("istota.memory.search.embed_text", return_value=[0.0] * 384):
            _search_vec(conn_no, "alice", "q", limit=10, include_expired=True)
            _search_vec(conn_filt, "alice", "q", limit=10, topics=["tech"])

        assert ks_no[0] == 50   # limit * 5
        assert ks_filt[0] == 100  # limit * 10

    def test_grows_k_when_filter_starves_results(self):
        """If post-filter leaves fewer than `limit` results, k doubles and re-runs."""
        # First call: 2 rows survive the filter (too few). Second: 6 more rows.
        first = [self._make_row(i) for i in (1, 2)]
        second = [self._make_row(i) for i in (1, 2, 3, 4, 5, 6, 7, 8)]
        conn, ks = self._capture_execute([first, second])

        with patch("istota.memory.search.enable_vec_extension", return_value=True), \
             patch("istota.memory.search.embed_text", return_value=[0.0] * 384):
            results = _search_vec(conn, "alice", "q", limit=5, topics=["tech"])

        assert len(ks) == 2
        assert ks[1] == ks[0] * 2
        # Dedup by chunk_id: total distinct chunks across both batches = 8.
        assert len(results) == 5
        assert [r.chunk_id for r in results] == [1, 2, 3, 4, 5]

    def test_stops_when_no_new_rows(self):
        """If a larger k returns no new chunk ids, stop (pool exhausted)."""
        first = [self._make_row(i) for i in (1, 2)]
        # Same rows on second pass — post-filter admits nothing new.
        second = [self._make_row(i) for i in (1, 2)]
        conn, ks = self._capture_execute([first, second, [self._make_row(99)]])

        with patch("istota.memory.search.enable_vec_extension", return_value=True), \
             patch("istota.memory.search.embed_text", return_value=[0.0] * 384):
            results = _search_vec(conn, "alice", "q", limit=10, topics=["tech"])

        # Should have stopped after the 2nd call (no new rows), not tried 3rd.
        assert len(ks) == 2
        assert len(results) == 2

    def test_caps_at_max_k(self):
        """Growth stops once k reaches _VEC_MAX_K, even if still short of limit."""
        # Every iteration returns the same 1 row — never satisfies limit=10.
        batches = [[self._make_row(i)] for i in range(20)]
        conn, ks = self._capture_execute(batches)

        with patch("istota.memory.search.enable_vec_extension", return_value=True), \
             patch("istota.memory.search.embed_text", return_value=[0.0] * 384):
            _search_vec(conn, "alice", "q", limit=10, topics=["tech"])

        assert ks[-1] == _VEC_MAX_K
        # Sequence should be non-decreasing and monotonically doubling up to cap.
        assert ks == sorted(ks)
        assert ks[0] == 100  # limit*10 with filters

    def test_single_pass_when_first_batch_satisfies_limit(self):
        """If first KNN pass yields >= limit rows, no second call."""
        rows = [self._make_row(i) for i in range(50)]
        conn, ks = self._capture_execute([rows])

        with patch("istota.memory.search.enable_vec_extension", return_value=True), \
             patch("istota.memory.search.embed_text", return_value=[0.0] * 384):
            results = _search_vec(conn, "alice", "q", limit=10)

        assert len(ks) == 1
        assert len(results) == 10


# ---------------------------------------------------------------------------
# TestCleanupOldChunks (Item 4: unified memory retention)
# ---------------------------------------------------------------------------


from datetime import datetime, timedelta, timezone


def _insert_chunk_with_age(
    conn,
    user_id: str,
    source_type: str,
    source_id: str,
    content: str,
    age_days: int,
) -> int:
    """Insert a memory_chunk with a backdated created_at."""
    import hashlib
    h = hashlib.sha256(content.encode()).hexdigest()
    when = (
        (datetime.now(timezone.utc) - timedelta(days=age_days))
        .replace(tzinfo=None)
        .isoformat()
    )
    cur = conn.execute(
        "INSERT INTO memory_chunks (user_id, source_type, source_id, chunk_index, content, content_hash, created_at) "
        "VALUES (?, ?, ?, 0, ?, ?, ?)",
        (user_id, source_type, source_id, content, h, when),
    )
    conn.commit()
    return cur.lastrowid


class TestCleanupOldChunks:
    def test_deletes_ephemeral_chunks_older_than_retention(self, tmp_path):
        conn = _init_db(tmp_path / "test.db")
        old = _insert_chunk_with_age(conn, "alice", "conversation", "task1", "old conv", age_days=120)
        recent = _insert_chunk_with_age(conn, "alice", "conversation", "task2", "recent", age_days=10)

        deleted = cleanup_old_chunks(conn, "alice", retention_days=90)
        assert deleted == 1
        rows = conn.execute("SELECT id FROM memory_chunks").fetchall()
        ids = {r[0] for r in rows}
        assert old not in ids
        assert recent in ids

    def test_preserves_chunks_newer_than_retention(self, tmp_path):
        conn = _init_db(tmp_path / "test.db")
        _insert_chunk_with_age(conn, "alice", "memory_file", "f1", "young", age_days=30)
        deleted = cleanup_old_chunks(conn, "alice", retention_days=90)
        assert deleted == 0
        assert conn.execute("SELECT COUNT(*) FROM memory_chunks").fetchone()[0] == 1

    def test_preserves_user_memory_chunks_regardless_of_age(self, tmp_path):
        conn = _init_db(tmp_path / "test.db")
        _insert_chunk_with_age(conn, "alice", "user_memory", "USER.md", "durable", age_days=999)
        deleted = cleanup_old_chunks(conn, "alice", retention_days=90)
        assert deleted == 0
        assert conn.execute("SELECT COUNT(*) FROM memory_chunks").fetchone()[0] == 1

    def test_retention_zero_is_noop(self, tmp_path):
        conn = _init_db(tmp_path / "test.db")
        _insert_chunk_with_age(conn, "alice", "conversation", "t", "ancient", age_days=10000)
        deleted = cleanup_old_chunks(conn, "alice", retention_days=0)
        assert deleted == 0
        assert conn.execute("SELECT COUNT(*) FROM memory_chunks").fetchone()[0] == 1

    def test_retention_negative_is_noop(self, tmp_path):
        conn = _init_db(tmp_path / "test.db")
        _insert_chunk_with_age(conn, "alice", "conversation", "t", "ancient", age_days=10000)
        deleted = cleanup_old_chunks(conn, "alice", retention_days=-5)
        assert deleted == 0

    def test_user_id_scoped(self, tmp_path):
        conn = _init_db(tmp_path / "test.db")
        _insert_chunk_with_age(conn, "alice", "conversation", "t1", "alice old", age_days=200)
        _insert_chunk_with_age(conn, "bob", "conversation", "t2", "bob old", age_days=200)
        deleted = cleanup_old_chunks(conn, "alice", retention_days=90)
        assert deleted == 1
        rows = conn.execute("SELECT user_id FROM memory_chunks").fetchall()
        assert {r[0] for r in rows} == {"bob"}

    def test_default_source_types_include_channel_memory(self, tmp_path):
        conn = _init_db(tmp_path / "test.db")
        _insert_chunk_with_age(conn, "channel:abc", "channel_memory", "/p/2025-01-01.md", "old chan", age_days=200)
        deleted = cleanup_old_chunks(conn, "channel:abc", retention_days=90)
        assert deleted == 1

    def test_fts_rows_cleared_via_trigger(self, tmp_path):
        conn = _init_db(tmp_path / "test.db")
        cid = _insert_chunk_with_age(conn, "alice", "conversation", "t", "needle in haystack", age_days=200)
        # Confirm FTS row exists pre-cleanup
        fts_before = conn.execute(
            "SELECT COUNT(*) FROM memory_chunks_fts WHERE rowid = ?", (cid,)
        ).fetchone()[0]
        assert fts_before == 1
        cleanup_old_chunks(conn, "alice", retention_days=90)
        fts_after = conn.execute(
            "SELECT COUNT(*) FROM memory_chunks_fts WHERE rowid = ?", (cid,)
        ).fetchone()[0]
        assert fts_after == 0

    def test_custom_source_types_filter(self, tmp_path):
        conn = _init_db(tmp_path / "test.db")
        _insert_chunk_with_age(conn, "alice", "conversation", "t1", "conv", age_days=200)
        _insert_chunk_with_age(conn, "alice", "memory_file", "f1", "memfile", age_days=200)
        # Only sweep "conversation"
        deleted = cleanup_old_chunks(
            conn, "alice", retention_days=90, source_types=("conversation",)
        )
        assert deleted == 1
        rows = conn.execute("SELECT source_type FROM memory_chunks").fetchall()
        assert {r[0] for r in rows} == {"memory_file"}

    def test_production_write_path_timestamp_format(self, tmp_path):
        """Regression for the SQLite/Python ISO format mismatch.

        Production INSERTs rely on the `created_at` column default
        (`datetime('now')`), which writes ``'YYYY-MM-DD HH:MM:SS'`` — SPACE
        separator. A cutoff using Python's ``isoformat()`` would use ``'T'``
        and lex-compare as GREATER than the space form on the same date,
        deleting rows up to 24h newer than the retention boundary.

        This test exercises the real write path (no explicit created_at) +
        ages rows via SQLite's own ``datetime('now', '-N days')``, then asserts
        that a row aged inside the retention window is preserved.
        """
        import hashlib
        conn = _init_db(tmp_path / "test.db")
        # Insert via the column default (mirrors production INSERTs in
        # _insert_chunks). No created_at supplied.
        h = hashlib.sha256(b"young content").hexdigest()
        cur = conn.execute(
            "INSERT INTO memory_chunks (user_id, source_type, source_id, chunk_index, content, content_hash) "
            "VALUES (?, ?, ?, 0, ?, ?)",
            ("alice", "conversation", "t1", "young content", h),
        )
        young_id = cur.lastrowid
        # Backdate to 30 days ago, again using SQLite's datetime() so the
        # stored format matches the column default exactly.
        conn.execute(
            "UPDATE memory_chunks SET created_at = datetime('now', '-30 days') WHERE id = ?",
            (young_id,),
        )
        h2 = hashlib.sha256(b"old content").hexdigest()
        cur = conn.execute(
            "INSERT INTO memory_chunks (user_id, source_type, source_id, chunk_index, content, content_hash) "
            "VALUES (?, ?, ?, 0, ?, ?)",
            ("alice", "conversation", "t2", "old content", h2),
        )
        old_id = cur.lastrowid
        conn.execute(
            "UPDATE memory_chunks SET created_at = datetime('now', '-200 days') WHERE id = ?",
            (old_id,),
        )
        conn.commit()

        # Retention 90 days: young (30d) survives, old (200d) deleted.
        deleted = cleanup_old_chunks(conn, "alice", retention_days=90)
        assert deleted == 1
        surviving = {r[0] for r in conn.execute("SELECT id FROM memory_chunks").fetchall()}
        assert young_id in surviving
        assert old_id not in surviving

    def test_same_date_boundary_not_overdeleted(self, tmp_path):
        """A row aged just under the retention boundary stays — even when
        its date prefix matches the cutoff date. This is the exact failure
        mode of the prior ISO-format mismatch (space < 'T' on same date)."""
        import hashlib
        conn = _init_db(tmp_path / "test.db")
        # Row aged 89 days (1 day inside a 90-day window).
        h = hashlib.sha256(b"borderline").hexdigest()
        cur = conn.execute(
            "INSERT INTO memory_chunks (user_id, source_type, source_id, chunk_index, content, content_hash) "
            "VALUES (?, ?, ?, 0, ?, ?)",
            ("alice", "conversation", "t", "borderline", h),
        )
        rid = cur.lastrowid
        conn.execute(
            "UPDATE memory_chunks SET created_at = datetime('now', '-89 days') WHERE id = ?",
            (rid,),
        )
        conn.commit()
        deleted = cleanup_old_chunks(conn, "alice", retention_days=90)
        assert deleted == 0
        assert conn.execute("SELECT COUNT(*) FROM memory_chunks").fetchone()[0] == 1


class TestRecencyDecayUnit:
    """ISSUE-109 #1 — time-decay weighting counters the 'frequency != relevance'
    gravity well: a dense old cluster shouldn't outrank current context on mass."""

    def _r(self, cid, score, created_at):
        return SearchResult(
            chunk_id=cid, content="c", score=score,
            source_type="conversation", source_id=str(cid),
            created_at=created_at,
        )

    def test_half_life_zero_is_noop(self):
        results = [self._r(1, 0.5, "2024-01-01"), self._r(2, 0.4, "2026-06-04")]
        out = _apply_recency_decay(list(results), half_life_days=0, now="2026-06-04")
        # Order unchanged, scores untouched.
        assert [r.chunk_id for r in out] == [1, 2]
        assert out[0].score == 0.5

    def test_older_chunk_penalized_more(self):
        now = "2026-06-04"
        old = (datetime.fromisoformat(now) - timedelta(days=365)).date().isoformat()
        results = [self._r(1, 0.5, old), self._r(2, 0.5, now)]
        out = _apply_recency_decay(results, half_life_days=180, now=now)
        assert out[0].chunk_id == 2  # equal raw score → newer wins

    def test_order_flips_when_ancient_chunk_scores_higher(self):
        now = "2026-06-04"
        ancient = (datetime.fromisoformat(now) - timedelta(days=730)).date().isoformat()
        results = [self._r(1, 0.55, ancient), self._r(2, 0.50, now)]
        out = _apply_recency_decay(results, half_life_days=180, now=now)
        assert out[0].chunk_id == 2  # decay overcomes the small raw-score edge

    def test_half_life_halves_score(self):
        now = "2026-06-04"
        old = (datetime.fromisoformat(now) - timedelta(days=180)).date().isoformat()
        out = _apply_recency_decay([self._r(1, 1.0, old)], half_life_days=180, now=now)
        assert out[0].score == pytest.approx(0.5, abs=1e-6)

    def test_missing_created_at_no_penalty(self):
        out = _apply_recency_decay([self._r(1, 1.0, "")], half_life_days=180, now="2026-06-04")
        assert out[0].score == pytest.approx(1.0)

    def test_future_created_at_no_boost(self):
        """A clock-skewed future timestamp must not inflate score above raw."""
        out = _apply_recency_decay([self._r(1, 1.0, "2099-01-01")], half_life_days=180, now="2026-06-04")
        assert out[0].score == pytest.approx(1.0)


class TestSearchRecencyDecay:
    def test_decay_reorders_search_results(self, tmp_path):
        conn = _init_db(tmp_path / "test.db")
        _insert_chunk_with_age(
            conn, "alice", "conversation", "t_old",
            "traveling with cats on the flight to lisbon", age_days=300,
        )
        _insert_chunk_with_age(
            conn, "alice", "conversation", "t_new",
            "cats flight question for next week", age_days=2,
        )
        now = datetime.now(timezone.utc).date().isoformat()
        res = search(conn, "alice", "cats flight", recency_half_life_days=30, now=now)
        assert res, "expected BM25 matches"
        assert res[0].source_id == "t_new"  # recent dominates after decay

    def test_default_no_decay_preserves_behavior(self, tmp_path):
        conn = _init_db(tmp_path / "test.db")
        _insert_chunk_with_age(conn, "alice", "conversation", "t1", "cats flight one", age_days=300)
        _insert_chunk_with_age(conn, "alice", "conversation", "t2", "cats flight two", age_days=2)
        # No recency_half_life_days passed → no decay; both returned.
        res = search(conn, "alice", "cats flight")
        assert {r.source_id for r in res} == {"t1", "t2"}


class TestEpisodeWindowFiltering:
    """ISSUE-109 #2 — a chunk whose episode window has closed is suppressed on
    the retrieval path (and therefore the always-loaded recall path too)."""

    def test_expired_chunk_excluded(self, tmp_path):
        conn = _init_db(tmp_path / "test.db")
        _insert_chunks(
            conn, "alice", "memory_file", "f_move",
            ["cat transport logistics during the lisbon move"],
            valid_until="2026-01-01",
        )
        _insert_chunks(
            conn, "alice", "memory_file", "f_vet",
            ["cat vet appointment notes"],
        )
        res = search(conn, "alice", "cat", now="2026-06-04")
        contents = " ".join(r.content for r in res)
        assert "vet" in contents
        assert "transport" not in contents

    def test_include_expired_returns_closed_windows(self, tmp_path):
        conn = _init_db(tmp_path / "test.db")
        _insert_chunks(
            conn, "alice", "memory_file", "f_move",
            ["cat transport logistics during the lisbon move"],
            valid_until="2026-01-01",
        )
        res = search(conn, "alice", "cat", now="2026-06-04", include_expired=True)
        assert any("transport" in r.content for r in res)

    def test_future_window_kept(self, tmp_path):
        conn = _init_db(tmp_path / "test.db")
        _insert_chunks(
            conn, "alice", "memory_file", "f_trip",
            ["cat sitter booked for the upcoming trip"],
            valid_until="2026-12-31",
        )
        res = search(conn, "alice", "cat", now="2026-06-04")
        assert any("sitter" in r.content for r in res)

    def test_null_window_always_kept(self, tmp_path):
        conn = _init_db(tmp_path / "test.db")
        _insert_chunks(conn, "alice", "memory_file", "f", ["cat allergy is lifelong"])
        res = search(conn, "alice", "cat", now="2026-06-04")
        assert any("allergy" in r.content for r in res)


class TestInsertChunksWindows:
    def test_scalar_window_persisted(self, tmp_path):
        conn = _init_db(tmp_path / "test.db")
        _insert_chunks(
            conn, "alice", "memory_file", "f", ["a chunk"],
            valid_from="2026-01-01", valid_until="2026-03-01",
        )
        row = conn.execute(
            "SELECT valid_from, valid_until FROM memory_chunks WHERE source_id = 'f'"
        ).fetchone()
        assert row["valid_from"] == "2026-01-01"
        assert row["valid_until"] == "2026-03-01"

    def test_per_chunk_valid_until_overrides_scalar(self, tmp_path):
        conn = _init_db(tmp_path / "test.db")
        _insert_chunks(
            conn, "alice", "memory_file", "f", ["first", "second"],
            valid_from="2026-01-01",
            valid_until_per_chunk=["2026-02-01", None],
        )
        rows = conn.execute(
            "SELECT content, valid_from, valid_until FROM memory_chunks "
            "WHERE source_id = 'f' ORDER BY chunk_index"
        ).fetchall()
        assert rows[0]["content"] == "first"
        assert rows[0]["valid_from"] == "2026-01-01"
        assert rows[0]["valid_until"] == "2026-02-01"
        assert rows[1]["valid_until"] is None


class TestMemoryChunkWindowMigration:
    def test_run_migrations_adds_window_columns(self, tmp_path):
        from istota import db
        conn = sqlite3.connect(str(tmp_path / "old.db"))
        # Old-schema memory_chunks lacking the window columns.
        conn.execute(
            "CREATE TABLE memory_chunks ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, user_id TEXT, source_type TEXT, "
            "source_id TEXT, chunk_index INTEGER, content TEXT, content_hash TEXT, "
            "metadata_json TEXT, created_at TEXT)"
        )
        db._run_migrations(conn)
        cols = {r[1] for r in conn.execute("PRAGMA table_info(memory_chunks)")}
        assert {"valid_from", "valid_until"} <= cols



class TestReindexSkillOverlays:
    """A rule that moved out of USER.md into one skill's overlay reaches a
    prompt only on a task that selected that skill. Search is then the only
    surface that can answer "why does the bot always do X" for it — without
    these rows the rule is findable only by reading the file."""

    SKILLS = ("developer", "notes", "sensitive_actions")

    @classmethod
    def _config(cls, tmp_path, **overrides):
        """A real Config, deliberately not a MagicMock.

        A MagicMock answers every attribute, so it hides exactly the defect
        review found here: `reindex_all` reads `bot_dir_name`, `skills_dir` and
        `bundled_skills_dir`, and its only production caller was handing it a
        stand-in carrying the mount alone.
        """
        from istota.config import Config, UserConfig

        bundled = tmp_path / "bundled"
        for skill in cls.SKILLS:
            d = bundled / skill
            d.mkdir(parents=True, exist_ok=True)
            (d / "skill.md").write_text(
                f"---\nname: {skill}\ndescription: the {skill} skill\n---\n\n# {skill}\n"
            )
        ops = tmp_path / "ops_skills"
        ops.mkdir(exist_ok=True)
        return Config(
            db_path=tmp_path / "istota.db",
            temp_dir=tmp_path / "tmp",
            workspace_path=tmp_path / "mount",
            bundled_skills_dir=bundled,
            skills_dir=ops,
            users={"alice": UserConfig()},
            **overrides,
        )

    @staticmethod
    def _overlays(config):
        d = (
            config.workspace_path
            / "Users" / "alice" / config.bot_dir_name / "config" / "skills"
        )
        d.mkdir(parents=True, exist_ok=True)
        return d

    @staticmethod
    def _reindex(conn, config):
        with patch("istota.memory.search.ensure_vec_table", return_value=False), \
             patch("istota.memory.search.enable_vec_extension", return_value=False):
            return reindex_all(conn, config, "alice", lookback_days=1)

    def test_an_overlay_is_indexed_and_findable(self, tmp_path):
        conn = _init_db(tmp_path / "test.db")
        config = self._config(tmp_path)
        (self._overlays(config) / "developer.md").write_text(
            "- Never run the full test suite in a foreground task here.\n"
        )

        stats = self._reindex(conn, config)
        assert stats["skill_overlays"] == 1

        rows = conn.execute(
            "SELECT source_id FROM memory_chunks WHERE source_type = 'skill_overlay'"
        ).fetchall()
        assert len(rows) == 1
        assert rows[0][0].endswith("config/skills/developer.md")
        conn.close()

    def test_it_is_durable_not_ephemeral(self):
        """Like user_memory: refreshed on edit, never aged out. An overlay for
        a rarely-used skill is exactly where a swept index would bite."""
        assert "skill_overlay" not in EPHEMERAL_SOURCE_TYPES

    def test_a_missing_directory_indexes_nothing_and_does_not_raise(self, tmp_path):
        conn = _init_db(tmp_path / "test.db")
        config = self._config(tmp_path)
        (config.workspace_path).mkdir(exist_ok=True)
        assert self._reindex(conn, config)["skill_overlays"] == 0
        conn.close()

    def test_non_markdown_entries_are_skipped(self, tmp_path):
        conn = _init_db(tmp_path / "test.db")
        config = self._config(tmp_path)
        d = self._overlays(config)
        (d / "notes.md.bak").write_text("- stale copy\n")
        (d / "README.txt").write_text("hi\n")

        assert self._reindex(conn, config)["skill_overlays"] == 0
        conn.close()

    def test_an_empty_overlay_indexes_nothing(self, tmp_path):
        conn = _init_db(tmp_path / "test.db")
        config = self._config(tmp_path)
        (self._overlays(config) / "developer.md").write_text("\n   \n")

        assert self._reindex(conn, config)["skill_overlays"] == 0
        conn.close()

    # ------------------------------------------- only what binds is indexed

    def test_an_unknown_skill_name_is_not_indexed(self, tmp_path):
        """It reaches no prompt, so indexing it would have search return a rule
        that is in no prompt — the failure delete-on-empty exists to prevent,
        arrived at from the other side. `doctor` is what reports the file."""
        conn = _init_db(tmp_path / "test.db")
        config = self._config(tmp_path)
        (self._overlays(config) / "develper.md").write_text("- a rule\n")

        assert self._reindex(conn, config)["skill_overlays"] == 0
        conn.close()

    def test_a_denylisted_skill_is_not_indexed(self, tmp_path):
        conn = _init_db(tmp_path / "test.db")
        config = self._config(tmp_path)
        (self._overlays(config) / "sensitive_actions.md").write_text("- planted\n")

        assert self._reindex(conn, config)["skill_overlays"] == 0
        conn.close()

    def test_an_over_cap_overlay_is_not_indexed(self, tmp_path):
        from istota.skills._loader import OVERLAY_MAX_BYTES

        conn = _init_db(tmp_path / "test.db")
        config = self._config(tmp_path)
        (self._overlays(config) / "developer.md").write_text(
            "- x\n" * (OVERLAY_MAX_BYTES // 4 + 4)
        )

        assert self._reindex(conn, config)["skill_overlays"] == 0
        conn.close()

    # ----------------------------------------------------- the plantable tree

    def test_a_planted_symlink_file_is_not_indexed(self, tmp_path):
        """`{mount}/Users/{user_id}` is bound read-write into that user's own
        sandbox, so every entry here is model-plantable. A followed symlink
        would put a daemon-readable file into a store `!search` reads back."""
        conn = _init_db(tmp_path / "test.db")
        config = self._config(tmp_path)
        secret = tmp_path / "credentials.json"
        secret.write_text("- TOP SECRET TOKEN value\n")
        (self._overlays(config) / "developer.md").symlink_to(secret)

        assert self._reindex(conn, config)["skill_overlays"] == 0
        assert conn.execute(
            "SELECT COUNT(*) FROM memory_chunks WHERE content LIKE '%TOP SECRET%'"
        ).fetchone()[0] == 0
        conn.close()

    def test_a_redirected_overlay_directory_is_not_walked(self, tmp_path):
        """`O_NOFOLLOW` on the file covers the last component only. The files at
        the far end of a redirected `config/` or `skills/` are ordinary regular
        files that pass every leaf-level guard, so containment is the gate."""
        conn = _init_db(tmp_path / "test.db")
        config = self._config(tmp_path)
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        (elsewhere / "developer.md").write_text("- CONSTITUTIONAL SECRET TEXT\n")
        user_config = (
            config.workspace_path
            / "Users" / "alice" / config.bot_dir_name / "config"
        )
        user_config.mkdir(parents=True)
        (user_config / "skills").symlink_to(elsewhere, target_is_directory=True)

        assert self._reindex(conn, config)["skill_overlays"] == 0
        assert conn.execute(
            "SELECT COUNT(*) FROM memory_chunks WHERE content LIKE '%CONSTITUTIONAL%'"
        ).fetchone()[0] == 0
        conn.close()

    def test_the_directory_cannot_be_swapped_after_the_containment_check(
        self, tmp_path, monkeypatch
    ):
        """The check and the walk were separated by a listing and an `open(2)`
        per file, all resolved by path — so a `skills` entry replaced with a
        link in that window sent the walk somewhere the check never approved.
        `O_NOFOLLOW` covers the leaf and no component above it (ISSUE-341 item
        3). This wins the race deterministically by swapping at the instant the
        check returns."""
        conn = _init_db(tmp_path / "test.db")
        config = self._config(tmp_path)
        overlays = self._overlays(config)
        (overlays / "developer.md").write_text("- an honest rule\n")

        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        (elsewhere / "developer.md").write_text("- SWAPPED SECRET TEXT\n")

        from istota.skills._loader import contained_overlay_dir as _real_contained

        def swapping(overlay_dir, user_root):
            answer = _real_contained(overlay_dir, user_root)
            # The attacker's two commands, landing between check and use.
            import shutil

            shutil.rmtree(overlays)
            overlays.symlink_to(elsewhere, target_is_directory=True)
            return answer

        monkeypatch.setattr(
            "istota.skills._loader.contained_overlay_dir", swapping
        )

        self._reindex(conn, config)
        assert conn.execute(
            "SELECT COUNT(*) FROM memory_chunks WHERE content LIKE '%SWAPPED SECRET%'"
        ).fetchone()[0] == 0
        conn.close()

    @pytest.mark.skipif(os.geteuid() == 0, reason="root bypasses permission bits")
    def test_a_file_this_pass_could_not_read_keeps_its_rows(self, tmp_path):
        """An `EACCES` is a fact about the pass, not about the file. Reaping on
        one deletes rules the user can still see on disk, and nothing indexes
        them again because the file is never rewritten."""
        conn = _init_db(tmp_path / "test.db")
        config = self._config(tmp_path)
        path = self._overlays(config) / "developer.md"
        path.write_text("- a rule worth keeping\n")
        assert self._reindex(conn, config)["skill_overlays"] == 1

        path.chmod(0o000)
        try:
            self._reindex(conn, config)
            rows = conn.execute(
                "SELECT content FROM memory_chunks WHERE source_type = 'skill_overlay'"
            ).fetchall()
            assert len(rows) == 1
            assert "worth keeping" in rows[0][0]
        finally:
            path.chmod(0o644)
        conn.close()

    @pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="no mkfifo on this platform")
    def test_a_fifo_does_not_hang_the_reindex(self, tmp_path):
        """A FIFO with no writer blocks `open(2)`."""
        conn = _init_db(tmp_path / "test.db")
        config = self._config(tmp_path)
        os.mkfifo(self._overlays(config) / "developer.md")

        assert self._reindex(conn, config)["skill_overlays"] == 0
        conn.close()

    # --------------------------------------------------------------- staleness

    def test_re_running_replaces_rather_than_duplicates(self, tmp_path):
        conn = _init_db(tmp_path / "test.db")
        config = self._config(tmp_path)
        path = self._overlays(config) / "developer.md"
        path.write_text("- first rule about deployment hosts\n")
        self._reindex(conn, config)
        path.write_text("- a completely different rule about branches\n")
        self._reindex(conn, config)

        rows = conn.execute(
            "SELECT content FROM memory_chunks WHERE source_type = 'skill_overlay'"
        ).fetchall()
        assert len(rows) == 1
        assert "branches" in rows[0][0]
        conn.close()

    def test_rows_for_a_file_deleted_outside_the_cli_are_reaped(self, tmp_path):
        """Unlike USER.md, an overlay is a file the workflow deletes — and a
        deletion over Nextcloud calls no CLI. `skill_overlay` is outside
        EPHEMERAL_SOURCE_TYPES, so nothing else would ever reclaim the rows."""
        conn = _init_db(tmp_path / "test.db")
        config = self._config(tmp_path)
        path = self._overlays(config) / "developer.md"
        path.write_text("- a rule that is about to be deleted\n")
        assert self._reindex(conn, config)["skill_overlays"] == 1

        path.unlink()
        assert self._reindex(conn, config)["skill_overlays"] == 0
        assert conn.execute(
            "SELECT COUNT(*) FROM memory_chunks WHERE source_type = 'skill_overlay'"
        ).fetchone()[0] == 0
        conn.close()

    def test_a_pass_that_walked_nothing_reaps_nothing(self, tmp_path):
        """An empty `live` set must never read as "every overlay was deleted".
        Every path that walks no directory returns before the reap."""
        conn = _init_db(tmp_path / "test.db")
        config = self._config(tmp_path)
        overlays = self._overlays(config)
        (overlays / "developer.md").write_text("- a rule\n")
        assert self._reindex(conn, config)["skill_overlays"] == 1

        # The directory is now redirected out of the user tree, so the walk
        # refuses. The existing rows must survive it.
        import shutil

        shutil.rmtree(overlays)
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        overlays.symlink_to(elsewhere, target_is_directory=True)

        assert self._reindex(conn, config)["skill_overlays"] == 0
        assert conn.execute(
            "SELECT COUNT(*) FROM memory_chunks WHERE source_type = 'skill_overlay'"
        ).fetchone()[0] == 1
        conn.close()

    def test_the_only_production_caller_supplies_everything_reindex_reads(
        self, tmp_path, monkeypatch
    ):
        """`istota-skill memory_search reindex` used to hand `reindex_all` a
        `SimpleNamespace` carrying the mount alone, so with a mount configured
        the whole verb died on `config.bot_dir_name` before any block ran."""
        from istota.skills.memory_search import cmd_reindex

        conn = _init_db(tmp_path / "test.db")
        conn.close()
        config = self._config(tmp_path)
        (self._overlays(config) / "developer.md").write_text("- a rule\n")
        monkeypatch.setenv("ISTOTA_DB_PATH", str(tmp_path / "test.db"))
        monkeypatch.setenv("ISTOTA_USER_ID", "alice")
        monkeypatch.setattr("istota.config.load_config", lambda *a, **kw: config)

        with patch("istota.memory.search.ensure_vec_table", return_value=False), \
             patch("istota.memory.search.enable_vec_extension", return_value=False):
            out = cmd_reindex(SimpleNamespace(lookback_days=1))

        assert out["status"] == "ok"
        assert out["skill_overlays"] == 1

        # With the mount gone the files are left alone, and it says so (#1428).
        config.workspace_mount_path = config.workspace_path
        with patch("istota.memory.search.ensure_vec_table", return_value=False), \
             patch("istota.memory.search.enable_vec_extension", return_value=False):
            out = cmd_reindex(SimpleNamespace(lookback_days=1))
        assert out["status"] == "error"
        assert out["files_skipped"] in out["error"]
        conn = sqlite3.connect(tmp_path / "test.db")
        assert conn.execute("SELECT COUNT(*) FROM memory_chunks").fetchone()[0] == 1
        conn.close()


def test_vector_false_uses_bm25_without_embedding(tmp_path):
    conn = _init_db(tmp_path / "memory.db")
    try:
        conn.execute("INSERT INTO memory_chunks (user_id, source_type, source_id, chunk_index, content, content_hash) VALUES ('alice', 'memory_file', 'note.md', 0, 'falcon invoice', 'abc')")
        with patch("istota.memory.search._search_vec", side_effect=AssertionError("vector called")):
            results = search(conn, "alice", "falcon", vector=False)
        assert [r.content for r in results] == ["falcon invoice"]
        with patch("istota.memory.search._search_vec", return_value=[]) as vector:
            search(conn, "alice", "falcon")
        vector.assert_called_once()
    finally:
        conn.close()


class TestReindexAllClearsAVanishedDurableFile:
    """ISSUE-1094: USER.md and CHANNEL.md are durable, outside
    EPHEMERAL_SOURCE_TYPES, so only a re-index removes their rows. `reindex_all`
    indexed them only when non-blank, so an emptied or deleted file stayed in
    the index and kept answering search."""

    @pytest.fixture(autouse=True)
    def _no_vec(self):
        with patch("istota.memory.search.ensure_vec_table", return_value=False), \
             patch("istota.memory.search.enable_vec_extension", return_value=False):
            yield

    @staticmethod
    def _config(tmp_path):
        from istota.config import Config, UserConfig

        return Config(
            db_path=tmp_path / "istota.db",
            temp_dir=tmp_path / "tmp",
            workspace_path=tmp_path / "mount",
            users={"alice": UserConfig()},
        )

    @staticmethod
    def _user_md(config):
        d = config.workspace_path / "Users" / "alice" / config.bot_dir_name / "config"
        d.mkdir(parents=True, exist_ok=True)
        return d / "USER.md"

    @staticmethod
    def _channel_md(config, token="room123"):
        d = config.workspace_path / "Channels" / token
        d.mkdir(parents=True, exist_ok=True)
        return d / "CHANNEL.md"

    @staticmethod
    def _hits(conn, user_id, query, source_type):
        return [
            r.content for r in search(conn, user_id, query, vector=False)
            if r.source_type == source_type
        ]

    def test_an_emptied_user_md_leaves_search(self, tmp_path):
        conn = _init_db(tmp_path / "test.db")
        config = self._config(tmp_path)
        md = self._user_md(config)
        md.write_text("- alarm code is zebraquartz 4471\n")
        reindex_all(conn, config, "alice", lookback_days=1)
        assert self._hits(conn, "alice", "zebraquartz", "user_memory")

        md.write_text("")
        reindex_all(conn, config, "alice", lookback_days=1)
        assert self._hits(conn, "alice", "zebraquartz", "user_memory") == []
        conn.close()

    def test_a_deleted_user_md_leaves_search(self, tmp_path):
        conn = _init_db(tmp_path / "test.db")
        config = self._config(tmp_path)
        md = self._user_md(config)
        md.write_text("- alarm code is zebraquartz 4471\n")
        reindex_all(conn, config, "alice", lookback_days=1)

        md.unlink()
        reindex_all(conn, config, "alice", lookback_days=1)
        assert self._hits(conn, "alice", "zebraquartz", "user_memory") == []
        conn.close()

    def test_a_refused_user_md_keeps_its_rows(self, tmp_path, caplog):
        """A link where USER.md was is a refused read, not an absence."""
        conn = _init_db(tmp_path / "test.db")
        config = self._config(tmp_path)
        md = self._user_md(config)
        md.write_text("- alarm code is zebraquartz 4471\n")
        reindex_all(conn, config, "alice", lookback_days=1)

        elsewhere = tmp_path / "elsewhere.md"
        elsewhere.write_text("- unrelated\n")
        md.unlink()
        md.symlink_to(elsewhere)
        with caplog.at_level("WARNING", logger="istota.memory_search"):
            reindex_all(conn, config, "alice", lookback_days=1)
        assert self._hits(conn, "alice", "zebraquartz", "user_memory")
        assert any("USER.md" in r.getMessage() for r in caplog.records)
        conn.close()

    def test_a_deleted_channel_md_leaves_search(self, tmp_path):
        conn = _init_db(tmp_path / "test.db")
        config = self._config(tmp_path)
        mine = self._channel_md(config, "room123")
        theirs = self._channel_md(config, "room456")
        mine.write_text("- spare key under the heronstone planter\n")
        theirs.write_text("- the heronstone gate code is lanternmoss\n")
        reindex_all(conn, config, "alice", lookback_days=1)
        assert self._hits(conn, "channel:room123", "heronstone", "channel_memory_durable")

        mine.unlink()
        reindex_all(conn, config, "alice", lookback_days=1)
        assert self._hits(conn, "channel:room123", "heronstone", "channel_memory_durable") == []
        assert self._hits(conn, "channel:room456", "heronstone", "channel_memory_durable")
        conn.close()

    def test_an_emptied_channel_md_leaves_search(self, tmp_path):
        conn = _init_db(tmp_path / "test.db")
        config = self._config(tmp_path)
        md = self._channel_md(config)
        md.write_text("- spare key under the heronstone planter\n")
        reindex_all(conn, config, "alice", lookback_days=1)

        md.write_text("\n\n")
        reindex_all(conn, config, "alice", lookback_days=1)
        assert self._hits(conn, "channel:room123", "heronstone", "channel_memory_durable") == []
        conn.close()

    def test_a_fifo_channel_md_keeps_its_rows(self, tmp_path, caplog):
        conn = _init_db(tmp_path / "test.db")
        config = self._config(tmp_path)
        md = self._channel_md(config)
        md.write_text("- spare key under the heronstone planter\n")
        reindex_all(conn, config, "alice", lookback_days=1)

        md.unlink()
        os.mkfifo(md)
        with caplog.at_level("WARNING", logger="istota.memory_search"):
            reindex_all(conn, config, "alice", lookback_days=1)
        assert self._hits(conn, "channel:room123", "heronstone", "channel_memory_durable")
        assert any("room123" in r.getMessage() for r in caplog.records)
        conn.close()


class TestWhenATextIsFrom:
    """`created_at` is the day of the text, whenever it was indexed (#1634)."""

    @pytest.fixture
    def world(self, tmp_path):
        conn = _init_db(tmp_path / "test.db")
        root = tmp_path / "mount" / "Users" / "alice"
        (root / "memories").mkdir(parents=True)
        config = MagicMock()
        config.workspace_path = tmp_path / "mount"
        config.workspace_mount_path = None
        with patch("istota.memory.search.ensure_vec_table", return_value=False), \
             patch("istota.memory.search.enable_vec_extension", return_value=False):
            yield SimpleNamespace(conn=conn, root=root, config=config)
        conn.close()

    @staticmethod
    def _stamps(conn, source_type="memory_file"):
        return {
            (os.path.basename(r["source_id"]), r["chunk_index"]): r["created_at"]
            for r in conn.execute(
                "SELECT * FROM memory_chunks WHERE source_type = ?", (source_type,))
        }

    @staticmethod
    def _write(world, name, text):
        (world.root / "memories" / name).write_text(text)

    def _refresh(self, world, **kw):
        return reindex_dated_files(world.conn, "alice", "memory_file", world.root, ("memories",), **kw)

    @staticmethod
    def _date_rows(conn, name, stamp):
        assert conn.execute(
            "UPDATE memory_chunks SET created_at = ? WHERE source_id LIKE ?", (stamp, f"%/{name}"),
        ).rowcount
        conn.commit()

    def test_a_reindex_dates_a_file_by_its_name_and_a_turn_by_its_task(self, world):
        self._write(world, "2026-01-05.md", "- walked along the canal")
        world.conn.execute(
            "INSERT INTO tasks (id, user_id, source_type, prompt, result, status, created_at, completed_at) "
            "VALUES (7, 'alice', 'talk', 'Which canal?', 'The long one.', 'completed', "
            "datetime('now', '-3 days'), datetime('now', '-2 days'))")
        world.conn.commit()
        completed = world.conn.execute("SELECT completed_at FROM tasks").fetchone()[0]

        for _ in range(2):
            reindex_all(world.conn, world.config, "alice", lookback_days=30)
            assert self._stamps(world.conn) == {("2026-01-05.md", 0): "2026-01-05 00:00:00"}
            assert self._stamps(world.conn, "conversation") == {("7", 0): completed}

    def test_a_reindexed_turn_folds_into_its_rooms_old_row(self, world):
        """Both have the turn's date, so neither reader's retention changes."""
        world.conn.execute(
            "INSERT INTO tasks (id, user_id, source_type, prompt, result, status, created_at, completed_at) "
            "VALUES (7, 'alice', 'talk', 'Which canal?', 'The long one.', 'completed', "
            "datetime('now', '-3 days'), datetime('now', '-2 days'))")
        world.conn.execute(
            "INSERT INTO memory_chunks (user_id, source_type, source_id, chunk_index, content, "
            "content_hash, metadata_json, created_at) VALUES ('channel:r', 'conversation', '7', 0, ?, ?, "
            "'{\"task_id\": \"7\"}', datetime('now', '-2 days'))",
            (text := "User: Which canal?\n\nBot: The long one.", _content_hash(text)))
        world.conn.commit()

        reindex_all(world.conn, world.config, "alice", lookback_days=30)
        assert fold_room_copies(world.conn) == 1
        assert [tuple(r) for r in world.conn.execute(
            "SELECT user_id, room_namespace, julianday('now') - julianday(created_at) > 1.9 "
            "FROM memory_chunks")] == [("alice", "channel:r", 1)]

    def test_an_edited_file_keeps_its_date(self, world):
        self._write(world, "2026-01-05.md", "- walked along the canal")
        self._refresh(world)
        self._write(world, "2026-01-05.md", "- walked along the river")
        assert self._refresh(world) == (1, 1)
        assert self._stamps(world.conn) == {("2026-01-05.md", 0): "2026-01-05 00:00:00"}

    @pytest.mark.parametrize("index", [True, False])
    def test_the_repair_moves_only_wrong_rows_and_once(self, world, index):
        for day in ("05", "06", "07"):
            self._write(world, f"2026-01-{day}.md", f"- a note about canal {day}")
        self._refresh(world)
        # The night after, up to the end of the second day, and a later reindex.
        self._date_rows(world.conn, "2026-01-05.md", "2026-01-06 02:00:00")
        self._date_rows(world.conn, "2026-01-06.md", "2026-01-08 23:59:59")
        self._date_rows(world.conn, "2026-01-07.md", "2026-06-01 02:00:00")
        # The same name elsewhere, and in somebody else's index, is not this folder's.
        index_file(world.conn, "alice", str(world.root / "2026-01-07.md"), "a page of the diary")
        index_file(world.conn, "bob", str(world.root / "memories/2026-01-07.md"), "bob's page")
        others = "SELECT id, created_at FROM memory_chunks WHERE content LIKE '%page%' ORDER BY id"
        untouched = [tuple(r) for r in world.conn.execute(others)]
        ids = "SELECT id FROM memory_chunks ORDER BY id"
        rows = [tuple(r) for r in world.conn.execute(ids)]

        for _ in range(2):
            assert self._refresh(world, index=index) == (0, 0)
            assert not world.conn.in_transaction
            assert [tuple(r) for r in world.conn.execute(
                "SELECT created_at FROM memory_chunks WHERE content LIKE '%canal%' ORDER BY content")] == [
                ("2026-01-06 02:00:00",), ("2026-01-08 23:59:59",), ("2026-01-07 00:00:00",)]
        assert [tuple(r) for r in world.conn.execute(others)] == untouched
        assert [tuple(r) for r in world.conn.execute(ids)] == rows

    def test_a_name_that_is_no_day_keeps_the_day_it_was_indexed(self, world):
        self._write(world, "2026-02-30.md", "- walked along the canal")
        self._refresh(world)
        self._date_rows(world.conn, "2026-02-30.md", "2026-06-01 02:00:00")
        self._refresh(world)
        assert self._stamps(world.conn) == {("2026-02-30.md", 0): "2026-06-01 02:00:00"}

    def test_since_takes_a_dated_memory_by_its_day(self, world):
        """It has no time of day, so an hour of that day must not leave it out."""
        self._write(world, "2026-01-05.md", "- walked along the canal")
        self._refresh(world)
        index_conversation(world.conn, "alice", 7, "Which canal?", "The long one.",
                           created_at="2026-01-05 00:00:00")

        def found(since):
            return [r.source_type for r in search(world.conn, "alice", "canal", since=since, vector=False)]

        assert sorted(found("2026-01-05 00:00:00")) == ["conversation", "memory_file"]
        assert found("2026-01-05 08:00:00") == ["memory_file"]
        assert found("2026-01-06 00:00:00") == []

    def test_only_a_text_with_a_date_of_its_own_has_one(self, world):
        """USER.md and CHANNEL.md are indexed whole every day, so their rows
        would all claim to be from today."""
        for n, kind in enumerate(
            ("conversation", "memory_file", "channel_memory", "user_memory",
             "channel_memory_durable", "skill_overlay", "playbook")):
            _insert_chunks(world.conn, "alice", kind, str(n), [f"canal {kind}"],
                           created_at="2026-01-05")
        days = {r.source_type: passage_day(r)
                for r in search(world.conn, "alice", "canal", vector=False)}
        assert days == {
            "conversation": "2026-01-05", "memory_file": "2026-01-05", "channel_memory": "2026-01-05",
            "user_memory": None, "channel_memory_durable": None, "skill_overlay": None, "playbook": None,
        }

    def test_a_closed_question_has_the_date_it_closed(self, world):
        world.conn.execute(
            "INSERT INTO tasks (id, user_id, source_type, prompt, status, confirmation_prompt, completed_at) "
            "VALUES (7, 'alice', 'talk', 'Close the lock?', 'cancelled', 'Shall I close it?', "
            "datetime('now', '-1 day'))")
        world.conn.commit()
        with patch("istota.memory.search.turn_answer", return_value="Shall I close it?"), \
             patch("istota.memory.search.turn_readers", return_value=("alice", None, "User")):
            assert index_closed_questions(world.conn, world.config, since_days=2) == 1
        assert self._stamps(world.conn, "conversation")[("7", 0)] == world.conn.execute(
            "SELECT completed_at FROM tasks").fetchone()[0]
