"""The "SEO Suite preferences" admin page: one form over every registered preference.

The model's changelist is replaced by the form. A value is saved only when it
differs from the value the scope would otherwise get (settings, or the all-sites
row for a site); a saved value has a "back to the settings value" box. Locked keys
and keys whose extra permission the user lacks are shown read-only. Every change
is written to the admin log (``LogEntry``), the ``seo_suite`` logger and the
``preference_changed`` signal.
"""

from __future__ import annotations

import logging

from django import forms
from django.apps import apps
from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import DatabaseError, router, transaction
from django.http import HttpResponseRedirect
from django.template.response import TemplateResponse
from django.urls import reverse
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _

from ..models import Preference
from ..sites import get_current_site_id
from . import store
from .registry import PreferenceDefinition, preference_registry

logger = logging.getLogger("seo_suite")

#: Sites listed in the scope menu at most.
MAX_SITES = 200

LOCKED_NOTE = _("Fixed in settings.py: SEO_SUITE['LOCKED_PREFERENCES'] lists this key.")
PERMISSION_NOTE = _("You do not have the permission needed to change this value.")

_SOURCE_LABELS = {
    store.SOURCE_SETTINGS: _("settings.py"),
    store.SOURCE_LOCKED: _("settings.py (locked)"),
    store.SOURCE_SAVED: _("saved here for all sites"),
    store.SOURCE_SAVED_SITE: _("saved here for this site"),
}


def form_field(definition: PreferenceDefinition) -> forms.Field:
    """The form field of a definition's kind (the definition validates again on save)."""
    common = {"label": definition.label or definition.key, "help_text": definition.help_text}
    if definition.kind == "int":
        return forms.IntegerField(min_value=definition.min_value, max_value=definition.max_value, **common)
    if definition.kind == "float":
        return forms.FloatField(min_value=definition.min_value, max_value=definition.max_value, **common)
    if definition.kind == "bool":
        return forms.BooleanField(required=False, **common)
    if definition.kind == "choice":
        choices = [(value, label) for value, label in definition.choice_list()]
        return forms.TypedChoiceField(
            choices=choices,
            coerce=_choice_coercer(definition),
            required="" not in {value for value, _label in choices},  # "" is a real choice ("none")
            **common,
        )
    return forms.CharField(required=False, max_length=definition.max_length, **common)


def _choice_coercer(definition: PreferenceDefinition):
    by_text = {str(value): value for value in definition.choice_values()}
    return lambda text: by_text.get(text, text)


class PreferencesForm(forms.Form):
    """Fields named after the keys; ``reset__<KEY>`` boxes for values saved in this scope."""

    def __init__(self, *args, definitions, site_id, editable, **kwargs):
        super().__init__(*args, **kwargs)
        self.definitions = {definition.key: definition for definition in definitions}
        self.site_id = site_id
        self.saved: dict[str, object] = {}
        self.inherited: dict[str, object] = {}
        for definition in definitions:
            key = definition.key
            saved = store.saved_value(key, site_id=site_id)
            inherited = self._inherited(definition)
            self.saved[key] = saved
            self.inherited[key] = inherited
            field = form_field(definition)
            field.initial = inherited if saved is None else saved
            field.disabled = key not in editable
            # The value the user saw travels with the form: a field left alone is never saved,
            # even when another admin changed the key meanwhile (see changes()).
            field.show_hidden_initial = not field.disabled
            self.fields[key] = field
            if saved is not None:
                self.fields[f"reset__{key}"] = forms.BooleanField(
                    required=False,
                    label=_("Back to the settings value"),
                    disabled=key not in editable,
                )

    def _inherited(self, definition: PreferenceDefinition):
        """The value the scope gets without its own row: settings, or the all-sites row for a site."""
        if store.is_locked(definition.key):
            return definition.settings_value()
        if self.site_id is not None:
            saved = store.saved_value(definition.key, site_id=None)
            if saved is not None:
                return saved
        return definition.settings_value()

    def clean(self):
        cleaned = super().clean()
        for key, definition in self.definitions.items():
            if self.fields[key].disabled or key not in cleaned:
                continue
            try:
                cleaned[key] = definition.validate(cleaned[key])
            except ValidationError as exc:
                self.add_error(key, exc)
        return cleaned

    def changes(self) -> list[tuple[str, str, object]]:
        """``(key, "set" | "clear", value)`` for each value the user changed that differs from the table.

        A field is considered only when its submitted value differs from the one it was
        rendered with (``changed_data``, through the hidden initial values), so a stale
        page or a value the form does not round-trip exactly never overwrites a saved one.
        """
        result = []
        changed = set(self.changed_data)
        for key in self.definitions:
            if self.fields[key].disabled:
                continue
            saved = self.saved[key]
            if saved is not None and self.cleaned_data.get(f"reset__{key}"):
                result.append((key, "clear", None))
                continue
            if key not in changed:
                continue
            value = self.cleaned_data[key]
            current = self.inherited[key] if saved is None else saved
            if not _same(value, current):
                result.append((key, "set", value))
        return result


def _same(a, b) -> bool:
    return (
        type(a) is type(b)
        and a == b
        or (isinstance(a, (int, float)) and isinstance(b, (int, float)) and not isinstance(a, bool) and a == b)
    )


