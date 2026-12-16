"""News sitemaps (0.5.0): :class:`NewsSitemap`, a section of recent articles in Google's news format.

Google's news extension (checked 2026-12-15 on Google's news sitemap page):
``<news:news>`` holds ``<news:publication>`` (``<news:name>``, ``<news:language>``),
``<news:publication_date>`` and ``<news:title>``; all are required and no
optional tag is documented, so only these are written (``keywords``,
``genres``, ``stock_tickers`` and ``access`` are no longer documented and never
written). "Only include recent URLs for articles that were created in the last
two days"; "a sitemap may have up to 1,000 ``news:news`` tags".

A news sitemap is its own section type, opted in by listing a ``NewsSitemap``
subclass in ``SEO_SUITE["SITEMAPS"]``: nothing changes for a site without one.

* ``items()`` is narrowed in SQL to ``publication_date_field`` within
  ``news_window`` (two days) and not in the future, newest first. Index the
  field (check ``W045``): the window is then an index range, never a scan.
* ``limit`` is 1,000 URLs per page; more articles go to further pages of the
  section, listed in the index.
* The ``<news:news>`` element comes from the shared entry step
  (``SeoSitemap._seo_entry_collectors``), so images and videos can be listed
  in the same file. A URL whose news values are unusable (no publication name,
  no language, no date, no title) is left out of the news file with a warning.

Public (SemVer, also exported from ``seo_suite.sitemaps``): :class:`NewsSitemap`,
:class:`SitemapNews`, :func:`google_news_language`, :data:`NEWS_NAMESPACE`
(defined in ``entries``), :data:`MAX_NEWS_URLS`, :data:`NEWS_WINDOW`.
"""

from __future__ import annotations

import datetime
import logging
import re
from dataclasses import dataclass
from typing import Any

from django.conf import settings
from django.core.exceptions import FieldDoesNotExist
from django.db import models
from django.db.models import QuerySet
from django.utils import timezone, translation

from .base import SeoSitemap
from .entries import Dropped
from .videos import _date, _parse_date, _text

logger = logging.getLogger("seo_suite")

__all__ = [
    "MAX_NEWS_URLS",
    "NEWS_WINDOW",
    "NewsSitemap",
    "SitemapNews",
    "google_news_language",
]

#: Google's maximum of ``<news:news>`` tags per sitemap file.
MAX_NEWS_URLS = 1000

#: Google's window: articles created in the last two days.
NEWS_WINDOW = datetime.timedelta(days=2)

_ISO_639 = re.compile(r"[a-z]{2,3}")
# Chinese subtags that mean Traditional script (Django's zh-hant; regions that write it).
_TRADITIONAL = frozenset({"hant", "tw", "hk", "mo"})
# Simplified script: wins over a region (``zh-hans-hk`` is Simplified Chinese written in Hong Kong).
_SIMPLIFIED = "hans"


def google_news_language(code: Any) -> str | None:
    """``code`` (a Django or BCP 47 language code) as Google News writes it, or ``None``.

    Google asks for an ISO 639 code of two or three letters, except ``zh-cn``
    (Simplified Chinese) and ``zh-tw`` (Traditional Chinese). So the region and
    script are dropped (``pt-br`` -> ``pt``, ``sr-latn`` -> ``sr``, ``en_GB`` ->
    ``en``), and Chinese maps by script or region: ``zh-hant``, ``zh-tw``,
    ``zh-hk``, ``zh-mo`` -> ``zh-tw``; ``zh-hans`` (also ``zh-hans-hk``), ``zh-cn``,
    ``zh-sg``, ``zh`` -> ``zh-cn``. Anything else (empty, not letters) gives ``None``.
    """
    if not isinstance(code, str):
        return None
    parts = code.strip().lower().replace("_", "-").split("-")
    primary = parts[0]
    if primary == "zh":
        subtags = parts[1:]
        return "zh-tw" if _SIMPLIFIED not in subtags and _TRADITIONAL.intersection(subtags) else "zh-cn"
    return primary if _ISO_639.fullmatch(primary) else None


@dataclass(frozen=True, kw_only=True)
class SitemapNews:
    """The ``<news:news>`` values of one URL, cleaned: plain text, a Google language code, a W3C date.

    The URL dicts of a :class:`NewsSitemap` carry ``news``: a list holding one
    of these (empty for a URL that is not listed). Keyword-only; fields may be
    added later.
    """

    publication_name: str
    language: str
    publication_date: str
    title: str


