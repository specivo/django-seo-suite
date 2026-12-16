"""Site-ownership verification ``<meta>`` tags (``SEO_SUITE['VERIFICATION']``).

Search consoles and similar services prove that you own a site by asking for a
``<meta name="..." content="token">`` tag on its pages. The tags are configured in
settings, per site, and rendered by ``{% seo_head %}`` (or ``{% seo_verification %}``)::

    SEO_SUITE = {
        "VERIFICATION": {
            None: {"google": "abc123", "bing": "0123ABCD"},
            2: {"google": ["tokenA", "tokenB"], "other": [("p:domain_verify", "xyz")]},
        },
    }

* The keys are site ids; ``None`` is the fallback. The entry for the current site
  replaces the ``None`` entry as a whole, as ``SITE_DEFAULTS`` does.
* A provider value is a string or a list of strings (one tag each).
* Meta names come from an allowlist (:data:`VERIFICATION_PROVIDERS`). ``other`` takes
  ``(name, value)`` pairs whose names pass :data:`NAME_PATTERN` and are not standard
  meta names (``description``, ``robots`` ...).
* Every value must match :data:`VALUE_PATTERN`. There is no raw-HTML path; ``extra_head``
  remains the only escape hatch.

Invalid entries are reported by the ``seo_suite.E034`` system check, and skipped at
render time with one log record per settings load, so a bad value never reaches the
page. The validated table is built once per settings load and costs no query; a site
lookup happens only when the setting has a per-site entry.

The non-production indexing guard does not touch these tags: they say nothing about
indexing, and a staging host has to be verified in a search console to remove it
from results.
"""

from __future__ import annotations

import logging
import re
import threading
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from .conf import get_settings

logger = logging.getLogger("seo_suite")

#: Provider key -> meta name. Only names confirmed on the provider's own public
#: documentation are listed (reviewed 2026-12-15):
#:
#: * google: https://developers.google.com/search/docs/crawling-indexing/special-tags
#: * bing: https://learn.microsoft.com/en-us/bingwebmaster/verifying-wordpress
#: * yandex: https://yandex.com/support/webmaster/en/service/rights
#:
#: Services that show their tag only inside their console (Pinterest, Baidu,
#: Facebook ...) go under ``other`` with the name the console shows.
VERIFICATION_PROVIDERS: dict[str, str] = {
    "google": "google-site-verification",
    "bing": "msvalidate.01",
    "yandex": "yandex-verification",
}

#: The key for ``(name, value)`` pairs of services not in the allowlist.
OTHER = "other"

#: Names allowed under ``other`` (whole string, ASCII only: ``re.IGNORECASE`` with
#: Unicode would let ``ſ`` or ``ı`` stand in for ``s`` and ``i``).
NAME_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}")

#: Token values (whole string): letters, digits and ``_ . : = + / -``, at most 256 characters.
VALUE_PATTERN = re.compile(r"[A-Za-z0-9_.:=+/-]{1,256}")

#: Standard meta names ``other`` may never use: they change how the page is indexed,
#: displayed, shared or scripted. Compared lower-cased.
RESERVED_NAMES = frozenset(
    {
        "application-name",
        "apple-itunes-app",
        "author",
        "color-scheme",
        "creator",
        "csrf-param",
        "csrf-token",
        "description",
        "format-detection",
        "generator",
        "google",
        "keywords",
        "news_keywords",
        "pinterest",
        "pinterest-rich-pin",
        "publisher",
        "rating",
        "referrer",
        "robots",
        "slurp",
        "theme-color",
        "viewport",
    }
)

#: Name prefixes ``other`` may never use: social cards, browser and framework
#: behaviour, bibliographic data.
RESERVED_PREFIXES = (
    "og:",
    "twitter:",
    "article:",
    "fb:",
    "al:",
    "profile:",
    "book:",
    "music:",
    "video:",
    "apple-",
    "msapplication-",
    "mobile-web-app-",
    "turbo-",
    "citation_",
    "dc.",
    "dcterms.",
)

