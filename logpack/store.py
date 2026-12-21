"""SQLite pattern store. One process owns a data directory at a time (exclusive lock).

patterns  - one row per Drain3 cluster (live counts). Written together with the Drain3 state, because
            the two share cluster ids.
analyses  - LLM verdicts keyed by template_hash. A template seen before is never sent to the LLM
            again, and a changed template gets a new hash so it is analysed again.
meta      - lifetime totals and how far each source has been read, as JSON.
"""
import hashlib
import json
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from logpack.config import ConfigError

SCHEMA = """
CREATE TABLE IF NOT EXISTS patterns (
    cluster_id INTEGER PRIMARY KEY,
    template   TEXT NOT NULL,
    count      INTEGER NOT NULL,
    first_ts   TEXT NOT NULL,   -- log time of the first and latest line
    last_ts    TEXT NOT NULL,
    last_wall  REAL NOT NULL,   -- when logpack received the latest line (epoch seconds)
    sources    TEXT NOT NULL    -- {"source": lines}
);
CREATE TABLE IF NOT EXISTS analyses (
    template_hash TEXT PRIMARY KEY,
    template      TEXT NOT NULL,
    name          TEXT NOT NULL,
    severity      TEXT NOT NULL,
    action        TEXT NOT NULL,
    reason        TEXT NOT NULL,
    model         TEXT NOT NULL,
    analyzed_at   TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


@dataclass
class Pattern:
    count: int
    first_ts: str
    last_ts: str
    last_wall: float
    sources: dict[str, int] = field(default_factory=dict)


def template_hash(template: str) -> str:
    return hashlib.sha256(template.encode()).hexdigest()[:16]


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class Store:
    def __init__(self, path: Path | str = ":memory:", reset: bool = False, forget: bool = False):
        """reset: wipe pattern counts and totals. forget: also wipe the LLM verdicts."""
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        # Opened on the main thread so errors surface at startup, then used only by the engine thread
        self.db = sqlite3.connect(path, timeout=1, check_same_thread=False)
        try:
            self.db.execute("PRAGMA locking_mode=EXCLUSIVE")
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.executescript(SCHEMA)
            with self.db:
                self.db.execute("INSERT OR REPLACE INTO meta VALUES ('opened_at', ?)", (json.dumps(now_iso()),))
                if reset or forget:
                    self.db.execute("DELETE FROM patterns")
                    self.db.execute("DELETE FROM meta")
                if forget:
                    self.db.execute("DELETE FROM analyses")
        except sqlite3.OperationalError as e:
            self.db.close()
            if "locked" in str(e):
                raise ConfigError(f"another logpack process is already using {Path(path).parent}") from None
            raise

    def patterns(self) -> dict[int, tuple[str, Pattern]]:
        return {r[0]: (r[1], Pattern(r[2], r[3], r[4], r[5], json.loads(r[6])))
                for r in self.db.execute("SELECT * FROM patterns ORDER BY cluster_id")}

    def verdicts(self) -> dict[str, tuple[str, str, str, str]]:
        """template_hash -> (name, severity, action, reason)"""
        return {r[0]: tuple(r[1:]) for r in self.db.execute(
            "SELECT template_hash, name, severity, action, reason FROM analyses")}

    def meta(self, key: str) -> dict:
        row = self.db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return json.loads(row[0]) if row else {}

    def write(self, patterns: list[tuple[int, str, Pattern]], gone: list[int], meta: dict[str, dict]) -> None:
        """Save changed patterns, drop evicted ones and replace the meta values, in one transaction."""
        with self.db:
            self.db.executemany("INSERT OR REPLACE INTO patterns VALUES (?, ?, ?, ?, ?, ?, ?)",
                                [(cid, tpl, p.count, p.first_ts, p.last_ts, p.last_wall, json.dumps(p.sources))
                                 for cid, tpl, p in patterns])
            self.db.executemany("DELETE FROM patterns WHERE cluster_id = ?", [(cid,) for cid in gone])
            self.db.executemany("INSERT OR REPLACE INTO meta VALUES (?, ?)",
                                [(k, json.dumps(v)) for k, v in meta.items()])

    def save_analysis(self, template: str, name: str, severity: str, action: str, reason: str, model: str) -> None:
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO analyses VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                            (template_hash(template), template, name, severity, action, reason, model, now_iso()))

    def close(self) -> None:
        self.db.close()
