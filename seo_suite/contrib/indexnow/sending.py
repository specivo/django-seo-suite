"""Send the IndexNow queue: claim a batch of due rows, build their URLs, post them per host.

One batch (:func:`send_batch`):

1. Read up to the batch size (preference ``INDEXNOW_BATCH_SIZE``, at most
   :data:`BATCH_ROWS`) due, unclaimed keys in key order; claim them with
   one ``UPDATE`` over that key range (the same filter again), then read the rows
   back by the claim token. Two runs at once claim disjoint rows; a crashed run's
   claims expire after :data:`CLAIM_SECONDS`. No ``select_for_update``.
2. Build the URLs: section rows through the public sitemap (hidden sections,
   drafts and noindex items give none); URL rows as stored. Every URL must be on
   an own host, outside the hidden folder, inside the key's folder, and its host
   not under the indexing guard; the rest are dropped.
3. One POST per host and batch size (at most 10,000 URLs), ``INDEXNOW_REQUEST_PAUSE``
   seconds apart; after ``INDEXNOW_MAX_REQUESTS`` POSTs (0: no limit) the run stops
   with work left (``REQUEST_LIMIT``, exit 2). 200/202: rows deleted. 400/422: logged,
   rows deleted. 403 (key not valid): logged, claims released, run stops. 429, 5xx,
   a redirect, a timeout or no answer: ``attempts + 1``, retry after
   ``Retry-After`` (at least 10 minutes for 429) or ``2 ** attempts`` minutes (at
   most 24 h); the run stops. After :data:`MAX_ATTEMPTS` failures a row is dropped
   with a warning. Rows of a section whose lookup fails (a database error, a
   broken ``items()``) back off the same way, so one bad row never blocks the queue.
4. Before each POST the claim must still hold for the request's timeout and a
   margin; if not, the rest of the batch is released and the run stops
   (``OUT_OF_TIME``), so an overlapping run never sends the same rows.

Never inside a transaction: :func:`send_batch` raises ``RuntimeError`` when one
is open on any database (the claims would be invisible to other runs, and the
POST would hold the transaction open).

:func:`send` repeats batches until nothing is due, a batch backs off, or
``max_seconds`` is used up, after dropping rows older than ``MAX_AGE_DAYS``.
"""

from __future__ import annotations

import dataclasses
import enum
import logging
import secrets
import time
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta

from django.db import connections, router, transaction
from django.db.models import F, Q
from django.utils import timezone

from seo_suite.guard import indexing_blocked
from seo_suite.indexnow.building import (
    _hidden_config,
    chunks,
    default_site,
    is_submittable,
    items_by_pk,
    key_location_for,
    key_scope,
    listed_urls,
    own_hosts,
    public_sections,
)
from seo_suite.indexnow.client import MAX_URLS_PER_REQUEST, post_urls
from seo_suite.indexnow.config import IndexNowConfig, indexnow_config
from seo_suite.indexnow.tuning import Pacer, tuning

from .models import PendingUrl

logger = logging.getLogger("seo_suite")

#: Most rows claimed per batch (the batch size preference is at most this).
BATCH_ROWS = MAX_URLS_PER_REQUEST
#: Seconds a claim holds; a run killed mid-batch frees its rows after this.
CLAIM_SECONDS = 300
#: Failed attempts after which a row is dropped.
MAX_ATTEMPTS = 10
#: Keys per ``DELETE`` / ``UPDATE ... WHERE pk IN``.
WRITE_CHUNK = 500
#: Shortest wait after a 429 (Bing: wait at least 10 minutes before resubmitting a URL).
MIN_WAIT_AFTER_429 = 600
MAX_WAIT = 24 * 3600
#: Seconds of claim left (besides the request timeout) a POST needs to start.
CLAIM_MARGIN = 15


