"""One ``seo_check`` run: collect URLs, evaluate them in batches, apply the rules, report.

:func:`run_check` does one bounded slice of a cycle and returns a :class:`CheckResult`;
the command is a thin wrapper. The phases, each resumable from the work file:

1. **start**: take the lease; a finished cycle (or ``--restart``) starts a new one; the
   site's ``robots.txt`` is read once per cycle, as served for the host;
2. **collect**: every URL source in turn, one batch at a time, under the read-only guard;
3. **select**: the sample (``--sample N``, ``--sample-per-pattern N``), stable across runs;
4. **evaluate**: batches of URLs; each page goes through every active rule; the batch's
   findings are appended to the output, synced, then committed with the batch;
5. **finish**: when every URL is done (or a run without ``--state`` stops early), the
   site-wide rules run over what was stored, and the cycle's report is built from the
   findings in the work file.

:class:`CheckRun` is what rules receive as ``run``.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import sqlite3
import tempfile
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from ..adoption.fetch import ContainmentLost, FetchOptions, parse_base_url
from ..adoption.records import url_key
from ..adoption.sources import sample_key, url_pattern
from ..adoption.workfile import LeaseHeld, lock_output, prepare_output
from ..sitemaps.inspection import ReadOnlyViolation
from .config import CheckSettings, at_least, load_settings
from .evaluate import Row, TargetFacts, make_evaluator
from .output import FindingWriter, Redactor, finding_row
from .registry import INTERNAL, Finding, Rule, matches, rule_registry
from .sources import build_sources, origin_bit
from .workfile import CheckWorkFile, Pending, digest

logger = logging.getLogger("seo_suite")
#: Largest value ``run.remember`` keeps (JSON characters).
MAX_REMEMBERED = 65_536
#: Site-wide findings held in memory before they are committed.
FINISH_SLICE = 5_000
_MISSING = object()
#: Failures of the run itself, never blamed on a rule or a source.
_STOP_THE_RUN = (ContainmentLost, LeaseHeld, OSError, sqlite3.Error)
STOP_THE_RUN = _STOP_THE_RUN


class SourceFailed(Exception):
    """A URL source raised while it was read."""


class ForeignFinding(Exception):
    """A rule reported a finding id outside its ``finding_ids``."""


class _RuleGuard:
    """Refuses database writes while a rule runs; paused while ``run.target`` renders a URL."""

    def __init__(self) -> None:
        from ..sitemaps.inspection import _RefuseWrites

        self.refuse = _RefuseWrites()
        self.violations = self.refuse.violations
        self.active = False

    def __call__(self, execute, sql, params, many, context):
        if not self.active:
            return execute(sql, params, many, context)
        return self.refuse(execute, sql, params, many, context)

    @contextlib.contextmanager
    def installed(self):
        from django.db import connections

        refused = len(self.violations)
        before = {alias: connections[alias].needs_rollback for alias in connections}
        with contextlib.ExitStack() as stack:
            for alias in connections:
                stack.enter_context(connections[alias].execute_wrapper(self))
            self.active = True
            try:
                yield self
            finally:
                self.active = False
                if len(self.violations) > refused:
                    # The refused statement never reached the database, so an enclosing
                    # transaction is intact: undo Django's "needs rollback" mark.
                    for alias, value in before.items():
                        connections[alias].needs_rollback = value

    @contextlib.contextmanager
    def paused(self):
        active, self.active = self.active, False
        try:
            yield
        finally:
            self.active = active


__all__ = ["CheckOptions", "CheckResult", "CheckRun", "DuplicateGroup", "ReadOnlyError", "SourceFailed", "run_check"]

#: Minimum lease, seconds (the snapshot's).
MIN_LEASE = 600.0
#: Agents whose robots.txt group decides "blocked" (each falls back to ``*``).
CRAWLERS = ("Googlebot", "Bingbot")


class ReadOnlyError(Exception):
    """Collecting URLs (sitemap ``items()``, ``get_absolute_url()``, a source) tried to write."""


@dataclass
class CheckOptions:
    mode: str = "render"
    base_url: str | None = None
    fetch: FetchOptions = field(default_factory=FetchOptions)
    sources: list[str] | None = None  #: ``None``: ``CHECKS["URL_SOURCES"]``
    urls: list[str] = field(default_factory=list)
    url_files: list[str] = field(default_factory=list)
    select: list[str] = field(default_factory=list)
    ignore: list[str] = field(default_factory=list)
    output_format: str = "text"
    output: Path | None = None
    fail_on: str = "error"  #: a severity or ``"never"``
    limit: int | None = None
    max_seconds: float | None = None
    state: Path | None = None
    restart: bool = False
    max_examples: int = 3
    site_id: int | None = None
    language: str | None = None
    show_hidden: bool = False
    sample: int | None = None
    sample_per_pattern: int | None = None
    batch_size: int | None = None
    #: Opt-in rules (ids or prefixes) switched on without narrowing the others (``--links``: ``links``).
    enable: list[str] = field(default_factory=list)
    external: bool = False  #: ``--external``: check external link targets too
    media: bool = False  #: ``--media``: check media file links (a storage call per file)
    external_workers: int = 4
    external_delay: float = 1.0
    #: Tests only: ``_guard``/``_ports`` for the external checker (no setting or option reaches this).
    _external_testing: dict = field(default_factory=dict)

    def fingerprint(self, names: list[str]) -> dict:
        """What a resumed cycle must share with the run that started it."""
        return {
            "mode": self.mode, "base_url": self.base_url, "host": self.fetch.host, "secure": self.fetch.secure,
            "sources": names, "urls": self.urls, "url_files": [str(p) for p in self.url_files],
            "select": self.select, "ignore": self.ignore, "site_id": self.site_id, "language": self.language,
            "show_hidden": self.show_hidden, "sample": self.sample, "sample_per_pattern": self.sample_per_pattern,
            "format": self.output_format, "output": str(self.output) if self.output else None,
            **({"enable": self.enable, "external": self.external, "media": self.media} if self.enable else {}),
        }  # fmt: skip


@dataclass
class CheckResult:
    status: str = "done"  #: done (cycle finished), partial (stopped, no --state), chunk (--state, work left), busy
    evaluated: int = 0
    selected: int = 0
    collected: int = 0
    counts: dict[str, int] = field(default_factory=dict)
    exit_code: int = 0
    report: str = ""
    messages: list[str] = field(default_factory=list)
    seconds: float = 0.0


@dataclass(frozen=True)
class DuplicateGroup:
    """URLs sharing one value: how many, and the first ``max_examples`` of them."""

    count: int
    urls: tuple[str, ...]


class CheckRun:
    """What a rule gets as ``run``: the run's facts, and memory-bounded storage in the work file.

    Attributes: ``mode``, ``host``, ``secure``, ``base_url``, ``site_id``, ``language``,
    ``settings`` (:class:`~.config.CheckSettings`), ``robots_txt`` (as served: ``""`` for a
    4xx, which allows everything; ``None`` when it could not be read), ``robots_status``,
    ``sitemaps_known`` (sitemap membership was read, so ``page.in_sitemap`` is ``True`` or
    ``False``), ``max_examples``.
    """

    def __init__(self, runner: _Runner):
        self._runner = runner
        options = runner.options
        self.mode = options.mode
        self.base_url = options.base_url
        self.host = runner.host
        self.secure = runner.secure
        self.site_id = options.site_id
        self.language = options.language
        self.settings: CheckSettings = runner.settings
        self.max_examples = options.max_examples
        self.robots_txt: str | None = None
        self.robots_status: int | None = None
        self.sitemaps_known = False

    # -- URLs ---------------------------------------------------------------------------
    def key(self, url: str) -> str:
        """The path and query of ``url`` in one form (trailing slash kept): how URLs are matched."""
        return url_key(url, keep_slash=True)

    def is_internal(self, url: str) -> bool:
        """Relative, or on the checked host, ``CANONICAL_DOMAIN`` or a host ``ALLOWED_HOSTS`` matches."""
        try:
            host = urlsplit(url).hostname
        except ValueError:
            return False
        return host is None or self._runner.known_host(host)

    def robots_allowed(self, path: str, agent: str = "Googlebot") -> bool | None:
        """Whether robots.txt lets ``agent`` fetch ``path`` (``None``: robots.txt unknown)."""
        from ..robots_match import is_allowed

        if self.robots_txt is None:
            return None
        if not self._runner.robots_groups:
            return True
        try:
            return is_allowed(self._runner.robots_groups, agent, self.key(path))
        except ValueError:
            return None

    # -- storage ------------------------------------------------------------------------
    def store(self, kind: str, value: str, url: str) -> None:
        """Remember that ``url`` has ``value`` (folded, hashed) under ``kind``, for :meth:`duplicates`."""
        self._runner.pending.facts.append((kind, digest(value), url))

    def duplicates(self, kind: str) -> Iterator[DuplicateGroup]:
        """Groups of URLs stored with the same value under ``kind`` (in :meth:`Rule.finish`)."""
        for count, urls in self._runner.work.duplicate_groups(kind, self.max_examples):
            yield DuplicateGroup(count, tuple(urls))

    def store_edge(self, kind: str, source: str, target: str, label: str = "") -> None:
        """Remember a link from ``source`` to ``target`` (internal URLs) under ``kind``, for :meth:`unreturned`."""
        self._runner.pending.edges.append((kind, self.key(source), self.key(target), source, target, label[:100]))

    def unreturned(self, kind: str) -> Iterator[tuple[str, str, str]]:
        """``(source, target, label)`` stored under ``kind`` whose target was evaluated and links nowhere back."""
        yield from self._runner.work.unreturned(kind)

    def remember(self, kind: str, key: str, value: Any) -> None:
        """Keep a small JSON value (at most 64 KB) for the cycle; it survives chunked runs.

        Use the rule's id as ``kind`` so rules do not overwrite each other.
        """
        text = json.dumps(value, default=str)
        if len(text) > MAX_REMEMBERED:
            raise ValueError(f"run.remember({kind!r}, {key!r}): {len(text):,} characters, at most {MAX_REMEMBERED:,}")
        self._runner.pending.store[(kind, key)] = text

    def recall(self, kind: str, key: str, default: Any = None) -> Any:
        """The value :meth:`remember` kept under ``(kind, key)`` in this cycle, or ``default``."""
        pending = self._runner.pending.store.get((kind, key))
        if pending is not None:
            return json.loads(pending)
        found = self._runner.work.recall(kind, key, _MISSING)
        return default if found is _MISSING else found

    def target(self, url: str) -> TargetFacts | None:
        """One hop: status, ``Location`` (as sent: ``urljoin`` it) and noindex of an internal URL.

        From the cycle when the URL was evaluated or looked up before, else asked for once
        (render and http modes, the way pages are evaluated); ``None`` in resolve mode for a URL
        not evaluated, and for external URLs. Matched by :meth:`key`, so scheme and host do not
        count: a link to ``http://`` or to another allowed host is answered by the checked one.
        A rule following redirects calls this once per hop.
        """
        return self._runner.target(url)


class _Runner:
    def __init__(self, options: CheckOptions, out, progress: Callable[[str], None]):
        self.options = options
        self.out = out
        self.progress = progress
        self.started = time.monotonic()
        self.settings = load_settings()
        self.result = CheckResult()
        self.pending = Pending()
        self.redact = Redactor(options.show_hidden)
        if options.base_url:
            scheme, netloc, _prefix = parse_base_url(options.base_url)
            self.host, self.secure = urlsplit(options.base_url).hostname or netloc, scheme == "https"
        else:
            self.host, self.secure = options.fetch.host, options.fetch.secure
        self.rules = self._active_rules()
        self.robots_groups: tuple = ()
        self.failed_rules: set[str] = set()
        self.guard = _RuleGuard()
        self.run = CheckRun(self)
        self.work: CheckWorkFile | None = None
        self.evaluator = None
        self.fetched_this_run = 0
        self.links = None
        if any(rule.id.startswith("links.") for rule in self.rules):
            from .linkphase import LinkPhase

            self.links = LinkPhase(self)

    # -- rules --------------------------------------------------------------------------
    def wanted(self, finding_id: str) -> bool:
        opts = self.options
        internal = finding_id.split(".", 1)[0] == INTERNAL  # a broken rule shows whatever is selected
        if opts.select and not internal and not any(matches(finding_id, s) for s in self._chosen()):
            return False
        if any(matches(finding_id, s) for s in opts.ignore):
            return False
        return self.settings.severity_for(finding_id, "x") != "off"

    def _enabled(self, rule: Rule) -> bool:
        if self.options.mode not in rule.modes or not any(self.wanted(i) for i in rule.finding_ids):
            return False
        chosen = self._chosen()
        return rule.default_enabled or any(matches(i, s) for i in rule.finding_ids for s in chosen)

    def _chosen(self) -> list[str]:
        """``--select`` and the opt-in groups (``--links``) no ``--select`` narrows (``--select links.broken``)."""
        select = self.options.select
        enable = [e for e in self.options.enable if not any(matches(s, e) for s in select)]
        return [*select, *enable]

    def _active_rules(self) -> list[Rule]:
        return sorted((rule for rule in rule_registry.all() if self._enabled(rule)), key=lambda rule: rule.id)

    def known_host(self, host: str) -> bool:
        from django.conf import settings
        from django.http.request import validate_host

        from ..conf import get_settings

        host = host.lower().rstrip(".")
        canonical = str(get_settings().get("CANONICAL_DOMAIN") or "").lower()
        if host in (self.host.lower(), canonical):
            return True
        return validate_host(host, [h for h in settings.ALLOWED_HOSTS if h != "*"])

    def add(self, finding: Finding, rule: Rule | None, pattern: str, phase: str) -> None:
        if rule is not None and finding.rule_id not in rule.finding_ids:
            raise ForeignFinding(f"reported {finding.rule_id!r}, which is not in its emits")
        if not self.wanted(finding.rule_id):
            return
        default = finding.severity or (rule.severity if rule is not None and rule.id == finding.rule_id else None)
        default = default or (rule.severity if rule is not None else "error")
        severity = self.settings.severity_for(finding.rule_id, default)
        if severity == "off":
            return
        self.pending.findings.append(finding_row(finding, severity, pattern, phase, self.redact))

    def rule_failed(self, rule: Rule, url: str | None, pattern: str, phase: str) -> None:
        """Log the first failure of ``rule`` in this run, and report it once a cycle."""
        writes = list(self.guard.violations)
        self.guard.violations.clear()
        if rule.id not in self.failed_rules:
            self.failed_rules.add(rule.id)
            logger.exception("seo_suite: seo_check rule %s failed on %s (later failures are not logged)",
                             rule.id, url or "the site")  # fmt: skip
        if self.run.recall("internal", f"failed:{rule.id}"):
            return
        self.run.remember("internal", f"failed:{rule.id}", True)
        if writes:
            finding_id, detail = "internal.write_refused", {"rule": rule.id, "statements": writes}
            message = f"rule {rule.id} tried to write to the database ({', '.join(writes)}); seo_check is read-only"
        else:
            finding_id, detail = "internal.rule_failed", {"rule": rule.id}
            message = f"rule {rule.id} raised an exception (see the seo_suite log); it was not checked everywhere"
        self.add(Finding(finding_id, url, message, "error", detail), None, pattern, phase)

    def apply(self, rule: Rule, findings, url: str | None, pattern: str, phase: str) -> None:
        """Run one rule hook under the write guard, adding what it reports."""
        refused = len(self.guard.violations)
        try:
            with self.guard.installed():
                for finding in findings() or ():
                    path = pattern if pattern is not None else self.pattern_of(finding.url)
                    self.add(finding, rule, path, phase)
        except _STOP_THE_RUN:  # containment, lease and work-file failures are not the rule's
            raise
        except Exception:  # noqa: BLE001 - one broken rule must not stop the run
            self.rule_failed(rule, url, pattern or "", phase)
            return
        if len(self.guard.violations) > refused:  # the rule caught the refusal itself
            try:
                raise ReadOnlyViolation(", ".join(self.guard.violations[refused:]))
            except ReadOnlyViolation:
                self.rule_failed(rule, url, pattern or "", phase)

    def pattern_of(self, url: str | None) -> str:
        path = self.run.key(url) if url else ""
        return url_pattern(path) if path else ""

    def check(self, page, extra) -> None:
        for finding in extra:
            self.add(finding, None, page.pattern, "page")
        for rule in self.rules:
            self.apply(rule, lambda rule=rule: rule.check_page(page, self.run), page.url, page.pattern, "page")
        if self.links is not None:
            self.links.collect(page)

    # -- targets ------------------------------------------------------------------------
    def target(self, url: str) -> TargetFacts | None:
        if not self.run.is_internal(url):
            return None
        key = self.run.key(url)
        if key in self.pending.targets:
            found_url, status, location, noindex, _walked, error, _parsed = self.pending.targets[key]
            return TargetFacts(found_url, status, location, bool(noindex), error)
        row = self.work.target(key)
        if row is not None:
            return TargetFacts(row[0], row[1], row[2], bool(row[3]), row[5])
        with self.guard.paused():  # the in-process request is rolled back, not refused
            facts = self.evaluator.lookup(key)
        if facts is not None:
            self.pending.targets[key] = (facts.url, facts.status, facts.location, int(facts.noindex), 0, facts.error, 0)
        return facts

    def walked(self, page) -> None:
        if page.mode != "resolve" and page.status is None:
            return
        key = self.run.key(page.url)
        parsed = int(page.head is not None)  # a page without a parsed head cannot "not link back"
        self.pending.targets[key] = (page.url, page.status, page.redirect_to, int(page.noindex), 1, page.error, parsed)

    # -- time ---------------------------------------------------------------------------
    def out_of_time(self) -> bool:
        limit = self.options.max_seconds
        return limit is not None and time.monotonic() - self.started >= limit

    def batch_done(self) -> bool:
        """End the batch early: the batch's links fill the memory bound, or (not in http mode) out of time."""
        if self.links is not None and self.links.batch_full():
            return True
        return self.options.mode != "http" and self.out_of_time()

    def at_limit(self) -> bool:
        return self.options.limit is not None and self.fetched_this_run >= self.options.limit


