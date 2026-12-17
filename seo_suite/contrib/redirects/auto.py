"""Automatic redirects when an object's URL changes.

Public names (governed by SemVer), importable from ``seo_suite.contrib.redirects``:

- :func:`record_url_change`: the base every other entry point uses. It records
  that ``old_url`` now lives at ``new_url``; after the transaction commits, a
  301 rule (``auto_created``) is written, rules pointing at the old URL are
  pointed at the new one, and automatic rules whose source is the new URL are
  removed. CMS adapters, ``QuerySet.update()`` callers and "move the children
  too" code call it directly.
- :func:`register_auto_redirects`: opt a model in without changing its class
  (third-party models).
- :class:`~seo_suite.contrib.redirects.mixins.AutoRedirectMixin`: opt a model in
  by inheriting (a thin layer over the same machinery).
- :func:`auto_redirects_disabled`: a context manager that turns the feature off
  in the current thread or task (``loaddata``, data migrations, imports).

How a change is detected without a query: when an opted-in model is loaded,
``from_db`` keeps the raw values of the row (a dict of references, no query, no
``get_absolute_url()`` call). On ``save()``, if a tracked field changed, a
shallow copy with the old values put back gives the old URL and the old
liveness. An instance built by hand with a primary key has no snapshot, so one
``SELECT`` reads its row instead. ``QuerySet.update()``, ``bulk_update()`` and
``bulk_create()`` never call ``save()``: they are not tracked.

Nothing here may break a save: every step is wrapped, and failures are logged on
the ``seo_suite`` logger.
"""

from __future__ import annotations

import contextlib
import contextvars
import copy
import functools
import logging
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from urllib.parse import unquote, urlsplit

from django.apps import apps
from django.db import IntegrityError, router, transaction
from django.db.models import Q
from django.db.models.signals import post_save, pre_save
from django.utils import timezone

from . import normalise
from .changes import invalidate_redirects, suppress_rule_invalidation

logger = logging.getLogger("seo_suite")

__all__ = ["auto_redirects_disabled", "record_url_change", "register_auto_redirects"]

APP = "seo_suite.contrib.redirects"
#: Status of every automatic rule (maintainer decision: 301, not 308).
AUTO_STATUS = 301
#: Instance attribute holding the row values read by ``from_db``.
SNAPSHOT = "_seo_auto_redirect_snapshot"
#: Instance attribute carrying the pre-save state from ``pre_save`` to ``post_save`` (registry).
PENDING = "_seo_auto_redirect_pending"
_REDIRECT_STATUSES = (301, 302, 307, 308)
_SOURCE_OBJECT_MAX = 255

_disabled: contextvars.ContextVar[bool] = contextvars.ContextVar("seo_suite_auto_redirects_off", default=False)


# --- switch -------------------------------------------------------------------------


@contextlib.contextmanager
def auto_redirects_disabled():
    """Create no automatic redirect inside the block (this thread or task only)."""
    token = _disabled.set(True)
    try:
        yield
    finally:
        _disabled.reset(token)


def auto_redirects_active() -> bool:
    return not _disabled.get()


# --- configuration ------------------------------------------------------------------


@dataclass(frozen=True)
class AutoRedirectConfig:
    """How one model takes part: the fields that can change its URL, and two optional hooks."""

    fields: tuple[str, ...]
    is_live: Callable[[object], bool] | None = None
    site_id: Callable[[object], int | None] | None = None

    def live(self, instance) -> bool:
        return True if self.is_live is None else bool(self.is_live(instance))

    def site(self, instance) -> int | None:
        return None if self.site_id is None else self.site_id(instance)

    def attnames(self, model) -> list[str]:
        """The column attribute names of the tracked fields (``category_id`` for ``category``)."""
        return [model._meta.get_field(name).attname for name in self.fields]


_registry: dict[type, AutoRedirectConfig] = {}


def registered_models() -> dict[type, AutoRedirectConfig]:
    """Models opted in with :func:`register_auto_redirects` (the system check reads it)."""
    return dict(_registry)


