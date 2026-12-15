"""``seo_pin``: write the "before" values of URLs that changed as path or object rules.

Rules (the design page "Adoption snapshot and compare" has the reasoning):

- Only the fields that changed are pinned: title, description, canonical (when it
  moved) and the meta robots value (when ``noindex``/``nofollow`` or another token
  changed; an empty "before" value is pinned as ``index, follow`` so it overrides).
- Only URLs that answered 2xx on both sides. A page that now answers 404 or redirects
  is not fixed by metadata.
- A group that :class:`.report.Summary` reports as one change for a whole URL pattern
  (the same before and after value on 20 or more URLs) is not pinned URL by URL;
  the report says to fix the template or default once. ``--include-patterns`` pins
  them anyway.
- Target: a ``SeoObject`` rule when the snapshot recorded the URL's sitemap object and
  its model is in ``OBJECT_MODELS`` (with an integer key); otherwise a ``SeoPath`` rule
  for the URL's path (URLs with a query string are skipped: path rules match paths).
- A rule a person wrote (``pin_digest`` blank) is never changed. A pinned rule whose
  values no longer match its digest was edited since and is left alone too. An
  unedited pinned rule gets the new values merged into the old ones.
- Writes are batched (``bulk_create``, 500 rows; merges are conditional updates); ``--max-seconds`` is
  checked between batches. Running it again does nothing new (idempotent); two copies
  at once are safe (a unique-constraint collision falls back to row-by-row writes that
  skip rows the other copy created).

Pinned rules work at the path rule's precedence (30) or the object rule's (40). A value
a model mixin or view supplies (40, 50) still wins; comparing again shows those.
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from urllib.parse import unquote, urlsplit

from django.apps import apps
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Q

from ..robots import RobotsDirectives
from .compare import diff_records
from .report import Summary

__all__ = ["PinOptions", "PinResult", "pin_digest", "plan_pins", "remove_pins", "run_pin"]

logger = logging.getLogger("seo_suite")

BATCH = 500
DELETE_CHUNK = 100
VALUE_FIELDS = ("title", "description", "keywords", "robots", "canonical", "og_image", "extra_jsonld")
#: Event field -> rule column.
PINNABLE = {"title": "title", "description": "description", "canonical": "canonical", "robots": "robots"}
MAX_PATH_CHARS = 500
_MAX_LENGTH = {"title": 255, "description": 5000, "robots": 100, "canonical": 500}


def pin_digest(values: dict) -> str:
    """SHA-256 of a rule's metadata values: what ``pin_digest`` stores."""
    data = [values.get(name) or ("" if name != "extra_jsonld" else []) for name in VALUE_FIELDS]
    return hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _row_values(row) -> dict:
    return {name: getattr(row, name) for name in VALUE_FIELDS}


@dataclass
class PinOptions:
    apply: bool = False
    include_patterns: bool = False
    site_id: int | None = None
    language: str = ""
    max_seconds: float | None = None


@dataclass
class PinResult:
    created: int = 0
    updated: int = 0
    unchanged: int = 0
    kept_person: int = 0
    kept_edited: int = 0
    skipped: dict[str, int] = field(default_factory=dict)
    pattern_groups: int = 0
    done: bool = True
    applied: bool = False

    def skip(self, reason: str) -> None:
        self.skipped[reason] = self.skipped.get(reason, 0) + 1


@dataclass(frozen=True)
class Pin:
    """One rule to write: ``kind`` ``"path"`` (key: the path) or ``"object"`` (key: ``(content type, id)``)."""

    kind: str
    key: object
    values: dict


# -- planning ----------------------------------------------------------------------------------
def _clean(column: str, value) -> str | None:
    text = "".join(ch for ch in str(value or "") if ch.isprintable())
    if len(text) > _MAX_LENGTH[column]:
        return None
    if column == "robots":
        text = text or "index, follow"
        try:
            RobotsDirectives.parse(text).validate()
        except ValidationError:
            return None
        return RobotsDirectives.parse(text).serialise(compact=True)
    if column == "canonical" and urlsplit(text).scheme not in ("http", "https"):
        return None
    return text


