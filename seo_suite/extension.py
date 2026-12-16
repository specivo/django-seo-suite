"""The public extension surface: every name an extension needs, plus discovery.

Import everything from here::

    from seo_suite.extension import Provider, SeoMetadata, provider_registry, Resolver

Names in ``__all__`` are public and governed by SemVer; the internal module
paths they come from are not. Model base classes (``SeoColumnsMixin``,
``AbstractSeoColumns``, ``AbstractSeoPath``, ``AbstractSeoObject``) are loaded
lazily on first attribute access, because model classes can only be imported
once the app registry is ready. Import them inside your ``models.py`` (or any
code that runs after ``django.setup()``), not at settings-import time.
``AbstractSeoObject`` additionally requires ``django.contrib.contenttypes``.

Extensions register their providers, renderers and schema profiles either:

* from a top-level ``seo_extensions.py`` module in any installed app
  (imported here via ``autodiscover_modules``), or
* by publishing an entry point in the ``seo_suite.extensions`` group. The entry
  point's target must be a module (importing it performs the registration) or a
  zero-argument function (it is called once). A class is not a valid target: it
  is skipped with a warning and never instantiated.

Both paths are idempotent; registration keyed by dotted name tolerates being
run twice. Exceptions raised while discovering are logged, never propagated.
"""

from __future__ import annotations

import inspect
import logging
from importlib import import_module
from typing import TYPE_CHECKING

logger = logging.getLogger("seo_suite")

# Re-export the registration surface so extensions can do a single import.
from .cache import (  # noqa: E402
    connect_object_rule_invalidation,
    connect_path_rule_invalidation,
    invalidate,
    invalidate_instance,
    invalidate_paths,
    paths_generation,
)

# --- purging tables that grow ---
from .maintenance import PurgeResult, PurgeTarget, delete_in_batches, purge_registry  # noqa: E402
from .metadata import UNSET, FinalizedSeoMetadata, HreflangAlt, SeoMetadata  # noqa: E402
from .providers import (  # noqa: E402
    PRECEDENCE_GLOBAL,
    PRECEDENCE_OBJECT,
    PRECEDENCE_PATH,
    PRECEDENCE_SITE,
    PRECEDENCE_VIEW,
    Context,
    Provider,
)
from .providers.registry import provider_registry, renderer_registry  # noqa: E402
from .resolver import BaseResolver, Resolver, get_resolver  # noqa: E402
from .schema.registry import SchemaProfile, build_profiles, schema_registry  # noqa: E402
from .signals import (  # noqa: E402
    seo_cache_invalidate,
    seo_head_rendering,
    seo_metadata_resolved,
)

# --- non-production indexing guard ---
# isort: split
from .guard import apply_indexing_guard, indexing_blocked  # noqa: E402

# --- structured robots directives ---
# isort: split
from .robots import RobotsDirectives, is_noindex  # noqa: E402

# --- headless data ---
# isort: split
from .headless import SCHEMA_VERSION, SeoMetadataView, resolve_data, to_data  # noqa: E402

# --- X-Robots-Tag header ---
# isort: split
from .decorators import set_robots_header, x_robots_tag  # noqa: E402

# --- site-verification meta tags ---
# isort: split
from .verification import verification_tags  # noqa: E402

# --- sitemaps ---
# isort: split
from .sitemaps import SitemapSection, get_sitemap_classes, get_sitemaps, sitemap_sections  # noqa: E402

# --- hidden sitemaps ---
# isort: split
from .sitemaps import HiddenSitemaps, hidden_sitemaps  # noqa: E402

# --- sitemap images ---
# isort: split
from .sitemaps.entries import SitemapImage, UnstableImageURL  # noqa: E402

# --- sitemap videos ---
# isort: split
from .sitemaps.videos import SitemapVideo, UnstableVideoURL  # noqa: E402

# --- sitemap news ---
# isort: split
from .sitemaps.news import SitemapNews  # noqa: E402

# --- seo_check rules ---
# isort: split
from .checking import Finding, Page, Rule, rule_registry  # noqa: E402

if TYPE_CHECKING:  # static view of the lazy names below
    from .admin_actions import PurgeActionsMixin
    from .contrib.base import AbstractSeoColumns
    from .contrib.seoobject.abstract import AbstractSeoObject
    from .contrib.seopath.abstract import AbstractSeoPath
    from .providers.model_mixin import SeoColumnsMixin