def register_auto_redirects(model, *, fields, is_live=None, site_id=None) -> None:
    """Create a redirect when a save changes the URL of a ``model`` instance that is live before and after.

    ``fields`` names the fields that can change ``get_absolute_url()``.
    ``is_live(instance) -> bool`` (default: always live) says whether the
    instance is public; drafts never get or leave a redirect. ``site_id(instance)``
    (default: all sites) scopes the rule. Call it from ``AppConfig.ready()``.
    Registering a model twice replaces its configuration. Proxy models and
    subclasses are registered separately: Django sends their save signals under
    their own class.
    """
    from .mixins import AutoRedirectMixin

    if isinstance(fields, str) or not fields:
        raise ValueError("fields must be a non-empty list of field names")
    for hook in (is_live, site_id):
        if hook is not None and not callable(hook):
            raise TypeError("is_live and site_id must be callables")
    if issubclass(model, AutoRedirectMixin):
        raise ValueError(f"{model.__name__} already uses AutoRedirectMixin; set seo_redirect_fields instead")
    _registry[model] = AutoRedirectConfig(tuple(fields), is_live, site_id)
    _install_snapshot_hooks(model)
    uid = f"seo_suite_auto_redirects:{model._meta.label_lower}"
    pre_save.connect(_on_pre_save, sender=model, dispatch_uid=uid + ":pre", weak=False)
    post_save.connect(_on_post_save, sender=model, dispatch_uid=uid + ":post", weak=False)


def _on_pre_save(sender, instance, raw=False, update_fields=None, **kwargs) -> None:
    config = _registry.get(sender)
    if config is None or raw:
        return
    instance.__dict__[PENDING] = before_save(instance, config, update_fields, kwargs.get("using"))


def _on_post_save(sender, instance, raw=False, update_fields=None, **kwargs) -> None:
    config = _registry.get(sender)
    pending = instance.__dict__.pop(PENDING, None)
    if config is None or raw:
        return
    after_save(instance, config, pending, update_fields)


# --- the row snapshot -----------------------------------------------------------------


def take_snapshot(instance, field_names, values) -> None:
    """Keep the values ``from_db`` loaded (``field_names`` are attnames)."""
    instance.__dict__[SNAPSHOT] = dict(zip(field_names, values, strict=True))


def update_snapshot(instance, attnames=None) -> None:
    """Record the current values of ``attnames`` (default: every loaded column) as the stored ones.

    Always builds a new dict: a ``copy.copy`` of the instance shares the old one.
    """
    snapshot = dict(instance.__dict__.get(SNAPSHOT) or {})
    if attnames is None:
        attnames = [field.attname for field in instance._meta.concrete_fields]
    for attname in attnames:
        if attname in instance.__dict__:
            snapshot[attname] = instance.__dict__[attname]
    instance.__dict__[SNAPSHOT] = snapshot


def _commit_snapshot(instance, attnames) -> None:
    """Make the values just saved the stored ones, once the save's transaction commits.

    Until then the snapshot keeps the committed row, so a rolled-back save is
    forgotten, and two saves in one transaction (a → b → c) are one change from
    the committed URL (a → c).
    """
    if attnames is None:
        attnames = [field.attname for field in instance._meta.concrete_fields]
    saved = {name: instance.__dict__[name] for name in attnames if name in instance.__dict__}

    def promote() -> None:
        instance.__dict__[SNAPSHOT] = {**(instance.__dict__.get(SNAPSHOT) or {}), **saved}

    using = instance._state.db or router.db_for_write(type(instance), instance=instance)
    if transaction.get_connection(using).in_atomic_block:
        transaction.on_commit(promote, using=using)
    else:
        promote()


def refresh_fields_attnames(instance, fields) -> list[str] | None:
    """The attnames ``refresh_from_db(fields=...)`` reloaded (``None``: every loaded column)."""
    if fields is None:
        return None
    names = []
    for name in fields:
        try:
            attname = getattr(instance._meta.get_field(name), "attname", None)
        except Exception:  # noqa: BLE001 - FieldDoesNotExist: refresh_from_db reports it itself
            attname = None
        if attname is not None:  # reverse relations and prefetch names have no column
            names.append(attname)
    return names


