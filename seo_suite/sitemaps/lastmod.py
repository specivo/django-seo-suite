"""``lastmod`` values: which field they come from and how they are written.

Search engines use ``lastmod`` only while it stays accurate. With
``SeoSitemap.lastmod_cleanup`` (off by default, so an upgrade writes the values
0.4.0 wrote) a value is cleaned before it is written:

* a naive datetime is made aware in the default time zone;
* microseconds are dropped (``2026-01-01T10:00:00+00:00``, written with ``date:"c"``);
* a value in the future is dropped (the ``<lastmod>`` element is left out, not the URL);
* a ``date`` stays a date (``2026-01-01``), which the protocol allows.
"""

from __future__ import annotations

import datetime

from django.core.exceptions import FieldDoesNotExist
from django.db import models
from django.db.models import Count, Max, Q
from django.utils import timezone

#: Field names tried, in order, when ``SeoSitemap.lastmod_field`` is left to the default.
LASTMOD_FIELD_NAMES = ("updated_at", "modified", "date_modified", "updated", "last_modified")


def default_lastmod_field(model) -> str | None:
    """The first concrete date or datetime field of ``model`` named in :data:`LASTMOD_FIELD_NAMES`."""
    meta = getattr(model, "_meta", None)
    if meta is None:
        return None
    for name in LASTMOD_FIELD_NAMES:
        try:
            field = meta.get_field(name)
        except FieldDoesNotExist:
            continue
        # DateTimeField is a subclass of DateField.
        if getattr(field, "concrete", False) and isinstance(field, models.DateField):
            return name
    return None


def _now() -> datetime.datetime:
    now = timezone.now()
    if timezone.is_naive(now):  # USE_TZ = False
        now = timezone.make_aware(now, timezone.get_default_timezone())
    return now


def clean_lastmod(value, now: datetime.datetime | None = None):
    """``value`` as it should be written, or ``None`` (missing, not a date, or in the future)."""
    if isinstance(value, datetime.datetime):
        if timezone.is_naive(value):
            value = timezone.make_aware(value, timezone.get_default_timezone())
        if value > (now or _now()):
            return None
        return value.replace(microsecond=0)
    if isinstance(value, datetime.date):
        today = timezone.localtime(now or _now(), timezone.get_default_timezone()).date()
        return None if value > today else value
    return None


def comparable(value) -> datetime.datetime:
    """``value`` as an aware datetime, so dates, naive and aware datetimes can be compared."""
    if not isinstance(value, datetime.datetime):
        value = datetime.datetime.combine(value, datetime.time.min)
    if timezone.is_naive(value):
        value = timezone.make_aware(value, timezone.get_default_timezone())
    return value


def latest(values):
    """The latest of the values, or ``None`` when one is missing (the protocol's "all or nothing").

    Raw values (``lastmod_cleanup`` off) may mix dates with naive and aware
    datetimes; a value that is not a date gives ``None``, as in Django.
    """
    best = None
    for value in values:
        if value is None or not isinstance(value, datetime.date):
            return None
        if best is None or comparable(value) > comparable(best):
            best = value
    return best


def lastmod_cutoff(model, field: str):
    """``(cutoff, now)``: the latest value of ``field`` that is not in the future, as the database compares it."""
    now = _now()
    if isinstance(model._meta.get_field(field), models.DateTimeField):
        return timezone.now(), now  # naive when USE_TZ = False, as the database expects then
    return timezone.localtime(now, timezone.get_default_timezone()).date(), now


def latest_in_queryset(queryset, field: str, *, cleanup: bool = True):
    """``MAX(field)`` over ``queryset``. One query.

    ``cleanup``: future values are excluded and the result is cleaned. Without
    it the raw maximum is returned, or ``None`` when a row has no value (the
    rule of Django's ``Sitemap.get_latest_lastmod``).
    """
    if not cleanup:
        row = queryset.aggregate(latest=Max(field), missing=Count("pk", filter=Q(**{f"{field}__isnull": True})))
        return None if row["missing"] else row["latest"]
    cutoff, now = lastmod_cutoff(queryset.model, field)
    value = queryset.filter(**{f"{field}__lte": cutoff}).aggregate(latest=Max(field))["latest"]
    return clean_lastmod(value, now)
