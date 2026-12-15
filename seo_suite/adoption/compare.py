"""The diff engine: compare two records and return structured change events.

:func:`diff_records` takes two normalised records (:func:`.records.comparable`) and
returns :class:`ChangeEvent` objects: ``url``, ``field``, ``kind``, ``severity``,
``before``, ``after``, ``pattern``. The report, the CSV/JSON output and ``seo_pin`` all
work from these events, and so can a later change history.

Severity (the table in the adoption guide):

- **critical**: the status changed (a failed fetch counts); a redirect points elsewhere;
  ``noindex`` or ``nofollow`` added (meta robots or ``X-Robots-Tag``, for all crawlers
  or one); the effective canonical moved (an absent canonical means the page itself);
  the URL left the sitemap; ``robots.txt`` now blocks it for ``Googlebot``, ``Bingbot``
  or ``*``; a JSON-LD type Google shows rich results for is gone;
- **warning**: title, description, ``<h1>``, hreflang or Open Graph changed; ``noindex``
  or ``nofollow`` removed; the main content rewritten (SimHash similarity under 0.75);
  a URL of the before side missing from the after side;
- **info**: everything else (keywords, Twitter tags, other robots tokens, JSON-LD
  content, retired rich-result types, headers, a canonical tag added or removed without
  moving, content edited, internal link count, URLs only in the after side).

A sitemap change is reported next to the content changes, never instead of them.

Content fields are compared only when both sides answered 2xx (or a side does not
know its status): a page that now answers 404 has one event, not one per tag. A key
missing from either record (a crawl export without that column) is not compared.

:func:`join_sorted` pairs the records of two sorted sides (:mod:`.extsort`):
records whose keys differ only in a trailing slash are paired after exact matches.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass, field
from typing import Any

from ..htmlpage import similarity
from ..robots import RobotsDirectives
from ..robots_match import Group, is_allowed, parse
from .records import normalise_url, url_key

__all__ = [
    "SEVERITIES",
    "ChangeEvent",
    "CompareContext",
    "diff_records",
    "join_sorted",
    "missing_event",
    "severity_rank",
]

SEVERITIES = ("critical", "warning", "info")
#: Crawlers the robots.txt check asks for; the last matches only ``*`` groups.
ROBOTS_TXT_AGENTS = ("Googlebot", "Bingbot", "django-seo-suite-any-crawler")
#: SimHash similarity below which a content change is "rewritten" (warning).
REWRITE_SIMILARITY = 0.75
#: Records per key and side kept when pairing; more are counted as duplicates.
MAX_PER_KEY = 20

_WARNING_TEXT = ("title", "description", "h1")


def severity_rank(severity: str) -> int:
    return SEVERITIES.index(severity) if severity in SEVERITIES else len(SEVERITIES)


@dataclass(frozen=True)
class ChangeEvent:
    """One difference between the before and after record of a URL."""

    url: str
    field: str
    kind: str
    severity: str
    before: Any = None
    after: Any = None
    pattern: str = ""

    def as_dict(self) -> dict:
        return asdict(self)


@dataclass
class CompareContext:
    """What a comparison needs besides the two records."""

    before_robots_txt: str | None = None
    after_robots_txt: str | None = None
    pattern_of: Callable[[str], str] | None = None
    _groups: dict = field(default_factory=dict, repr=False)

    def robots_groups(self, side: str) -> tuple[Group, ...] | None:
        text = self.before_robots_txt if side == "before" else self.after_robots_txt
        if text is None:
            return None
        if side not in self._groups:
            self._groups[side] = parse(text)
        return self._groups[side]

    @property
    def robots_unchanged(self) -> bool:
        return self.before_robots_txt == self.after_robots_txt


# -- pairing -----------------------------------------------------------------------------------
def _split(line: str) -> tuple[str, str, str]:
    key, _tab, payload = line.partition("\t")
    stripped, _nul, exact = key.partition("\0")
    return stripped, exact, payload


def _grouped(lines: Iterator[str]) -> Iterator[tuple[str, dict[str, str]]]:
    """``(stripped key, {exact key: payload})`` per stripped key, in sort order, in bounded memory.

    The last record of an exact key wins (a resumed snapshot may repeat a URL); at most
    :data:`MAX_PER_KEY` exact keys are kept per stripped key, so a file repeating one URL a
    million times holds one record.
    """
    current, group = None, {}
    for line in lines:
        stripped, exact, payload = _split(line.rstrip("\n"))
        if stripped != current:
            if current is not None:
                yield current, group
            current, group = stripped, {}
        if exact in group or len(group) < MAX_PER_KEY:
            group.pop(exact, None)
            group[exact] = payload
    if current is not None:
        yield current, group


def _deduplicated(group: dict[str, str]) -> list[tuple[str, dict]]:
    """The records of one stripped key, decoded."""
    return [(exact, json.loads(payload)) for exact, payload in group.items()]


def _pair(before: list[tuple[str, dict]], after: list[tuple[str, dict]]) -> Iterator[tuple[dict | None, dict | None]]:
    remaining = dict(after)
    rest_before = []
    for exact, record in before:
        if exact in remaining:
            yield record, remaining.pop(exact)
        else:
            rest_before.append(record)
    rest_after = list(remaining.values())
    for index in range(max(len(rest_before), len(rest_after))):
        yield (
            rest_before[index] if index < len(rest_before) else None,
            rest_after[index] if index < len(rest_after) else None,
        )


def join_sorted(before_lines: Iterator[str], after_lines: Iterator[str]) -> Iterator[tuple[dict | None, dict | None]]:
    """Pairs ``(before, after)`` of two sorted sides; ``None`` where a side has no record."""
    before_groups, after_groups = _grouped(before_lines), _grouped(after_lines)
    b = next(before_groups, None)
    a = next(after_groups, None)
    while b is not None or a is not None:
        if a is None or (b is not None and b[0] < a[0]):
            yield from _pair(_deduplicated(b[1]), [])
            b = next(before_groups, None)
        elif b is None or a[0] < b[0]:
            yield from _pair([], _deduplicated(a[1]))
            a = next(after_groups, None)
        else:
            yield from _pair(_deduplicated(b[1]), _deduplicated(a[1]))
            b, a = next(before_groups, None), next(after_groups, None)


# -- the rules ---------------------------------------------------------------------------------
def _ok(record: dict) -> bool:
    if "status" not in record:
        return True  # a crawl export without a status column
    status = record["status"]
    return isinstance(status, int) and 200 <= status < 300


def _status_events(b: dict, a: dict) -> list[tuple]:
    if "status" not in b or "status" not in a:
        return []
    if b["status"] != a["status"]:
        after = a["status"] if a["status"] is not None else f"failed: {a.get('error') or 'no response'}"
        return [("status", "changed", "critical", b["status"], after)]
    if "location" in b and "location" in a and b["location"] != a["location"]:
        return [("location", "changed", "critical", b["location"], a["location"])]
    return []


def _flags(text: str) -> tuple[bool, bool]:
    directives = RobotsDirectives.parse(text)
    return directives.index is False, directives.follow is False


def _flag_events(name: str, before: tuple[bool, bool], after: tuple[bool, bool], texts) -> list[tuple]:
    events = []
    for position, token in ((0, "noindex"), (1, "nofollow")):
        if after[position] and not before[position]:
            events.append((name, f"{token}_added", "critical", *texts))
        elif before[position] and not after[position]:
            events.append((name, f"{token}_removed", "warning", *texts))
    return events


def _robots_events(b: dict, a: dict) -> list[tuple]:
    if "effective_robots" not in b or "effective_robots" not in a:
        return []
    before, after = b["effective_robots"], a["effective_robots"]
    generic = (_flags(before.get("*", "")), _flags(after.get("*", "")))
    events = _flag_events("robots", *generic, (before.get("*", ""), after.get("*", "")))
    for agent in sorted((set(before) | set(after)) - {"*"}):
        texts = (before.get(agent, before.get("*", "")), after.get(agent, after.get("*", "")))
        flags = (_flags(texts[0]), _flags(texts[1]))
        if flags != generic:  # the same change for every crawler is reported once, above
            events.extend(_flag_events(f"robots:{agent}", *flags, texts))
    if not events and "robots" in b and "robots" in a and b["robots"] != a["robots"]:
        events.append(("robots", "changed", "info", b["robots"], a["robots"]))
    return events


def _canonical_target(record: dict) -> str:
    return record.get("canonical") or normalise_url(record.get("url")) or ""


def _same_url(x: str, y: str) -> bool:
    if "://" in x and "://" in y:
        return x == y
    return url_key(x) == url_key(y)


def _canonical_events(b: dict, a: dict) -> list[tuple]:
    if "canonical" not in b or "canonical" not in a:
        return []
    before, after = _canonical_target(b), _canonical_target(a)
    if not _same_url(before, after):
        return [("canonical", "moved", "critical", before, after)]
    if bool(b["canonical"]) != bool(a["canonical"]):
        return [("canonical", "added" if a["canonical"] else "removed", "info", b["canonical"], a["canonical"])]
    return []


def _sitemap_events(b: dict, a: dict) -> list[tuple]:
    before, after = b.get("in_sitemap"), a.get("in_sitemap")
    if before is True and after is False:
        return [("in_sitemap", "removed", "critical", True, False)]
    if before is False and after is True:
        return [("in_sitemap", "added", "info", False, True)]
    return []


def _text_kind(before, after) -> str:
    if not before:
        return "added"
    return "removed" if not after else "changed"


def _value_events(b: dict, a: dict) -> list[tuple]:
    events = []
    for name in (*_WARNING_TEXT, "keywords", "hreflang", "link", "content_type", "titles", "canonicals"):
        if name in b and name in a and b[name] != a[name]:
            severity = "warning" if name in _WARNING_TEXT or name == "hreflang" else "info"
            events.append((name, _text_kind(b[name], a[name]), severity, b[name], a[name]))
    events += _tag_events(b, a, "og", "warning")
    events += _tag_events(b, a, "twitter", "info")
    return events


def _tag_events(b: dict, a: dict, group: str, severity: str) -> list[tuple]:
    """One event per Open Graph or Twitter property that changed."""
    if group not in b or group not in a or b[group] == a[group]:
        return []
    events = []
    for prop in sorted(set(b[group]) | set(a[group])):
        old, new = b[group].get(prop, ""), a[group].get(prop, "")
        if old != new:
            events.append((prop, _text_kind(old, new), severity, old, new))
    return events


def _jsonld_events(b: dict, a: dict) -> list[tuple]:
    events = []
    if "rich_types" in b and "rich_types" in a:
        for lost in sorted(set(b["rich_types"]) - set(a["rich_types"])):
            events.append(("rich_result", "lost", "critical", lost, None))
        for gained in sorted(set(a["rich_types"]) - set(b["rich_types"])):
            events.append(("rich_result", "gained", "info", None, gained))
    if "retired_types" in b and "retired_types" in a:
        for lost in sorted(set(b["retired_types"]) - set(a["retired_types"])):
            events.append(("rich_result_retired", "lost", "info", lost, None))
    if "jsonld_types" in b and "jsonld_types" in a and b["jsonld_types"] != a["jsonld_types"]:
        events.append(("jsonld_types", "changed", "info", b["jsonld_types"], a["jsonld_types"]))
    elif "jsonld_hashes" in b and "jsonld_hashes" in a and b["jsonld_hashes"] != a["jsonld_hashes"]:
        events.append(("jsonld", "changed", "info", len(b["jsonld_hashes"]), len(a["jsonld_hashes"])))
    return events


def _content_events(b: dict, a: dict) -> list[tuple]:
    events = []
    before, after = b.get("content"), a.get("content")
    if before and after and before.get("hash") != after.get("hash"):
        score = similarity(before.get("simhash"), after.get("simhash"))
        rewritten = score is not None and score < REWRITE_SIMILARITY
        summary = (f"{before.get('words')} words", f"{after.get('words')} words, similarity {score or 0:.2f}")
        events.append(("content", "rewritten" if rewritten else "edited", "warning" if rewritten else "info", *summary))
    old, new = b.get("internal_links"), a.get("internal_links")
    if isinstance(old, int) and isinstance(new, int) and abs(new - old) >= 3 and abs(new - old) >= 0.2 * max(old, 1):
        events.append(("internal_links", "changed", "info", old, new))
    return events


def _robots_txt_events(b: dict | None, a: dict | None, ctx: CompareContext) -> list[tuple]:
    if ctx.robots_unchanged or ctx.after_robots_txt is None:
        return []
    record = a or b
    path = url_key(record.get("url"), keep_slash=True)
    before_groups, after_groups = ctx.robots_groups("before"), ctx.robots_groups("after")
    for agent in ROBOTS_TXT_AGENTS:
        allowed_before = before_groups is None or is_allowed(before_groups, agent, path)
        if allowed_before and not is_allowed(after_groups, agent, path):
            name = "*" if agent == ROBOTS_TXT_AGENTS[-1] else agent
            return [("robots_txt", "blocked", "critical", "allowed", f"disallowed for {name}")]
    return []


_CONTENT_RULES = (_robots_events, _canonical_events, _value_events, _jsonld_events, _content_events)


def _pattern(b: dict | None, a: dict | None, ctx: CompareContext) -> str:
    for record in (a, b):
        if record and record.get("pattern"):
            return str(record["pattern"])
    record = a or b or {}
    return ctx.pattern_of(record.get("url", "")) if ctx.pattern_of else ""


def diff_records(before: dict | None, after: dict | None, ctx: CompareContext | None = None) -> list[ChangeEvent]:
    """Every difference between two normalised records of one URL (either may be ``None``)."""
    ctx = ctx or CompareContext()
    if before is None or after is None:
        return []  # a URL on one side only: missing_event()
    found: list[tuple] = list(_status_events(before, after))
    if not found and _ok(before) and _ok(after):  # a sitemap change does not hide content changes
        for rule in _CONTENT_RULES:
            found.extend(rule(before, after))
    found.extend(_sitemap_events(before, after))
    found.extend(_robots_txt_events(before, after, ctx))
    if not found:
        return []
    url = (after or before or {}).get("url", "")
    pattern = _pattern(before, after, ctx)
    return [ChangeEvent(url, *event, pattern=pattern) for event in found]


def missing_event(before: dict | None, after: dict | None, ctx: CompareContext | None = None) -> ChangeEvent:
    """The event for a URL found on one side only: gone from the after side (warning) or new (info)."""
    ctx = ctx or CompareContext()
    record = after or before or {}
    kind, severity = ("missing_after", "warning") if after is None else ("new", "info")
    return ChangeEvent(record.get("url", ""), "url", kind, severity, pattern=_pattern(before, after, ctx))
