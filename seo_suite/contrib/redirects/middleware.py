"""``RedirectMiddleware``: answer a 404 with the matching redirect rule.

Only responses that are already 404 are looked at, so a page that renders is
never overridden and a normal 200 response costs no query. Place it high in
``MIDDLEWARE``, directly after ``SecurityMiddleware``: responses pass through
middleware bottom-up, so it then sees the final status, after
``CommonMiddleware`` (``APPEND_SLASH``) and ``LocaleMiddleware`` have turned
their own 404s into redirects. Django's own fixes win.

A failure (database error, bad stored data) is logged on the ``seo_suite``
logger and the original 404 is returned.

With ``NOT_FOUND_LOG`` on, a GET or HEAD 404 that no rule matched is also
counted in the 404 log (:mod:`.notfound`), which never raises.
"""

from __future__ import annotations

import logging
import time

from django.conf import settings
from django.core.exceptions import DisallowedRedirect
from django.http import (
    HttpResponse,
    HttpResponseGone,
    HttpResponsePermanentRedirect,
    HttpResponseRedirect,
)
from django.http.response import HttpResponseRedirectBase
from django.utils import translation
from django.utils.cache import patch_vary_headers
from django.utils.deprecation import MiddlewareMixin

from ...sites import get_current_site_id
from .hits import record_hit
from .lookup import RedirectMatch, match
from .notfound import record_not_found

logger = logging.getLogger("seo_suite")

#: Errors of the lookup are logged at most once per this many seconds.
ERROR_LOG_INTERVAL = 60.0
_next_error_log = 0.0


class _HttpResponseTemporaryRedirect(HttpResponseRedirectBase):
    status_code = 307


class _HttpResponsePermanentRedirect308(HttpResponseRedirectBase):
    status_code = 308


_REDIRECT_CLASSES = {
    301: HttpResponsePermanentRedirect,
    302: HttpResponseRedirect,
    307: _HttpResponseTemporaryRedirect,
    308: _HttpResponsePermanentRedirect308,
}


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
        return response_class(found.location(query_string))
    except DisallowedRedirect:
        _log_error("seo_suite: redirect %s has a target Django refuses; answering 404", found.rule_id, exc=False)
        return None


def _log_error(message: str, *args, exc: bool = True) -> None:
    """Log at most once per :data:`ERROR_LOG_INTERVAL`: every 404 of a visitor can reach this."""
    global _next_error_log
    now = time.monotonic()
    if now < _next_error_log:
        return
    _next_error_log = now + ERROR_LOG_INTERVAL
    (logger.exception if exc else logger.warning)(message, *args)


def _copy_vary(original: HttpResponse, response: HttpResponse) -> None:
    """Keep the 404's ``Vary`` and add what rule choice depends on, so shared caches do not mix them up.

    The rule depends on the language (``Accept-Language`` or the language
    cookie, through ``LocaleMiddleware``); the site comes from the host, which
    every cache keys on.
    """
    if original.has_header("Vary"):
        response["Vary"] = original["Vary"]
    if settings.USE_I18N:
        patch_vary_headers(response, ("Accept-Language", "Cookie"))


#: A response with this attribute set to ``True`` is never replaced by a redirect
#: (API endpoints whose 404 speaks about another path, such as the headless view).
NO_REDIRECT_ATTRIBUTE = "seo_suite_no_redirect"


class RedirectMiddleware(MiddlewareMixin):
    """Answer 404 responses with the matching rule of ``seo_suite.contrib.redirects``."""

    def process_response(self, request, response):
        if response.status_code != 404 or getattr(response, NO_REDIRECT_ATTRIBUTE, False):
            return response
        try:
            redirect = self._redirect(request)
        except Exception:  # noqa: BLE001 - a broken rule must not break the page
            _log_error("seo_suite: redirect lookup failed; answering 404")
            return response
        if redirect is None:
            return response
        _copy_vary(response, redirect)
        return redirect

    @staticmethod
    def _redirect(request) -> HttpResponse | None:
        site_id = get_current_site_id(request)
        found = match(request.path_info, site_id, translation.get_language())
        if found is None:
            # 404 log: a real 404 no rule handled (never raises; bounded, see notfound.py).
            record_not_found(request, site_id)
            return None
        redirect = build_response(found, request.META.get("QUERY_STRING", ""))
        if redirect is not None:
            record_hit(found.rule_id, request)
        return redirect
