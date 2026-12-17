"""What ``seo_check`` writes: every finding streamed (JSON Lines, CSV), and the grouped text report.

JSON Lines: one object per finding, ``{"rule", "severity", "url", "pattern", "message",
"detail"}``. CSV: the same columns, cells a spreadsheet would run as a formula
prefixed with ``'``. The text report is built from the work file at the end of a
cycle: per rule (errors first) the count, the fix hint, and per URL pattern the count
and a few example URLs. A rule that hits more than 90 % of the evaluated URLs is
printed as one site-wide line (the full list is in JSON Lines/CSV).

Values that name a hidden sitemap's path are replaced unless ``--show-hidden``; every
printed value passes a printable filter.
"""

from __future__ import annotations

import csv
import io
import json

from ..adoption.report import neutralise
from .registry import SEVERITIES, Finding, rule_registry

__all__ = ["COLUMNS", "FindingWriter", "Redactor", "finding_row", "render_report"]

COLUMNS = ("rule", "severity", "url", "path", "pattern", "message", "detail")
#: Patterns printed per rule, and the share of URLs above which a rule is reported as site-wide.
MAX_PATTERNS = 10
SITE_WIDE_SHARE = 0.9
SITE_WIDE_MINIMUM = 20
#: Rules reported per link target first (``seo_check --links``).
LINK_PREFIX = "links."


class Redactor:
    """The sitemap tools' redactor applied to every string of a finding (``detail`` included)."""

    def __init__(self, show_hidden: bool):
        from ..sitemaps.inspection import Redactor as SitemapRedactor

        self._redact = SitemapRedactor(show_hidden)

    def __call__(self, value):
        if isinstance(value, str):
            return self._redact(value)
        if isinstance(value, dict):
            return {key: self(item) for key, item in value.items()}
        if isinstance(value, list | tuple):
            return [self(item) for item in value]
        return value


def finding_row(finding: Finding, severity: str, pattern: str, phase: str, redact: Redactor) -> tuple:
    """The work file row of a finding (redacted once, here, so no later output can leak it)."""
    detail = None if finding.detail is None else json.dumps(redact(finding.detail), ensure_ascii=False, default=str)
    return (
        finding.rule_id, severity, redact(finding.url), redact(pattern), redact(str(finding.message)), detail, phase,
        redact(finding.path),
    )  # fmt: skip


def _record(row: tuple) -> dict:
    rule, severity, url, pattern, message, detail, _phase, path = row
    return {
        "rule": rule, "severity": severity, "url": url, "path": path, "pattern": pattern, "message": message,
        "detail": json.loads(detail) if detail else None,
    }  # fmt: skip


class FindingWriter:
    """Formats committed findings for the output (``handle`` ``None``: the command's stdout)."""

    def __init__(self, handle, output_format: str, *, header: bool):
        self.handle = handle
        self.format = output_format
        self._header = header and output_format == "csv"

    def restart_header(self, empty: bool) -> None:
        """The file was cut back: write the CSV header again when nothing is left before it."""
        self._header = empty and self.format == "csv"

    def render(self, rows: list[tuple]) -> str:
        if self.format == "jsonl":
            return "".join(json.dumps(_record(row), ensure_ascii=False) + "\n" for row in rows)
        if self.format != "csv" or not (rows or self._header):
            return ""
        buffer = io.StringIO()
        writer = csv.writer(buffer, lineterminator="\n")
        if self._header:
            writer.writerow(COLUMNS)
            self._header = False
        for row in rows:
            record = _record(row)
            writer.writerow([neutralise(record[column]) for column in COLUMNS])
        return buffer.getvalue()


def _printable(value, limit: int = 160) -> str:
    text = "" if value is None else str(value)
    text = "".join(char if char.isprintable() else "?" for char in text)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _rule_text(rule_id: str) -> tuple[str, str]:
    rule = rule_registry.get(rule_id)
    if rule is None:
        return "", ""
    return rule.description, rule.hint


def _examples(work, rule: str, pattern: str, limit: int, severity: str | None = None) -> list[str]:
    rows = work.db.execute(
        "SELECT url, message FROM findings WHERE rule = ? AND pattern = ? AND (? IS NULL OR severity = ?)"
        " ORDER BY id LIMIT ?",
        (rule, pattern, severity, severity, limit),
    )
    return [f"{_printable(url or '(site)', 120)}: {_printable(message, 120)}" for url, message in rows]


