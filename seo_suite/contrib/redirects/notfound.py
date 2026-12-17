"""The 404 log (``NOT_FOUND_LOG``, off by default): count real 404s no redirect rule handled.

``RedirectMiddleware`` calls :func:`record_not_found` for a GET or HEAD 404
after :func:`~.lookup.match` found no rule. Everything happens in the request,
with no task queue, and is bounded:

1. **Filters, no I/O.** Paths over :data:`MAX_PATH` characters, under
   ``STATIC_URL`` / ``MEDIA_URL``, or matching ``NOT_FOUND_LOG_IGNORE`` are
   skipped, as are requests of the package's own checks (``SEO_SUITE_CHECK``).
2. **Per-path throttle in process memory.** A path this process wrote less
   than :data:`THROTTLE_SECONDS` ago only adds to a pending count: 0 queries.
   The memo keeps the :data:`MEMO_SIZE` most recent paths.
3. **Circuit breaker and write budget.** After a database error the process
   skips logging for :data:`CIRCUIT_SECONDS`. Each process writes at most
   :data:`WRITES_PER_MINUTE` times a minute, so a scanner sending distinct
   paths cannot turn every request into a write (each would take SQLite's
   write lock); writes over the budget are dropped.
4. **Write in autocommit.** ``UPDATE ... SET hits = hits + n`` by ``path_key``;
   when no row matched, the per-process new-row budget allows it and the table
   is under ``NOT_FOUND_LOG_MAX_ROWS``, an ``INSERT``; on ``IntegrityError``
   (another process inserted the path first) the update once more. Inside a
   transaction the caller opened, the write waits for its commit
   (``on_commit``), so it never holds locks in someone else's transaction.
5. **Bounded pruning** (``NOT_FOUND_LOG_PRUNE_IN_REQUEST``): at most once an
   hour per process, up to :data:`PRUNE_ROWS` rows past retention or over the cap.
   While the table is at its row cap the prune first evicts paths with one hit
   that were not seen for :data:`EVICT_AFTER_DAYS` days, in committed batches
   for at most :data:`EVICT_SECONDS`; new paths are dropped only while the log
   is still full after that.

What is stored: the normalised path, the site id, the hit count and the first
and last time. Never an IP address, a user agent, a referrer or a query string.
Counts are approximate: hits still pending when a process exits are lost.

A failure never changes the 404 response: it is logged on the ``seo_suite``
logger (at most once per circuit opening) and dropped.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from datetime import timedelta

from django.conf import settings as django_settings
from django.db import IntegrityError, connections, router, transaction
from django.db.models import F
from django.db.models.functions import Coalesce
from django.db.models.lookups import LessThan
from django.urls import get_script_prefix
from django.utils import timezone

from ...conf import DEFAULT_NOT_FOUND_IGNORE, get_settings
from .hits import CHECK_REQUEST_META
from .normalise import make_key, normalise_request_path

logger = logging.getLogger("seo_suite")

#: Longest path that is logged, in characters after normalisation.
MAX_PATH = 500
#: Seconds a process merges repeats of one path into a pending count.
THROTTLE_SECONDS = 60.0
#: Paths the throttle remembers per process.
MEMO_SIZE = 2_000
#: Seconds logging is skipped after a database error.
CIRCUIT_SECONDS = 30.0
#: New rows one process may insert per minute (a token bucket).
NEW_ROWS_PER_MINUTE = 60
#: Writes (one row's update, with its flushes) one process may start per minute.
WRITES_PER_MINUTE = 600
#: Seconds between two row-cap checks of one process.
CAP_CHECK_SECONDS = 300.0
#: Stale pending counts written along with one write.
FLUSH_PER_WRITE = 10
#: Memo entries looked at, oldest first, when collecting stale pending counts.
FLUSH_SCAN = 50
#: Seconds between two in-request prunes of one process.
PRUNE_SECONDS = 3600.0
#: Rows one in-request prune deletes at most by retention, and again by the row cap.
PRUNE_ROWS = 500
#: Days a single-hit path must be unseen before it is evicted to make room in a full log.
EVICT_AFTER_DAYS = 7
#: Seconds one eviction may run in a request (the batch running at the deadline finishes).
EVICT_SECONDS = 0.5

LOGGED_METHODS = frozenset({"GET", "HEAD"})
KEY_PREFIX = "nf1"


def path_key(site_id: int | None, path: str) -> str:
    """The unique key of a logged path: a SHA-256 hex of the site (``*`` for none) and the path."""
    return make_key(KEY_PREFIX, "*" if site_id is None else str(site_id), path)


# --------------------------------------------------------------------------- filters


#: (merged SEO_SUITE dict, raw NOT_FOUND_LOG_IGNORE, compiled patterns); compared with ``is``,
#: so a settings change (``override_settings``) recompiles. Strong references: no id() reuse.
_patterns_cache: tuple[object, object, tuple[re.Pattern, ...]] | None = None


def _patterns() -> tuple[re.Pattern, ...]:
    global _patterns_cache
    merged = get_settings()._merged
    raw = merged.get("NOT_FOUND_LOG_IGNORE")
    cached = _patterns_cache
    if cached is not None and cached[0] is merged and cached[1] is raw:
        return cached[2]
    sources = DEFAULT_NOT_FOUND_IGNORE if raw is None else raw
    patterns = []
    for source in sources if isinstance(sources, (list, tuple)) else ():
        try:
            patterns.append(re.compile(source))
        except (re.error, TypeError):  # reported by check E022; the rest still apply
            continue
    _patterns_cache = (merged, raw, tuple(patterns))
    return _patterns_cache[2]


def _url_prefix(url) -> str | None:
    """The ``path_info`` prefix of ``STATIC_URL`` / ``MEDIA_URL``, or ``None`` when it is on another host.

    Django adds the script prefix to a relative value (``"static/"``); ``path_info``
    has none, so it is removed again.
    """
    if not url or not isinstance(url, str) or "://" in url or url.startswith("//"):
        return None
    prefix = "/" + url.lstrip("/")
    script = get_script_prefix()
    if script != "/" and prefix.startswith(script):
        prefix = "/" + prefix[len(script) :]
    return prefix if prefix != "/" else None


def _prefixes() -> tuple[str, ...]:
    found = (_url_prefix(getattr(django_settings, name, None)) for name in ("STATIC_URL", "MEDIA_URL"))
    return tuple(prefix for prefix in found if prefix)


def loggable_path(path_info: str) -> str | None:
    """The normalised path to log for ``path_info``, or ``None`` when it is filtered out."""
    path = normalise_request_path(path_info)
    if len(path) > MAX_PATH:
        return None
    if any(path.startswith(prefix) for prefix in _prefixes()):
        return None
    if any(pattern.search(path) for pattern in _patterns()):
        return None
    return path


# --------------------------------------------------------------------------- process state


@dataclass
class _Entry:
    written_at: float
    pending: int = 0
    site_id: int | None = None
    path: str = ""


class _State:
    """Everything one process remembers; guarded by ``lock``."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.reset()

    def reset(self) -> None:
        self.memo: OrderedDict[str, _Entry] = OrderedDict()
        # Keys whose entry holds pending hits, oldest first: the memo itself is in
        # recency order, so a path hit twice and then never again would sit at its end.
        self.pending_keys: OrderedDict[str, None] = OrderedDict()
        # Pending counts of paths pushed out of the memo, written by later writes (bounded).
        self.evicted: list[_Write] = []
        self.circuit_until = 0.0
        self.new_rows = _Bucket(NEW_ROWS_PER_MINUTE)
        self.writes = _Bucket(WRITES_PER_MINUTE)
        self.cap_checked_at: float | None = None
        self.over_cap = False
        self.next_prune = 0.0
        self.dropped = 0
        self.next_drop_log = 0.0