# -- phases -----------------------------------------------------------------------------------
def _start(runner: _Runner, work: CheckWorkFile, names: list[str]) -> None:
    opts = runner.options
    if opts.restart or work.get("complete"):
        work.reset()
    work.check_options(opts.fingerprint(names))  # OptionsChanged: the command exits 2
    if work.get("robots") is None:
        fetched = runner.evaluator.robots_txt()
        status, text = fetched if fetched is not None else (None, None)
        if status == 200:
            robots = text
        elif status is not None and 400 <= status < 500:
            robots = ""
        else:
            robots = None
        work.set("robots", {"status": status, "text": robots})
    stored = work.get("robots")
    runner.run.robots_status, runner.run.robots_txt = stored["status"], stored["text"]
    if runner.run.robots_txt:
        from ..robots_match import parse

        runner.robots_groups = parse(runner.run.robots_txt)


def _collect(runner: _Runner, work: CheckWorkFile, sources) -> bool:
    if work.get("collected"):
        return True
    for source in sources:
        key = f"cp:{source.name}"
        if work.get(key) == "done":
            continue
        if not _read_source(runner, work, source, key):
            return False
        work.set(key, "done")
    if any(source.sitemaps for source in sources):
        work.mark_sitemaps_known()
        work.set("sitemaps_known", True)
    work.set("collected", True)
    return True


