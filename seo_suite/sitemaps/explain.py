"""Why is a URL in or out of the sitemap: the engine of ``seo_sitemap explain`` and the admin page.

Internal (``seo_check`` reuses it). :func:`explain` finds the item behind a path
in every section without running a view: a section's ``find_item(path)`` when
it has one, else a keyset scan of ``items()`` comparing ``get_absolute_url()``
(no resolution) until found, out of time or past ``limit``. Only the match is
resolved. For each match it returns one :class:`Verdict` per sitemap rule, in
the order the sitemap applies them, then the facts about the URL it would emit.

Read-only: call it inside :func:`seo_suite.sitemaps.inspection.read_only`.
Nothing is fetched, so two questions stay open and are said so: which items
canonicalize to this path, and the live HTTP status.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from typing import Any
from urllib.parse import urlsplit

from django.db.models import QuerySet
from django.utils import translation
from django.utils.encoding import iri_to_uri

from ..guard import indexing_blocked
from .base import Exclusion, SeoSitemap, _language
from .exclude import exclude_patterns, is_excluded
from .facts import (
    image_report,
    is_future,
    lastmod_source,
    other_entries,
    redirect_verdict,
    robots_source,
    robots_txt_blocked,
    seo_path_rows,
)
from .inspection import CHUNK_SIZE, Redactor, Scope, Target, same_path, section_items, sections, walk

logger = logging.getLogger("seo_suite")

#: Version of :meth:`ExplainReport.as_dict` (``--json``). Adding keys is minor.
SCHEMA_VERSION = 1

#: Verdict outcomes, from "fine" to "left out".
PASS, INFO, WARNING, NOT_CHECKED, NOT_REACHED, EXCLUDED = (
    "pass",
    "info",
    "warning",
    "not_checked",
    "not_reached",
    "excluded",
)

NOT_ANSWERED = (
    "which other items canonicalize to this path",
    "the live HTTP status (nothing is fetched; stored redirect rules may differ from what the server answers)",
    "whether Google picks a different canonical than the one declared",
)


@dataclass
class Verdict:
    """One rule's answer. ``hint`` says what to change."""

    rule: str
    outcome: str
    message: str
    hint: str = ""
    detail: dict = field(default_factory=dict)


@dataclass
class SectionReport:
    """One section: whether it holds an item at the path, and if so every rule's verdict."""

    name: str
    hidden: bool = False
    kind: str = "seo"  # "seo": a SeoSitemap; "django": a plain Django Sitemap
    search: str = "scan"  # "find_item" or "scan"
    scanned: int = 0
    complete: bool = True
    found: bool = False
    item: str | None = None
    language: str | None = None
    listed: bool = False
    reason: str | None = None
    location: str | None = None
    page: int | None = None
    hidden_path: str | None = None
    error: str | None = None
    notes: list[str] = field(default_factory=list)
    verdicts: list[Verdict] = field(default_factory=list)


@dataclass
class ExplainReport:
    """The answer for one path, on one site."""

    path: str
    domain: str
    site_id: Any
    language: str | None
    guarded: bool = False
    sections: list[SectionReport] = field(default_factory=list)
    hidden_skipped: int = 0
    redirect: Verdict | None = None
    robots_txt: Verdict | None = None
    seo_paths: list[dict] = field(default_factory=list)
    elapsed: float = 0.0
    not_answered: tuple = NOT_ANSWERED

    @property
    def complete(self) -> bool:
        """Every section was searched to the end (not stopped by time or ``limit``)."""
        return all(section.complete for section in self.sections)

    @property
    def listed(self) -> bool:
        return any(section.listed for section in self.sections)

    @property
    def matches(self) -> list[SectionReport]:
        return [section for section in self.sections if section.found]

    def as_dict(self) -> dict:
        data = asdict(self)
        data.update(schema=SCHEMA_VERSION, complete=self.complete, listed=self.listed)
        data["not_answered"] = list(self.not_answered)
        return data


# -- finding the item ------------------------------------------------------------------------------


def _item_label(item) -> str:
    meta = getattr(item, "_meta", None)
    if meta is not None and getattr(item, "pk", None) is not None:
        return f"{meta.label_lower}:{item.pk}"
    return type(item).__name__


