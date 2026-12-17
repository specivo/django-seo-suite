"""Where ``seo_check`` takes its URLs from.

Each source yields ``(checkpoint, entries)`` batches; the run stores the checkpoint
with the batch in the work file, so a run stopped by ``--max-seconds`` while
collecting continues from the next batch. A URL listed by several sources is
evaluated once and keeps every origin.

==============  ===========================================================================
``sitemaps``    every ``<loc>`` of every public sitemap section (``SEO_SUITE["SITEMAPS"]``),
                one page of a section per batch (the snapshot's walk); hidden sections only
                with ``--show-hidden``. Records sitemap membership.
``seopath``     ``SeoPath.path`` of every path rule, keyset by primary key, 1,000 a query
                (only when ``seo_suite.contrib.seopath`` is installed).
``objects``     ``get_absolute_url()`` of every row of each ``OBJECT_MODELS`` model, keyset
                by primary key, 1,000 a query (off by default: sitemaps usually list them).
dotted path     a callable returning an iterable of paths/URLs or ``(path, obj)`` pairs.
==============  ===========================================================================

``--url`` and ``--urls-file`` replace the configured sources.
"""

from __future__ import annotations

import io
import logging
import sys
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

from django.apps import apps
from django.db.models import QuerySet
from django.utils.module_loading import import_string

from ..adoption.sources import Entry, file_batches, request_target, sitemap_batches
from .workfile import ORIGIN_BITS

logger = logging.getLogger("seo_suite")

__all__ = ["Source", "build_sources"]

#: Rows read per query by the keyset sources.
CHUNK = 1000


@dataclass(frozen=True)
class Source:
    """A named source: ``batches(checkpoint)`` yields ``(checkpoint, entries)``."""

    name: str
    origin: str
    batches: Callable[[str | None], Iterator[tuple[str, list[Entry]]]]
    #: Whether it records sitemap membership.
    sitemaps: bool = False


def _object_label(item) -> str | None:
    meta = getattr(item, "_meta", None)
    pk = getattr(item, "pk", None)
    return f"{meta.label_lower}:{pk}" if meta is not None and pk is not None else None


def _keyset(queryset: QuerySet, checkpoint: str | None) -> Iterator[list]:
    """Rows of ``queryset`` by primary key, :data:`CHUNK` a query, after the pk in ``checkpoint``."""
    last = queryset.model._meta.pk.to_python(checkpoint) if checkpoint else None
    ordered = queryset.order_by("pk")
    while True:
        window = ordered if last is None else ordered.filter(pk__gt=last)
        rows = list(window[:CHUNK])
        if not rows:
            return
        yield rows
        last = rows[-1].pk
        if len(rows) < CHUNK:
            return


def seopath_batches(checkpoint: str | None) -> Iterator[tuple[str, list[Entry]]]:
    if not apps.is_installed("seo_suite.contrib.seopath"):
        return
    from ..contrib.seopath.models import SeoPath

    for rows in _keyset(SeoPath.objects.only("pk", "path"), checkpoint):
        entries = []
        for row in rows:
            found = request_target(row.path) if str(row.path).startswith("/") else None
            if found is not None:
                entries.append(Entry(found[1]))
        yield str(rows[-1].pk), entries


def _object_models() -> list:
    from ..conf import get_settings

    models = []
    for label in get_settings().get("OBJECT_MODELS") or []:
        try:
            model = apps.get_model(str(label))
        except (LookupError, ValueError):
            continue
        if hasattr(model, "get_absolute_url"):
            models.append(model)
    return models


def _absolute_url(obj) -> str | None:
    try:
        return obj.get_absolute_url()
    except Exception:  # noqa: BLE001 - one bad row must not stop the run
        logger.debug("seo_suite: get_absolute_url() of %r failed", obj, exc_info=True)
        return None


def objects_batches(checkpoint: str | None) -> Iterator[tuple[str, list[Entry]]]:
    """Checkpoint ``"<model number>:<last pk>"``."""
    number, _, last = (checkpoint or "0:").partition(":")
    for index, model in enumerate(_object_models()):
        if index < int(number):
            continue
        start = last if index == int(number) else None
        for rows in _keyset(model._default_manager.all(), start or None):
            yield f"{index}:{rows[-1].pk}", _object_entries(rows)
        yield f"{index + 1}:", []


def _object_entries(rows) -> list[Entry]:
    entries = []
    for row in rows:
        found = request_target(_absolute_url(row) or "")
        if found is not None:
            entries.append(Entry(found[1], obj=_object_label(row), host=found[0]))
    return entries


def custom_batches(dotted: str) -> Callable[[str | None], Iterator[tuple[str, list[Entry]]]]:
    """A dotted callable's paths (or ``(path, obj)`` pairs); the checkpoint is the count read."""

    def batches(checkpoint: str | None):
        skip = int(checkpoint or 0)
        batch: list[Entry] = []
        count = 0
        for value in import_string(dotted)():
            count += 1
            if count <= skip:
                continue
            path, obj = value if isinstance(value, tuple | list) and len(value) == 2 else (value, None)
            found = request_target(str(path or ""))
            if found is not None:
                batch.append(Entry(found[1], obj=_object_label(obj), host=found[0]))
            if len(batch) >= CHUNK:
                yield str(count), batch
                batch = []
        yield str(count), batch

    return batches


def explicit_batches(urls: list[str]) -> Callable[[str | None], Iterator[tuple[str, list[Entry]]]]:
    def batches(checkpoint: str | None):
        entries = []
        for url in urls:
            found = request_target(url)
            if found is not None:
                entries.append(Entry(found[1], host=found[0]))
        yield "done", entries

    return batches


def stdin_batches(checkpoint: str | None):
    """Lines of standard input (read once: a resumed run does not read them again)."""
    entries = []
    stream = (
        io.TextIOWrapper(sys.stdin.buffer, encoding="utf-8", errors="replace")
        if hasattr(sys.stdin, "buffer")
        else sys.stdin
    )
    for line in stream:
        text = line.strip()
        if text and not text.startswith("#"):
            found = request_target(text)
            if found is not None:
                entries.append(Entry(found[1], host=found[0]))
        if len(entries) >= CHUNK:
            yield "reading", entries
            entries = []
    yield "done", entries


def build_sources(
    names: list[str],
    *,
    urls: list[str],
    url_files: list[str],
    sitemap_options: dict,
) -> list[Source]:
    """The sources of a run: ``--url``/``--urls-file`` when given, else ``names``.

    ``sitemap_options``: ``host``, ``protocol`` and ``include_hidden`` of the sitemap walk.
    """
    if urls or url_files:
        sources = [Source("url", "url", explicit_batches(urls))] if urls else []
        return sources + [_file_source(number, path) for number, path in enumerate(url_files)]
    return [_named_source(name, sitemap_options) for name in names]


def _file_source(number: int, path: str) -> Source:
    if path == "-":
        return Source("stdin", "url", stdin_batches)
    return Source(f"file:{number}", "url", lambda cp, p=Path(path): file_batches(p, checkpoint=cp))


def _named_source(name: str, sitemap_options: dict) -> Source:
    if name == "sitemaps":
        return Source(
            "sitemaps", "sitemaps", lambda cp: sitemap_batches(**sitemap_options, checkpoint=cp), sitemaps=True
        )
    if name == "seopath":
        return Source("seopath", "seopath", seopath_batches)
    if name == "objects":
        return Source("objects", "objects", objects_batches)
    return Source(name, "custom", custom_batches(name))


def origin_bit(source: Source) -> int:
    return ORIGIN_BITS.get(source.origin, ORIGIN_BITS["custom"])