def _next_batch(source, batches):
    """The source's next batch, read in its own rolled-back transaction under the write guard.

    One short transaction per batch, so a walk of a million rows never pins one snapshot.
    """
    from ..adoption.fetch import rolled_back
    from ..sitemaps.inspection import ReadOnlyViolation, read_only

    with rolled_back(), read_only() as guard:
        try:
            batch = next(batches, None)
        except ReadOnlyViolation:
            batch = None
        except _STOP_THE_RUN:
            raise
        except Exception as exc:
            if not guard.violations:
                logger.exception("seo_suite: seo_check source %s failed", source.name)
                raise SourceFailed(f"the {source.name} source raised {type(exc).__name__}: {exc}") from exc
    if guard.violations:
        raise ReadOnlyError(f"the {source.name} source ran {', '.join(sorted(set(guard.violations)))}")
    return batch


def _read_source(runner: _Runner, work: CheckWorkFile, source, key: str) -> bool:
    """Add the source's URLs from its checkpoint on; ``False`` when time ran out first."""
    bit = origin_bit(source)
    batches = iter(source.batches(work.get(key)))
    while (batch := _next_batch(source, batches)) is not None:
        checkpoint, entries = batch
        rows = [
            (e.target, e.in_sitemap, e.section, url_pattern(e.target), e.obj, sample_key(e.target), bit,
             e.host if e.in_sitemap else None)
            for e in entries
        ]  # fmt: skip
        work.add_urls(rows, key, checkpoint)
        work.renew()
        if runner.out_of_time():
            return False
    return True