def _languages(sitemap, target: Target) -> list:
    if not getattr(sitemap, "i18n", False):
        return [None]
    return [target.language] if target.language else list(sitemap._languages())


def _location(sitemap, item, lang) -> str | None:
    """Where the section puts ``item`` before resolution: ``get_absolute_url()`` (``location()`` for Django's)."""
    if isinstance(sitemap, SeoSitemap):
        return SeoSitemap._seo_path(item, lang)
    try:
        return sitemap._location((item, lang) if lang is not None else item)
    except Exception:  # noqa: BLE001 - a broken location() is not a match
        return None


def _in_items(sitemap, item) -> bool:
    """Whether ``item`` (from ``find_item``) is one the section lists from: one query for a queryset.

    A news section's items are those in its window (``_seo_items()``); a
    sliced queryset (at most a page) is read.
    """
    items = section_items(sitemap)
    pk = getattr(item, "pk", None)
    if isinstance(items, QuerySet) and pk is not None:
        if items.query.is_sliced:
            return any(candidate.pk == pk for candidate in items)
        return items.filter(pk=pk).exists()
    return any(candidate == item for candidate in items) if isinstance(items, (list, tuple)) else True


def _matching_language(sitemap, item, target, langs) -> tuple[bool, Any]:
    for lang in langs:
        if same_path(_location(sitemap, item, lang), target.path):
            return True, lang
    return False, None


def _find_with_hook(sitemap, report: SectionReport, target: Target, langs) -> tuple[bool, Any, Any]:
    """``(searched, item, lang)``: ``searched`` is ``False`` when the section has no usable ``find_item``."""
    hook = getattr(sitemap, "find_item", None)
    if not callable(hook):
        return False, None, None
    report.search = "find_item"
    for lang in langs:
        try:
            with _language(lang):
                item = hook(target.path)
        except Exception as exc:  # noqa: BLE001 - fall back to the scan
            logger.exception("seo_suite: find_item() of sitemap %s failed", type(sitemap).__name__)
            report.notes.append(f"find_item() raised {type(exc).__name__}; scanned items() instead")
            report.search = "scan"
            return False, None, None
        if item is None:
            continue
        if not _in_items(sitemap, item):
            report.notes.append(
                "find_item() returned an item the section does not list from (items(), or a news section's window)"
            )
            return True, None, None
        matched, found_lang = _matching_language(sitemap, item, target, langs)
        if not matched:
            report.notes.append("find_item() returned an item whose get_absolute_url() is not this path")
        return True, item, found_lang if matched else lang
    return True, None, None


@dataclass
class _ScanBudget:
    report: SectionReport
    deadline: float | None
    limit: int | None

    def spent(self) -> bool:
        late = self.deadline is not None and time.monotonic() >= self.deadline
        return late or (self.limit is not None and self.report.scanned >= self.limit)

    def size(self) -> int:
        """The next chunk's size: never past ``limit``; one item (to see whether any is left) once spent."""
        if self.spent():
            return 1
        return CHUNK_SIZE if self.limit is None else min(CHUNK_SIZE, self.limit - self.report.scanned)


def _scan(sitemap, report: SectionReport, target: Target, langs, bounds) -> tuple[Any, Any]:
    """Keyset scan of ``items()``; sets ``report.complete = False`` when time or ``limit`` ran out.

    The bounds are checked before each chunk is used, and a chunk is never
    larger than what ``limit`` leaves, so no item past the limit is read.
    """
    budget = _ScanBudget(report, *bounds)
    for chunk in walk(section_items(sitemap), budget.size):
        if budget.spent():
            report.complete = False
            return None, None
        for item in chunk:
            report.scanned += 1
            matched, lang = _matching_language(sitemap, item, target, langs)
            if matched:
                return item, lang
    return None, None


# -- verdicts for one match ---------------------------------------------------------------------------


@dataclass
class _Match:
    sitemap: Any
    item: Any
    lang: Any
    target: Target
    redact: Callable
    entry: Any = None
    url: dict | None = None
    metadata: Any = None
    path: str | None = None


