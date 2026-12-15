"""Resolved SEO metadata as plain, JSON-safe data for headless frontends.

A Next, Nuxt or Astro frontend that renders the HTML itself still needs the
``<head>`` the package would have produced. Three entry points give it that data
without DRF or a GraphQL library:

* :func:`to_data` turns a ``FinalizedSeoMetadata`` into a dict of JSON-safe
  values with a versioned schema (:data:`SCHEMA_VERSION`). Pure: it reads only
  the metadata (no request, no setting).
* :func:`resolve_data` resolves a request (and optionally an object and a
  target ``path``) and returns the data, narrowed by ``HEADLESS_FIELDS``, for a
  project's own API views and serializers.
* :class:`SeoMetadataView` is an opt-in view that serves the same data for
  ``?path=/some/page/``. It resolves the path with ``django.urls.resolve()``
  and asks the target view's ``get_seo_headless_object(request, *args, **kwargs)``
  hook for the object; without that hook it answers with the global, site, path
  and provider layers only (``"partial": true``).

What is never exposed: ``extra_head`` and every other HTML fragment (renderers,
``seo_head_rendering`` receivers), and anything about providers or layers.
The data is what the public ``<head>`` shows.

Schema version 1. Every selected key is present; ``None`` means no value (an
explicit empty ``""`` and an unset value both give ``None``):

==============  ======================================  ==========================
Key             Type                                    From
==============  ======================================  ==========================
``version``     ``1``                                   always present
``title``       str or None                             ``title``
``full_title``  str or None                             ``full_title``
``h1``          str or None                             ``h1``
``description`` str or None                             ``meta_description``
``robots``      str or None                             ``robots`` (as rendered)
``noindex``     bool                                    ``is_noindex(robots)``
``canonical``   str or None                             ``canonical_url``
``hreflang``    list of ``{"lang": str, "href": str}``  ``hreflang``
``og``          dict of str -> JSON value               ``og`` (finalized)
``twitter``     dict of str -> JSON value               ``twitter`` (finalized)
``jsonld``      list of dicts                           ``jsonld`` (the dicts)
``keywords``    str or None (only when selected)        ``meta_keywords``
``title_suffix`` str or None (only when selected)       ``title_suffix``
==============  ======================================  ==========================

``og`` and ``twitter`` keys are the property names without the ``og:`` /
``twitter:`` prefix (``"image"``, ``"title"``, ``"card"``); the values are what
the template renders (strings, or numbers such as ``"image:width"``);
``og["url"]``, ``og["image"]`` and ``twitter["image"]`` are absolute when a host
is known, like ``canonical``. ``SeoMetadataView`` adds ``partial`` (bool) to the
data and answers errors as ``{"error": str}``; those two names are reserved and
never become data keys.

Breaking (raises :data:`SCHEMA_VERSION`, only in a major release of the package):
a key removed or renamed, a type changed (inner ``og``/``twitter``/``hreflang``
types included), a key moved from :data:`DEFAULT_FIELDS` to
:data:`OPTIONAL_FIELDS`, a change to what ``None`` means. Minor: a new key (in
either tuple), a key moved from optional to default, a new ``og``/``twitter``
property.
"""

from __future__ import annotations

import contextlib
import copy
import datetime
import functools
import inspect
import io
import logging
import math
from collections.abc import Iterable, Mapping
from typing import Any
from urllib.parse import unquote_to_bytes

from django.core.exceptions import ObjectDoesNotExist
from django.http import Http404, HttpRequest, HttpResponse, JsonResponse, QueryDict
from django.urls import Resolver404, resolve
from django.utils.cache import patch_cache_control, patch_vary_headers
from django.utils.encoding import repercent_broken_unicode
from django.views import View

from .conf import get_settings
from .context import resolve_seo
from .metadata import UNSET, FinalizedSeoMetadata
from .robots import is_noindex

logger = logging.getLogger("seo_suite")

__all__ = [
    "SCHEMA_VERSION",
    "DEFAULT_FIELDS",
    "OPTIONAL_FIELDS",
    "FIELDS",
    "to_data",
    "resolve_data",
    "SeoMetadataView",
    "RESERVED_KEYS",
]

#: The version of the data schema. Raised on a breaking change (a key removed,
#: renamed or given another type); adding a key does not raise it.
SCHEMA_VERSION = 1

