"""The built-in JSON-LD schema-profile library.

Profiles registered here are available to every project out of the box::

    class Article(SeoModelMixin, models.Model):
        SEO_SCHEMA_PROFILES = ["Article", "BreadcrumbList"]

Each profile builds a JSON-LD dict from conventional object attributes. An
object may also implement ``get_schema_data(key, context) -> dict`` to supply or
override fields for a given profile, and ``get_breadcrumbs()`` / ``get_faqs()``
for the list-shaped profiles.

Profiles intentionally do NOT call ``get_seo_metadata`` (that would recurse);
they read object fields directly.
"""

from __future__ import annotations

import datetime
import inspect
import logging
from typing import Any

from ..canonical import _is_absolute, absolutize
from .registry import SchemaProfile, schema_registry

logger = logging.getLogger("seo_suite")

SCHEMA_CONTEXT = "https://schema.org"


def _isoformat(value: Any) -> Any:
    if isinstance(value, (datetime.date, datetime.datetime)):
        return value.isoformat()
    return value


def _read(obj: Any, *names: str) -> Any:
    """First non-empty attribute among ``names`` (calling 0-arg callables)."""
    from ..providers.model_mixin import _resolve_source

    if obj is None:
        return None
    for name in names:
        value = _resolve_source(obj, name)
        if value not in (None, ""):
            return value
    return None


def _hook_takes_context(hook) -> bool:
    """True when ``hook`` accepts ``(key, context)``; False when it only takes ``(key)``.

    Decided from the signature once, instead of retrying on ``TypeError`` (which
    would also swallow a ``TypeError`` raised inside the hook and call it twice).
    Two or more positional parameters, or ``*args``, mean ``(key, context)``.
    """
    try:
        params = inspect.signature(hook).parameters.values()
    except (TypeError, ValueError):  # builtins / C callables without a signature
        return True
    positional = 0
    for param in params:
        if param.kind is inspect.Parameter.VAR_POSITIONAL:
            return True
        if param.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD):
            positional += 1
    return positional >= 2


def _call_hook(obj: Any, name: str, key: str, context) -> Any:
    """Call ``obj.<name>`` with ``(key, context)`` or ``(key)``; log and return ``None`` on error."""
    hook = getattr(obj, name, None)
    if not callable(hook):
        return None
    try:
        if _hook_takes_context(hook):
            return hook(key, context)
        return hook(key)
    except Exception:  # noqa: BLE001 - a bad hook must not break the page
        logger.exception("%s(%r) on %r failed", name, key, obj)
        return None


def _schema_overrides(obj: Any, key: str, context) -> dict:
    """Fields from the optional ``get_schema_data(key[, context])`` hook (else ``{}``)."""
    return _call_hook(obj, "get_schema_data", key, context) or {}


def _schema_image(obj: Any, key: str, context) -> Any:
    """Optional ``get_schema_image(key[, context])`` hook value for ``key`` (else ``None``).

    Returned verbatim — a string URL, an ``ImageObject`` dict, or a list of
    either. The ``key`` argument lets a project switch images on per profile by
    returning a value only for the keys it wants. Heavy hooks (thumbnail
    backends, dimension probes) run at resolve time, so the value rides the
    object resolution cache when ``CACHE_TTL`` is enabled.
    """
    return _call_hook(obj, "get_schema_image", key, context)


def _canonical(obj: Any, context) -> Any:
    url = _read(obj, "get_absolute_url")
    if not url:
        return None
    return absolutize(url, context)


def _site_url(context) -> str | None:
    """Absolute home URL from ``CANONICAL_DOMAIN`` or the request, else ``None``."""
    url = absolutize("/", context)
    return url if _is_absolute(url) else None


class _BaseProfile(SchemaProfile):
    type_name: str = ""

    def base(self) -> dict:
        return {"@context": SCHEMA_CONTEXT, "@type": self.type_name}

    def build(self, obj, context) -> dict | None:
        data = self.base()
        self.populate(data, obj, context)
        image = _schema_image(obj, self.key, context)
        if image not in (None, "", []):
            data["image"] = image
        data.update(_schema_overrides(obj, self.key, context))
        return data if self._is_meaningful(data) else None

    def populate(self, data: dict, obj, context) -> None:  # pragma: no cover - overridden
        pass

    def _is_meaningful(self, data: dict) -> bool:
        # More than just @context/@type means we have something to emit.
        return len(data) > 2


class WebPageProfile(_BaseProfile):
    key = "WebPage"
    type_name = "WebPage"

    def populate(self, data, obj, context):
        name = _read(obj, "seo_title", "title", "name", "headline")
        if name:
            data["name"] = name
        desc = _read(obj, "meta_description", "description", "summary", "excerpt")
        if desc:
            data["description"] = desc
        url = _canonical(obj, context)
        if url:
            data["url"] = url

    def _is_meaningful(self, data):
        return True  # WebPage is always reasonable to emit


