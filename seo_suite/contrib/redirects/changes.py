"""Cache invalidation when redirect rules change.

Every save and delete of a ``Redirect`` expires the cached lookups (one
generation bump, on commit). Code that changes many rules at once wraps the
work in :func:`bulk_changes`, so the cache is invalidated once at the end
instead of once per row.
"""

from __future__ import annotations

import contextlib
import contextvars

from seo_suite.cache import invalidate_redirects

_bulk: contextvars.ContextVar[bool] = contextvars.ContextVar("seo_suite_redirects_bulk", default=False)

__all__ = ["bulk_changes", "invalidate_redirects"]


@contextlib.contextmanager
def bulk_changes(using=None):
    """Skip the per-row invalidation inside the block; invalidate once when it ends (also on error)."""
    token = _bulk.set(True)
    try:
        yield
    finally:
        _bulk.reset(token)
        invalidate_redirects(using=using)


@contextlib.contextmanager
def suppress_rule_invalidation():
    """Skip the per-row invalidation inside the block; the caller invalidates when something changed."""
    token = _bulk.set(True)
    try:
        yield
    finally:
        _bulk.reset(token)


def on_rule_change(sender, instance, **kwargs) -> None:
    if not _bulk.get():
        invalidate_redirects(using=kwargs.get("using"))
