"""Run a snapshot: collect the URL list, choose a sample, fetch in batches, append records.

:func:`run_snapshot` does one bounded slice of the work and returns what it did; the
``seo_snapshot`` command is a thin wrapper. The phases, each resumable from the work
file (:mod:`.workfile`):

1. **collect**: every source in turn, one batch at a time (a page of a sitemap section,
   1,000 lines of a file), with the source's checkpoint;
2. **select**: the sample (``--sample N``: N URLs; ``--sample-per-pattern N``: N per URL
   pattern), stable across runs;
3. **fetch**: batches of URLs in list order; each batch is appended to the output,
   synced, then marked done.

The output's first line is the header: options, mode, host, and the site's
``robots.txt`` as served when the snapshot started (``""`` when it answered 4xx, which
allows everything; ``null`` when it could not be read).
"""

from __future__ import annotations

import dataclasses
import json
import os
import shutil
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from .. import __version__
from .fetch import FetchOptions, HttpFetcher, InProcessFetcher
from .readers import END_KIND
from .records import RECORD_VERSION
from .sources import file_batches, sample_key, sitemap_batches, url_pattern
from .workfile import LeaseHeld, OutputExists, WorkFile, lock_output, prepare_output

__all__ = ["SnapshotOptions", "SnapshotResult", "run_snapshot"]

#: Minimum lease, seconds.
MIN_LEASE = 600.0


@dataclass
class SnapshotOptions:
    output: Path
    sitemaps: bool = False
    include_hidden: bool = False
    url_files: list[Path] = field(default_factory=list)
    url_format: str = "auto"
    columns: str | None = None
    sample: int | None = None
    sample_per_pattern: int | None = None
    limit: int | None = None
    max_seconds: float | None = None
    dry_run: bool = False
    restart: bool = False
    base_url: str | None = None
    state: Path | None = None
    fetch: FetchOptions = field(default_factory=FetchOptions)
    batch_size: int | None = None

    @property
    def state_path(self) -> Path:
        return Path(self.state) if self.state else Path(str(self.output) + ".state")

    def fingerprint(self) -> dict:
        """The options that decide the URL list and how it is fetched (a resumed run must match)."""
        return {
            "sitemaps": self.sitemaps,
            "include_hidden": self.include_hidden,
            "url_files": [str(Path(p).resolve()) for p in self.url_files],
            "url_format": self.url_format,
            "columns": self.columns if isinstance(self.columns, str | dict | None) else str(self.columns),
            "sample": self.sample,
            "sample_per_pattern": self.sample_per_pattern,
            "base_url": self.base_url,
            "host": None if self.base_url else self.fetch.host,
            "secure": self.fetch.secure,
        }


@dataclass
class SnapshotResult:
    status: str = "done"  #: done, work_left, busy, dry_run
    collected: int = 0
    selected: int = 0
    done: int = 0
    fetched: int = 0
    seconds: float = 0.0
    eta_seconds: float | None = None
    skipped_hosts: int = 0
    messages: list[str] = field(default_factory=list)


