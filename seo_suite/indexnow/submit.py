"""Submitting without a queue: ``seo_indexnow submit`` (URLs given, or changed since a time).

:class:`Submitter` buffers URLs per host, drops what may not be submitted
(another host, the hidden folder, outside the key scope, a guarded host) and
posts a batch whenever the batch size (preference ``INDEXNOW_BATCH_SIZE``, at most
:data:`~seo_suite.indexnow.client.MAX_URLS_PER_REQUEST`) URLs are waiting, keeping
``INDEXNOW_REQUEST_PAUSE`` between POSTs and stopping with work left after
``INDEXNOW_MAX_REQUESTS`` of them. The first failure stops it: a rejected key or a request to
retry later ends the run, so a cron line never hammers an endpoint.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from django.contrib.sitemaps import Sitemap
from django.db.models import QuerySet

from ..guard import indexing_blocked
from .building import (
    PK_CHUNK,
    _hidden_config,
    chunks,
    group_by_host,
    is_submittable,
    key_location_for,
    key_scope,
    listed_urls,
    own_hosts,
)
from .client import MAX_URLS_PER_REQUEST, SubmitResult, post_urls
from .config import IndexNowConfig
from .tuning import Pacer, tuning

logger = logging.getLogger("seo_suite")


@dataclass
class SubmitReport:
    """What a run did. ``sent``: URLs in batches answered 200/202 (received, not indexed)."""

    sent: int = 0
    batches: int = 0
    dropped: int = 0
    rejected: int = 0
    failure: SubmitResult | None = None
    limit_reached: bool = False
    #: The pause before the next POST would have run past ``--max-seconds``.
    out_of_time: bool = False
    work_left: bool = False
    dry_run: bool = False
    by_host: dict[str, int] = field(default_factory=dict)

    @property
    def stopped(self) -> bool:
        """A rejected key, a failure worth retrying, the request limit or the time limit ended the run."""
        return self.failure is not None or self.limit_reached or self.out_of_time


#: URLs remembered to skip duplicates; past this only the unsent ones are kept.
SEEN_LIMIT = 100_000


class Submitter:
    """Collects URLs, filters them and posts them per host in batches of at most 10,000."""

    def __init__(
        self,
        config: IndexNowConfig,
        *,
        dry_run: bool = False,
        opener=None,
        batch_size: int | None = None,
        pacer: Pacer | None = None,
    ):
        self.config = config
        self.dry_run = dry_run
        self.opener = opener
        self.pacer = pacer if pacer is not None else Pacer(tuning())
        size = batch_size or self.pacer.settings.batch_size
        self.batch_size = max(1, min(size, MAX_URLS_PER_REQUEST))
        self.report = SubmitReport(dry_run=dry_run)
        self._hosts = own_hosts()
        self._scope = key_scope(config)
        self._hidden = _hidden_config()
        self._buffers: dict[str, list[str]] = {}
        self._seen: set[str] = set()

    def add(self, urls: Iterable[str]) -> None:
        for host, group in group_by_host(urls).items():
            kept = [url for url in group if url not in self._seen and self._allowed(url, host)]
            self.report.dropped += len(group) - len(kept)
            self._seen.update(kept)
            buffer = self._buffers.setdefault(host, [])
            buffer.extend(kept)
            while len(buffer) >= self.batch_size and not self.report.stopped:
                batch, self._buffers[host] = buffer[: self.batch_size], buffer[self.batch_size :]
                buffer = self._buffers[host]
                self._post(host, batch)
            if len(self._seen) > SEEN_LIMIT:
                # Bounded memory on a long --since walk: a URL seen long ago may be posted twice.
                self._seen = {url for waiting in self._buffers.values() for url in waiting}

    def _allowed(self, url: str, host: str) -> bool:
        return (
            host.lower() in self._hosts
            and not indexing_blocked(host=host)
            and is_submittable(url, host, scope=self._scope, hidden=self._hidden)
        )

    def flush(self) -> SubmitReport:
        for host, buffer in list(self._buffers.items()):
            for batch in chunks(buffer, self.batch_size):
                if self.report.stopped:
                    break
                self._post(host, batch)
            self._buffers[host] = []
        return self.report

    def _post(self, host: str, batch: list[str]) -> None:
        report = self.report
        if report.stopped or not batch:
            return
        if self.pacer.exhausted:
            report.limit_reached = report.work_left = True
            return
        if not self.dry_run and not self.pacer.before_request():
            report.out_of_time = report.work_left = True
            return
        report.batches += 1
        if self.dry_run:
            report.sent += len(batch)
            report.by_host[host] = report.by_host.get(host, 0) + len(batch)
            return
        scheme = batch[0].split(":", 1)[0]
        result = post_urls(
            host,
            batch,
            key_location=key_location_for(scheme, host, self.config),
            config=self.config,
            opener=self.opener,
        )
        self.pacer.after_request()
        if result.ok:
            report.sent += len(batch)
            report.by_host[host] = report.by_host.get(host, 0) + len(batch)
        elif result.rejected:
            report.rejected += len(batch)
        else:
            report.failure = result


# -- changed since ---------------------------------------------------------------------------------
def lastmod_field(sitemap: Sitemap) -> str | None:
    """The date field ``--since`` compares: the ``SeoSitemap`` lastmod field (``AUTO`` resolved)."""
    from ..sitemaps.base import SeoSitemap

    if isinstance(sitemap, SeoSitemap):
        return sitemap._seo_lastmod_field()
    value = getattr(sitemap, "lastmod_field", None)
    return value if isinstance(value, str) else None


def changed_items(sitemap: Sitemap, since: datetime, *, batch: int = PK_CHUNK) -> Iterator[list[Any]]:
    """Pages of ``items()`` changed at or after ``since``, walked by primary key (bounded memory).

    Raises ``ValueError`` when the section cannot be walked: no lastmod field, or
    ``items()`` is not a plain queryset.
    """
    name = lastmod_field(sitemap)
    if not name:
        raise ValueError("the section has no lastmod field")
    items = sitemap.items()
    if not isinstance(items, QuerySet) or items.query.is_sliced or items.query.combinator:
        raise ValueError("items() is not a plain queryset")
    changed = items.filter(**{f"{name}__gte": since}).order_by("pk")
    last = None
    while True:
        page = list((changed if last is None else changed.filter(pk__gt=last))[:batch])
        if not page:
            return
        yield page
        last = page[-1].pk


def submit_changed(
    sections: dict[str, Sitemap], since: datetime, site, submitter: Submitter, *, deadline: float | None = None
) -> list[str]:
    """Add the listed URLs of every item changed since ``since``; returns the sections that were skipped."""
    skipped = []
    for name, sitemap in sections.items():
        try:
            pages = changed_items(sitemap, since)
            for page in pages:
                submitter.add(url for _item, url in listed_urls(sitemap, page, site))
                if submitter.report.stopped:
                    return skipped
                if deadline is not None and time.monotonic() >= deadline:
                    submitter.report.work_left = True
                    return skipped
        except ValueError as exc:
            skipped.append(f"{name}: {exc}")
        except Exception:  # noqa: BLE001 - one broken section must not stop the others
            logger.exception("seo_suite: IndexNow could not walk sitemap section %r", name)
            skipped.append(f"{name}: failed (see the log)")
    return skipped