def _local(value: datetime.datetime, default_tz) -> datetime.datetime:
    """``value`` in the default time zone (aware with ``USE_TZ``, naive local time without)."""
    if settings.USE_TZ:
        return timezone.make_aware(value, default_tz) if timezone.is_naive(value) else value.astimezone(default_tz)
    return timezone.make_naive(value, default_tz) if timezone.is_aware(value) else value


def _in_window(value: Any, cutoff: datetime.datetime, now: datetime.datetime) -> tuple[bool, Any]:
    """``(listed, sort key)`` of a publication date in Python (``items()`` returned a list).

    The same rule as the SQL window: a datetime between ``cutoff`` and ``now``;
    a ``date`` by whole days in the default time zone. ISO strings are parsed.
    :class:`Dropped` for a value that is not a date.
    """
    default_tz = timezone.get_default_timezone()
    if isinstance(value, str):
        value = _parse_date(value, "publication date")
    if isinstance(value, datetime.datetime):
        value = _local(value, default_tz)
        return _local(cutoff, default_tz) <= value <= _local(now, default_tz), value
    if isinstance(value, datetime.date):
        first, last = _local(cutoff, default_tz).date(), _local(now, default_tz).date()
        start = _local(datetime.datetime.combine(value, datetime.time.min), default_tz)
        return first <= value <= last, start
    if value is None:
        return False, None
    raise Dropped("publication date is not a date")


def collect_news(sitemap, item, protocol: str, domain: str, location: str | None = None) -> list[SitemapNews]:
    """The ``<news:news>`` of one URL as a one-element list, or ``[]`` (the URL is then not listed).

    Runs under the URL's language. A missing or unusable value is logged once
    per item with the reasons; a raising hook is logged with its traceback.
    """
    try:
        return [_news(sitemap, item)]
    except Dropped as exc:
        logger.warning("seo_suite: news sitemap item %r left out: %s", item, exc.reason)
    except Exception:  # noqa: BLE001 - a broken hook must not break the sitemap
        logger.exception("seo_suite: news values of sitemap item %r failed; item left out", item)
    return []


def _news(sitemap, item) -> SitemapNews:
    problems = []
    name = _text(sitemap.news_publication_name(item))
    if not name:
        problems.append("no publication name")
    raw_language = sitemap.news_language(item)
    language = google_news_language(raw_language)
    if language is None:
        problems.append(f"language {raw_language!r} is not an ISO 639 code")
    try:
        published = _date(sitemap.news_publication_date(item), "publication date")
    except Dropped as exc:
        published = None
        problems.append(exc.reason)
    else:
        if published is None:
            problems.append("no publication date")
    title = _text(sitemap.news_title(item))
    if not title:
        problems.append("no title")
    if problems:
        raise Dropped(", ".join(problems))
    return SitemapNews(publication_name=name, language=language, publication_date=published, title=title)


