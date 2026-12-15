"""Batched provider lookups (``Provider.prefetch``), used for one sitemap page at a time.

Before a page is resolved, :func:`prefetch_providers` puts the page's contexts
in one :class:`PrefetchBatch` (``context.batch``) and calls ``prefetch(contexts)``
on every registered provider, once for the whole page. What a provider returns
is kept for it in the batch; its ``provide()`` reads it back with
``context.prefetched(self)``. A batch guarantees:

* every context has the same ``site_id`` and no request;
* the contexts may have different languages (a page with ``i18n``);
* ``prefetched()`` returns the default outside a batch, for a provider whose
  ``prefetch`` returned ``None`` or raised, so ``provide()`` then queries as usual.

The shipped ``PathProvider`` and ``ObjectProvider`` read their rows for every
item with a few ``__in`` queries. Extensions can cut their own ``__in`` lists
with :func:`chunk_size` and :func:`chunked`, below the database's parameter
limit (SQLite: 999 in Django 5.2).
"""

from __future__ import annotations

import logging
from collections.abc import Iterator, Sequence
from typing import Any

from django.db import connections, router

logger = logging.getLogger("seo_suite")

#: Largest ``__in`` list, whatever the database allows.
MAX_CHUNK = 2000


def chunk_size(model) -> int:
    """Values per ``__in`` query for ``model``'s read database, with room for a few more parameters."""
    alias = router.db_for_read(model) or "default"
    limit = connections[alias].features.max_query_params
    if not limit:
        return MAX_CHUNK
    return max(1, min(MAX_CHUNK, limit - 100))


def chunked(values: Sequence, size: int) -> Iterator[Sequence]:
    """``values`` in slices of at most ``size``."""
    for start in range(0, len(values), size):
        yield values[start : start + size]


class PrefetchBatch:
    """The contexts resolved together (one sitemap page) and what each provider prefetched for them."""

    __slots__ = ("_results",)

    def __init__(self) -> None:
        self._results: dict[int, tuple[Any, Any]] = {}

    def set(self, provider, result) -> None:
        if result is not None:
            # The provider is kept with its result, so an ``id()`` cannot be reused meanwhile.
            self._results[id(provider)] = (provider, result)

    def get(self, provider, default=None):
        entry = self._results.get(id(provider))
        if entry is None or entry[0] is not provider:
            return default
        return entry[1]


def prefetch_providers(contexts: list) -> PrefetchBatch | None:
    """Put ``contexts`` in one batch and call every registered provider's ``prefetch`` on it.

    A provider that raises is logged; its items are then resolved one by one.
    """
    if not contexts:
        return None
    from .registry import provider_registry

    batch = PrefetchBatch()
    for context in contexts:
        context.batch = batch
    for provider in provider_registry.get_all():
        prefetch = getattr(provider, "prefetch", None)
        if prefetch is None:
            continue
        try:
            batch.set(provider, prefetch(contexts))
        except Exception:  # noqa: BLE001 - a bad provider must not break the sitemap
            logger.exception("SEO provider %r failed to prefetch a sitemap page", provider)
    return batch
