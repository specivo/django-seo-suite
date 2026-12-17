"""The robots.txt body cache.

Keyed per serving site, with a single global generation counter folded in. Any
``RobotsTxt`` change bumps the generation, so every site's cached body expires
at once: a global (``site_id IS NULL``) version can be served under many sites,
and the site keys to drop cannot be enumerated.
"""

from __future__ import annotations

from ..conf import get_settings
from .backend import _after_commit, _bump_counter, _log_cache_error, _prefix, _read_counter, _safe_get, _safe_set


def robots_cache_enabled() -> bool:
    return get_settings()["ROBOTS_CACHE_TTL"] > 0


def _robots_gen_key() -> str:
    return f"{_prefix()}:robots:gen"


def _robots_gen() -> int:
    return _read_counter(_robots_gen_key())


def robots_cache_key(site_id) -> str:
    # Holds the body only; ``Sitemap:`` lines are added per request by the view.
    # The ``body`` segment keeps 0.3.0 entries (which included those lines) from
    # being read after an upgrade.
    return f"{_prefix()}:robots:body:{site_id}:v{_robots_gen()}"


def robots_body(site_id, compute) -> str:
    """The robots.txt body for ``site_id``: cached, or ``compute()`` it and cache it.

    The key is built once, before ``compute`` reads the database, so a version
    activated in between cannot leave the old body cached under the new
    generation. With ``ROBOTS_CACHE_TTL = 0`` this just calls ``compute()``; so
    does a cache error, which is logged.
    """
    if not robots_cache_enabled():
        return compute()
    key = _robots_key_or_none(site_id)
    if key is None:
        return compute()
    body = _safe_get(key, "reading the cached robots.txt body")
    if body is None:
        body = compute()
        _safe_set(key, body, get_settings()["ROBOTS_CACHE_TTL"], "storing the robots.txt body")
    return body


def _robots_key_or_none(site_id) -> str | None:
    """:func:`robots_cache_key`, or ``None`` when the generation cannot be read (logged)."""
    try:
        return robots_cache_key(site_id)
    except Exception:  # noqa: BLE001 - a down cache must not break robots.txt
        _log_cache_error("reading the robots.txt generation")
        return None


def invalidate_robots(site_id=None, using=None) -> None:
    """Bump the global robots generation so every cached site body expires (runs on commit)."""
    _after_commit(lambda: _bump_counter(_robots_gen_key()), using=using)


def connect_robots_invalidation() -> None:
    """Bust the per-site robots cache whenever a RobotsTxt row changes."""
    from django.db.models.signals import post_delete, post_save

    from ..models import RobotsTxt

    post_save.connect(_on_robots_change, sender=RobotsTxt, dispatch_uid="seo_suite_robots_post_save")
    post_delete.connect(_on_robots_change, sender=RobotsTxt, dispatch_uid="seo_suite_robots_post_delete")


def _on_robots_change(sender, instance, **kwargs):
    invalidate_robots(instance.site_id, using=kwargs.get("using"))
