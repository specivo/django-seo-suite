"""Export redirect rules as CSV or JSON Lines (F09), streamed.

Rows are read in primary-key order, :data:`CHUNK` at a time, each chunk with
``pk > last key seen`` (a keyset walk): no offset, no list of all rows, and on
MySQL and MariaDB no driver buffer of the whole table. Memory stays flat
whatever the number of rules.
"""

from __future__ import annotations

from collections.abc import Iterator

from django.db import models

from . import fileformat
from .models import Redirect

CHUNK = 2000

_FIELDS = (
    "pk",
    "source",
    "target",
    "status",
    "match_type",
    "site_id",
    "language",
    "keep_query",
    "enabled",
    "auto_created",
    "note",
    "source_object",
    "hits",
    "last_hit_at",
    "created_at",
    "updated_at",
)


def rules_queryset(*, site: int | None = None, auto: bool | None = None) -> models.QuerySet:
    """The rules an export covers: one site's (``site``), and only automatic or only manual ones (``auto``)."""
    queryset = Redirect.objects.all()
    if site is not None:
        queryset = queryset.filter(site_scope=site)
    if auto is not None:
        queryset = queryset.filter(auto_created=auto)
    return queryset


def export_rows(queryset: models.QuerySet | None = None, *, chunk: int = CHUNK) -> Iterator[dict]:
    """Every rule of ``queryset`` as a dict of the file columns, in primary-key order."""
    queryset = (queryset if queryset is not None else Redirect.objects.all()).order_by()
    last = None
    while True:
        page = queryset if last is None else queryset.filter(pk__gt=last)
        rows = list(page.order_by("pk").values(*_FIELDS)[:chunk])
        if not rows:
            return
        last = rows[-1]["pk"]
        for row in rows:
            yield _file_row(row)
        if len(rows) < chunk:
            return


def _file_row(row: dict) -> dict:
    row.pop("pk")
    for name in ("last_hit_at", "created_at", "updated_at"):
        if row[name] is not None:
            row[name] = row[name].isoformat()
    return row


def export_lines(queryset: models.QuerySet | None, fmt: str) -> Iterator[str]:
    """The export file as text lines, header first."""
    return fileformat.lines(export_rows(queryset), fmt)
