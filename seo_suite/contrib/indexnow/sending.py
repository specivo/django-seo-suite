"""Send the IndexNow queue: claim a batch of due rows, build their URLs, post them per host.

One batch (:func:`send_batch`):

1. Read up to :data:`BATCH_ROWS` due, unclaimed keys in key order; claim them with
   one ``UPDATE`` over that key range (the same filter again), then read the rows
   back by the claim token. Two runs at once claim disjoint rows; a crashed run's
   claims expire after :data:`CLAIM_SECONDS`. No ``select_for_update``.
2. Build the URLs: section rows through the public sitemap (hidden sections,
   drafts and noindex items give none); URL rows as stored. Every URL must be on
   an own host, outside the hidden folder, inside the key's folder, and its host
   not under the indexing guard; the rest are dropped.
3. One POST per host and 10,000 URLs. 200/202: rows deleted. 400/422: logged,
   rows deleted. 403 (key not valid): logged, claims released, run stops. 429, 5xx,
   a redirect, a timeout or no answer: ``attempts + 1``, retry after
   ``Retry-After`` (at least 10 minutes for 429) or ``2 ** attempts`` minutes (at
   most 24 h); the run stops. After :data:`MAX_ATTEMPTS` failures a row is dropped
   with a warning.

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

from django.db import router, transaction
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

from .models import PendingUrl

logger = logging.getLogger("seo_suite")

#: Rows claimed and sent per batch.
BATCH_ROWS = 10_000
#: Seconds a claim holds; a run killed mid-batch frees its rows after this.
CLAIM_SECONDS = 300
#: Failed attempts after which a row is dropped.
MAX_ATTEMPTS = 10
#: Keys per ``DELETE`` / ``UPDATE ... WHERE pk IN``.
WRITE_CHUNK = 500
#: Shortest wait after a 429 (Bing: wait at least 10 minutes before resubmitting a URL).
MIN_WAIT_AFTER_429 = 600
MAX_WAIT = 24 * 3600


class Outcome(enum.Enum):
    NOTHING = "nothing"
    SENT = "sent"
    BACKED_OFF = "backed_off"
    KEY_REJECTED = "key_rejected"
    NOT_CONFIGURED = "not_configured"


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
        #: Rows queued more than MAX_AGE_DAYS ago: dropped unsent (the purge may not have run).
        cutoff = timezone.now() - timedelta(days=config.max_age_days)
        self.expired = {row.pk for row in rows if row.queued_at < cutoff}
        rows = [row for row in rows if row.pk not in self.expired]
        self.empty |= self.expired
        urls = self._row_urls(rows)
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

    @staticmethod
    def _row_urls(rows: list[PendingUrl]) -> dict[int, list[str]]:
        urls: dict[int, list[str]] = {row.pk: [row.url] for row in rows if row.url}
        groups: dict[tuple[str, object], list[PendingUrl]] = defaultdict(list)
        for row in rows:
            if not row.url and row.section:
                groups[(row.section, row.site_id)].append(row)
        sections = public_sections() if groups else {}
        for (section, site_id), members in groups.items():
            sitemap, site = sections.get(section), default_site(site_id)
            if sitemap is None or site is None:
                continue  # hidden, removed or no host: nothing is sent
            pks = {row.object_pk: row.pk for row in members}
            items = items_by_pk(sitemap, list(pks))
            for item, url in listed_urls(sitemap, items, site):
                row_pk = pks.get(str(item.pk))
                if row_pk is not None:
                    urls.setdefault(row_pk, []).append(url)
        return urls

    def requests(self):
        """``(host, urls, row pks)`` per POST, 10,000 URLs at most, each URL once."""
        for host, pairs in self.by_host.items():
            unique: dict[str, set[int]] = {}
            for url, pk in pairs:
                unique.setdefault(url, set()).add(pk)
            for urls in chunks(list(unique), MAX_URLS_PER_REQUEST):
                yield host, urls, set().union(*(unique[url] for url in urls))


# -- one batch --------------------------------------------------------------------------------------
def _claim(now) -> tuple[str, list[PendingUrl]]:
    keys = list(PendingUrl.objects.filter(_due(now)).order_by("pk").values_list("pk", flat=True)[:BATCH_ROWS])
    if not keys:
        return "", []
    window = PendingUrl.objects.filter(pk__gte=keys[0], pk__lte=keys[-1])
    token = secrets.token_hex(16)
    window.filter(_due(now)).update(claim_token=token, claimed_until=now + timedelta(seconds=CLAIM_SECONDS))
    return token, list(window.filter(claim_token=token).order_by("pk"))


def _peek(now) -> list[PendingUrl]:
    return list(PendingUrl.objects.filter(_due(now)).order_by("pk")[:BATCH_ROWS])


@dataclass
class _Results:
    done: set
    failed: set
    untouched: set
    retry_after: float | None = None
    status: int | None = None


def _post_all(batch: _Batch, report: SendReport, *, opener) -> _Results:
    results = _Results(done=set(batch.empty), failed=set(), untouched=set())
    for host, urls, pks in batch.requests():
        if report.outcome in (Outcome.BACKED_OFF, Outcome.KEY_REJECTED):
            results.untouched |= pks
            continue
        scheme = urls[0].split(":", 1)[0]
        location = key_location_for(scheme, host, batch.config)
        result = post_urls(host, urls, key_location=location, config=batch.config, opener=opener)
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


def _apply(token: str, results: _Results, report: SendReport, now) -> None:
    claimed = PendingUrl.objects.filter(claim_token=token)
    failed = results.failed
    release = results.untouched - failed
    done = results.done - failed - release
    for keys in chunks(sorted(done), WRITE_CHUNK):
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


def send_batch(
    *, config: IndexNowConfig | None = None, dry_run: bool = False, opener=None, timeout=None, report=None
) -> SendReport:
    """Claim, build and post one batch of due rows. ``report`` accumulates over several calls."""
    report = report if report is not None else SendReport(dry_run=dry_run)
    config = config if config is not None else indexnow_config()
    if not config.enabled:
        report.outcome = Outcome.NOT_CONFIGURED
        return report
    if timeout is not None:
        config = dataclasses.replace(config, timeout=min(config.timeout, timeout))
    now = timezone.now()
    if dry_run:
        rows = _peek(now)
        batch = _Batch(rows, config)
        report.batches += 1 if rows else 0
        report.urls_sent += sum(len(urls) for _host, urls, _pks in batch.requests())
        report.urls_dropped += batch.dropped
        report.outcome = Outcome.SENT if rows else Outcome.NOTHING
        return report
    token, rows = _claim(now)
    if not rows:
        report.outcome = Outcome.NOTHING
        return report
    report.batches += 1
    report.outcome = Outcome.SENT
    try:
        batch = _Batch(rows, config)
        report.urls_dropped += batch.dropped
        report.rows_expired += len(batch.expired)
        results = _post_all(batch, report, opener=opener)
    except Exception:
        # Building failed (a broken section, a database error): free the rows for the next run.
        PendingUrl.objects.filter(claim_token=token).update(claim_token=None, claimed_until=None)
        raise
    _apply(token, results, report, now)
    return report


# -- the run ---------------------------------------------------------------------------------------
def drop_expired(config: IndexNowConfig, *, max_seconds: float = 1.0) -> int:
    """Delete rows queued more than ``MAX_AGE_DAYS`` ago (batched; outside a transaction only)."""
    from seo_suite.maintenance import delete_in_batches

    cutoff = timezone.now() - timedelta(days=config.max_age_days)
    alias = router.db_for_write(PendingUrl)
    if transaction.get_connection(alias).in_atomic_block:
        return 0
    return delete_in_batches(PendingUrl.objects.filter(queued_at__lt=cutoff), max_seconds=max_seconds).deleted


def send(*, max_seconds: float | None = 60, dry_run: bool = False, opener=None, timeout=None) -> SendReport:
    """Send batches until nothing is due, a batch backs off or fails, or ``max_seconds`` is used up."""
    report = SendReport(dry_run=dry_run)
    config = indexnow_config()
    if not config.enabled:
        report.outcome = Outcome.NOT_CONFIGURED
        return report
    started = time.monotonic()
    if not dry_run:
        report.rows_expired = drop_expired(config)
    while True:
        send_batch(config=config, dry_run=dry_run, opener=opener, timeout=timeout, report=report)
        if report.outcome is not Outcome.SENT or dry_run:
            break
        if max_seconds is not None and time.monotonic() - started >= max_seconds:
            report.work_left = due_rows().exists()
            break
    if dry_run and report.outcome is Outcome.SENT:
        report.work_left = due_rows().count() > BATCH_ROWS
    return report
