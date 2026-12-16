"""Effective preference values: saved rows over ``SEO_SUITE``, cached, failure-isolated.

Read path (:func:`lookup` / :func:`get`):

1. A key in ``SEO_SUITE["LOCKED_PREFERENCES"]`` (or ``"*"``) gives the settings value.
2. The process memo, younger than :data:`LOCAL_SECONDS`: no query, no cache call.
3. Else the shared snapshot ``<prefix>:prefs:v<generation>`` in ``CACHE_BACKEND``
   (kept :data:`SHARED_SECONDS`), else one ``SELECT`` of the whole table.
4. A site row (definitions with ``per_site``), then the all-sites row, then the settings value.

A cache error is a miss (logged with the cache module's cooldown). A database
error gives the settings values for :data:`LOCAL_SECONDS` and is logged once per
outage. A stored value that fails validation is ignored and logged once.

Writes (:func:`set_value` / :func:`clear_value`, used by the admin page) bump the
generation when their transaction commits. A connection that has written a
preference in its open transaction neither stores nor reads cached snapshots, so
uncommitted values never reach another request.

The admin page reads inside :func:`fresh`: one ``SELECT``, no memo, no cache, so
what it shows (and compares a submitted form against) is the table as it is.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from django.apps import apps
from django.core.exceptions import ValidationError
from django.core.signals import setting_changed
from django.db import IntegrityError, connections, router, transaction
from django.db.models.signals import post_delete, post_save
from django.dispatch import Signal
from django.utils import timezone

from ..conf import get_settings
from .registry import MAX_JSON_LENGTH, PreferenceDefinition, preference_registry

logger = logging.getLogger("seo_suite")

#: Seconds a process reuses its snapshot without asking the cache.
LOCAL_SECONDS = 10.0
#: Seconds a snapshot is kept in ``CACHE_BACKEND``.
SHARED_SECONDS = 60

#: Sent after a preference was saved or reset: ``key``, ``site_id``, ``old``, ``new``
#: (``None`` with ``cleared=True`` when it went back to the settings value), ``user``.
preference_changed = Signal()

#: Sources returned by :func:`lookup`.
SOURCE_SETTINGS, SOURCE_LOCKED, SOURCE_SAVED, SOURCE_SAVED_SITE = "settings", "locked", "saved", "saved_site"

_MISSING = object()
_CONNECTION_FLAG = "_seo_suite_preferences_written"


class Undecodable:
    """A stored value that is not valid JSON (kept so it is reported, never used)."""

    def __init__(self, raw: str):
        self.raw = raw[:200]

    def __eq__(self, other):
        return isinstance(other, Undecodable) and other.raw == self.raw

    def __hash__(self):
        return hash(self.raw)

    def __repr__(self):
        return f"Undecodable({self.raw!r})"


# -- process state ---------------------------------------------------------------------------------
#: ``(expires at, values)`` with ``values`` = ``{(key, site_scope): decoded value}``; swapped whole.
_memo: tuple[float, dict] | None = None
#: Bumped by every invalidation: a load that started before one does not fill the memo.
_epoch = 0
#: Rows read by :func:`fresh` for the current context, else ``None``.
_fresh_values: ContextVar[dict | None] = ContextVar("seo_suite_preferences_fresh", default=None)
_log_lock = threading.Lock()
_db_error_logged = False
_bad_logged: set = set()


def reset() -> None:
    """Forget the process snapshot (tests; settings changes). The shared cache is left alone."""
    global _memo, _db_error_logged
    _invalidate()
    for connection in connections.all(initialized_only=True):
        if getattr(connection, _CONNECTION_FLAG, None) is not None:
            setattr(connection, _CONNECTION_FLAG, None)
    with _log_lock:
        _db_error_logged = False
        _bad_logged.clear()


# -- locking ---------------------------------------------------------------------------------------
def locked_keys() -> frozenset[str]:
    """``SEO_SUITE["LOCKED_PREFERENCES"]`` as a set; a malformed value locks nothing (``E019``)."""
    raw = get_settings().get("LOCKED_PREFERENCES") or ()
    if isinstance(raw, str) or not isinstance(raw, (list, tuple, set, frozenset)):
        return frozenset()
    return frozenset(entry for entry in raw if isinstance(entry, str))


def is_locked(key: str) -> bool:
    """Whether ``key`` is fixed by ``settings.py`` (``LOCKED_PREFERENCES`` names it, or ``"*"``)."""
    keys = locked_keys()
    return key in keys or "*" in keys


# -- reading ---------------------------------------------------------------------------------------
def get(key: str, *, site_id: int | None = None) -> Any:
    """The effective value of ``key`` (``KeyError`` when it is not registered)."""
    return lookup(key, site_id=site_id)[0]


def lookup(key: str, *, site_id: int | None = None) -> tuple[Any, str]:
    """``(value, source)``; source is ``"locked"``, ``"saved_site"``, ``"saved"`` or ``"settings"``."""
    definition = preference_registry.get(key)
    if is_locked(key):
        return definition.settings_value(), SOURCE_LOCKED
    values = _values()
    if definition.per_site and _is_site_id(site_id):
        found = _valid(definition, values, site_id)
        if found is not _MISSING:
            return found, SOURCE_SAVED_SITE
    found = _valid(definition, values, 0)
    if found is not _MISSING:
        return found, SOURCE_SAVED
    return definition.settings_value(), SOURCE_SETTINGS


def saved_value(key: str, *, site_id: int | None = None) -> Any:
    """The valid value saved for exactly this scope, or ``None`` (admin display)."""
    definition = preference_registry.get(key)
    found = _valid(definition, _values(), site_id if _is_site_id(site_id) else 0)
    return None if found is _MISSING else found


def saved_scopes() -> set[int]:
    """Site ids that have at least one saved row (admin scope list)."""
    return {scope for (_key, scope) in _values() if scope}


def _is_site_id(site_id) -> bool:
    return isinstance(site_id, int) and not isinstance(site_id, bool) and site_id >= 1


def _valid(definition: PreferenceDefinition, values: dict, scope: int) -> Any:
    raw = values.get((definition.key, scope), _MISSING)
    if raw is _MISSING:
        return _MISSING
    try:
        return definition.validate(raw)
    except ValidationError:
        _log_bad_once(definition.key, scope, raw)
        return _MISSING


def _log_bad_once(key: str, scope: int, raw: Any) -> None:
    marker = (key, scope, repr(raw)[:200])
    with _log_lock:
        if marker in _bad_logged:
            return
        _bad_logged.add(marker)
    logger.warning(
        "seo_suite: the saved preference %s (%s) is not valid (%s); the settings value is used",
        key,
        "all sites" if not scope else f"site {scope}",
        repr(raw)[:200],
    )


def _values() -> dict:
    """The decoded rows, from the memo, the shared cache or the database (see the module docstring)."""
    global _memo
    fresh_values = _fresh_values.get()
    if fresh_values is not None:
        return fresh_values
    memo = _memo
    now = time.monotonic()
    if _written_in_transaction():
        return _query() or {}  # this connection's uncommitted rows: never memoised or cached
    if memo is not None and memo[0] > now:
        return memo[1]
    if not apps.ready:
        return {}
    epoch = _epoch
    values = _load()
    if epoch == _epoch:  # else a change committed meanwhile: do not keep the older rows
        _memo = (now + LOCAL_SECONDS, values)
    return values


@contextmanager
def fresh() -> Iterator[None]:
    """Within the block every read uses one ``SELECT`` of the table, not the memo or the cache.

    For the admin page: a value saved a moment ago in another process is shown, and a
    submitted form is compared with the table, never with a snapshot up to 70 s old.
    A database error reads as no saved row (settings values), as everywhere else.
    """
    token = _fresh_values.set(_query() or {} if apps.ready else {})
    try:
        yield
    finally:
        _fresh_values.reset(token)


def _invalidate() -> None:
    global _memo, _epoch
    _epoch += 1
    _memo = None


def _load() -> dict:
    from .. import cache as seo_cache

    key = None
    try:
        key = f"{seo_cache._prefix()}:prefs:v{seo_cache._read_counter(_generation_key())}"
        cached = seo_cache._cache().get(key)
    except Exception:  # noqa: BLE001 - a down cache must not break the page
        seo_cache._log_cache_error("reading preferences")
        key, cached = None, None
    if isinstance(cached, dict):
        return cached
    values = _query()
    if values is None:
        return {}  # database error: settings values, in this process only, for LOCAL_SECONDS
    if key is not None:
        seo_cache._safe_set(key, values, SHARED_SECONDS, "storing preferences")
    return values


def _generation_key() -> str:
    from ..cache import _prefix

    return f"{_prefix()}:prefs:gen"


def _query() -> dict | None:
    """Every row, decoded; ``None`` (logged once per outage) when the database fails."""
    global _db_error_logged
    from ..models import Preference

    alias = router.db_for_read(Preference)
    try:
        if connections[alias].in_atomic_block:
            # A savepoint, so a failure (table missing, ...) does not abort the caller's transaction.
            with transaction.atomic(using=alias):
                rows = list(Preference.objects.using(alias).values_list("key", "site_scope", "value"))
        else:
            rows = list(Preference.objects.using(alias).values_list("key", "site_scope", "value"))
    except Exception:  # noqa: BLE001 - preferences fall back to settings; the page must not break
        with _log_lock:
            first = not _db_error_logged
            _db_error_logged = True
        if first:
            logger.warning(
                "seo_suite: could not read the saved preferences; using the settings values "
                "(not logged again until a read succeeds)",
                exc_info=True,
            )
        return None
    with _log_lock:
        _db_error_logged = False
    return {(key, scope): decode(value) for key, scope, value in rows}


def decode(raw: str) -> Any:
    try:
        return json.loads(raw)
    except Exception:  # noqa: BLE001 - a tampered row (bad JSON, nesting too deep) reads as undecodable
        return Undecodable(str(raw))


def encode(value: Any) -> str:
    text = json.dumps(value, allow_nan=False, ensure_ascii=False, separators=(",", ":"))
    if len(text) > MAX_JSON_LENGTH:
        raise ValidationError("The value is too long.", code="max_length")
    return text


# -- writing ---------------------------------------------------------------------------------------
def _username(user) -> str:
    if user is None:
        return ""
    try:
        return str(user.get_username())[:150]
    except Exception:  # noqa: BLE001 - a custom user model without a username
        return ""


def _scope_site(definition: PreferenceDefinition, site_id) -> int | None:
    if site_id is None:
        return None
    if not definition.per_site:
        raise ValueError(f"preference {definition.key} has no per-site values")
    if not _is_site_id(site_id):
        raise ValueError("site_id must be a positive whole number or None")
    return site_id


def set_value(key: str, value: Any, *, site_id: int | None = None, user=None, using: str | None = None):
    """Validate and save ``value`` for ``key`` in the scope; returns ``(row, old value or None, created)``.

    Raises ``KeyError`` (unregistered), ``ValidationError`` (bad value), ``PermissionError`` (locked)
    or ``ValueError`` (a site row for a global preference).
    """
    from ..models import Preference

    definition = preference_registry.get(key)
    if is_locked(key):
        raise PermissionError(f"preference {key} is locked by SEO_SUITE['LOCKED_PREFERENCES']")
    site_id = _scope_site(definition, site_id)
    value = definition.validate(value)
    text = encode(value)
    alias = using or router.db_for_write(Preference)
    fields = {"value": text, "updated_by": _username(user), "updated_at": timezone.now()}
    scope = {"key": key, "site_scope": site_id or 0}
    with transaction.atomic(using=alias):
        row = Preference.objects.using(alias).filter(**scope).first()
        old = None if row is None else decode(row.value)
        created = row is None
        if row is None:
            try:
                with transaction.atomic(using=alias):
                    row = Preference.objects.using(alias).create(key=key, site_id=site_id, **fields)
            except IntegrityError:  # a concurrent first save took the slot: update it instead
                created = False
                row = Preference.objects.using(alias).get(**scope)
                old = decode(row.value)
        if not created:
            for name, field_value in fields.items():
                setattr(row, name, field_value)
            row.save(using=alias, update_fields=list(fields))
    _announce_on_commit(alias, (key, site_id, user, old, value))
    return row, old, created


def clear_value(key: str, *, site_id: int | None = None, user=None, using: str | None = None):
    """Delete the saved value of ``key`` in the scope (back to the settings value); returns the old value."""
    from ..models import Preference

    definition = preference_registry.get(key)
    if is_locked(key):
        raise PermissionError(f"preference {key} is locked by SEO_SUITE['LOCKED_PREFERENCES']")
    site_id = _scope_site(definition, site_id)
    alias = using or router.db_for_write(Preference)
    with transaction.atomic(using=alias):
        row = Preference.objects.using(alias).filter(key=key, site_scope=site_id or 0).first()
        if row is None:
            return None
        old = decode(row.value)
        row.delete()
    _announce_on_commit(alias, (key, site_id, user, old))
    return old


def _announce_on_commit(alias: str, change: tuple) -> None:
    """Log and signal ``change`` once the write has committed: a rolled-back change is never announced."""
    transaction.on_commit(lambda: _announce(*change), using=alias)


def _announce(key, site_id, user, old, new=None) -> None:
    """Log and signal a change; ``new`` is ``None`` when the key went back to the settings value."""
    cleared = new is None
    logger.info(
        "seo_suite: preference %s (%s) changed by %s: %s -> %s",
        key,
        "all sites" if site_id is None else f"site {site_id}",
        _username(user) or "(no user)",
        short(old),
        "(settings value)" if cleared else short(new),
    )
    try:
        preference_changed.send(
            sender=preference_changed, key=key, site_id=site_id, old=old, new=new, user=user, cleared=cleared
        )
    except Exception:  # noqa: BLE001 - a broken receiver must not undo a saved preference
        logger.exception("seo_suite: a preference_changed receiver failed")


def short(value: Any, limit: int = 200) -> str:
    """A value as JSON for log lines and admin history, cut to ``limit`` characters."""
    if isinstance(value, Undecodable):
        text = repr(value.raw)  # quoted and escaped: a tampered row cannot forge log lines
    else:
        try:
            text = json.dumps(value, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            text = repr(value)
    return text if len(text) <= limit else text[: limit - 1] + "…"


# -- invalidation ----------------------------------------------------------------------------------
def _written_in_transaction() -> bool:
    """Whether this thread's connection wrote a preference in a transaction that is still open."""
    from ..models import Preference

    if not apps.ready:
        return False
    connection = connections[router.db_for_read(Preference)]
    flag = getattr(connection, _CONNECTION_FLAG, None)
    if flag is None:
        return False
    # The flag is the outermost atomic block of the write: once that block has ended
    # (committed or rolled back) a later transaction reads through the caches again.
    if connection.atomic_blocks and connection.atomic_blocks[0] is flag:
        return True
    setattr(connection, _CONNECTION_FLAG, None)
    return False


def _on_row_change(sender, instance, using=None, **kwargs) -> None:
    """``post_save`` / ``post_delete`` of ``Preference``: drop the snapshots, bump on commit."""
    _invalidate()
    connection = connections[using] if using else None
    if connection is not None and connection.atomic_blocks:
        setattr(connection, _CONNECTION_FLAG, connection.atomic_blocks[0])
    from .. import cache as seo_cache

    def bump():
        if connection is not None:
            setattr(connection, _CONNECTION_FLAG, None)
        _invalidate()
        seo_cache._bump_counter(_generation_key())
        _invalidate()

    seo_cache._after_commit(bump, using=using)


def _on_setting_changed(*, setting=None, **kwargs) -> None:
    if setting in ("SEO_SUITE", "CACHES"):
        reset()


def connect() -> None:
    """Wire invalidation (from ``SeoSuiteConfig.ready``); receivers for ``Preference`` only."""
    from ..models import Preference

    post_save.connect(_on_row_change, sender=Preference, dispatch_uid="seo_suite_preferences_save")
    post_delete.connect(_on_row_change, sender=Preference, dispatch_uid="seo_suite_preferences_delete")
    setting_changed.connect(_on_setting_changed, dispatch_uid="seo_suite_preferences_settings")
