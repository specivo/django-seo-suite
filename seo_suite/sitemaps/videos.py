"""Video entries inside a sitemap ``<url>`` (0.5.0).

Google's video extension (checked 2026-12-15 on Google's video sitemap page):
``<video:video>`` needs ``thumbnail_loc``, ``title``, ``description`` (at most
2,048 characters) and ``content_loc`` or ``player_loc``, neither equal to the
page's ``<loc>``. Of the optional tags the package writes ``duration`` (1 to
28,800 seconds), ``expiration_date``, ``publication_date``, ``family_friendly``
(only ``no``: omitting it means ``yes``) and ``live``. Tags Google removed in
2022 (``category``, ``gallery_loc``, ``price``, ``tvshow``, ``player_loc``'s
``allow_embed`` and ``autoplay``) are never written.

Video entries are opt-in: :meth:`SeoSitemap.videos` returns nothing unless a
sitemap overrides it, so a project that defines no videos gets the same file
as before. A video missing a required value is left out of its ``<url>``
(never the whole URL), with one warning per item that gives the reasons.

Public (SemVer, also exported from ``seo_suite.sitemaps``): :class:`SitemapVideo`,
:class:`UnstableVideoURL`, :data:`~seo_suite.sitemaps.entries.VIDEO_NAMESPACE`,
:data:`MAX_DESCRIPTION_LENGTH`, :data:`MIN_DURATION`, :data:`MAX_DURATION`,
:data:`MAX_VIDEOS_PER_URL`.
"""

from __future__ import annotations

import datetime
import decimal
import itertools
import logging
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from django.conf import settings
from django.utils import timezone
from django.utils.functional import Promise
from django.views.decorators.debug import sensitive_variables

from .entries import Dropped, entry_url

logger = logging.getLogger("seo_suite")

__all__ = [
    "MAX_DESCRIPTION_LENGTH",
    "MAX_DURATION",
    "MAX_VIDEOS_PER_URL",
    "MIN_DURATION",
    "SitemapVideo",
    "UnstableVideoURL",
]

#: Longest ``<video:description>`` Google reads; longer descriptions are cut.
MAX_DESCRIPTION_LENGTH = 2048

#: ``<video:duration>`` range in seconds; a value outside it leaves the tag out.
MIN_DURATION = 1
MAX_DURATION = 28_800

#: Videos listed per ``<url>``; more are dropped with a warning. Google states no limit: this
#: is the package's safety cap, so a runaway relation cannot push the file past 50 MB
#: (which would invalidate every URL in it).
MAX_VIDEOS_PER_URL = 1000

# Values read from ``videos()`` per ``<url>`` (valid or not), so an endless generator
# cannot hang the request.
_MAX_VALUES_READ = 10 * MAX_VIDEOS_PER_URL


@dataclass(frozen=True, kw_only=True)
class SitemapVideo:
    """One video of a sitemap URL. Keyword-only; optional fields may be added later.

    ``thumbnail_loc``, ``content_loc`` and ``player_loc`` take a URL string, a
    ``FieldFile`` or an object with a ``loc`` string. ``duration`` takes seconds
    (``int``/``float``) or a ``timedelta``; the dates take a ``date`` or a
    ``datetime`` (a naive one is read in the default time zone).
    ``family_friendly=False`` writes ``no``; ``True`` and ``None`` write nothing
    (Google's default is ``yes``). ``live`` writes ``yes``/``no`` when set.

    The URL dicts' ``videos`` hold cleaned copies (always this class, never a
    subclass): absolute URL strings, plain text, ``duration`` as ``int``
    seconds and the dates as W3C strings (``2026-12-15`` or
    ``2026-12-15T10:00:00+07:00``). Cleaning a cleaned copy again gives the same
    values (ISO date strings are accepted).
    """

    thumbnail_loc: Any
    title: Any
    description: Any
    content_loc: Any = None
    player_loc: Any = None
    duration: Any = None
    publication_date: Any = None
    expiration_date: Any = None
    family_friendly: bool | None = None
    live: bool | None = None


class UnstableVideoURL(ValueError):
    """A signed, expiring video or thumbnail URL. Raised under ``DEBUG``; in production the URL is dropped."""


# Characters XML 1.0 does not allow (tab, LF and CR are allowed), and lone surrogates.
_XML_INVALID = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff\ud800-\udfff]")


