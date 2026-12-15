"""The staff-only admin page "Explain a sitemap URL" (internal; mounted by ``RobotsTxtAdmin.get_urls``).

Staff with ``seo_suite.view_robotstxt`` only (F22 moves it to a sitemap
permission in 0.6.0). It runs :func:`seo_suite.sitemaps.explain.explain`
read-only for at most :data:`ADMIN_MAX_SECONDS` on the public sections; hidden
sections and their paths are never shown here (use the command with
``--show-hidden``). Output is autoescaped.
"""

from __future__ import annotations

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
    context = {
        **model_admin.admin_site.each_context(request),
        "opts": model_admin.model._meta,
        "title": _("Explain a sitemap URL"),
        "form": form,
        "report": report,
        "error": error,
        "matches": [
            {
                "section": section,
                "reason_label": REASON_LABELS.get(section.reason or "", section.reason),
                "rows": [
                    (verdict, OUTCOME_LABELS.get(verdict.outcome, verdict.outcome)) for verdict in section.verdicts
                ],
            }
            for section in (report.matches if report is not None else ())
        ],
        "max_seconds": ADMIN_MAX_SECONDS,
    }
    return TemplateResponse(request, "seo_suite/admin/sitemap_explain.html", context)
