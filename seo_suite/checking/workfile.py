"""The work file of a ``seo_check`` run: a stdlib ``sqlite3`` file, never the project's database.

It extends the snapshot's work file (lease, options, URL list, committed output
length) with what site-wide rules need, so Python memory stays flat however many
URLs a site has:

- ``facts``: ``(kind, digest, url)`` rows; equal digests are duplicates (titles,
  descriptions). A digest is 8 bytes of BLAKE2b, so a row is about 60 bytes plus the URL.
- ``edges``: ``(kind, source, target)`` links between pages (hreflang alternates), to
  find links that are not returned.
- ``targets``: status, redirect and noindex of every URL evaluated or looked up
  (canonical targets), so each is asked for once per cycle.
- ``findings``: every finding of the cycle, for the grouped report and the exit code.
- ``store``: a small key-value store per rule (``run.remember``/``run.recall``).

Without ``--state`` the file is a temporary file deleted when the run ends.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
import unicodedata
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field

from ..adoption.workfile import _SCHEMA as _SNAPSHOT_SCHEMA
from ..adoption.workfile import LeaseHeld, WorkFile
from ..htmlpage import collapse

__all__ = ["CheckWorkFile", "Pending", "digest", "fold"]

_SCHEMA = (
    _SNAPSHOT_SCHEMA.replace(
        "    done INTEGER NOT NULL DEFAULT 0\n",
        "    done INTEGER NOT NULL DEFAULT 0,\n    origins INTEGER NOT NULL DEFAULT 0,\n    listed_host TEXT\n",
    )
    + """