def _canonical(before: dict, result: PinResult) -> str | None:
    """The canonical the page had, as written, when it is safe to pin; ``None`` (counted) otherwise.

    A page without a canonical tag before cannot be pinned (an empty rule means "no opinion"), and
    a canonical naming another host than the page's own is not taken from an imported file.
    """
    value = before.get("canonical_raw")
    if not value:
        result.skip("no canonical tag before")
        return None
    page_host = (urlsplit(str(before.get("url") or "")).hostname or "").lower()
    try:
        host = (urlsplit(value).hostname or "").lower()
    except ValueError:
        host = ""
    if not host or (page_host and host != page_host):
        result.skip("canonical on another host")
        return None
    return value


def _values(before: dict, fields: set[str], result: PinResult) -> dict:
    values = {}
    for name in fields:
        column = PINNABLE[name]
        if column == "canonical":
            source = _canonical(before, result)
            if source is None:
                continue
        elif column == "robots" and isinstance(before.get("effective_robots"), dict):
            source = before["effective_robots"].get("*", "")  # meta robots and X-Robots-Tag together
        else:
            source = before.get(column)
        cleaned = _clean(column, source)
        if cleaned is None:
            result.skip(f"{column} value not storable")
        elif cleaned or column == "robots":
            values[column] = cleaned
    return values


def _object_target(before: dict, after: dict):
    label = after.get("object")  # the site's own snapshot, never an imported "before" file
    if not label or not apps.is_installed("seo_suite.contrib.seoobject"):
        return None
    from ..cache import is_allowlisted

    model_label, _sep, pk = str(label).partition(":")
    if not pk.isdigit() or not is_allowlisted(model_label):
        return None
    try:
        apps.get_model(model_label)
    except (LookupError, ValueError):
        return None
    return model_label.lower(), int(pk)


@dataclass
class PinPlan:
    """What :func:`plan_pins` needs besides the records: the run's options and pattern-level groups."""

    options: PinOptions
    result: PinResult
    uniform: set = field(default_factory=set)


def _both_ok(before: dict, after: dict) -> bool:
    statuses = (before.get("status", 200), after.get("status", 200))
    return all(isinstance(s, int) and 200 <= s < 300 for s in statuses)


def _pin_fields(events, plan: PinPlan) -> set[str]:
    fields = set()
    for event in events:
        name = event.field
        if name not in PINNABLE or (name == "canonical" and event.kind != "moved"):
            continue
        if (name, event.kind, event.pattern) in plan.uniform and not plan.options.include_patterns:
            plan.result.pattern_groups += 1
            continue
        fields.add(name)
    return fields


def _path_target(before: dict, after: dict, result: PinResult) -> str | None:
    parts = urlsplit(after.get("url") or before.get("url") or "")
    if parts.query:
        result.skip("URL has a query string")
    elif not apps.is_installed("seo_suite.contrib.seopath"):
        result.skip("seo_suite.contrib.seopath is not installed")
    else:
        path = unquote(parts.path or "/")
        if len(path) <= MAX_PATH_CHARS and path.isprintable():
            return path
        result.skip("path too long or not printable")
    return None


def plan_pins(before: dict, after: dict, events, plan: PinPlan) -> Pin | None:
    """The :class:`Pin` for one URL's events, or ``None``."""
    fields = _pin_fields(events, plan) if _both_ok(before, after) else set()
    values = _values(before, fields, plan.result) if fields else {}
    if not values:
        return None
    target = _object_target(before, after)
    if target is not None:
        return Pin("object", target, values)
    path = _path_target(before, after, plan.result)
    return Pin("path", path, values) if path is not None else None