class WebSiteProfile(_BaseProfile):
    key = "WebSite"
    type_name = "WebSite"

    def populate(self, data, obj, context):
        from ..conf import get_settings

        og = get_settings()["DEFAULTS"].get("og", {}) or {}
        name = og.get("site_name") or _read(obj, "site_name")
        if name:
            data["name"] = name
        url = _site_url(context)
        if url:
            data["url"] = url

    def _is_meaningful(self, data):
        return True


class OrganizationProfile(_BaseProfile):
    key = "Organization"
    type_name = "Organization"

    def populate(self, data, obj, context):
        from ..conf import get_settings

        og = get_settings()["DEFAULTS"].get("og", {}) or {}
        name = og.get("site_name") or _read(obj, "name")
        if name:
            data["name"] = name
        url = _site_url(context)
        if url:
            data["url"] = url


class PersonProfile(_BaseProfile):
    key = "Person"
    type_name = "Person"

    def populate(self, data, obj, context):
        name = _read(obj, "full_name", "name", "get_full_name")
        if name:
            data["name"] = name
        url = _canonical(obj, context)
        if url:
            data["url"] = url


class BreadcrumbListProfile(_BaseProfile):
    key = "BreadcrumbList"
    type_name = "BreadcrumbList"

    def populate(self, data, obj, context):
        crumbs = _read(obj, "get_breadcrumbs", "breadcrumbs")
        if not crumbs:
            return
        items = []
        for position, crumb in enumerate(crumbs, start=1):
            name, url = self._crumb_parts(crumb)
            if not name:
                continue
            element = {"@type": "ListItem", "position": position, "name": name}
            if url:
                element["item"] = absolutize(url, context)
            items.append(element)
        if items:
            data["itemListElement"] = items

    @staticmethod
    def _crumb_parts(crumb):
        if isinstance(crumb, dict):
            return crumb.get("name"), crumb.get("url") or crumb.get("item")
        if isinstance(crumb, (list, tuple)) and len(crumb) >= 2:
            return crumb[0], crumb[1]
        return None, None

    def _is_meaningful(self, data):
        return "itemListElement" in data


class ArticleProfile(_BaseProfile):
    key = "Article"
    type_name = "Article"

    def populate(self, data, obj, context):
        headline = _read(obj, "headline", "title", "name")
        if headline:
            data["headline"] = headline
        desc = _read(obj, "meta_description", "description", "summary", "excerpt")
        if desc:
            data["description"] = desc
        image = _read(obj, "og_image", "image", "cover_image", "thumbnail")
        if image:
            data["image"] = absolutize(image, context)
        published = _read(obj, "date_published", "published_at", "published", "pub_date", "created")
        if published:
            data["datePublished"] = _isoformat(published)
        modified = _read(obj, "date_modified", "modified", "updated_at", "updated")
        if modified:
            data["dateModified"] = _isoformat(modified)
        author = _read(obj, "author_name", "author")
        if author:
            data["author"] = {"@type": "Person", "name": str(author)}
        url = _canonical(obj, context)
        if url:
            data["mainEntityOfPage"] = url


class FAQPageProfile(_BaseProfile):
    key = "FAQPage"
    type_name = "FAQPage"

    def populate(self, data, obj, context):
        faqs = _read(obj, "get_faqs", "faqs")
        if not faqs:
            return
        entities = []
        for faq in faqs:
            question, answer = self._faq_parts(faq)
            if not (question and answer):
                continue
            entities.append(
                {
                    "@type": "Question",
                    "name": question,
                    "acceptedAnswer": {"@type": "Answer", "text": answer},
                }
            )
        if entities:
            data["mainEntity"] = entities

    @staticmethod
    def _faq_parts(faq):
        if isinstance(faq, dict):
            return faq.get("question") or faq.get("q"), faq.get("answer") or faq.get("a")
        if isinstance(faq, (list, tuple)) and len(faq) >= 2:
            return faq[0], faq[1]
        return None, None

    def _is_meaningful(self, data):
        return "mainEntity" in data


class ProductProfile(_BaseProfile):
    key = "Product"
    type_name = "Product"

    def populate(self, data, obj, context):
        name = _read(obj, "name", "title")
        if name:
            data["name"] = name
        desc = _read(obj, "meta_description", "description", "summary")
        if desc:
            data["description"] = desc
        image = _read(obj, "og_image", "image", "cover_image")
        if image:
            data["image"] = absolutize(image, context)
        sku = _read(obj, "sku")
        if sku:
            data["sku"] = sku
        brand = _read(obj, "brand")
        if brand:
            data["brand"] = {"@type": "Brand", "name": str(brand)}
        price = _read(obj, "price")
        if price is not None:
            offer = {"@type": "Offer", "price": str(price)}
            currency = _read(obj, "currency", "price_currency")
            if currency:
                offer["priceCurrency"] = currency
            availability = _read(obj, "availability")
            if availability:
                offer["availability"] = availability
            data["offers"] = offer


_FREE_PROFILES = [
    WebPageProfile(),
    WebSiteProfile(),
    OrganizationProfile(),
    PersonProfile(),
    BreadcrumbListProfile(),
    ArticleProfile(),
    FAQPageProfile(),
    ProductProfile(),
]

for _profile in _FREE_PROFILES:
    schema_registry.register(_profile)