def _output(runner: _Runner, work: CheckWorkFile):
    """The open output file (locked, cut back to the committed length), or ``None`` for stdout."""
    if runner.options.output is None or runner.options.output_format == "text":
        return None
    handle = open(runner.options.output, "ab")  # noqa: SIM115 - closed by the caller
    try:
        lock_output(handle)
        prepare_output(handle, runner.options.output, int(work.get("committed_offset") or 0))
    except Exception:
        handle.close()
        raise
    return handle


def _commit(runner: _Runner, work: CheckWorkFile, writer: FindingWriter, seqs: list[int], extra=None) -> None:
    data = writer.render(runner.pending.findings) if runner.options.output_format != "text" else ""
    offset = int(work.get("committed_offset") or 0)
    if data and writer.handle is not None:
        writer.handle.write(data.encode("utf-8"))
        writer.handle.flush()
        os.fsync(writer.handle.fileno())
        offset = writer.handle.tell()
    try:
        work.commit(seqs, runner.pending, offset, extra)
    except BaseException:
        if data and writer.handle is not None:  # the lines were not committed: take them back
            writer.handle.truncate(int(work.get("committed_offset") or 0))
        raise
    if data and writer.handle is None:
        runner.out.write(data)
    runner.pending = Pending()


def _batch_size(runner: _Runner) -> int:
    opts = runner.options
    if opts.batch_size:
        return opts.batch_size
    if opts.mode == "http":
        return max(10, opts.fetch.concurrency * 4)
    return 200 if opts.mode == "resolve" else 50


