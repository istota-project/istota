"""Who reads what in `memory_chunks`, stated apart from the code under test.

A row is read by its `user_id` and by its `room_namespace`, so a test that asks
`user_id` alone misses a room that reads a turn through its author's row, and an
assertion that a room does not have a turn passes without looking.
"""


def readers(conn, source_id=None):
    """Every namespace that reads a conversation row, of one task or of any."""
    return {
        namespace for row in conn.execute(
            "SELECT user_id, room_namespace, source_id FROM memory_chunks "
            "WHERE source_type = 'conversation'")
        if source_id is None or row[2] == str(source_id)
        for namespace in (row[0], row[1]) if namespace is not None
    }
