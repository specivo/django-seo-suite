"""Import redirect rules from CSV or JSON Lines (F09), in bounded, resumable batches.

Pipeline, per batch of at most 500 rows:

1. Rows are read one at a time (:func:`fileformat.read_rows`); the file is never
   loaded whole. Each row becomes an unsaved ``Redirect`` and passes the admin's
   field checks (:func:`validation.check_rule_fields`) plus the import's own
   rules: an external target's host must be allowed, an internal target may not
   hold ``.`` or ``..`` segments, regex rows only when allowed.
2. A key (match key and site scope) repeated within the batch: the last row wins
   and the earlier row is reported.
3. One query fetches the stored rules with the batch's keys. A stored rule that
   differs is updated only when it was created automatically, or with
   ``overwrite``, or in replace mode: a rule a person wrote is otherwise kept
   and reported. Hit counts and creation times are never changed.
4. The rules about to be written are walked for loops against the database and
   each other (:mod:`.loopguard`); a rule that would close a loop is refused.
5. One transaction per batch: ``bulk_create`` (500), ``bulk_update`` (100) and the
   progress of the import, so a run killed midway resumes after the last
   committed batch. Nothing is written in a dry run.

Replace mode then deletes the rules whose key is not in the file, walking the
table by primary key. It is skipped when any row had an error, so a row that
could not be read never deletes its rule; rules added after the sweep started
are kept. Cached lookups are invalidated once at the end (also on error).
"""

from __future__ import annotations

import bisect
import hashlib
import json
import re
import time
from array import array
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass, field
from datetime import timedelta
from urllib.parse import unquote, urlsplit

from django.db import IntegrityError, router, transaction
from django.db.models import Max
from django.http.request import validate_host
from django.utils import timezone

from . import fileformat, normalise
from .changes import invalidate_redirects
from .loopguard import ScopeCatalogue, find_loops
from .models import Redirect, RedirectImport
from .regex import _DOT_SEGMENT, _GROUP_REF, template_kind
from .validation import check_rule_fields

MERGE = "merge"
REPLACE = "replace"
MODES = (MERGE, REPLACE)

MAX_BATCH = 500
#: ``bulk_update`` builds one ``CASE WHEN`` per field and row: keep its statements small.
UPDATE_BATCH = 100
#: Rows read per step of the replace sweep.
SWEEP_CHUNK = 2000
#: Problems kept in a report or an import row (the command can write all of them to a file).
MAX_PROBLEMS = 1000
#: Digests sorted per run in the replace sweep (a list of this many ints at a time).
SORT_RUN = 65_536

#: Columns copied from a file row onto a stored rule when it is updated.
UPDATABLE = ("target", "status", "keep_query", "enabled", "auto_created", "note", "source_object")
_BOOL_COLUMNS = ("keep_query", "enabled", "auto_created")
_TRUE = frozenset({"1", "true", "yes", "y", "on"})
_FALSE = frozenset({"0", "false", "no", "n", "off"})
_STATUSES = frozenset(code for code, _label in Redirect.STATUS_CHOICES)


@dataclass(frozen=True)
class ImportOptions:
    """What an import does. ``key()`` identifies a run of the same file with the same options."""

    fmt: str
    mode: str = MERGE
    dry_run: bool = False
    overwrite: bool = False
    batch_size: int = MAX_BATCH
    site_map: tuple[tuple[int | None, int | None], ...] = ()
    allowed_hosts: tuple[str, ...] = ()
    allow_regex: bool = True

    def __post_init__(self):
        if self.fmt not in fileformat.FORMATS:
            raise ValueError(f"format must be one of {', '.join(fileformat.FORMATS)}")
        if self.mode not in MODES:
            raise ValueError(f"mode must be one of {', '.join(MODES)}")
        if not 1 <= self.batch_size <= MAX_BATCH:
            raise ValueError(f"batch size must be between 1 and {MAX_BATCH}")

    def as_dict(self) -> dict:
        data = asdict(self)
        data["site_map"] = [list(pair) for pair in self.site_map]
        data["allowed_hosts"] = list(self.allowed_hosts)
        return data

    @classmethod
    def from_dict(cls, data: dict) -> ImportOptions:
        data = dict(data)
        data["site_map"] = tuple(tuple(pair) for pair in data.get("site_map", ()))
        data["allowed_hosts"] = tuple(data.get("allowed_hosts", ()))
        return cls(**data)

    def key(self) -> str:
        payload = {name: value for name, value in self.as_dict().items() if name not in ("dry_run", "batch_size")}
        return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


