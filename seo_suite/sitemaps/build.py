"""Static sitemap files: what ``manage.py seo_sitemap build`` writes.

For hosts where rendering a page on request is too slow, the same pages as
``seo_suite.sitemaps.urls`` are written to a directory the web server serves:

* ``sitemap-<section>-<n>.xml`` (``.xml.gz`` with ``gzip=True``) per page;
* ``sitemap.xml``: the index (always plain XML), listing the page files under ``base_url``.

Pages are cut by key (one page in memory at a time). With ``max_seconds`` the
pages whose files are oldest (missing first) are written first, so runs from
cron that each stop early still bring every file up to date. Each file is
written to a temporary file and moved into place with ``os.replace``, so a
reader never sees half a file and two overlapping runs only write the same
files twice. Files of pages a section no longer has are removed. Nothing is
written outside the output directory: file names are built from validated
section names and page numbers only.

Hidden sections (``SITEMAP_HIDDEN``) are never in the public build: its index
leaves them out and their page files left in the output directory (from a
time the section was public) are removed. ``hidden=True`` builds only the
hidden sections, into a directory of their own that the site serves under the
secret folder; there, page files of sections that are public again are removed.

Internal: the public surface is the ``seo_sitemap build`` command and its exit codes.
"""

from __future__ import annotations

import gzip
import logging
import os
import re
import tempfile
import time
import types
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from ..conf import get_settings
from .discovery import get_sitemaps, sitemap_sections
from .hidden import hidden_sitemaps
from .render import IndexEntry, render_index, render_section_page, section_pages

_PAGE_FILE = re.compile(r"^sitemap-(?P<section>[a-z0-9_-]+)-(?P<number>[0-9]+)\.xml(\.gz)?$")
_SITEMAP_NS = "http://www.sitemaps.org/schemas/sitemap/0.9"

logger = logging.getLogger("seo_suite")

INDEX_FILENAME = "sitemap.xml"
#: Records which kind of build (``public`` or ``hidden``) owns an output directory.
KIND_FILENAME = ".seo_suite_sitemaps"


class BuildError(ValueError):
    """A configuration problem: nothing was written."""


@dataclass
class BuildResult:
    written: list[str] = field(default_factory=list)
    #: Page files left for a later run (``max_seconds`` ran out).
    pending: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    dry_run: bool = False

    @property
    def done(self) -> bool:
        return not self.pending and not self.failed


@dataclass(frozen=True)
class BuildOptions:
    #: Section names to build; empty: every section.
    sections: tuple[str, ...] = ()
    #: Write the page files gzip-compressed (``.xml.gz``); the index stays plain XML.
    compress: bool = False
    #: Stop after the page that runs out of time; the rest is ``BuildResult.pending``.
    max_seconds: float | None = None
    dry_run: bool = False
    #: Build the hidden sections (into a directory served under the secret folder).
    hidden: bool = False


@dataclass
class _Page:
    section: str
    number: int
    filename: str
    lastmod: Any
    bounds: list | None


def page_filename(section: str, number: int, compress: bool = False) -> str:
    return f"sitemap-{section}-{number}.xml" + (".gz" if compress else "")


def default_base_url() -> str | None:
    """``https://<CANONICAL_DOMAIN>/``, else ``https://<current Site's domain>/``, else ``None``."""
    domain = get_settings()["CANONICAL_DOMAIN"]
    if not domain:
        from django.apps import apps

        if not apps.is_installed("django.contrib.sites"):
            return None
        from django.contrib.sites.models import Site

        domain = Site.objects.get_current().domain
    return f"https://{domain}/"


def parse_base_url(base_url: str) -> tuple[str, str, str]:
    """``(protocol, domain, base)``: the URL the files are served under, ending with ``/``."""
    parts = urlsplit(base_url or "")
    if parts.scheme not in ("http", "https") or not parts.netloc or parts.query or parts.fragment:
        # The value is not repeated: with --hidden it is the secret URL.
        raise BuildError("--base-url must be an http(s) URL with a host and no query")
    path = parts.path if parts.path.endswith("/") else parts.path + "/"
    return parts.scheme, parts.netloc, f"{parts.scheme}://{parts.netloc}{path}"


