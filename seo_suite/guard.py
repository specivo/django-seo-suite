"""The non-production indexing guard.

A staging or test deployment sets ``SEO_SUITE["INDEXING_GUARD"] = True`` and every
crawler is told not to index it:

* every resolved page gets ``robots = "noindex, nofollow"`` (:func:`apply_indexing_guard`,
  called by ``BaseResolver.resolve`` after the cache step, so the forced value is
  never stored in a cache that a production deployment might share);
* ``RobotsTagMiddleware`` adds ``X-Robots-Tag: noindex, nofollow`` to every response;
* ``/robots.txt`` serves ``Disallow: /`` (unless ``INDEXING_GUARD_ROBOTS_TXT`` is
  ``False``);
* ``SeoSitemap`` renders no URLs.

The guard is switched on only by the setting, never from the admin, and only by
the value ``True``: a string such as ``"False"`` read from an environment variable
does not turn it on (system check ``seo_suite.E030`` reports it).

``INDEXING_GUARD_HOSTS`` narrows the guard to the listed **non-production** hosts,
with the syntax of ``ALLOWED_HOSTS`` (exact name, a leading ``.`` for a domain and
its subdomains, ``*`` for any host). A mistake in that list can only leave a
staging host indexable; it can never noindex a host that is not listed.
"""

from __future__ import annotations

import logging

from django.core.exceptions import DisallowedHost
from django.utils.http import is_same_domain

from .conf import get_settings
from .robots import RobotsDirectives

logger = logging.getLogger("seo_suite")

#: The robots directives forced on every page while the guard is active.
GUARD_DIRECTIVES = RobotsDirectives(index=False, follow=False)

#: The same as a string: ``"noindex, nofollow"``.
GUARD_ROBOTS = GUARD_DIRECTIVES.serialise()

#: The robots.txt body served while the guard is active.
GUARD_ROBOTS_TXT = "User-agent: *\nDisallow: /\n"


def guard_enabled() -> bool:
    """``True`` when ``SEO_SUITE["INDEXING_GUARD"]`` is exactly ``True``."""
    return get_settings()["INDEXING_GUARD"] is True


_HOST_LIST_TYPES = (list, tuple, set, frozenset)


def guards_every_host() -> bool:
    """``True`` when the guard is on and ``INDEXING_GUARD_HOSTS`` is an empty list.

    Only an empty list (or tuple, set) means "every host". ``None``, ``""`` or
    any other malformed value is a host list that matches nothing, so a missing
    environment variable can never turn host mode into "block everything".
    """
    hosts = get_settings()["INDEXING_GUARD_HOSTS"]
    return guard_enabled() and isinstance(hosts, _HOST_LIST_TYPES) and not hosts


def _host_patterns(value) -> list[str]:
    """The usable entries of ``INDEXING_GUARD_HOSTS``, lower-cased.

    A malformed value (a bare string, a number) and any entry that is not a
    non-empty string match nothing (system check ``E030`` reports them): a mistake
    leaves hosts indexable rather than blocking hosts nobody listed.
    """
    if not isinstance(value, _HOST_LIST_TYPES):
        return []
    return [entry.lower() for entry in value if isinstance(entry, str) and entry]


def _domain(host: str) -> str:
    """``host`` without its port and trailing dot, lower-cased, as Django validates it.

    ``Staging.Example.com.:8443`` -> ``staging.example.com``; ``[::1]:8000`` -> ``[::1]``.
    """
    host = host.strip().lower()
    if not host.endswith("]"):
        domain, sep, _port = host.rpartition(":")
        host = domain if sep else host
    return host.removesuffix(".")


def _request_host(request) -> str | None:
    """The validated host of ``request``, or ``None`` when it cannot be read.

    ``DisallowedHost`` is expected (a request for a host outside ``ALLOWED_HOSTS``).
    Anything else is logged; either way the caller fails closed.
    """
    try:
        return request.get_host()
    except DisallowedHost:
        return None
    except Exception:  # noqa: BLE001 - a broken request object must not break the page
        logger.exception("Indexing guard could not read the request host")
        return None


def indexing_blocked(request=None, host: str | None = None) -> bool:
    """Whether the guard asks crawlers not to index this request (or ``host``).

    * Guard off: ``False``.
    * Guard on, ``INDEXING_GUARD_HOSTS`` an empty list: ``True`` for every request.
    * Guard on with a host list: ``True`` when the host matches an entry.

    ``host`` wins over ``request``. With a host list:

    * a request whose host ``request.get_host()`` rejects (``DisallowedHost``)
      is blocked: the deployment switched the guard on, so a refused host fails
      closed (Django answers such a request with a 400 anyway);
    * with neither a request nor a host (a management command, a task) the answer
      is ``False``: a process with a host list also serves hosts that must stay
      indexable, and there is nothing to say this output is not for one of them.
    """
    if not guard_enabled():
        return False
    if guards_every_host():
        return True
    raw_hosts = get_settings()["INDEXING_GUARD_HOSTS"]
    if host is None:
        if request is None:
            return False
        host = _request_host(request)
    if not host:
        return True
    domain = _domain(host)
    return any(pattern == "*" or is_same_domain(domain, pattern) for pattern in _host_patterns(raw_hosts))


def apply_indexing_guard(finalized, context) -> None:
    """Force ``finalized.robots`` to ``"noindex, nofollow"`` while the guard is active.

    ``BaseResolver.resolve`` calls this after the cache step, and again after
    ``seo_metadata_resolved`` so that a receiver cannot undo it. A resolver that
    overrides ``resolve()`` must do the same.
    """
    if indexing_blocked(request=getattr(context, "request", None)):
        finalized.robots = GUARD_ROBOTS


def guard_robots_txt(request) -> bool:
    """Whether ``/robots.txt`` serves :data:`GUARD_ROBOTS_TXT` for ``request``."""
    if get_settings()["INDEXING_GUARD_ROBOTS_TXT"] is False:
        return False
    return indexing_blocked(request=request)