class Outcome(enum.Enum):
    NOTHING = "nothing"
    SENT = "sent"
    BACKED_OFF = "backed_off"
    KEY_REJECTED = "key_rejected"
    NOT_CONFIGURED = "not_configured"
    OUT_OF_TIME = "out_of_time"
    REQUEST_LIMIT = "request_limit"


@dataclass
class SendReport:
    """What :func:`send` or :func:`send_batch` did. ``urls_sent``: answered 200/202 (received, not indexed)."""

    outcome: Outcome = Outcome.NOTHING
    batches: int = 0
    requests: int = 0
    urls_sent: int = 0
    rows_done: int = 0
    urls_dropped: int = 0
    urls_rejected: int = 0
    rows_given_up: int = 0
    rows_expired: int = 0
    retry_at: datetime | None = None
    work_left: bool = False
    dry_run: bool = False
    #: The run's request count and pause (shared by the batches of one ``send()``).
    pacer: Pacer | None = dataclasses.field(default=None, repr=False, compare=False)

    @property
    def exit_code(self) -> int:
        if self.outcome in (Outcome.NOT_CONFIGURED, Outcome.KEY_REJECTED):
            return 1
        return 2 if self.work_left else 0


def _due(now) -> Q:
    return Q(next_attempt_at__lte=now) & (Q(claimed_until__isnull=True) | Q(claimed_until__lt=now))


def due_rows():
    return PendingUrl.objects.filter(_due(timezone.now()))


# -- building -------------------------------------------------------------------------------------
class _Batch:
    """The URLs of a set of claimed rows, filtered, by host."""

    def __init__(self, rows: list[PendingUrl], config: IndexNowConfig):
        self.config = config
        self.hosts = own_hosts()
        self.scope = key_scope(config)
        self.hidden = _hidden_config()
        self.dropped = 0
        #: host -> [(url, row pk)]
        self.by_host: dict[str, list[tuple[str, int]]] = defaultdict(list)
        self.empty: set[int] = set()
        #: Rows whose section lookup failed: backed off like a failed POST.
        self.failed: set[int] = set()
        #: Rows queued more than MAX_AGE_DAYS ago: dropped unsent (the purge may not have run).
        cutoff = timezone.now() - timedelta(days=config.max_age_days)
        self.expired = {row.pk for row in rows if row.queued_at < cutoff}
        rows = [row for row in rows if row.pk not in self.expired]
        urls = self._row_urls(rows)
        rows = [row for row in rows if row.pk not in self.failed]
        for row in rows:
            kept = [url for url in urls.get(row.pk, []) if self._allowed(url)]
            self.dropped += len(urls.get(row.pk, [])) - len(kept)
            if not kept:
                self.empty.add(row.pk)
            for url in kept:
                self.by_host[url.split("/", 3)[2]].append((url, row.pk))

    def _allowed(self, url: str) -> bool:
        host = url.split("/", 3)[2] if url.count("/") >= 2 else ""
        return (
            host.lower() in self.hosts
            and not indexing_blocked(host=host)
            and is_submittable(url, host, scope=self.scope, hidden=self.hidden)
        )

    def _row_urls(self, rows: list[PendingUrl]) -> dict[int, list[str]]:
        urls: dict[int, list[str]] = {row.pk: [row.url] for row in rows if row.url}
        groups: dict[tuple[str, object], list[PendingUrl]] = defaultdict(list)
        for row in rows:
            if not row.url and row.section:
                groups[(row.section, row.site_id)].append(row)
        sections = public_sections() if groups else {}
        for (section, site_id), members in groups.items():
            try:
                self._section_urls(sections.get(section), default_site(site_id), members, urls)
            except Exception:  # noqa: BLE001 - one broken section must not block the queue
                logger.exception("seo_suite: IndexNow could not build the URLs of section %r; retried later", section)
                self.failed.update(row.pk for row in members)
        return urls

    @staticmethod
    def _section_urls(sitemap, site, members: list[PendingUrl], urls: dict[int, list[str]]) -> None:
        if sitemap is None or site is None:
            return  # hidden, removed or no host: nothing is sent
        pks = {row.object_pk: row.pk for row in members}
        items = items_by_pk(sitemap, list(pks))
        for item, url in listed_urls(sitemap, items, site):
            row_pk = pks.get(str(item.pk))
            if row_pk is not None:
                urls.setdefault(row_pk, []).append(url)

    def requests(self, batch_size: int = MAX_URLS_PER_REQUEST):
        """``(host, urls, row pks)`` per POST, ``batch_size`` URLs at most, each URL once."""
        for host, pairs in self.by_host.items():
            unique: dict[str, set[int]] = {}
            for url, pk in pairs:
                unique.setdefault(url, set()).add(pk)
            for urls in chunks(list(unique), max(1, min(batch_size, MAX_URLS_PER_REQUEST))):
                yield host, urls, set().union(*(unique[url] for url in urls))


