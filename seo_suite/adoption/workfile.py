"""The work file of a snapshot run: a stdlib ``sqlite3`` file next to the output.

It holds the URL list (one row per URL to ask for, with its sitemap section, pattern
and sample key), which URLs are done, where each source stopped while collecting,
how many bytes of the output are committed, and a lease. It never touches the
project's database: no migration and no table in the site.

- **Resumable.** Every batch of records is appended to the output, flushed and synced,
  and then marked done together with the new committed length in one transaction. A
  run killed between the two leaves extra bytes, which the next run cuts off.
- **Two copies.** A copy that cannot take the lease (another run holds it and it has
  not expired) changes nothing and stops with exit code 0. The lease lasts twice
  ``--max-seconds`` (at least 10 minutes) and is renewed before every batch; a batch is
  committed only by the lease holder, and the output is locked (``flock``) while written.
- **Same options.** The options that decide the URL list are stored; a later run with
  other options is refused until ``--restart``.
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
import uuid
from collections.abc import Iterable
from pathlib import Path

__all__ = ["LeaseHeld", "OptionsChanged", "OutputExists", "WorkFile", "lock_output", "prepare_output"]

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS lease (id INTEGER PRIMARY KEY CHECK (id = 1), holder TEXT NOT NULL, expires REAL NOT NULL);
CREATE TABLE IF NOT EXISTS urls (
    seq INTEGER PRIMARY KEY,
    target TEXT NOT NULL UNIQUE,
    in_sitemap INTEGER,
    section TEXT,
    pattern TEXT NOT NULL DEFAULT '',
    object TEXT,
    sample INTEGER NOT NULL DEFAULT 0,
    selected INTEGER NOT NULL DEFAULT 1,
    done INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS urls_todo ON urls (selected, done, seq);
CREATE INDEX IF NOT EXISTS urls_pattern ON urls (pattern, sample);
"""


class LeaseHeld(Exception):
    """Another run holds the lease."""


class OutputExists(Exception):
    """The output file exists and belongs to no unfinished run: it is not overwritten without --restart."""


class OptionsChanged(Exception):
    """The work file was made with other options."""


