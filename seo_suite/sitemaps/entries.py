"""Extra entries inside a sitemap ``<url>``: images (0.5.0), shared helpers for later kinds.

Google's sitemap extensions put extra elements inside a ``<url>``, each kind in
its own XML namespace. This module holds what every kind needs, so video and
news entries reuse it:

* :func:`entry_url`: turn a value (a URL string, a ``FieldFile``, an object
  with ``loc``) into an absolute ``http(s)`` URL on the sitemap's protocol and
  domain, IRI-encoded like ``<loc>``, or say why it cannot be listed;
* :func:`is_signed_url`: whether a URL carries a storage or CDN signature
  (S3, CloudFront, Google Cloud Storage, Azure SAS), which expires and would
  publish a working credential;
* :data:`ENTRY_NAMESPACES`: the URL-dict key of each kind and the namespace the
  page declares when some ``<url>`` has such entries.

Images (Google, checked 2026-12-15): ``<image:image>`` with ``<image:loc>`` only;
``caption``, ``title``, ``geo_location`` and ``license`` were removed in 2022 and
have no effect, so they are not written. At most 1,000 images per ``<url>``;
images may be on another host (a CDN) when that host is verified too.

Public (SemVer, also exported from ``seo_suite.sitemaps``): :class:`SitemapImage`,
:data:`IMAGE_NAMESPACE`, :data:`MAX_IMAGES_PER_URL`, :class:`UnstableImageURL`,
:func:`is_signed_url`. The rest is internal to the package: later entry kinds
(video, news) build on it.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qsl, urlsplit, urlunsplit

from django.conf import settings
from django.db.models.fields.files import FieldFile
from django.utils.encoding import iri_to_uri
from django.views.decorators.debug import sensitive_variables

logger = logging.getLogger("seo_suite")

__all__ = [
    "IMAGE_NAMESPACE",
    "MAX_IMAGES_PER_URL",
    "SitemapImage",
    "UnstableImageURL",
    "is_signed_url",
    # video entries
    "VIDEO_NAMESPACE",
    # news entries
    "NEWS_NAMESPACE",
]

#: Namespace of Google's image extension.
IMAGE_NAMESPACE = ("image", "http://www.google.com/schemas/sitemap-image/1.1")

#: Namespace of Google's video extension (entries: ``seo_suite.sitemaps.videos``).
VIDEO_NAMESPACE = ("video", "http://www.google.com/schemas/sitemap-video/1.1")

#: Namespace of Google's news extension (entries: ``seo_suite.sitemaps.news``, news sections only).
NEWS_NAMESPACE = ("news", "http://www.google.com/schemas/sitemap-news/0.9")

#: XML namespace of hreflang alternates.
XHTML_NAMESPACE = ("xhtml", "http://www.w3.org/1999/xhtml")

#: ``<image:image>`` elements Google reads per ``<url>``; more are dropped with a warning.
MAX_IMAGES_PER_URL = 1000

#: Longest URL written (Google's limit for ``<loc>``); longer image URLs are dropped.
MAX_URL_LENGTH = 2048

#: URL-dict key -> namespace declared on a page where some URL has a non-empty value.
#: Each entry kind adds its pair next to its collector in
#: ``SeoSitemap._seo_entry_collectors``; the order is the order of the ``xmlns`` attributes.
ENTRY_NAMESPACES: list[tuple[str, tuple[str, str]]] = [
    ("alternates", XHTML_NAMESPACE),
    ("images", IMAGE_NAMESPACE),
    # video entries
    ("videos", VIDEO_NAMESPACE),
    # news entries
    ("news", NEWS_NAMESPACE),
]


@dataclass(frozen=True)
class SitemapImage:
    """One image of a sitemap URL. Only ``loc`` is written; fields may be added later (keyword them)."""

    loc: str


class UnstableImageURL(ValueError):
    """A signed, expiring image URL. Raised under ``DEBUG``; in production the image is dropped."""


class Dropped(Exception):
    """Internal: a value that cannot be listed, with the reason (logged once per item)."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


