"""The readable report (differences grouped by kind and URL pattern) and the streamed outputs.

:class:`Summary` keeps counts and a few examples per group of ``(severity, field,
kind, pattern)``, never the full list, so the report of a million URLs is a page. A
group whose ``before`` values are all the same, and whose ``after`` values are all the
same too, is flagged as **uniform**: one template or default changed for the whole
pattern, which is fixed once rather than pinned per URL (``seo_pin`` skips such
groups unless asked).

The full per-URL list is written by :class:`EventWriter` as CSV, a JSON array or JSON
Lines, one event at a time. CSV cells that a spreadsheet would read as a formula
(starting with ``=``, ``+``, ``-``, ``@``, a tab or a carriage return) are prefixed
with ``'``.
"""

from __future__ import annotations

import csv
import hashlib
import json
from dataclasses import dataclass, field

from .compare import SEVERITIES, ChangeEvent, severity_rank

__all__ = ["EventWriter", "Group", "Summary", "neutralise", "render_text"]

#: Examples kept per group.
EXAMPLES = 3
#: Groups kept; later ones are counted in one "(other groups)" group per severity.
MAX_GROUPS = 5000
#: Characters of an example value, a pattern or a field name kept in memory (untrusted inputs).
MAX_KEPT_CHARS = 500
#: Events in a group from which a uniform group is reported as one fix.
UNIFORM_THRESHOLD = 20
CSV_COLUMNS = ("severity", "url", "pattern", "field", "kind", "before", "after")
_FORMULA_START = ("=", "+", "-", "@", "\t", "\r", "\n", "\uff1d", "\uff0b", "\uff0d", "\uff20")


def neutralise(value) -> str:
    """A CSV cell that no spreadsheet runs as a formula (leading blanks and full-width signs included)."""
    text = "" if value is None else value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    stripped = text.lstrip(" \t\r\n")
    return "'" + text if stripped.startswith(_FORMULA_START) or stripped != text else text


def _kept(value):
    """``value`` as stored in an example: long text cut to :data:`MAX_KEPT_CHARS`."""
    if isinstance(value, str):
        return value[:MAX_KEPT_CHARS]
    if isinstance(value, int | float | bool) or value is None:
        return value
    return _kept(json.dumps(value, ensure_ascii=False, default=str))


def _digest(value) -> str:
    return hashlib.blake2b(json.dumps(value, sort_keys=True, default=str).encode(), digest_size=8).hexdigest()


@dataclass
class Group:
    severity: str
    field: str
    kind: str
    pattern: str
    count: int = 0
    examples: list[ChangeEvent] = field(default_factory=list)
    _before: str | None = None
    _after: str | None = None
    uniform: bool = True

    def add(self, event: ChangeEvent) -> None:
        self.count += 1
        if len(self.examples) < EXAMPLES:
            self.examples.append(
                ChangeEvent(
                    _kept(event.url),
                    event.field,
                    event.kind,
                    event.severity,
                    _kept(event.before),
                    _kept(event.after),
                    event.pattern,
                )  # fmt: skip
            )
        before, after = _digest(event.before), _digest(event.after)
        if self._before is None:
            self._before, self._after = before, after
        elif (before, after) != (self._before, self._after):
            self.uniform = False

    @property
    def pattern_level(self) -> bool:
        """Many URLs of one pattern lost or got the same value: one fix, not one rule per URL."""
        return self.uniform and self.count >= UNIFORM_THRESHOLD and self.kind != "missing_after"


@dataclass
class Summary:
    """Counts per severity and grouped examples, in bounded memory."""

    urls: int = 0
    totals: dict[str, int] = field(default_factory=lambda: dict.fromkeys(SEVERITIES, 0))
    groups: dict[tuple, Group] = field(default_factory=dict)
    changed_urls: int = 0

    def add(self, events: list[ChangeEvent]) -> None:
        self.urls += 1
        if events:
            self.changed_urls += 1
        for event in events:
            self.totals[event.severity] = self.totals.get(event.severity, 0) + 1
            key = (event.severity, event.field[:MAX_KEPT_CHARS], event.kind, (event.pattern or "")[:MAX_KEPT_CHARS])
            group = self.groups.get(key)
            if group is None:
                if len(self.groups) >= MAX_GROUPS:  # at most one overflow group per severity
                    key = (event.severity, "(other fields)", "changed", "(other groups)")
                    group = self.groups.get(key)
                if group is None:
                    group = self.groups[key] = Group(*key)
            group.add(event)

    def worst(self) -> str | None:
        for severity in SEVERITIES:
            if self.totals.get(severity):
                return severity
        return None

    def at_least(self, threshold: str) -> bool:
        """Whether any event is at ``threshold`` or more severe."""
        return any(self.totals.get(s) for s in SEVERITIES if severity_rank(s) <= severity_rank(threshold))

    def sorted_groups(self) -> list[Group]:
        return sorted(self.groups.values(), key=lambda g: (severity_rank(g.severity), -g.count, g.field, g.pattern))

    def uniform_groups(self) -> set[tuple[str, str, str]]:
        """``(field, kind, pattern)`` of the groups :attr:`Group.pattern_level` reports as one fix."""
        return {(g.field, g.kind, g.pattern) for g in self.groups.values() if g.pattern_level}