# -- one batch --------------------------------------------------------------------------------------
def _claim(now, limit: int = BATCH_ROWS) -> tuple[str, list[PendingUrl]]:
    keys = list(PendingUrl.objects.filter(_due(now)).order_by("pk").values_list("pk", flat=True)[:limit])
    if not keys:
        return "", []
    window = PendingUrl.objects.filter(pk__gte=keys[0], pk__lte=keys[-1])
    token = secrets.token_hex(16)
    window.filter(_due(now)).update(claim_token=token, claimed_until=now + timedelta(seconds=CLAIM_SECONDS))
    return token, list(window.filter(claim_token=token).order_by("pk"))


def _peek(now, limit: int = BATCH_ROWS) -> list[PendingUrl]:
    return list(PendingUrl.objects.filter(_due(now)).order_by("pk")[:limit])


@dataclass
class _Results:
    done: set
    failed: set
    untouched: set
    retry_after: float | None = None
    status: int | None = None


_STOPPED = (Outcome.BACKED_OFF, Outcome.KEY_REJECTED, Outcome.OUT_OF_TIME, Outcome.REQUEST_LIMIT)


def _may_post(batch: _Batch, report: SendReport, pacer: Pacer, claim_ends: float | None) -> bool:
    """Wait the pause, then say whether the next POST may start (else set the outcome)."""
    if report.outcome in _STOPPED:
        return False
    if pacer.exhausted:
        report.outcome = Outcome.REQUEST_LIMIT
        report.work_left = True
        return False
    latest = None if claim_ends is None else claim_ends - batch.config.timeout - CLAIM_MARGIN
    if not pacer.before_request(deadline=latest) or (latest is not None and time.monotonic() > latest):
        report.outcome = Outcome.OUT_OF_TIME
        report.work_left = True
        logger.warning("seo_suite: IndexNow batch took too long; the rest is left for the next run")
        return False
    return True


def _post_all(
    batch: _Batch, report: SendReport, *, opener, claim_ends: float | None = None, pacer: Pacer | None = None
) -> _Results:
    """POST every request of ``batch``; ``claim_ends`` (monotonic) stops it before the claim runs out."""
    pacer = pacer if pacer is not None else Pacer(tuning())
    results = _Results(done=set(batch.empty), failed=set(batch.failed), untouched=set())
    for host, urls, pks in batch.requests(pacer.settings.batch_size):
        if not _may_post(batch, report, pacer, claim_ends):
            results.untouched |= pks
            continue
        scheme = urls[0].split(":", 1)[0]
        location = key_location_for(scheme, host, batch.config)
        result = post_urls(host, urls, key_location=location, config=batch.config, opener=opener)
        pacer.after_request()
        report.requests += 1
        if result.ok:
            report.urls_sent += len(urls)
            results.done |= pks
        elif result.rejected:
            report.urls_rejected += len(urls)
            results.done |= pks
            logger.error(
                "seo_suite: IndexNow refused %d URL(s) for %s (HTTP %s); dropped", len(urls), host, result.status
            )
        elif result.key_rejected:
            report.outcome = Outcome.KEY_REJECTED
            results.untouched |= pks
            logger.error(
                "seo_suite: IndexNow says the key is not valid for %s (HTTP 403): is /<KEY>.txt served there? "
                "Sending stopped; the queue is kept.",
                host,
            )
        else:
            report.outcome = Outcome.BACKED_OFF
            results.failed |= pks
            results.retry_after, results.status = result.retry_after, result.status
    return results


