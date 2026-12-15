"""System checks for sitemaps: ``E040``, ``E041``, ``E042``, ``E048``, ``W040``.

Hidden sitemaps: ``E046``, ``E047``, ``W046``, ``W047``, ``W048``, ``W049``.

Registered with the other checks through ``seo_suite.checks.ALL_CHECKS``; the
ID table is in that module's docstring.
"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import unquote

from django.core import checks


def _raw(key: str) -> Any:
    from ..checks import _raw as raw

    return raw(key)


def check_sitemaps(app_configs=None, **kwargs) -> list[checks.CheckMessage]:
    """E040: every ``SITEMAPS`` entry must be a well-named ``Sitemap`` subclass (bad ones are skipped at runtime)."""
    from .discovery import sitemap_sections

    raw = _raw("SITEMAPS")
    if raw in (None, {}):
        return []
    if not isinstance(raw, dict):
        return [
            checks.Error(
                f"SEO_SUITE['SITEMAPS'] must be a dict of section name to Sitemap class, not {type(raw).__name__}.",
                hint='For example {"pages": "myproject.sitemaps.PageSitemap"}.',
                id="seo_suite.E040",
            )
        ]
    return [
        checks.Error(
            f"SEO_SUITE['SITEMAPS'][{section.name!r}] is not usable ({section.error}).",
            hint="Use a name of lower-case letters, digits, '-' and '_', and the dotted path of a "
            "django.contrib.sitemaps.Sitemap subclass.",
            id="seo_suite.E040",
        )
        for section in sitemap_sections()
        if section.error is not None
    ]


def _bad_sitemap_settings() -> list[tuple[str, str]]:
    problems = []
    exclude = _raw("SITEMAP_EXCLUDE")
    if exclude is not None and not (
        isinstance(exclude, (list, tuple)) and all(isinstance(entry, str) for entry in exclude)
    ):
        problems.append(("seo_suite.E041", f"SEO_SUITE['SITEMAP_EXCLUDE'] = {exclude!r} must be a list of paths"))
    ttl = _raw("SITEMAP_CACHE_TTL")
    if isinstance(ttl, bool) or not isinstance(ttl, (int, float)) or ttl < 0:
        problems.append(("seo_suite.E042", f"SEO_SUITE['SITEMAP_CACHE_TTL'] = {ttl!r} must be seconds, 0 or more"))
    size = _raw("SITEMAP_PAGE_SIZE")
    if size is not None and not valid_page_size(size):
        problem = f"SEO_SUITE['SITEMAP_PAGE_SIZE'] = {size!r} must be None or a whole number from 1 to 50,000"
        problems.append(("seo_suite.E048", problem))
    return problems


def valid_page_size(value) -> bool:
    """Whether ``SITEMAP_PAGE_SIZE`` is a usable page size (the protocol allows 50,000 URLs per file)."""
    return isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= 50_000


def check_sitemap_settings(app_configs=None, **kwargs) -> list[checks.CheckMessage]:
    """E041 / E042 / E048 / W040: ``SITEMAP_EXCLUDE``, ``SITEMAP_CACHE_TTL`` and ``SITEMAP_PAGE_SIZE``
    values; exclusion entries that cannot match."""
    messages: list[checks.CheckMessage] = [
        checks.Error(problem + ".", hint="A wrong value is ignored at runtime.", id=check_id)
        for check_id, problem in _bad_sitemap_settings()
    ]
    exclude = _raw("SITEMAP_EXCLUDE")
    if isinstance(exclude, (list, tuple)):
        for entry in exclude:
            if isinstance(entry, str) and not entry.startswith("/"):
                messages.append(
                    checks.Warning(
                        f"SEO_SUITE['SITEMAP_EXCLUDE'] entry {entry!r} does not start with '/'.",
                        hint="Entries are matched against get_absolute_url(), which starts with '/'; "
                        'write "/search/" or "/tag/*".',
                        id="seo_suite.W040",
                    )
                )
    return messages


# --- hidden sitemaps (E046, E047, W046, W047, W048, W049) ----------------------------------------------

#: Words that add no secrecy to a hidden path (with the section names).
_COMMON_WORDS = frozenset(
    {
        "sitemap",
        "sitemaps",
        "index",
        "xml",
        "feed",
        "feeds",
        "map",
        "maps",
        "seo",
        "hidden",
        "secret",
        "private",
        "static",
        "files",
        "media",
        "google",
        "bing",
        "search",
        "console",
    }
)
_WORD_SPLIT = re.compile(r"[-_.~]")
MIN_SECRET_CHARS = 16
MIN_DISTINCT_CHARS = 8


def secret_characters(path: str, section_names) -> str:
    """The characters of ``path`` that are hard to guess: words that are not common or section names."""
    common = _COMMON_WORDS | {name.lower() for name in section_names}
    kept = []
    for segment in path.split("/"):
        stem = segment[:-4] if segment.endswith(".xml") else segment
        kept.extend(word for word in _WORD_SPLIT.split(stem) if word and word.lower() not in common)
    return "".join(kept)


def _weak_target(path: str, section_names) -> bool:
    chars = secret_characters(path, section_names)
    return len(chars) < MIN_SECRET_CHARS or len(set(chars)) < MIN_DISTINCT_CHARS


def _weak_paths(config, names) -> list[checks.CheckMessage]:
    """W046, once for a weak folder, else once per weak mounted path."""
    if config.prefix and not _weak_target(config.prefix, names):
        return []
    weak = [target for target in config.targets() if _weak_target(target.path, names)]
    if config.prefix and weak:
        weak = weak[:1]  # the shared folder is the weak part: one message
    messages = []
    for target in weak:
        if config.prefix:
            what = "the hidden sitemap folder"
        elif target.section is None:
            what = "the hidden sitemap index"
        else:
            what = f"hidden section {target.section!r}"
        messages.append(
            checks.Warning(
                f"The path of {what} has fewer than {MIN_SECRET_CHARS} hard-to-guess characters "
                f"(or fewer than {MIN_DISTINCT_CHARS} different ones).",
                hint="Use a random folder: 'manage.py seo_sitemap secret' prints one. Common words "
                "and section names do not count.",
                id="seo_suite.W046",
            )
        )
    return messages


def check_hidden_sitemaps(app_configs=None, **kwargs) -> list[checks.CheckMessage]:
    """E046 / W046 / W047 / W048 / W049: ``SITEMAP_HIDDEN`` usable, paths hard to guess, no orphaned
    public sections, section files under the index's folder, the secret's variable set.

    Messages never contain the secret: they name the hidden index or a section.
    """
    from .discovery import sitemap_sections
    from .hidden import hidden_sitemaps

    config = hidden_sitemaps()
    if not config.configured:
        return []
    messages: list[checks.CheckMessage] = [
        checks.Error(
            f"{problem}.",
            hint="Until it is fixed no hidden sitemap is served, and the sections meant to be hidden are left "
            "out of the public sitemaps. See the hidden sitemaps section of the sitemaps guide.",
            id="seo_suite.E046",
        )
        for problem in config.problems
    ]
    if config.missing_env:
        messages.append(
            checks.Warning(
                f"The environment variable {config.missing_env} named by SEO_SUITE['SITEMAP_HIDDEN']"
                "['secret_path_env'] is not set or empty: no hidden sitemap is served.",
                hint="Set it where the site runs ('manage.py seo_sitemap secret' prints a value). Build and CI "
                "steps may ignore this warning; the hidden sections stay out of the public sitemaps.",
                id="seo_suite.W049",
            )
        )
    sections = sitemap_sections()
    messages.extend(_weak_paths(config, [section.name for section in sections]))
    messages.extend(_outside_index_folder(config))
    public = [section.name for section in sections if not section.hidden]
    if not config.public_index and public:
        messages.append(
            checks.Warning(
                f"SEO_SUITE['SITEMAP_HIDDEN']['public_index'] is False, but section(s) {', '.join(public)} are "
                "public: they are served at /sitemap-<name>.xml and listed nowhere.",
                hint="Hide them too (omit 'sections' to hide every section) or keep the public index.",
                id="seo_suite.W047",
            )
        )
    return messages


def _outside_index_folder(config) -> list[checks.CheckMessage]:
    """W048: Google reads only child sitemaps in the folder of their index, or below it."""
    if not config.index_path:
        return []
    folder = config.index_path.rpartition("/")[0]
    return [
        checks.Warning(
            f"The file of hidden section {name!r} is not in the folder of the hidden index or below it.",
            hint="Google ignores sitemaps listed in an index outside the index's folder. Keep 'files' under the "
            "folder of 'index', or submit that section's file on its own.",
            id="seo_suite.W048",
        )
        for name, path in config.section_paths.items()
        if folder and not path.startswith(folder + "/")
    ]


def check_hidden_robots(app_configs=None, **kwargs) -> list[checks.CheckMessage]:
    """E047: no ``ROBOTS_SITEMAP_URLS`` entry may point at a hidden sitemap."""
    from .hidden import hidden_sitemaps, mentions_hidden

    config = hidden_sitemaps()
    entries = _raw("ROBOTS_SITEMAP_URLS")
    if not config.configured or not isinstance(entries, (list, tuple)):
        return []
    return [
        checks.Error(
            f"SEO_SUITE['ROBOTS_SITEMAP_URLS'] entry {number} points at a hidden sitemap; robots.txt would publish it.",
            hint="Remove it. Submit hidden sitemaps in Google Search Console and Bing Webmaster Tools instead.",
            id="seo_suite.E047",
        )
        for number, entry in enumerate(entries, start=1)
        if isinstance(entry, str) and mentions_hidden(unquote(entry), config)
    ]