def _short(value, limit: int = 80) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    text = "".join(char if char.isprintable() else "?" for char in text)
    return text if len(text) <= limit else text[: limit - 1] + "…"


_LABELS = {
    ("status", "changed"): "status changed",
    ("location", "changed"): "redirect target changed",
    ("canonical", "moved"): "canonical moved",
    ("in_sitemap", "removed"): "left the sitemap",
    ("robots_txt", "blocked"): "now blocked by robots.txt",
    ("rich_result", "lost"): "rich-result structured data lost",
    ("url", "missing_after"): "not in the after side",
    ("url", "new"): "only in the after side",
}


def _label(group: Group) -> str:
    return _LABELS.get((group.field, group.kind), f"{group.field} {group.kind.replace('_', ' ')}")


def _group_lines(group: Group) -> list[str]:
    lines = [
        "",
        f"{group.severity.upper():8} {group.count:>9,}  {_short(group.pattern or '(no pattern)', 120)}: "
        f"{_short(_label(group), 120)}",
    ]
    if group.pattern_level:
        example = group.examples[0]
        lines.append(
            f"         every URL: {_short(example.before)} -> {_short(example.after)}"
            " (one change for the whole pattern: fix the template or default once)"
        )
    for event in group.examples:
        values = "" if event.kind in ("missing_after", "new") else f": {_short(event.before)} -> {_short(event.after)}"
        lines.append(f"         {_short(event.url, 100)}{values}")
    return lines


def render_text(summary: Summary, *, before_info=None, after_info=None, limit: int = 200) -> str:
    """The readable report: totals, then one block per group, most severe and largest first."""
    lines = []
    for name, info in (("Before", before_info), ("After", after_info)):
        if info is not None:
            skipped = f", {info.skipped:,} unreadable lines skipped" if info.skipped else ""
            lines.append(f"{name}: {info.path} ({info.format}, {info.records:,} records{skipped})")
    totals = ", ".join(f"{summary.totals.get(s, 0):,} {s}" for s in SEVERITIES)
    lines.append(f"Compared {summary.urls:,} URLs; {summary.changed_urls:,} with differences: {totals}.")
    groups = summary.sorted_groups()
    for group in groups[:limit]:
        lines.extend(_group_lines(group))
    if len(groups) > limit:
        lines.append("")
        lines.append(
            f"... {len(groups) - limit:,} more groups; write the full list with --format csv/json --output FILE."
        )
    if not groups:
        lines.append("No differences.")
    return "\n".join(lines) + "\n"


class EventWriter:
    """Stream events to ``handle`` as ``csv``, ``json`` (one array) or ``jsonl``."""

    def __init__(self, handle, output_format: str):
        if output_format not in ("csv", "json", "jsonl"):
            raise ValueError(f"unknown output format {output_format!r}")
        self.handle = handle
        self.format = output_format
        self.count = 0
        self._csv = csv.writer(handle) if output_format == "csv" else None
        if self._csv is not None:
            self._csv.writerow(CSV_COLUMNS)
        elif output_format == "json":
            handle.write("[")

    def write(self, event: ChangeEvent) -> None:
        data = event.as_dict()
        if self._csv is not None:
            self._csv.writerow([neutralise(data[name]) for name in CSV_COLUMNS])
        else:
            text = json.dumps(data, ensure_ascii=False, default=str)
            if self.format == "json":
                self.handle.write(("\n" if not self.count else ",\n") + text)
            else:
                self.handle.write(text + "\n")
        self.count += 1

    def close(self) -> None:
        if self.format == "json":
            self.handle.write("\n]\n" if self.count else "]\n")
