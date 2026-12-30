"""Read the group rooms' upgrade witness with the image's SQLite.

`schema` is what every database must share with `schema.sql` applied alone.
The columns are compared without their position, which differs by construction:
`schema.sql` alone has them where they are declared, while fresh and upgraded
databases both get them by `ALTER TABLE`, appended.
"""
import json
import sqlite3

COLUMNS = {
    'rooms': ('membership_source', 'run_by_group', 'run_offered_by'),
    'room_policy': ('audience_told',),
}
MARKERS = ('group_owned_rooms_v1', 'group_run_rooms_v1')

conn = sqlite3.connect('/data/db/istota.db')
columns = {
    f'{table}.{row[1]}': list(row[2:])
    for table, names in COLUMNS.items()
    for row in conn.execute(f'PRAGMA table_info({table})') if row[1] in names
}
requests = [list(row) for row in conn.execute('PRAGMA table_info(group_room_requests)')]
request_keys = [list(row[2:]) for row in conn.execute('PRAGMA foreign_key_list(group_room_requests)')]
request_unique = [
    [row[2], [info[2] for info in conn.execute(f"PRAGMA index_info('{row[1]}')")]]
    for row in conn.execute('PRAGMA index_list(group_room_requests)')
]
index = conn.execute(
    "SELECT tbl_name FROM sqlite_master WHERE type='index' AND name='idx_rooms_group_source'"
).fetchone()
index_columns = [row[2] for row in conn.execute('PRAGMA index_info(idx_rooms_group_source)')]
rooms = {
    row[0]: list(row[1:])
    for row in conn.execute(
        "SELECT name, group_id, membership_source, run_by_group, run_offered_by "
        "FROM rooms WHERE name LIKE 'Group upgrade %'"
    )
}
# Only the migrations write the rows, so `schema.sql` applied alone has none.
has_state = conn.execute(
    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='_migration_state'"
).fetchone()
markers = [name for name in MARKERS if has_state and conn.execute(
    "SELECT 1 FROM _migration_state WHERE name = ?", (name,)
).fetchone()]
conn.close()
print(json.dumps({
    'markers': markers,
    'schema': {
        'columns': columns,
        'requests': requests,
        'request_keys': request_keys,
        'request_unique': request_unique,
        'index': [index[0] if index else None, index_columns],
    },
    'rooms': rooms,
}))
