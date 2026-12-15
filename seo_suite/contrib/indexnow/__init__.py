"""IndexNow queue: saves and deletes of the sitemap sections' models wait in a table until sent.

Install ``"seo_suite.contrib.indexnow"`` and run ``manage.py migrate``. With
``SEO_SUITE["INDEXNOW"]["KEY"]`` set, a save of a model behind a public sitemap
section queues ``(section, object)`` after the transaction commits (one insert,
no network); deleting an item the sitemap lists queues its URL. ``manage.py
seo_indexnow send`` (from cron) or the admin action "Send one batch now" posts
the queue. Without a key the app does nothing.

Public names: :func:`enqueue_object`, :func:`enqueue_url` (queue changes the
signals do not see, such as ``QuerySet.update``), :func:`send` and
:func:`send_batch`, :class:`SendReport`. They load lazily (PEP 562) because they
import the model.
"""

from __future__ import annotations

__all__ = ["SendReport", "enqueue_object", "enqueue_url", "send", "send_batch"]


def __getattr__(name: str):
    if name in ("enqueue_object", "enqueue_url"):
        from . import enqueue

        return getattr(enqueue, name)
    if name in ("SendReport", "send", "send_batch"):
        from . import sending

        return getattr(sending, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