CREATE TABLE IF NOT EXISTS facts (kind TEXT NOT NULL, digest BLOB NOT NULL, url TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS facts_kind ON facts (kind, digest);
CREATE TABLE IF NOT EXISTS edges (
    kind TEXT NOT NULL, source TEXT NOT NULL, target TEXT NOT NULL,
    source_url TEXT NOT NULL, target_url TEXT NOT NULL, label TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS edges_pair ON edges (kind, source, target);
CREATE TABLE IF NOT EXISTS targets (
    key TEXT PRIMARY KEY, url TEXT NOT NULL, status INTEGER, location TEXT,
    noindex INTEGER NOT NULL DEFAULT 0, walked INTEGER NOT NULL DEFAULT 0, error TEXT,
    parsed INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS findings (
    id INTEGER PRIMARY KEY, rule TEXT NOT NULL, severity TEXT NOT NULL, url TEXT,
    pattern TEXT NOT NULL DEFAULT '', message TEXT NOT NULL, detail TEXT, phase TEXT NOT NULL DEFAULT 'page', path TEXT
);
CREATE INDEX IF NOT EXISTS findings_group ON findings (rule, pattern);
CREATE TABLE IF NOT EXISTS store (kind TEXT NOT NULL, key TEXT NOT NULL, value TEXT NOT NULL, PRIMARY KEY (kind, key));
"""
)

assert "origins INTEGER" in _SCHEMA, "the snapshot schema changed: update CheckWorkFile's columns"  # noqa: S101

#: Bit of each built-in origin in ``urls.origins``; other sources share ``custom``.
ORIGIN_BITS = {"sitemaps": 1, "seopath": 2, "objects": 4, "url": 8, "custom": 16}


def origin_names(bits: int) -> frozenset:
    return frozenset(name for name, bit in ORIGIN_BITS.items() if bits & bit)


def fold(value: str) -> str:
    """The form two values are compared in: NFKC, case-folded, whitespace collapsed."""
    return collapse(unicodedata.normalize("NFKC", value).casefold())


def digest(value: str) -> bytes:
    """8 bytes of BLAKE2b of the folded value."""
    return hashlib.blake2b(fold(value).encode("utf-8", "replace"), digest_size=8).digest()


@dataclass
class Pending:
    """What one batch adds to the work file, written in one transaction when the batch commits."""

    facts: list[tuple] = field(default_factory=list)
    edges: list[tuple] = field(default_factory=list)
    targets: dict[str, tuple] = field(default_factory=dict)
    findings: list[tuple] = field(default_factory=list)
    store: dict[tuple[str, str], str] = field(default_factory=dict)

    def __bool__(self) -> bool:
        return bool(self.facts or self.edges or self.targets or self.findings or self.store)


class NotACheckWorkFile(Exception):
    """``--state`` names a file another tool (``seo_snapshot``) made."""


class CheckWorkFile(WorkFile):
    schema = _SCHEMA

    def __init__(self, path):
        super().__init__(path)
        columns = {row[1] for row in self.db.execute("PRAGMA table_info(urls)")}
        if "origins" not in columns:
            self.db.close()
            raise NotACheckWorkFile(f"{path} is not a seo_check work file (a seo_snapshot one?)")

    def reset(self) -> None:
        """Forget the cycle: a new cycle starts from collecting again (the caller holds the lease)."""
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            for table in ("meta", "urls", "facts", "edges", "targets", "findings", "store"):
                self.db.execute(f"DELETE FROM {table}")  # noqa: S608 - fixed table names

    def acquire(self, seconds: float) -> None:
        try:
            super().acquire(seconds)
        except sqlite3.OperationalError:  # the other copy is writing right now: it is alive
            raise LeaseHeld from None

    # -- collecting ------------------------------------------------------------------
    def add_urls(self, rows: Iterable[tuple], checkpoint_key: str, checkpoint: str) -> None:
        """Insert ``(target, in_sitemap, section, pattern, object, sample, origins, listed_host)`` rows."""
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            self.db.executemany(
                "INSERT INTO urls (target, in_sitemap, section, pattern, object, sample, origins, listed_host)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT (target) DO UPDATE SET"
                " in_sitemap = MAX(COALESCE(urls.in_sitemap, 0), COALESCE(excluded.in_sitemap, 0)),"
                " section = COALESCE(urls.section, excluded.section),"
                " object = COALESCE(urls.object, excluded.object),"
                " listed_host = COALESCE(urls.listed_host, excluded.listed_host),"
                " origins = urls.origins | excluded.origins",
                rows,
            )
            self.set(checkpoint_key, checkpoint)

    def next_batch(self, size: int) -> list[tuple]:
        return self.db.execute(
            "SELECT seq, target, in_sitemap, section, pattern, object, origins, listed_host FROM urls"
            " WHERE selected = 1 AND done = 0 ORDER BY seq LIMIT ?",
            (size,),
        ).fetchall()

    # -- committing ------------------------------------------------------------------
    def commit(self, seqs: list[int], pending: Pending, offset: int, extra: dict | None = None) -> None:
        """Mark ``seqs`` done and write ``pending`` with the new output length, if this run holds the lease."""
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            renewed = self.db.execute(
                "UPDATE lease SET expires = ? WHERE id = 1 AND holder = ?",
                (time.time() + self._lease_seconds, self.holder),
            ).rowcount
            if not renewed:
                raise LeaseHeld
            self.db.executemany("UPDATE urls SET done = 1 WHERE seq = ?", [(seq,) for seq in seqs])
            self.db.executemany("INSERT INTO facts (kind, digest, url) VALUES (?, ?, ?)", pending.facts)
            self.db.executemany(
                "INSERT INTO edges (kind, source, target, source_url, target_url, label) VALUES (?, ?, ?, ?, ?, ?)",
                pending.edges,
            )
            self.db.executemany(
                "INSERT INTO targets (key, url, status, location, noindex, walked, error, parsed)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT (key) DO UPDATE SET status = excluded.status, location = excluded.location,"
                " noindex = excluded.noindex, walked = MAX(targets.walked, excluded.walked), error = excluded.error,"
                " parsed = MAX(targets.parsed, excluded.parsed)",
                [(key, *row) for key, row in pending.targets.items()],
            )
            self.db.executemany(
                "INSERT INTO findings (rule, severity, url, pattern, message, detail, phase, path)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                pending.findings,
            )
            self.db.executemany(
                "INSERT OR REPLACE INTO store (kind, key, value) VALUES (?, ?, ?)",
                [(kind, key, value) for (kind, key), value in pending.store.items()],
            )
            self.set("committed_offset", offset)
            for key, value in (extra or {}).items():
                self.set(key, value)

    def drop_phase(self, phase: str) -> None:
        """Findings of an interrupted phase (``finish``) are made again from scratch."""
        self.db.execute("DELETE FROM findings WHERE phase = ?", (phase,))

    # -- reading ---------------------------------------------------------------------
    def target(self, key: str) -> tuple | None:
        return self.db.execute(
            "SELECT url, status, location, noindex, walked, error FROM targets WHERE key = ?", (key,)
        ).fetchone()

    def recall(self, kind: str, key: str, default=None):
        row = self.db.execute("SELECT value FROM store WHERE kind = ? AND key = ?", (kind, key)).fetchone()
        return json.loads(row[0]) if row else default

    def duplicate_groups(self, kind: str, examples: int) -> Iterator[tuple[int, list[str]]]:
        """``(count, first urls)`` per digest that more than one URL has, largest first."""
        groups = self.db.execute(
            "SELECT digest, COUNT(*) AS n FROM facts WHERE kind = ? GROUP BY digest HAVING n > 1"
            " ORDER BY n DESC, MIN(rowid)",
            (kind,),
        )
        for value, count in groups:
            urls = [
                row[0]
                for row in self.db.execute(
                    "SELECT url FROM facts WHERE kind = ? AND digest = ? ORDER BY rowid LIMIT ?",
                    (kind, value, examples),
                )
            ]
            yield count, urls

    def unreturned(self, kind: str) -> Iterator[tuple[str, str, str]]:
        """``(source url, target url, label)`` of links to an evaluated 200 page that does not link back."""
        yield from self.db.execute(
            "SELECT e.source_url, e.target_url, e.label FROM edges e"
            " JOIN targets t ON t.key = e.target AND t.walked = 1 AND t.error IS NULL AND t.parsed = 1"
            " AND (t.status = 200 OR t.status IS NULL)"
            " WHERE e.kind = ? AND e.source != e.target AND NOT EXISTS"
            " (SELECT 1 FROM edges r WHERE r.kind = e.kind AND r.source = e.target AND r.target = e.source)"
            " ORDER BY e.source, e.target",
            (kind,),
        )

    def walked_count(self) -> int:
        return self.db.execute("SELECT COUNT(*) FROM urls WHERE done = 1").fetchone()[0]

    def worst_severity(self) -> list[tuple[str, int]]:
        return self.db.execute("SELECT severity, COUNT(*) FROM findings GROUP BY severity").fetchall()