# -- writing -----------------------------------------------------------------------------------
class _Writer:
    def __init__(self, options: PinOptions, result: PinResult):
        from ..site_scope import site_scope

        self.options = options
        self.result = result
        self.scope = site_scope(options.site_id)
        self._content_types: dict[str, object] = {}

    def model(self, kind: str):
        label = "seo_suite_seopath.SeoPath" if kind == "path" else "seo_suite_seoobject.SeoObject"
        return apps.get_model(label)

    def content_type(self, label: str):
        if label not in self._content_types:
            from django.contrib.contenttypes.models import ContentType

            app_label, model = label.split(".", 1)
            self._content_types[label] = ContentType.objects.get_by_natural_key(app_label, model)
        return self._content_types[label]

    def _rows(self, kind: str, pins: list[Pin], rows):
        """``(key, row)`` of the rows among ``rows`` that belong to one of ``pins``."""
        if kind == "path":
            for row in rows.filter(path__in=[p.key for p in pins]):
                yield row.path, row
            return
        for label in {p.key[0] for p in pins}:
            ids = [p.key[1] for p in pins if p.key[0] == label]
            for row in rows.filter(content_type=self.content_type(label), object_id__in=ids):
                yield (label, row.object_id), row

    def _existing(self, kind: str, pins: list[Pin]) -> dict:
        scoped = self.model(kind).objects.filter(site_scope=self.scope, language=self.options.language)
        return dict(self._rows(kind, pins, scoped))

    def _covered_by_person(self, kind: str, pins: list[Pin]) -> set:
        """Keys a person's rule for all sites or all languages already covers.

        A pinned rule for one site or language would outrank it, so seo_pin leaves those URLs alone.
        """
        from ..site_scope import ALL_SITES_SCOPE

        scopes = {self.scope, ALL_SITES_SCOPE}
        languages = {self.options.language, ""}
        if len(scopes) == 1 and len(languages) == 1:
            return set()
        broader = (
            self.model(kind)
            .objects.filter(site_scope__in=scopes, language__in=languages, pin_digest="")
            .exclude(site_scope=self.scope, language=self.options.language)
        )
        return {key for key, _row in self._rows(kind, pins, broader)}

    def _new_row(self, kind: str, pin: Pin):
        model = self.model(kind)
        keys = {"path": pin.key} if kind == "path" else {
            "content_type": self.content_type(pin.key[0]), "object_id": pin.key[1]
        }  # fmt: skip
        row = model(site_id=self.options.site_id, language=self.options.language, **keys, **pin.values)
        row.pin_digest = pin_digest(_row_values(row))
        return row

    def _decide(self, row, pin: Pin, updates: list) -> None:
        if not row.pin_digest:
            self.result.kept_person += 1
        elif row.pin_digest != pin_digest(_row_values(row)):
            self.result.kept_edited += 1
        elif all(getattr(row, k) == v for k, v in pin.values.items()):
            self.result.unchanged += 1
        else:
            read_digest = row.pin_digest
            for name, value in pin.values.items():
                setattr(row, name, value)
            row.pin_digest = pin_digest(_row_values(row))
            updates.append((row, read_digest))

    def write(self, kind: str, pins: list[Pin]) -> None:
        existing = self._existing(kind, pins)
        covered = self._covered_by_person(kind, pins)
        new, updates = [], []
        for pin in pins:
            row = existing.get(pin.key)
            if row is None and pin.key in covered:
                self.result.kept_person += 1
            elif row is None:
                new.append(self._new_row(kind, pin))
            else:
                self._decide(row, pin, updates)
        if not self.options.apply:
            self.result.created += len(new)
            self.result.updated += len(updates)
            return
        self._create(kind, new)
        self._update(kind, updates)

    def _exists(self, kind: str, row) -> bool:
        """Whether a rule for ``row``'s key, site scope and language exists (written by another copy)."""
        rows = self.model(kind).objects.filter(site_scope=self.scope, language=self.options.language)
        if kind == "path":
            return rows.filter(path=row.path).exists()
        return rows.filter(content_type=row.content_type, object_id=row.object_id).exists()

    def _update(self, kind: str, updates: list) -> None:
        """Merge new values into unedited pins, each only if nobody changed it since it was read."""
        manager = self.model(kind).objects
        for row, read_digest in updates:
            values = {column: getattr(row, column) for column in PINNABLE.values()}
            if manager.filter(pk=row.pk, pin_digest=read_digest).update(**values, pin_digest=row.pin_digest):
                self.result.updated += 1
            else:
                self.result.kept_edited += 1

    def _create(self, kind: str, rows: list) -> None:
        if not rows:
            return
        model = self.model(kind)
        try:
            with transaction.atomic(using=model.objects.db):
                model.objects.bulk_create(rows, batch_size=BATCH)
            self.result.created += len(rows)
        except IntegrityError:  # another copy created some of them: row by row, skipping those
            for row in rows:
                try:
                    with transaction.atomic(using=model.objects.db):
                        row.save(force_insert=True)
                    self.result.created += 1
                except IntegrityError:
                    if not self._exists(kind, row):  # not a collision with the other copy: a real error
                        raise
                    self.result.unchanged += 1