def _wait(attempts: int, results: _Results) -> float:
    wait = results.retry_after if results.retry_after is not None else 60.0 * 2**attempts
    if results.status == 429:
        wait = max(wait, MIN_WAIT_AFTER_429)
    return min(max(wait, 60.0), MAX_WAIT)


def _apply(token: str, results: _Results, report: SendReport, now, expired=frozenset()) -> None:
    claimed = PendingUrl.objects.filter(claim_token=token)
    failed = results.failed
    release = results.untouched - failed
    done = results.done - failed - release
    for keys in chunks(sorted(expired), WRITE_CHUNK):
        report.rows_expired += claimed.filter(pk__in=keys).delete()[0]
    for keys in chunks(sorted(done - expired), WRITE_CHUNK):
        report.rows_done += claimed.filter(pk__in=keys).delete()[0]
    for keys in chunks(sorted(release), WRITE_CHUNK):
        claimed.filter(pk__in=keys).update(claim_token=None, claimed_until=None)
    if failed:
        _back_off(claimed, failed, results, report, now)


def _back_off(claimed, failed: set, results: _Results, report: SendReport, now) -> None:
    by_attempts: dict[int, list[int]] = defaultdict(list)
    for keys in chunks(sorted(failed), WRITE_CHUNK):
        for pk, attempts in claimed.filter(pk__in=keys).values_list("pk", "attempts"):
            by_attempts[attempts + 1].append(pk)
    for attempts, keys in by_attempts.items():
        for chunk in chunks(sorted(keys), WRITE_CHUNK):
            rows = claimed.filter(pk__in=chunk)
            if attempts >= MAX_ATTEMPTS:
                report.rows_given_up += rows.delete()[0]
                continue
            retry_at = now + timedelta(seconds=_wait(attempts, results))
            rows.update(attempts=F("attempts") + 1, next_attempt_at=retry_at, claim_token=None, claimed_until=None)
            report.retry_at = min(filter(None, (report.retry_at, retry_at)))
    if report.rows_given_up:
        logger.warning(
            "seo_suite: IndexNow gave up on %d queued change(s) after %d attempts", report.rows_given_up, MAX_ATTEMPTS
        )


def in_transaction() -> bool:
    """Whether a transaction is open on any database (a test case's own transaction does not count)."""
    for connection in connections.all(initialized_only=True):
        if any(not getattr(block, "_from_testcase", False) for block in connection.atomic_blocks):
            return True
    return False


def with_timeout(config: IndexNowConfig, timeout: float | None) -> IndexNowConfig:
    """``config`` with its request timeout lowered to ``timeout`` (``None``: unchanged)."""
    return config if timeout is None else dataclasses.replace(config, timeout=min(config.timeout, timeout))


