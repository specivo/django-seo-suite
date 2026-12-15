"""Queue changes for IndexNow: receivers on the models of the public sitemap sections.

* ``post_save`` queues ``(section, model, pk)``; the URL is built at send time,
  through the sitemap, so a draft or noindex item queues a row that sends nothing.
* ``pre_delete`` checks whether the section lists the item (one query plus its
  resolution) and, if so, queues its URL.
* The insert runs on commit (``transaction.on_commit``): no row for a rolled-back
  save, no write and no network inside the save's transaction. One insert per
  section, duplicates ignored (unique ``dedupe_key``).
* Any failure is logged on ``seo_suite`` and dropped: a save or delete never fails
  because of IndexNow.

Receivers are connected with ``sender=`` only while a key is set,
``ENQUEUE_ON_SAVE`` is true and the indexing guard does not cover every host,
and only for the model of ``items()`` of each public section (and its concrete
model). Hidden sections are never watched. They follow ``setting_changed``.
A ``pre_delete`` receiver makes Django delete those models row by row instead
of with one statement (as the sitemap cache receivers do when its TTL is set).
"""

from __future__ import annotations

import hashlib
import logging
from functools import partial

from django.db import IntegrityError, connections, router, transaction

from seo_suite.conf import get_settings
from seo_suite.guard import guards_every_host
from seo_suite.indexnow.building import default_site, items_by_pk, listed_urls, public_sections
from seo_suite.indexnow.config import indexnow_config

logger = logging.getLogger("seo_suite")

_UID = "seo_suite_indexnow"
#: Model -> the public sections whose ``items()`` it backs.
_connected: dict[type, tuple[str, ...]] = {}

INSERT_BATCH = 500


def dedupe_key(*parts: str) -> str:
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()


def _site_id():
    """The site a change belongs to, when URLs are built from ``django.contrib.sites``."""
    if get_settings()["CANONICAL_DOMAIN"]:
        return None
    from django.apps import apps

    if not apps.is_installed("django.contrib.sites"):
        return None
    from seo_suite.sites import get_current_site_id

    try:
        site_id = get_current_site_id(None)
    except Exception:  # noqa: BLE001 - no current site: the default one is used at send time
        return None
    return site_id if isinstance(site_id, int) and not isinstance(site_id, bool) and site_id >= 0 else None


def _active() -> bool:
    config = indexnow_config()
    return config.enabled and config.enqueue_on_save and not guards_every_host()


# -- queueing ------------------------------------------------------------------------------------
def _insert(rows: list[dict]) -> None:
    """Insert queue rows, ignoring duplicates; never raises."""
    from .models import PendingUrl

    try:
        alias = router.db_for_write(PendingUrl)
        objects = [PendingUrl(**row) for row in rows]
        if connections[alias].features.supports_ignore_conflicts:
            PendingUrl.objects.using(alias).bulk_create(objects, ignore_conflicts=True, batch_size=INSERT_BATCH)
            return
        for obj in objects:  # Oracle: no ignore_conflicts
            try:
                with transaction.atomic(using=alias):
                    obj.save(using=alias)
            except IntegrityError:
                pass
    except Exception:  # noqa: BLE001 - IndexNow must never break the page or the save
        logger.exception("seo_suite: could not queue %d change(s) for IndexNow", len(rows))


def _on_commit(rows: list[dict], using: str | None) -> None:
    if not rows:
        return
    try:
        transaction.on_commit(partial(_insert, rows), using=using)
    except Exception:  # noqa: BLE001
        logger.exception("seo_suite: could not schedule the IndexNow queue insert")


def _object_rows(instance, sections) -> list[dict]:
    label, pk, site_id = instance._meta.label_lower, str(instance.pk), _site_id()
    return [
        {
            "dedupe_key": dedupe_key(section, label, pk),
            "section": section,
            "object_label": label,
            "object_pk": pk,
            "site_id": site_id,
        }
        for section in sections
        if len(pk) <= 64
    ]


def enqueue_object(instance, sections=None, *, using: str | None = None) -> None:
    """Queue ``instance`` for the given public sections (default: every section whose model it is).

    For changes the signals do not see (``QuerySet.update``, ``bulk_create``).
    Queued on commit; nothing happens while IndexNow is off.
    """
    if not _active() or instance.pk is None:
        return
    if sections is None:
        sections = _connected.get(type(instance)) or _connected.get(instance._meta.concrete_model) or ()
    _on_commit(_object_rows(instance, sections), using)


