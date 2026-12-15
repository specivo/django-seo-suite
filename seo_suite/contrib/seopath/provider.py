"""PathProvider: resolve metadata from the SeoPath table by URL path."""

from __future__ import annotations

from django.db.models import Q

from ...cache import path_rule_lookup
from ...providers import PRECEDENCE_PATH, Context, Provider
from ..base import rule_specificity
from .models import SeoPath


class PathProvider(Provider):
    priority = PRECEDENCE_PATH

    def provide(self, context: Context):
        path = context.path
        if not path:
            return None
        lang = context.language or ""
        paths = self._candidate_paths(context)
        return path_rule_lookup(
            context.site_id,
            lang,
            paths,
            lambda: self._lookup(paths, path, context.site_id, lang),
        )

    @staticmethod
    def _candidate_paths(context: Context) -> list[str]:
        """``context.path`` plus, under a script prefix, the app-relative ``request.path_info``.

        Under a sub-path deployment (``SCRIPT_NAME="/app"``) ``request.path`` is
        ``/app/about/`` while a rule may be entered as ``/about/``; both match.
        """
        paths = [context.path]
        path_info = getattr(context.request, "path_info", None) if context.request is not None else None
        if path_info and path_info not in paths:
            paths.append(path_info)
        return paths

    @staticmethod
    def _lookup(paths, full_path, site_id, lang):
        qs = SeoPath.objects.filter(path__in=paths)
        qs = qs.filter(Q(site_id=site_id) | Q(site_id__isnull=True))
        qs = qs.filter(Q(language=lang) | Q(language=""))
        candidates = list(qs)
        if not candidates:
            return None
        # Site and language decide first; the row for the full path wins a tie
        # with the row for the app-relative path.
        best = max(
            candidates,
            key=lambda row: (rule_specificity(row, site_id, lang), row.path == full_path),
        )
        return best.to_metadata()