class _Run:
    def __init__(self, options: SnapshotOptions, progress: Callable[[str], None]):
        self.options = options
        self.progress = progress
        self.started = time.monotonic()
        self.result = SnapshotResult()
        self._done_at_start = self._selected = 0

    def out_of_time(self) -> bool:
        limit = self.options.max_seconds
        return limit is not None and time.monotonic() - self.started >= limit

    def fetcher(self):
        if self.options.base_url:
            return HttpFetcher(self.options.base_url, self.options.fetch)
        return InProcessFetcher(self.options.fetch)

    # -- collect -------------------------------------------------------------------
    def _sources(self, work: WorkFile):
        opts = self.options
        if opts.sitemaps:
            host, protocol = opts.fetch.host, "https" if opts.fetch.secure else "http"
            if opts.base_url:
                from .fetch import parse_base_url

                protocol, host, _prefix = parse_base_url(opts.base_url)
            yield (
                "cp:sitemaps",
                lambda cp: sitemap_batches(
                    host=host, protocol=protocol, include_hidden=opts.include_hidden, checkpoint=cp
                ),
            )
        for number, path in enumerate(opts.url_files):
            yield (
                f"cp:file:{number}",
                lambda cp, path=path: file_batches(
                    Path(path), input_format=opts.url_format, checkpoint=cp, columns=opts.columns
                ),
            )

    def _accept(self, entry) -> bool:
        """In HTTP mode only URLs of the base URL's host (or bare paths) are asked for."""
        if not self.options.base_url or entry.host is None:
            return True
        from urllib.parse import urlsplit

        if entry.host == (urlsplit(self.options.base_url).hostname or "").lower():
            return True
        self.result.skipped_hosts += 1
        return False

    def collect(self, work: WorkFile) -> bool:
        """Fill the URL list; ``False`` when time ran out."""
        if work.get("collected"):
            return True
        for key, batches in self._sources(work):
            if work.get(key) == "done":
                continue
            for checkpoint, entries in batches(work.get(key)):
                skipped = self.result.skipped_hosts
                rows = [
                    (e.target, e.in_sitemap, e.section, url_pattern(e.target), e.obj, sample_key(e.target))
                    for e in entries
                    if self._accept(e)
                ]
                work.add_urls(rows, key, checkpoint)
                work.set("skipped_hosts", (work.get("skipped_hosts") or 0) + self.result.skipped_hosts - skipped)
                work.renew()  # a long collection keeps its lease (LeaseHeld: another copy took over)
                if self.out_of_time():
                    return False
            work.set(key, "done")
        if self.options.sitemaps:
            work.mark_sitemaps_known()
        work.set("collected", True)
        return True

    # -- select --------------------------------------------------------------------
    def select(self, work: WorkFile) -> None:
        if work.get("selected_count") is None:
            work.set("selected_count", work.select_sample(self.options.sample, self.options.sample_per_pattern))

    # -- fetch ---------------------------------------------------------------------
    def header(self, fetcher) -> dict:
        opts = self.options
        return {
            "kind": "seo_snapshot",
            "schema": RECORD_VERSION,
            "created": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "package_version": __version__,
            "mode": "http" if opts.base_url else "inprocess",
            "base_url": opts.base_url,
            "host": None if opts.base_url else opts.fetch.host,
            "sources": (["sitemaps"] if opts.sitemaps else []) + [Path(p).name for p in opts.url_files],
            "include_hidden": opts.include_hidden,
            "sample": opts.sample,
            "sample_per_pattern": opts.sample_per_pattern,
            "robots_txt": _robots_txt(fetcher),
        }

    def fetch(self, work: WorkFile) -> bool:
        """Fetch batches until done, out of time or at ``--limit``; ``True`` when every URL is done."""
        opts = self.options
        committed = int(work.get("committed_offset") or 0)
        size = opts.batch_size or (max(10, opts.fetch.concurrency * 4) if opts.base_url else 100)
        self._done_at_start, self._selected = work.counts()
        with open(opts.output, "ab") as out:
            lock_output(out)
            prepare_output(out, opts.output, committed)
            self._fetch_into(work, out, committed, size)
        return self._finished

    def _fetch_into(self, work: WorkFile, out, committed: int, size: int) -> None:
        opts = self.options
        self._finished = False
        with self.fetcher() as fetcher:
            if committed == 0:
                committed = self._append(out, [self.header(fetcher)])
                work.commit_batch([], committed)
            while True:
                if self.out_of_time() or (opts.limit is not None and self.result.fetched >= opts.limit):
                    if not work.next_batch(1):
                        self._end(work, out)
                    return
                room = size if opts.limit is None else min(size, opts.limit - self.result.fetched)
                batch = work.next_batch(room)
                if not batch:
                    self._end(work, out)
                    return
                records = fetcher.fetch_many([row[1] for row in batch])
                for row, record in zip(batch, records, strict=True):
                    _annotate(record, row)
                committed = self._append(out, records)
                work.commit_batch([row[0] for row in batch], committed)
                self.result.fetched += len(batch)
                self._report(work)

    def _end(self, work: WorkFile, out) -> None:
        """Every URL is done: append the end line that tells a reader the snapshot is complete."""
        records = self._done_at_start + self.result.fetched
        committed = self._append(out, [{"kind": END_KIND, "schema": RECORD_VERSION, "records": records}])
        work.commit_batch([], committed)
        self._finished = True

    @staticmethod
    def _append(out, records: list[dict]) -> int:
        data = "".join(json.dumps(r, ensure_ascii=False, separators=(",", ":"), default=str) + "\n" for r in records)
        out.write(data.encode("utf-8"))
        out.flush()
        os.fsync(out.fileno())
        return out.tell()

    def _report(self, work: WorkFile) -> None:
        done, selected = self._done_at_start + self.result.fetched, self._selected  # no count query per batch
        elapsed = time.monotonic() - self.started
        rate = self.result.fetched / elapsed if elapsed > 0 else 0
        self.result.eta_seconds = (selected - done) / rate if rate else None
        self.progress(f"{done:,}/{selected:,} URLs, {rate:.1f}/s, ETA {format_duration(self.result.eta_seconds)}")


