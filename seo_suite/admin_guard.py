"""Admin notice for the indexing guard (internal).

The robots.txt, ``SeoPath`` and ``SeoObject`` admins show a warning on their
list and add pages while the guard is active, so an editor knows that changes
made here are not what search engines see. The guard itself cannot be changed
from the admin: it is a setting.
"""

from __future__ import annotations

from django.contrib import messages
from django.template.response import TemplateResponse
from django.utils.translation import gettext

from .guard import indexing_blocked


class IndexingGuardNoticeMixin:
    """``ModelAdmin`` mixin: warn on the changelist and add pages while the guard is on."""

    def changelist_view(self, request, extra_context=None):
        response = super().changelist_view(request, extra_context)
        self._indexing_guard_notice(request, response)
        return response

    def add_view(self, request, form_url="", extra_context=None):
        response = super().add_view(request, form_url, extra_context)
        self._indexing_guard_notice(request, response)
        return response

    def _indexing_guard_notice(self, request, response) -> None:
        # Only on a page about to be rendered: a redirect's landing page adds it itself,
        # so the notice is shown once. TemplateResponse renders after this returns.
        rendering = isinstance(response, TemplateResponse) and not response.is_rendered
        if not rendering or response.status_code != 200 or not indexing_blocked(request=request):
            return
        self.message_user(
            request,
            gettext("Indexing guard is on: this deployment asks search engines not to index it."),
            level=messages.WARNING,
            fail_silently=True,
        )