def _install_snapshot_hooks(model) -> None:
    """Give a registered model the ``from_db`` / ``refresh_from_db`` the mixin has.

    Once per class hierarchy: a registered subclass or proxy inherits the hooks.
    """
    if getattr(model, "_seo_auto_redirect_hooks", False):
        return
    own_from_db = model.__dict__.get("from_db")
    own_refresh = model.__dict__.get("refresh_from_db")

    # wraps() gives the wrapper the signature of the from_db it replaces, so
    # Django 6.1 passes fetch_mode in kwargs only when that one accepts it.
    @functools.wraps(model.from_db.__func__)
    def from_db(cls, db, field_names, values, **kwargs):
        if own_from_db is not None:  # classmethod or staticmethod defined on the model itself
            instance = own_from_db.__get__(None, cls)(db, field_names, values, **kwargs)
        else:
            instance = super(model, cls).from_db(db, field_names, values, **kwargs)
        take_snapshot(instance, field_names, values)
        return instance

    @functools.wraps(model.refresh_from_db)
    def refresh_from_db(self, using=None, fields=None, **kwargs):
        if own_refresh is not None:
            own_refresh(self, using=using, fields=fields, **kwargs)
        else:
            super(model, self).refresh_from_db(using=using, fields=fields, **kwargs)
        update_snapshot(self, refresh_fields_attnames(self, fields))

    model.from_db = classmethod(from_db)
    model.refresh_from_db = refresh_from_db
    model._seo_auto_redirect_hooks = True


# --- save hooks -----------------------------------------------------------------------


@dataclass(frozen=True)
class Pending:
    """What :func:`before_save` learnt about the stored row."""

    adding: bool
    old_live: bool = False
    old_url: str | None = None
    old_site: int | None = None


def source_identity(instance) -> str:
    """``"app_label.model_name:pk"`` of the concrete model, or ``""`` when it would not fit the column."""
    identity = f"{instance._meta.concrete_model._meta.label_lower}:{instance.pk}"
    return identity if len(identity) <= _SOURCE_OBJECT_MAX else ""


def _describe(instance) -> str:
    try:
        return f"{instance._meta.label_lower}:{instance.pk}"
    except Exception:  # noqa: BLE001 - only used in log messages
        return type(instance).__name__


def before_save(instance, config: AutoRedirectConfig, update_fields=None, using=None) -> Pending | None:
    """Read the old URL and liveness when a tracked field changed. Never raises; ``None`` means no work.

    ``update_fields`` must be a collection, not a generator (the save reads it again).
    """
    if not auto_redirects_active():
        return None
    try:
        return _before_save(instance, config, update_fields, using)
    except Exception:  # noqa: BLE001 - a broken get_absolute_url or is_live must not break the save
        logger.exception("seo_suite: could not read the old URL of %s; no automatic redirect", _describe(instance))
        return None


def _written_attnames(model, update_fields) -> set[str] | None:
    if update_fields is None:
        return None
    return {model._meta.get_field(name).attname for name in update_fields}


def _before_save(instance, config: AutoRedirectConfig, update_fields, using) -> Pending | None:
    model = type(instance)
    tracked = config.attnames(model)
    snapshot = _stored_values(instance, tracked, using)
    if snapshot is None:
        return Pending(adding=True)
    written = _written_attnames(model, update_fields)
    changed = [
        name
        for name in tracked
        if (written is None or name in written)
        and name in instance.__dict__
        and name in snapshot
        and instance.__dict__[name] != snapshot[name]
    ]
    if not changed:
        return None
    old = _old_copy(instance, snapshot)
    old_live = config.live(old)
    return Pending(
        adding=False,
        old_live=old_live,
        old_url=old.get_absolute_url() if old_live else None,
        old_site=config.site(old),
    )


def _is_new(instance) -> bool:
    if instance.pk is None:
        return True
    # As Model.save_base: a new instance whose primary key has a default is inserted, never updated.
    return instance._state.adding and instance._meta.pk.has_default()


def _stored_values(instance, tracked: list[str], using=None) -> dict | None:
    """The stored row's values, from the snapshot or one ``SELECT``; ``None`` for a row that does not exist yet."""
    if _is_new(instance):
        return None
    snapshot = instance.__dict__.get(SNAPSHOT)
    if snapshot is None:
        names = [field.attname for field in instance._meta.concrete_fields]
    else:
        names = [name for name in tracked if name in instance.__dict__ and name not in snapshot]
        if not names:
            return snapshot
    db = using or instance._state.db or router.db_for_write(type(instance), instance=instance)
    rows = list(type(instance)._base_manager.using(db).filter(pk=instance.pk).values(*names)[:1])
    if not rows:
        return None
    merged = {**(snapshot or {}), **rows[0]}
    instance.__dict__[SNAPSHOT] = merged
    return merged


