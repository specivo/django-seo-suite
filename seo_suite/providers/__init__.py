"""Provider contract and the resolution ``Context``.

A *provider* turns a resolution context into a partial :class:`SeoMetadata`.
Providers are merged by the resolver in ascending ``priority`` order, so a
higher priority overrides a lower one per field.

The precedence ladder is public, semver-governed API. Extension packages may
register providers at intermediate priorities (e.g. 35, between PATH and
OBJECT) without the base package having to renumber.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any

from ..metadata import SeoMetadata

# Precedence constants (lower merges first, higher overrides).
PRECEDENCE_GLOBAL = 10
PRECEDENCE_SITE = 20
PRECEDENCE_PATH = 30
PRECEDENCE_OBJECT = 40
PRECEDENCE_VIEW = 50


@dataclass
class Context:
    """Everything a provider may need to resolve metadata for one request.

    ``extra`` is a free-form dict for hints between the caller and providers.
    Keys the package itself reads:

    * ``"skip_schema"``: when true, ``SeoModelMixin`` and ``SeoViewMixin`` build
      no JSON-LD. ``SeoSitemap`` sets it, because a sitemap needs only the
      canonical and the robots value, not the schema profiles (which may query
      related objects).

    ``batch`` is set when the context is resolved together with others (one
    sitemap page); read what your provider's ``prefetch`` returned for it with
    :meth:`prefetched`.
    """

    request: Any = None
    view: Any = None
    object: Any = None
    path: str | None = None
    site_id: int | None = None
    language: str | None = None
    extra: dict | None = None
    batch: Any = None

    def __post_init__(self):
        if self.path is None and self.request is not None:
            self.path = getattr(self.request, "path", None)

    def prefetched(self, provider, default=None):
        """What ``provider.prefetch`` returned for this context's batch, else ``default``.

        ``default`` also outside a batch, and when the provider's ``prefetch``
        returned ``None`` or raised: ``provide`` should then query as usual.
        """
        if self.batch is None or self.request is not None:
            return default
        return self.batch.get(provider, default)


class Provider(ABC):
    """Base class for registry-registered providers.

    Context-derived providers (the view and model mixins) are not registered
    here; the resolver discovers them from the :class:`Context` directly.
    """

    priority: int = PRECEDENCE_GLOBAL
    #: Set to ``False`` when the provider's output depends on something the
    #: resolution cache key does not capture (the user, a cookie, the time of
    #: day, an external API). While any registered provider is not cacheable,
    #: the resolver skips the resolution cache entirely: nothing is read from
    #: it and nothing is written to it.
    cacheable: bool = True

    @abstractmethod
    def provide(self, context: Context) -> SeoMetadata | None:
        """Return partial metadata, or ``None`` to abstain."""
        raise NotImplementedError

    def prefetch(self, contexts: list[Context]) -> Any:  # noqa: B027 - optional hook
        """Optional: load what ``provide`` needs for many contexts at once (0.5.0).

        ``SeoSitemap`` calls it once per page, before resolving the page's items,
        with every context of the page. They share one ``site_id``, have no
        request and may differ in language. Return whatever ``provide`` needs
        (for example rows keyed by path); ``provide`` reads it back with
        ``context.prefetched(self)``. The result must equal what ``provide``
        would find on its own. The default returns ``None``: nothing prefetched,
        ``provide`` runs as usual. An exception is logged and the page's items
        are resolved one by one.
        """
        return None
