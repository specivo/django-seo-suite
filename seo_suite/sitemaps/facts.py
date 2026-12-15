"""Facts about one sitemap item or path, for the explain tools (internal).

Each function reads, never writes, and never raises for a project's broken
code: it reports the failure instead.
"""

from __future__ import annotations

import logging
from functools import lru_cache
from urllib.parse import urlsplit

from django.apps import apps
from django.utils import translation

from .base import SeoSitemap, _language
from .lastmod import LASTMOD_FIELD_NAMES

logger = logging.getLogger("seo_suite")

#: Crawlers the robots.txt check asks for (the matcher also applies ``*`` groups).
ROBOTS_TXT_AGENTS = ("Googlebot", "Bingbot")
#: ``SeoPath`` rows listed for one path at most.
MAX_SEO_PATH_ROWS = 20


# -- noindex: the layer that set robots ------------------------------------------------------


def _row_label(model_name: str, rows, site_id, lang, path=None) -> str | None:
    from ..contrib.base import rule_specificity

    rows = list(rows)
    if not rows:
        return None
    best = max(rows, key=lambda row: (rule_specificity(row, site_id, lang), path is None or row.path == path))
    return f"{model_name} #{best.pk} (site {best.site_id or 'all'}, language {best.language or 'all'})"


def _provider_label(provider, context) -> str:
    """The provider's name; for the package's database providers, the row that answered."""
    name = f"provider {type(provider).__module__}.{type(provider).__qualname__} (precedence {provider.priority})"
    lang = context.language or ""
    try:
        if apps.is_installed("seo_suite.contrib.seopath"):
            from ..contrib.seopath.models import SeoPath
            from ..contrib.seopath.provider import PathProvider

            if isinstance(provider, PathProvider) and context.path:
                rows = PathProvider._filtered(SeoPath.objects.filter(path=context.path), context.site_id, lang)
                return _row_label("SeoPath", rows, context.site_id, lang, context.path) or name
        if apps.is_installed("seo_suite.contrib.seoobject"):
            from ..contrib.seoobject.provider import ObjectProvider, _filtered, _target_pk

            if isinstance(provider, ObjectProvider) and _target_pk(context.object) is not None:
                from django.contrib.contenttypes.models import ContentType

                from ..contrib.seoobject.models import SeoObject

                ct = ContentType.objects.get_for_model(context.object)
                rows = _filtered(
                    SeoObject.objects.filter(content_type=ct, object_id=context.object.pk), context.site_id, lang
                )
                return _row_label("SeoObject", rows, context.site_id, lang) or name
    except Exception:  # noqa: BLE001 - the label is a convenience
        logger.debug("seo_suite: could not name the row of %r", provider, exc_info=True)
    return name


def _labelled_layers(resolver, context) -> list[tuple[int, str, object]]:
    from ..providers import PRECEDENCE_GLOBAL, PRECEDENCE_OBJECT, PRECEDENCE_SITE
    from ..providers.registry import provider_registry
    from ..resolver import Resolver

    if not (isinstance(resolver, Resolver) and type(resolver).collect_layers is Resolver.collect_layers):
        return [
            (priority, f"the layer at precedence {priority}", md) for priority, md in resolver.collect_layers(context)
        ]
    layers = [
        (PRECEDENCE_GLOBAL, "SEO_SUITE['DEFAULTS']", resolver.get_global_layer(context)),
        (PRECEDENCE_SITE, f"SEO_SUITE['SITE_DEFAULTS'] (site {context.site_id})", resolver.get_site_layer(context)),
    ]
    for provider in provider_registry.get_all():
        layers.append(
            (provider.priority, _provider_label(provider, context), resolver._safe_provide(provider, context))
        )
    owner = type(context.object).__name__
    layers.append(
        (PRECEDENCE_OBJECT, f"{owner}.get_seo_metadata() (the object's own fields)", resolver.get_object_layer(context))
    )
    return layers