@dataclass(frozen=True)
class Problem:
    """A row that was not imported (``level`` "error") or a note about one ("warning")."""

    row: int
    line: int
    message: str
    level: str = "error"

    def as_dict(self) -> dict:
        return asdict(self)


COUNTERS = ("read", "created", "updated", "unchanged", "kept", "errors", "duplicates", "deleted")


@dataclass
class ImportReport:
    """What a run did (with ``dry_run``: would do). Counts are for this run only."""

    counts: dict = field(default_factory=lambda: dict.fromkeys(COUNTERS, 0))
    problems: list[Problem] = field(default_factory=list)
    next_row: int = 1
    phase: str = RedirectImport.PHASE_ROWS
    sweep: str = ""  # "", "done", "skipped" (row errors), "partial"
    dry_run: bool = False

    @property
    def done(self) -> bool:
        return self.phase == RedirectImport.PHASE_DONE

    @property
    def errors(self) -> list[Problem]:
        return [problem for problem in self.problems if problem.level == "error"]


class _Rejected(Exception):
    """A row that cannot become a rule (the message is the reason)."""


# --- one row --------------------------------------------------------------------------


# control characters: never in a rule (a note may hold line breaks and tabs)
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_NOTE_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def _text(values: dict, name: str, default: str = "") -> str:
    value = values.get(name)
    if value is None:
        return default
    if not isinstance(value, str):
        raise _Rejected(f"{name} must be text")
    if name != "note":
        value = value.strip()
    if (_NOTE_CONTROL if name == "note" else _CONTROL).search(value):
        raise _Rejected(f"{name} contains a control character")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:  # a lone surrogate, from a JSON escape
        raise _Rejected(f"{name} is not valid Unicode text") from None
    return value


_UNREADABLE = frozenset({-1})  # _file_keys met a row that cannot be read

#: Most distinct sites a replace import may speak for (the sweep keeps their ids in memory).
MAX_SWEEP_SCOPES = 10_000

# the largest value every supported database stores in an integer column
MAX_INTEGER = 2_147_483_647


def _integer(values: dict, name: str) -> int | None:
    value = values.get(name)
    if value is None or value == "":
        return None
    if isinstance(value, str):
        value = value.strip()
        # ASCII digits only: str.isdigit() also accepts "²", which int() refuses
        value = int(value) if value.isascii() and value.isdigit() and len(value) <= 10 else None
    elif isinstance(value, bool) or not isinstance(value, int):
        value = None
    if value is None or not 0 <= value <= MAX_INTEGER:
        raise _Rejected(f"{name} must be a whole number from 0 to {MAX_INTEGER}")
    return value


def _boolean(values: dict, name: str):
    value = values.get(name)
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.strip().lower() in _TRUE | _FALSE:
        return value.strip().lower() in _TRUE
    raise _Rejected(f"{name} must be true or false")