class _Bucket:
    """A token bucket of ``per_minute`` tokens, refilled continuously (lock held by the caller)."""

    def __init__(self, per_minute: int) -> None:
        self.per_minute = per_minute
        self.tokens = float(per_minute)
        self.at = time.monotonic()

    def take(self, now: float) -> bool:
        self.tokens = min(float(self.per_minute), self.tokens + (now - self.at) * self.per_minute / 60.0)
        self.at = now
        if self.tokens < 1.0:
            return False
        self.tokens -= 1.0
        return True


_state = _State()


def reset() -> None:
    """Forget the throttle memo, the circuit, the budgets and the timers (tests)."""
    global _patterns_cache
    with _state.lock:
        _state.reset()
    _patterns_cache = None


@dataclass(frozen=True)
class _Write:
    key: str
    path: str
    site_id: int | None
    count: int


def _add_pending(key: str, entry: _Entry, count: int) -> None:
    """Add ``count`` hits to an entry's pending count (lock held)."""
    if not entry.pending:
        _state.pending_keys[key] = None
    entry.pending += count


def _claim(key: str, path: str, site_id: int | None, now: float) -> _Write | None:
    """Count one hit in the memo; return the write due now, or ``None`` when it is merged or over budget."""
    with _state.lock:
        memo = _state.memo
        entry = memo.get(key)
        if entry is not None and now - entry.written_at < THROTTLE_SECONDS:
            _add_pending(key, entry, 1)
            memo.move_to_end(key)
            return None
        if not _state.writes.take(now):
            if entry is not None:
                _add_pending(key, entry, 1)  # written with a later hit of the path
            return None
        pending = entry.pending if entry is not None else 0
        _state.pending_keys.pop(key, None)
        memo[key] = _Entry(written_at=now, site_id=site_id, path=path)
        memo.move_to_end(key)
        while len(memo) > MEMO_SIZE:
            old_key, old = memo.popitem(last=False)
            if _state.pending_keys.pop(old_key, False) is None and len(_state.evicted) < MEMO_SIZE:
                _state.evicted.append(_Write(old_key, old.path, old.site_id, old.pending))
    return _Write(key, path, site_id, 1 + pending)


