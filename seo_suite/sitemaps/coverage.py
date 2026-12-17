"""Which URLs every section lists or leaves out, and why: the engine of ``seo_sitemap coverage``.

Internal (``seo_check`` may reuse it). :func:`coverage` reads each section's
``items()`` in keyset chunks of :data:`~.inspection.CHUNK_SIZE`, runs the
sitemap's own rules on each chunk (one batched provider ``prefetch`` per
chunk, as a page does) and counts URL candidates per section, per reason and
per first path segment, keeping a few example paths per reason. Memory does
not grow with the number of items: counts, a bounded number of segments and
examples, one chunk at a time. ``on_url`` receives every candidate as it is
read, so a caller can stream them.

Read-only: call it inside :func:`seo_suite.sitemaps.inspection.read_only`.
"""

from __future__ import annotations

import logging
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from urllib.parse import unquote

from django.utils import timezone

from ..guard import indexing_blocked
from ..robots import is_noindex
from .base import SeoSitemap
from .facts import is_future, location_path, robots_txt_blocked, robots_txt_groups
from .inspection import CHUNK_SIZE, ReadOnlyViolation, Redactor, Scope, Target, same_path, section_items, sections, walk

logger = logging.getLogger("seo_suite")

#: Version of :meth:`CoverageReport.as_dict` (``--format json``) and of the JSON Lines records.
SCHEMA_VERSION = 1
#: Reasons in the order the sitemap applies them; ``listed`` first.
LISTED = "listed"
#: Warnings counted on listed URLs.
WARNINGS = ("listed_noindex", "canonical_elsewhere", "robots_txt_blocked", "future_lastmod")
#: First path segments kept per reason; the rest are counted under ``"(other)"``.
MAX_SEGMENTS = 50
OTHER = "(other)"


@dataclass
class SectionCoverage:
    """Counts for one section."""

    name: str
    hidden: bool = False
    kind: str = "seo"
    items: int = 0
    urls: int = 0
    reasons: Counter = field(default_factory=Counter)
    warnings: Counter = field(default_factory=Counter)
    segments: dict = field(default_factory=dict)  # reason -> Counter(first segment)
    examples: dict = field(default_factory=dict)  # reason or warning -> [paths]
    complete: bool = False
    error: str | None = None

    def as_dict(self) -> dict:
        return {
            "name": self.name,
            "hidden": self.hidden,
            "kind": self.kind,
            "items": self.items,
            "urls": self.urls,
            "reasons": dict(self.reasons),
            "warnings": dict(self.warnings),
            "segments": {reason: dict(counter.most_common()) for reason, counter in self.segments.items()},
            "examples": self.examples,
            "complete": self.complete,
            "error": self.error,
        }


@dataclass
class CoverageReport:
    """Counts for every section searched, and whether the run read everything."""

    domain: str
    site_id: object
    guarded: bool = False
    sections: list[SectionCoverage] = field(default_factory=list)
    hidden_skipped: int = 0
    stopped: str | None = None  # "max_seconds" or "limit"
    elapsed: float = 0.0

    @property
    def complete(self) -> bool:
        return self.stopped is None and all(section.complete or section.error for section in self.sections)

    def totals(self) -> tuple[Counter, Counter, int, int]:
        """``(reasons, warnings, items, urls)`` over every section."""
        reasons, warnings = Counter(), Counter()
        items = urls = 0
        for section in self.sections:
            reasons.update(section.reasons)
            warnings.update(section.warnings)
            items += section.items
            urls += section.urls
        return reasons, warnings, items, urls

    def as_dict(self) -> dict:
        reasons, warnings, items, urls = self.totals()
        return {
            "schema": SCHEMA_VERSION,
            "domain": self.domain,
            "site_id": self.site_id,
            "guarded": self.guarded,
            "complete": self.complete,
            "stopped": self.stopped,
            "hidden_skipped": self.hidden_skipped,
            "elapsed": round(self.elapsed, 3),
            "totals": {"items": items, "urls": urls, "reasons": dict(reasons), "warnings": dict(warnings)},
            "sections": [section.as_dict() for section in self.sections],
        }


def first_segment(path: str | None) -> str:
    """``/blog/2024/x/`` -> ``/blog/``; the root and paths without a segment -> ``/``."""
    if not path:
        return "(none)"
    head = path.split("?", 1)[0].lstrip("/").split("/", 1)
    return f"/{head[0]}/" if head[0] and len(head) > 1 else "/"