class WorkFile:
    #: Tables created when the file is opened (a subclass may add its own).
    schema = _SCHEMA

    def __init__(self, path: Path):
        self.path = Path(path)
        self.holder = uuid.uuid4().hex
        self.db = sqlite3.connect(str(self.path), timeout=10, isolation_level=None)
        try:
            self.db.execute("PRAGMA journal_mode=WAL")
            # A commit lost in a crash only leaves the committed length behind the output, which the
            # next run cuts back and fetches again: no fsync per commit needed.
            self.db.execute("PRAGMA synchronous=NORMAL")
            self.db.executescript(self.schema)
        except BaseException:
            # Not a database (or locked, or read-only): the caller never gets an object to close.
            self.db.close()
            raise

    def close(self) -> None:
        self.db.close()

    def reset(self) -> None:
        """Forget the run (``--restart``); the caller holds the lease."""
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            self.db.execute("DELETE FROM meta")
            self.db.execute("DELETE FROM urls")

    # -- meta ------------------------------------------------------------------------
    def get(self, key: str, default=None):
        row = self.db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def set(self, key: str, value) -> None:
        self.db.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (key, json.dumps(value)))

    def check_options(self, options: dict) -> None:
        stored = self.get("options")
        if stored is None:
            self.set("options", options)
        elif stored != options:
            changed = sorted(k for k in set(stored) | set(options) if stored.get(k) != options.get(k))
            raise OptionsChanged(", ".join(changed))

    # -- lease -----------------------------------------------------------------------
    def acquire(self, seconds: float) -> None:
        now = time.time()
        self.db.execute("INSERT OR IGNORE INTO lease (id, holder, expires) VALUES (1, '', 0)")
        taken = self.db.execute(
            "UPDATE lease SET holder = ?, expires = ? WHERE id = 1 AND (expires < ? OR holder = ?)",
            (self.holder, now + seconds, now, self.holder),
        ).rowcount
        if not taken:
            raise LeaseHeld
        self._lease_seconds = seconds

    def renew(self) -> None:
        taken = self.db.execute(
            "UPDATE lease SET expires = ? WHERE id = 1 AND holder = ?", (time.time() + self._lease_seconds, self.holder)
        ).rowcount
        if not taken:
            raise LeaseHeld

    def release(self) -> None:
        self.db.execute("UPDATE lease SET expires = 0 WHERE id = 1 AND holder = ?", (self.holder,))

    # -- collecting ------------------------------------------------------------------
    def add_urls(self, rows: Iterable[tuple], checkpoint_key: str, checkpoint: str) -> None:
        """Insert ``(target, in_sitemap, section, pattern, object, sample)`` rows and the source's checkpoint.

        A URL already listed keeps its row; one listed by a sitemap gets the sitemap's
        section and object.
        """
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            self.db.executemany(
                "INSERT INTO urls (target, in_sitemap, section, pattern, object, sample) VALUES (?, ?, ?, ?, ?, ?)"
                " ON CONFLICT (target) DO UPDATE SET"
                " in_sitemap = MAX(COALESCE(urls.in_sitemap, 0), COALESCE(excluded.in_sitemap, 0)),"
                " section = COALESCE(urls.section, excluded.section),"
                " object = COALESCE(urls.object, excluded.object)",
                rows,
            )
            self.set(checkpoint_key, checkpoint)

    def mark_sitemaps_known(self) -> None:
        """Sitemaps were read: a URL no sitemap listed is ``in_sitemap = 0``, not unknown."""
        self.db.execute("UPDATE urls SET in_sitemap = 0 WHERE in_sitemap IS NULL")

    def select_sample(self, total: int | None, per_pattern: int | None) -> int:
        """Choose the sample (stable: by the URL's sample key); returns the number selected."""
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if per_pattern:  # one statement: no list of every chosen URL in memory
                self.db.execute(
                    "UPDATE urls SET selected = (seq IN (SELECT seq FROM (SELECT seq, ROW_NUMBER() OVER"
                    " (PARTITION BY pattern ORDER BY sample, seq) AS rank FROM urls) WHERE rank <= ?))",
                    (per_pattern,),
                )
            if total:
                self.db.execute(
                    "UPDATE urls SET selected = 0 WHERE seq NOT IN"
                    " (SELECT seq FROM urls WHERE selected = 1 ORDER BY sample, seq LIMIT ?)",
                    (total,),
                )
        return self.db.execute("SELECT COUNT(*) FROM urls WHERE selected = 1").fetchone()[0]

    # -- fetching --------------------------------------------------------------------
    def counts(self) -> tuple[int, int]:
        """``(done, selected)``."""
        return self.db.execute("SELECT COALESCE(SUM(done), 0), COUNT(*) FROM urls WHERE selected = 1").fetchone()

    def next_batch(self, size: int) -> list[tuple]:
        return self.db.execute(
            "SELECT seq, target, in_sitemap, section, pattern, object FROM urls"
            " WHERE selected = 1 AND done = 0 ORDER BY seq LIMIT ?",
            (size,),
        ).fetchall()

    def commit_batch(self, seqs: list[int], offset: int) -> None:
        """Mark ``seqs`` done with the new committed length, and renew the lease, if this run holds it."""
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            renewed = self.db.execute(
                "UPDATE lease SET expires = ? WHERE id = 1 AND holder = ?",
                (time.time() + self._lease_seconds, self.holder),
            ).rowcount
            if not renewed:
                raise LeaseHeld
            self.db.executemany("UPDATE urls SET done = 1 WHERE seq = ?", [(seq,) for seq in seqs])
            self.set("committed_offset", offset)


def lock_output(handle) -> None:
    """Hold an exclusive lock on the open output, or raise :class:`LeaseHeld` (POSIX only)."""
    try:
        import fcntl
    except ImportError:  # Windows: the lease alone
        return
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        raise LeaseHeld from None


def prepare_output(handle, path: Path, committed: int) -> None:
    """Cut the open, locked output back to its committed length (the end of the last finished batch)."""
    size = os.fstat(handle.fileno()).st_size
    if size < committed:
        raise OSError(f"{path} is shorter than the work file says ({size} < {committed} bytes); start with --restart")
    if size > committed:
        handle.truncate(committed)
        handle.flush()
        os.fsync(handle.fileno())