def _evaluate(runner: _Runner, work: CheckWorkFile, writer: FindingWriter) -> bool:
    """Batches until done, out of time or at ``--limit``; ``True`` when every URL is done."""
    size = _batch_size(runner)
    done, selected = work.counts()
    while True:
        if runner.out_of_time() or runner.at_limit():
            return not work.next_batch(1)
        room = size if runner.options.limit is None else min(size, runner.options.limit - runner.fetched_this_run)
        rows = [Row.from_db(row) for row in work.next_batch(room)]
        if not rows:
            return True
        seqs = []
        for page, extra in runner.evaluator.evaluate(rows):
            runner.check(page, extra)
            runner.walked(page)
            seqs.append(rows[len(seqs)].seq)
            runner.fetched_this_run += 1
            if runner.batch_done():
                break
        _commit(runner, work, writer, seqs)
        done += len(seqs)
        rate = runner.fetched_this_run / max(time.monotonic() - runner.started, 1e-9)
        runner.progress(f"{done:,}/{selected:,} URLs, {rate:.1f}/s")


def _finish(runner: _Runner, work: CheckWorkFile, writer: FindingWriter) -> None:
    """The site-wide rules, committed every ``FINISH_SLICE`` findings so memory stays flat.

    A finish cut short (a crash) is redone from the start: its findings are dropped
    and the output file is cut back to where the finish began.
    """
    started = work.get("finish_offset")
    if started is None:
        work.set("finish_offset", int(work.get("committed_offset") or 0))
    else:
        work.drop_phase("finish")
        work.set("committed_offset", started)
        if writer.handle is not None:
            writer.handle.truncate(started)
            writer.restart_header(started == 0)
    for rule in runner.rules:
        runner.apply(
            rule, lambda rule=rule: _sliced(runner, work, writer, rule.finish(runner.run)), None, None, "finish"
        )
    _commit(runner, work, writer, [], {"finished": True})


