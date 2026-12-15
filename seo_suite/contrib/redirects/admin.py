"""Admin for redirect rules.

Regex rules need the extra permission ``seo_suite_redirects.change_regex_redirect``
to be added, changed, enabled, disabled or deleted; without it they are read-only.
The add view takes ``?source=/path/`` (and any other field) as initial data.
"""

from __future__ import annotations

import time

from django.apps import apps
from django.contrib import admin, messages
from django.db import router
from django.utils import timezone
from django.utils.translation import gettext, ngettext
from django.utils.translation import gettext_lazy as _

from .changes import bulk_changes, invalidate_redirects
from .models import Redirect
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
class RedirectAdmin(admin.ModelAdmin):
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
    actions = ("enable_rules", "disable_rules", "flatten_chains")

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