def send_batch(
    *,
    config: IndexNowConfig | None = None,
    dry_run: bool = False,
    opener=None,
    report=None,
    rows: int | None = None,
) -> SendReport:
    """Claim, build and post one batch of at most ``rows`` due rows. ``report`` accumulates over calls.

    ``rows`` defaults to the batch size preference; ``report.pacer`` carries the pause and
    the request count across the batches of one run. Raises ``RuntimeError`` inside a
    transaction (see the module docstring).
    """
    if in_transaction():
        raise RuntimeError("IndexNow: send_batch() must not run inside a transaction")
    report = report if report is not None else SendReport(dry_run=dry_run)
    if report.pacer is None:
        report.pacer = Pacer(tuning())
    pacer = report.pacer
    rows_limit = max(1, min(rows if rows is not None else pacer.settings.batch_size, BATCH_ROWS))
    config = config if config is not None else indexnow_config()
    if not config.enabled:
        report.outcome = Outcome.NOT_CONFIGURED
        return report
    now = timezone.now()
    if dry_run:
        rows = _peek(now, rows_limit)
        batch = _Batch(rows, config)
        report.batches += 1 if rows else 0
        report.urls_sent += sum(len(urls) for _host, urls, _pks in batch.requests(pacer.settings.batch_size))
        report.urls_dropped += batch.dropped
        report.outcome = Outcome.SENT if rows else Outcome.NOTHING
        return report
    claim_ends = time.monotonic() + CLAIM_SECONDS
    token, rows = _claim(now, rows_limit)
    if not rows:
        report.outcome = Outcome.NOTHING
        return report
    report.batches += 1
    report.outcome = Outcome.SENT
    try:
        batch = _Batch(rows, config)
        report.urls_dropped += batch.dropped
        results = _post_all(batch, report, opener=opener, claim_ends=claim_ends, pacer=pacer)
    except Exception:
        # Not one section but the batch failed (e.g. the database): count an attempt, so a
        # row that always fails is dropped after MAX_ATTEMPTS instead of blocking the queue.
        _fail_all(token, report, now)
        raise
    _apply(token, results, report, now, expired=batch.expired)
    return report


def _fail_all(token: str, report: SendReport, now) -> None:
    claimed = PendingUrl.objects.filter(claim_token=token)
    try:
        _back_off(claimed, set(claimed.values_list("pk", flat=True)), _Results(set(), set(), set()), report, now)
    except Exception:  # noqa: BLE001 - the claims expire on their own
        logger.exception("seo_suite: IndexNow could not release its claimed rows")


# -- the run ---------------------------------------------------------------------------------------
def drop_expired(config: IndexNowConfig, *, max_seconds: float = 1.0) -> int:
    """Delete rows queued more than ``MAX_AGE_DAYS`` ago (batched; outside a transaction only)."""
    from seo_suite.maintenance import delete_in_batches

    cutoff = timezone.now() - timedelta(days=config.max_age_days)
    alias = router.db_for_write(PendingUrl)
    if transaction.get_connection(alias).in_atomic_block:
        return 0
    return delete_in_batches(PendingUrl.objects.filter(queued_at__lt=cutoff), max_seconds=max_seconds).deleted


def _run_ends(report: SendReport, pacer: Pacer) -> bool:
    """After a sent batch: whether ``--max-seconds`` or the request limit ends the run (sets ``work_left``)."""
    out_of_time = pacer.deadline is not None and time.monotonic() >= pacer.deadline
    if not (out_of_time or pacer.exhausted):
        return False
    report.work_left = due_rows().exists()
    if not out_of_time and report.work_left:  # the last allowed request emptied the queue: just SENT
        report.outcome = Outcome.REQUEST_LIMIT
    return True


def send(*, max_seconds: float | None = 60, dry_run: bool = False, opener=None, timeout=None) -> SendReport:
    """Send batches until nothing is due, a batch backs off or fails, or ``max_seconds`` is used up."""
    report = SendReport(dry_run=dry_run)
    config = with_timeout(indexnow_config(), timeout)
    if not config.enabled:
        report.outcome = Outcome.NOT_CONFIGURED
        return report
    started = time.monotonic()
    pacer = report.pacer = Pacer(tuning())
    pacer.deadline = None if max_seconds is None else started + max_seconds
    if not dry_run:
        report.rows_expired = drop_expired(config)
    while True:
        send_batch(config=config, dry_run=dry_run, opener=opener, report=report)
        if report.outcome is not Outcome.SENT or dry_run or _run_ends(report, pacer):
            break
    if dry_run and report.outcome is Outcome.SENT:
        report.work_left = due_rows().count() > pacer.settings.batch_size
    return report
