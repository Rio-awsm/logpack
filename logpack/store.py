"""SQLite pattern store.

patterns  - one row per Drain3 cluster (live counts). Wiped together with Drain3 state on reset,
            because cluster ids restart from 1.
analyses  - LLM verdicts keyed by template_hash. Never wiped: a template seen before is never
            sent to the LLM again, and a changed template gets a new hash so it is re-analysed.
"""
import hashlib
import re
import sqlite3
from datetime import datetime, timezone

from logpack import config

LEVEL_SERVICE = re.compile(r"^(DEBUG|INFO|WARN|WARNING|ERROR|FATAL|CRITICAL)\s+\[([^\]]+)\]")

SCHEMA = """
CREATE TABLE IF NOT EXISTS patterns (
    cluster_id    INTEGER PRIMARY KEY,
    template      TEXT NOT NULL,
    template_hash TEXT NOT NULL,
    level         TEXT,
    service       TEXT,
    count         INTEGER NOT NULL,
    first_seen    TEXT NOT NULL,
    last_seen     TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS analyses (
    template_hash TEXT PRIMARY KEY,
    template      TEXT NOT NULL,
    name          TEXT NOT NULL,
    severity      TEXT NOT NULL,
    action        TEXT NOT NULL,
    reason        TEXT,
    model         TEXT,
    analyzed_at   TEXT NOT NULL
);
"""

UPSERT = """
INSERT INTO patterns (cluster_id, template, template_hash, level, service, count, first_seen, last_seen)
VALUES (?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(cluster_id) DO UPDATE SET
    template      = excluded.template,
    template_hash = excluded.template_hash,
    level         = excluded.level,
    service       = excluded.service,
    count         = excluded.count,
    last_seen     = excluded.last_seen
"""


def template_hash(template: str) -> str:
    return hashlib.sha256(template.encode()).hexdigest()[:16]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class Store:
    def __init__(self, path=None, reset: bool = False, forget: bool = False, flush_every: int = 1000):
        """reset: wipe pattern counts. forget: also wipe LLM analyses (a truly fresh start)."""
        self.db = sqlite3.connect(path or config.DB_PATH)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)
        with self.db:
            if reset or forget:
                self.db.execute("DELETE FROM patterns")
            if forget:
                self.db.execute("DELETE FROM analyses")
        self.flush_every = flush_every
        self._dirty: dict[int, tuple] = {}
        self._pending = 0

    def observe(self, r: dict) -> None:
        """Record one Drain3 result; writes are batched and flushed every `flush_every` lines."""
        cid, tpl, ts = r["cluster_id"], r["template_mined"], r["ts"] or _now()
        prev = self._dirty.get(cid)
        m = LEVEL_SERVICE.match(tpl)
        first = prev[6] if prev else ts
        self._dirty[cid] = (cid, tpl, template_hash(tpl), m and m.group(1), m and m.group(2),
                            r["cluster_size"], first, ts)
        self._pending += 1
        if self._pending >= self.flush_every:
            self.flush()

    def flush(self) -> None:
        if not self._dirty:
            return
        with self.db:  # one transaction per batch
            self.db.executemany(UPSERT, self._dirty.values())
        self._dirty.clear()
        self._pending = 0

    def patterns(self) -> list[sqlite3.Row]:
        """All patterns in first-seen order, joined with their analysis if one exists."""
        return self.db.execute("""
            SELECT p.*, a.name, a.severity, a.action, a.reason
            FROM patterns p LEFT JOIN analyses a USING (template_hash)
            ORDER BY p.cluster_id""").fetchall()

    def unanalyzed(self) -> list[sqlite3.Row]:
        """Patterns whose current template has never been classified."""
        return self.db.execute("""
            SELECT p.* FROM patterns p
            WHERE NOT EXISTS (SELECT 1 FROM analyses a WHERE a.template_hash = p.template_hash)
            ORDER BY p.cluster_id""").fetchall()

    def save_analysis(self, template: str, name: str, severity: str, action: str,
                      reason: str = "", model: str = config.MODEL) -> None:
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO analyses VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (template_hash(template), template, name, severity, action, reason, model, _now()))

    def close(self) -> None:
        self.flush()
        self.db.close()