#: Keys returned when neither ``fields`` nor ``HEADLESS_FIELDS`` narrows the set, in output order.
DEFAULT_FIELDS: tuple[str, ...] = (
    "title",
    "full_title",
    "h1",
    "description",
    "robots",
    "noindex",
    "canonical",
    "hreflang",
    "og",
    "twitter",
    "jsonld",
)

#: Keys of the schema that are left out unless asked for by name.
OPTIONAL_FIELDS: tuple[str, ...] = ("keywords", "title_suffix")

#: Every key that can be selected (``version`` is always present and need not be named).
FIELDS: tuple[str, ...] = DEFAULT_FIELDS + OPTIONAL_FIELDS

#: Keys ``SeoMetadataView`` adds around the data; no data key will ever use them.
RESERVED_KEYS = frozenset({"partial", "error"})

# Names that are never exposed, whatever is asked for: they hold HTML.
_NEVER_EXPOSED = frozenset({"extra_head"})

# Longest ``path`` the view accepts (characters, before decoding).
_MAX_PATH_LENGTH = 2048

# Nesting deeper than this in og, twitter or a JSON-LD block is taken for a cycle.
_MAX_DEPTH = 32


# ----------------------------------------------------------------- JSON-safe walk


class _TooDeep(ValueError):
    pass


def _plain_str(value: str) -> str:
    """``value`` as an exact ``str`` (``SafeString`` and other subclasses dropped)."""
    return value if type(value) is str else str.__str__(value)


def _key(key: Any) -> str:
    if type(key) is str:
        return key
    return _plain_str(key if isinstance(key, str) else str(key))


def _json_safe(value: Any, depth: int = 0) -> Any:
    """``value`` with every part turned into a JSON type.

    Lazy and safe strings become ``str``; dates and times ISO 8601; ``Decimal``
    and ``UUID`` ``str``; tuples and sets lists; ``NaN`` and infinities ``None``;
    anything else ``str(value)``, as ``default_serializer`` does.
    """
    kind = type(value)
    if kind in _NATIVE:
        return value
    # Exact types first: an isinstance check against the Mapping ABC is slow.
    if kind is dict or isinstance(value, Mapping):
        return _json_mapping(value, depth)
    if kind is list or isinstance(value, (list, tuple, set, frozenset)):
        return _json_sequence(value, depth)
    return _json_scalar(value)


def _json_mapping(value: Mapping, depth: int) -> dict:
    if depth >= _MAX_DEPTH:
        raise _TooDeep
    # Native keys and values are taken as they are, without a call (the common case).
    return {
        (k if type(k) is str else _key(k)): (v if type(v) in _NATIVE else _json_safe(v, depth + 1))
        for k, v in value.items()
        if v is not UNSET
    }


def _json_sequence(value: Iterable, depth: int) -> list:
    if depth >= _MAX_DEPTH:
        raise _TooDeep
    return [
        item if type(item) in _NATIVE else (None if item is UNSET else _json_safe(item, depth + 1)) for item in value
    ]


# Exact types that are already JSON values.
_NATIVE = frozenset({str, int, bool, type(None)})

# Scalar conversions, tried in order (bool before int: it is an int).
_SCALARS: tuple[tuple[Any, Any], ...] = (
    (str, _plain_str),
    (float, lambda value: float(value) if math.isfinite(value) else None),
    (bool, bool),
    (int, int),
    ((datetime.date, datetime.time), lambda value: value.isoformat()),  # datetime is a date
)


def _json_scalar(value: Any) -> Any:
    """A non-container value as a JSON scalar; ``str(value)`` for lazy strings, ``Decimal``, ``UUID`` and the rest."""
    for types, convert in _SCALARS:
        if isinstance(value, types):
            return convert(value)
    return _plain_str(str(value))


def _text(value: Any) -> str | None:
    """A scalar as a string, or ``None`` for no value (``None``, ``UNSET``, ``""``)."""
    if type(value) is str:
        return value or None
    if value is None or value is UNSET:
        return None
    if isinstance(value, datetime.date):
        text = value.isoformat()
    elif isinstance(value, str):
        text = _plain_str(value)
    else:
        text = _plain_str(str(value))
    return text or None


def _safe_dict(value: Any) -> dict:
    return _json_safe(value) if type(value) is dict or isinstance(value, Mapping) else {}


