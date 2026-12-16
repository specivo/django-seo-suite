"""Admin validation of ``extra_jsonld`` (the ``SeoPath`` and ``SeoObject`` admins use it).

:class:`JsonLdAdminMixin` checks the value with :func:`seo_suite.schema.validate_jsonld`
when the form is cleaned. Each list item is one ``<script>`` block on the page.

- Structural problems (``jsonld.syntax``, ``.shape``, ``.type``, ``.url``, ``.too_deep``,
  an item entered as a JSON string) in an item that is new or changed block the save
  with a field error.
- Everything else at warning or error (a missing required property, which a profile on
  the same page may supply; ``@context``; ``jsonld.retired``), and structural problems
  in items saved before, is shown as a warning message after the save. Empty items are
  skipped, as the page skips them.
- Valid data, or a form that is not about JSON-LD at all, saves exactly as before.

Messages quote user data; the admin templates escape them.
"""

from __future__ import annotations

import logging

from django import forms
from django.contrib import messages
from django.utils.translation import gettext as _

__all__ = ["BLOCKING", "JsonLdAdminMixin", "JsonLdFormMixin", "jsonld_problems"]

#: Rule ids that block saving a changed value.
BLOCKING = frozenset({"jsonld.syntax", "jsonld.shape", "jsonld.type", "jsonld.url", "jsonld.too_deep"})
#: Problems listed per message; the rest are counted.
MAX_LISTED = 10
FIELD = "extra_jsonld"
logger = logging.getLogger("seo_suite")


def jsonld_problems(value, stored=None) -> tuple[list[str], list[str]]:
    """``(blocking, warnings)``: lines describing the problems of an ``extra_jsonld`` value.

    Only items that are not in ``stored`` (the saved value) can block: an old problem
    in an untouched item never stops an edit. Empty items are skipped, as the page does.
    """
    if value in (None, "", []):
        return [], []
    if not isinstance(value, list):
        return [_("Structured data must be a list of JSON-LD objects (one per script block).")], []
    old = stored if isinstance(stored, list) else []
    new = {index for index, item in enumerate(value) if item not in old}
    blocking: list[str] = []
    warnings: list[str] = []
    for index, line, structural in _item_problems(value):
        (blocking if structural and index in new else warnings).append(line)
    return blocking, warnings


def _item_problems(value: list):
    """``(item index, line, structural)`` for each problem at warning or error."""
    from ..schema.validation import validate_blocks

    numbers, blocks = [], []
    for index, item in enumerate(value):
        if not item:
            continue
        if isinstance(item, str):  # json.dumps would write it as a JSON string literal
            yield (
                index,
                _("Item %(number)s: enter the JSON-LD object itself, not JSON text in quotes.") % {"number": index + 1},
                True,
            )
            continue
        numbers.append(index)
        blocks.append(item)
    for finding in validate_blocks(blocks):
        if finding.severity == "info":
            continue
        index = numbers[finding.detail.get("block", 0)] if isinstance(finding.detail, dict) else 0
        line = _("Item %(number)s, %(path)s: %(message)s (%(rule)s)") % {
            "number": index + 1, "path": finding.path, "message": finding.message, "rule": finding.rule_id,
        }  # fmt: skip
        yield index, line, finding.rule_id in BLOCKING


def _summary(lines: list[str]) -> list[str]:
    if len(lines) <= MAX_LISTED:
        return lines
    more = _("… and %(count)s more.") % {"count": len(lines) - MAX_LISTED}
    return [*lines[:MAX_LISTED], more]


class JsonLdFormMixin:
    """A ``ModelForm`` mixin: validates ``extra_jsonld``; non-blocking problems go to ``jsonld_warnings``."""

    def clean_extra_jsonld(self):
        parent = getattr(super(), "clean_extra_jsonld", None)  # a project form's own cleaning runs first
        value = parent() if callable(parent) else self.cleaned_data.get(FIELD)
        self.jsonld_warnings: list[str] = []
        stored = getattr(getattr(self, "instance", None), FIELD, None)
        try:
            blocking, warnings = jsonld_problems(value, stored)
        except Exception:  # noqa: BLE001 - a validator bug must not stop an admin from saving
            logger.exception("seo_suite: validating extra_jsonld failed")
            return value
        if blocking:
            raise forms.ValidationError(_summary(blocking), code="jsonld")
        self.jsonld_warnings = _summary(warnings)
        return value


class JsonLdAdminMixin:
    """A ``ModelAdmin`` mixin: its form validates ``extra_jsonld``; warnings show after the save."""

    def get_form(self, request, obj=None, change=False, **kwargs):
        form = super().get_form(request, obj, change=change, **kwargs)
        if FIELD not in getattr(form, "base_fields", {}) or issubclass(form, JsonLdFormMixin):
            return form
        return type(form.__name__, (JsonLdFormMixin, form), {"__module__": form.__module__})

    def save_model(self, request, obj, form, change):
        super().save_model(request, obj, form, change)
        lines = getattr(form, "jsonld_warnings", None)
        if lines:
            messages.warning(request, _("Saved, but the structured data has problems:") + " " + " ".join(lines))