class RowBuilder:
    """Turns file rows into checked, unsaved rules."""

    def __init__(self, options: ImportOptions):
        self.options = options
        self.site_map = dict(options.site_map)

    def build(self, values: dict) -> tuple[Redirect, frozenset]:
        """The rule and the names of the columns the row gave. Raises :class:`_Rejected`."""
        try:
            return self._build(values)
        except (ValueError, OverflowError, UnicodeError) as exc:
            # a value the checks above missed must cost one row, never the batch
            raise _Rejected(f"cannot be read ({type(exc).__name__})") from exc

    def _build(self, values: dict) -> tuple[Redirect, frozenset]:
        given = {name for name in fileformat.CSV_COLUMNS + fileformat.JSONL_IMPORTED if name in values}
        rule = Redirect(
            source=_text(values, "source"),
            target=_text(values, "target"),
            match_type=_text(values, "match_type") or Redirect.EXACT,
            language=_text(values, "language"),
            note=_text(values, "note"),
            source_object=_text(values, "source_object"),
        )
        self._set_status(rule, values)
        self._set_site(rule, values)
        for name in _BOOL_COLUMNS:
            value = _boolean(values, name)
            if value is None:
                given.discard(name)
            else:
                setattr(rule, name, value)
        self._check(rule)
        return rule, frozenset(given)

    def key(self, values: dict) -> tuple[str, int]:
        """``(match_key, site_scope)`` of a row already known to be valid: no checks, no regex compile.

        The replace sweep runs only after every row passed :meth:`build`, so it
        needs the keys alone; this keeps each admin slice of the sweep cheap.
        """
        rule = Redirect(
            source=_text(values, "source"),
            match_type=_text(values, "match_type") or Redirect.EXACT,
            language=_text(values, "language"),
        )
        self._set_site(rule, values)
        rule.compute_keys()
        return rule.match_key, rule.site_scope

    @staticmethod
    def _set_status(rule: Redirect, values: dict) -> None:
        status = _integer(values, "status")
        if status not in _STATUSES:
            raise _Rejected(f"status must be one of {', '.join(map(str, sorted(_STATUSES)))}")
        rule.status = status

    def _set_site(self, rule: Redirect, values: dict) -> None:
        site_id = _integer(values, "site_id")
        if site_id == 0:
            raise _Rejected("site_id must be 1 or more, or empty for all sites")
        rule.site_id = self.site_map.get(site_id, site_id)

    def _check(self, rule: Redirect) -> None:
        if rule.match_type not in (Redirect.EXACT, Redirect.REGEX):
            raise _Rejected("match_type must be exact or regex")
        if rule.is_regex and not self.options.allow_regex:
            raise _Rejected("regex rules need the permission to add and change regex redirects")
        for name, limit in (("note", 255), ("source_object", 255)):
            if len(getattr(rule, name)) > limit:
                raise _Rejected(f"{name} is longer than {limit} characters")
        result = check_rule_fields(rule)
        if result.errors:
            raise _Rejected("; ".join(f"{name}: {' '.join(map(str, msgs))}" for name, msgs in result.errors.items()))
        problem = self._target_problem(rule)
        if problem:
            raise _Rejected(problem)

    def _target_problem(self, rule: Redirect) -> str | None:
        if not rule.target:
            return None
        template = _GROUP_REF.sub("x", rule.target) if rule.is_regex else rule.target
        kind = template_kind(rule.target) if rule.is_regex else normalise.target_kind(rule.target)
        if kind == normalise.TARGET_INTERNAL:
            # browsers read "\\" as "/" in http(s) paths
            if _DOT_SEGMENT.search(unquote(urlsplit(template).path).replace("\\", "/")):
                return "target: '.' and '..' segments are not allowed in an imported target"
            return None
        host = (urlsplit(template).hostname or "").rstrip(".")
        # only plain ASCII names: no escapes or Unicode that another parser could read differently
        if not host or not host.isascii() or "%" in host or not validate_host(host, self.options.allowed_hosts):
            return f"target: the external host {host or '?'} is not allowed (allow it with --allow-external-hosts)"
        return None


# --- the import -------------------------------------------------------------------------


@dataclass
class _Plan:
    creates: list = field(default_factory=list)  # (row, rule)
    updates: list = field(default_factory=list)  # (row, stored rule, changed)


def _differs(stored: Redirect, rule: Redirect, given: frozenset) -> bool:
    return any(getattr(stored, name) != getattr(rule, name) for name in UPDATABLE if name in given)


