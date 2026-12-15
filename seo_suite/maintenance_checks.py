"""System checks for purging tables that grow: ``E010``, ``E011``, ``W010``, ``W011``.

Registered with the other checks through ``seo_suite.checks.ALL_CHECKS``; the
ID table is in that module's docstring.
"""

from __future__ import annotations

from typing import Any

from django.core import checks


def _raw(key: str) -> Any:
    from .checks import _raw as raw

    return raw(key)


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _is_whole(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


# key -> (test of a usable value, what it should be)
_PURGE_SETTINGS = {
    "PURGE_BATCH_SIZE": (lambda v: v is None or (_is_whole(v) and v > 0), "a positive integer or None"),
    "PURGE_SLEEP": (lambda v: v is None or (_is_number(v) and v >= 0), "seconds (0 or more) or None"),
    "PURGE_ADMIN_MAX_SECONDS": (lambda v: _is_number(v) and v > 0, "seconds, more than 0"),
}


def check_purge_settings(app_configs=None, **kwargs) -> list[checks.CheckMessage]:
    """E010: the purge settings must be in range, or a purge fails only when it runs."""
    messages: list[checks.CheckMessage] = []
    for key, (usable, expected) in _PURGE_SETTINGS.items():
        value = _raw(key)
        if not usable(value):
            messages.append(
                checks.Error(
                    f"SEO_SUITE[{key!r}] = {value!r} is not usable: it must be {expected}.",
                    hint="Fix the value or remove the key to use the default.",
                    id="seo_suite.E010",
                )
            )
    return messages


def _purge_target_problems(target) -> tuple[list[str], bool]:
    """Problems of one target, and whether it keeps rows bounded (retention or row cap)."""
    from django.db import models

    problems: list[str] = []
    bounded = False
    for label, getter in (("retention", target.retention_days), ("row cap", target.row_cap_value)):
        try:
            value = getter()
        except Exception as exc:  # noqa: BLE001 - a broken setting becomes a message
            problems.append(f"its {label} cannot be read ({type(exc).__name__}: {exc})")
            continue
        if value is not None and not (_is_whole(value) and value >= 0):
            problems.append(f"its {label} is {value!r}, not a whole number of 0 or more")
        elif value:
            bounded = True
    try:
        model = target.model
        if target.age_field and not isinstance(model._meta.get_field(target.age_field), models.DateField):
            problems.append(f"its age field {target.age_field!r} is not a date or datetime field")
    except Exception as exc:  # noqa: BLE001
        problems.append(f"its table or age field cannot be loaded ({type(exc).__name__}: {exc})")
    return problems, bounded


def _age_field_indexed(target) -> bool:
    """Whether the age field leads an index: the purge finds old rows through it."""
    meta = target.model._meta
    field = meta.get_field(target.age_field)
    if field.db_index or field.unique:
        return True
    return any(index.fields and index.fields[0].lstrip("-") == target.age_field for index in meta.indexes)


def check_purge_targets(app_configs=None, **kwargs) -> list[checks.CheckMessage]:
    """E011 / W010 / W011: every registered purge target is usable, bounded and finds old rows by an index."""
    from .maintenance import purge_registry

    messages: list[checks.CheckMessage] = []
    for target in purge_registry.get_all():
        problems, bounded = _purge_target_problems(target)
        for problem in problems:
            messages.append(
                checks.Error(
                    f"Purge target {target.name!r}: {problem}.",
                    hint="seo_purge cannot purge it until this is fixed.",
                    id="seo_suite.E011",
                )
            )
        if not problems and target.age_field and not _age_field_indexed(target):
            messages.append(
                checks.Warning(
                    f"Purge target {target.name!r}: its age field {target.age_field!r} has no index, so every "
                    "purge by age reads the rows the retention keeps.",
                    hint="Add db_index=True to the field (in the table's first migration, before it grows).",
                    id="seo_suite.W011",
                )
            )
        if not problems and not bounded:
            messages.append(
                checks.Warning(
                    f"Purge target {target.name!r} has neither a retention period nor a row cap, "
                    "so its table can grow without limit.",
                    hint="Set its retention setting (days) or its row cap, or run seo_purge yourself.",
                    id="seo_suite.W010",
                )
            )
    return messages
