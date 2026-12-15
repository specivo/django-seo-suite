"""The staff-only admin page "Explain a sitemap URL" (internal; mounted by ``RobotsTxtAdmin.get_urls``).

Staff who may view robots.txt (F22 moves it to a sitemap permission in
0.6.0). It runs :func:`seo_suite.sitemaps.explain.explain` read-only for at
most :data:`ADMIN_MAX_SECONDS` on the public sections; hidden sections and
their paths are never shown here (use the command with ``--show-hidden``).
Output is autoescaped.

The report names path rules, object rules and redirect rules. Each is shown
only to users who may view that model (:class:`_Visibility`); others see that
"a path rule" set a value, not which one. Resolved values (robots, canonical)
are what the public page prints, so they stay.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace

from django import forms
from django.core.exceptions import PermissionDenied
from django.template.response import TemplateResponse
from django.utils.translation import gettext_lazy as _

from .inspection import MAX_PATH_LENGTH

#: Seconds the admin page scans sections before it gives up (the request limit of a shared host is ~30 s).
ADMIN_MAX_SECONDS = 10.0


class ExplainForm(forms.Form):
    url = forms.CharField(
        label=_("URL or path"), max_length=MAX_PATH_LENGTH, widget=forms.TextInput(attrs={"size": 80})
    )
    site = forms.IntegerField(label=_("Site id"), required=False, min_value=1)
    language = forms.CharField(label=_("Language"), required=False, max_length=10)


def _host(request) -> str | None:
    try:
        return request.get_host()
    except Exception:  # noqa: BLE001 - a disallowed host: no fallback
        return None


#: Permission that shows each kind of rule, and how a label of that kind looks in the report.
_RULE_KINDS = (
    ("seo_suite_seopath.view_seopath", re.compile(r"SeoPath #\d+ \(site [^,()]*, language [^()]*\)"), "a path rule"),
    (
        "seo_suite_seoobject.view_seoobject",
        re.compile(r"SeoObject #\d+ \(site [^,()]*, language [^()]*\)"),
        "an object rule",
    ),
)
_SEOPATH_PROBLEM = "a SeoPath row marks it noindex"
_REDIRECT_PERMISSION = "seo_suite_redirects.view_redirect"
_HIDDEN_NOTE = "(you may not view these rules)"


@dataclass(frozen=True)
class _Visibility:
    """Which rule tables the user may see in the report."""

    path_rules: bool
    object_rules: bool
    redirects: bool

    @classmethod
    def of(cls, user) -> _Visibility:
        return cls(
            user.has_perm(_RULE_KINDS[0][0]), user.has_perm(_RULE_KINDS[1][0]), user.has_perm(_REDIRECT_PERMISSION)
        )

    def text(self, value):
        """``value`` with the labels of rules the user may not view replaced by their kind."""
        if not isinstance(value, str):
            return value
        for (_perm, pattern, kind), allowed in zip(_RULE_KINDS, (self.path_rules, self.object_rules), strict=True):
            if not allowed:
                value = pattern.sub(f"{kind} {_HIDDEN_NOTE}", value)
        if not self.path_rules:
            value = value.replace(_SEOPATH_PROBLEM, f"a path rule marks it noindex {_HIDDEN_NOTE}")
        return value

    def verdict(self, verdict):
        detail = {key: self.text(value) for key, value in verdict.detail.items()}
        if not self.path_rules:
            detail.pop("target_problems", None)
        return replace(verdict, message=self.text(verdict.message), hint=self.text(verdict.hint), detail=detail)

    def rows(self, section, labels: dict) -> list:
        return [
            (self.verdict(verdict), labels.get(verdict.outcome, verdict.outcome))
            for verdict in section.verdicts
            if self.redirects or verdict.rule != "redirect"
        ]

    def redirect_message(self, report) -> str:
        if report.redirect is None or self.redirects:
            return report.redirect.message if report.redirect is not None else ""
        return str(_("Not shown: you may not view redirect rules."))


def sitemap_explain_view(model_admin, request):
    """GET form and report. Anonymous users are sent to the login page by ``admin_view``."""
    from .explain import explain
    from .explain_output import OUTCOME_LABELS, REASON_LABELS
    from .inspection import ReadOnlyViolation, Scope, TargetError, parse_target, read_only, violation_message

    if not model_admin.has_view_permission(request):
        raise PermissionDenied
    form = ExplainForm(request.GET or None)
    report = error = None
    if form.is_valid():
        data = form.cleaned_data
        try:
            with read_only() as guard:
                target = parse_target(
                    data["url"], site_id=data["site"], language=data["language"] or None, fallback_host=_host(request)
                )
                report = explain(target, Scope(max_seconds=ADMIN_MAX_SECONDS))
            if guard.violations:
                report, error = None, violation_message(guard.violations[0])
        except (TargetError, ReadOnlyViolation) as exc:
            error = str(exc)
    visible = _Visibility.of(request.user)
    context = {
        **model_admin.admin_site.each_context(request),
        "opts": model_admin.model._meta,
        "title": _("Explain a sitemap URL"),
        "form": form,
        "report": report,
        "error": error,
        "redirect_message": visible.redirect_message(report) if report is not None else "",
        "seo_paths": report.seo_paths if report is not None and visible.path_rules else [],
        "matches": [
            {
                "section": section,
                "reason_label": REASON_LABELS.get(section.reason or "", section.reason),
                "rows": visible.rows(section, OUTCOME_LABELS),
                "notes": [visible.text(note) for note in section.notes],
            }
            for section in (report.matches if report is not None else ())
        ],
        "max_seconds": ADMIN_MAX_SECONDS,
    }
    return TemplateResponse(request, "seo_suite/admin/sitemap_explain.html", context)