@dataclass(frozen=True)
class RunLimits:
    """Where a run starts (``None``: where the import's row says) and how long it may take."""

    start_row: int | None = None
    max_seconds: float | None = None
    #: Renew the import row's ``slice_until`` this far ahead with every saved batch (one run at a time).
    lease: timedelta | None = None


class Importer:
    """One run of an import: rows from ``next_row`` on, then the replace sweep.

    ``open_file`` returns a new binary stream of the file each time it is called.
    ``job`` (a :class:`RedirectImport`) receives the progress in each batch's
    transaction; without one nothing but the rules is written. ``limits`` gives
    the first row and the time budget. ``on_problem`` is called with every
    :class:`Problem` as it is found.
    """

    def __init__(
        self,
        open_file: Callable,
        options: ImportOptions,
        *,
        job: RedirectImport | None = None,
        limits: RunLimits | None = None,
        on_problem: Callable[[Problem], None] | None = None,
    ):
        limits = limits or RunLimits()
        if limits.start_row not in (None, 1) and options.mode == REPLACE:
            # rows before it would go unchecked, and the sweep would delete the rules of bad ones
            raise ValueError("a replace import reads the file from the first row: --start-row is not allowed")
        self.open_file = open_file
        self.lease = limits.lease
        # keys this run wrote: a later row of the file updates them, as within one batch
        self.written = _DigestSet()
        self.options = options
        self.job = job
        self.deadline = None if limits.max_seconds is None else time.monotonic() + limits.max_seconds
        self.on_problem = on_problem
        self.builder = RowBuilder(options)
        self.using = router.db_for_write(Redirect)
        self.report = ImportReport(dry_run=options.dry_run)
        self.report.next_row = limits.start_row or (job.next_row if job else 1)
        self.report.phase = job.phase if job and limits.start_row is None else RedirectImport.PHASE_ROWS
        self.catalogue: ScopeCatalogue | None = None
        self.wrote = False

    # --- running ------------------------------------------------------------------

    def run(self) -> ImportReport:
        """Import until done or out of time. Raises :class:`fileformat.FileError` for an unreadable file."""
        try:
            if self.report.phase == RedirectImport.PHASE_ROWS:
                self._rows()
            if self.report.phase == RedirectImport.PHASE_SWEEP:
                self._sweep()
        finally:
            if self.wrote:
                invalidate_redirects(using=self.using)
        return self.report

    def _out_of_time(self) -> bool:
        return self.deadline is not None and time.monotonic() >= self.deadline

    def _rows(self) -> None:
        start = self.report.next_row
        with self.open_file() as stream:
            batch = []
            for item in fileformat.read_rows(stream, self.options.fmt):
                if _number(item) < start:
                    continue
                batch.append(item)
                if len(batch) >= self.options.batch_size:
                    self._batch(batch)
                    batch = []
                    if self._out_of_time():
                        return
            if batch:
                self._batch(batch)
        self._rows_finished()

    def _rows_finished(self) -> None:
        if self.options.mode == REPLACE:
            phase = RedirectImport.PHASE_SWEEP
        else:
            phase = RedirectImport.PHASE_DONE
        self._advance(phase=phase)

    # --- one batch ------------------------------------------------------------------

    def _batch(self, items: list) -> None:
        for attempt in (1, 2):
            try:
                self._batch_once(items)
                return
            except IntegrityError:
                # Another run or an editor added one of the keys meanwhile: plan the batch again.
                if attempt == 2:
                    raise

    def _batch_once(self, items: list) -> None:
        counts = dict.fromkeys(COUNTERS, 0)
        problems: list[Problem] = []
        rules = self._build(items, counts, problems)
        plan = self._plan(rules, counts, problems)
        self._refuse_loops(plan, counts, problems)
        next_row = _number(items[-1]) + 1
        if self.options.dry_run:
            self._save_progress(counts, problems, next_row)  # the import's own row only
            self._finish_batch(counts, problems, next_row)
            return
        with transaction.atomic(using=self.using):
            if plan.creates:
                Redirect.objects.using(self.using).bulk_create([rule for _row, rule in plan.creates], batch_size=500)
            if plan.updates:
                self._write_updates(plan.updates)
            self._save_progress(counts, problems, next_row)
        self.wrote = self.wrote or bool(plan.creates or plan.updates)
        for _row, rule in plan.creates + plan.updates:
            self.written.add(_digest(rule.match_key, rule.site_scope))
        self.written.close()
        self._finish_batch(counts, problems, next_row)

    def _build(self, items: list, counts: dict, problems: list) -> dict:
        """Checked rules by key (last row wins), as ``{key: (row, rule, given)}``."""
        rules: dict = {}
        for item in items:
            counts["read"] += 1
            if isinstance(item, fileformat.RowError):
                counts["errors"] += 1
                problems.append(Problem(item.number, item.line, item.message))
                continue
            try:
                rule, given = self.builder.build(item.values)
            except _Rejected as exc:
                counts["errors"] += 1
                problems.append(Problem(item.number, item.line, f"row {item.number}: {exc}"))
                continue
            key = (rule.match_key, rule.site_scope)
            earlier = rules.get(key)
            if earlier is not None:
                counts["duplicates"] += 1
                problems.append(
                    Problem(
                        earlier[0].number,
                        earlier[0].line,
                        f"row {earlier[0].number}: replaced by row {item.number} (same source, site and language)",
                        "warning",
                    )
                )
            rules[key] = (item, rule, given)
        return rules

    def _plan(self, rules: dict, counts: dict, problems: list) -> _Plan:
        plan = _Plan()
        stored = self._stored({match_key for match_key, _scope in rules})
        for key, (row, rule, given) in rules.items():
            current = stored.get(key)
            if current is None:
                plan.creates.append((row, rule))
                continue
            if not _differs(current, rule, given):
                counts["unchanged"] += 1
                continue
            refusal = self._refusal(current, rule)
            if refusal is not None and self.written.contains(_digest(*key)):
                counts["duplicates"] += 1
                problems.append(
                    Problem(row.number, row.line, f"row {row.number}: replaces an earlier row of this file", "warning")
                )
                refusal = None
            if refusal is not None:
                counter, message, level = refusal
                counts[counter] += 1
                problems.append(Problem(row.number, row.line, f"row {row.number}: {message}", level))
                continue
            for name in UPDATABLE:
                if name in given:
                    setattr(current, name, getattr(rule, name))
            plan.updates.append((row, current))
        return plan

    def _refusal(self, current: Redirect, rule: Redirect) -> tuple[str, str, str] | None:
        """Why a stored rule that differs from its row is not updated: (counter, message, level), or ``None``."""
        if not current.auto_created and not (self.options.overwrite or self.options.mode == REPLACE):
            return "kept", f"a rule for {rule.source} exists and differs; kept (use --overwrite)", "warning"
        return None

    def _stored(self, match_keys: set[str]) -> dict:
        found = {}
        if match_keys:
            for rule in Redirect.objects.using(self.using).filter(match_key__in=sorted(match_keys)):
                found[(rule.match_key, rule.site_scope)] = rule
        return found

    def _refuse_loops(self, plan: _Plan, counts: dict, problems: list) -> None:
        pending = plan.creates + plan.updates
        if not pending:
            return
        if self.catalogue is None:
            self.catalogue = ScopeCatalogue(Redirect, self.using)
        found = find_loops(Redirect, [entry[1] for entry in pending], self.catalogue, self.using)
        messages = {
            "self": "the target is the source itself",
            "loop": "the target redirects back to the source: this would be a loop",
            "long": "the target starts a chain of more than 10 redirects",
        }
        refused = set()
        for index, problem in found.items():
            row = pending[index][0]
            refused.add(id(pending[index][1]))
            counts["errors"] += 1
            problems.append(Problem(row.number, row.line, f"row {row.number}: target: {messages[problem]}"))
        plan.creates = [entry for entry in plan.creates if id(entry[1]) not in refused]
        plan.updates = [entry for entry in plan.updates if id(entry[1]) not in refused]
        counts["created"] += len(plan.creates)
        counts["updated"] += len(plan.updates)

    def _write_updates(self, updates: list) -> None:
        now = timezone.now()
        objs = []
        for _row, rule in updates:
            rule.updated_at = now
            objs.append(rule)
        Redirect.objects.using(self.using).bulk_update(objs, [*UPDATABLE, "updated_at"], batch_size=UPDATE_BATCH)

    def _finish_batch(self, counts: dict, problems: list, next_row: int) -> None:
        for name, value in counts.items():
            self.report.counts[name] += value
        for problem in problems:
            if len(self.report.problems) < MAX_PROBLEMS:
                self.report.problems.append(problem)
            if self.on_problem is not None:
                self.on_problem(problem)
        self.report.next_row = next_row

    # --- progress -------------------------------------------------------------------

    def _save_progress(self, counts: dict, problems: list, next_row: int, **fields) -> None:
        job = self.job
        if job is None:
            return
        for name, value in counts.items():
            job.counts[name] = job.counts.get(name, 0) + value
        room = MAX_PROBLEMS - len(job.errors)
        if room > 0:
            job.errors.extend(problem.as_dict() for problem in problems[:room])
        job.next_row = max(job.next_row, next_row)
        if self.lease is not None:
            fields.setdefault("slice_until", timezone.now() + self.lease)
        for name, value in fields.items():
            setattr(job, name, value)
        job.save(update_fields=["counts", "errors", "next_row", "updated_at", *fields])

    def _advance(self, **fields) -> None:
        """Move the import to a new phase (no rows written with it)."""
        phase = fields["phase"]
        if phase == RedirectImport.PHASE_DONE:
            fields["finished_at"] = timezone.now()
        self.report.phase = phase
        if self.job is not None:
            self._save_progress({}, [], self.report.next_row, **fields)

    # --- replace sweep ----------------------------------------------------------------

    def _total_errors(self) -> int:
        if self.job is not None:
            return self.job.counts.get("errors", 0)
        return self.report.counts["errors"]

    def _sweep(self) -> None:
        if self._total_errors():
            self.report.sweep = "skipped"
            self._advance(phase=RedirectImport.PHASE_DONE)
            return
        job = self.job
        high = job.sweep_high_pk if job else 0
        if not high:
            # taken before the file is read again: rules added from here on are never swept
            high = Redirect.objects.using(self.using).aggregate(top=Max("pk"))["top"] or 0
            if job is not None:
                self._save_progress({}, [], self.report.next_row, sweep_high_pk=high)
        after = job.sweep_after_pk if job else 0
        keys, scopes = self._file_keys()
        if not len(keys):
            self._refuse_empty_sweep()
            return
        if scopes is _UNREADABLE:
            self._refuse_sweep("a row of the file cannot be read")
            return
        if scopes is None:
            self._refuse_sweep(f"the file holds rules for more than {MAX_SWEEP_SCOPES:,} sites")
            return
        while after < high:
            after = self._sweep_chunk(keys, scopes, after, high)
            if after < high and self._out_of_time():
                self.report.sweep = "partial"
                return
        self.report.sweep = "done"
        self._advance(phase=RedirectImport.PHASE_DONE)

    def _refuse_empty_sweep(self) -> None:
        """A file without one rule would empty the table: one bad export away from losing every rule."""
        self._refuse_sweep("the file holds no rules")

    def _refuse_sweep(self, reason: str) -> None:
        problem = Problem(0, 1, f"{reason}, so replace mode deletes nothing")
        counts = {"errors": 1}
        self.report.sweep = "skipped"
        self._save_progress(counts, [problem], self.report.next_row)
        self._finish_batch(counts, [problem], self.report.next_row)
        self._advance(phase=RedirectImport.PHASE_DONE)

    def _sweep_chunk(self, keys: _DigestSet, scopes: frozenset, after: int, high: int) -> int:
        rows = list(
            Redirect.objects.using(self.using)
            .filter(pk__gt=after, pk__lte=high)
            .order_by("pk")
            .values_list("pk", "match_key", "site_scope", "match_type")[:SWEEP_CHUNK]
        )
        if not rows:
            return high
        doomed = [
            pk
            for pk, match_key, scope, match_type in rows
            # only the sites the file speaks for, and regex rules only with the permission for them
            if scope in scopes
            and (self.options.allow_regex or match_type != Redirect.REGEX)
            and not keys.contains(_digest(match_key, scope))
        ]
        last = rows[-1][0]
        counts = {"deleted": len(doomed)}
        if self.options.dry_run:
            self._save_progress(counts, [], self.report.next_row, sweep_after_pk=last)
            self._finish_batch(counts, [], self.report.next_row)
            return last
        from seo_suite.maintenance import _raw_delete

        with transaction.atomic(using=self.using):
            for start in range(0, len(doomed), MAX_BATCH):
                part = doomed[start : start + MAX_BATCH]
                _raw_delete(Redirect.objects.using(self.using).filter(pk__in=part), self.using)
            if self.job is not None:
                self._save_progress(counts, [], self.report.next_row, sweep_after_pk=last)
        self.wrote = self.wrote or bool(doomed)
        self._finish_batch(counts, [], self.report.next_row)
        return last

    def _file_keys(self) -> tuple[_DigestSet, frozenset | None]:
        """8-byte digests of every key in the file (sorted runs, 8 bytes a row) and its site scopes.

        The scopes are ``None`` when the file holds more than :data:`MAX_SWEEP_SCOPES`.
        """
        digests = _DigestSet()
        scopes: set | None = set()
        with self.open_file() as stream:
            for item in fileformat.read_rows(stream, self.options.fmt):
                if isinstance(item, fileformat.RowError):
                    return digests, _UNREADABLE  # its rule must not be swept: no sweep at all
                # every row passed build() in the rows phase; a row that fails here now (the file
                # changed) raises, because skipping it would delete its rule
                match_key, scope = self.builder.key(item.values)
                digests.add(_digest(match_key, scope))
                if scopes is not None:
                    scopes.add(scope)
                    if len(scopes) > MAX_SWEEP_SCOPES:
                        scopes = None
        digests.close()
        return digests, (frozenset(scopes) if scopes is not None else None)


