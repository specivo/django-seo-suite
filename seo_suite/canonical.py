"""Absolute-URL building, honoring the CANONICAL_DOMAIN / HTTPS settings.

``make_canonicalizer(context)`` returns a callable that turns a path (or already
absolute URL) into the canonical absolute URL for the current request/site.
``absolutize(url, context)`` is the one-shot form used for every other URL the
package emits (social images, JSON-LD URLs, hreflang alternates), so all of
them follow ``CANONICAL_DOMAIN`` and ``FORCE_HTTPS_CANONICAL`` the same way.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit, urlunsplit

from .conf import get_settings


def _is_absolute(url: str) -> bool:
    """True for a URL with a scheme or a protocol-relative ``//host/...`` URL."""
    return url.startswith("//") or bool(urlsplit(url).scheme)


def _canonicalize_absolute(url: str, force_https: bool) -> str:
    """Keep an absolute URL's host; with ``force_https`` pin its scheme to https."""
    if url.startswith("//"):
        # Protocol-relative: keep the host; pin the scheme only when forced.
        return f"https:{url}" if force_https else url
    if force_https:
        parts = urlsplit(url)
        if parts.scheme == "http":
            return urlunsplit(("https", *parts[1:]))
    return url


def _canonical_host(domain: str | None, request) -> str | None:
    """``CANONICAL_DOMAIN`` if set, else the request host, else ``None``."""
    return domain or (request.get_host() if request is not None else None)


def _canonical_scheme(force_https: bool, request) -> str:
    """https when forced or without a request; otherwise the request's scheme."""
    if force_https or request is None:
        return "https"
    return "https" if request.is_secure() else "http"


def _canonical_path(url: str) -> str:
    """The relative URL as a root-relative path (leading slash added if missing)."""
    return url if url.startswith("/") else "/" + url


def make_canonicalizer(context):
    settings = get_settings()
    domain = settings["CANONICAL_DOMAIN"]
    force_https = settings["FORCE_HTTPS_CANONICAL"]
    request = getattr(context, "request", None)

    def canonicalize(url: str) -> str:
        if not url:
            return url
        if _is_absolute(url):
            return _canonicalize_absolute(url, force_https)
        host = _canonical_host(domain, request)
        if not host:
            # Nothing to build an absolute URL from; return the path unchanged.
            return url
        return f"{_canonical_scheme(force_https, request)}://{host}{_canonical_path(url)}"

    return canonicalize


def absolutize(url: Any, context=None) -> Any:
    """Make ``url`` absolute with :func:`make_canonicalizer`.

    Only non-empty strings are touched: ``None``, ``""``, dicts (e.g. an
    ``ImageObject``) and other values are returned unchanged, and so are
    ``data:`` URLs. An absolute URL keeps its host; a relative one gets the
    ``CANONICAL_DOMAIN`` or the request host. With neither (no request and no
    ``CANONICAL_DOMAIN``) a relative URL is returned unchanged.
    """
    if not isinstance(url, str) or not url or url[:5].lower() == "data:":
        return url
    return make_canonicalizer(context)(url)
