"""Helpers for a project's own tests. Public: :func:`assert_valid_jsonld`.

::

    from seo_suite.testing import assert_valid_jsonld

    def test_article_jsonld(client, article):
        response = client.get(article.get_absolute_url())
        assert_valid_jsonld(response, fail_on="error")

Imports nothing from pytest: it raises a plain :class:`AssertionError`, so it works
with any test runner.
"""

from __future__ import annotations

from typing import Any

from .checking.registry import SEVERITIES, Finding, severity_rank

__all__ = ["assert_valid_jsonld"]

_FAIL_ON = SEVERITIES  # "error", "warning", "info"
#: Findings listed in the assertion message; the rest are counted.
MAX_LISTED = 50


def _blocks(target: Any) -> list[Any]:
    """The JSON-LD documents in ``target``: a response, HTML or JSON text, a dict or a list."""
    if isinstance(target, dict | list):
        return [target]
    if hasattr(target, "content") and hasattr(target, "status_code"):  # an HttpResponse
        if getattr(target, "streaming", False):
            raise TypeError("assert_valid_jsonld cannot read a streaming response")
        charset = getattr(target, "charset", None) or "utf-8"
        target = target.content.decode(charset, "replace")
    if isinstance(target, bytes):
        target = target.decode("utf-8", "replace")
    if not isinstance(target, str):
        raise TypeError(f"assert_valid_jsonld takes a response, HTML, JSON text, a dict or a list, not {target!r}")
    if target.lstrip("\ufeff \t\r\n")[:1] in ("{", "["):
        return [target.lstrip("\ufeff")]
    from .htmlpage import parse_page
    from .schema.validation import TOO_LARGE

    return [block.text if block.error != "too_large" else TOO_LARGE for block in parse_page(target).jsonld]


def _line(finding: Finding) -> str:
    block = finding.detail.get("block") if isinstance(finding.detail, dict) else None
    where = f"block {block + 1} " if isinstance(block, int) else ""
    return f"  {finding.severity:7} {finding.rule_id} at {where}{finding.path}: {finding.message}"


def assert_valid_jsonld(target: Any, *, fail_on: str = "error", allow_empty: bool = False) -> list[Finding]:
    """Fail when the JSON-LD in ``target`` has a problem of severity ``fail_on`` or worse.

    ``target``: a Django test client response (every ``<script type="application/ld+json">``
    of its HTML is checked, together), an HTML string, JSON text, a dict or a list.
    ``fail_on``: ``"error"`` (default), ``"warning"`` or ``"info"``. A page with no
    JSON-LD fails unless ``allow_empty=True``. The message lists
    each finding's severity, rule id, JSON path (``$.offers.priceCurrency``) and text.
    Returns every finding, so a test can look further.
    """
    from .schema.validation import validate_blocks

    if fail_on not in _FAIL_ON:
        raise ValueError(f"fail_on must be one of {', '.join(_FAIL_ON)}, not {fail_on!r}")
    blocks = _blocks(target)
    if not blocks and not allow_empty:
        raise AssertionError("no JSON-LD found (pass allow_empty=True if none is expected)")
    findings = validate_blocks(blocks)
    failing = [f for f in findings if severity_rank(f.severity or "error") <= severity_rank(fail_on)]
    if failing:
        lines = [_line(f) for f in failing[:MAX_LISTED]]
        if len(failing) > MAX_LISTED:
            lines.append(f"  ... and {len(failing) - MAX_LISTED} more")
        raise AssertionError(f"JSON-LD has {len(failing)} problem(s) at {fail_on} or worse:\n" + "\n".join(lines))
    return findings