class NewsSitemap(SeoSitemap):
    """A Google News sitemap section: articles of the last two days, at most 1,000 URLs per file.

    Set :attr:`publication_name` (exactly the name Google News shows, without
    anything in parentheses) and :attr:`publication_date_field` (the indexed
    date or datetime field of the article's first publication)::

        class NewsArticleSitemap(NewsSitemap):
            publication_name = "The Example Times"
            publication_date_field = "published_at"

            def items(self):
                return Article.objects.filter(status="published")

    Everything else of :class:`SeoSitemap` applies (exclusions, canonicals,
    images, videos, ``i18n``). ``items()`` may return a list; it is then
    filtered in Python.
    """

    #: The publication's name as it appears on Google News (check ``W041`` when empty).
    publication_name: str = ""

    #: The date or datetime field of the first publication; the window filters on it in SQL.
    publication_date_field: str | None = None

    #: How far back articles are listed (Google: two days). Shorter is allowed (check ``W042``).
    news_window: datetime.timedelta = NEWS_WINDOW

    #: URLs per page: Google's maximum (check ``W042`` above it). With ``i18n`` the page
    #: holds ``limit // languages`` items.
    limit = MAX_NEWS_URLS

    #: Text fields of the model the preference ``NEWS_TITLE_FIELD`` may pick for ``<news:title>``
    #: (``NEWS_TITLE_SOURCE = "field"``). Empty (default): no field can be published that way;
    #: the admin only offers the fields listed here, so list only public text such as a headline.
    news_title_fields: tuple[str, ...] = ()

    _seo_entry_collectors = (
        *SeoSitemap._seo_entry_collectors,
        # news entries (only on news sections)
        ("news", collect_news),
    )

    # -- public hooks ----------------------------------------------------------
    def news_publication_name(self, item) -> str:
        """The publication name of ``item``. Default: :attr:`publication_name`."""
        return self.publication_name

    def news_language(self, item) -> str | None:
        """The language of ``item``'s article, as a Django code (mapped by :func:`google_news_language`).

        Default: the URL's language with ``i18n``, else ``settings.LANGUAGE_CODE``.
        """
        return translation.get_language() if self.i18n else settings.LANGUAGE_CODE

    def news_publication_date(self, item):
        """When ``item`` was first published: a date, a datetime or an ISO string. Default: the field's value.

        For a queryset the window is applied in SQL to :attr:`publication_date_field`;
        an override changes only the written date, so keep the two consistent. For a
        list it is also the value the window tests.
        """
        return getattr(item, self.publication_date_field, None) if self.publication_date_field else None

    def news_title(self, item) -> str:
        """The article's title as it appears on the site, without author, publication or date.

        The preference ``NEWS_TITLE_SOURCE`` (admin page, else ``SEO_SUITE``) picks it:
        ``"title"`` (default) the resolved SEO ``title`` without the site suffix,
        ``"full_title"`` the title with the suffix, ``"str"`` ``str(item)``, ``"field"``
        the text field named by ``NEWS_TITLE_FIELD``, only when it is listed in
        :attr:`news_title_fields` (another name is logged once and never read). An
        empty result falls back to the SEO title, then ``str(item)``. Override this
        hook to decide per item; it wins over the preference.
        """
        source = _title_source()
        title = None
        if source == "field":
            title = _listed_field_title(self, item)
        elif source == "str":
            title = str(item)
        elif source == "full_title":
            metadata = self.seo_metadata(item)
            title = getattr(metadata, "full_title", None) if metadata is not None else None
        if isinstance(title, str) and title.strip():
            return title
        metadata = self.seo_metadata(item)
        title = getattr(metadata, "title", None) if metadata is not None else None
        return title if isinstance(title, str) and title.strip() else str(item)

    # -- the window ------------------------------------------------------------
    def news_window_bounds(self) -> tuple[Any, Any]:
        """``(cutoff, now)``: an article is listed when ``cutoff <= published <= now``.

        Aware datetimes with ``USE_TZ``, else naive local time.
        """
        now = timezone.now()
        return now - self.news_window, now

    def _seo_items(self):
        items = self.items()
        cutoff, now = self.news_window_bounds()
        if isinstance(items, QuerySet) and not (items.query.is_sliced or items.query.combinator):
            return self._seo_window_queryset(items, cutoff, now)
        return self._seo_window_list(items, cutoff, now)

    def _seo_window_queryset(self, items: QuerySet, cutoff, now):
        """``items`` within the window, newest first: one range on the field's index.

        ``[]`` (logged) when :attr:`publication_date_field` is not a date field of the model.
        """
        name = self.publication_date_field
        try:
            field = items.model._meta.get_field(name) if name else None
        except FieldDoesNotExist:
            field = None
        if not isinstance(field, models.DateField):
            logger.error(
                "seo_suite: news sitemap %s: publication_date_field %r is not a date field of %s; nothing listed",
                type(self).__name__,
                name,
                items.model._meta.label,
            )
            return []
        if not isinstance(field, models.DateTimeField):
            # Whole days in the default time zone, as the list path counts them.
            default_tz = timezone.get_default_timezone()
            cutoff, now = _local(cutoff, default_tz).date(), _local(now, default_tz).date()
        return items.filter(**{f"{name}__gte": cutoff, f"{name}__lte": now}).order_by(f"-{name}", "-pk")

    def _seo_window_list(self, items, cutoff, now) -> list:
        """Items of a list (or a sliced or combined queryset) within the window, newest first."""
        dated = []
        for item in items:
            try:
                listed, key = _in_window(self.news_publication_date(item), cutoff, now)
            except Dropped as exc:
                logger.warning("seo_suite: news sitemap item %r left out: %s", item, exc.reason)
                continue
            except Exception:  # noqa: BLE001 - a broken hook must not break the sitemap
                logger.exception("seo_suite: publication date of news sitemap item %r failed; item left out", item)
                continue
            if listed:
                dated.append((key, item))
        dated.sort(key=lambda pair: pair[0], reverse=True)
        return [item for _key, item in dated]

    # -- URLs --------------------------------------------------------------------
    def _seo_urls(self, entries, protocol: str, domain: str) -> list[dict]:
        """The URL dicts with their ``news``; a URL without usable news values is left out.

        Alternates (``i18n``) that point at a left-out URL are removed from the others.
        """
        urls = [url for url in super()._seo_urls(entries, protocol, domain) if url.get("news")]
        if self.i18n and self.alternates:
            _drop_unlisted_alternates(urls)
        return urls


