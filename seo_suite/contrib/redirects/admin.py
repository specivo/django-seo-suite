"""Admin for redirect rules.

Regex rules need the extra permission ``seo_suite_redirects.change_regex_redirect``
to be added, changed, enabled, disabled or deleted; without it they are read-only.
The add view takes ``?source=/path/`` (and any other field) as initial data.
"""

from __future__ import annotations

import time
from urllib.parse import urlencode

from django import forms
from django.apps import apps
from django.contrib import admin, messages
from django.db import IntegrityError, router, transaction
from django.http import HttpResponseRedirect
from django.template.response import TemplateResponse
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext, ngettext
from django.utils.translation import gettext_lazy as _

from seo_suite.admin_actions import PurgeActionsMixin, super_get_actions

from .admin_transfer import RedirectTransferMixin
from .changes import bulk_changes, invalidate_redirects
from .models import NotFoundPath, Redirect
from .validation import validate_rule

REGEX_PERMISSION = "seo_suite_redirects.change_regex_redirect"


def can_edit_regex(user) -> bool:
    return user.has_perm(REGEX_PERMISSION)


class SiteScopeFilter(admin.SimpleListFilter):
    """Filter by site through the non-null ``site_scope`` column (0 = all sites)."""

    title = _("site")
    parameter_name = "site_scope"

    #: Seconds the choices are reused without django.contrib.sites (they come from a table scan then).
    MEMO_SECONDS = 300
    _memo: tuple[float, list] = (0.0, [])

    def lookups(self, request, model_admin):
        """All sites, then the sites of django.contrib.sites, or else the site ids the rules use."""
        choices = [("0", gettext("All sites"))]
        if apps.is_installed("django.contrib.sites"):
            from django.contrib.sites.models import Site

            sites = Site.objects.order_by("pk").values_list("pk", "domain")[:50]
            return choices + [(str(pk), domain) for pk, domain in sites]
        loaded_at, scopes = SiteScopeFilter._memo
        if time.monotonic() - loaded_at > self.MEMO_SECONDS:
            scopes = list(
                Redirect.objects.exclude(site_scope=0)
                .order_by("site_scope")
                .values_list("site_scope", flat=True)
                .distinct()[:50]
            )
            SiteScopeFilter._memo = (time.monotonic(), scopes)
        return choices + [(str(scope), str(scope)) for scope in scopes]

    def queryset(self, request, queryset):
        value = self.value()
        if value is None or not value.isdigit():
            return queryset
        return queryset.filter(site_scope=int(value))


