"""``RedirectMiddleware``: answer a 404 with the matching redirect rule.

Only responses that are already 404 are looked at, so a page that renders is
never overridden and a normal 200 response costs no query. Place it high in
``MIDDLEWARE``, directly after ``SecurityMiddleware``: responses pass through
middleware bottom-up, so it then sees the final status, after
``CommonMiddleware`` (``APPEND_SLASH``) and ``LocaleMiddleware`` have turned
their own 404s into redirects. Django's own fixes win.

A failure (database error, bad stored data) is logged on the ``seo_suite``
logger and the original 404 is returned.
"""

from __future__ import annotations

import logging

from django.core.exceptions import DisallowedRedirect
from django.http import (
    HttpResponse,
    HttpResponseGone,
    HttpResponsePermanentRedirect,
    HttpResponseRedirect,
)
from django.http.response import HttpResponseRedirectBase
from django.urls import get_script_prefix
from django.utils import translation
from django.utils.deprecation import MiddlewareMixin

from ...sites import get_current_site_id
from .hits import record_hit
from .lookup import RedirectMatch, match

logger = logging.getLogger("seo_suite")


class HttpResponseTemporaryRedirect(HttpResponseRedirectBase):
    status_code = 307


class HttpResponsePermanentRedirect308(HttpResponseRedirectBase):
    status_code = 308


_REDIRECT_CLASSES = {
    301: HttpResponsePermanentRedirect,
    302: HttpResponseRedirect,
    307: HttpResponseTemporaryRedirect,
    308: HttpResponsePermanentRedirect308,
}


def build_location(found: RedirectMatch, query_string: str = "") -> str:
    """The ``Location`` of a match: the script prefix before an internal target, the query string if kept."""
    location = found.target
    if found.is_internal:
        location = get_script_prefix().rstrip("/") + location
    if found.keep_query and query_string:
        location, hash_mark, fragment = location.partition("#")
        location += ("&" if "?" in location else "?") + query_string
        location += hash_mark + fragment
    return location


def build_response(found: RedirectMatch, query_string: str = "") -> HttpResponse | None:
    """The response a match answers with, or ``None`` when its target is refused."""
    if found.status == 410:
        return HttpResponseGone()
    if found.status == 451:
        return HttpResponse(status=451)
    response_class = _REDIRECT_CLASSES.get(found.status)
    if response_class is None:
        return None
    try:
        return response_class(build_location(found, query_string))
    except DisallowedRedirect:
        logger.warning("seo_suite: redirect %s has a target Django refuses; answering 404", found.rule_id)
        return None


class RedirectMiddleware(MiddlewareMixin):
    """Answer 404 responses with the matching rule of ``seo_suite.contrib.redirects``."""

    def process_response(self, request, response):
        if response.status_code != 404:
            return response
        try:
            redirect = self._redirect(request)
        except Exception:  # noqa: BLE001 - a broken rule must not break the page
            logger.exception("seo_suite: redirect lookup failed for %r", getattr(request, "path_info", ""))
            return response
        return response if redirect is None else redirect

    @staticmethod
    def _redirect(request) -> HttpResponse | None:
        found = match(request.path_info, get_current_site_id(request), translation.get_language())
        if found is None:
            return None
        redirect = build_response(found, request.META.get("QUERY_STRING", ""))
        if redirect is not None:
            record_hit(found.rule_id, request)
        return redirect
