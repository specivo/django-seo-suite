"""Views shipped by the core app (currently just robots.txt)."""

from __future__ import annotations

from django.http import HttpResponse
from django.views import View

from .cache import robots_body
from .guard import GUARD_ROBOTS_TXT, guard_robots_txt
from .models import RobotsTxt, compose, fallback_body, sitemap_lines, without_hidden_sitemaps
from .sites import get_current_site_id


class RobotsTxtView(View):
    """Serve the active ``robots.txt`` for the current site as ``text/plain``.

    Only the body (the active version's content, or ``ROBOTS_TXT_FALLBACK``) is
    cached. ``Sitemap:`` lines are built for every request, because they carry the
    request's host and several hosts can share one site id. When the cache
    backend fails, the error is logged and the body is read from the database.

    While the indexing guard is active the view serves ``Disallow: /`` with no
    ``Sitemap:`` lines. That path reads neither the database nor the body cache.

    A line that names a hidden sitemap (``SITEMAP_HIDDEN``), a ``Sitemap:`` line,
    a rule or a comment alike, is never served, whichever version or cached body
    it comes from.
    """

    def get(self, request, *args, **kwargs):
        if guard_robots_txt(request):
            return HttpResponse(GUARD_ROBOTS_TXT, content_type="text/plain")

        site_id = get_current_site_id(request)

        body = robots_body(site_id, lambda: _render_body(site_id))
        text = without_hidden_sitemaps(compose(body, sitemap_lines(request)))
        return HttpResponse(text, content_type="text/plain")


def _render_body(site_id) -> str:
    """The active version's body for ``site_id``, or ``ROBOTS_TXT_FALLBACK``."""
    active = RobotsTxt.get_active(site_id)
    return active.render_body() if active is not None else fallback_body()
