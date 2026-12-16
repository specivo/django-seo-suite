"""What the JSON-LD validator knows about each schema.org type: a plain data table.

The property lists follow Google Search Central's structured data docs (checked on
2026-12-16): ``required`` misses are errors, ``recommended`` misses are info. A
``required`` entry is a property name, a dotted path (``priceSpecification.price``)
or a tuple of alternatives, one of which must be present. ``url`` and ``date`` name
the properties whose values must be absolute http(s) URLs and ISO 8601 dates.

An extension's :class:`~seo_suite.schema.SchemaProfile` may declare
``jsonld_required``, ``jsonld_recommended``, ``jsonld_url_fields`` and
``jsonld_date_fields`` for its ``type_name``; each one it declares replaces that
list for the type (see :func:`type_table`).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from types import MappingProxyType

__all__ = ["ALIASES", "RETIRED", "TYPES", "TypeSpec", "type_table"]


@dataclass(frozen=True)
class TypeSpec:
    """What the validator checks for one type (see the module docstring)."""

    required: tuple = ()
    recommended: tuple = ()
    url: frozenset = frozenset()
    date: frozenset = frozenset()
    #: Severity of a missing required property: ``warning`` for types whose rich result is retired.
    severity: str = "error"


_ARTICLE = TypeSpec(
    recommended=("headline", "image", "datePublished", "dateModified", "author"),
    url=frozenset({"image", "mainEntityOfPage", "url"}),
    date=frozenset({"datePublished", "dateModified"}),
)

TYPES = MappingProxyType(
    {
        "WebPage": TypeSpec(recommended=("name", "url"), url=frozenset({"url"})),
        "WebSite": TypeSpec(required=("name", "url"), url=frozenset({"url"})),
        "Organization": TypeSpec(
            recommended=("name", "url", "logo"), url=frozenset({"url", "logo", "sameAs"})
        ),
        # Google's profile page: ``alternateName`` may stand in for ``name``.
        "Person": TypeSpec(
            required=(("name", "alternateName"),), recommended=("url",), url=frozenset({"url", "sameAs"})
        ),
        # ``itemListElement`` and its ``ListItem`` elements are checked as a whole (positions, last item).
        "BreadcrumbList": TypeSpec(required=("itemListElement",)),
        "ListItem": TypeSpec(url=frozenset({"item"})),
        "Article": _ARTICLE,
        "Product": TypeSpec(
            required=("name", ("offers", "review", "aggregateRating")),
            recommended=("image", "description", "sku", "brand"),
            url=frozenset({"image", "url"}),
        ),
        "Offer": TypeSpec(
            required=(("price", "priceSpecification.price"), ("priceCurrency", "priceSpecification.priceCurrency")),
            recommended=("availability",),
            url=frozenset({"url"}),
            date=frozenset({"priceValidUntil"}),
        ),
        # FAQ rich results are retired: what they lack is a warning, never an error.
        "FAQPage": TypeSpec(required=("mainEntity",), severity="warning"),
        "Question": TypeSpec(required=("name", "acceptedAnswer"), severity="warning"),
        "Answer": TypeSpec(required=("text",), severity="warning"),
        "ImageObject": TypeSpec(required=(("url", "contentUrl"),), url=frozenset({"url", "contentUrl"})),
        # Google lists ``brand.name`` as recommended for a Product.
        "Brand": TypeSpec(recommended=("name",)),
    }
)  # fmt: skip

#: Subtypes Google documents with the same properties as the type they map to.
ALIASES = MappingProxyType({"NewsArticle": "Article", "BlogPosting": "Article"})

#: Types whose rich result Google stopped showing: valid markup, no rich result.
RETIRED = MappingProxyType(
    {
        "FAQPage": "Google stopped showing FAQ rich results on 7 May 2026",
        "HowTo": "Google stopped showing How-to rich results in September 2023",
    }
)

_ATTRIBUTES = (
    ("jsonld_required", "required", tuple),
    ("jsonld_recommended", "recommended", tuple),
    ("jsonld_url_fields", "url", frozenset),
    ("jsonld_date_fields", "date", frozenset),
)
_cache: tuple[int, MappingProxyType] | None = None
logger = logging.getLogger("seo_suite")


def type_table() -> MappingProxyType:
    """:data:`TYPES` with the attributes registered schema profiles declare merged over it (read-only).

    Rebuilt only when the schema registry changes. A profile whose attributes cannot be
    read is logged and left out: a broken extension must not stop validation.
    """
    global _cache
    from .registry import schema_registry

    version = schema_registry.version
    cached = _cache
    if cached is not None and cached[0] == version:
        return cached[1]
    table = dict(TYPES)
    for profile in schema_registry.profiles():
        try:
            name, declared = _declared(profile)
        except (TypeError, ValueError):
            logger.exception("seo_suite: schema profile %r has unusable jsonld_* attributes; ignored", profile)
            continue
        if name and declared:
            table[name] = replace(table.get(name, TypeSpec()), **declared)
    _cache = (version, MappingProxyType(table))
    return _cache[1]


def _names(value) -> tuple:
    """One name, or an iterable of names; each entry a str (a list or tuple: alternatives)."""
    if isinstance(value, str):
        return (value,)
    entries = []
    for entry in value:
        if isinstance(entry, list | tuple):
            if not entry or not all(isinstance(choice, str) and choice for choice in entry):
                raise TypeError(f"alternatives must be non-empty strings: {entry!r}")
            entries.append(tuple(entry))
        elif isinstance(entry, str) and entry:
            entries.append(entry)
        else:
            raise TypeError(f"a property name must be a non-empty string: {entry!r}")
    return tuple(entries)


def _declared(profile) -> tuple[str, dict]:
    name = getattr(profile, "type_name", "") or ""
    if not isinstance(name, str):
        raise TypeError(f"type_name must be a string, not {name!r}")
    declared = {}
    for attribute, field, kind in _ATTRIBUTES:
        value = getattr(profile, attribute, None)
        if value is not None:
            names = _names(value)
            if kind is frozenset and any(isinstance(entry, tuple) for entry in names):
                raise TypeError(f"{attribute} takes property names, not alternatives")
            declared[field] = kind(names)
    return name, declared
