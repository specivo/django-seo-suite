"""PathProvider: resolve metadata from the SeoPath table by URL path."""

from __future__ import annotations

import unicodedata

from django.db import connections, router
from django.db.models import Q

from ...cache import path_rule_lookup
from ...providers import PRECEDENCE_PATH, Context, Provider
from ...providers.prefetch import chunk_size, chunked
from ..base import rule_specificity
from .models import SeoPath

#: Engines whose default collations compare strings exactly; on the others
#: (MySQL, MariaDB, SQL Server, ...) ``path__in`` may match other spellings.
_EXACT_VENDORS = frozenset({"sqlite", "postgresql"})


def _collation_key(path: str) -> str:
    """An approximation of what case-, accent- and pad-insensitive collations treat as equal."""
    decomposed = unicodedata.normalize("NFKD", path)
    stripped = "".join(char for char in decomposed if not unicodedata.combining(char))
    return stripped.casefold().rstrip(" ")


class PathProvider(Provider):
    priority = PRECEDENCE_PATH

    def provide(self, context: Context):
        path = context.path
        if not path:
            return None
        lang = context.language or ""
        group = context.prefetched(self, {}).get((context.site_id, lang))
        prefetched = None if group is None else group.get(path)
        if prefetched is not None:
            return self._best(prefetched, path, context.site_id, lang)
        paths = self._candidate_paths(context)
        return path_rule_lookup(
            context.site_id,
            lang,
            paths,
            lambda: self._lookup(paths, path, context.site_id, lang),
        )

    # -- batched lookups (sitemaps) ----------------------------------------------
    def prefetch(self, contexts: list[Context]) -> dict:
        """``{(site_id, language): {path: [rows]}}`` for every path of a sitemap page, in a few queries."""
        groups: dict[tuple[object, str], set[str]] = {}
        for context in contexts:
            if context.path and context.request is None:
                groups.setdefault((context.site_id, context.language or ""), set()).add(context.path)
        exact = connections[router.db_for_read(SeoPath) or "default"].vendor in _EXACT_VENDORS
        return {key: self._rows_for(sorted(paths), *key, exact=exact) for key, paths in groups.items()}

    @staticmethod
    def _rows_for(paths: list[str], site_id, lang, *, exact: bool = True) -> dict[str, list]:
        """``{path: [rows]}`` for the paths whose batched rows equal a single lookup's.

        On a case-, accent- or pad-insensitive collation ``path__in`` also returns
        rows for other spellings, and a single lookup would match them too. A path
        is left out (so ``provide`` looks it up on its own) when another requested
        path or a returned row has the same :func:`_collation_key`. A returned row
        that matches no requested path's key leaves every path out.
        """
        found: dict[str, list] = {path: [] for path in paths}
        by_key: dict[str, list[str]] = {}
        if not exact:
            for path in paths:
                by_key.setdefault(_collation_key(path), []).append(path)
        unsure = {path for group in by_key.values() if len(group) > 1 for path in group}
        for chunk in chunked(paths, chunk_size(SeoPath)):
            for row in PathProvider._filtered(SeoPath.objects.filter(path__in=chunk), site_id, lang):
                bucket = found.get(row.path)
                if bucket is not None:
                    bucket.append(row)
                    continue
                same = by_key.get(_collation_key(row.path))
                if not same:
                    return {}
                unsure.update(same)
        for path in unsure:
            del found[path]
        return found

    # -- single lookups (pages) ----------------------------------------------------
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
    def _filtered(qs, site_id, lang):
        qs = qs.filter(Q(site_id=site_id) | Q(site_id__isnull=True))
        return qs.filter(Q(language=lang) | Q(language=""))

    @staticmethod
    def _lookup(paths, full_path, site_id, lang):
        candidates = list(PathProvider._filtered(SeoPath.objects.filter(path__in=paths), site_id, lang))
        return PathProvider._best(candidates, full_path, site_id, lang)

    @staticmethod
    def _best(candidates, full_path, site_id, lang):
        if not candidates:
            return None
        # Site and language decide first; the row for the full path wins a tie
        # with the row for the app-relative path.
        best = max(
            candidates,
            key=lambda row: (rule_specificity(row, site_id, lang), row.path == full_path),
        )
        return best.to_metadata()