# -- signed URLs -------------------------------------------------------------------

# Query parameters that alone mark a signed URL (compared lower-case).
_SIGNATURE_PARAMS = frozenset(
    {
        "awsaccessid",
        "awsaccesskeyid",  # S3 SigV2
        "googleaccessid",  # Google Cloud Storage V2
        "ossaccesskeyid",  # Alibaba OSS
        "authorization",  # Backblaze B2
        "hdnts",  # Akamai token auth
        "hdnea",
        "__token__",
        "q-signature",  # Tencent COS
        "q-sign-algorithm",
        "__cld_token__",  # Cloudinary token auth
    }
)
# Prefixes of the S3 SigV4 (and S3-compatible: R2, Spaces, MinIO), GCS V4 and OSS V4 parameters.
_SIGNATURE_PREFIXES = ("x-amz-", "x-goog-", "x-oss-")
_AZURE_SAS_PARAMS = frozenset({"sv", "se", "si", "sp", "sr"})
_EXPIRY_PARAMS = frozenset({"expires", "exp", "e"})
# Video platforms (0.5.0, video entries): Kaltura sessions, and JSON Web Tokens (which carry
# their expiry inside) in these parameters: Mux, Brightcove and similar signed playback.
_CREDENTIAL_PARAMS = frozenset({"ks", "jwt", "access_token"})  # live credentials by name alone
_JWT_PARAMS = frozenset({"token", "auth", "bcov_auth"})
_JWT = re.compile(r"eyJ[\w-]*\.[\w-]+\.[\w-]*")


def is_signed_url(url: str) -> bool:
    """Whether ``url``'s query carries a storage or CDN signature or access token.

    Detected by query parameter names, compared case-insensitively after
    decoding: S3 and S3-compatible storages (any ``X-Amz-*``, SigV2
    ``AWSAccessKeyId``), Google Cloud Storage (``X-Goog-*``, ``GoogleAccessId``),
    Alibaba OSS, Tencent COS, Backblaze B2 (``Authorization``), Akamai
    (``hdnts``, ``__token__``), Cloudinary token auth, CloudFront and similar
    (``Signature`` with ``Expires``, ``Key-Pair-Id`` or ``Policy``), Azure SAS
    (``sig`` with ``sv``, ``se``, ``si``, ``sp`` or ``sr``), edge tokens (``token``
    with ``expires``, ``exp`` or ``e``), ``sig``/``signature`` with one of those,
    Firebase Storage download tokens, Kaltura sessions (``ks``), ``jwt`` and
    OAuth ``access_token`` parameters, and JSON Web Tokens in ``token``,
    ``auth`` or ``bcov_auth`` (Mux, Brightcove). No I/O.

    Not detected: tokens carried in the path (some CDNs) and stable public
    signatures (imgix ``s=``, Cloudinary ``s--...--``), which do not expire.
    Override ``SeoSitemap.is_stable_image_url`` for your own scheme.
    """
    if "?" not in url:
        return False
    parts = urlsplit(url)
    if not parts.query:
        return False
    pairs = [(name.lower(), value) for name, value in parse_qsl(parts.query, keep_blank_values=True)]
    names = {name for name, _value in pairs}
    if _signed_names(names, parts.hostname or ""):
        return True
    # video entries: a session, an access token or a JSON Web Token
    if names & _CREDENTIAL_PARAMS:
        return True
    return any(name in _JWT_PARAMS and _JWT.fullmatch(value) for name, value in pairs)


def _signed_names(names: set[str], host: str) -> bool:
    if names & _SIGNATURE_PARAMS or any(name.startswith(_SIGNATURE_PREFIXES) for name in names):
        return True
    if "signature" in names and names & {"expires", "key-pair-id", "policy"}:
        return True
    if names & {"sig", "signature"} and names & _EXPIRY_PARAMS:  # JW Player and similar URL signing
        return True
    if "sig" in names and names & _AZURE_SAS_PARAMS:
        return True
    return "token" in names and bool(names & _EXPIRY_PARAMS or host == "firebasestorage.googleapis.com")