def _number(item) -> int:
    return item.number


def _digest(match_key: str, scope: int) -> int:
    raw = hashlib.blake2b(f"{match_key}:{scope}".encode(), digest_size=8).digest()
    return int.from_bytes(raw, "big")


class _DigestSet:
    """A set of 64-bit integers kept as sorted ``array("Q")`` runs: 8 bytes per member.

    A hash collision can only keep a rule the file does not hold (never delete one it does).
    """

    def __init__(self):
        self.runs: list[array] = []
        self.pending: list[int] = []

    def add(self, value: int) -> None:
        self.pending.append(value)
        if len(self.pending) >= SORT_RUN:
            self._flush()

    def close(self) -> None:
        self._flush()

    def _flush(self) -> None:
        if self.pending:
            self.pending.sort()
            self.runs.append(array("Q", self.pending))
            self.pending = []

    def contains(self, value: int) -> bool:
        for run in self.runs:
            index = bisect.bisect_left(run, value)
            if index < len(run) and run[index] == value:
                return True
        return False

    def __len__(self) -> int:
        return sum(len(run) for run in self.runs)


def iter_problems_csv(problems) -> Iterator[str]:
    """An error report as CSV lines (row, line, level, message), cells escaped for spreadsheets."""
    import csv

    class _Echo:
        def write(self, value):
            return value

    writer = csv.writer(_Echo())
    yield writer.writerow(["row", "line", "level", "message"])
    for problem in problems:
        data = problem if isinstance(problem, dict) else problem.as_dict()
        yield writer.writerow([data["row"], data["line"], data["level"], fileformat.escape_cell(str(data["message"]))])


__all__ = ["MERGE", "MODES", "REPLACE", "ImportOptions", "ImportReport", "Importer", "Problem", "RunLimits"]