class SitemapBuilder:
    """Write the index and the page files of the configured sections into ``output``."""

    def __init__(self, output, base_url: str, options: BuildOptions | None = None):
        options = options or BuildOptions()
        self.output = Path(output)
        self.protocol, self.domain, self.base = parse_base_url(base_url)
        self.kind = "hidden" if options.hidden else "public"
        self.compress = options.compress
        self.max_seconds = options.max_seconds
        self.dry_run = options.dry_run
        self.config = hidden_sitemaps()
        if options.hidden:
            self._check_hidden_setup()
        configured, self.other_kind = self._configured(options.hidden)
        #: Every configured section of this kind, in order: the index lists them all, built in this run or not.
        self.section_names = list(configured)
        self.sitemaps = self._select(configured, options.sections, options.hidden, self._may_be_empty())
        self.site = self._site()

    def _check_hidden_setup(self) -> None:
        """``--hidden`` needs a usable setting and a base URL under the secret folder (never echoed)."""
        config = self.config
        if not config.configured or config.problems or config.missing_env:
            raise BuildError("SEO_SUITE['SITEMAP_HIDDEN'] is not usable; see 'manage.py check'")
        if config.prefix and f"/{config.prefix}/" not in urlsplit(self.base).path:
            raise BuildError("--base-url must be the URL of the secret folder (SITEMAP_HIDDEN['secret_path'])")

    def _may_be_empty(self) -> bool:
        """A public build with every section hidden still runs: it removes their old public files."""
        return (
            self.kind == "public" and self.config.configured and any(section.hidden for section in sitemap_sections())
        )

    def _configured(self, hidden: bool) -> tuple[dict, set[str]]:
        """The sections of this build's kind, and the names of the other kind (their files are removed).

        The other kind comes from every configured name, so a section whose class fails to load
        still has its files removed from the wrong directory.
        """
        every = get_sitemaps(include_hidden=True)
        mine = {name: sitemap for name, sitemap in every.items() if self.config.is_hidden(name) == hidden}
        other = {section.name for section in sitemap_sections() if self.config.is_hidden(section.name) != hidden}
        return mine, other

    @staticmethod
    def _select(sitemaps: dict, sections, hidden: bool = False, may_be_empty: bool = False) -> dict:
        if not sitemaps and may_be_empty and not sections:
            return {}
        if not sitemaps:
            kind = "hidden" if hidden else "public"
            raise BuildError(f"SEO_SUITE['SITEMAPS'] lists no usable {kind} section")
        if not sections:
            return sitemaps
        unknown = sorted(set(sections) - set(sitemaps))
        if unknown:
            raise BuildError(f"unknown section(s): {', '.join(unknown)} (known: {', '.join(sitemaps)})")
        return {name: sitemap for name, sitemap in sitemaps.items() if name in sections}

    def _site(self):
        """The ``Site`` with this domain when ``django.contrib.sites`` has one, else a stand-in."""
        from django.apps import apps

        if apps.is_installed("django.contrib.sites"):
            from django.contrib.sites.models import Site

            site = Site.objects.filter(domain__iexact=self.domain).first()
            if site is not None:
                return site
        return types.SimpleNamespace(domain=self.domain, name=self.domain)

    # -- the run -------------------------------------------------------------------
    def run(self) -> BuildResult:
        result = BuildResult(dry_run=self.dry_run)
        started = time.monotonic()
        self._check_kind()
        if not self.dry_run:
            self.output.mkdir(parents=True, exist_ok=True)
            (self.output / KIND_FILENAME).write_text(self.kind + "\n", encoding="ascii")
        pages = self._plan(result)
        for page in sorted(pages, key=self._age):
            if result.written and self._out_of_time(started):
                result.pending.append(page.filename)
                continue
            self._write_page(page, result)
        self._remove_stale(pages, result)
        self._write_index(pages, result)
        return result

    def _check_kind(self) -> None:
        """Refuse a directory that holds the other kind of build.

        A hidden build into the public directory would publish the secret in its
        ``sitemap.xml`` (and remove the public pages); a public build into the hidden
        directory would remove the hidden pages. A directory with an index but no
        marker comes from a public build of an earlier release.
        """
        try:
            kind = (self.output / KIND_FILENAME).read_text(encoding="ascii").strip()
        except FileNotFoundError:
            kind = "public" if (self.output / INDEX_FILENAME).exists() else self.kind
        except (OSError, ValueError):
            kind = "unknown"
        if kind != self.kind:
            raise BuildError(
                f"the output directory holds a {kind} sitemap build; write the {self.kind} build to a directory "
                "of its own"
            )

    def _out_of_time(self, started: float) -> bool:
        return self.max_seconds is not None and time.monotonic() - started >= self.max_seconds

    def _plan(self, result: BuildResult) -> list[_Page]:
        pages: list[_Page] = []
        for name, sitemap in self.sitemaps.items():
            try:
                info = section_pages(sitemap)
            except Exception:  # noqa: BLE001 - one broken section must not stop the others
                logger.exception("seo_suite: sitemap section %r failed; not built", name)
                result.failed.append(name)
                continue
            for number in range(1, info.num_pages + 1):
                lastmod = info.lastmods[number - 1] if number <= len(info.lastmods) else None
                filename = page_filename(name, number, self.compress)
                pages.append(_Page(name, number, filename, lastmod, info.bounds))
        return pages

    def _age(self, page: _Page) -> float:
        """Sort key: the file's mtime, missing files first."""
        try:
            return (self.output / page.filename).stat().st_mtime
        except OSError:
            return float("-inf")

    def _write_page(self, page: _Page, result: BuildResult) -> None:
        if self.dry_run:
            result.written.append(page.filename)
            return
        sitemap = self.sitemaps[page.section]
        try:
            rendered = render_section_page(sitemap, page.number, self.site, self.protocol, page.bounds)
            self._write(page.filename, rendered.content, compress=self.compress)
        except Exception:  # noqa: BLE001 - one broken page must not stop the others
            logger.exception("seo_suite: sitemap page %s failed", page.filename)
            result.failed.append(page.filename)
            return
        result.written.append(page.filename)

    def _existing_files(self) -> list[tuple[str, int, str]]:
        """``(section, number, filename)`` of the page files in the output directory."""
        if not self.output.is_dir():
            return []
        found = []
        for path in self.output.iterdir():
            match = _PAGE_FILE.match(path.name)
            if match:
                found.append((match["section"], int(match["number"]), path.name))
        return sorted(found)

    def _remove_stale(self, pages: list[_Page], result: BuildResult) -> None:
        """Delete page files of the built sections beyond their current page count, and every
        page file of a section of the other kind (a hidden section's files must not stay public)."""
        keep = {page.filename for page in pages}
        built = {page.section for page in pages}
        for section, _number, name in self._existing_files():
            path = self.output / name
            if (section in built and name not in keep) or section in self.other_kind:
                if not self.dry_run:
                    path.unlink(missing_ok=True)
                result.removed.append(path.name)

    def _remove_public_index(self, result: BuildResult) -> None:
        """``SITEMAP_HIDDEN["public_index"]`` is False: no public index, as the view answers 404."""
        if (self.output / INDEX_FILENAME).exists():
            if not self.dry_run:
                (self.output / INDEX_FILENAME).unlink(missing_ok=True)
            result.removed.append(INDEX_FILENAME)

    def _write_index(self, pages: list[_Page], result: BuildResult) -> None:
        """The index of every configured section.

        Sections built in this run list their page files that exist. The others
        (not selected with ``--section``, or failed while planning) keep the files
        already on disk, with the ``lastmod`` the previous index gave them.
        """
        if self.kind == "public" and not self.config.public_index:
            self._remove_public_index(result)
            return
        planned: dict[str, list[_Page]] = {}
        for page in pages:
            if self.dry_run or (self.output / page.filename).exists():
                planned.setdefault(page.section, []).append(page)
        built = {page.section for page in pages}
        previous = self._previous_lastmods()
        existing: dict[str, list[str]] = {}
        for section, _number, name in self._existing_files():
            existing.setdefault(section, []).append(name)
        entries = []
        for section in self.section_names:
            if section in built:
                entries.extend(IndexEntry(self.base + p.filename, p.lastmod) for p in planned.get(section, []))
            else:
                entries.extend(
                    IndexEntry(self.base + name, previous.get(self.base + name)) for name in existing.get(section, [])
                )
        if self.dry_run:
            result.written.append(INDEX_FILENAME)
            return
        self._write(INDEX_FILENAME, render_index(entries).content, compress=False)
        result.written.append(INDEX_FILENAME)

    def _previous_lastmods(self) -> dict:
        """``{location: lastmod}`` of the index this command wrote last time (empty if unreadable)."""
        from xml.etree import ElementTree

        from django.utils.dateparse import parse_date, parse_datetime

        try:
            root = ElementTree.parse(self.output / INDEX_FILENAME).getroot()
        except (OSError, ElementTree.ParseError):
            return {}
        lastmods = {}
        for entry in root.findall(f"{{{_SITEMAP_NS}}}sitemap"):
            loc = entry.findtext(f"{{{_SITEMAP_NS}}}loc")
            text = entry.findtext(f"{{{_SITEMAP_NS}}}lastmod")
            if loc and text:
                lastmods[loc.strip()] = parse_datetime(text.strip()) or parse_date(text.strip())
        return lastmods

    def _write(self, filename: str, content: str, *, compress: bool) -> None:
        """Write ``filename`` in the output directory atomically."""
        data = content.encode("utf-8")
        if compress:
            data = gzip.compress(data, mtime=0)
        fd, tmp = tempfile.mkstemp(dir=self.output, prefix=".tmp-", suffix=".xml")
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
            os.chmod(tmp, 0o644)
            os.replace(tmp, self.output / filename)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