def _old_copy(instance, snapshot: dict):
    """A shallow copy of ``instance`` with the stored values back, and stale related objects dropped."""
    old = copy.copy(instance)
    relations = {field.attname: field for field in instance._meta.concrete_fields if field.is_relation}
    changed = set()
    for name, value in snapshot.items():
        if name in old.__dict__ and old.__dict__[name] != value:
            old.__dict__[name] = value
            changed.add(name)
            field = relations.get(name)
            if field is not None and field.is_cached(old):
                field.delete_cached_value(old)
    _drop_generic_caches(old, changed)
    return old


def _drop_generic_caches(old, changed: set[str]) -> None:
    """Forget a cached generic foreign key object whose content type or object id changed."""
    meta = old._meta
    for field in meta.private_fields:
        parts = (getattr(field, "ct_field", None), getattr(field, "fk_field", None))
        if None in parts or not hasattr(field, "is_cached"):
            continue
        attnames = {meta.get_field(parts[0]).attname, meta.get_field(parts[1]).attname}
        if attnames & changed and field.is_cached(old):
            field.delete_cached_value(old)


def after_save(instance, config: AutoRedirectConfig, pending: Pending | None, update_fields=None) -> None:
    """Refresh the snapshot and schedule the redirect work for after the commit. Never raises."""
    try:
        _commit_snapshot(instance, None if update_fields is None else _written_attnames(type(instance), update_fields))
        if pending is not None and auto_redirects_active():
            _dispatch(instance, config, pending)
    except Exception:  # noqa: BLE001 - the save has happened; a redirect failure must not undo it
        logger.exception("seo_suite: automatic redirect for %s failed", _describe(instance))


def _dispatch(instance, config: AutoRedirectConfig, pending: Pending) -> None:
    if not config.live(instance):
        return  # live to draft: the old URL is not public any more, and the new one is not either
    new_url = instance.get_absolute_url()
    site_id = config.site(instance)
    using = instance._state.db  # wait for the save's own transaction; the rule goes to Redirect's alias
    if pending.adding or not pending.old_live or pending.old_site != site_id:
        # The object became visible at new_url: only stale automatic rules from there go.
        new = _app_url(new_url)
        if new is not None:
            _schedule(partial(_forget_reused, normalise.normalise_path(_path_only(new)), site_id, ""), using)
        return
    change = _prepare(pending.old_url, new_url, site_id, "", source_identity(instance))
    if change is not None:
        _schedule(partial(_apply_change, change), using)


# --- record_url_change ----------------------------------------------------------------


@dataclass(frozen=True)
class UrlChange:
    source: str  #: normalised old path: the rule's source
    new_path: str  #: normalised new path
    target: str  #: the new URL, app-relative, as the rule stores it
    site_id: int | None
    language: str
    source_object: str


def record_url_change(old_url, new_url, *, site_id=None, language="", source_object="") -> bool:
    """Redirect ``old_url`` to ``new_url`` (301, automatic) once the current transaction commits.

    Both URLs are what ``get_absolute_url()`` returns: a path (with the script
    prefix, which is removed) or an absolute URL on one of the ``ALLOWED_HOSTS``.
    An URL on another host, or two URLs on different hosts, is refused and
    logged. ``site_id`` ``None`` makes the rule apply to all sites; ``language``
    ``""`` to all languages. ``source_object`` is stored on the rule
    (``"app_label.model_name:pk"`` by convention; at most 255 characters).

    Returns whether work was scheduled: ``False`` when the paths are equal, a URL
    is refused, the feature is off (:func:`auto_redirects_disabled`) or the
    redirects app is not installed. Raises ``ValueError`` for a bad ``site_id``
    or ``language``. Errors after the commit are logged, never raised.
    """
    if site_id is not None and (isinstance(site_id, bool) or not isinstance(site_id, int) or site_id < 1):
        raise ValueError("site_id must be a positive integer or None")
    from .validation import LANGUAGE_MAX_LENGTH, LANGUAGE_PATTERN

    language = normalise.normalise_language(language)
    if language and (len(language) > LANGUAGE_MAX_LENGTH or not LANGUAGE_PATTERN.match(language)):
        raise ValueError(f"language {language!r} is not a language code such as en or pt-br")
    if not auto_redirects_active():
        return False
    change = _prepare(old_url, new_url, site_id, language, str(source_object or "")[:_SOURCE_OBJECT_MAX])
    if change is None:
        return False
    return _schedule(partial(_apply_change, change), None)