def _sliced(runner: _Runner, work: CheckWorkFile, writer: FindingWriter, findings):
    """Pass ``findings`` on, committing what was added every ``FINISH_SLICE`` of them."""
    for number, finding in enumerate(findings or (), 1):
        yield finding
        if number % FINISH_SLICE == 0:
            _commit(runner, work, writer, [])


def _counts(work: CheckWorkFile) -> dict[str, int]:
    return dict(work.worst_severity())


def _exit_code(counts: dict[str, int], fail_on: str) -> int:
    if fail_on == "never":
        return 0
    return 1 if any(n and at_least(severity, fail_on) for severity, n in counts.items()) else 0


def _run(runner: _Runner, work: CheckWorkFile, stateful: bool) -> CheckResult:
    from .output import render_report

    opts = runner.options
    result = runner.result
    collected, finished = _cycle(runner, work, stateful)
    hidden = 0 if opts.show_hidden else hidden_section_count()
    if hidden:
        result.messages.append(
            f"{hidden} hidden sitemap section(s) not checked; add --show-hidden to include them"
            " (sitemap.missing_indexable is skipped meanwhile)."
        )
    if runner.links is not None and collected:
        result.messages += runner.links.messages()
    result.evaluated, result.selected = work.counts()
    result.collected = work.db.execute("SELECT COUNT(*) FROM urls").fetchone()[0]
    if stateful and not (collected and finished):
        result.status = "chunk"
        return result
    result.status = "done" if (collected and finished) else "partial"
    if result.status == "done":
        work.set("complete", True)
    result.counts = _counts(work)
    result.exit_code = _exit_code(result.counts, opts.fail_on)
    if opts.output_format == "text":
        result.report = render_report(work, runner, result)
    return result