# -- URL values -----------------------------------------------------------------------

# Characters that need no IRI encoding: such a URL is written as it is (fast path).
_URI_SAFE = re.compile(r"[A-Za-z0-9\-._~:/?#\[\]@!$&'()*+,;=%]*")
# Characters that IDNA 2003 (Python's codec) and UTS 46 (browsers, crawlers) encode differently.
_IDNA_DEVIATIONS = frozenset("\u00df\u03c2\u200c\u200d")
# An IDNA-encoded host name: letters, digits, hyphens and dots only.
_ASCII_HOST = re.compile(r"[A-Za-z0-9.-]+")
# C0 controls, DEL and C1 controls: never part of a usable URL.
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def raw_url(value: Any) -> str | None:
    """The URL string of ``value``: a string, a ``FieldFile`` or an object with a ``loc`` string.

    ``None`` for an empty value (a ``FieldFile`` without a file, ``""``). A
    storage whose ``url()`` raises raises here.
    """
    if value is None:
        return None
    if isinstance(value, FieldFile):
        # ``url`` signs locally on S3-style storages; read it once.
        url = value.url if value.name else None
    elif isinstance(value, str):
        url = value
    else:
        url = getattr(value, "loc", None)
        if url is None and not hasattr(value, "loc"):
            raise Dropped(f"unsupported value of type {type(value).__name__}")
    if url is None:
        return None
    if not isinstance(url, str):
        raise Dropped(f"unsupported value of type {type(url).__name__}")
    return url.strip() or None


def _absolute(url: str, protocol: str, domain: str) -> str:
    if url.startswith("//"):
        return f"{protocol}:{url}"
    if url.startswith("/"):
        return f"{protocol}://{domain}{url}"
    return url


def entry_url(value: Any, protocol: str, domain: str) -> str | None:
    """``value`` as an absolute, IRI-encoded ``http(s)`` URL, or ``None`` when it is empty.

    Root-relative (``/media/a.jpg``) and protocol-relative (``//cdn/a.jpg``) URLs
    are completed with the sitemap's protocol and domain; absolute URLs keep
    their host. The fragment is removed. Raises :class:`Dropped` for other
    schemes (``data:``, ``javascript:``), relative paths without a leading ``/``,
    control characters, credentials (``user:pass@``), a missing or malformed
    host, and URLs longer than :data:`MAX_URL_LENGTH`.
    """
    url = raw_url(value)
    if url is None:
        return None
    if _CONTROL.search(url):
        raise Dropped("control characters")
    url = _absolute(url, protocol, domain)
    try:
        parts, host_changed = _checked_parts(url)
        if parts.fragment or "#" in url or host_changed:
            url = urlunsplit(parts._replace(fragment=""))
        if not _URI_SAFE.fullmatch(url):
            url = iri_to_uri(url)
    except UnicodeError as exc:
        raise Dropped("malformed URL") from exc
    if len(url) > MAX_URL_LENGTH:
        raise Dropped(f"longer than {MAX_URL_LENGTH} characters")
    return url