def _take_stale(now: float) -> list[_Write]:
    """Up to :data:`FLUSH_PER_WRITE` evicted counts and pending counts whose throttle window is over."""
    with _state.lock:
        flush = _state.evicted[:FLUSH_PER_WRITE]
        del _state.evicted[:FLUSH_PER_WRITE]
        for key in list(_state.pending_keys)[:FLUSH_SCAN]:
            if len(flush) >= FLUSH_PER_WRITE:
                break
            entry = _state.memo[key]
            if now - entry.written_at >= THROTTLE_SECONDS:
                flush.append(_Write(key, entry.path, entry.site_id, entry.pending))
                entry.pending = 0
                entry.written_at = now
                del _state.pending_keys[key]
    return flush


def _circuit_open(now: float) -> bool:
    return now < _state.circuit_until


def _open_circuit() -> None:
    with _state.lock:
        _state.circuit_until = time.monotonic() + CIRCUIT_SECONDS
    logger.exception(
        "seo_suite: the 404 log could not write; logging is paused for %d s and this 404 is not counted",
        CIRCUIT_SECONDS,
    )


# --------------------------------------------------------------------------- database


def _model():
    from .models import NotFoundPath

    return NotFoundPath


def _setting_int(key: str) -> int:
    """A whole-number setting; a malformed value (check E011) counts as 0 (off)."""
    value = get_settings().get(key)
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def _increment(alias: str, write: _Write, now) -> int:
    return _model().objects.using(alias).filter(path_key=write.key).update(hits=F("hits") + write.count, last_seen=now)


def _over_cap(alias: str, now: float) -> bool:
    """Whether the table holds ``NOT_FOUND_LOG_MAX_ROWS`` rows or more; read at most every 5 minutes."""
    cap = _setting_int("NOT_FOUND_LOG_MAX_ROWS")
    if not cap:
        return False
    with _state.lock:
        checked_at = _state.cap_checked_at
        if checked_at is not None and now - checked_at < CAP_CHECK_SECONDS:
            return _state.over_cap
    over = is_full(alias, cap)
    with _state.lock:
        _state.cap_checked_at = now
        _state.over_cap = over
    return over


def rows_over_cap(alias: str, cap: int, *, limit: int) -> int:
    """How many rows the table holds above ``cap``, counted up to ``limit`` (an index-only offset scan)."""
    keys = _model().objects.using(alias).order_by("pk").values_list("pk", flat=True)[cap : cap + limit]
    return len(list(keys))


def _may_insert(alias: str, now: float) -> bool:
    with _state.lock:
        allowed = _state.new_rows.take(now)
    if allowed and not _over_cap(alias, now):
        return True
    with _state.lock:
        _state.dropped += 1
        if now < _state.next_drop_log:
            return False
        _state.next_drop_log = now + PRUNE_SECONDS
        dropped = _state.dropped
    logger.warning(
        "seo_suite: the 404 log dropped %d new paths in this process (new-row budget or NOT_FOUND_LOG_MAX_ROWS "
        "reached); known paths are still counted",
        dropped,
    )
    return False