class _Counter:
    """Adds one candidate to a :class:`SectionCoverage` and builds its stream record."""

    def __init__(self, sitemap, section: SectionCoverage, target: Target, examples: int, redact: Redactor):
        self.sitemap = sitemap
        self.section = section
        self.target = target
        self.examples = examples
        self.redact = redact
        self.now = timezone.now()
        self.robots_groups = robots_txt_groups(target.site_id)

    def _example(self, key: str, path) -> None:
        kept = self.section.examples.setdefault(key, [])
        if len(kept) < self.examples and path is not None:
            kept.append(self.redact(path))

    def _segment(self, reason: str, path) -> None:
        counter = self.section.segments.setdefault(reason, Counter())
        segment = self.redact(first_segment(path))
        counter[segment if segment in counter or len(counter) < MAX_SEGMENTS else OTHER] += 1

    def add(self, entry) -> dict:
        reason = entry.excluded.value if entry.excluded is not None else LISTED
        self.section.urls += 1
        self.section.reasons[reason] += 1
        self._segment(reason, entry.path)
        self._example(reason, entry.path)
        warnings = self._warnings(entry) if entry.excluded is None else []
        for warning in warnings:
            self.section.warnings[warning] += 1
            self._example(warning, entry.path)
        return {
            "section": self.section.name,
            "path": self.redact(entry.path),
            "language": entry.lang,
            "status": reason,
            "warnings": warnings,
        }

    def _warnings(self, entry) -> list[str]:
        metadata = entry.metadata
        found = []
        if metadata is not None and is_noindex(metadata.robots):
            found.append("listed_noindex")
        loc = location_path(metadata.canonical_url if metadata is not None else None, self.target.domain, entry.path)
        if loc is not None and entry.path is not None and not same_path(loc, unquote(entry.path)):
            found.append("canonical_elsewhere")
        if loc is not None and self.robots_groups is not None and self._blocked(loc):
            found.append("robots_txt_blocked")
        if self._future(entry):
            found.append("future_lastmod")
        return found

    def _blocked(self, loc: str) -> bool:
        from django.utils.encoding import iri_to_uri

        return bool(robots_txt_blocked(self.target.site_id, iri_to_uri(loc), self.robots_groups))

    def _future(self, entry) -> bool:
        try:
            value = self.sitemap._get("lastmod", entry.django_item)
        except Exception:  # noqa: BLE001 - the page would fail on it too; not a coverage warning
            return False
        return is_future(value, self.now)


@dataclass
class _Budget:
    """``limit`` items over the run and a deadline, checked before each chunk is used."""

    deadline: float | None
    limit: int | None
    read: int = 0

    def spent(self) -> str | None:
        if self.limit is not None and self.read >= self.limit:
            return "limit"
        if self.deadline is not None and time.monotonic() >= self.deadline:
            return "max_seconds"
        return None

    def size(self) -> int:
        """The next chunk's size: never past ``limit``; one item (to see whether any is left) once spent."""
        if self.spent():
            return 1
        return CHUNK_SIZE if self.limit is None else min(CHUNK_SIZE, self.limit - self.read)


def _plain_section(sitemap, section: SectionCoverage, budget: _Budget, on_url) -> str | None:
    """A plain Django ``Sitemap``: every item is listed; nothing is resolved."""
    section.kind = "django"
    for chunk in walk(sitemap.items(), budget.size):
        stopped = budget.spent()
        if stopped:
            return stopped
        section.items += len(chunk)
        section.urls += len(chunk)
        section.reasons[LISTED] += len(chunk)
        budget.read += len(chunk)
        if on_url is not None:
            for _item in chunk:
                on_url({"section": section.name, "path": None, "language": None, "status": LISTED, "warnings": []})
    section.complete = True
    return None


def _seo_section(sitemap, counter: _Counter, budget: _Budget, on_url) -> str | None:
    section = counter.section
    for chunk in walk(section_items(sitemap), budget.size):
        stopped = budget.spent()
        if stopped:
            return stopped
        inspected = sitemap._seo_inspect(chunk, counter.target.site, with_urls=False)
        if inspected is None:  # guarded meanwhile
            return None
        section.items += len(chunk)
        budget.read += len(chunk)
        for entry in inspected[0]:
            record = counter.add(entry)
            if on_url is not None:
                on_url(record)
    section.complete = True
    return None


def _count_section(name, sitemap, section, context) -> str | None:
    target, examples, redact, budget, on_url = context
    try:
        if isinstance(sitemap, SeoSitemap):
            return _seo_section(sitemap, _Counter(sitemap, section, target, examples, redact), budget, on_url)
        return _plain_section(sitemap, section, budget, on_url)
    except ReadOnlyViolation:
        raise
    except Exception as exc:
        logger.exception("seo_suite: coverage of section %r failed", name)
        section.error = redact(f"{type(exc).__name__}: {exc}")
        return None


def coverage(
    target: Target,
    scope: Scope = Scope(),  # noqa: B008 - frozen
    *,
    examples: int = 3,
    on_url: Callable[[dict], None] | None = None,
    on_section: Callable[[SectionCoverage], None] | None = None,
) -> CoverageReport:
    """Count every section's URLs by status. ``target`` gives the site and domain (its path is unused).

    ``scope.limit`` (items read over the whole run) and ``scope.max_seconds`` stop
    the walk before the next chunk; :attr:`CoverageReport.stopped` says which.
    ``on_url`` gets each URL's record as it is counted, ``on_section`` each
    section when it is done (progress).
    """
    started = time.monotonic()
    redact = Redactor(show_hidden=scope.include_hidden)
    chosen = sections(include_hidden=scope.include_hidden, names=scope.sections)
    report = CoverageReport(target.domain, target.site_id, hidden_skipped=chosen.hidden_skipped)
    if indexing_blocked(host=target.domain):
        report.guarded = True
        return report
    budget = _Budget(started + scope.max_seconds if scope.max_seconds else None, scope.limit)
    context = (target, examples, redact, budget, on_url)
    for name, error in chosen.broken.items():
        report.sections.append(SectionCoverage(name, hidden=name in chosen.hidden, error=redact(error)))
    for name, sitemap in chosen.found.items():
        section = SectionCoverage(name, hidden=name in chosen.hidden)
        report.sections.append(section)
        stopped = _count_section(name, sitemap, section, context)
        if on_section is not None:
            on_section(section)
        if stopped:
            report.stopped = stopped
            break
    report.elapsed = time.monotonic() - started
    return report
