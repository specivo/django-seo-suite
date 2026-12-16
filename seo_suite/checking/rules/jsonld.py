"""``jsonld.*``: the page's structured data, checked locally by :func:`seo_suite.schema.validate_jsonld`.

One rule per finding id (so ``--list-rules``, ``--select`` and ``RULES`` name each one);
the page's blocks are validated once and shared by the rules of that page. Blocks come
from ``page.head.jsonld``: the served scripts (render, http) or, in resolve mode, the
metadata serialised by ``JSONLD_SERIALIZER`` as the template tag writes it. Pages that
did not answer 200 are skipped.
"""

from __future__ import annotations

import weakref
from dataclasses import replace

from ..registry import Finding, Rule

__all__ = ["RULES", "page_findings"]

#: (page, findings by rule id or the exception) of the page validated last: its rules share it.
_last: tuple[weakref.ref, dict[str, list[Finding]] | Exception] | None = None


def page_findings(page) -> dict[str, list[Finding]]:
    """The page's ``jsonld.*`` findings by rule id, validated once per page."""
    global _last
    cached = _last
    if cached is not None and cached[0]() is page:
        if isinstance(cached[1], Exception):  # reported once, by the first rule of the page
            return {}
        return cached[1]
    from ...schema.validation import TOO_LARGE, validate_blocks

    blocks = [TOO_LARGE if block.error == "too_large" else block.text for block in page.head.jsonld]
    try:
        found = validate_blocks(blocks)
    except Exception as exc:
        _last = (weakref.ref(page), exc)
        raise
    by_id: dict[str, list[Finding]] = {}
    for finding in found:
        by_id.setdefault(finding.rule_id, []).append(replace(finding, url=page.url))
    _last = (weakref.ref(page), by_id)
    return by_id


class JsonLdRule(Rule):
    """One ``jsonld.*`` finding id."""

    def __init__(self, rule_id: str, severity: str, description: str, hint: str) -> None:
        self.id, self.severity, self.description, self.hint = rule_id, severity, description, hint

    def check_page(self, page, run):
        if page.head is None or not page.head.jsonld or not page.ok:
            return ()
        return page_findings(page).get(self.id, ())


def _rules() -> tuple[JsonLdRule, ...]:
    from ...schema.validation import RULES as INFO

    return tuple(JsonLdRule(rule_id, *values) for rule_id, values in INFO.items())


RULES = _rules()
