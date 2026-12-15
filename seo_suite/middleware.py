"""``RobotsTagMiddleware``: the ``X-Robots-Tag`` response header.

Add it to ``MIDDLEWARE`` (high in the list, so that it also sees responses that
other middleware return early)::

    MIDDLEWARE = [
        "django.middleware.security.SecurityMiddleware",
        "seo_suite.middleware.RobotsTagMiddleware",
        # ...
    ]

What it does today: while the indexing guard is active
(``SEO_SUITE["INDEXING_GUARD"]``, see :mod:`seo_suite.guard`) it sets
``X-Robots-Tag: noindex, nofollow`` on every response, HTML or not, including
file and streaming responses (the body is never read). When the application
already set the header, the two are combined with the restrictive rule of
:class:`~seo_suite.robots.RobotsDirectives` (``noarchive`` becomes
``noindex, nofollow, noarchive``), so the result is still ``noindex``. An app value
scoped to one crawler (``googlebot: ...``) is replaced by the guard value. With
the guard off the response is returned untouched.

Put it above any middleware that answers on its own (WhiteNoise, a redirect
middleware): a response returned by a middleware listed above it never passes
through it.

The middleware works under WSGI and ASGI. It adds no database query.
"""

from __future__ import annotations

from asgiref.sync import iscoroutinefunction, markcoroutinefunction

from .guard import GUARD_DIRECTIVES, GUARD_ROBOTS, indexing_blocked
from .robots import RobotsDirectives, _crawler_scoped

HEADER = "X-Robots-Tag"


def _combine(existing: str | None) -> str:
    """The guard directives combined with an app-set ``existing`` value.

    The two are combined with the restrictive rule of
    :class:`~seo_suite.robots.RobotsDirectives`, so ``noindex, nofollow`` is never
    doubled and an app ``index, follow`` cannot weaken it. A value scoped to one
    crawler (``googlebot: noarchive``) is replaced, not joined: one line mixing
    scoped and unscoped rules is read differently by different crawlers, and the
    guard value alone is the most restrictive.
    """
    if not existing or _crawler_scoped(existing):
        return GUARD_ROBOTS
    return (GUARD_DIRECTIVES | RobotsDirectives.parse(existing)).serialise(header_safe=True)


def _apply_guard_header(request, response):
    if indexing_blocked(request=request):
        response[HEADER] = _combine(response.get(HEADER))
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
        """Add the guard value to ``response``; return it."""
        return _apply_guard_header(request, response)