def _checked_parts(url: str):
    """``(urlsplit(url), host_changed)`` of an absolute ``http(s)`` URL with a plain host.

    A non-ASCII host is IDNA-encoded (``host_changed``), so the written host is
    the one a crawler resolves. :class:`Dropped` otherwise.
    """
    try:
        parts = urlsplit(url)
        _port = parts.port  # raises ValueError when out of range or not a number
    except ValueError as exc:
        raise Dropped("malformed URL") from exc
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        raise Dropped(f"scheme {scheme!r}" if scheme else "relative URL without a leading '/'")
    host = parts.hostname
    if not host:
        raise Dropped("no host")
    if " " in host or "%" in host or "\\" in parts.netloc:
        raise Dropped("malformed host")
    if "@" in parts.netloc:
        raise Dropped("credentials in URL")
    if _port == 0:
        raise Dropped("malformed URL")
    if host.isascii():
        return parts, False
    if any(char in host for char in _IDNA_DEVIATIONS):
        # IDNA 2003 maps these to other letters (straße -> strasse): a different domain.
        raise Dropped("ambiguous international host")
    try:
        ascii_host = host.encode("idna").decode("ascii")
    except UnicodeError as exc:
        raise Dropped("malformed host") from exc
    if not _ASCII_HOST.fullmatch(ascii_host):
        raise Dropped("malformed host")
    netloc = ascii_host if _port is None else f"{ascii_host}:{_port}"
    return parts._replace(netloc=netloc), True


def _redacted(url: str) -> str:
    """Host and the start of the path: enough to find the image, without query, userinfo or tokens."""
    parts = urlsplit(url)
    return f"{parts.hostname}{parts.path[:80]}"


@sensitive_variables("url")
def stable_image(sitemap, url: str) -> bool:
    """``sitemap.is_stable_image_url(url)``; a signed URL raises :class:`UnstableImageURL` under ``DEBUG``."""
    if sitemap.is_stable_image_url(url):
        return True
    if settings.DEBUG:
        raise UnstableImageURL(
            f"{type(sitemap).__name__}.images() returned a signed, expiring URL ({_redacted(url)}). "
            "Serve sitemap images from a public, unsigned URL (for example a storage with "
            "querystring_auth off, or a CDN path); in production such images are dropped."
        )
    raise Dropped("signed, expiring URL")


def _image_loc(sitemap, value, kept: dict, protocol: str, domain: str) -> str | None:
    """The cleaned location of one value, or ``None`` when it is empty or already listed."""
    loc = entry_url(value, protocol, domain)
    if loc is None or loc in kept:
        return None
    if len(kept) == MAX_IMAGES_PER_URL:
        raise _Full
    return loc if stable_image(sitemap, loc) else None


class _Full(Exception):
    """Internal: the URL already holds :data:`MAX_IMAGES_PER_URL` images."""


@sensitive_variables("value", "loc")
def collect_images(sitemap, item, protocol: str, domain: str, location: str | None = None) -> list[SitemapImage]:
    """The images of one sitemap URL: ``sitemap.images(item)`` cleaned, deduplicated and capped.

    Values that cannot be listed are dropped; one warning per item says how many
    and why. A raising ``images()`` (or storage ``url()``) is logged and the item
    is listed without images. :class:`UnstableImageURL` (``DEBUG``) propagates.
    """
    kept: dict[str, SitemapImage] = {}
    dropped: dict[str, int] = {}
    try:
        for value in sitemap.images(item) or ():
            try:
                loc = _image_loc(sitemap, value, kept, protocol, domain)
            except Dropped as exc:
                dropped[exc.reason] = dropped.get(exc.reason, 0) + 1
                continue
            except _Full:
                dropped[f"more than {MAX_IMAGES_PER_URL} images"] = 1
                break
            if loc is not None:
                kept[loc] = SitemapImage(loc)
    except UnstableImageURL:
        raise
    except Exception:  # noqa: BLE001 - a broken images() must not break the sitemap
        logger.exception("seo_suite: images() of sitemap item %r failed; listed without images", item)
        return []
    if dropped:
        reasons = ", ".join(f"{reason} ({count})" if count > 1 else reason for reason, count in dropped.items())
        logger.warning("seo_suite: sitemap item %r: images left out: %s", item, reasons)
    return list(kept.values())


def namespaces_for(urls: list[dict]) -> list[tuple[str, str]]:
    """The extra namespaces a page uses: one per entry kind some URL has."""
    return [namespace for key, namespace in ENTRY_NAMESPACES if any(url.get(key) for url in urls)]
