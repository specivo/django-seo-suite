"""Where ``seo_snapshot`` takes its URLs from: the site's sitemaps and URL list files.

Each source yields ``(checkpoint, entries)`` batches. The snapshot stores the
checkpoint with the batch in its work file, so a run stopped by ``--max-seconds``
while collecting continues from the next batch. A checkpoint is a plain string the
same source understands when the run starts again.
"""

from __future__ import annotations

import hashlib
import logging
import types
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from django.urls import Resolver404, resolve

from .readers import open_records
from .records import heuristic_pattern, normalise_path

logger = logging.getLogger("seo_suite")

#: Lines of a URL list read per batch.
FILE_BATCH = 1000


@dataclass(frozen=True)
class Entry:
    """One URL to snapshot. ``target`` is the path and query asked for."""

    target: str
    in_sitemap: bool | None = None
    section: str | None = None
    obj: str | None = None
    host: str | None = None  #: the host the source named, ``None`` for a bare path


def request_target(url: str) -> tuple[str | None, str] | None:
    """``(host, path?query)`` of a URL or path; ``None`` when it cannot be asked for.

    The path keeps its trailing slash (``/a`` and ``/a/`` are different requests);
    percent-encoding is put in one form and control characters are escaped.
    """
    url = (url or "").strip()
    if not url:
        return None
    try:
        parts = urlsplit(url)
        host = parts.hostname
    except ValueError:
        return None
    if parts.scheme and parts.scheme.lower() not in ("http", "https"):
        return None
    if not host and not url.startswith("/"):
        return None
    path = normalise_path(parts.path or "/")
    path = "".join(f"%{ord(c):02X}" if ord(c) <= 0x20 or ord(c) == 0x7F else c for c in path)
    query = "".join(f"%{ord(c):02X}" if ord(c) <= 0x20 or ord(c) == 0x7F else c for c in parts.query)
    target = f"{path}?{query}" if query else path
    if len(target) > 2000:
        return None
    return (host.lower() if host else None), target


def sample_key(target: str) -> int:
    """A stable pseudo-random number per URL, so a sample is the same on every run."""
    return int.from_bytes(hashlib.blake2b(target.encode(), digest_size=6).digest(), "big")


def url_pattern(target: str) -> str:
    """The Django route ``target`` resolves to (``/products/<slug:slug>/``), else a guessed pattern."""
    path = target.split("?", 1)[0]
    try:
        match = resolve(path)
    except (Resolver404, ValueError, TypeError):
        return heuristic_pattern(path)
    except Exception:  # noqa: BLE001 - a broken URLconf entry must not stop the snapshot
        logger.debug("seo_suite: could not resolve %s for its pattern", path, exc_info=True)
        return heuristic_pattern(path)
    route = getattr(match, "route", None)
    if not route:
        return heuristic_pattern(path)
    return ("/" + route.lstrip("^").rstrip("$"))[:200]


# -- sitemaps ----------------------------------------------------------------------------------
def _object_label(item) -> str | None:
    meta = getattr(item, "_meta", None)
    pk = getattr(item, "pk", None)
    if meta is None or pk is None:
        return None
    return f"{meta.label_lower}:{pk}"


def sitemap_batches(
    *, host: str, protocol: str, include_hidden: bool, checkpoint: str | None
) -> Iterator[tuple[str, list[Entry]]]:
    """Every URL of every sitemap section, one page of a section per batch.

    Hidden sections (``SITEMAP_HIDDEN``) only with ``include_hidden``. The checkpoint
    is ``"<section number>:<next page>"``. A section that fails is logged and skipped.
    """
    from ..sitemaps.discovery import get_sitemaps
    from ..sitemaps.render import section_pages

    start_section, start_page = (int(part) for part in (checkpoint or "0:1").split(":"))
    site = types.SimpleNamespace(domain=host, name=host)
    for number, (name, sitemap) in enumerate(get_sitemaps(include_hidden=include_hidden).items()):
        if number < start_section:
            continue
        try:
            pages = section_pages(sitemap)
        except Exception:  # noqa: BLE001 - one broken section must not stop the others
            logger.exception("seo_suite: sitemap section %r failed; its URLs are not in the snapshot", name)
            continue
        first = start_page if number == start_section else 1
        for page in range(first, pages.num_pages + 1):
            urls = _page_urls(sitemap, name, page, (site, protocol, pages.bounds))
            yield f"{number}:{page + 1}", list(_sitemap_entries(urls, name))
        yield f"{number + 1}:1", []


def _page_urls(sitemap, name: str, page: int, where: tuple) -> list[dict]:
    """The URL entries of one sitemap page (``where`` is site, protocol, bounds); none (logged) on failure."""
    from ..sitemaps.base import SeoSitemap

    site, protocol, bounds = where
    try:
        if isinstance(sitemap, SeoSitemap):
            return sitemap._seo_get_urls(page, site, protocol, bounds=bounds)
        return sitemap.get_urls(page=page, site=site, protocol=protocol)
    except Exception:  # noqa: BLE001 - one broken page must not stop the others
        logger.exception("seo_suite: page %s of sitemap section %r failed", page, name)
        return []


def _sitemap_entries(urls: list[dict], section: str) -> Iterator[Entry]:
    for url in urls:
        found = request_target(str(url.get("location") or ""))
        if found is not None:
            yield Entry(found[1], True, section, _object_label(url.get("item")), found[0])


# -- URL list files ---------------------------------------------------------------------------
def file_batches(path: Path, *, input_format: str = "auto", checkpoint: str | None = None, **reader_options):
    """URLs of a text file (one URL or path per line, ``#`` comments), a snapshot or a crawl export.

    The checkpoint is the number of entries already read.
    """
    skip = int(checkpoint or 0)
    batch: list[Entry] = []
    count = 0
    for url in _file_urls(path, input_format, **reader_options):
        count += 1
        if count <= skip:
            continue
        found = request_target(url)
        if found is not None:
            batch.append(Entry(found[1], host=found[0]))
        if len(batch) >= FILE_BATCH:
            yield str(count), batch
            batch = []
    yield str(count), batch


def _file_urls(path: Path, input_format: str, **reader_options) -> Iterator[str]:
    if input_format == "text" or (input_format == "auto" and Path(path).suffix.lower() in (".txt", ".list", "")):
        yield from _text_lines(path)
        return
    with open_records(path, input_format=input_format, **reader_options) as reader:
        for record in reader:
            yield str(record.get("url") or "")


def _text_lines(path: Path) -> Iterator[str]:
    from .readers import capped_lines

    with open(path, "rb") as handle:
        for line in capped_lines(handle, on_oversize=lambda n: logger.warning("URL list line %s is too long", n)):
            text = line.decode("utf-8-sig" if not line.startswith(b"\xef\xbb\xbf") else "utf-8-sig", "replace").strip()
            if text and not text.startswith("#"):
                yield text