def _include_item(match: _Match) -> Verdict:
    name = f"{type(match.sitemap).__name__}.include_item()"
    if match.entry.excluded is Exclusion.INCLUDE_ITEM:
        return Verdict(
            "include_item", EXCLUDED, f"{name} returned False.", f"Change {name} if this page should be listed."
        )
    return Verdict("include_item", PASS, f"{name} returned True.")


def _sitemap_exclude(match: _Match, excluded_before: bool) -> Verdict:
    patterns = exclude_patterns()
    path = match.path
    hits = [pattern for pattern, glob in patterns if path is not None and is_excluded(path, ((pattern, glob),))]
    detail = {"patterns": [match.redact(hit) for hit in hits]}
    shown = detail["patterns"][0] if hits else None
    if match.entry.excluded is Exclusion.SITEMAP_EXCLUDE:
        hint = "Remove or narrow the entry in SEO_SUITE['SITEMAP_EXCLUDE']."
        return Verdict("sitemap_exclude", EXCLUDED, f"Matches SITEMAP_EXCLUDE {shown!r}.", hint, detail)
    if excluded_before and hits:
        message = f"Not reached; it also matches SITEMAP_EXCLUDE {shown!r}, so fixing the rule above is not enough."
        return Verdict("sitemap_exclude", NOT_REACHED, message, detail=detail)
    if excluded_before:
        return Verdict("sitemap_exclude", NOT_REACHED, "Not reached; no SITEMAP_EXCLUDE entry matches.", detail=detail)
    if path is None:
        return Verdict("sitemap_exclude", PASS, "The item has no get_absolute_url(): SITEMAP_EXCLUDE is not matched.")
    message = "No SITEMAP_EXCLUDE entry matches." if patterns else "SITEMAP_EXCLUDE is empty."
    return Verdict("sitemap_exclude", PASS, message, detail=detail)


def _noindex(match: _Match, excluded_before: bool) -> Verdict:
    from ..robots import is_noindex

    sitemap, metadata = match.sitemap, match.metadata
    if metadata is None and excluded_before:
        return Verdict("noindex", NOT_REACHED, "Not reached; the item was not resolved.")
    if metadata is None:
        return Verdict("noindex", WARNING, "Resolution failed (see the seo_suite log); the sitemap keeps such an item.")
    robots = metadata.robots
    layer = robots_source(sitemap, match.item, match.path, match.lang, match.target.site_id)
    detail = {"robots": robots, "set_by": layer}
    noindex = is_noindex(robots)
    said = f"Robots is {robots!r}" + (f", set by {layer}." if layer else " (no layer set it).")
    if match.entry.excluded is Exclusion.NOINDEX:
        hint = f"Change {layer} if this page should be indexed." if layer else ""
        return Verdict("noindex", EXCLUDED, said, hint, detail)
    if excluded_before:
        return Verdict("noindex", NOT_REACHED, f"Not reached. {said}", detail=detail)
    if noindex:
        message = (
            f"{said} Listed anyway: exclude_noindex is False. Google reports it as 'Submitted URL marked noindex'."
        )
        return Verdict("noindex", WARNING, message, "Set exclude_noindex = True or make the page indexable.", detail)
    return Verdict("noindex", PASS, said, detail=detail)


def _canonical_target_problems(match: _Match, path: str) -> list[str]:
    """Cheap checks of the page the canonical points to (no resolution of its item)."""
    problems = []
    if is_excluded(path, exclude_patterns()):
        problems.append("it matches SITEMAP_EXCLUDE")
    blocked = robots_txt_blocked(match.target.site_id, path)
    if blocked:
        problems.append(f"robots.txt disallows it for {', '.join(blocked)}")
    if any(row["noindex"] for row in seo_path_rows(path)):
        problems.append("a SeoPath row marks it noindex")
    return problems


def _cross_host(match: _Match, excluded_before: bool, shown: str, detail: dict) -> Verdict:
    if excluded_before:
        return Verdict("canonical", NOT_REACHED, f"Not reached. Canonical is on another host: {shown}.", detail=detail)
    if match.entry.excluded is Exclusion.CROSS_HOST_CANONICAL:
        hint = "Set exclude_cross_host_canonical = False to list it at its own address."
        return Verdict("canonical", EXCLUDED, f"Canonical is on another host: {shown}.", hint, detail)
    message = f"Canonical is on another host ({shown}); listed at its own get_absolute_url() because "
    return Verdict("canonical", INFO, message + "exclude_cross_host_canonical is off.", detail=detail)