def robots_source(sitemap, item, path, lang, site_id) -> str | None:
    """Which layer set the item's resolved ``robots`` (the highest one with an opinion), or ``None``."""
    from ..metadata import UNSET
    from ..providers import Context
    from ..resolver import get_resolver

    with _language(lang):
        context = Context(
            object=item, path=path, site_id=site_id, language=translation.get_language(), extra={"skip_schema": True}
        )
        try:
            layers = _labelled_layers(get_resolver(), context)
        except Exception:  # noqa: BLE001
            logger.exception("seo_suite: could not collect the layers of %r", item)
            return None
    ordered = sorted(enumerate(layers), key=lambda pair: (pair[1][0], pair[0]))
    winner = None
    for _index, (_priority, label, metadata) in ordered:
        if metadata is not None and getattr(metadata, "robots", UNSET) is not UNSET:
            winner = label
    return winner


# -- lastmod, images, other entries -------------------------------------------------------------------


def lastmod_source(sitemap, item) -> str:
    """Where ``lastmod`` comes from, in words."""
    if sitemap._seo_lastmod_overridden():
        return f"{type(sitemap).__name__}.lastmod()"
    if sitemap.lastmod_field is None:
        return "lastmod_field = None"
    if isinstance(sitemap.lastmod_field, str):
        return f"field {sitemap.lastmod_field!r}"
    for name in LASTMOD_FIELD_NAMES:
        if getattr(item, name, None):
            return f"field {name!r} (detected)"
    return "no field among " + ", ".join(LASTMOD_FIELD_NAMES)


def _describe(value) -> str:
    """A value for the report without its query string (a signature or token must not be printed)."""
    from django.db.models.fields.files import FieldFile

    if isinstance(value, FieldFile):
        return f"file {value.name!r}"
    text = value if isinstance(value, str) else getattr(value, "loc", None)
    if not isinstance(text, str):
        return type(value).__name__
    return text.split("?", 1)[0].split("#", 1)[0][:200]


def image_report(sitemap, item, lang, protocol: str, domain: str) -> list[tuple[str, str]]:
    """``(value, reason)`` for every image value of ``item`` the sitemap leaves out."""
    from .entries import MAX_IMAGES_PER_URL, Dropped, entry_url

    if not isinstance(sitemap, SeoSitemap):
        return []
    with _language(lang):
        try:
            values = list(sitemap.images(item) or ())
        except Exception as exc:  # noqa: BLE001
            return [("images()", f"raised {type(exc).__name__}: the item is listed without images")]
        kept: set[str] = set()
        rejected: list[tuple[str, str]] = []
        for value in values:
            try:
                loc = entry_url(value, protocol, domain)
            except Dropped as exc:
                rejected.append((_describe(value), exc.reason))
                continue
            except Exception as exc:  # noqa: BLE001 - a storage whose url() raises
                rejected.append((_describe(value), f"raised {type(exc).__name__}"))
                continue
            if loc is None:
                continue
            reason = _image_problem(sitemap, loc, kept, MAX_IMAGES_PER_URL)
            if reason:
                rejected.append((_describe(loc), reason))
            else:
                kept.add(loc)
    return rejected


def _image_problem(sitemap, loc: str, kept: set, cap: int) -> str | None:
    if loc in kept:
        return "duplicate"
    if len(kept) >= cap:
        return f"more than {cap:,} images for one URL"
    try:
        stable = sitemap.is_stable_image_url(loc)
    except Exception as exc:  # noqa: BLE001
        return f"is_stable_image_url() raised {type(exc).__name__}"
    return None if stable else "signed, expiring URL: serve it from an unsigned path"


def other_entries(sitemap, url: dict | None) -> list[tuple[str, int]]:
    """``(key, count)`` for entry kinds other than images (video, news) on the URL dict.

    A kind is reported when the URL has such entries or the section opts in
    (overrides the method of that name, e.g. ``videos()``).
    """
    if url is None or not isinstance(sitemap, SeoSitemap):
        return []
    found = []
    for key, _collect in sitemap._seo_entry_collectors:
        if key == "images":
            continue
        count = len(url.get(key) or ())
        if count or getattr(type(sitemap), key, None) is not getattr(SeoSitemap, key, None):
            found.append((key, count))
    return found


