"""Rewrite redirect chains (A → B → C) so every rule points at the end (A → C).

Used by ``seo_redirects flatten`` and the admin action. Bounded, idempotent and
overlap-safe, as every data-changing command of the package:

- rules are walked in primary-key windows of ``batch_size``; each batch commits on its own;
- ``max_seconds`` stops after the current batch, with ``done = False``;
- a row is rewritten with a conditional ``UPDATE`` that matches its old target,
  target key and ``updated_at``, so a row another run (or an editor) changed in
  the meantime is left alone, and running twice changes nothing more;
- a rule is rewritten only when every request it answers ends at the same rule:
  when it applies to all sites (or all languages) and a rule for one site (or
  one language) exists for its target, it is left as it is. It is never
  rewritten into a self redirect or across a rule that drops the query string
  this rule keeps.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field

from django.conf import settings
from django.db import router
from django.utils import timezone

from . import normalise
from .validation import MAX_HOPS

#: Largest ``__in`` list a command sends (under SQLite's old limit of 999 parameters).
#: Keys per ``IN (...)`` list: below MySQL/MariaDB's ``eq_range_index_dive_limit`` (200),
#: so the index is probed whatever the table statistics say.
MAX_IN = 150
#: Largest batch of rules examined at once.
MAX_BATCH = 500
#: Most rule ids one run accepts (the admin action's limit).
MAX_IDS = 1000
_FIELDS = (
    "id",
    "source",
    "site_id",
    "site_scope",
    "language",
    "target",
    "target_key",
    "keep_query",
    "updated_at",
    "status",
)
_REDIRECT_STATUSES = (301, 302, 307, 308)


@dataclass
class FlattenReport:
    examined: int = 0
    changed: int = 0
    loops: list[int] = field(default_factory=list)
    changes: list[tuple[int, str, str]] = field(default_factory=list)
    done: bool = True


@dataclass
class _Row:
    id: int
    source: str
    site_id: int | None
    site_scope: int
    language: str
    target: str
    target_key: str
    keep_query: bool
    updated_at: object
    status: int


def _site_languages() -> list[str]:
    """Every language a request can have: the codes of ``LANGUAGES``, normalised."""
    return sorted({normalise.normalise_language(code) for code, _name in getattr(settings, "LANGUAGES", [])})


def _covers(outer: str, inner: str) -> bool:
    """Every request a rule for language ``inner`` answers is also answered by one for ``outer``."""
    return not outer or outer == inner or inner.split("-", 1)[0] == outer


def _overlaps(a: _Row, b: _Row) -> bool:
    sites = a.site_scope == 0 or b.site_scope == 0 or a.site_scope == b.site_scope
    languages = _covers(a.language, b.language) or _covers(b.language, a.language)
    return sites and languages


def _finer(a: _Row, b: _Row) -> bool:
    """``b`` applies to only part of the requests ``a`` answers (one site or language of many)."""
    site_finer = a.site_scope == 0 and b.site_scope != 0
    language_finer = a.language != b.language and _covers(a.language, b.language)
    return site_finer or language_finer


class _Flattener:
    def __init__(self, *, dry_run: bool, report: FlattenReport):
        from .models import Redirect

        self.model = Redirect
        self.dry_run = dry_run
        self.report = report
        # LANGUAGES, plus every language a stored rule uses (a rule may name one LANGUAGES lacks).
        stored = Redirect.objects.exclude(language="").values_list("language", flat=True).distinct()
        self.languages = sorted(set(_site_languages()) | set(stored))

    # --- next hop -------------------------------------------------------------

    def _rules_for(self, paths: set[str], extra_languages: set[str]) -> dict[str, list[_Row]]:
        """Enabled exact rules for each path, every site and language (``MAX_IN`` keys per query)."""
        extra = extra_languages | {lang.split("-", 1)[0] for lang in extra_languages}
        languages = sorted(set(self.languages) | extra)
        keys = {normalise.match_key(normalise.EXACT, lang, path) for path in paths for lang in ["", *languages]}
        found: dict[str, list[_Row]] = {}
        keys = sorted(keys)
        for start in range(0, len(keys), MAX_IN):
            qs = self.model.objects.filter(match_key__in=keys[start : start + MAX_IN], enabled=True)
            for values in qs.values_list(*_FIELDS):
                row = _Row(*values)
                found.setdefault(row.source, []).append(row)
        return found

    @staticmethod
    def _next(a: _Row, candidates: list[_Row]) -> _Row | None:
        """The one rule every request of ``a`` reaches next, or ``None`` when it differs or there is none."""
        overlapping = [b for b in candidates if b.id != a.id and _overlaps(a, b)]
        if not overlapping or any(_finer(a, b) for b in overlapping):
            return None
        return max(overlapping, key=lambda b: normalise.specificity(b.site_id, b.language, a.site_id, a.language))

    # --- one batch ------------------------------------------------------------

    def _final_targets(self, rows: list[_Row]) -> dict[int, str]:
        """Follow each row's chain hop by hop (one query per hop for the whole batch)."""
        state = {row.id: (row, row.target) for row in rows}
        finals: dict[int, str] = {}
        for _hop in range(MAX_HOPS):
            paths = {normalise.target_path(target) for _row, target in state.values()}
            paths.discard(None)
            if not paths:
                break
            rules = self._rules_for(paths, {row.language for row, _target in state.values() if row.language})
            state = self._advance(state, rules, finals)
        for row_id in state:  # still moving after MAX_HOPS: a loop or an over-long chain
            finals.pop(row_id, None)
            self.report.loops.append(row_id)
        return finals

    def _advance(self, state, rules, finals) -> dict:
        moved = {}
        for row_id, (row, target) in state.items():
            nxt = self._next(row, rules.get(normalise.target_path(target), []))
            usable = nxt is not None and nxt.status in _REDIRECT_STATUSES and (nxt.keep_query or not row.keep_query)
            if not usable:
                continue
            if normalise.target_path(nxt.target) == row.source:
                self.report.loops.append(row.id)
                finals.pop(row_id, None)
                continue
            finals[row_id] = nxt.target
            if normalise.target_path(nxt.target) is not None:
                moved[row_id] = (row, nxt.target)
        return moved

    def apply(self, rows: list[_Row]) -> None:
        finals = self._final_targets(rows)
        now = timezone.now()
        by_id = {row.id: row for row in rows}
        for row_id, new_target in finals.items():
            row = by_id[row_id]
            if new_target == row.target or row_id in self.report.loops:
                continue
            if not self.dry_run:
                updated = self.model.objects.filter(
                    pk=row.id, target=row.target, target_key=row.target_key, updated_at=row.updated_at
                ).update(target=new_target, target_key=normalise.target_key(new_target), updated_at=now)
                if not updated:
                    continue
            self.report.changed += 1
            self.report.changes.append((row.id, row.target, new_target))


