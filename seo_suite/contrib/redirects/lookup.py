"""The redirect lookup: ``match(path, site_id, language)``.

``match`` is pure in the sense the other features rely on: it takes no request,
writes nothing to the database, counts no hit and records no 404. It reads the
rules, through the cache when ``CACHE_TTL`` is above 0.

Cost of one call (see the F01 design):

- exact rule, cache off: one indexed query on ``(match_key, site_scope)``;
- exact rule, cache on: no query (the generation counter and the entry are two cache reads);
- no exact rule and ``REDIRECTS_REGEX`` on: the enabled regex rules come from a
  per-process memo, refreshed when the generation changes or after
  :data:`REGEX_MEMO_SECONDS`, from the cache when caching is on, else with one query.
"""

from __future__ import annotations

import hashlib
import logging
import threading
import time
from dataclasses import dataclass

from ...cache import _cache, _prefix, cache_enabled, redirects_generation
from ...conf import get_settings
from ..base import rule_specificity
from . import normalise
from .regex import compile_pattern, expand_target

logger = logging.getLogger("seo_suite")

#: Longest age of the in-process list of regex rules, in seconds.
REGEX_MEMO_SECONDS = 30

#: Cached for a lookup that found no exact rule, so "no rule" is cached too.
MISS = "-"

_RULE_FIELDS = ("id", "source", "match_type", "site_id", "language", "target", "status", "keep_query")


@dataclass(frozen=True)
class Rule:
    """The columns of a ``Redirect`` the lookup needs (picklable, cached as is)."""

    id: int
    source: str
    match_type: str
    site_id: int | None
    language: str
    target: str
    status: int
    keep_query: bool


@dataclass(frozen=True)
class RedirectMatch:
    """What a matching rule answers.

    ``target`` is ``""`` for 410 and 451, an app-relative path for an internal
    target (the caller adds the script prefix), or an absolute ``http(s)`` URL.
    For a regex rule it is already expanded. ``keep_query`` asks the caller to
    append the visitor's query string.
    """

    rule_id: int
    status: int
    target: str
    keep_query: bool
    is_internal: bool
    match_type: str

    @property
    def is_redirect(self) -> bool:
        return self.status in (301, 302, 307, 308)


def _as_site_id(site_id) -> int | None:
    try:
        return None if site_id is None else int(site_id)
    except (TypeError, ValueError):
        return None


def match(path: str, site_id: int | None, language: str | None = None) -> RedirectMatch | None:
    """The rule that answers ``path`` on site ``site_id`` in ``language``, or ``None``.

    ``path`` is an app-relative path such as ``request.path_info``; it is
    normalised first (trailing slash and percent-encoding do not matter, case
    does). ``site_id`` ``None`` considers all-sites rules only; ``language``
    ``None`` or ``""`` considers all-languages rules only. A more specific rule
    (own site, then own language) wins over a general one, and exact rules
    always win over regex rules, which are tried only with ``REDIRECTS_REGEX``.
    """
    try:
        path = normalise.normalise_path(path)
    except (TypeError, ValueError):
        return None
    if len(path) > normalise.MAX_LENGTH:
        return None
    site_id = _as_site_id(site_id)
    language = normalise.normalise_language(language)
    rule = _exact_rule(path, site_id, language)
    if rule is not None:
        return _to_match(rule, rule.target)
    if get_settings().get("REDIRECTS_REGEX"):
        return _regex_match(path, site_id, language)
    return None


def _to_match(rule: Rule, target: str) -> RedirectMatch:
    return RedirectMatch(
        rule_id=rule.id,
        status=rule.status,
        target=target,
        keep_query=rule.keep_query,
        is_internal=normalise.target_kind(target) == normalise.TARGET_INTERNAL,
        match_type=rule.match_type,
    )


# --- exact rules ----------------------------------------------------------------


def candidate_keys(path: str, language: str) -> list[str]:
    """The match keys an exact lookup of the normalised ``path`` tries (own language, then all)."""
    keys = [normalise.match_key(normalise.EXACT, language, path)]
    if language:
        keys.append(normalise.match_key(normalise.EXACT, "", path))
    return keys


