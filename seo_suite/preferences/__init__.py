"""Admin preferences: values staff can change on the "SEO Suite preferences" page.

``settings.py`` (``SEO_SUITE``) gives every default; a value saved in the admin wins,
except for keys in ``SEO_SUITE["LOCKED_PREFERENCES"]``, which settings fix. Features
read values only through :func:`get`::

    from seo_suite import preferences

    preferences.get("INDEXNOW_BATCH_SIZE")
    preferences.get("MY_SWITCH", site_id=3)   # per-site definitions only

Extensions declare their own with :func:`register` and a
:class:`PreferenceDefinition` (key, kind, settings default, bounds, label, help
text, extra permission, ``per_site``). Reads are cached (no query per request
once warm) and fall back to the settings value on any cache or database error.

Public names (SemVer): :class:`PreferenceDefinition`, :data:`KINDS`, :func:`register`,
:data:`preference_registry`, :func:`get`, :func:`lookup` and its ``SOURCE_*`` values,
:func:`is_locked`, :func:`set_value`, :func:`clear_value` (returns the old value, ``None``
when there was no valid saved value), :data:`preference_changed`, :data:`LOCAL_SECONDS`
and :data:`SHARED_SECONDS` (their values may change in a minor release). :func:`reset`
is exported for test suites only. Everything else in ``store``, ``admin``, ``builtin``
and ``checks`` (``saved_value``, ``fresh``, ``encode``, ...) is internal.
"""

from .registry import KINDS, PreferenceDefinition, preference_registry, register
from .store import (
    LOCAL_SECONDS,
    SHARED_SECONDS,
    SOURCE_LOCKED,
    SOURCE_SAVED,
    SOURCE_SAVED_SITE,
    SOURCE_SETTINGS,
    clear_value,
    get,
    is_locked,
    lookup,
    preference_changed,
    reset,
    set_value,
)

__all__ = [
    "KINDS",
    "LOCAL_SECONDS",
    "SHARED_SECONDS",
    "SOURCE_LOCKED",
    "SOURCE_SAVED",
    "SOURCE_SAVED_SITE",
    "SOURCE_SETTINGS",
    "PreferenceDefinition",
    "clear_value",
    "get",
    "is_locked",
    "lookup",
    "preference_changed",
    "preference_registry",
    "register",
    "reset",
    "set_value",
]