def _prepare(old_url, new_url, site_id, language, source_object) -> UrlChange | None:
    """Validate the two URLs; ``None`` (logged when refused) when no rule should be written."""
    old, new = _app_url(old_url), _app_url(new_url)
    if old is None or new is None or not _same_host(old_url, new_url):
        logger.warning(
            "seo_suite: no automatic redirect from %r to %r: only paths on this site are redirected",
            str(old_url)[:200],
            str(new_url)[:200],
        )
        return None
    source = normalise.normalise_path(_path_only(old))
    new_path = normalise.normalise_path(_path_only(new))
    if source == new_path:
        return None
    if len(source) > normalise.MAX_LENGTH or len(new) > normalise.MAX_LENGTH:
        logger.warning("seo_suite: no automatic redirect from %r: the URL is too long", source[:200])
        return None
    return UrlChange(source, new_path, new, site_id, language, source_object)


def _path_only(url: str) -> str:
    return url.split("?", 1)[0]


def _same_host(old_url, new_url) -> bool:
    old_host, new_host = urlsplit(str(old_url)).netloc.lower(), urlsplit(str(new_url)).netloc.lower()
    return not (old_host and new_host and old_host != new_host)


def _host_allowed(host: str) -> bool:
    from django.conf import settings
    from django.http.request import split_domain_port, validate_host

    allowed = list(settings.ALLOWED_HOSTS)
    if settings.DEBUG and not allowed:
        allowed = [".localhost", "127.0.0.1", "[::1]"]
    domain, _port = split_domain_port(host)
    return bool(domain) and validate_host(domain, allowed)


def _app_url(url) -> str | None:
    """``url`` as an app-relative path plus query (no fragment), or ``None`` when it is not on this site."""
    if not isinstance(url, str) or not url or normalise.has_control_characters(unquote(url)):
        return None
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.scheme or parts.netloc:
        if parts.scheme not in ("", "http", "https") or not _host_allowed(parts.netloc):
            return None
    path = parts.path or ("/" if parts.netloc else "")
    if normalise.target_kind(path) != normalise.TARGET_INTERNAL:
        return None  # relative, //host, /\host
    app_url = _strip_script_prefix(path) + ("?" + parts.query if parts.query else "")
    # Checked again after the prefix is gone: "/prefix//evil.example" must not become "//evil.example".
    return app_url if normalise.target_kind(app_url) == normalise.TARGET_INTERNAL else None


def _strip_script_prefix(path: str) -> str:
    from django.urls import get_script_prefix

    prefix = get_script_prefix()
    if prefix == "/":
        return path
    if path == prefix.rstrip("/"):
        return "/"
    if path.startswith(prefix):
        return "/" + path[len(prefix) :]
    return path


def _schedule(work, using) -> bool:
    """Run ``work`` after the transaction on ``using`` commits (default: the alias rules are written to)."""
    if not apps.is_installed(APP):
        logger.warning("seo_suite: automatic redirects need %s in INSTALLED_APPS; nothing recorded", APP)
        return False
    if using is None:
        using = _redirect_alias()[1]
    transaction.on_commit(partial(_guarded, work), using=using, robust=True)
    return True


def _guarded(work) -> None:
    try:
        work()
    except Exception:  # noqa: BLE001 - after the commit: log, never raise
        logger.exception("seo_suite: writing an automatic redirect failed")


# --- after the commit ---------------------------------------------------------------


def _redirect_alias():
    from .models import Redirect

    return Redirect, router.db_for_write(Redirect)