def _jsonld(value: Any) -> list:
    blocks = []
    for block in value or ():
        if not block:
            continue
        try:
            blocks.append(_json_safe(block))
        except _TooDeep:
            logger.warning("Headless data: dropped a JSON-LD block nested deeper than %d levels", _MAX_DEPTH)
        except Exception:  # noqa: BLE001 - one bad block must not empty the others
            logger.exception("Headless data: dropped a JSON-LD block that could not be read")
    return blocks


def _alt_parts(alt: Any) -> tuple[Any, Any]:
    if isinstance(alt, Mapping):
        return alt.get("lang"), alt.get("href")
    if isinstance(alt, (tuple, list)) and len(alt) == 2:
        return alt[0], alt[1]
    return getattr(alt, "lang", None), getattr(alt, "href", None)


def _hreflang(value: Any) -> list[dict[str, str]]:
    alternates = []
    for alt in value or ():
        lang, href = (_text(part) for part in _alt_parts(alt))
        if lang and href:
            alternates.append({"lang": lang, "href": href})
    return alternates


@functools.lru_cache(maxsize=256)
def _noindex_text(text: str) -> bool:
    return is_noindex(text)


def _noindex(robots: Any) -> bool:
    """``is_noindex(robots)``; a string (what ``resolve()`` leaves) is memoised."""
    return _noindex_text(robots) if type(robots) is str else is_noindex(robots)


# Key -> (attribute name of a text value, or an extractor; the value used when reading fails).
_EXTRACTORS: dict[str, tuple[Any, Any]] = {
    "title": ("title", None),
    "full_title": ("full_title", None),
    "h1": ("h1", None),
    "description": ("meta_description", None),
    "robots": ("robots", None),
    "noindex": (lambda md: _noindex(md.robots), False),
    "canonical": ("canonical_url", None),
    "hreflang": (lambda md: _hreflang(md.hreflang), []),
    "og": (lambda md: _safe_dict(md.og), {}),
    "twitter": (lambda md: _safe_dict(md.twitter), {}),
    "jsonld": (lambda md: _jsonld(md.jsonld), []),
    "keywords": ("meta_keywords", None),
    "title_suffix": ("title_suffix", None),
}


# ------------------------------------------------------------------ field choice


def _explicit_fields(fields: Iterable[str]) -> tuple[str, ...]:
    if isinstance(fields, str):
        raise TypeError("fields must be a list or tuple of key names, not a string")
    names = [name for name in fields if name != "version"]
    refused = sorted({name for name in names if name not in FIELDS} | (set(names) & _NEVER_EXPOSED))
    if refused:
        raise ValueError(f"Unknown or never-exposed headless field(s): {', '.join(map(str, refused))}")
    wanted = set(names)
    return tuple(name for name in FIELDS if name in wanted)


def _configured_fields() -> tuple[str, ...]:
    """``HEADLESS_FIELDS`` as known key names; a malformed value gives the defaults (check E045 reports it)."""
    configured = get_settings()["HEADLESS_FIELDS"]
    if configured is None or isinstance(configured, str) or not isinstance(configured, (list, tuple)):
        return DEFAULT_FIELDS
    wanted = {name for name in configured if isinstance(name, str)}
    return tuple(name for name in FIELDS if name in wanted)


# --------------------------------------------------------------------- public API


def to_data(metadata: FinalizedSeoMetadata, *, fields: Iterable[str] | None = None) -> dict[str, Any]:
    """The resolved metadata as a dict of JSON-safe values (schema :data:`SCHEMA_VERSION`).

    ``fields`` names the keys to return (``version`` is always there); ``None``
    gives :data:`DEFAULT_FIELDS`. The ``HEADLESS_FIELDS`` setting is not read
    here: it applies to :func:`resolve_data` and ``SeoMetadataView``. An unknown
    name, or ``extra_head``, raises ``ValueError``; a string instead of a list
    raises ``TypeError``.

    Pure: this only reads ``metadata``, so plain values cost no query (a value
    whose ``str()`` queries, such as a model instance put into ``og``, would). A value that cannot
    be read is logged on the ``seo_suite`` logger and its key gets its empty
    value (``None``, ``False``, ``[]`` or ``{}``), so a bad value never breaks
    the response. ``json.dumps`` accepts the result as it is.

    Escaping ``</script>`` when a frontend inlines ``jsonld`` in a page is the
    frontend's job.
    """
    selected = DEFAULT_FIELDS if fields is None else _explicit_fields(fields)
    data: dict[str, Any] = {"version": SCHEMA_VERSION}
    for name in selected:
        source, empty = _EXTRACTORS[name]
        try:
            if type(source) is str:  # a text attribute; inlined, this is the hot path
                value = getattr(metadata, source)
                data[name] = (value or None) if type(value) is str else _text(value)
            else:
                data[name] = source(metadata)
        except Exception:  # noqa: BLE001 - bad data must not break the response
            logger.exception("Headless data: could not read %r", name)
            data[name] = copy.copy(empty)
    return data