def _canonical(match: _Match, excluded_before: bool) -> Verdict:
    metadata = match.metadata
    canonical = metadata.canonical_url if metadata is not None else None
    domain = match.target.domain
    if not canonical:
        return Verdict("canonical", PASS, "No canonical resolved: <loc> is get_absolute_url().")
    shown = match.redact(canonical)
    parts = urlsplit(canonical)
    detail = {"canonical": shown}
    if parts.netloc and parts.netloc.lower() != domain.lower():
        return _cross_host(match, excluded_before, shown, detail)
    target_path = parts.path or "/"
    if excluded_before or same_path(target_path + (f"?{parts.query}" if parts.query else ""), match.target.path):
        outcome = NOT_REACHED if excluded_before else PASS
        return Verdict(
            "canonical", outcome, f"Canonical: {shown}" + ("" if excluded_before else " (itself)."), detail=detail
        )
    problems = _canonical_target_problems(match, target_path)
    message = f"Canonical points to {match.redact(target_path)}: the sitemap lists that URL instead of this path."
    if problems:
        message += f" That target looks unindexable: {'; '.join(problems)}."
    detail["target_problems"] = problems
    hint = "Fine for a duplicate page. If this path should rank itself, make its canonical point to itself."
    return Verdict("canonical", WARNING, message, hint, detail)


def _listed(match: _Match, report: SectionReport, redirect: Verdict, robots_txt: Verdict) -> list[Verdict]:
    url = match.url
    if url is None:
        message = "Left out as a duplicate <loc>: another item of the page has the same location (location_cleanup)."
        return [Verdict("listed", INFO, message)]
    loc = match.redact(url["location"])
    report.location = loc
    verdicts = [Verdict("listed", PASS, f"Listed as {loc}.", detail={"location": loc})]
    if not same_path(url["location"], match.target.path):
        verdicts.append(Verdict("listed", INFO, "The <loc> is not the path asked for (canonical or language)."))
    if redirect.outcome == WARNING:
        message = (
            f"Listed, but a redirect rule answers this path ({redirect.message}). Google reports 'Page with redirect'."
        )
        hint = "List the redirect target instead, or remove the redirect rule."
        verdicts.append(Verdict("redirect", WARNING, message, hint))
    if robots_txt.outcome == WARNING:
        message = f"Listed, but robots.txt disallows it for {', '.join(robots_txt.detail['blocked'])}: "
        message += "Google cannot read its noindex or canonical."
        verdicts.append(Verdict("robots_txt", WARNING, message, "Allow the path in robots.txt, or leave it out."))
    return verdicts


def _lastmod(match: _Match) -> Verdict:
    sitemap, url = match.sitemap, match.url
    item = match.item if match.lang is None or not sitemap.i18n else (match.item, match.lang)
    try:
        raw = sitemap._get("lastmod", item)
    except Exception as exc:  # noqa: BLE001
        return Verdict("lastmod", WARNING, f"lastmod() raised {type(exc).__name__}.")
    source = lastmod_source(sitemap, match.item)
    written = url.get("lastmod") if url is not None else raw
    detail = {
        "value": str(raw) if raw is not None else None,
        "written": str(written) if written else None,
        "source": source,
    }
    if raw is None:
        return Verdict("lastmod", INFO, f"No lastmod ({source}).", "Set lastmod_field to a date field.", detail)
    future = is_future(raw)
    if future and sitemap.lastmod_cleanup:
        return Verdict("lastmod", WARNING, f"lastmod {raw} from {source} is in the future: left out.", detail=detail)
    if future:
        message = (
            f"lastmod {raw} from {source} is in the future and written as is; Google ignores lastmod it cannot trust."
        )
        return Verdict("lastmod", WARNING, message, "Fix the value, or set lastmod_cleanup = True.", detail)
    return Verdict("lastmod", PASS, f"lastmod {written} from {source}.", detail=detail)


