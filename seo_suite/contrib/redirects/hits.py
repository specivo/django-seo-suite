"""Approximate hit counts (``REDIRECTS_TRACK_HITS``, off by default).

Each process keeps ``{rule id: hits not yet written}``. A rule's pending hits
are written with one ``UPDATE ... SET hits = hits + n`` when the rule has not
been written by this process for :data:`FLUSH_SECONDS`, so a popular redirect
costs at most one write per rule, per process, per minute. Hits still pending
when a process exits are lost: the count is approximate.

A failed write is logged at most once per :data:`FLUSH_SECONDS` and never
changes the response.
"""

from __future__ import annotations

import logging
import threading
import time

from django.db.models import F
from django.utils import timezone

from ...conf import get_settings

logger = logging.getLogger("seo_suite")

FLUSH_SECONDS = 60

#: ``request.META`` key set on requests made by the package's own checks; they count no hit.
CHECK_REQUEST_META = "SEO_SUITE_CHECK"

_lock = threading.Lock()
_pending: dict[int, int] = {}
_last_flush: dict[int, float] = {}
_last_error_log = 0.0


def reset() -> None:
    """Drop every pending hit and flush time (tests)."""
    global _last_error_log
    with _lock:
        _pending.clear()
        _last_flush.clear()
        _last_error_log = 0.0


def record_hit(rule_id: int, request=None) -> None:
    """Count one hit of ``rule_id``; write the pending count when this rule's minute is up."""
    if not get_settings().get("REDIRECTS_TRACK_HITS"):
        return
    if request is not None and request.META.get(CHECK_REQUEST_META):
        return
    now = time.monotonic()
    with _lock:
        _pending[rule_id] = _pending.get(rule_id, 0) + 1
        last = _last_flush.get(rule_id)
        if last is not None and now - last < FLUSH_SECONDS:
            return
        count = _pending.pop(rule_id)
        _last_flush[rule_id] = now
    _write(rule_id, count)


def _write(rule_id: int, count: int) -> None:
    from .models import Redirect

    try:
        Redirect.objects.filter(pk=rule_id).update(hits=F("hits") + count, last_hit_at=timezone.now())
    except Exception:  # noqa: BLE001 - a count is never worth an error page
        _log_failure(rule_id)


def _log_failure(rule_id: int) -> None:
    global _last_error_log
    now = time.monotonic()
    with _lock:
        if _last_error_log and now - _last_error_log < FLUSH_SECONDS:
            return
        _last_error_log = now
    logger.exception("seo_suite: could not write redirect hit counts (rule %s); counts dropped", rule_id)