def candidate_scopes(site_id: int | None) -> list[int]:
    return [0] if site_id is None else [site_id, 0]


def query_exact_rule(path: str, site_id: int | None, language: str, *, exclude_pk=None) -> Rule | None:
    """One indexed query for the best enabled exact rule (no cache)."""
    from .models import Redirect

    qs = Redirect.objects.filter(
        match_key__in=candidate_keys(path, language),
        site_scope__in=candidate_scopes(site_id),
        enabled=True,
    )
    if exclude_pk is not None:
        qs = qs.exclude(pk=exclude_pk)
    # The clear-text comparison makes a hash collision harmless.
    rules = [Rule(*row) for row in qs.values_list(*_RULE_FIELDS) if row[1] == path]
    if not rules:
        return None
    return max(rules, key=lambda rule: rule_specificity(rule, site_id, language))


def _exact_cache_key(generation: int, path: str, site_id, language: str) -> str:
    raw = "\x00".join((str(site_id), language, path))
    digest = hashlib.sha256(raw.encode("utf-8", errors="surrogatepass")).hexdigest()[:32]
    return f"{_prefix()}:redir:g{generation}:{digest}"


def _exact_rule(path: str, site_id: int | None, language: str) -> Rule | None:
    if not cache_enabled():
        return query_exact_rule(path, site_id, language)
    key = _exact_cache_key(redirects_generation(), path, site_id, language)
    cache = _cache()
    cached = cache.get(key)
    if cached is not None:
        return None if cached == MISS else cached
    rule = query_exact_rule(path, site_id, language)
    cache.set(key, MISS if rule is None else rule, get_settings()["CACHE_TTL"])
    return rule


# --- regex rules ----------------------------------------------------------------


@dataclass(frozen=True)
class _RegexMemo:
    generation: int
    loaded_at: float
    rules: tuple


_memo: _RegexMemo | None = None
_memo_lock = threading.Lock()


def reset_regex_memo() -> None:
    """Forget the in-process regex rules (tests; the next lookup reloads them)."""
    global _memo
    _memo = None


def _load_regex_rules(generation: int) -> list[Rule]:
    from .models import Redirect

    key = f"{_prefix()}:redir:g{generation}:regex"
    if cache_enabled():
        cached = _cache().get(key)
        if cached is not None:
            return cached
    rows = Redirect.objects.filter(match_type=normalise.REGEX, enabled=True).order_by("id").values_list(*_RULE_FIELDS)
    rules = [Rule(*row) for row in rows]
    if cache_enabled():
        _cache().set(key, rules, get_settings()["CACHE_TTL"])
    return rules


def regex_rules() -> tuple:
    """``(rule, compiled pattern)`` pairs of every enabled regex rule, memoised per process."""
    global _memo
    generation = redirects_generation()
    now = time.monotonic()
    memo = _memo
    if memo is not None and memo.generation == generation and now - memo.loaded_at < REGEX_MEMO_SECONDS:
        return memo.rules
    with _memo_lock:
        compiled = []
        for rule in _load_regex_rules(generation):
            pattern = compile_pattern(rule.source)
            if pattern is not None:
                compiled.append((rule, pattern))
        memo = _RegexMemo(generation, now, tuple(compiled))
        _memo = memo
    return memo.rules


def _applies(rule: Rule, site_id: int | None, language: str) -> bool:
    return rule.site_id in (None, site_id) and rule.language in ("", language)


def _regex_match(path: str, site_id: int | None, language: str) -> RedirectMatch | None:
    candidates = [(rule, pattern) for rule, pattern in regex_rules() if _applies(rule, site_id, language)]
    candidates.sort(key=lambda pair: (-rule_specificity(pair[0], site_id, language), pair[0].id))
    for rule, pattern in candidates:
        found = pattern.fullmatch(path)
        if found is None:
            continue
        if not rule.target:
            return _to_match(rule, "")
        target = expand_target(found, rule.target)
        if target is None:
            logger.warning(
                "seo_suite: regex redirect %s produced an unsafe target for %r; answering 404", rule.id, path
            )
            return None
        if normalise.target_path(target) == path:
            return None  # the expansion points back at this path: a redirect would loop
        return _to_match(rule, target)
    return None
