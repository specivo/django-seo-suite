"""Preference definitions: key, kind, settings default, validation, label and permission.

A definition says what a preference is; :mod:`seo_suite.preferences.store` says
what its value currently is. Features and extensions register definitions once
(at import time or in ``AppConfig.ready``) and read values with
:func:`seo_suite.preferences.get`.
"""

from __future__ import annotations

import math
import re
import threading
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

from django.core.exceptions import ValidationError
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _

#: The kinds a preference can have.
KINDS = ("int", "float", "bool", "choice", "text")

#: Registry keys: upper-case ASCII, as in ``SEO_SUITE``.
KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")

#: Longest JSON text stored for one value.
MAX_JSON_LENGTH = 2000


@dataclass(frozen=True)
class PreferenceDefinition:
    """What a preference is.

    ``default`` is a callable returning the ``SEO_SUITE`` settings value (read on
    every call, so ``override_settings`` and settings reloads apply), or a plain
    value. ``permission`` (``"app_label.codename"``) is needed in addition to
    ``seo_suite.change_preference`` to change this key. ``per_site``: rows for a
    single site may exist and win over the all-sites row for that site.
    ``choices`` is a tuple of ``(value, label)`` or a callable returning one (read on
    every use, for choices that depend on code loaded later, such as sitemap classes).
    """

    key: str
    kind: str
    default: Any
    label: Any = ""
    help_text: Any = ""
    section: Any = ""
    choices: tuple[tuple[Any, Any], ...] | Callable[[], tuple[tuple[Any, Any], ...]] = ()
    min_value: float | None = None
    max_value: float | None = None
    max_length: int | None = None
    pattern: str | None = None
    permission: str | None = None
    per_site: bool = False
    validators: tuple[Callable[[Any], None], ...] = field(default=())

    def __post_init__(self):
        if not isinstance(self.key, str) or not KEY_RE.match(self.key):
            raise ValueError(f"preference key {self.key!r} must match {KEY_RE.pattern}")
        if self.kind not in KINDS:
            raise ValueError(f"preference {self.key}: kind must be one of {', '.join(KINDS)}")
        if self.kind == "choice" and not callable(self.choices) and not self.choices:
            raise ValueError(f"preference {self.key}: a choice preference needs choices")

    # -- values -------------------------------------------------------------------------------------
    def settings_value(self) -> Any:
        """The value ``SEO_SUITE`` gives (the value used when nothing is saved or the key is locked)."""
        return self.default() if callable(self.default) else self.default

    def validate(self, value: Any) -> Any:
        """``value`` checked for this kind and its bounds; raises ``ValidationError``."""
        value = _KIND_CHECKS[self.kind](self, value)
        for validator in self.validators:
            validator(value)
        return value

    def choice_list(self) -> tuple[tuple[Any, Any], ...]:
        """``(value, label)`` pairs; a callable ``choices`` is called each time."""
        return tuple(self.choices()) if callable(self.choices) else tuple(self.choices)

    def choice_values(self) -> list[Any]:
        return [choice for choice, _label in self.choice_list()]


def _check_int(definition: PreferenceDefinition, value: Any) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        raise ValidationError(_("Enter a whole number."), code="invalid")
    _check_bounds(definition, value)
    return value


def _check_float(definition: PreferenceDefinition, value: Any) -> float:
    if not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value):
        raise ValidationError(_("Enter a number."), code="invalid")
    _check_bounds(definition, value)
    return float(value)


def _check_bounds(definition: PreferenceDefinition, value: float) -> None:
    low, high = definition.min_value, definition.max_value
    if low is not None and value < low:
        raise ValidationError(gettext("Enter a value of at least %(min)s.") % {"min": low}, code="min_value")
    if high is not None and value > high:
        raise ValidationError(gettext("Enter a value of at most %(max)s.") % {"max": high}, code="max_value")


def _check_bool(definition: PreferenceDefinition, value: Any) -> bool:
    if not isinstance(value, bool):
        raise ValidationError(_("Enter True or False."), code="invalid")
    return value


def _check_choice(definition: PreferenceDefinition, value: Any) -> Any:
    allowed = definition.choice_values()
    if isinstance(value, bool) or value not in allowed:
        raise ValidationError(_("Select one of the available choices."), code="invalid_choice")
    return value


def _check_text(definition: PreferenceDefinition, value: Any) -> str:
    if not isinstance(value, str):
        raise ValidationError(_("Enter text."), code="invalid")
    limit = definition.max_length if definition.max_length is not None else MAX_JSON_LENGTH // 2
    if len(value) > limit:
        raise ValidationError(gettext("Enter at most %(max)s characters.") % {"max": limit}, code="max_length")
    if "\x00" in value:
        raise ValidationError(_("Null characters are not allowed."), code="null_characters_not_allowed")
    if definition.pattern is not None and value and not re.fullmatch(definition.pattern, value):
        raise ValidationError(_("Enter a valid value."), code="invalid")
    return value


_KIND_CHECKS: dict[str, Callable[[PreferenceDefinition, Any], Any]] = {
    "int": _check_int,
    "float": _check_float,
    "bool": _check_bool,
    "choice": _check_choice,
    "text": _check_text,
}


class PreferenceRegistry:
    """Definitions by key, in registration order."""

    def __init__(self):
        self._definitions: dict[str, PreferenceDefinition] = {}
        self._lock = threading.Lock()

    def register(self, definition: PreferenceDefinition, *, replace: bool = False) -> PreferenceDefinition:
        """Add ``definition``; a second definition for the same key raises unless ``replace``."""
        if not isinstance(definition, PreferenceDefinition):
            raise TypeError("register() takes a PreferenceDefinition")
        with self._lock:
            if definition.key in self._definitions and not replace:
                if self._definitions[definition.key] == definition:
                    return definition  # importing a module twice is harmless
                raise ValueError(f"preference {definition.key} is already registered")
            self._definitions[definition.key] = definition
        return definition

    def unregister(self, key: str) -> None:
        with self._lock:
            self._definitions.pop(key, None)

    def get(self, key: str) -> PreferenceDefinition:
        """The definition of ``key``; ``KeyError`` for an unregistered key."""
        return self._definitions[key]

    def __contains__(self, key: object) -> bool:
        return key in self._definitions

    def all(self) -> list[PreferenceDefinition]:
        return list(self._definitions.values())

    def keys(self) -> Iterable[str]:
        return list(self._definitions)


preference_registry = PreferenceRegistry()


def register(definition: PreferenceDefinition, *, replace: bool = False) -> PreferenceDefinition:
    """Register ``definition`` in :data:`preference_registry`."""
    return preference_registry.register(definition, replace=replace)
