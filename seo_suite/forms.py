"""Form fields: ``RobotsDirectivesField``, a structured editor for a robots value.

The field edits one robots ``CharField`` with separate controls and cleans to
the compact serialised string (``"noindex,max-snippet:50"``), the form stored in
the column. All controls left blank or on "inherit" give ``""``, which the
providers read as "no opinion". Plain HTML, no JavaScript.

The contrib admins (``SeoPath``, ``SeoObject``) use it for their ``robots``
column. For a model with ``SeoModelFieldsMixin``, use it in your admin::

    class ArticleAdmin(admin.ModelAdmin):
        def formfield_for_dbfield(self, db_field, request, **kwargs):
            if db_field.name == "seo_robots":
                return RobotsDirectivesField.for_db_field(db_field, **kwargs)
            return super().formfield_for_dbfield(db_field, request, **kwargs)
"""

from __future__ import annotations

from datetime import datetime
from datetime import timezone as dt_timezone
from typing import Any

from django import forms
from django.core.exceptions import ValidationError
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.utils.text import capfirst, format_lazy
from django.utils.translation import gettext_lazy as _

from .robots import _FLAGS, _IMAGE_PREVIEW_VALUES, _INEFFECTIVE, _MODELLED, RobotsDirectives

_TRISTATE = {"": None, "1": True, "0": False}
_INDEX_CHOICES = (("", _("Inherit")), ("1", "index"), ("0", "noindex"))
_FOLLOW_CHOICES = (("", _("Inherit")), ("1", "follow"), ("0", "nofollow"))
_IMAGE_CHOICES = (("", _("Not set")), *((value, value) for value in _IMAGE_PREVIEW_VALUES))
_DATETIME_FORMAT = "%Y-%m-%dT%H:%M:%S"


class RobotsDirectivesWidget(forms.MultiWidget):
    """One labelled control per directive (rendered by ``seo_suite/forms/robots_directives.html``)."""

    template_name = "seo_suite/forms/robots_directives.html"

    #: Label of each sub-widget, in order.
    labels = (
        _("Indexing"),
        _("Links"),
        "nosnippet",
        "noimageindex",
        "notranslate",
        _("indexifembedded (only matters together with noindex)"),
        _("Max snippet (characters; -1 no limit, 0 no snippet)"),
        _("Max image preview"),
        _("Max video preview (seconds; -1 no limit, 0 static image)"),
        _("Unavailable after (UTC)"),
        _("Other directives (comma-separated)"),
    )

    def __init__(self, attrs=None):
        number = {"min": "-1", "step": "1"}
        widgets = (
            forms.Select(choices=_INDEX_CHOICES),
            forms.Select(choices=_FOLLOW_CHOICES),
            *(forms.CheckboxInput() for _flag in _FLAGS),
            forms.NumberInput(attrs=number),
            forms.Select(choices=_IMAGE_CHOICES),
            forms.NumberInput(attrs=number),
            forms.DateTimeInput(attrs={"type": "datetime-local", "step": "1"}, format=_DATETIME_FORMAT),
            forms.TextInput(attrs={"size": "40"}),
        )
        super().__init__(widgets, attrs)

    def decompress(self, value: Any) -> list[Any]:
        directives = RobotsDirectives.from_value(value or None)
        when = directives.unavailable_after
        if when is not None:
            when = when.replace(tzinfo=None, microsecond=0)  # stored in UTC; the control is in UTC
        return [
            _tristate_value(directives.index),
            _tristate_value(directives.follow),
            *(getattr(directives, flag) for flag in _FLAGS),
            directives.max_snippet,
            directives.max_image_preview or "",
            directives.max_video_preview,
            when,
            ", ".join(directives.extras),
        ]

    #: Accessible name of the group of controls (set by the field to its label).
    group_label: Any = ""

    def get_context(self, name, value, attrs):
        context = super().get_context(name, value, attrs)
        context["widget"]["group_label"] = self.group_label
        for subwidget, label in zip(context["widget"]["subwidgets"], self.labels, strict=True):
            subwidget["label"] = label
        return context


class _UtcDateTimeField(forms.DateTimeField):
    """A date-time read as UTC, whatever ``TIME_ZONE`` and ``USE_TZ`` say (no ambiguous local hours)."""

    def to_python(self, value):
        if value in self.empty_values:
            return None
        if isinstance(value, datetime):
            result = value
        else:
            try:
                result = parse_datetime(str(value).strip())
            except ValueError:
                result = None
            if result is None:
                result = forms.BaseTemporalField.to_python(self, value)  # the input formats, naive
        if timezone.is_aware(result):
            return result.astimezone(dt_timezone.utc)
        return result.replace(tzinfo=dt_timezone.utc)

    def prepare_value(self, value):
        return value  # shown as stored (UTC), never converted to the current time zone


