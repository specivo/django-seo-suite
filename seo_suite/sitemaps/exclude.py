"""``SEO_SUITE["SITEMAP_EXCLUDE"]``: paths left out of every ``SeoSitemap``.

An entry is a path prefix (``"/search/"``) or, when it contains ``*``, ``?`` or
``[``, a glob (``"/tag/*/page/*"``, matched with :func:`fnmatch.fnmatchcase`,
where ``*`` also matches ``/``). Entries are matched in Python against the
item's ``get_absolute_url()``, case-sensitively on every database. There is no
regular expression syntax, so a pattern cannot be made to backtrack.
"""

from __future__ import annotations

from fnmatch import fnmatchcase

from ..conf import get_settings

_GLOB_CHARS = frozenset("*?[")

Pattern = tuple[str, bool]  # (pattern, is_glob)


def exclude_patterns() -> tuple[Pattern, ...]:
    """The configured patterns. A malformed value never raises (check ``E041`` reports it)."""
    raw = get_settings().get("SITEMAP_EXCLUDE") or ()
    if not isinstance(raw, (list, tuple)):
        return ()
    return tuple((entry, bool(_GLOB_CHARS & set(entry))) for entry in raw if isinstance(entry, str) and entry)


def is_excluded(path: str, patterns: tuple[Pattern, ...]) -> bool:
    """``True`` when ``path`` starts with a prefix entry or matches a glob entry."""
    for pattern, is_glob in patterns:
        if fnmatchcase(path, pattern) if is_glob else path.startswith(pattern):
            return True
    return False