def is_future(value, now=None) -> bool:
    """Whether a ``lastmod`` value is later than now (``date``: than today), with or without ``USE_TZ``."""
    import datetime

    from django.conf import settings
    from django.utils import timezone

    now = now or timezone.now()
    try:
        if isinstance(value, datetime.datetime):
            if settings.USE_TZ and timezone.is_naive(value):
                value = timezone.make_aware(value)
            elif not settings.USE_TZ and timezone.is_aware(value):
                value = timezone.make_naive(value)
            return value > now
        if isinstance(value, datetime.date):
            return value > (timezone.localdate(now) if settings.USE_TZ else now.date())
    except (TypeError, ValueError, OverflowError):
        return False
    return False


# -- the path: redirects, robots.txt, SeoPath rows -------------------------------------------------------


def redirect_verdict(target, redact):
    """Whether the path is a redirect source (``seo_suite.contrib.redirects``), as a verdict."""
    from .explain import NOT_CHECKED, PASS, WARNING, Verdict

    if not apps.is_installed("seo_suite.contrib.redirects"):
        return Verdict("redirect", NOT_CHECKED, "Not checked: seo_suite.contrib.redirects is not installed.")
    from ..contrib.redirects import match

    path = target.path.split("?", 1)[0]
    try:
        found = match(path, target.site_id, target.language)
    except Exception as exc:  # noqa: BLE001
        logger.exception("seo_suite: redirect lookup for the explain tools failed")
        return Verdict("redirect", NOT_CHECKED, f"Not checked: the lookup raised {type(exc).__name__}.")
    if found is None:
        return Verdict("redirect", PASS, "No redirect rule answers this path.")
    detail = {"rule_id": found.rule_id, "status": found.status, "target": redact(found.target)}
    if found.is_redirect:
        message = f"Redirect source: {found.status} to {redact(found.target)} (rule #{found.rule_id})."
    else:
        message = f"A redirect rule answers {found.status} (rule #{found.rule_id})."
    return Verdict("redirect", WARNING, message, detail=detail)


@lru_cache(maxsize=8)
def _robots_groups(body: str):
    from ..robots_match import parse

    return parse(body)


def robots_txt_groups(site_id):
    """The parsed robots.txt served for ``site_id`` (one query), or ``None`` when it cannot be read."""
    from ..views import _render_body

    try:
        return _robots_groups(_render_body(site_id))
    except Exception:  # noqa: BLE001
        logger.exception("seo_suite: robots.txt check of the explain tools failed")
        return None


def robots_txt_blocked(site_id, path: str, groups=None) -> list[str]:
    """The crawlers of :data:`ROBOTS_TXT_AGENTS` the stored robots.txt disallows ``path`` for.

    Pass ``groups`` (:func:`robots_txt_groups`) when checking many paths.
    """
    from ..robots_match import is_allowed

    if not path.startswith("/"):
        return []
    if groups is None:
        groups = robots_txt_groups(site_id)
        if groups is None:
            return []
    try:
        return [agent for agent in ROBOTS_TXT_AGENTS if not is_allowed(groups, agent, path)]
    except ValueError:
        return []


def seo_path_rows(path: str) -> list[dict]:
    """Every ``SeoPath`` row for exactly ``path`` (any site, any language), at most :data:`MAX_SEO_PATH_ROWS`."""
    if not apps.is_installed("seo_suite.contrib.seopath"):
        return []
    from ..contrib.seopath.models import SeoPath
    from ..robots import is_noindex

    rows = SeoPath.objects.filter(path=path).order_by("pk")[: MAX_SEO_PATH_ROWS * 2]
    return [
        {
            "id": row.pk,
            "path": row.path,
            "site_id": row.site_id,
            "language": row.language,
            "robots": row.robots,
            "noindex": is_noindex(row.robots),
            "canonical": row.canonical,
            "title": row.title,
        }
        for row in rows
        if row.path == path  # a case-insensitive collation also returns other spellings
    ][:MAX_SEO_PATH_ROWS]


def location_path(canonical, domain: str, fallback: str | None) -> str | None:
    """The path a ``<loc>`` gets: the canonical's on this domain, else ``fallback`` (``get_absolute_url``)."""
    if canonical:
        parts = urlsplit(canonical)
        if not parts.netloc or parts.netloc.lower() == domain.lower():
            path = parts.path or "/"
            return f"{path}?{parts.query}" if parts.query else path
    return fallback
