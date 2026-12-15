"""Template tags that render the resolved metadata into ``<head>``.

``{% seo_head %}`` renders the whole block; granular tags render one piece each.
All read the finalized metadata from the template context (``seo``) or
``request.seo``, resolving on the spot as a last resort.
"""

from __future__ import annotations

import logging

from django import template
from django.utils.safestring import mark_safe

from ..context import attach_seo
from ..metadata import FinalizedSeoMetadata
from ..providers.registry import renderer_registry
from ..schema import render_jsonld_blocks
from ..signals import seo_head_rendering

register = template.Library()
logger = logging.getLogger("seo_suite")


def _get_seo(context) -> FinalizedSeoMetadata | None:
    """Resolve the metadata for the current template context."""
    seo = context.get("seo")
    if seo is not None:
        # SimpleLazyObject from the context processor resolves on access.
        return seo
    request = context.get("request")
    if request is not None:
        return attach_seo(request)
    return None


def _collect_extra_head(context, seo) -> list:
    """Gather extra head fragments from metadata, renderers and ``seo_head_rendering``.

    A renderer or receiver that raises is logged on the ``seo_suite`` logger and
    skipped, so it can never break the page.
    """
    fragments: list = []
    if seo is not None and getattr(seo, "extra_head", None):
        fragments.extend(seo.extra_head)
    request = context.get("request")
    for renderer in renderer_registry.get_all():
        try:
            fragment = renderer(request, seo)
        except Exception:  # noqa: BLE001 - a bad renderer must not break the page
            logger.exception("SEO head renderer %r failed", renderer)
            continue
        if fragment:
            fragments.append(mark_safe(fragment))
    responses = seo_head_rendering.send_robust(sender=None, request=request, metadata=seo)
    for receiver, result in responses:
        if isinstance(result, Exception):
            logger.error("seo_head_rendering receiver %r failed", receiver, exc_info=result)
            continue
        if not result:
            continue
        if isinstance(result, (list, tuple)):
            fragments.extend(mark_safe(r) for r in result if r)
        else:
            fragments.append(mark_safe(result))
    return fragments


@register.inclusion_tag("seo_suite/head.html", takes_context=True)
def seo_head(context):
    seo = _get_seo(context)
    return {
        "seo": seo,
        "jsonld_blocks": render_jsonld_blocks(getattr(seo, "jsonld", None)) if seo else [],
        "extra_fragments": _collect_extra_head(context, seo),
        "verification_tags": _verification_tags(context),
    }


@register.inclusion_tag("seo_suite/_title.html", takes_context=True)
def seo_title(context):
    return {"seo": _get_seo(context)}


@register.inclusion_tag("seo_suite/_meta.html", takes_context=True)
def seo_meta(context):
    return {"seo": _get_seo(context)}


@register.inclusion_tag("seo_suite/_canonical.html", takes_context=True)
def seo_canonical(context):
    return {"seo": _get_seo(context)}


@register.inclusion_tag("seo_suite/_hreflang.html", takes_context=True)
def seo_hreflang(context):
    return {"seo": _get_seo(context)}


@register.inclusion_tag("seo_suite/_opengraph.html", takes_context=True)
def seo_opengraph(context):
    return {"seo": _get_seo(context)}


@register.inclusion_tag("seo_suite/_twitter.html", takes_context=True)
def seo_twitter(context):
    return {"seo": _get_seo(context)}


@register.inclusion_tag("seo_suite/_jsonld.html", takes_context=True)
def seo_jsonld(context):
    seo = _get_seo(context)
    return {"jsonld_blocks": render_jsonld_blocks(getattr(seo, "jsonld", None)) if seo else []}


@register.inclusion_tag("seo_suite/_extra_head.html", takes_context=True)
def seo_extra_head(context):
    seo = _get_seo(context)
    return {"extra_fragments": _collect_extra_head(context, seo)}


# --- site-verification meta tags (see seo_suite/verification.py) ---


def _verification_tags(context) -> tuple:
    """Validated verification ``(name, content)`` pairs; nothing if building them fails.

    Independent of the resolved metadata, so the tags render even when resolution
    failed or the indexing guard is on.
    """
    from ..verification import verification_tags

    try:
        return verification_tags(context.get("request"))
    except Exception:  # noqa: BLE001 - verification tags must never break the page
        logger.exception("Rendering the site-verification tags failed")
        return ()


@register.inclusion_tag("seo_suite/_verification.html", takes_context=True)
def seo_verification(context):
    return {"verification_tags": _verification_tags(context)}
