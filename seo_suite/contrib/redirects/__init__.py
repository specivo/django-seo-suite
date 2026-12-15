"""Redirect manager: old-URL rules kept in the admin, answered on 404 responses.

Public names (governed by SemVer), importable from this package:

- :func:`match` and :class:`RedirectMatch`: the pure lookup ``match(path, site_id, language=None)``.
  It takes no request and has no side effect on the database (no hit count, no log).
- :func:`normalise_path`: the path normalisation every redirect feature shares.

``match`` and ``RedirectMatch`` load lazily (PEP 562), because the lookup imports
the model and models can only be imported once the app registry is ready. The
model is ``seo_suite.contrib.redirects.models.Redirect`` and the middleware
``seo_suite.contrib.redirects.middleware.RedirectMiddleware``.
"""

from __future__ import annotations

from .normalise import normalise_path

__all__ = ["RedirectMatch", "match", "normalise_path"]

_LAZY = {"match", "RedirectMatch"}


def __getattr__(name: str):
    if name in _LAZY:
        from . import lookup

        return getattr(lookup, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(set(globals()) | _LAZY)