@admin.register(Preference)
class PreferenceAdmin(admin.ModelAdmin):
    """The preferences page lives on the changelist URL; there is no add or delete view."""

    template = "admin/seo_suite/preference/preferences.html"

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def change_view(self, request, object_id, form_url="", extra_context=None):
        return HttpResponseRedirect(reverse("admin:seo_suite_preference_changelist"))

    # -- the page -----------------------------------------------------------------------------------
    def changelist_view(self, request, extra_context=None):
        if not self.has_view_or_change_permission(request):
            raise PermissionDenied
        with store.fresh():  # the table as it is, not a cached snapshot
            return self._page(request, extra_context)

    def _page(self, request, extra_context):
        if not self.has_view_or_change_permission(request):
            raise PermissionDenied
        site_id = self._scope(request)
        definitions = [d for d in preference_registry.all() if site_id is None or d.per_site]
        can_change = self.has_change_permission(request)
        editable = {d.key for d in definitions if can_change and self._may_change(request, d)}
        if request.method == "POST":
            if not can_change:
                raise PermissionDenied
            form = PreferencesForm(request.POST, definitions=definitions, site_id=site_id, editable=editable)
            if form.is_valid():
                saved = self._save(request, form)
                if saved is not None:
                    return HttpResponseRedirect(request.get_full_path())
        else:
            form = PreferencesForm(definitions=definitions, site_id=site_id, editable=editable)
        return TemplateResponse(request, self.template, self._context(request, form, site_id, editable, extra_context))

    def _may_change(self, request, definition: PreferenceDefinition) -> bool:
        if store.is_locked(definition.key):
            return False
        return definition.permission is None or request.user.has_perm(definition.permission)

    def _scope(self, request) -> int | None:
        raw = request.GET.get("site", "")
        if not raw or not any(d.per_site for d in preference_registry.all()):
            return None
        try:
            site_id = int(raw)
        except ValueError:
            return None
        return site_id if 1 <= site_id <= 2**31 - 1 else None

    def _scopes(self, request) -> list[tuple[int, str]]:
        if not any(d.per_site for d in preference_registry.all()):
            return []
        names: dict[int, str] = {}
        if apps.is_installed("django.contrib.sites"):
            from django.contrib.sites.models import Site

            try:
                names.update(Site.objects.order_by("pk").values_list("pk", "domain")[:MAX_SITES])
            except DatabaseError:
                logger.exception("seo_suite: could not list the sites for the preferences page")
        current = get_current_site_id(request)
        for site_id in [current, *sorted(store.saved_scopes())]:
            if isinstance(site_id, int) and site_id >= 1:
                names.setdefault(site_id, "")
        return sorted(names.items())

    def _context(self, request, form, site_id, editable, extra_context):
        sections: dict[str, list[dict]] = {}
        for key, definition in form.definitions.items():
            value, source = store.lookup(key, site_id=site_id)
            note = ""
            if store.is_locked(key):
                note = LOCKED_NOTE
            elif key not in editable and self.has_change_permission(request):
                note = PERMISSION_NOTE
            sections.setdefault(str(definition.section or _("Other")), []).append(
                {
                    "key": key,
                    "field": form[key],
                    "reset": form[f"reset__{key}"] if f"reset__{key}" in form.fields else None,
                    "settings_value": store.short(definition.settings_value()),
                    "effective": store.short(value),
                    "source": _SOURCE_LABELS.get(source, source),
                    "note": note,
                }
            )
        context = {
            **self.admin_site.each_context(request),
            "title": _("SEO Suite preferences"),
            "subtitle": None,
            "opts": self.model._meta,
            "app_label": self.model._meta.app_label,
            "form": form,
            "sections": sections,
            "site_id": site_id,
            "scopes": self._scopes(request),
            "can_save": bool(editable) and self.has_change_permission(request),
            "cache_seconds": int(store.LOCAL_SECONDS),
            "shared_seconds": int(store.LOCAL_SECONDS + store.SHARED_SECONDS),
            **(extra_context or {}),
        }
        return context

    # -- saving -------------------------------------------------------------------------------------
    def _save(self, request, form) -> int | None:
        """Apply the form's changes in one transaction; ``None`` when it failed (message shown)."""
        changes = form.changes()
        if not changes:
            self.message_user(request, gettext("No preference changed."), messages.INFO)
            return 0
        alias = router.db_for_write(Preference)
        try:
            with transaction.atomic(using=alias):
                for key, action, value in changes:
                    self._apply(request, (key, action, value), form.site_id, alias)
        except (ValidationError, PermissionError, ValueError) as exc:
            self.message_user(request, gettext("Not saved: %(error)s") % {"error": exc}, messages.ERROR)
            return None
        except DatabaseError:
            logger.exception("seo_suite: saving preferences failed")
            self.message_user(
                request, gettext("Not saved: the database refused the change. Try again."), messages.ERROR
            )
            return None
        self.message_user(
            request,
            gettext("%(count)s preference(s) saved. Every process uses them within %(seconds)s seconds.")
            % {"count": len(changes), "seconds": int(store.LOCAL_SECONDS + store.SHARED_SECONDS)},
            messages.SUCCESS,
        )
        return len(changes)

    def _apply(self, request, change, site_id, alias) -> None:
        key, action, value = change
        scope = gettext("all sites") if site_id is None else gettext("site %(id)s") % {"id": site_id}
        if action == "clear":
            row = Preference.objects.using(alias).filter(key=key, site_scope=site_id or 0).first()
            old = store.clear_value(key, site_id=site_id, user=request.user, using=alias)
            if row is not None:
                self.log_change(request, row, f"{key} ({scope}): {store.short(old)} -> (settings value)")
            return
        row, old, created = store.set_value(key, value, site_id=site_id, user=request.user, using=alias)
        message = f"{key} ({scope}): {'(settings value)' if created else store.short(old)} -> {store.short(value)}"
        if created:
            self.log_addition(request, row, message)
        else:
            self.log_change(request, row, message)