def _drop_unlisted_alternates(urls: list[dict]) -> None:
    """Remove alternates whose location is not listed; ``x-default`` follows the default language."""
    listed = {url["location"] for url in urls}
    default = settings.LANGUAGE_CODE
    for url in urls:
        kept = [alt for alt in url["alternates"] if alt["lang_code"] == "x-default" or alt["location"] in listed]
        if not any(alt["lang_code"] == default for alt in kept):
            kept = [alt for alt in kept if alt["lang_code"] != "x-default"]
        url["alternates"] = kept


# -- the title source (admin preferences) ------------------------------------------------------------
def _title_source() -> str:
    from ..preferences import get

    try:
        return get("NEWS_TITLE_SOURCE")
    except Exception:  # noqa: BLE001 - a broken preference must not break the sitemap
        logger.exception("seo_suite: could not read NEWS_TITLE_SOURCE; using the SEO title")
        return "title"


def _title_field() -> str:
    from ..preferences import get

    try:
        return get("NEWS_TITLE_FIELD")
    except Exception:  # noqa: BLE001 - a broken preference must not break the sitemap
        logger.exception("seo_suite: could not read NEWS_TITLE_FIELD; using the SEO title")
        return ""


def _allowed_fields(sitemap_class) -> frozenset[str]:
    listed = getattr(sitemap_class, "news_title_fields", ()) or ()
    if isinstance(listed, str):
        listed = (listed,)
    return frozenset(name for name in listed if isinstance(name, str) and name and not name.startswith("_"))


def allowed_news_title_fields() -> list[str]:
    """Every name listed in ``news_title_fields`` of :class:`NewsSitemap` and its subclasses (sorted)."""
    names: set[str] = set()
    pending = [NewsSitemap]
    while pending:
        cls = pending.pop()
        names |= _allowed_fields(cls)
        pending.extend(cls.__subclasses__())
    return sorted(names)


_refused_logged: set = set()


def _listed_field_title(sitemap, item):
    """The title from ``NEWS_TITLE_FIELD`` when this sitemap lists that field; else ``None``."""
    name = _title_field()
    if not name:
        return None
    if name not in _allowed_fields(type(sitemap)):
        marker = (type(sitemap).__qualname__, name)
        if marker not in _refused_logged:
            _refused_logged.add(marker)
            logger.warning(
                "seo_suite: NEWS_TITLE_FIELD %r is not in news_title_fields of %s; the SEO title is used",
                name,
                type(sitemap).__qualname__,
            )
        return None
    return _field_title(item, name)


def _field_title(item, name: str):
    """The value of the text field ``name`` of the model instance ``item``, when it is a non-empty string.

    Only a concrete ``CharField`` or ``TextField`` (subclasses included) is read, through
    ``value_from_object``: no property, method, relation or class attribute is reached, so
    the preference cannot run code or follow a relation on a public URL.
    """
    if not name or name.startswith("_"):
        return None
    meta = getattr(item, "_meta", None)
    if meta is None:
        return None
    try:
        field = meta.get_field(name)
    except FieldDoesNotExist:
        return None
    if not isinstance(field, (models.CharField, models.TextField)) or not field.concrete:
        return None
    value = field.value_from_object(item)
    return value if isinstance(value, str) else None