#: Crawler families: a robots meta can be addressed to any of their user agents
#: (``googlebot-image``, ``AdsBot-Google``, ``YandexImages``). Refused, like names
#: containing ``bot`` or ending in ``-google``, unless the name is a verification name.
CRAWLER_PREFIXES = (
    "google",
    "yandex",
    "bing",
    "msn",
    "baidu",
    "adsbot",
    "mediapartners",
    "storebot",
    "duckduck",
    "applebot",
)

#: Parts of a name that mark it as a verification tag (``baidu-site-verification``,
#: ``msvalidate.01``, ``facebook-domain-verification``). Such a name passes the crawler
#: rules, never :data:`RESERVED_NAMES` or :data:`RESERVED_PREFIXES`.
VERIFICATION_MARKERS = ("verif", "validat")

#: Ownership tags that look like crawler names but are not.
EXTRA_ALLOWED = frozenset({"google-adsense-account"})


def _is_reserved(name: str) -> bool:
    lowered = name.lower()  # ASCII only (NAME_PATTERN), so lower() is a full fold
    if lowered in RESERVED_NAMES or lowered.startswith(RESERVED_PREFIXES):
        return True
    if lowered in EXTRA_ALLOWED or any(marker in lowered for marker in VERIFICATION_MARKERS):
        return False
    return "bot" in lowered or lowered.endswith("-google") or lowered.startswith(CRAWLER_PREFIXES)


def valid_value(value: Any) -> bool:
    """``True`` if ``value`` is a string that matches :data:`VALUE_PATTERN` as a whole."""
    return isinstance(value, str) and VALUE_PATTERN.fullmatch(value) is not None


def name_problem(name: Any) -> str | None:
    """Why ``name`` cannot be used under ``other``, or ``None`` if it can."""
    if not isinstance(name, str) or NAME_PATTERN.fullmatch(name) is None:
        return f"name {name!r} must be 1-64 characters: letters, digits and '_ . : -', starting with a letter or digit"
    if name.lower() in VERIFICATION_PROVIDERS.values():
        key = next(k for k, v in VERIFICATION_PROVIDERS.items() if v == name.lower())
        return f"name {name!r} has its own key; use {key!r}"
    if _is_reserved(name):
        return f"name {name!r} is a standard meta name and cannot be used for verification"
    return None


# --- parsing ------------------------------------------------------------------------


@dataclass
class _Parsed:
    """The valid ``(name, value)`` pairs of one entry and what was wrong with the rest."""

    tags: list[tuple[str, str]] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)

    def add(self, name: str, value: Any, where: str) -> None:
        if valid_value(value):
            if (name, value) not in self.tags:
                self.tags.append((name, value))
        else:
            self.problems.append(
                f"{where}: value {value!r} must be 1-256 characters: letters, digits and '_ . : = + / -'"
            )


def _values(value: Any) -> list[Any] | None:
    """A provider value as a list, or ``None`` if it is neither a string nor a list."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, (list, tuple)):
        return list(value)
    return None


def _parse_provider(parsed: _Parsed, key: str, value: Any, where: str) -> None:
    values = _values(value)
    if values is None:
        parsed.problems.append(f"{where}[{key!r}] must be a string or a list of strings")
        return
    for item in values:
        parsed.add(VERIFICATION_PROVIDERS[key], item, f"{where}[{key!r}]")


def _parse_other(parsed: _Parsed, pairs: Any, where: str) -> None:
    where = f"{where}[{OTHER!r}]"
    if not isinstance(pairs, (list, tuple)):
        parsed.problems.append(f"{where} must be a list of (name, value) pairs")
        return
    for pair in pairs:
        if not isinstance(pair, (list, tuple)) or len(pair) != 2:
            parsed.problems.append(f"{where}: {pair!r} is not a (name, value) pair")
            continue
        name, value = pair
        problem = name_problem(name)
        if problem:
            parsed.problems.append(f"{where}: {problem}")
            continue
        parsed.add(name, value, where)


def parse_entry(entry: Any, where: str = "VERIFICATION") -> _Parsed:
    """Validate one site's entry: the valid tags in order, and the problems found."""
    parsed = _Parsed()
    if not isinstance(entry, Mapping):
        parsed.problems.append(f"{where} must be a dict of provider keys, not {type(entry).__name__}")
        return parsed
    for key, value in entry.items():
        if key == OTHER:
            _parse_other(parsed, value, where)
        elif key in VERIFICATION_PROVIDERS:
            _parse_provider(parsed, key, value, where)
        else:
            known = ", ".join([*VERIFICATION_PROVIDERS, OTHER])
            parsed.problems.append(f"{where} has an unknown provider key {key!r} (known: {known})")
    return parsed


