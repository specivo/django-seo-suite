"""The redirect lookup: ``match(path, site_id, language)``.

``match`` takes no request, writes nothing to the database and records no hit
and no 404. It may read and fill the cache (``CACHE_TTL`` above 0) and the
per-process list of regex rules, and it logs (at most once a minute per rule)
when a regex rule produces an unsafe target.

Cost of one call (see the F01 design):

- cache off: one indexed query on ``(match_key, site_scope)``;
- cache on: no query once the exact result is cached (the generation counter
  and the entry are two cache reads); a path with no rule is not cached, so it
  costs the one query each time;
- no exact rule and ``REDIRECTS_REGEX`` on: the enabled regex rules come from a
  per-process memo, refreshed when the generation changes or after
  :data:`REGEX_MEMO_SECONDS`, from the cache when caching is on, else with one query.

A cache backend that fails is logged and the lookup falls back to the database.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass

from ...cache import redirect_lookup, safe_redirects_generation
from ...conf import get_settings
from . import normalise
from .regex import MAX_REGEX_PATH, expand_target, safe_pattern

logger = logging.getLogger("seo_suite")

#: Longest age of the in-process list of regex rules, in seconds.
REGEX_MEMO_SECONDS = 30
#: Regex rules tried for one request stop after this many seconds (checked between rules).
REGEX_TIME_BUDGET = 0.05
#: A warning about one rule is logged at most once per this many seconds.
LOG_INTERVAL = 60.0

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


@dataclass(frozen=True, kw_only=True)
class RedirectMatch:
    """What a matching rule answers.

    ``target`` is ``""`` for 410 and 451, an app-relative path for an internal
    target, or an absolute ``http(s)`` URL. For a regex rule it is already
    expanded. ``keep_query`` asks for the visitor's query string to be appended;
    :meth:`location` builds the ``Location`` header value.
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

    def location(self, query_string: str = "", script_prefix: str | None = None) -> str:
        """The ``Location`` for this match: script prefix before an internal target, query string if kept.

        ``script_prefix`` defaults to Django's current one (``get_script_prefix()``).
        """
        location = self.target
        if self.is_internal:
            if script_prefix is None:
                from django.urls import get_script_prefix

                script_prefix = get_script_prefix()
            location = script_prefix.rstrip("/") + location
        if self.keep_query and query_string:
            location, hash_mark, fragment = location.partition("#")
            location += ("&" if "?" in location else "?") + query_string
            location += hash_mark + fragment
        return location


def _as_site_id(site_id) -> int | None:
    try:
        return None if site_id is None else int(site_id)
    except (TypeError, ValueError):
        return None


def match(path: str, site_id: int | None, language: str | None = None) -> RedirectMatch | None:
    """The rule that answers ``path`` on site ``site_id`` in ``language``, or ``None``.

    ``path`` is a decoded app-relative path, as ``request.path_info`` is (decode
    a percent-encoded URL path with ``urllib.parse.unquote`` first). Trailing
    slashes and repeated slashes do not matter; case does. ``site_id`` ``None``
    considers rules for all sites only; ``language`` ``None`` or ``""`` rules
    for all languages only. A rule for ``en`` also answers ``en-us``.

    The most specific rule wins (own site, then own language, then base
    language). Exact rules always win over regex rules, which are tried only
    with ``REDIRECTS_REGEX``.
    """
    try:
        path = normalise.normalise_request_path(path)
    except TypeError:
        return None
    if len(path) > normalise.MAX_LENGTH:
        return None
    site_id = _as_site_id(site_id)
    language = normalise.normalise_language(language)
    generation = safe_redirects_generation()
    rule = redirect_lookup(
        ("exact", site_id, language, path),
        lambda: query_exact_rule(path, site_id, language),
        generation=generation,
    )
    if rule is not None:
        return _exact_result(rule)
    if get_settings().get("REDIRECTS_REGEX"):
        return _regex_match(path, site_id, language, generation)
    return None


_REDIRECT_STATUSES = frozenset({301, 302, 307, 308})
_USABLE_KINDS = frozenset({normalise.TARGET_INTERNAL, normalise.TARGET_EXTERNAL})


def _exact_result(rule: Rule) -> RedirectMatch | None:
    """The match of a stored exact rule, unless its target cannot be served safely.

    ``save()`` validates targets, but rows written by ``bulk_create``, raw SQL or
    an import may hold ``//evil.example`` or nothing; those answer 404.
    """
    if rule.status in _REDIRECT_STATUSES and normalise.target_kind(rule.target) not in _USABLE_KINDS:
        _log_throttled(("target", rule.id), "seo_suite: redirect %s has an unusable target; answering 404", rule.id)
        return None
    return _to_match(rule, rule.target)