def _uniform_groups(sides, ctx) -> set:
    """First pass: the ``(field, pattern)`` groups that changed the same way for a whole pattern."""
    summary = Summary()
    for before, after in sides.pairs():
        if before is not None and after is not None:
            summary.add(diff_records(before, after, ctx))
    return summary.uniform_groups()


def _pins(sides, ctx, plan: PinPlan) -> Iterator[Pin]:
    for before, after in sides.pairs():
        if before is None or after is None:
            continue
        events = diff_records(before, after, ctx)
        pin = plan_pins(before, after, events, plan) if events else None
        if pin is not None:
            yield pin


def run_pin(sides, options: PinOptions, pattern_of=None) -> PinResult:
    """Two passes over the sorted sides: find pattern-level groups, then write rules in batches."""
    result = PinResult(applied=options.apply)
    ctx = sides.context(pattern_of)
    plan = PinPlan(options, result, _uniform_groups(sides, ctx))
    writer = _Writer(options, result)
    started = time.monotonic()
    batches: dict[str, list[Pin]] = {"path": [], "object": []}
    for pin in _pins(sides, ctx, plan):
        batch = batches[pin.kind]
        batch.append(pin)
        if len(batch) < BATCH:
            continue
        writer.write(pin.kind, _unique(batch))
        batch.clear()
        if options.max_seconds is not None and time.monotonic() - started >= options.max_seconds:
            result.done = False
            return result
    for kind, pins in batches.items():
        if pins:
            writer.write(kind, _unique(pins))
    return result


def _unique(pins: list[Pin]) -> list[Pin]:
    """One pin per key within a batch (the last wins)."""
    return list({pin.key: pin for pin in pins}.values())


def _delete_unchanged(model, rows: list) -> int:
    """Delete ``rows`` that still hold the digest read: a rule saved in the admin meanwhile stays."""
    deleted = 0
    for start in range(0, len(rows), DELETE_CHUNK):  # short OR chains: SQLite's expression depth
        condition = Q()
        for row in rows[start : start + DELETE_CHUNK]:
            condition |= Q(pk=row.pk, pin_digest=row.pin_digest)
        deleted += model.objects.filter(condition).delete()[1].get(model._meta.label, 0)
    return deleted


def remove_pins(options: PinOptions) -> tuple[int, int]:
    """Delete unedited pinned rules of the site scope and language: ``(deleted, kept as edited)``."""
    from ..site_scope import site_scope

    deleted = kept = 0
    for label in ("seo_suite_seopath.SeoPath", "seo_suite_seoobject.SeoObject"):
        app_label = label.split(".", 1)[0]
        if not any(config.label == app_label for config in apps.get_app_configs()):
            continue
        model = apps.get_model(label)
        scoped = model.objects.filter(site_scope=site_scope(options.site_id), language=options.language)
        last = 0
        while True:
            rows = list(scoped.exclude(pin_digest="").filter(pk__gt=last).order_by("pk")[:BATCH])
            if not rows:
                break
            last = rows[-1].pk
            ours = [row for row in rows if row.pin_digest == pin_digest(_row_values(row))]
            kept += len(rows) - len(ours)
            deleted += _delete_unchanged(model, ours) if options.apply else len(ours)
    return deleted, kept
