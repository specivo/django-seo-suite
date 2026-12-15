"""Build on-page ``hreflang`` alternates from the same source as sitemaps.

``build_hreflang_alternates`` uses Django's ``translate_url`` so it works with
``i18n_patterns``: for a path it produces one ``HreflangAlt`` per configured
language (plus an optional ``x-default``). Use it from a view's
``get_seo_metadata`` to populate ``hreflang``; the ``{% seo_hreflang %}`` tag and
the sitemap alternates then agree because both derive from ``LANGUAGES``.

URLs are made absolute like the canonical (``CANONICAL_DOMAIN``,
``FORCE_HTTPS_CANONICAL``, else the request host); without a request and
without ``CANONICAL_DOMAIN`` they stay relative paths.
"""

from __future__ import annotations

from django.conf import settings as django_settings

from .canonical import absolutize
from .conf import get_settings
from .metadata import HreflangAlt
from .providers import Context


def build_hreflang_alternates(path, request=None, *, languages=None, include_x_default=None):
    from django.urls import translate_url

    if languages is None:
        languages = [code for code, _name in getattr(django_settings, "LANGUAGES", [])]
    if include_x_default is None:
        include_x_default = get_settings()["HREFLANG_X_DEFAULT"]

    context = Context(request=request)

    def _abs(url: str) -> str:
        # Same rules as the canonical: CANONICAL_DOMAIN, FORCE_HTTPS_CANONICAL,
        # then the request host. Without either, the path stays relative.
        return absolutize(url, context)

    alternates = [HreflangAlt(code, _abs(translate_url(path, code))) for code in languages]

    if include_x_default:
        default_lang = getattr(django_settings, "LANGUAGE_CODE", None)
        if default_lang:
            alternates.append(HreflangAlt("x-default", _abs(translate_url(path, default_lang))))
    return alternates