def _annotate(record: dict, row: tuple) -> None:
    _seq, _target, in_sitemap, section, pattern, obj = row
    record["schema"] = RECORD_VERSION
    record["in_sitemap"] = None if in_sitemap is None else bool(in_sitemap)
    record["section"] = section
    record["pattern"] = pattern
    record["object"] = obj


def _robots_txt(fetcher) -> str | None:
    record = fetcher.fetch_text("/robots.txt") if hasattr(fetcher, "fetch_text") else None
    if record is None:
        return None
    status, text = record
    if status == 200:
        return text
    return "" if status is not None and 400 <= status < 500 else None


def format_duration(seconds: float | None) -> str:
    if seconds is None:
        return "unknown"
    seconds = int(seconds)
    days, rest = divmod(seconds, 86400)
    hours, rest = divmod(rest, 3600)
    minutes = rest // 60
    if days:
        return f"{days}d {hours}h"
    return f"{hours}h {minutes}m" if hours else f"{minutes}m {seconds % 60}s"


def _finish_result(run: _Run, work: WorkFile) -> SnapshotResult:
    result = run.result
    result.collected = work.db.execute("SELECT COUNT(*) FROM urls").fetchone()[0]
    result.done, result.selected = work.counts()
    result.skipped_hosts = work.get("skipped_hosts") or result.skipped_hosts
    result.seconds = time.monotonic() - run.started
    return result


def _dry_run(run: _Run) -> SnapshotResult:
    """Collect and sample into a throw-away work file; fetch nothing, write nothing."""
    directory = tempfile.mkdtemp(prefix="seo-suite-snapshot-")
    try:
        work = WorkFile(Path(directory) / "dry-run.state")
        try:
            run.options = dataclasses.replace(run.options, max_seconds=None)  # the caller's options stay as given
            work.acquire(MIN_LEASE)
            run.collect(work)
            run.select(work)
            result = _finish_result(run, work)
        finally:
            work.close()
    finally:
        shutil.rmtree(directory, ignore_errors=True)
    rate = run.options.fetch.rate * max(1, run.options.fetch.concurrency) if run.options.base_url else None
    result.eta_seconds = result.selected / rate if rate else None
    result.status = "dry_run"
    return result


def run_snapshot(options: SnapshotOptions, progress: Callable[[str], None] = lambda message: None) -> SnapshotResult:
    """One bounded slice of a snapshot (see the module docstring)."""
    run = _Run(options, progress)
    if options.dry_run:
        return _dry_run(run)
    work = WorkFile(options.state_path)
    try:
        try:
            work.acquire(max(MIN_LEASE, 2 * (options.max_seconds or 0)))
        except LeaseHeld:
            run.result.status = "busy"
            return run.result
        try:
            _start(work, options)
            finished = work.get("complete") or (run.collect(work) and (run.select(work) or True) and run.fetch(work))
            if finished:
                work.set("complete", True)
            run.result.status = "done" if finished else "work_left"
        except LeaseHeld:  # another copy took over (this one was slower than its lease): stop, keep nothing
            run.result.status = "busy"
            return run.result
        finally:
            work.release()
        return _finish_result(run, work)
    finally:
        work.close()


def _start(work: WorkFile, options: SnapshotOptions) -> None:
    """Under the lease: clear the run for ``--restart``, refuse to overwrite a file of no run."""
    output = Path(options.output)
    if options.restart:
        work.reset()
        output.unlink(missing_ok=True)
    elif work.get("options") is None and output.exists() and output.stat().st_size:
        raise OutputExists(str(output))
    work.check_options(options.fingerprint())
