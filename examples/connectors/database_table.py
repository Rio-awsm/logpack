"""Read log messages an application writes to a database table. SQLite here; any other database works the same way.

    logpack connector test examples/connectors/database_table.py --option file=app.db
    logpack connector add audit --python examples/connectors/database_table.py --option file=/srv/app/app.db --option table=audit_log

The table needs a number that only grows (id). For PostgreSQL or MySQL replace sqlite3 by your driver.
"""
import sqlite3

import logpack


def read(ctx):
    table = ctx.options.get("table", "logs")
    if not table.isidentifier():
        raise ValueError(f"{table!r} is not a table name")
    db = sqlite3.connect(f"file:{ctx.options['file']}?mode=ro", uri=True)  # read only: never lock out the application
    try:
        for id, time, level, message in db.execute(
                f"SELECT id, time, level, message FROM {table} WHERE id > ? ORDER BY id", (ctx.position or 0,)):
            yield logpack.Record(f"{level} {message}", source=table, time=time, position=id)
    finally:
        db.close()