def _wanted(row: _Row, match_type: str, enabled: bool, auto_created: bool, auto_only: bool) -> bool:
    if match_type != normalise.EXACT or not enabled or not row.target_key:
        return False
    return row.status in _REDIRECT_STATUSES and (auto_created or not auto_only)


def _batches(model, *, batch_size: int, ids, auto_only: bool):
    """Rules to flatten in pk order. Only the pk is filtered in SQL, so every backend walks the
    primary key instead of sorting an index range per batch; the rest is decided here."""
    extra = ("match_type", "enabled", "auto_created")
    id_chunks = [None] if ids is None else [ids[i : i + MAX_IN] for i in range(0, len(ids), MAX_IN)]
    for chunk in id_chunks:
        last = 0
        while True:
            qs = model.objects.filter(pk__gt=last)
            if chunk is not None:
                qs = qs.filter(pk__in=chunk)
            values = list(qs.order_by("pk").values_list(*_FIELDS, *extra)[:batch_size])
            if not values:
                break
            last = values[-1][0]
            width = len(_FIELDS)
            rows = [_Row(*v[:width]) for v in values]
            rows = [row for row, v in zip(rows, values, strict=True) if _wanted(row, *v[width:], auto_only)]
            yield rows, len(values) == batch_size


def flatten_redirects(
    *,
    batch_size: int = 500,
    max_seconds: float | None = None,
    dry_run: bool = False,
    auto_only: bool = False,
    ids=None,
) -> FlattenReport:
    """Point chained rules at the end of their chain. ``ids`` limits the run to those rules (≤ :data:`MAX_IDS`).

    The cache is invalidated once at the end, also when the run stops early or fails.
    """
    from seo_suite.cache import invalidate_redirects

    from .models import Redirect

    batch_size = max(1, min(int(batch_size), MAX_BATCH))
    if ids is not None:
        ids = sorted(set(ids))
        if len(ids) > MAX_IDS:
            raise ValueError(f"flatten_redirects takes at most {MAX_IDS} ids, got {len(ids)}")
    report = FlattenReport()
    flattener = _Flattener(dry_run=dry_run, report=report)
    started = time.monotonic()
    try:
        for rows, more in _batches(Redirect, batch_size=batch_size, ids=ids, auto_only=auto_only):
            report.examined += len(rows)
            if rows:
                flattener.apply(rows)
            if more and max_seconds is not None and time.monotonic() - started >= max_seconds:
                report.done = False
                break
    finally:
        if report.changed and not dry_run:
            invalidate_redirects(using=router.db_for_write(Redirect))
    return report
