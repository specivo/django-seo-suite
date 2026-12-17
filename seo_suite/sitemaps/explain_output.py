"""Plain-text output of the explain tools (internal; the admin page renders the same reports itself)."""

from __future__ import annotations

from collections.abc import Iterator

#: Labels of the exclusion reasons and warnings, in the order the sitemap applies them.
REASON_LABELS = {
    "listed": "listed",
    "include_item": "left out by include_item()",
    "sitemap_exclude": "left out by SITEMAP_EXCLUDE",
    "noindex": "left out: noindex",
    "cross_host_canonical": "left out: canonical on another host",
    "language": "left out: language not offered by get_languages_for_item()",
}
WARNING_LABELS = {
    "listed_noindex": "listed but noindex (exclude_noindex is off)",
    "canonical_elsewhere": "listed at a canonical that is another path",
    "robots_txt_blocked": "listed but disallowed by robots.txt",
    "future_lastmod": "lastmod in the future",
}
OUTCOME_LABELS = {
    "pass": "ok",
    "info": "info",
    "warning": "WARNING",
    "not_checked": "not checked",
    "not_reached": "not reached",
    "excluded": "EXCLUDED",
}


def _site(report) -> str:
    parts = [f"site {report.site_id}" if report.site_id is not None else "no site id"]
    if getattr(report, "language", None):
        parts.append(f"language {report.language}")
    return ", ".join(parts)


def _section_head(section) -> str:
    hidden = (
        " (hidden" + (f", served at /{section.hidden_path}" if section.hidden_path else "") + ")"
        if section.hidden
        else ""
    )
    how = "find_item()" if section.search == "find_item" else f"a scan of {section.scanned:,} item(s)"
    if section.listed:
        state = f"LISTED as {section.location}"
    elif section.reason:
        state = f"NOT LISTED ({REASON_LABELS.get(section.reason, section.reason)})"
    else:
        state = "NOT LISTED"
    page = f", page {section.page}" if section.page else ""
    return f"Section {section.name}{hidden}: {state} (item {section.item}, found by {how}{page})"


def explain_lines(report) -> Iterator[str]:
    """The readable report of :func:`seo_suite.sitemaps.explain.explain`."""
    yield f"Explain {report.path} on {report.domain} ({_site(report)})"
    if report.guarded:
        yield "The indexing guard is on for this host: its sitemaps list nothing (see INDEXING_GUARD)."
    for verdict in (report.robots_txt, report.redirect):
        if verdict is not None:
            label = "robots.txt" if verdict.rule == "robots_txt" else "Redirect"
            yield f"{label}: {verdict.message}"
    for section in report.matches:
        yield from _match_lines(section)
    yield from _not_found_lines(report)
    yield from _seo_path_lines(report.seo_paths)
    yield ""
    yield "Not answered here: " + "; ".join(report.not_answered) + "."


def _match_lines(section) -> Iterator[str]:
    yield ""
    yield _section_head(section)
    for note in section.notes:
        yield f"  note: {note}"
    for verdict in section.verdicts:
        yield f"  [{OUTCOME_LABELS.get(verdict.outcome, verdict.outcome)}] {verdict.rule}: {verdict.message}"
        if verdict.hint and verdict.outcome in ("excluded", "warning"):
            yield f"      fix: {verdict.hint}"
        for item in verdict.detail.get("rejected", ()):
            yield f"      rejected image {item['value']}: {item['reason']}"


def _seo_path_lines(rows) -> Iterator[str]:
    if not rows:
        return
    yield ""
    yield "SeoPath rows for this path:"
    for row in rows:
        yield (
            f"  #{row['id']} site {row['site_id'] or 'all'}, language {row['language'] or 'all'}: "
            f"robots {row['robots']!r}, canonical {row['canonical']!r}"
        )


def _not_found_lines(report) -> Iterator[str]:
    searched = [s.name for s in report.sections if not s.found and s.complete and not s.error]
    stopped = [s for s in report.sections if not s.found and not s.complete]
    failed = [s for s in report.sections if s.error]
    if not report.matches and not report.guarded:
        yield ""
        yield "No section lists an item at this path."
    if searched:
        yield f"Not in: {', '.join(searched)} (every item searched)."
    for section in stopped:
        yield (
            f"Not found in the first {section.scanned:,} item(s) of {section.name}: stopped by the time or item "
            "limit. Define find_item(path) on the section, or raise --max-seconds."
        )
    for section in failed:
        yield f"Section {section.name} failed: {section.error} (see the seo_suite log)."
    if report.hidden_skipped:
        yield f"{report.hidden_skipped} hidden section(s) not searched (add --show-hidden)."


def coverage_lines(report, *, examples: bool = True) -> Iterator[str]:
    """The readable summary of :func:`seo_suite.sitemaps.coverage.coverage`."""
    reasons, warnings, items, urls = report.totals()
    if report.guarded:
        yield f"The indexing guard is on for {report.domain}: its sitemaps list nothing."
        return
    left_out = urls - reasons.get("listed", 0)
    partial = f"  [PARTIAL: stopped by --{report.stopped.replace('_', '-')}]" if report.stopped else ""
    yield (
        f"Sitemap coverage on {report.domain}: {items:,} item(s), {urls:,} URL(s): "
        f"{reasons.get('listed', 0):,} listed, {left_out:,} left out ({report.elapsed:.1f} s){partial}"
    )
    yield from _counts("  ", reasons, warnings)
    for section in report.sections:
        yield from _section_coverage_lines(section, examples)
    if report.hidden_skipped:
        yield ""
        yield f"{report.hidden_skipped} hidden section(s) not counted (add --show-hidden)."


def _section_coverage_lines(section, examples: bool) -> Iterator[str]:
    yield ""
    state = "complete" if section.complete else ("failed: " + section.error if section.error else "partial")
    hidden = ", hidden" if section.hidden else ""
    yield f"Section {section.name} ({section.items:,} item(s), {section.urls:,} URL(s){hidden}, {state})"
    for key, count in _ordered(section.reasons, REASON_LABELS) + _ordered(section.warnings, WARNING_LABELS):
        label = REASON_LABELS.get(key) or WARNING_LABELS.get(key, key)
        line = f"  {label}: {count:,}"
        segments = section.segments.get(key) if key != "listed" else None
        if segments:
            line += "  by path: " + ", ".join(f"{seg} {n:,}" for seg, n in segments.most_common(5))
        yield line
        if examples and key != "listed" and section.examples.get(key):
            yield "      e.g. " + ", ".join(section.examples[key])


def _ordered(counter, labels) -> list[tuple[str, int]]:
    known = [(key, counter[key]) for key in labels if counter.get(key)]
    return known + [(key, count) for key, count in counter.items() if key not in labels and count]


def _counts(indent: str, reasons, warnings) -> Iterator[str]:
    for key, count in _ordered(reasons, REASON_LABELS):
        if key != "listed":
            yield f"{indent}{REASON_LABELS.get(key, key)}: {count:,}"
    for key, count in _ordered(warnings, WARNING_LABELS):
        yield f"{indent}warning, {WARNING_LABELS.get(key, key)}: {count:,}"
