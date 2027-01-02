"""Taking a current database back to what it was before a column existed."""

import sqlite3


def drop_columns_from(conn: sqlite3.Connection, table: str, first: str) -> None:
    """Drop ``first`` and every column declared after it, and their indexes.

    Read from the table rather than listed by the caller: a later column left
    in place puts the restored ones behind it, and the upgraded schema then
    differs from a fresh one in order alone (#1652).
    """
    columns = [row[1] for row in conn.execute(f"PRAGMA table_info({table})")]
    dropped = columns[columns.index(first):]
    for index in [row[1] for row in conn.execute(f"PRAGMA index_list({table})")]:
        indexed = {row[2] for row in conn.execute(f"PRAGMA index_info({index})")}
        if indexed & set(dropped):
            conn.execute(f"DROP INDEX {index}")
    for column in reversed(dropped):
        conn.execute(f"ALTER TABLE {table} DROP COLUMN {column}")