def _apply_change(change: UrlChange) -> None:
    """Upsert old → new, flatten rules that pointed at the old URL, drop automatic rules from the new one."""
    model, alias = _redirect_alias()
    changed = False
    try:
        with suppress_rule_invalidation():
            if _upsert(model, alias, change):
                changed = True
                changed = _flatten_into(model, alias, change) or changed
            changed = _forget_reused(change.new_path, change.site_id, change.language, invalidate=False) or changed
    finally:
        if changed:
            invalidate_redirects(using=alias)


def _upsert(model, alias, change: UrlChange) -> bool:
    """Point the automatic rule for ``change.source`` at the new URL, creating it if needed.

    Update first, then create in a savepoint, and on ``IntegrityError`` (a
    concurrent save created it) update once more. ``False`` when a rule written
    by hand holds the source in this scope: it is kept.
    """
    key = normalise.match_key(normalise.EXACT, change.language, change.source)
    scope = change.site_id or 0
    existing = model.objects.using(alias).filter(match_key=key, site_scope=scope, auto_created=True)
    values = {
        "target": change.target,
        "status": AUTO_STATUS,
        "enabled": True,
        "source_object": change.source_object,
        "updated_at": timezone.now(),
    }
    if existing.update(**values):
        return True
    try:
        with transaction.atomic(using=alias):
            model.objects.using(alias).create(
                source=change.source,
                match_type=normalise.EXACT,
                site_id=change.site_id,
                language=change.language,
                target=change.target,
                status=AUTO_STATUS,
                auto_created=True,
                source_object=change.source_object,
            )
        return True
    except IntegrityError:
        if existing.update(**values):
            return True
    logger.warning(
        "seo_suite: a redirect written by hand already answers %r; no automatic redirect to %r was created",
        change.source[:200],
        change.target[:200],
    )
    return False


def _covered(qs, site_id, language: str):
    """Rules whose every request the new rule also answers (its site or all; its language or a variant)."""
    if site_id is not None:
        qs = qs.filter(site_scope=site_id)
    if language:
        qs = qs.filter(Q(language=language) | Q(language__startswith=language + "-"))
    return qs


def _flatten_into(model, alias, change: UrlChange) -> bool:
    """One ``UPDATE`` on the indexed ``target_key``: A → old becomes A → new.

    Left alone: rules whose source is the new path (they would become self
    redirects; the comparison follows the database collation, so on a
    case-insensitive one ``/New`` is left too, which only keeps a chain), and
    targets with a query string or fragment, which the new URL would drop.
    """
    old_key = normalise.target_key(change.source)
    qs = model.objects.using(alias).filter(target_key=old_key, status__in=_REDIRECT_STATUSES)
    qs = _covered(qs, change.site_id, change.language)
    qs = qs.exclude(source=change.new_path).exclude(target__contains="?").exclude(target__contains="#")
    return bool(qs.update(target=change.target, updated_at=timezone.now()))


def _forget_reused(new_path: str, site_id, language: str, *, invalidate: bool = True) -> bool:
    """Delete automatic rules whose source is ``new_path``, now a live page; keep (and log) hand-written ones.

    One ``SELECT`` on the indexed match key; a delete only when something is found.
    """
    model, alias = _redirect_alias()
    keys = {normalise.match_key(normalise.EXACT, lang, new_path) for lang in ("", language)}
    rows = _covered(model.objects.using(alias).filter(match_key__in=keys), site_id, "")
    found = [(pk, auto, source) for pk, auto, source in rows.values_list("pk", "auto_created", "source")]
    found = [row for row in found if row[2] == new_path]  # clear-text compare: a hash collision is harmless
    for pk, _auto, _source in (row for row in found if not row[1]):
        logger.warning(
            "seo_suite: redirect %s (written by hand) has source %r, which is a live page again; it is kept "
            "and answers only if that page returns 404",
            pk,
            new_path[:200],
        )
    auto_ids = [pk for pk, auto, _source in found if auto]
    if not auto_ids:
        return False
    from seo_suite.maintenance import _raw_delete

    # One DELETE without loading the rows (the purge helper's wrapper): no signal, so invalidate here.
    _raw_delete(model.objects.using(alias).filter(pk__in=auto_ids), alias)
    if invalidate:
        invalidate_redirects(using=alias)
    return True