@admin.register(Redirect)
class RedirectAdmin(RedirectTransferMixin, admin.ModelAdmin):
    list_display = ("source", "target", "status", "match_type", "site_id", "language", "enabled", "hits")
    list_filter = ("status", "match_type", "enabled", "auto_created", SiteScopeFilter)
    search_fields = ("source", "target")
    ordering = ("-id",)
    show_full_result_count = False
    readonly_fields = ("hits", "last_hit_at", "auto_created", "source_object", "created_at", "updated_at")
    fieldsets = (
        (None, {"fields": ("source", "match_type", "target", "status", "keep_query", "enabled")}),
        (_("Scope"), {"fields": ("site_id", "language")}),
        (
            _("Details"),
            {"fields": ("note", "hits", "last_hit_at", "auto_created", "source_object", "created_at", "updated_at")},
        ),
    )
    actions = ("enable_rules", "disable_rules", "flatten_chains", "export_csv", "export_jsonl")

    # --- regex permission -----------------------------------------------------

    def _locked(self, request, obj) -> bool:
        return obj is not None and obj.is_regex and not can_edit_regex(request.user)

    def has_change_permission(self, request, obj=None):
        return super().has_change_permission(request, obj) and not self._locked(request, obj)

    def has_delete_permission(self, request, obj=None):
        return super().has_delete_permission(request, obj) and not self._locked(request, obj)

    def get_form(self, request, obj=None, change=False, **kwargs):
        form = super().get_form(request, obj, change=change, **kwargs)
        if "match_type" in form.base_fields and not can_edit_regex(request.user):
            field = form.base_fields["match_type"]
            field.choices = [choice for choice in field.choices if choice[0] != Redirect.REGEX]
        return form

    def _editable(self, request, queryset):
        """The rows of ``queryset`` the user may change (regex rows need the extra permission)."""
        if can_edit_regex(request.user):
            return queryset
        return queryset.exclude(match_type=Redirect.REGEX)

    def delete_queryset(self, request, queryset):
        with bulk_changes(using=router.db_for_write(Redirect)):
            super().delete_queryset(request, self._editable(request, queryset))

    # --- saving ---------------------------------------------------------------

    def save_model(self, request, obj, form, change):
        # A rule edited by hand is the editor's: automatic redirects no longer change or delete it.
        obj.auto_created = False
        result = validate_rule(obj)
        super().save_model(request, obj, form, change)
        for warning in result.warnings:
            self.message_user(request, warning, messages.WARNING)

    # --- actions --------------------------------------------------------------

    def _set_enabled(self, request, queryset, enabled: bool) -> int:
        # updated_at too: flatten's conditional write then sees that a hop changed
        updated = (
            self._editable(request, queryset)
            .exclude(enabled=enabled)
            .update(enabled=enabled, updated_at=timezone.now())
        )
        if updated:
            invalidate_redirects(using=router.db_for_write(Redirect))
        return updated

    @admin.action(description=_("Enable selected redirects"), permissions=["change"])
    def enable_rules(self, request, queryset):
        count = self._set_enabled(request, queryset, True)
        self.message_user(
            request, ngettext("%(count)d redirect enabled.", "%(count)d redirects enabled.", count) % {"count": count}
        )

    @admin.action(description=_("Disable selected redirects"), permissions=["change"])
    def disable_rules(self, request, queryset):
        count = self._set_enabled(request, queryset, False)
        self.message_user(
            request, ngettext("%(count)d redirect disabled.", "%(count)d redirects disabled.", count) % {"count": count}
        )

    @admin.action(description=_("Point selected redirects straight at the end of their chain"), permissions=["change"])
    def flatten_chains(self, request, queryset):
        from .flatten import MAX_IDS, flatten_redirects

        ids = list(self._editable(request, queryset).order_by("pk").values_list("pk", flat=True)[: MAX_IDS + 1])
        if len(ids) > MAX_IDS:
            self.message_user(
                request,
                _(
                    "Only the first %(count)d selected redirects were flattened; "
                    "run manage.py seo_redirects flatten for the rest."
                )
                % {"count": MAX_IDS},
                messages.WARNING,
            )
            ids = ids[:MAX_IDS]
        report = flatten_redirects(ids=ids, max_seconds=5)
        self.message_user(
            request,
            ngettext(
                "%(count)d redirect now points at the end of its chain.",
                "%(count)d redirects now point at the end of their chains.",
                report.changed,
            )
            % {"count": report.changed},
        )


# --- 404 log (F03) ----------------------------------------------------------------

#: Rows one "Create redirects" click turns into rules (each is validated with its own queries).
MAX_REDIRECTS_PER_ACTION = 100


class IgnoredFilter(admin.SimpleListFilter):
    """Hide ignored paths by default; they are still counted."""

    title = _("ignored")
    parameter_name = "ignored"

    def lookups(self, request, model_admin):
        return (("yes", _("Ignored")), ("all", _("All")))

    def choices(self, changelist):
        value = self.value()
        yield {
            "selected": value is None,
            "query_string": changelist.get_query_string(remove=[self.parameter_name]),
            "display": _("Not ignored"),
        }
        for lookup, title in self.lookup_choices:
            yield {
                "selected": value == lookup,
                "query_string": changelist.get_query_string({self.parameter_name: lookup}),
                "display": title,
            }

    def queryset(self, request, queryset):
        value = self.value()
        if value == "all":
            return queryset
        return queryset.filter(ignored=value == "yes")


class CreateRedirectsForm(forms.Form):
    target = forms.CharField(
        label=_("Target"), max_length=2000, help_text=_("A path such as /new-page/ or a full http(s) URL.")
    )