@dataclass(frozen=True)
class VerificationTable:
    """The validated setting: tags per site key, and every problem found."""

    entries: dict[int | None, tuple[tuple[str, str], ...]]
    problems: tuple[str, ...]

    @property
    def per_site(self) -> bool:
        """Whether any entry other than the ``None`` fallback exists (a site lookup is needed)."""
        return any(key is not None for key in self.entries)


def _valid_site_key(key: Any) -> bool:
    return key is None or (isinstance(key, int) and not isinstance(key, bool))


def build_table(raw: Any) -> VerificationTable:
    """Validate the whole ``VERIFICATION`` setting (``get_table`` contains any error)."""
    if raw is None or raw == {}:
        return VerificationTable({}, ())
    if not isinstance(raw, Mapping):
        return VerificationTable({}, (f"VERIFICATION must be a dict keyed by site id, not {type(raw).__name__}",))
    entries: dict[int | None, tuple[tuple[str, str], ...]] = {}
    problems: list[str] = []
    for site_key, entry in raw.items():
        if not _valid_site_key(site_key):
            problems.append(f"VERIFICATION key {site_key!r} must be a site id (an integer) or None")
            continue
        parsed = parse_entry(entry, f"VERIFICATION[{site_key!r}]")
        entries[site_key] = tuple(parsed.tags)
        problems.extend(parsed.problems)
    return VerificationTable(entries, tuple(problems))


def safe_build_table(raw: Any) -> VerificationTable:
    """:func:`build_table` that turns an unexpected error into a problem (an odd mapping type)."""
    try:
        return build_table(raw)
    except Exception as exc:  # noqa: BLE001 - reported by E034 and logged once, never raised
        return VerificationTable({}, (f"VERIFICATION cannot be read: {exc!r}",))


# --- the cached table ---------------------------------------------------------------

_lock = threading.Lock()
_cache: tuple[Any, VerificationTable] | None = None


def get_table() -> VerificationTable:
    """The validated table for the current settings, built once per settings load.

    The merged settings are rebuilt (as a new object) when ``SEO_SUITE`` changes, so
    the identity of the raw value tells whether the cached table is still current.
    Problems are logged once, when the table is built.
    """
    global _cache
    raw = get_settings().get("VERIFICATION")
    cached = _cache
    if cached is not None and cached[0] is raw:
        return cached[1]
    with _lock:
        cached = _cache
        if cached is not None and cached[0] is raw:
            return cached[1]
        table = safe_build_table(raw)
        if table.problems:
            logger.warning(
                "SEO_SUITE['VERIFICATION'] has invalid entries; they are not rendered: %s",
                "; ".join(table.problems),
            )
        _cache = (raw, table)
    return table


def _site_id(request) -> int | None:
    """The current site id, reusing the one metadata resolution stored on the request."""
    from .context import SITE_ID_ATTR
    from .sites import get_current_site_id

    site_id = getattr(request, SITE_ID_ATTR, _MISSING) if request is not None else _MISSING
    if site_id is _MISSING:
        site_id = get_current_site_id(request)
    return site_id


_MISSING = object()


def verification_tags(request=None) -> tuple[tuple[str, str], ...]:
    """The ``(name, content)`` pairs to render for this request, already validated.

    Uses the entry for the current site, else the ``None`` entry (so the ``None``
    entry renders on every site without its own entry). The site is looked up only
    when the setting has a per-site entry. If that lookup fails, the error is logged
    and nothing is rendered: the fallback entry may belong to another site's owner.
    """
    table = get_table()
    if not table.entries:
        return ()
    if table.per_site:
        try:
            tags = table.entries.get(_site_id(request))
        except Exception:  # noqa: BLE001 - a broken site resolver must not break the page
            # Fail closed: the fallback entry could belong to another owner's site.
            logger.exception("Could not resolve the site for verification tags; none rendered")
            return ()
        if tags is not None:
            return tags
    return table.entries.get(None, ())
