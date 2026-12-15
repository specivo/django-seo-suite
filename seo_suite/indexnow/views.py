"""The key file ``/<KEY>.txt`` that proves to IndexNow engines the site owns its host.

Mounted by ``seo_suite.urls`` through a converter, like the hidden sitemaps: the
pattern matches only the configured key, so with no ``INDEXNOW["KEY"]`` (the
default) or any other ``*.txt`` path it does not match and resolution goes on
to the project's own patterns. No key in the URLconf (Django's DEBUG 404 page
prints only the converter's name), no query, ``X-Robots-Tag: noindex``.
"""

from __future__ import annotations

import hashlib
import hmac

from django.http import Http404, HttpResponse
from django.views import View
from django.views.decorators.debug import sensitive_variables

from .config import indexnow_config

CONVERTER_NAME = "seo_suite_indexnow_key"


def _digest(value: str) -> bytes:
    return hashlib.sha256(value.encode("utf-8")).digest()


class IndexNowKeyConverter:
    """Matches ``<key>.txt`` only for the configured key (constant-time compare); else no match."""

    regex = r"[A-Za-z0-9-]{8,128}\.txt"

    def to_python(self, value: str) -> str:
        config = indexnow_config()
        if not config.enabled or config.key_location:
            # Off, or the owner serves the key file elsewhere (KEY_LOCATION).
            raise ValueError("not the IndexNow key file")
        if not hmac.compare_digest(_digest(value), _digest(f"{config.key}.txt")):
            raise ValueError("not the IndexNow key file")
        return config.key

    def to_url(self, value) -> str:
        value = str(value)
        return value if value.endswith(".txt") else f"{value}.txt"


def register_converter() -> None:
    """Register :class:`IndexNowKeyConverter` once (``seo_suite.urls`` calls it)."""
    from django.urls import converters

    if CONVERTER_NAME not in converters.get_converters():
        converters.register_converter(IndexNowKeyConverter, CONVERTER_NAME)


class IndexNowKeyView(View):
    """``GET``/``HEAD`` ``/<key>.txt``: the key as UTF-8 text. 404 while the indexing guard covers the host."""

    http_method_names = ["get", "head", "options"]

    @sensitive_variables("key")
    def get(self, request, key: str):
        from ..guard import indexing_blocked

        if indexing_blocked(request):
            # A guarded (non-production) host does not prove ownership: engines refuse its submissions.
            raise Http404
        response = HttpResponse(key, content_type="text/plain; charset=utf-8")
        response["X-Robots-Tag"] = "noindex"
        return response