def _upsert(alias: str, write: _Write, now) -> bool:
    """Add ``write.count`` hits to the row of ``write.key``, creating it when allowed; whether a row was written."""
    if _increment(alias, write, now):
        return True
    if not _may_insert(alias, time.monotonic()):
        return False
    # Always in autocommit (see _write_guarded): a failed INSERT leaves nothing behind.
    try:
        _model().objects.using(alias).create(
            path_key=write.key,
            path=write.path,
            site_id=write.site_id,
            hits=write.count,
            first_seen=now,
            last_seen=now,
        )
    except IntegrityError:  # another process inserted the path first
        return bool(_increment(alias, write, now))
    return True


def _write_all(alias: str, writes: list[_Write]) -> None:
    """Write ``writes`` in order; on an error put back the ones not written and re-raise."""
    now = timezone.now()
    for done, write in enumerate(writes):
        try:
            if done == 0:
                _upsert(alias, write, now)
            else:
                _increment(alias, write, now)
        except Exception:
            _requeue(writes[done:])
            raise


def _write_guarded(alias: str, writes: list[_Write]) -> None:
    """Write now in autocommit; inside a caller's transaction, after it commits (see :func:`record_not_found`)."""
    try:
        _write_all(alias, writes)
    except Exception:  # noqa: BLE001 - a log write is never worth an error page
        _open_circuit()
        return
    if get_settings().get("NOT_FOUND_LOG_PRUNE_IN_REQUEST"):
        try:
            _maybe_prune(alias)
        except Exception:  # noqa: BLE001 - pruning is retried in an hour; logging goes on
            logger.exception("seo_suite: pruning the 404 log failed; it is tried again in an hour")


def _requeue(writes: list[_Write]) -> None:
    """Put the hits of writes that failed back, so a later write of each path after the pause carries them."""
    with _state.lock:
        for write in writes:
            entry = _state.memo.get(write.key)
            if entry is not None:
                _add_pending(write.key, entry, write.count)
            elif len(_state.evicted) < MEMO_SIZE:
                _state.evicted.append(write)


# --------------------------------------------------------------------------- pruning


def _maybe_prune(alias: str) -> None:
    now = time.monotonic()
    with _state.lock:
        if now < _state.next_prune:
            return
        _state.next_prune = now + PRUNE_SECONDS
    if not _prune_slot_free():
        return
    prune(alias, limit=PRUNE_ROWS)


def _prune_slot_free() -> bool:
    """One prune an hour across processes when the cache is shared; always true without a usable cache."""
    from django.core.cache import caches

    try:
        cache = caches[get_settings()["CACHE_BACKEND"]]
        return bool(cache.add(f"{get_settings()['CACHE_KEY_PREFIX']}:notfound:prune", 1, int(PRUNE_SECONDS)))
    except Exception:  # noqa: BLE001 - a broken cache only loses the cross-process narrowing
        return True


def _delete_keys(queryset, keys: list[int]) -> int:
    """Delete ``keys`` in one statement, keeping the condition that picked them (a row hit since is kept)."""
    if not keys:
        return 0
    from ...maintenance import _raw_delete

    return _raw_delete(queryset.filter(pk__in=keys), queryset.db)


def evictable(alias: str | None = None):
    """The rows that make room when the log is full: one hit, not seen for :data:`EVICT_AFTER_DAYS` days.

    Rows marked ignored are kept: evicting one would bring the path back
    unignored with its next 404.
    """
    manager = _model()._base_manager
    rows = manager.using(alias) if alias else manager.all()
    cutoff = timezone.now() - timedelta(days=EVICT_AFTER_DAYS)
    # The age test is wrapped so no planner takes the last_seen index for it: with that index SQLite read
    # every old row and sorted them to find the first key (about 0.5 s at 1M rows, in a request). In key
    # order the walk stops at the first match, and each batch is a primary-key window anyway.
    unindexed_age = Coalesce("last_seen", "last_seen")
    return rows.filter(LessThan(unindexed_age, cutoff), hits=1, ignored=False)