def _sitemap_host(runner: _Runner) -> str:
    """The domain Django's sitemap view writes into ``<loc>``: the Site's with ``django.contrib.sites``.

    Without the sites framework the view uses the request's host, which is the checked host.
    """
    from django.apps import apps

    if not apps.is_installed("django.contrib.sites"):
        return runner.host
    try:
        from django.contrib.sites.models import Site

        site_id = runner.options.site_id
        site = Site.objects.get(pk=site_id) if site_id else Site.objects.get_current()
    except Exception:  # noqa: BLE001 - no current site: the request host, as RequestSite would
        return runner.host
    return site.domain or runner.host


def _cycle(runner: _Runner, work: CheckWorkFile, stateful: bool) -> tuple[bool, bool]:
    """Collect, evaluate and finish as far as the bounds allow: ``(collected, every URL done)``."""
    opts = runner.options
    sources = build_sources(
        opts.sources if opts.sources is not None else list(runner.settings.url_sources),
        urls=opts.urls, url_files=opts.url_files,
        sitemap_options={
            "host": _sitemap_host(runner), "protocol": "https" if runner.secure else "http",
            "include_hidden": opts.show_hidden,
        },
    )  # fmt: skip
    # Hidden sections not read: whether a URL is "in no sitemap" is not known.
    hidden_skipped = not opts.show_hidden and hidden_section_count() > 0
    with runner.evaluator:
        _start(runner, work, [source.name for source in sources])
        collected = _collect(runner, work, sources)
        if collected and work.get("selected_count") is None:
            work.set("selected_count", work.select_sample(opts.sample, opts.sample_per_pattern))
        runner.run.sitemaps_known = bool(work.get("sitemaps_known")) and not hidden_skipped
        handle = _output(runner, work)
        try:
            writer = FindingWriter(handle, opts.output_format, header=not int(work.get("committed_offset") or 0))
            finished = _links(runner, work, writer, collected and _evaluate(runner, work, writer))
            if collected and (finished or not stateful) and not work.get("finished"):
                _finish(runner, work, writer)
        finally:
            if handle is not None:
                handle.close()
    return collected, finished


def _links(runner: _Runner, work: CheckWorkFile, writer: FindingWriter, pages_done: bool) -> bool:
    """With ``--links``, check the link targets once every page is done; whether all work is done."""
    if runner.links is None:
        return pages_done
    if not pages_done or runner.out_of_time():
        return False
    return runner.links.check_targets(lambda: _commit(runner, work, writer, []))


def hidden_section_count() -> int:
    from ..sitemaps.discovery import sitemap_sections

    return sum(1 for section in sitemap_sections() if section.hidden)


def run_check(options: CheckOptions, *, out, progress: Callable[[str], None] = lambda message: None) -> CheckResult:
    """One bounded slice of a check cycle (see the module docstring). ``out`` receives streamed findings."""
    runner = _Runner(options, out, progress)
    runner.evaluator = make_evaluator(
        options.mode, options.fetch, base_url=options.base_url, site_id=options.site_id, language=options.language
    )
    stateful = options.state is not None
    directory = None if stateful else tempfile.mkdtemp(prefix="seo-suite-check-")
    path = Path(options.state) if stateful else Path(directory) / "check.state"
    work = CheckWorkFile(path)
    runner.work = work
    try:
        try:
            work.acquire(max(MIN_LEASE, 2 * (options.max_seconds or 0)))
        except LeaseHeld:
            runner.result.status = "busy"
            return runner.result
        try:
            result = _run(runner, work, stateful)
        except LeaseHeld:
            runner.result.status = "busy"
            return runner.result
        finally:
            work.release()
        result.seconds = time.monotonic() - runner.started
        return result
    finally:
        work.close()
        if directory is not None:
            for name in os.listdir(directory):
                os.unlink(os.path.join(directory, name))
            os.rmdir(directory)