# Model base classes, resolved on first access (PEP 562): name -> (module, attribute).
_LAZY = {
    "SeoColumnsMixin": ("seo_suite.providers.model_mixin", "SeoColumnsMixin"),
    "AbstractSeoColumns": ("seo_suite.contrib.base", "AbstractSeoColumns"),
    "AbstractSeoPath": ("seo_suite.contrib.seopath.abstract", "AbstractSeoPath"),
    "AbstractSeoObject": ("seo_suite.contrib.seoobject.abstract", "AbstractSeoObject"),
    # admin mixin: imports django.contrib.admin, so only after setup
    "PurgeActionsMixin": ("seo_suite.admin_actions", "PurgeActionsMixin"),
}

__all__ = [
    # metadata
    "UNSET",
    "HreflangAlt",
    "SeoMetadata",
    "FinalizedSeoMetadata",
    # precedence + providers
    "PRECEDENCE_GLOBAL",
    "PRECEDENCE_SITE",
    "PRECEDENCE_PATH",
    "PRECEDENCE_OBJECT",
    "PRECEDENCE_VIEW",
    "Context",
    "Provider",
    "provider_registry",
    "renderer_registry",
    # resolver
    "BaseResolver",
    "Resolver",
    "get_resolver",
    # schema
    "SchemaProfile",
    "schema_registry",
    "build_profiles",
    # cache invalidation
    "connect_object_rule_invalidation",
    "connect_path_rule_invalidation",
    "invalidate",
    "invalidate_instance",
    "invalidate_paths",
    "paths_generation",
    # signals
    "seo_metadata_resolved",
    "seo_cache_invalidate",
    "seo_head_rendering",
    # model base classes (lazy)
    "SeoColumnsMixin",
    "AbstractSeoColumns",
    "AbstractSeoPath",
    "AbstractSeoObject",
    # discovery
    "autodiscover_extensions",
    # non-production indexing guard
    "indexing_blocked",
    "apply_indexing_guard",
    # structured robots directives
    "RobotsDirectives",
    "is_noindex",
    # headless data
    "to_data",
    "resolve_data",
    "SCHEMA_VERSION",
    "SeoMetadataView",
    # X-Robots-Tag header
    "x_robots_tag",
    "set_robots_header",
    # site-verification meta tags
    "verification_tags",
    # purging tables that grow
    "delete_in_batches",
    "PurgeResult",
    "PurgeTarget",
    "purge_registry",
    "PurgeActionsMixin",
    # sitemaps
    "SitemapSection",
    "get_sitemap_classes",
    "get_sitemaps",
    "sitemap_sections",
    # hidden sitemaps
    "HiddenSitemaps",
    "hidden_sitemaps",
    # sitemap images
    "SitemapImage",
    "UnstableImageURL",
    # sitemap videos
    "SitemapVideo",
    "UnstableVideoURL",
    # sitemap news
    "SitemapNews",
    # seo_check rules
    "Rule",
    "Finding",
    "Page",
    "rule_registry",
]


def __getattr__(name: str):
    try:
        module_path, attr = _LAZY[name]
    except KeyError:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}") from None
    value = getattr(import_module(module_path), attr)
    globals()[name] = value  # cache: later lookups skip __getattr__
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))


_discovered = False


def autodiscover_extensions(force: bool = False) -> None:
    """Import every app's ``seo_extensions`` module and load the entry points (once)."""
    global _discovered
    if _discovered and not force:
        return
    _discovered = True
    _autodiscover_modules()
    _load_entry_points()


def _autodiscover_modules() -> None:
    from django.utils.module_loading import autodiscover_modules

    try:
        autodiscover_modules("seo_extensions")
    except Exception:  # noqa: BLE001 - a broken extension must not break startup
        logger.exception("Error while autodiscovering seo_extensions modules")


def _load_entry_points() -> None:
    try:
        from importlib.metadata import entry_points
    except ImportError:  # pragma: no cover - py<3.8 only
        return

    try:
        eps = entry_points(group="seo_suite.extensions")
    except TypeError:  # pragma: no cover - older importlib.metadata API
        eps = entry_points().get("seo_suite.extensions", [])

    for ep in eps:
        name = getattr(ep, "name", ep)
        try:
            obj = ep.load()
            if inspect.isclass(obj):
                logger.warning(
                    "seo_suite extension entry point %r targets a class (%r); expected a module or a "
                    "zero-argument function. Skipped.",
                    name,
                    obj,
                )
                continue
            if callable(obj):
                obj()
        except Exception:  # noqa: BLE001
            logger.exception("Error loading seo_suite extension entry point %r", name)
