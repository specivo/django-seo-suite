"""``RobotsTagMiddleware``: the ``X-Robots-Tag`` response header.

Add it to ``MIDDLEWARE`` (high in the list, so that it also sees responses that
other middleware return early, and below ``UpdateCacheMiddleware`` so that the
header is stored with cached pages)::

    MIDDLEWARE = [
        "django.middleware.security.SecurityMiddleware",
        "seo_suite.middleware.RobotsTagMiddleware",
        # ...
    ]

Per response, the first step that applies wins:

1. **Indexing guard** (``SEO_SUITE["INDEXING_GUARD"]``, see :mod:`seo_suite.guard`):
   ``X-Robots-Tag: noindex, nofollow`` on every response, HTML or not, any status.
   When the application already set the header, the two are combined with the
   restrictive rule of :class:`~seo_suite.robots.RobotsDirectives` (``noarchive``
   becomes ``noindex, nofollow, noarchive``). An app value scoped to one crawler
   (``googlebot: ...``) is replaced by the guard value.
2. **A header the application set** (in the view, with
   :func:`seo_suite.decorators.x_robots_tag`, or in another middleware) is left alone.
3. **Status not 2xx**: nothing is added (crawlers ignore the header on redirects,
   and error pages need none).
4. **The first matching entry of** ``ROBOTS_HEADER_RULES``: a regex searched in
   ``request.path_info``, optionally narrowed to some media types.
5. ``ROBOTS_HEADER_FROM_METADATA`` **on**, an HTML response, and metadata already
   resolved for this request (by ``{% seo_head %}`` or ``SeoViewMixin``): the
   page's robots value, unless it only says ``index, follow``. This step never
   resolves anything itself.

File and streaming responses get the header like any other; their body is never
read. A response returned by a middleware listed above this one never passes
through it.

The middleware works under WSGI and ASGI. It adds no database query. If a step
fails, the error is logged on the ``seo_suite`` logger. Once the guard applies,
a failure still sends ``noindex, nofollow``; any other failure leaves the
response as it was.
"""

from __future__ import annotations

import logging
from functools import lru_cache

from asgiref.sync import iscoroutinefunction, markcoroutinefunction

from .conf import get_settings
from .context import get_attached
from .guard import GUARD_DIRECTIVES, GUARD_ROBOTS, indexing_blocked
from .robots import RobotsDirectives, _crawler_scoped
from .robots_header import HEADER, get_rules, media_type, metadata_header_value

logger = logging.getLogger("seo_suite")

__all__ = ["HEADER", "RobotsTagMiddleware"]


def _combine(existing: str | None) -> str:
    """The guard directives combined with an app-set ``existing`` value.

    The two are combined with the restrictive rule of
    :class:`~seo_suite.robots.RobotsDirectives`, so ``noindex, nofollow`` is never
    doubled and an app ``index, follow`` cannot weaken it. A value scoped to one
    crawler (``googlebot: noarchive``) is replaced, not joined: one line mixing
    scoped and unscoped rules is read differently by different crawlers, and the
    guard value alone is the most restrictive.
    """
    if not existing:
        return GUARD_ROBOTS
    return _combine_cached(existing)


@lru_cache(maxsize=128)
def _combine_cached(existing: str) -> str:
    # Apps set few distinct values; parsing one costs about 5 µs.
    if _crawler_scoped(existing):
        return GUARD_ROBOTS
    return (GUARD_DIRECTIVES | RobotsDirectives.parse(existing)).serialise(header_safe=True)


def _rule_value(request, response) -> str | None:
    """Step 4: the value of the first rule matching the path (and media type)."""
    rules = get_rules()
    if not rules:
        return None
    path = request.path_info
    response_type = None
    for rule in rules:
        if not rule.pattern.search(path):
            continue
        if rule.narrowed:
            if response_type is None:
                response_type = media_type(response)
            if not rule.matches_type(response_type):
                continue
        return rule.value
    return None


def _metadata_value(request, response) -> str | None:
    """Step 5: the robots value the page already resolved, on HTML responses only."""
    if get_settings()["ROBOTS_HEADER_FROM_METADATA"] is not True:
        return None
    metadata = get_attached(request)
    if metadata is None or media_type(response) != "text/html":
        return None
    return metadata_header_value(metadata.robots)


def _apply_guard(request, response) -> bool:
    """Step 1. ``True`` when the guard applied.

    Deciding whether the guard applies is not failed closed: in host mode the same
    process serves production hosts, which an error must not noindex. Once it
    applies, a failure to combine still sends the guard value alone.
    """
    try:
        blocked = indexing_blocked(request=request)
    except Exception:  # noqa: BLE001 - logged; the remaining steps still run
        logger.exception("RobotsTagMiddleware could not tell whether the indexing guard applies")
        return False
    if not blocked:
        return False
    try:
        response[HEADER] = _combine(response.get(HEADER))
    except Exception:  # noqa: BLE001 - logged; the guard value is sent alone
        logger.exception("RobotsTagMiddleware could not combine the guard value; sending it alone")
        response[HEADER] = GUARD_ROBOTS
    return True


def _apply(request, response):
    if response.has_header(HEADER) or not 200 <= response.status_code < 300:
        return response
    value = _rule_value(request, response) or _metadata_value(request, response)
    if value:
        response[HEADER] = value
    return response


class RobotsTagMiddleware:
    """Set ``X-Robots-Tag`` on responses (sync and async)."""

    sync_capable = True
    async_capable = True

    def __init__(self, get_response):
        self.get_response = get_response
        self._is_async = iscoroutinefunction(get_response)
        if self._is_async:
            markcoroutinefunction(self)

    def __call__(self, request):
        if self._is_async:
            return self.__acall__(request)
        return self.process_response(request, self.get_response(request))

    async def __acall__(self, request):
        response = await self.get_response(request)
        return self.process_response(request, response)

    def process_response(self, request, response):
        """Add ``X-Robots-Tag`` to ``response`` where a step applies; return it."""
        if _apply_guard(request, response):
            return response
        try:
            return _apply(request, response)
        except Exception:  # noqa: BLE001 - a header must never break the page
            logger.exception("RobotsTagMiddleware could not set X-Robots-Tag; response left unchanged")
            return response