@admin.register(NotFoundPath)
class NotFoundPathAdmin(PurgeActionsMixin, admin.ModelAdmin):
    """The 404 log: read-only except ``ignored``. Values are shown escaped (they come from visitors)."""

    purge_target = "notfound"
    list_display = ("path", "site_id", "hits", "first_seen", "last_seen", "ignored")
    list_filter = (IgnoredFilter,)
    search_fields = ("path",)
    ordering = ("-last_seen",)
    show_full_result_count = False
    list_per_page = 100
    fields = ("path", "site_id", "hits", "first_seen", "last_seen", "ignored")
    readonly_fields = ("path", "site_id", "hits", "first_seen", "last_seen")
    actions = ("create_redirects", "ignore_paths", "unignore_paths")

    def has_add_permission(self, request):
        return False

    def save_model(self, request, obj, form, change):
        # Only the flag: hits and last_seen may have moved since the form was loaded.
        obj.save(update_fields=["ignored"])

    def get_actions(self, request, action_location=None):
        # action_location: Django 6.1 (actions on the change form); older versions call get_actions(request).
        actions = super_get_actions(super(), request, action_location)
        # Its confirmation page lists every selected object; the bounded purge actions replace it.
        actions.pop("delete_selected", None)
        if not request.user.has_perm(f"{Redirect._meta.app_label}.add_redirect"):
            actions.pop("create_redirects", None)
        return actions

    @admin.action(description=_("Ignore selected paths"), permissions=["change"])
    def ignore_paths(self, request, queryset):
        count = queryset.filter(ignored=False).update(ignored=True)
        self.message_user(
            request, ngettext("%(count)d path ignored.", "%(count)d paths ignored.", count) % {"count": count}
        )

    @admin.action(description=_("Stop ignoring selected paths"), permissions=["change"])
    def unignore_paths(self, request, queryset):
        count = queryset.filter(ignored=True).update(ignored=False)
        self.message_user(
            request,
            ngettext("%(count)d path no longer ignored.", "%(count)d paths no longer ignored.", count)
            % {"count": count},
        )

    @admin.action(description=_("Create redirects for selected paths"))
    def create_redirects(self, request, queryset):
        rows = list(queryset.order_by("-last_seen")[: MAX_REDIRECTS_PER_ACTION + 1])
        if len(rows) > MAX_REDIRECTS_PER_ACTION:
            self.message_user(
                request,
                gettext("Select at most %(count)d paths at a time.") % {"count": MAX_REDIRECTS_PER_ACTION},
                messages.ERROR,
            )
            return None
        if len(rows) == 1:
            initial = {"source": rows[0].path}
            if rows[0].site_id is not None:
                initial["site_id"] = rows[0].site_id
            return HttpResponseRedirect(f"{reverse('admin:seo_suite_redirects_redirect_add')}?{urlencode(initial)}")
        form = CreateRedirectsForm(request.POST if "apply" in request.POST else None)
        if form.is_valid():
            self._create_rules(request, rows, form.cleaned_data["target"])
            return None
        context = {**self.admin_site.each_context(request), "opts": self.model._meta, "rows": rows, "form": form}
        context["title"] = gettext("Create redirects")
        return TemplateResponse(request, "seo_suite/admin/notfound_create_redirects.html", context)

    def _create_rules(self, request, rows, target: str) -> None:
        created, notes = [], []
        with bulk_changes(using=router.db_for_write(Redirect)):
            for row in rows:
                if self._create_rule(row, target, notes):
                    created.append(row.pk)
        if created and self.has_change_permission(request):
            NotFoundPath.objects.filter(pk__in=created).update(ignored=True)
        self.message_user(
            request,
            ngettext("%(count)d redirect created.", "%(count)d redirects created.", len(created))
            % {"count": len(created)},
        )
        for note in notes[:10]:
            self.message_user(request, note, messages.WARNING)

    @staticmethod
    def _create_rule(row, target: str, notes: list[str]) -> bool:
        """Validate and save one 301 rule for ``row``; problems and warnings go to ``notes``."""
        rule = Redirect(source=row.path, target=target, status=301, site_id=row.site_id)
        result = validate_rule(rule)
        if result.errors:
            details = "; ".join(str(message) for problems in result.errors.values() for message in problems)
            notes.append(gettext("No redirect for %(path)s: %(errors)s") % {"path": row.path, "errors": details})
            return False
        try:
            with transaction.atomic(using=router.db_for_write(Redirect)):
                rule.save()
        except IntegrityError:  # a rule for the path was added meanwhile
            notes.append(gettext("No redirect for %(path)s: a rule for it already exists.") % {"path": row.path})
            return False
        notes.extend(f"{row.path}: {warning}" for warning in result.warnings)
        return True
