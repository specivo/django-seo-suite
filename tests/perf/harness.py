"""Measurement helpers for the local performance tests.

- :func:`time_rounds`: wall time of several rounds, median and worst.
- :func:`count_queries`: number of SQL queries a call makes.
- :func:`peak_memory`: peak Python memory of a call (``tracemalloc``).
- :class:`ResponsivenessProbe`: while an operation runs, a second connection
  reads and writes a row every 50 ms and records its worst wait.
- :func:`describe_database`: one line naming the database under test.

Budgets are failure thresholds with a wide margin. They catch a full scan, an
N+1 or a long lock, not milliseconds.
"""

from __future__ import annotations

import sqlite3
import statistics
import threading
import time
import tracemalloc
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from django.db import DatabaseError, connections
from django.db.models import F
from django.test.utils import CaptureQueriesContext

PROBE_INTERVAL = 0.05


@dataclass(frozen=True)
class Timing:
    """Wall times in seconds of each measured round."""

    rounds: tuple[float, ...]

    @property
    def median(self) -> float:
        return statistics.median(self.rounds)

    @property
    def worst(self) -> float:
        return max(self.rounds)


def time_rounds(fn: Callable[[], Any], *, rounds: int = 5, warmup: int = 1) -> Timing:
    """Call ``fn`` ``warmup`` times unmeasured, then ``rounds`` times measured."""
    if rounds < 1:
        raise ValueError("rounds must be at least 1")
    for _ in range(warmup):
        fn()
    times = []
    for _ in range(rounds):
        start = time.perf_counter()
        fn()
        times.append(time.perf_counter() - start)
    return Timing(tuple(times))


def count_queries(fn: Callable[[], Any], *, using: str = "default") -> tuple[Any, int]:
    """Return ``fn()``'s result and the number of queries it sent on ``using``."""
    with CaptureQueriesContext(connections[using]) as context:
        result = fn()
    return result, len(context.captured_queries)


def peak_memory(fn: Callable[[], Any]) -> tuple[Any, int]:
    """Return ``fn()``'s result and the peak Python memory it allocated, in bytes.

    ``tracemalloc`` sees Python allocations only, not a driver's C buffers.
    Compare the peak on the small and the large data set: for a command that
    streams it must not grow with the number of rows.
    """
    started_here = not tracemalloc.is_tracing()
    if started_here:
        tracemalloc.start()
    try:
        tracemalloc.reset_peak()
        baseline = tracemalloc.get_traced_memory()[0]
        result = fn()
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        if started_here:
            tracemalloc.stop()
    return result, max(peak - baseline, 0)


@dataclass
class ProbeResult:
    """Waits in seconds of each probe read and write, and the errors it hit."""

    read_waits: list[float] = field(default_factory=list)
    write_waits: list[float] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def samples(self) -> int:
        return len(self.read_waits)

    @property
    def worst_read(self) -> float:
        return max(self.read_waits, default=0.0)

    @property
    def worst_write(self) -> float:
        return max(self.write_waits, default=0.0)

    @property
    def worst(self) -> float:
        return max(self.worst_read, self.worst_write)


class ResponsivenessProbe:
    """Measure how long the rest of the site waits while an operation runs.

    A background thread, with its own database connection, reads the probe row
    and updates it every ``interval`` seconds until the block ends. Each wait
    is recorded; a database error (``database is locked``, a lock wait
    timeout) is recorded in ``errors`` and the probe goes on. ::

        with ResponsivenessProbe() as probe:
            run_the_purge()
        assert not probe.result.errors
        assert probe.result.worst < 1.0

    The operation must run with autocommit (``perf_db``), not inside a test
    transaction: the probe's connection could not see uncommitted rows, and on
    SQLite the test's open transaction would block every probe write.
    """

    def __init__(self, *, interval: float = PROBE_INTERVAL, using: str = "default"):
        self.interval = interval
        self.using = using
        self.result = ProbeResult()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._pk: int | None = None

    def __enter__(self) -> ResponsivenessProbe:
        from tests.testapp.models import ProbeTick

        if connections[self.using].in_atomic_block:
            raise RuntimeError("ResponsivenessProbe needs autocommit: use the perf_db fixture, not db")
        self._pk = ProbeTick.objects.using(self.using).create().pk
        self._thread = threading.Thread(target=self._run, name="responsiveness-probe", daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *exc_info) -> None:
        from tests.testapp.models import ProbeTick

        self._stop.set()
        if self._thread is not None:
            self._thread.join()
        ProbeTick.objects.using(self.using).filter(pk=self._pk).delete()

    def _run(self) -> None:
        next_at = time.perf_counter()
        try:
            while True:
                self._sample()
                next_at += self.interval
                delay = next_at - time.perf_counter()
                if delay <= 0:
                    next_at = time.perf_counter()
                if self._stop.wait(max(delay, 0)):
                    break
        except Exception as exc:
            # Any failure shows in the result instead of silently ending the samples.
            self.result.errors.append(f"probe thread died: {exc!r}")
        finally:
            connections[self.using].close()

    def _sample(self) -> None:
        from tests.testapp.models import ProbeTick

        rows = ProbeTick.objects.using(self.using).filter(pk=self._pk)
        self.result.read_waits.append(self._timed(lambda: rows.values_list("ticks", flat=True).first()))
        self.result.write_waits.append(self._timed(lambda: rows.update(ticks=F("ticks") + 1)))

    def _timed(self, operation: Callable[[], Any]) -> float:
        start = time.perf_counter()
        try:
            operation()
        except DatabaseError as exc:
            self.result.errors.append(f"{type(exc).__name__}: {exc}")
        return time.perf_counter() - start


def describe_database(using: str = "default") -> str:
    """Name, server version and (SQLite) journal mode of the database under test."""
    connection = connections[using]
    connection.ensure_connection()
    if connection.vendor == "sqlite":
        with connection.cursor() as cursor:
            cursor.execute("PRAGMA journal_mode")
            journal_mode = cursor.fetchone()[0]
        return f"SQLite {sqlite3.sqlite_version} file, journal_mode={journal_mode}"
    with connection.cursor() as cursor:
        cursor.execute("SELECT VERSION()" if connection.vendor == "mysql" else "SHOW server_version")
        version = cursor.fetchone()[0]
    return f"{connection.display_name} {version}"
