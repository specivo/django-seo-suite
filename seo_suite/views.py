"""Views shipped by the core app (currently just robots.txt)."""

from __future__ import annotations

from django.http import HttpResponse
from django.views import View

from .cache import get_robots, set_robots
from .guard import GUARD_ROBOTS_TXT, guard_robots_txt
from .models import RobotsTxt, compose, fallback_body, sitemap_lines
from .sites import get_current_site_id


class RobotsTxtView(View):
    """Serve the active ``robots.txt`` for the current site as ``text/plain``.

    Only the body (the active version's content, or ``ROBOTS_TXT_FALLBACK``) is
    cached. ``Sitemap:`` lines are built for every request, because they carry the
    request's host and several hosts can share one site id.

    While the indexing guard is active the view serves ``Disallow: /`` with no
    ``Sitemap:`` lines. That path reads neither the database nor the body cache.
    """

    def get(self, request, *args, **kwargs):
        if guard_robots_txt(request):
            return HttpResponse(GUARD_ROBOTS_TXT, content_type="text/plain")

        site_id = get_current_site_id(request)

        body = get_robots(site_id)
        if body is None:
            active = RobotsTxt.get_active(site_id)
            body = active.render_body() if active is not None else fallback_body()
            set_robots(site_id, body)

        return HttpResponse(compose(body, sitemap_lines(request)), content_type="text/plain")