def _entries(match: _Match, protocol: str) -> list[Verdict]:
    sitemap = match.sitemap
    emitted = [match.redact(image.loc) for image in (match.url or {}).get("images", ())]
    rejected = image_report(sitemap, match.item, match.lang, protocol, match.target.domain)
    detail = {"emitted": emitted, "rejected": [{"value": match.redact(v), "reason": r} for v, r in rejected]}
    verdicts = []
    if emitted or rejected:
        outcome = WARNING if rejected else PASS
        message = f"{len(emitted)} image(s) emitted, {len(rejected)} rejected."
        verdicts.append(Verdict("images", outcome, message, detail=detail))
        other_hosts = sorted({urlsplit(loc).netloc for loc in emitted} - {match.target.domain})
        if other_hosts:
            message = f"Images on other hosts ({', '.join(other_hosts)}): verify those hosts in Search Console."
            verdicts.append(Verdict("images", INFO, message))
    elif sitemap.image_fields or type(sitemap).images is not SeoSitemap.images:
        verdicts.append(Verdict("images", PASS, "No images for this item."))
    for key, count in other_entries(sitemap, match.url):
        verdicts.append(
            Verdict(key, PASS if count else INFO, f"{key}: {count} entr{'y' if count == 1 else 'ies'} emitted.")
        )
    return verdicts


def _page(match: _Match, report: SectionReport) -> Verdict:
    sitemap = match.sitemap
    source, keyed = sitemap._seo_source()
    if not keyed:
        return Verdict(
            "page",
            NOT_CHECKED,
            "Page not computed: the section is not ordered by primary key (Meta.ordering, "
            "an explicit order or a list).",
        )
    position = source.filter(pk__lt=match.item.pk).count()
    report.page = position // sitemap._seo_per_page() + 1
    return Verdict("page", INFO, f"Page {report.page} of the section (pages are cut before the filters).")


def _verdicts(match: _Match, report: SectionReport, redirect: Verdict, robots_txt: Verdict) -> list[Verdict]:
    excluded = match.entry.excluded
    order = list(Exclusion)
    position = order.index(excluded) if excluded is not None else len(order)
    verdicts = [_include_item(match)]
    if excluded is Exclusion.INCLUDE_ITEM:
        return verdicts  # nothing else is read for such an item
    verdicts.append(_sitemap_exclude(match, position < order.index(Exclusion.SITEMAP_EXCLUDE)))
    verdicts.append(_noindex(match, position < order.index(Exclusion.NOINDEX)))
    verdicts.append(_canonical(match, position < order.index(Exclusion.CROSS_HOST_CANONICAL)))
    if excluded is not None:
        return verdicts
    verdicts.extend(_listed(match, report, redirect, robots_txt))
    verdicts.append(_lastmod(match))
    verdicts.extend(_entries(match, match.sitemap.get_protocol("https")))
    verdicts.append(_page(match, report))
    return verdicts


def _resolve_match(match: _Match) -> bool:
    """Run the sitemap's own rules on the item (authoritative), and resolve it for the diagnostics."""
    sitemap, target = match.sitemap, match.target
    entries, urls = sitemap._seo_inspect([match.item], target.site, "https")
    entry = next((candidate for candidate in entries if candidate.lang == match.lang), None)
    if entry is None and sitemap.i18n and match.lang is not None:
        return False  # get_languages_for_item() does not offer this language
    entry = entry or entries[0]
    match.entry = entry
    for url in urls:
        item = url["item"][0] if sitemap.i18n else url["item"]
        if item is match.item and (not sitemap.i18n or url["item"][1] == entry.lang):
            match.url = url
    match.path = entry.path if entry.path is not None else SeoSitemap._seo_path(match.item, match.lang)
    if entry.metadata is not None:
        match.metadata = entry.metadata
    elif entry.excluded is not Exclusion.INCLUDE_ITEM:
        with _language(match.lang):
            match.metadata = SeoSitemap._seo_compute(match.item, translation.get_language(), target.site_id)
    return True