def _to_match(rule: Rule, target: str) -> RedirectMatch:
    return RedirectMatch(
        rule_id=rule.id,
        status=rule.status,
        target=target,
        keep_query=rule.keep_query,
        is_internal=normalise.target_kind(target) == normalise.TARGET_INTERNAL,
        match_type=rule.match_type,
    )


def rule_rank(rule, site_id: int | None, language: str) -> int:
    return normalise.specificity(rule.site_id, rule.language, site_id, language)


# --- exact rules ----------------------------------------------------------------


def candidate_keys(path: str, language: str) -> list[str]:
    """The match keys an exact lookup of the normalised ``path`` tries: languages, then all."""
    languages = [*normalise.language_candidates(language), ""]
    return [normalise.match_key(normalise.EXACT, lang, path) for lang in languages]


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
    return max(rules, key=lambda rule: rule_rank(rule, site_id, language))


# --- regex rules ----------------------------------------------------------------


@dataclass(frozen=True)
class _RegexMemo:
    generation: int | None
    loaded_at: float
    rules: tuple


_memo: _RegexMemo | None = None
_memo_lock = threading.Lock()


def reset_regex_memo() -> None:
    """Forget the in-process regex rules (tests; the next lookup reloads them)."""
    global _memo
    _memo = None


def _query_regex_rules() -> list[Rule]:
    from .models import Redirect

    rows = Redirect.objects.filter(match_type=normalise.REGEX, enabled=True).order_by("id").values_list(*_RULE_FIELDS)
    return [Rule(*row) for row in rows]


def _fresh(memo: _RegexMemo | None, generation: int | None, now: float) -> bool:
    if memo is None or now - memo.loaded_at >= REGEX_MEMO_SECONDS:
        return False
    # A failing cache gives no generation: keep the memo until it ages out.
    return generation is None or memo.generation == generation


def regex_rules(generation: int | None = None) -> tuple:
    """``(rule, compiled pattern)`` pairs of every enabled regex rule, memoised per process."""
    global _memo
    if generation is None:
        generation = safe_redirects_generation()
    memo = _memo  # read once: another thread may replace or reset it
    if _fresh(memo, generation, time.monotonic()):
        return memo.rules
    with _memo_lock:
        now = time.monotonic()
        memo = _memo
        if _fresh(memo, generation, now):  # another thread reloaded it meanwhile
            return memo.rules
        rules = redirect_lookup(("regex",), _query_regex_rules, generation=generation) or []
        compiled = []
        for rule in rules:
            pattern = safe_pattern(rule.source)
            if pattern is None:
                _log_throttled(
                    ("refused", rule.id),
                    "seo_suite: regex redirect %s is refused by the pattern "
                    "check and is skipped; run seo_redirects check",
                    rule.id,
                )
                continue
            compiled.append((rule, pattern))
        memo = _RegexMemo(generation, now, tuple(compiled))
        _memo = memo
        return memo.rules


def _applies(rule: Rule, site_id: int | None, language: str) -> bool:
    return rule.site_id in (None, site_id) and normalise.language_applies(rule.language, language)


_last_logged: dict[tuple, float] = {}


def _log_throttled(key: tuple, message: str, *args) -> None:
    """Log a warning at most once per :data:`LOG_INTERVAL` per ``key`` (visitors choose the paths)."""
    now = time.monotonic()
    last = _last_logged.get(key)
    if last is not None and now - last < LOG_INTERVAL:
        return
    if len(_last_logged) > 1000:
        _last_logged.clear()
    _last_logged[key] = now
    logger.warning(message, *args)


def _regex_match(path: str, site_id: int | None, language: str, generation=None) -> RedirectMatch | None:
    if len(path) > MAX_REGEX_PATH:
        return None
    candidates = [(rule, pattern) for rule, pattern in regex_rules(generation) if _applies(rule, site_id, language)]
    candidates.sort(key=lambda pair: (-rule_rank(pair[0], site_id, language), pair[0].id))
    deadline = time.monotonic() + REGEX_TIME_BUDGET
    for rule, pattern in candidates:
        if time.monotonic() > deadline:
            _log_throttled(
                ("budget",),
                "seo_suite: regex redirect rules took over %.0f ms; skipped the rest",
                REGEX_TIME_BUDGET * 1000,
            )
            return None
        found = pattern.fullmatch(path)
        if found is not None:
            return _regex_result(rule, found, path)
    return None


def _regex_result(rule: Rule, found, path: str) -> RedirectMatch | None:
    if not rule.target:
        return _to_match(rule, "")
    target = expand_target(found, rule.target)
    if target is None:
        _log_throttled(
            ("unsafe", rule.id), "seo_suite: regex redirect %s produced an unsafe target; answering 404", rule.id
        )
        return None
    if normalise.target_path(target) == path:
        return None  # the expansion points back at this path: a redirect would loop
    return _to_match(rule, target)