def is_full(alias: str, cap: int | None = None) -> bool:
    """Whether the table holds ``NOT_FOUND_LOG_MAX_ROWS`` rows or more (one index-only offset read)."""
    cap = _setting_int("NOT_FOUND_LOG_MAX_ROWS") if cap is None else cap
    return bool(cap) and rows_over_cap(alias, cap - 1, limit=1) > 0


def evict(alias: str, *, max_seconds: float | None = EVICT_SECONDS) -> int:
    """When the log is full, delete :func:`evictable` rows in committed batches; the number deleted.

    The batches go through :func:`seo_suite.maintenance.delete_in_batches`
    (each one statement over a primary-key window, in autocommit) and stop
    after the batch that runs past ``max_seconds``. Inside a transaction it
    does nothing: a request must never hold one big delete.
    """
    from ...maintenance import delete_in_batches

    if connections[alias].in_atomic_block or not is_full(alias):
        return 0
    deleted = delete_in_batches(evictable(alias), sleep=0, max_seconds=max_seconds).deleted
    if deleted:
        with _state.lock:
            _state.cap_checked_at = None  # new paths may be added again before the next 5-minute read
    return deleted


def prune(alias: str | None = None, *, limit: int = PRUNE_ROWS, evict_seconds: float | None = EVICT_SECONDS) -> int:
    """Delete rows past retention, evict single-hit rows when full, then trim the oldest above the cap.

    Retention and the trim together pick at most ``limit`` rows through the
    ``last_seen`` index and delete them by key (under the SQLite and Oracle
    parameter limits). Eviction (:func:`evict`) runs only while the table is
    at its row cap, in committed batches for at most ``evict_seconds``.
    Returns the number of rows deleted.
    """
    model = _model()
    alias = alias or router.db_for_write(model)
    picked = 0
    days = _setting_int("NOT_FOUND_LOG_RETENTION_DAYS")
    if days:
        cutoff = timezone.now() - timedelta(days=days)
        old = model.objects.using(alias).filter(last_seen__lt=cutoff)
        keys = list(old.order_by("last_seen", "pk").values_list("pk", flat=True)[:limit])
        picked += _delete_keys(old, keys)
    cap = _setting_int("NOT_FOUND_LOG_MAX_ROWS")
    if not cap:
        return picked
    evicted = evict(alias, max_seconds=evict_seconds)
    if picked < limit:
        picked += _trim_over_cap(model, alias, cap, limit - picked)
    return picked + evicted


def _trim_over_cap(model, alias: str, cap: int, limit: int) -> int:
    """Delete up to ``limit`` of the oldest rows above ``cap``."""
    excess = rows_over_cap(alias, cap, limit=limit)
    if not excess:
        return 0
    rows = list(model.objects.using(alias).order_by("last_seen", "pk").values_list("pk", "last_seen")[:excess])
    if not rows:
        return 0
    newest = max(seen for _pk, seen in rows)
    still_old = model.objects.using(alias).filter(last_seen__lte=newest)
    return _delete_keys(still_old, [pk for pk, _seen in rows])


# --------------------------------------------------------------------------- entry point


def should_log(request) -> bool:
    """Whether this request's 404 is one the log counts (setting, method, the checks' marker)."""
    if get_settings().get("NOT_FOUND_LOG") is not True:
        return False
    if request.method not in LOGGED_METHODS:
        return False
    return not request.META.get(CHECK_REQUEST_META)


def record_not_found(request, site_id: int | None) -> None:
    """Count this request's 404. Never raises: a failure is logged and the 404 is not counted."""
    try:
        if not should_log(request):
            return
        path = loggable_path(request.path_info)
        now = time.monotonic()
        if path is None or _circuit_open(now):
            return
        write = _claim(path_key(site_id, path), path, site_id, now)
        if write is None:
            return
        alias = router.db_for_write(_model())
        if connections[alias].in_atomic_block:
            # Inside a transaction the caller opened: only this request's hit waits for its
            # commit (and goes with a rollback); other paths' pending counts stay pending.
            transaction.on_commit(lambda: _write_guarded(alias, [write]), using=alias)
        else:
            _write_guarded(alias, [write, *_take_stale(now)])
    except Exception:  # noqa: BLE001 - a log write is never worth an error page
        _open_circuit()