def _explain_found(report: SectionReport, match: _Match, redirect: Verdict, robots_txt: Verdict) -> None:
    sitemap = match.sitemap
    report.found, report.item, report.language = True, _item_label(match.item), match.lang
    if not isinstance(sitemap, SeoSitemap):
        report.listed = True
        report.location = match.redact(_location(sitemap, match.item, match.lang))
        message = "Listed by a plain Django Sitemap: the package's rules (exclusions, noindex, canonical) do not apply."
        report.verdicts.append(Verdict("listed", PASS, message))
        return
    if not _resolve_match(match):
        message = f"get_languages_for_item() does not offer {match.lang!r} for this item: no URL in it is listed."
        report.verdicts = [Verdict("language", EXCLUDED, message, "Add the language to get_languages_for_item().")]
        report.reason = "language"
        return
    report.verdicts = _verdicts(match, report, redirect, robots_txt)
    report.listed = match.entry.excluded is None and match.url is not None
    report.reason = match.entry.excluded.value if match.entry.excluded is not None else None


@dataclass(frozen=True)
class _Run:
    """What every section of one :func:`explain` call shares."""

    redact: Redactor
    redirect: Verdict
    robots_txt: Verdict
    deadline: float | None
    limit: int | None
    hidden: frozenset


def _explain_section(name, sitemap, target, run: _Run) -> SectionReport:
    redact = run.redact
    report = SectionReport(name, hidden=name in run.hidden, kind="seo" if isinstance(sitemap, SeoSitemap) else "django")
    report.hidden_path = redact(redact.path_of(name)) if report.hidden else None
    try:
        langs = _languages(sitemap, target)
        searched, item, lang = _find_with_hook(sitemap, report, target, langs)
        if not searched:
            item, lang = _scan(sitemap, report, target, langs, (run.deadline, run.limit))
        if item is not None:
            _explain_found(report, _Match(sitemap, item, lang, target, redact), run.redirect, run.robots_txt)
    except Exception as exc:
        from .inspection import ReadOnlyViolation

        if isinstance(exc, ReadOnlyViolation):
            raise
        logger.exception("seo_suite: explaining section %r failed", name)
        report.error = redact(f"{type(exc).__name__}: {exc}")
    return report


def explain(target: Target, scope: Scope = Scope()) -> ExplainReport:  # noqa: B008 - frozen
    """Explain ``target`` in every section (or ``scope.sections``). See the module docstring.

    ``scope.include_hidden`` searches hidden sections too and lets their paths into
    the report; without it every value naming a hidden sitemap is replaced.
    ``scope.max_seconds`` and ``scope.limit`` (items scanned per section) bound the scans.
    """
    started = time.monotonic()
    redact = Redactor(show_hidden=scope.include_hidden)
    chosen = sections(include_hidden=scope.include_hidden, names=scope.sections)
    report = ExplainReport(
        redact(target.path), target.domain, target.site_id, target.language, hidden_skipped=chosen.hidden_skipped
    )
    report.redirect = redirect_verdict(target, redact)
    report.robots_txt = _robots_txt_verdict(target)
    report.seo_paths = [
        {**row, "path": redact(row["path"]), "canonical": redact(row["canonical"])}
        for row in seo_path_rows(target.path)
    ]
    if indexing_blocked(host=target.domain):
        report.guarded = True
        report.elapsed = time.monotonic() - started
        return report
    deadline = started + scope.max_seconds if scope.max_seconds else None
    run = _Run(redact, report.redirect, report.robots_txt, deadline, scope.limit, chosen.hidden)
    for name, sitemap in chosen.found.items():
        report.sections.append(_explain_section(name, sitemap, target, run))
    for name, error in chosen.broken.items():
        report.sections.append(SectionReport(name, hidden=name in chosen.hidden, error=redact(error)))
    report.elapsed = time.monotonic() - started
    return report


def _robots_txt_verdict(target: Target) -> Verdict:
    blocked = robots_txt_blocked(target.site_id, iri_to_uri(target.path))
    if blocked:
        return Verdict(
            "robots_txt", WARNING, f"Disallows this path for {', '.join(blocked)}.", detail={"blocked": blocked}
        )
    return Verdict("robots_txt", PASS, "Allows this path for Googlebot and Bingbot.", detail={"blocked": []})
