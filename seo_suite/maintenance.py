"""Batched purging of tables that grow, and the registry of purge targets.

:func:`delete_in_batches` empties a table, or the rows of it that match a
condition, without locking the database for long. It walks the primary key in
fixed windows of ``batch_size`` key values and deletes each window with one
statement that commits on its own::

    DELETE FROM log WHERE id >= 1 AND id <= 1000 AND last_seen < '...'
    (sleep)
    DELETE FROM log WHERE id >= 1001 AND id <= 2000 AND last_seen < '...'
    ...

- No sort, no offset, no list of keys and no rows loaded into Python: each
  statement is a primary-key range scan of at most ``batch_size`` key values.
- The delete is the queryset's direct SQL delete (``QuerySet._raw_delete``): no
  ``pre_delete``/``post_delete`` signals, no cascades. Models purged this way
  must have no foreign keys pointing at them and no behaviour in ``delete()``.
- The highest key is read once at the start. Rows created later are left for
  the next run, so two runs at the same time do no harm, and a run that is
  killed leaves only whole committed batches: the next run starts again from
  the lowest key that still matches.
- It refuses to run inside ``transaction.atomic()`` (or with autocommit off),
  because all batches would then be one long transaction again.

Optional apps register what can be purged in :data:`purge_registry`. The
``seo_purge`` management command and :class:`~seo_suite.admin.PurgeActionsMixin`
work from that registry.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from django.db import OperationalError, connections, models, router
from django.db.transaction import TransactionManagementError
from django.utils import timezone

from .checks import _INTEGER_FIELD_TYPES

logger = logging.getLogger("seo_suite")

# Defaults of the shared-hosting design: every SQLite batch takes the only
# write lock, so batches there are smaller and further apart.
DEFAULT_BATCH_SIZE = 1_000
DEFAULT_SLEEP = 0.05
SQLITE_BATCH_SIZE = 500
SQLITE_SLEEP = 0.1


@dataclass(frozen=True)
class PurgeResult:
    """What one call of :func:`delete_in_batches` did.

    ``deleted`` is the number of rows deleted (with ``dry_run``: the number
    that would have been). ``done`` is false when ``max_seconds`` stopped the
    run before it reached the highest key it read at the start.
    """

    deleted: int = 0
    batches: int = 0
    done: bool = True
    dry_run: bool = False
    elapsed: float = 0.0


def default_batch_size(using: str = "default") -> int:
    """``PURGE_BATCH_SIZE`` if set, else 1,000 key values (500 on SQLite)."""
    from .conf import get_settings

    configured = get_settings().get("PURGE_BATCH_SIZE")
    if configured:
        return int(configured)
    return SQLITE_BATCH_SIZE if connections[using].vendor == "sqlite" else DEFAULT_BATCH_SIZE


def default_sleep(using: str = "default") -> float:
    """``PURGE_SLEEP`` if set, else 0.05 s between batches (0.1 s on SQLite)."""
    from .conf import get_settings

    configured = get_settings().get("PURGE_SLEEP")
    if configured is not None:
        return float(configured)
    return SQLITE_SLEEP if connections[using].vendor == "sqlite" else DEFAULT_SLEEP


def _write_alias(queryset: models.QuerySet) -> str:
    return queryset._db or router.db_for_write(queryset.model)


def _check_queryset(queryset: models.QuerySet) -> None:
    """Refuse what one plain ``DELETE ... WHERE`` on one table cannot express."""
    query = queryset.query
    meta = queryset.model._meta
    problem = None
    if query.is_sliced:
        problem = "a sliced queryset"
    elif query.combinator:
        problem = f"a {query.combinator}() queryset"
    elif query.distinct or query.distinct_fields:
        problem = "a distinct() queryset"
    elif query.annotations:
        problem = "an annotated queryset"
    elif sum(1 for refs in query.alias_refcount.values() if refs) > 1:
        problem = "a condition on related models (it would need a join)"
    elif meta.parents:
        problem = f"{meta.label}, a multi-table inheritance child (its parent rows would stay)"
    elif meta.pk.get_internal_type() not in _INTEGER_FIELD_TYPES:
        problem = f"{meta.label}: its {meta.pk.get_internal_type()} primary key (integer keys only)"
    if problem:
        raise TypeError(f"delete_in_batches() cannot delete {problem}.")


def _check_autocommit(using: str) -> None:
    connection = connections[using]
    if connection.in_atomic_block or not connection.get_autocommit():
        raise TransactionManagementError(
            "delete_in_batches() must run in autocommit mode, outside transaction.atomic(): "
            "each batch commits on its own, so a purge never holds locks for long."
        )


def _raw_delete(queryset: models.QuerySet, using: str) -> int:
    """Delete with one SQL statement: no signals, no rows loaded, no cascades.

    ``QuerySet._raw_delete`` is a private Django API, stable for many releases;
    a test pins its behaviour on every supported Django line. Should it ever
    disappear, ``delete()`` keeps the purge working (slower when a delete
    receiver listens for the model).
    """
    raw_delete = getattr(queryset, "_raw_delete", None)
    if raw_delete is None:  # pragma: no cover - only on a Django without the private API
        return queryset.delete()[0]
    return raw_delete(using) or 0


# Pauses before retrying a batch the database refused for a moment ("database
# is locked" on SQLite, a lock wait timeout or deadlock on MySQL and
# PostgreSQL). After the last one the error is raised. Other errors are never
# retried.
RETRY_PAUSES = (0.5, 1.0, 2.0)

# How the drivers word a lock that is held for a moment.
_TRANSIENT_ERRORS = ("database is locked", "database is busy", "lock wait timeout", "deadlock", "could not obtain lock")


def _is_transient(exc: OperationalError) -> bool:
    text = str(exc).lower()
    code = exc.args[0] if exc.args else None
    return code in (1205, 1213) or any(marker in text for marker in _TRANSIENT_ERRORS)


def _past(deadline: float | None) -> bool:
    return deadline is not None and time.monotonic() >= deadline


class _KeyWindowWalk:
    """The loop behind :func:`delete_in_batches`, with an optional per-batch callback.

    Windows hold ``batch_size`` key values. After a window that matched no
    row, one read finds the next matching key, so a gap in the keys, or a
    long run of rows the condition keeps, costs one statement instead of one
    per window. That read is the same query as the one for the lowest key:
    with an index on the age field the database answers it from that index.
    """

    def __init__(self, queryset: models.QuerySet, *, batch_size: int, sleep: float, dry_run: bool):
        self.using = _write_alias(queryset)
        self.queryset = queryset.using(self.using).order_by()
        self.batch_size = _positive_int(batch_size, "batch_size")
        self.sleep = sleep
        self.dry_run = dry_run
        self.deadline: float | None = None

    def first_key(self, after: int | None = None, high: int | None = None) -> int | None:
        """The lowest key that matches the condition, above ``after`` and up to ``high``."""
        keys = self.queryset
        if after is not None:
            keys = keys.filter(pk__gt=after)
        if high is not None:
            keys = keys.filter(pk__lte=high)
        return self._retrying(lambda: keys.values_list("pk", flat=True).order_by("pk").first())

    def key_range(self) -> tuple[int | None, int | None]:
        """Lowest matching key, and the highest key of the whole table.

        The highest key is read without the purge condition: one index probe
        on every database, where a condition could make it scan the newer rows.
        """
        low = self.first_key()
        if low is None:
            return None, None
        table = self.queryset.model._base_manager.using(self.using)
        return low, self._retrying(lambda: table.values_list("pk", flat=True).order_by("-pk").first())

    def run_batch(self, start: int, end: int) -> int:
        window = self.queryset.filter(pk__gte=start, pk__lte=end)
        if self.dry_run:
            return self._retrying(window.count)
        return self._retrying(lambda: _raw_delete(window, self.using))

    def next_start(self, end: int, high: int) -> int:
        """Where the next window starts: the next matching key after ``end``, or past ``high``."""
        found = self.first_key(after=end, high=high)
        return high + 1 if found is None else found

    def _retrying(self, operation: Callable[[], Any]) -> Any:
        for pause in RETRY_PAUSES:
            try:
                return operation()
            except OperationalError as exc:
                if not _is_transient(exc) or _past(self.deadline):
                    raise
                logger.warning("Purge batch refused (%s); retrying in %.1f s", exc, pause)
                time.sleep(pause)
        return operation()

    def run(self, *, max_seconds: float | None, on_batch: Callable[[PurgeResult], Any] | None = None) -> PurgeResult:
        began = time.monotonic()
        self.deadline = None if max_seconds is None else began + max_seconds
        low, high = self.key_range()
        if low is None:
            return self._result(0, 0, True, began)
        deleted = batches = 0
        start = low
        while start <= high and not (batches and _past(self.deadline)):
            end = min(start + self.batch_size - 1, high)
            batch_began = time.monotonic()
            count = self.run_batch(start, end)
            batch_time = time.monotonic() - batch_began
            deleted, batches = deleted + count, batches + 1
            start = end + 1 if count else self.next_start(end, high)
            if on_batch is not None:
                on_batch(self._result(deleted, batches, start > high, began))
            if start <= high:
                self.pause(batch_time)
        # Stopped by the deadline: one read says whether any matching row is left.
        done = start > high or self.first_key(after=start - 1, high=high) is None
        return self._result(deleted, batches, done, began)

    def pause(self, batch_time: float) -> None:
        """Sleep ``sleep`` seconds, and at least as long as the batch took, but not past the deadline.

        So a purge holds the database for at most about half the time, however
        slow its batches are. ``sleep=0`` turns pausing off.
        """
        if not self.sleep:
            return
        pause = max(self.sleep, batch_time)
        if self.deadline is not None:
            pause = min(pause, self.deadline - time.monotonic())
        if pause > 0:
            time.sleep(pause)

    def _result(self, deleted: int, batches: int, done: bool, began: float) -> PurgeResult:
        return PurgeResult(deleted, batches, done, self.dry_run, time.monotonic() - began)


def delete_in_batches(
    queryset: models.QuerySet,
    *,
    batch_size: int | None = None,
    sleep: float | None = None,
    max_seconds: float | None = None,
    dry_run: bool = False,
) -> PurgeResult:
    """Delete the rows of ``queryset`` in primary-key windows, each its own transaction.

    ``batch_size`` is the number of key values per window, ``sleep`` the pause
    in seconds between batches (defaults: :func:`default_batch_size`,
    :func:`default_sleep`). ``max_seconds`` stops the run after the batch
    during which it ran out; :attr:`PurgeResult.done` then says whether work is
    left. ``dry_run`` counts the rows window by window and deletes nothing.

    The model needs an integer primary key. Raises ``TransactionManagementError``
    inside ``transaction.atomic()`` and ``TypeError`` for a sliced, combined or
    distinct queryset. Safe to stop at any point and to run twice at once.
    """
    _check_queryset(queryset)
    using = _write_alias(queryset)
    _check_autocommit(using)
    walk = _KeyWindowWalk(
        queryset,
        batch_size=_positive_int(batch_size, "batch_size") if batch_size is not None else default_batch_size(using),
        sleep=_non_negative(sleep, "sleep") if sleep is not None else default_sleep(using),
        dry_run=dry_run,
    )
    if max_seconds is not None:
        _non_negative(max_seconds, "max_seconds")
    return walk.run(max_seconds=max_seconds)


def _positive_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{name} must be a positive integer, not {value!r}.")
    return value


def _non_negative(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        raise ValueError(f"{name} must be a number of seconds of 0 or more, not {value!r}.")
    return float(value)


# --------------------------------------------------------------------------- registry

Setting = str | int | Callable[[], Any] | None


@dataclass(frozen=True)
class PurgeTarget:
    """A table ``seo_purge`` can empty or prune.

    - ``name``: the command's target name (``seo_purge <name>``).
    - ``queryset``: a model, a queryset or a callable returning a queryset; the
      rows of the table that may be purged. Called again for every purge.
    - ``age_field``: the date or datetime field ``--older-than`` and retention
      compare against; ``None`` when the table can only be emptied.
    - ``retention``: days to keep. An ``SEO_SUITE`` key (``"NOT_FOUND_LOG_RETENTION_DAYS"``),
      a callable returning days, a number, or ``None``. ``0`` or ``None`` keeps
      everything: ``seo_purge --retention`` skips the target.
    - ``row_cap``: the maximum number of rows the feature keeps, in the same
      forms, or ``None``. ``seo_purge <name> --over-cap`` trims the table to it
      (oldest by ``age_field`` first); the system checks read it too.
    - ``batch_size``: key values per batch for this table, instead of the default.
    - ``description``: one line for ``seo_purge --list``.
    - ``after_purge``: a callable run after each purge of the target that was not a
      dry run (``seo_purge`` and the admin actions), for what the rows pointed at
      and a plain ``DELETE`` cannot remove, such as stored files. Its errors are logged.
    - ``evictable``: a callable returning the rows that make room while the table
      is at its row cap (the 404 log: single-hit paths unseen for a week), or
      ``None``. ``--retention`` purges them after the retention purge, and
      ``--over-cap`` before it trims the oldest rows, in both cases only while
      the table is full.
    """

    name: str
    queryset: Any
    age_field: str | None = None
    retention: Setting = None
    row_cap: Setting = None
    batch_size: int | None = None
    description: str = ""
    after_purge: Callable[[], Any] | None = None
    evictable: Callable[[], models.QuerySet] | None = None

    def __post_init__(self):
        if self.batch_size is not None:
            _positive_int(self.batch_size, f"Purge target {self.name!r}: batch_size")

    def run_after_purge(self) -> None:
        """Call ``after_purge`` if set; an error is logged, never raised."""
        if self.after_purge is None:
            return
        try:
            self.after_purge()
        except Exception:  # noqa: BLE001 - the rows are purged; cleaning up after them is best effort
            logger.exception("seo_purge: the after-purge step of %s failed", self.name)

    def get_queryset(self) -> models.QuerySet:
        source = self.queryset
        if isinstance(source, type) and issubclass(source, models.Model):
            return source._base_manager.all()
        if isinstance(source, models.QuerySet):
            return source.all()
        return source()

    @property
    def model(self) -> type[models.Model]:
        return self.get_queryset().model

    def retention_days(self) -> int | None:
        """Days to keep, or ``None`` when retention is off (``0``, ``None``, unset)."""
        days = _setting_value(self.retention)
        return days if days else None

    def row_cap_value(self) -> int | None:
        cap = _setting_value(self.row_cap)
        return cap if cap else None

    def is_full(self) -> bool:
        """Whether the table holds its row cap or more rows (one offset read on the key); ``False`` without a cap."""
        cap = self.row_cap_value()
        if not cap:
            return False
        return bool(list(self.get_queryset().order_by("pk").values_list("pk", flat=True)[cap - 1 : cap]))

    def older_than(self, days: int, now=None) -> models.QuerySet:
        """The rows whose ``age_field`` is more than ``days`` days old."""
        if not self.age_field:
            raise ValueError(f"Purge target {self.name!r} has no age field; it can only be emptied.")
        cutoff = (now or timezone.now()) - timedelta(days=days)
        model_field = self.model._meta.get_field(self.age_field)
        if not isinstance(model_field, models.DateTimeField) and isinstance(model_field, models.DateField):
            cutoff = timezone.localdate(cutoff) if timezone.is_aware(cutoff) else cutoff.date()
        return self.get_queryset().filter(**{f"{self.age_field}__lt": cutoff})

    def over_cap(self) -> models.QuerySet | None:
        """The rows beyond the row cap, oldest by ``age_field``; ``None`` when the table is within it.

        One read finds the newest row to drop (offset ``cap`` in ``-age, -pk``
        order, through the age field's index); the rows at or before it in that
        order are the excess. A row whose age moves during the purge is kept,
        because the helper re-applies this condition in every batch.
        """
        if not self.age_field:
            raise ValueError(f"Purge target {self.name!r} has no age field; it cannot be trimmed to its cap.")
        cap = self.row_cap_value()
        if not cap:
            raise ValueError(f"Purge target {self.name!r} has no row cap.")
        queryset = self.get_queryset()
        found = list(queryset.order_by(f"-{self.age_field}", "-pk").values_list(self.age_field, "pk")[cap : cap + 1])
        if not found:
            return None
        age, pk = found[0]
        older = models.Q(**{f"{self.age_field}__lt": age})
        return queryset.filter(older | models.Q(**{self.age_field: age, "pk__lte": pk}))


def _setting_value(source: Setting) -> Any:
    if callable(source):
        return source()
    if isinstance(source, str):
        from .conf import get_settings

        return get_settings().get(source)
    return source


class PurgeRegistry:
    """Purge targets by name. Registering a name again replaces it, so discovery may run twice."""

    def __init__(self) -> None:
        self._targets: dict[str, PurgeTarget] = {}

    def register(self, target: PurgeTarget) -> PurgeTarget:
        if not target.name or not target.name.replace("_", "").replace("-", "").isalnum():
            raise ValueError(f"Purge target names are letters, digits, '-' and '_', not {target.name!r}.")
        self._targets[target.name] = target
        return target

    def unregister(self, name: str) -> None:
        self._targets.pop(name, None)

    def get(self, name: str) -> PurgeTarget:
        """The target called ``name``; ``KeyError`` when there is none."""
        return self._targets[name]

    def names(self) -> list[str]:
        return sorted(self._targets)

    def get_all(self) -> list[PurgeTarget]:
        return [self._targets[name] for name in self.names()]

    def clear(self) -> None:
        self._targets.clear()

    def __contains__(self, name: object) -> bool:
        return name in self._targets

    def __len__(self) -> int:
        return len(self._targets)


purge_registry = PurgeRegistry()