def _text(value: Any) -> str:
    """A title or description as plain text with the XML-invalid characters removed."""
    if isinstance(value, Promise):  # gettext_lazy
        value = str(value)
    if not isinstance(value, str):
        return ""
    return _XML_INVALID.sub("", value).strip()


def _host_only(url: str) -> str:
    """Host and first path segment: video platforms carry tokens in later segments."""
    parts = urlsplit(url)
    first = parts.path.lstrip("/").split("/", 1)[0][:40]
    return f"{parts.hostname}/{first}"


@sensitive_variables("url")
def _stable(sitemap, url: str) -> bool:
    """``sitemap.is_stable_video_url(url)``; a signed URL raises :class:`UnstableVideoURL` under ``DEBUG``."""
    if sitemap.is_stable_video_url(url):
        return True
    if settings.DEBUG:
        raise UnstableVideoURL(
            f"{type(sitemap).__name__}.videos() returned a signed, expiring URL ({_host_only(url)}). "
            "Serve sitemap videos and thumbnails from public, unsigned URLs; in production such "
            "URLs are dropped."
        )
    raise Dropped("signed, expiring URL")


@sensitive_variables("value", "url")
def _location(sitemap, value, protocol: str, domain: str, page: str | None) -> str | None:
    """A cleaned, stable ``content_loc``/``player_loc``/``thumbnail_loc``, or ``None`` when empty."""
    url = entry_url(value, protocol, domain)
    if url is None:
        return None
    if page is not None and url == page:
        raise Dropped("same URL as the page")
    _stable(sitemap, url)
    return url


def _duration(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, datetime.timedelta):
        value = value.total_seconds()
    elif isinstance(value, decimal.Decimal):
        value = float(value)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise Dropped("duration is not a number of seconds")
    seconds = round(value)
    if not MIN_DURATION <= seconds <= MAX_DURATION:
        raise Dropped(f"duration outside {MIN_DURATION}-{MAX_DURATION} seconds")
    return seconds


def _date(value: Any, name: str) -> str | None:
    """A W3C date or datetime string (``2026-12-15``, ``2026-12-15T10:00:00+07:00``).

    Formatted here, not with the template's ``date`` filter: that filter converts
    to the current time zone, which overflows for ``datetime.max`` and would fail
    the whole page. A datetime keeps its own offset.
    """
    if isinstance(value, str):
        value = _parse_date(value, name)
    if value is None:
        return None
    if isinstance(value, datetime.datetime):
        try:
            return _w3c_datetime(value, name)
        except (OverflowError, ValueError) as exc:
            raise Dropped(f"{name} out of range") from exc
    if isinstance(value, datetime.date):
        return value.isoformat()
    raise Dropped(f"{name} is not a date")


def _parse_date(value: str, name: str):
    """An ISO 8601 date or datetime string as a ``date``/``datetime`` (a cleaned value, cleaned again)."""
    text = value.strip()
    try:
        return datetime.date.fromisoformat(text) if len(text) == 10 else datetime.datetime.fromisoformat(text)
    except ValueError:
        raise Dropped(f"{name} is not a date") from None


def _w3c_datetime(value: datetime.datetime, name: str) -> str:
    if timezone.is_naive(value):
        value = timezone.make_aware(value, timezone.get_default_timezone())
    offset = value.utcoffset()
    if offset is None:
        raise Dropped(f"{name} has no usable time zone")
    if offset % datetime.timedelta(minutes=1):
        # W3C allows only +hh:mm; historical local mean time has seconds in its offset.
        value = value.astimezone(datetime.timezone.utc)
    return value.replace(microsecond=0).isoformat()


def _flag(value: Any, name: str) -> bool | None:
    if value is None or isinstance(value, bool):
        return value
    raise Dropped(f"{name} is not a bool")


def _video(value: Any) -> SitemapVideo:
    if isinstance(value, SitemapVideo):
        return value
    if isinstance(value, Mapping):
        try:
            return SitemapVideo(**value)
        except TypeError as exc:
            raise Dropped("unsupported keys in a video mapping") from exc
    raise Dropped(f"unsupported value of type {type(value).__name__}")