def resolve_data(
    request=None,
    *,
    obj=None,
    path: str | None = None,
    language: str | None = None,
    fields: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Resolve metadata like ``{% seo_head %}`` would and return :func:`to_data` of it.

    Uses the resolver (and its cache), sends ``seo_metadata_resolved``, and the
    indexing guard applies. ``obj`` is the page's object (its object layer and
    schema profiles apply). ``path`` is the page the data is for, as the browser
    sees it (``/articles/foo/``, no query string): pass it when
    ``request`` is a request to an API endpoint, so path rules, the cache key
    and relative URLs use the page's path, not the endpoint's. It must start
    with a single ``/``, else ``ValueError``. ``language`` defaults to the
    active language, and with ``path`` on a site that uses ``i18n_patterns``, to
    the language of the path's prefix. ``fields`` defaults to the
    ``HEADLESS_FIELDS`` setting.

    The request is used as given (its user and session included), because it is
    the project's own view that calls this: if the data may depend on the user,
    don't cache the response publicly. ``SeoMetadataView`` resolves anonymously.
    """
    target = _parse_path(path) if path is not None else None
    if target is not None and language is None:
        language = _target_language(_path_info(request, target), _urlconf(request))
    with _active_language(language):
        metadata = _resolve(request, obj, target, language)
        return to_data(metadata, fields=_configured_fields() if fields is None else fields)


def _resolve(request, obj, target, language) -> FinalizedSeoMetadata:
    if target is None:
        return resolve_seo(request, obj=obj, language=language)
    if request is not None:
        return resolve_seo(_retarget(request, target), obj=obj, language=language)
    return resolve_seo(None, obj=obj, language=language, path=target)


def _active_language(language: str | None):
    """``translation.override(language)``, or nothing when ``language`` is ``None``."""
    from django.utils import translation

    return contextlib.nullcontext() if language is None else translation.override(language)


def _urlconf(request):
    from django.conf import settings

    return getattr(request, "urlconf", None) or settings.ROOT_URLCONF


# ------------------------------------------------------------------- path parsing


def _has_control(text: str) -> bool:
    return any(ord(char) < 32 or ord(char) == 127 for char in text)


def _refusal(text: str) -> str | None:
    """Why ``text`` (raw or decoded) is not an acceptable path, or ``None``."""
    if not text.startswith("/") or text.startswith("//"):
        return "path must start with a single '/' (no scheme or host)"
    if "\\" in text or "#" in text or "?" in text or _has_control(text):
        return "path contains a backslash, a query string, a fragment or a control character"
    return None


def _parse_path(raw: Any) -> str:
    """Validate and decode a ``path`` value; ``ValueError`` with the reason when it is refused.

    Accepted: a string of at most 2,048 characters that starts with one ``/``
    (no scheme, no host, no ``//``), with no backslash, query string, fragment or
    control character, before and after decoding. Percent escapes are decoded
    once, as a web server decodes a request path.
    """
    if not isinstance(raw, str) or not raw:
        raise ValueError("path is required")
    if len(raw) > _MAX_PATH_LENGTH:
        raise ValueError(f"path is longer than {_MAX_PATH_LENGTH} characters")
    reason = _refusal(raw)
    if reason is None:
        decoded = repercent_broken_unicode(unquote_to_bytes(raw)).decode()
        reason = _refusal(decoded)
    if reason is not None:
        raise ValueError(reason)
    return decoded


def _script_name(request) -> str:
    """The deployment's script prefix as the API request saw it (``""`` at the root)."""
    path, path_info = getattr(request, "path", "") or "", getattr(request, "path_info", "") or ""
    if path_info and path.endswith(path_info):
        return path[: len(path) - len(path_info)]
    return ""


def _path_info(request, path: str) -> str:
    script_name = _script_name(request)
    if script_name and (path == script_name or path.startswith(script_name + "/")):
        return path[len(script_name) :] or "/"
    return path


# Memos of the original request that hold the caller's identity or the API path's result.
_REQUEST_MEMOS = frozenset({"headers", "COOKIES", "_cached_user", "_acached_user"})


def _retarget(request, path: str):
    """A shallow copy of ``request`` (the caller's own) that looks like a GET for ``path``."""
    clone = copy.copy(request)
    path_info = _path_info(request, path)
    clone.path_info = path_info
    clone.path = path
    clone.method = "GET"
    clone.META = {**request.META, "PATH_INFO": path_info, "QUERY_STRING": "", "REQUEST_METHOD": "GET"}
    clone.GET = QueryDict()
    clone.POST = QueryDict()
    clone.resolver_match = None
    for memo in [key for key in clone.__dict__ if key in _REQUEST_MEMOS or key.startswith("_seo_suite")]:
        del clone.__dict__[memo]
    return clone


# What an anonymous page request keeps of the caller's META: the server values
# host and scheme are built from. Client headers come from _client_headers().
_PAGE_META = frozenset({"SERVER_NAME", "SERVER_PORT", "SCRIPT_NAME", "HTTPS", "wsgi.url_scheme"})


def _client_headers() -> list[str]:
    """The request headers (META keys) the answer depends on: ``Host`` and what Django reads by setting.

    Only these are copied into the page request, and the response varies on
    each, so a shared cache never serves one host's absolute URLs to another.
    """
    from django.conf import settings

    keys = ["HTTP_HOST"]
    if settings.USE_X_FORWARDED_HOST:
        keys.append("HTTP_X_FORWARDED_HOST")
    if settings.USE_X_FORWARDED_PORT:
        keys.append("HTTP_X_FORWARDED_PORT")
    if settings.SECURE_PROXY_SSL_HEADER:
        keys.append(settings.SECURE_PROXY_SSL_HEADER[0])
    return keys


def _header_name(meta_key: str) -> str:
    """``HTTP_X_FORWARDED_HOST`` -> ``X-Forwarded-Host``."""
    return meta_key.removeprefix("HTTP_").replace("_", "-").title()


class _PageRequest(HttpRequest):
    """A fresh, anonymous GET request for the target page (no copy of the caller's request)."""

    def __init__(self, request, path: str, path_info: str):
        super().__init__()
        self._base_scheme = request._get_scheme()
        allowed = _PAGE_META.union(_client_headers())
        self.META = {key: value for key, value in request.META.items() if key in allowed}
        self.META.update({"PATH_INFO": path_info, "QUERY_STRING": "", "REQUEST_METHOD": "GET"})
        self.method = "GET"
        self._stream = io.BytesIO()
        self.path = path
        self.path_info = path_info
        if getattr(request, "urlconf", None) is not None:
            self.urlconf = request.urlconf
        self._anonymous()

    def _get_scheme(self):
        return self._base_scheme

    def _anonymous(self) -> None:
        from django.apps import apps

        if apps.is_installed("django.contrib.auth"):
            from django.contrib.auth.models import AnonymousUser

            anonymous = AnonymousUser()
            self.user = anonymous

            async def auser():
                return anonymous

            self.auser = auser
        if apps.is_installed("django.contrib.sessions"):
            from importlib import import_module

            from django.conf import settings

            self.session = import_module(settings.SESSION_ENGINE).SessionStore()


# ------------------------------------------------------------------------- view


def _target_language(path_info: str, urlconf) -> str | None:
    """The language ``i18n_patterns`` would activate for ``path_info``, as ``LocaleMiddleware`` does."""
    from django.conf import settings
    from django.conf.urls.i18n import is_language_prefix_patterns_used
    from django.utils.translation import get_language_from_path

    if not settings.USE_I18N:
        return None
    used, prefixed_default = is_language_prefix_patterns_used(urlconf)
    if not used:
        return None
    return get_language_from_path(path_info) or (None if prefixed_default else settings.LANGUAGE_CODE)


def _requested_language(raw: Any) -> str | None:
    """The ``lang`` parameter when it is one of ``LANGUAGES``; ``ValueError`` otherwise."""
    from django.conf import settings

    if raw in (None, ""):
        return None
    codes = {code for code, _name in settings.LANGUAGES}
    if raw not in codes:
        raise ValueError("lang is not one of the site's languages")
    return raw


def _view_language(request, path_info: str, urlconf) -> str | None:
    """Path prefix, then ``?lang=``, then ``LANGUAGE_CODE``: never the caller's cookie or header."""
    from django.conf import settings

    language = _target_language(path_info, urlconf) or _requested_language(request.GET.get("lang"))
    if language is None and settings.USE_I18N:
        language = settings.LANGUAGE_CODE
    return language


_LOGIN_REQUIRED_MIDDLEWARE = "django.contrib.auth.middleware.LoginRequiredMiddleware"


def _login_required_by_default() -> bool:
    """Whether ``LoginRequiredMiddleware`` (Django 5.1+) or a subclass is in ``MIDDLEWARE``."""
    from django.conf import settings
    from django.utils.module_loading import import_string

    try:
        base = import_string(_LOGIN_REQUIRED_MIDDLEWARE)
    except ImportError:  # Django < 5.1
        return False
    for entry in settings.MIDDLEWARE:
        if entry == _LOGIN_REQUIRED_MIDDLEWARE:
            return True
        try:
            middleware = import_string(entry)
        except ImportError:
            continue
        if isinstance(middleware, type) and issubclass(middleware, base):
            return True
    return False


def _declared_public(match) -> bool:
    """Whether the view class or view function sets ``seo_headless_public = True``."""
    owner = getattr(match.func, "view_class", match.func)
    return getattr(owner, "seo_headless_public", False) is True


def _protected(match) -> bool:
    """Whether the target is behind an access check the headless view would skip.

    With ``LoginRequiredMiddleware`` every view is private unless Django's
    ``login_not_required`` marked it (``login_required = False`` on the view
    function); ``seo_headless_public`` does not override that.

    A class view with Django's ``AccessMixin`` (``LoginRequiredMixin``,
    ``PermissionRequiredMixin``, ``UserPassesTestMixin``) or a decorated view
    (``login_required``, the admin's ``admin_view``, but also ``never_cache`` or
    ``csrf_exempt``: anything with ``__wrapped__``). A view class opts out with
    ``seo_headless_public = True``, which covers its own access mixins and
    decorators on ``dispatch()``, never a decorator on the URL pattern.
    """
    if getattr(match.func, "login_required", True) is not False and _login_required_by_default():
        return True
    view_class = getattr(match.func, "view_class", None)
    wrapped = getattr(match.func, "__wrapped__", None)
    if wrapped is not None and (view_class is None or wrapped is not _dispatch_wrapped(view_class)):
        return True  # a decorator on the URL pattern: the class cannot opt out of it
    if view_class is not None and getattr(view_class, "seo_headless_public", False) is True:
        return False
    if wrapped is not None:
        return True  # a decorator on dispatch() (method_decorator)
    from django.apps import apps

    if view_class is None or not apps.is_installed("django.contrib.auth"):
        return False
    from django.contrib.auth.mixins import AccessMixin

    return issubclass(view_class, AccessMixin)


def _dispatch_wrapped(view_class):
    """What a ``method_decorator`` on ``dispatch`` wraps (``as_view`` copies it onto the view function)."""
    return getattr(getattr(view_class, "dispatch", None), "__wrapped__", None)


def _error(status: int, message: str) -> JsonResponse:
    response = JsonResponse({"error": message}, status=status)
    # An API answer about another path: the redirect manager must not replace it.
    response.seo_suite_no_redirect = True
    return response


class SeoMetadataView(View):
    """Serve the resolved metadata of ``?path=/some/page/`` as JSON (opt-in; add it to your urlconf).

    The path is resolved with ``django.urls.resolve()``; nothing of the target
    view runs except ``setup()`` and its ``get_seo_headless_object(request,
    *args, **kwargs)`` hook (``dispatch()``, ``get()`` and URL-pattern decorators
    never run). The hook returns the object whose public metadata may be shown,
    or ``None`` (a draft, an unpublished or a missing object), which gives 404;
    so does ``Http404``, ``DoesNotExist`` or any other error in the hook (logged).
    Without a hook the answer is 404, unless the view sets ``partial = True``
    and the target view (class or function) sets ``seo_headless_public = True``:
    then it holds the global, site, path-rule and provider layers only and says
    ``"partial": true``. With ``LoginRequiredMiddleware`` only targets marked
    ``login_not_required`` answer. A target behind ``LoginRequiredMixin`` and the other
    access mixins, or wrapped in a decorator, is 404 unless its view class sets
    ``seo_headless_public = True``.

    The target is resolved with a fresh anonymous request: same host and scheme,
    no user, session, cookies or other headers of the caller. The language is
    the path's ``i18n_patterns`` prefix, else the ``lang`` parameter, else
    ``LANGUAGE_CODE``, so the answer depends only on the URL and the host.

    Responses: 200 with the data plus ``partial``; 400 for a missing or
    malformed ``path`` or ``lang``; 404 when the path does not resolve (before
    any query), the target is protected, or the hook declines. 200 responses get
    ``Cache-Control: public, max-age=<max_age>`` and ``Vary`` on ``Host`` and
    each forwarded header Django is set to read. Every response is
    ``X-Robots-Tag: noindex``. CORS and rate limits are the project's.
    """

    http_method_names = ["get", "head", "options"]
    #: Seconds for ``Cache-Control: public, max-age``.
    max_age: int = 0
    #: Answer targets without the hook with the partial layers (``False``: 404).
    partial: bool = False

    def dispatch(self, request, *args, **kwargs):
        response = super().dispatch(request, *args, **kwargs)
        response["X-Robots-Tag"] = "noindex"
        return response

    def get(self, request, *args, **kwargs):
        try:
            path = _parse_path(request.GET.get("path"))
            urlconf = _urlconf(request)
            path_info = _path_info(request, path)
            language = _view_language(request, path_info, urlconf)
        except ValueError as exc:
            return _error(400, str(exc))
        page_request = _PageRequest(request, path, path_info)
        if language is not None:
            page_request.LANGUAGE_CODE = language  # as LocaleMiddleware sets it; it comes from the URL
        with _active_language(language):
            return self._resolve_target(page_request, urlconf, language)

    def _resolve_target(self, page_request, urlconf, language) -> HttpResponse:
        try:
            match = resolve(page_request.path_info, urlconf=urlconf)
        except Resolver404:
            return _error(404, "path does not resolve")
        if _protected(match):
            return _error(404, "no public metadata for this path")
        view_class = getattr(match.func, "view_class", None)
        if not callable(getattr(view_class, "get_seo_headless_object", None)):
            if not (self.partial and _declared_public(match)):
                return _error(404, "no public metadata for this path")
            return self._data_response(resolve_seo(page_request, language=language), partial=True)
        page_request.resolver_match = match
        try:
            view, obj = self._headless_object(view_class, match, page_request)
        except (Http404, ObjectDoesNotExist):
            obj = None
        except Exception:  # noqa: BLE001 - a broken hook gives 404, never a 500 or a partial answer
            logger.exception("Headless data: get_seo_headless_object of %s failed", view_class.__qualname__)
            obj = None
        if obj is None:
            return _error(404, "no public metadata for this path")
        return self._data_response(resolve_seo(page_request, view=view, obj=obj, language=language), partial=False)

    @staticmethod
    def _headless_object(view_class, match, page_request):
        """Instantiate the target view, run ``setup()`` and its hook; ``(view, object or None)``."""
        view = view_class(**getattr(match.func, "view_initkwargs", {}))
        view.setup(page_request, *match.args, **match.kwargs)
        obj = view.get_seo_headless_object(page_request, *match.args, **match.kwargs)
        if inspect.iscoroutine(obj):
            obj.close()
            raise TypeError("get_seo_headless_object must be a plain (not async) method")
        if obj is not None and getattr(view, "object", None) is None:
            view.object = obj  # what get_seo_metadata and the schema profiles of a DetailView read
        return view, obj

    def _data_response(self, metadata, *, partial: bool) -> JsonResponse:
        data = to_data(metadata, fields=_configured_fields())
        data["partial"] = partial
        response = JsonResponse(data)
        patch_cache_control(response, public=True, max_age=max(int(self.max_age), 0))
        patch_vary_headers(response, [_header_name(key) for key in _client_headers()])
        return response