def enqueue_url(url: str, *, using: str | None = None) -> None:
    """Queue one absolute URL (checked against the own hosts and the hidden folder when sent)."""
    if not _active() or not isinstance(url, str) or not url or len(url) > 2048:
        return
    _on_commit([{"dedupe_key": dedupe_key("url", url), "url": url, "site_id": _site_id()}], using)


# -- receivers -------------------------------------------------------------------------------------
def _on_save(sender, instance, raw=False, using=None, **kwargs):
    if raw:
        return
    try:
        sections = _connected.get(sender)
        if sections and _active() and instance.pk is not None:
            _on_commit(_object_rows(instance, sections), using)
    except Exception:  # noqa: BLE001
        logger.exception("seo_suite: could not queue a saved object for IndexNow")


def _on_delete(sender, instance, using=None, **kwargs):
    try:
        sections = _connected.get(sender)
        if not sections or not _active() or instance.pk is None:
            return
        _on_commit(_deleted_rows(instance, sections), using)
    except Exception:  # noqa: BLE001
        logger.exception("seo_suite: could not queue a deleted object for IndexNow")


def _deleted_rows(instance, sections) -> list[dict]:
    """The URLs the public sitemap lists for ``instance`` now, before it is deleted."""
    sitemaps = public_sections()
    site_id = _site_id()
    site = default_site(site_id)
    if site is None:
        return []
    rows = []
    for section in sections:
        sitemap = sitemaps.get(section)
        listed = items_by_pk(sitemap, [instance.pk]) if sitemap is not None else []
        for _item, url in listed_urls(sitemap, listed, site) if listed else []:
            if len(url) <= 2048:
                rows.append({"dedupe_key": dedupe_key("url", url), "url": url, "site_id": site_id})
    return rows


def _items_model(name, sitemap):
    """The model of ``items()`` (a queryset is built, not run); ``None`` for a list or a failure."""
    try:
        return getattr(sitemap.items(), "model", None)
    except Exception:  # noqa: BLE001 - e.g. a table that does not exist yet
        logger.warning("seo_suite: sitemap section %r: items() failed; its saves are not queued for IndexNow", name)
        return None


def wanted_models() -> dict[type, tuple[str, ...]]:
    """Models whose saves and deletes are queued, with their sections (none while inactive)."""
    if not _active():
        return {}
    wanted: dict[type, list[str]] = {}
    for name, sitemap in public_sections().items():
        model = _items_model(name, sitemap)
        if model is None:
            continue
        for each in {model, model._meta.concrete_model}:
            wanted.setdefault(each, []).append(name)
    return {model: tuple(dict.fromkeys(names)) for model, names in wanted.items()}


def sync_receivers() -> None:
    """Connect the receivers for :func:`wanted_models`; disconnect them from every other model."""
    from django.db.models.signals import post_save, pre_delete

    wanted = wanted_models()
    for model in set(_connected) - set(wanted):
        post_save.disconnect(sender=model, dispatch_uid=f"{_UID}_save")
        pre_delete.disconnect(sender=model, dispatch_uid=f"{_UID}_delete")
    for model in set(wanted) - set(_connected):
        post_save.connect(_on_save, sender=model, dispatch_uid=f"{_UID}_save")
        pre_delete.connect(_on_delete, sender=model, dispatch_uid=f"{_UID}_delete")
    _connected.clear()
    _connected.update(wanted)


def connected_models() -> dict[type, tuple[str, ...]]:
    return dict(_connected)


def _on_setting_changed(*, setting=None, **kwargs):
    if setting != "SEO_SUITE":
        return
    get_settings().reload()
    try:
        sync_receivers()
    except Exception:  # noqa: BLE001 - a bad setting must not break override_settings
        logger.exception("seo_suite: could not reconnect the IndexNow receivers")


def connect_receivers() -> None:
    """Called from ``AppConfig.ready()``; idempotent."""
    from django.core.signals import setting_changed

    setting_changed.connect(_on_setting_changed, dispatch_uid=f"{_UID}_setting_changed")
    try:
        sync_receivers()
    except Exception:  # noqa: BLE001 - a bad setting must not break startup
        logger.exception("seo_suite: could not connect the IndexNow receivers")