def _tristate_value(value: bool | None) -> str:
    return "" if value is None else ("1" if value else "0")


class RobotsDirectivesField(forms.MultiValueField):
    """A robots value edited with one control per directive; cleans to the compact string.

    Unknown directives in "Other directives" are refused; ineffective ones such
    as ``noarchive`` (no effect in Google, still read by Bing) are accepted.
    A result longer than ``max_length`` is refused.
    """

    widget = RobotsDirectivesWidget
    default_error_messages = {
        "unknown": _("Unknown robots directive(s): %(tokens)s."),
        "own_control": _("Use the matching control instead of “Other directives” for: %(tokens)s."),
        "no_value": _("These directives take no value: %(tokens)s."),
        "max_length": _("The robots value “%(value)s” is %(length)d characters long; the limit is %(max_length)d."),
    }

    def __init__(self, *, max_length: int | None = 100, **kwargs):
        self.max_length = max_length
        fields = (
            forms.TypedChoiceField(choices=_INDEX_CHOICES, coerce=_TRISTATE.get, empty_value=None, required=False),
            forms.TypedChoiceField(choices=_FOLLOW_CHOICES, coerce=_TRISTATE.get, empty_value=None, required=False),
            *(forms.BooleanField(required=False) for _flag in _FLAGS),
            forms.IntegerField(min_value=-1, required=False),
            forms.ChoiceField(choices=_IMAGE_CHOICES, required=False),
            forms.IntegerField(min_value=-1, required=False),
            _UtcDateTimeField(required=False, input_formats=[_DATETIME_FORMAT, "%Y-%m-%dT%H:%M"]),
            forms.CharField(required=False),
        )
        kwargs.setdefault("required", False)
        kwargs.setdefault(
            "help_text",
            format_lazy(
                _(
                    "Leave everything on “Inherit” or blank to use the value of a lower layer. "
                    "Accepted with no effect in Google: {ineffective}."
                ),
                ineffective=", ".join(sorted(_INEFFECTIVE)),
            ),
        )
        super().__init__(fields, require_all_fields=False, **kwargs)
        self.widget.group_label = self.label or ""

    @classmethod
    def for_db_field(cls, db_field, **kwargs) -> RobotsDirectivesField:
        """The field for a model ``CharField`` (label, ``max_length`` and ``required`` taken from it)."""
        kwargs.setdefault("label", capfirst(db_field.verbose_name))
        kwargs.setdefault("required", not db_field.blank)
        if db_field.help_text:
            kwargs.setdefault("help_text", db_field.help_text)
        kwargs.pop("widget", None)  # the admin passes its own text widget
        return cls(max_length=db_field.max_length, **kwargs)

    def compress(self, data_list: list[Any]) -> str:
        if not data_list:
            return self._required_or_empty()
        index, follow, *flags, max_snippet, image, max_video, when, other = data_list
        extras = RobotsDirectives.parse(other or "")
        self._check_other(extras)
        directives = extras | RobotsDirectives(
            index=index,
            follow=follow,
            **dict(zip(_FLAGS, (bool(flag) for flag in flags), strict=True)),
            max_snippet=max_snippet,
            max_image_preview=image or None,
            max_video_preview=max_video,
            unavailable_after=when.replace(microsecond=0) if isinstance(when, datetime) else None,
        )
        self._check(directives)
        return directives.serialise(compact=True) or self._required_or_empty()

    def _check_other(self, extras: RobotsDirectives) -> None:
        """"Other directives" may hold only directives that have no control of their own."""
        own = [token for token in extras.tokens() if token.partition(":")[0] in _MODELLED]
        valued = [token for token in extras.ineffective if ":" in token]
        valued += [token for token in extras.extras if ":" in token and token.partition(":")[0] in _INEFFECTIVE]
        if own:
            raise ValidationError(
                self.error_messages["own_control"], code="own_control", params={"tokens": ", ".join(own)}
            )
        if valued:
            raise ValidationError(
                self.error_messages["no_value"], code="no_value", params={"tokens": ", ".join(valued)}
            )

    def _required_or_empty(self) -> str:
        if self.required:
            raise ValidationError(self.error_messages["required"], code="required")
        return ""

    def _check(self, directives: RobotsDirectives) -> None:
        directives.validate()
        if directives.unknown:
            raise ValidationError(
                self.error_messages["unknown"], code="unknown", params={"tokens": ", ".join(directives.unknown)}
            )
        value = directives.serialise(compact=True)
        if self.max_length is not None and len(value) > self.max_length:
            raise ValidationError(
                self.error_messages["max_length"],
                code="max_length",
                params={"value": value, "length": len(value), "max_length": self.max_length},
            )

