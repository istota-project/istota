"""The memory index of an old release: its vectors, its daily pass, what it holds.

    vectors DB [ROW...]   the vector table and a vector for each named row
    maintain              one pass of the scheduler's daily memory maintenance
    state DB              what each namespace reads, as JSON
    search DB WORD NS...  the turns istota's own search finds for each namespace

The old release's image is not built, so its vectors are written here, by this
image's sqlite-vec, in the table the old release made. `state` asks SQLite and
none of istota's own readers, so a wrong reader cannot vouch for itself.
"""

import hashlib
import json
import sqlite3
import struct
import sys

DIMENSIONS = 384
VEC_TABLE = (
    "CREATE VIRTUAL TABLE memory_chunks_vec "
    "USING vec0(chunk_id INTEGER PRIMARY KEY, embedding FLOAT[384])"
)


def connect(path):
    import sqlite_vec

    conn = sqlite3.connect(path)
    conn.enable_load_extension(True)
    sqlite_vec.load(conn)
    conn.enable_load_extension(False)
    return conn


def vector(text):
    """Made up, and the same for two rows of one text, as a model's would be."""
    digest = hashlib.sha256(text.encode()).digest()
    return struct.pack(
        f"{DIMENSIONS}f", *(digest[i % len(digest)] / 255 for i in range(DIMENSIONS)))


def add_vectors(path, row_ids):
    conn = connect(path)
    conn.execute(VEC_TABLE)
    for row_id in row_ids:
        (text,) = conn.execute(
            "SELECT content FROM memory_chunks WHERE id = ?", (row_id,)).fetchone()
        conn.execute("INSERT INTO memory_chunks_vec (chunk_id, embedding) VALUES (?, ?)",
                     (row_id, vector(text)))
    conn.commit()
    conn.close()


def maintain():
    from istota.config import load_config
    from istota.scheduler import check_memory_maintenance

    check_memory_maintenance(load_config())


def state(path):
    conn = connect(path)
    conn.row_factory = sqlite3.Row
    joinable = "room_namespace" in {r[1] for r in conn.execute("PRAGMA table_info(memory_chunks)")}
    reads: dict[str, dict] = {}
    rows = conn.execute("SELECT * FROM memory_chunks ORDER BY id").fetchall()
    for row in rows:
        embedding = conn.execute(
            "SELECT embedding FROM memory_chunks_vec WHERE chunk_id = ?", (row["id"],)).fetchone()
        found = conn.execute(
            "SELECT 1 FROM memory_chunks_fts WHERE rowid = ? AND memory_chunks_fts MATCH ?",
            (row["id"], f'"{row["content"]}"')).fetchone()
        seen = {
            "text": row["content"], "written": row["created_at"], "searchable": bool(found),
            "vector": embedding and (
                "right" if embedding[0] == vector(row["content"]) else "wrong"),
        }
        for namespace in (row["user_id"], row["room_namespace"] if joinable else None):
            if namespace:
                key = f"{row['source_id']}#{row['chunk_index']}"
                turns = reads.setdefault(namespace, {})
                assert key not in turns, f"{namespace} reads {key} twice"
                turns[key] = seen
    conn.execute("INSERT INTO memory_chunks_fts(memory_chunks_fts, rank) VALUES ('integrity-check', 1)")
    conn.rollback()
    print(json.dumps({
        "reads": reads,
        "rows": sorted(([r["user_id"], r["room_namespace"] if joinable else None, r["source_id"]]
                       for r in rows), key=str),
        "vectors": sorted(r[0] for r in conn.execute("SELECT chunk_id FROM memory_chunks_vec")),
        "ids": [r["id"] for r in rows],
    }))
    conn.close()


def found(path, word, namespaces):
    from istota import db
    from istota.memory.search import search

    with db.get_db(path) as conn:
        print(json.dumps({
            n: sorted(hit.source_id for hit in search(conn, n, word, vector=False))
            for n in namespaces}))


if __name__ == "__main__":
    command, *arguments = sys.argv[1:]
    if command == "vectors":
        add_vectors(arguments[0], [int(row_id) for row_id in arguments[1:]])
    elif command == "maintain":
        maintain()
    elif command == "search":
        found(arguments[0], arguments[1], arguments[2:])
    else:
        state(arguments[0])