class _Collector:
    """Cleans the videos of one ``<url>``, counting why values were left out."""

    def __init__(self, sitemap, protocol: str, domain: str, page: str | None) -> None:
        self.sitemap, self.protocol, self.domain = sitemap, protocol, domain
        # The page's <loc> in the form entry_url writes, so non-ASCII paths and hosts compare.
        try:
            self.page = entry_url(page, protocol, domain) if page else None
        except Dropped:
            self.page = page
        self.dropped: dict[str, int] = {}

    def note(self, reason: str) -> None:
        self.dropped[reason] = self.dropped.get(reason, 0) + 1

    def optional(self, clean, *args):
        """The cleaned value of an optional tag, or ``None`` (the tag is left out, the video kept)."""
        try:
            return clean(*args)
        except Dropped as exc:
            self.note(exc.reason)
            return None

    @sensitive_variables("value")
    def player(self, value, field: str) -> str | None:
        try:
            return _location(self.sitemap, value, self.protocol, self.domain, self.page)
        except Dropped as exc:
            self.note(f"{field}: {exc.reason}")
            return None

    @sensitive_variables("value", "video")
    def clean(self, value: Any) -> SitemapVideo:
        """The video with every value cleaned. :class:`Dropped` when a required value is missing."""
        video = _video(value)
        title, description = _text(video.title), _text(video.description)
        if not title:
            raise Dropped("no title")
        if not description:
            raise Dropped("no description")
        try:
            thumbnail = _location(self.sitemap, video.thumbnail_loc, self.protocol, self.domain, None)
        except Dropped as exc:
            raise Dropped(f"thumbnail_loc: {exc.reason}") from None
        if thumbnail is None:
            raise Dropped("no thumbnail_loc")
        content = self.player(video.content_loc, "content_loc")
        player = self.player(video.player_loc, "player_loc")
        if content is None and player is None:
            raise Dropped("no usable content_loc or player_loc")
        return SitemapVideo(
            thumbnail_loc=thumbnail,
            title=title,
            description=description[:MAX_DESCRIPTION_LENGTH].rstrip(),
            content_loc=content,
            player_loc=player,
            duration=self.optional(_duration, video.duration),
            publication_date=self.optional(_date, video.publication_date, "publication_date"),
            expiration_date=self.optional(_date, video.expiration_date, "expiration_date"),
            family_friendly=self.optional(_flag, video.family_friendly, "family_friendly"),
            live=self.optional(_flag, video.live, "live"),
        )

    def warn(self, item) -> None:
        if self.dropped:
            counts = self.dropped.items()
            reasons = ", ".join(f"{reason} ({count})" if count > 1 else reason for reason, count in counts)
            logger.warning("seo_suite: sitemap item %r: video values left out: %s", item, reasons)


@sensitive_variables("value", "video", "kept")
def collect_videos(sitemap, item, protocol: str, domain: str, location: str | None = None) -> list[SitemapVideo]:
    """The videos of one sitemap URL: ``sitemap.videos(item)`` cleaned and deduplicated.

    ``location`` is the URL's ``<loc>``: a ``content_loc`` or ``player_loc``
    equal to it is dropped. One warning per item says what was left out and
    why. A raising ``videos()`` is logged and the item is listed without
    videos. :class:`UnstableVideoURL` (``DEBUG``) propagates.
    """
    collector = _Collector(sitemap, protocol, domain, location)
    kept: dict[tuple, SitemapVideo] = {}
    try:
        read = 0
        for value in itertools.islice(sitemap.videos(item) or (), _MAX_VALUES_READ):
            read += 1
            try:
                video = collector.clean(value)
            except Dropped as exc:
                collector.note(exc.reason)
                continue
            key = (video.content_loc, video.player_loc)
            if key not in kept and len(kept) == MAX_VIDEOS_PER_URL:
                collector.note(f"more than {MAX_VIDEOS_PER_URL} videos")
                break
            kept.setdefault(key, video)
        if read == _MAX_VALUES_READ:
            collector.note(f"stopped reading after {_MAX_VALUES_READ} values")
    except UnstableVideoURL:
        raise
    except Exception:  # noqa: BLE001 - a broken videos() must not break the sitemap
        logger.exception("seo_suite: videos() of sitemap item %r failed; listed without videos", item)
        return []
    collector.warn(item)
    return list(kept.values())
