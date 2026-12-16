"""Setting ``X-Robots-Tag`` from a view: :func:`x_robots_tag` and :func:`set_robots_header`.

Both work without ``RobotsTagMiddleware``::

    from seo_suite.decorators import x_robots_tag

    @x_robots_tag("noindex, nofollow")
    def invoice_pdf(request, pk): ...

    @x_robots_tag(RobotsDirectives(index=False))
    async def export(request): ...

    urlpatterns = [path("report/", x_robots_tag("noindex")(ReportView.as_view()))]

The value (a string, a dict or a :class:`~seo_suite.robots.RobotsDirectives`)
is checked when the decorator is applied, so a bad literal fails when the view
module is imported (``ValueError``, or ``TypeError`` for a value of the wrong
type), not on a request. A string aimed at one crawler (``"googlebot: noindex"``)
is kept as written.

With the middleware installed and the indexing guard on, the guard value is
combined with the decorator's, so the guard still wins.
"""

from __future__ import annotations

import inspect
from collections.abc import Callable
from functools import wraps
from typing import Any

from asgiref.sync import iscoroutinefunction

from .robots import RobotsDirectives
from .robots_header import HEADER, header_value

__all__ = ["x_robots_tag", "set_robots_header"]


def x_robots_tag(value: Any) -> Callable:
    """A view decorator that sends the ``X-Robots-Tag: <value>`` HTTP header.

    The header goes on every response of the view, whatever its status (unlike
    the middleware's rules, which skip non-2xx responses). A header the view set
    itself is kept. Works on sync and async function views, on ``View.as_view()``
    and with ``method_decorator`` on ``dispatch`` (also of async views).
    """
    if callable(value) and not isinstance(value, RobotsDirectives):
        raise TypeError("x_robots_tag needs a value: use @x_robots_tag('noindex'), not @x_robots_tag.")
    header = header_value(value)

    def decorator(view: Callable) -> Callable:
        if iscoroutinefunction(view):

            @wraps(view)
            async def async_wrapped(request, *args, **kwargs):
                return _set_default(await view(request, *args, **kwargs), header)

            return async_wrapped

        @wraps(view)
        def wrapped(request, *args, **kwargs):
            response = view(request, *args, **kwargs)
            if inspect.isawaitable(response):  # View.dispatch of an async class-based view
                return _set_default_later(response, header)
            return _set_default(response, header)

        return wrapped

    return decorator


def set_robots_header(response, value: Any):
    """Set ``X-Robots-Tag`` on ``response`` (replacing any value) and return it.

    For code that builds responses by hand. Raises ``ValueError`` or ``TypeError``
    for a value that cannot be sent (see :func:`x_robots_tag`).
    """
    response[HEADER] = header_value(value)
    return response


async def _set_default_later(awaitable, header: str):
    return _set_default(await awaitable, header)


def _set_default(response, header: str):
    if not response.has_header(HEADER):
        response[HEADER] = header
    return response