def _rule_lines(work, group: tuple[str, str, int], evaluated: int, examples: int) -> list[str]:
    rule, severity, count = group
    description, hint = _rule_text(rule)
    lines = [f"{severity.upper():7} {rule}  {count:,}  {_printable(description, 100)}"]
    if hint:
        lines.append(f"        fix: {_printable(hint, 200)}")
    if rule.startswith(LINK_PREFIX):
        return lines + _target_lines(work, rule, severity, examples)
    if evaluated >= SITE_WIDE_MINIMUM and count > SITE_WIDE_SHARE * evaluated:
        lines.append(f"        site-wide: {count:,} of {evaluated:,} URLs (every finding is in the jsonl/csv output)")
        lines += [f"          e.g. {line}" for line in _examples(work, rule, _any_pattern(work, rule), 1)]
        return lines
    patterns = work.db.execute(
        "SELECT pattern, COUNT(*) AS n FROM findings WHERE rule = ? AND severity = ? GROUP BY pattern"
        " ORDER BY n DESC, pattern LIMIT ?",
        (rule, severity, MAX_PATTERNS + 1),
    ).fetchall()
    for pattern, n in patterns[:MAX_PATTERNS]:
        lines.append(f"        {_printable(pattern or '(site)', 80)}  {n:,}")
        lines += [f"          {line}" for line in _examples(work, rule, pattern, examples, severity)]
    if len(patterns) > MAX_PATTERNS:
        lines.append("        (more patterns: see the jsonl/csv output)")
    return lines


def _target_lines(work, rule: str, severity: str, examples: int) -> list[str]:
    """``links.*``: the targets linked most (with their linking pages), then the source patterns."""
    lines = ["        by target:"]
    targets = work.db.execute(
        "SELECT path, COUNT(*) AS n, COUNT(DISTINCT pattern) FROM findings WHERE rule = ? AND severity = ?"
        " GROUP BY path ORDER BY n DESC, path LIMIT ?",
        (rule, severity, MAX_PATTERNS + 1),
    ).fetchall()
    for path, n, patterns in targets[:MAX_PATTERNS]:
        if _host_level(path):
            row = work.db.execute(
                "SELECT detail FROM findings WHERE rule = ? AND severity = ? AND path = ? LIMIT 1",
                (rule, severity, path),
            ).fetchone()
            detail = json.loads(row[0]) if row and row[0] else {}
            lines.append(f"          host {_printable(path, 100)}  {detail.get('links', 0):,} links on"
                         f" {detail.get('pages', 0):,} pages")  # fmt: skip
            continue
        lines.append(f"          {_printable(path or '(none)', 100)}  {n:,} links from {patterns:,} pattern(s)")
        rows = work.db.execute(
            "SELECT url FROM findings WHERE rule = ? AND severity = ? AND path IS ? ORDER BY id LIMIT ?",
            (rule, severity, path, examples),
        )
        lines += [f"            on {_printable(url or '(site)', 120)}" for (url,) in rows]
    if len(targets) > MAX_PATTERNS:
        lines.append("          (more targets: see the jsonl/csv output)")
    lines.append("        by source pattern:")
    patterns = work.db.execute(
        "SELECT pattern, COUNT(*) AS n FROM findings WHERE rule = ? AND severity = ? GROUP BY pattern"
        " ORDER BY n DESC, pattern LIMIT ?",
        (rule, severity, MAX_PATTERNS),
    )
    lines += [f"          {_printable(pattern or '(site)', 80)}  {n:,}" for pattern, n in patterns]
    return lines


def _host_level(path) -> bool:
    """Whether ``path`` names a host reported once (other link findings name a URL)."""
    return bool(path) and "://" not in path


def _any_pattern(work, rule: str) -> str:
    row = work.db.execute("SELECT pattern FROM findings WHERE rule = ? ORDER BY id LIMIT 1", (rule,)).fetchone()
    return row[0] if row else ""


def render_report(work, runner, result) -> str:
    """The grouped report of the cycle in ``work``."""
    evaluated = result.evaluated
    where = runner.options.base_url or f"{'https' if runner.secure else 'http'}://{runner.host}"
    state = "" if result.status == "done" else f" (partial: {result.evaluated:,} of {result.selected:,} URLs)"
    lines = [f"seo_check: {evaluated:,} URLs checked in {runner.options.mode} mode on {_printable(where)}{state}"]
    totals = ", ".join(f"{result.counts.get(severity, 0):,} {severity}" for severity in SEVERITIES)
    lines.append(f"Findings: {totals}")
    groups = work.db.execute(
        "SELECT rule, severity, COUNT(*) FROM findings GROUP BY rule, severity"
        " ORDER BY CASE severity WHEN 'error' THEN 0 WHEN 'warning' THEN 1 ELSE 2 END, rule"
    ).fetchall()
    for rule, severity, count in groups:
        lines.append("")
        lines += _rule_lines(work, (rule, severity, count), evaluated, runner.options.max_examples)
    for message in result.messages:
        lines.append(message)
    return "\n".join(lines)
