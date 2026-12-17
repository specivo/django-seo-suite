"""Import and export of redirect rules in the admin (F09).

- **Export**: a changelist button (every rule) and an action (the selection), both
  streamed with a keyset walk, so a large table never sits in memory.
- **Import**: a form (file up to :data:`imports.MAX_UPLOAD_BYTES`, format, mode,
  dry run, overwrite, allowed external hosts). The upload is checked whole
  (UTF-8, header) and stored; each request then imports at most
  :data:`SLICE_SECONDS` of rows and shows a progress page whose Continue button,
  or its meta refresh, runs the next slice. A host with a 30-second request limit
  imports any file that way, with no shell and no queue.

Import needs the add and change permissions on redirects, replace mode also the
delete permission, and regex rows the regex permission. An import belongs to the
user who started it: its URLs carry a random token and answer 404 to anyone else.
"""

from __future__ import annotations

import logging
from datetime import timedelta

from django import forms
from django.contrib import messages
from django.db import transaction
from django.db.models import Q
from django.http import Http404, HttpResponseRedirect, StreamingHttpResponse
from django.shortcuts import get_object_or_404
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.utils import timezone
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _
from django.views.decorators.http import require_POST

from . import fileformat, imports
from .exporter import export_lines
from .importer import COUNTERS, MERGE, REPLACE, Importer, ImportOptions, RunLimits, iter_problems_csv
from .models import Redirect, RedirectImport

#: Longest stretch of rows one admin request imports (a shared host's limit is often 30 s).
SLICE_SECONDS = 10
#: How long a claimed slice keeps other requests (a second tab, a refresh) from running one.
SLICE_LEASE = timedelta(seconds=SLICE_SECONDS * 6)

logger = logging.getLogger("seo_suite")
_CONTENT_TYPES = {fileformat.CSV: "text/csv; charset=utf-8", fileformat.JSONL: "application/x-ndjson; charset=utf-8"}


class ImportForm(forms.Form):
    file = forms.FileField(label=_("File"))
    format = forms.ChoiceField(
        label=_("Format"),
        choices=[("", _("From the file name")), (fileformat.CSV, "CSV"), (fileformat.JSONL, "JSON Lines")],
        required=False,
    )
    mode = forms.ChoiceField(
        label=_("Mode"),
        choices=[
            (MERGE, _("Merge: add new rules, update changed ones")),
            (REPLACE, _("Replace: also delete the rules the file does not hold")),
        ],
        initial=MERGE,
    )
    dry_run = forms.BooleanField(label=_("Dry run: check and count, change nothing"), required=False, initial=True)
    overwrite = forms.BooleanField(
        label=_("Overwrite rules written by people"),
        required=False,
        help_text=_("Without it, a rule written by hand that differs from the file is kept and reported."),
    )
    allowed_hosts = forms.CharField(
        label=_("Allowed external hosts"),
        required=False,
        help_text=_("Comma-separated hosts external targets may point at (.example.com for subdomains)."),
    )

    def clean_file(self):
        upload = self.cleaned_data["file"]
        if upload.size > imports.MAX_UPLOAD_BYTES:
            raise forms.ValidationError(
                gettext("The file is larger than %(size)s MB.") % {"size": imports.MAX_UPLOAD_BYTES // (1024 * 1024)}
            )
        return upload

    def clean(self):
        cleaned = super().clean()
        upload = cleaned.get("file")
        if upload is not None:
            fmt = cleaned.get("format") or fileformat.guess_format(upload.name or "")
            if fmt is None:
                self.add_error("format", gettext("Choose the format: the file name does not tell it."))
            cleaned["format"] = fmt
        return cleaned

    def hosts(self) -> tuple[str, ...]:
        raw = self.cleaned_data.get("allowed_hosts") or ""
        return tuple(host.strip().lower() for host in raw.split(",") if host.strip())


def _check_upload(upload, fmt: str) -> str | None:
    """Why the uploaded file cannot be imported (encoding, size, header, structure), or ``None``."""
    try:
        upload.seek(0)
        fileformat.inspect_file(upload, max_bytes=imports.MAX_UPLOAD_BYTES)
        upload.seek(0)
        fileformat.check_structure(upload, fmt)
    except fileformat.FileError as exc:
        return str(exc)
    finally:
        upload.seek(0)
    return None


class RedirectTransferMixin:
    """Adds the import and export views and the export actions to ``RedirectAdmin``."""

    change_list_template = "seo_suite/admin/redirect_change_list.html"

    def get_urls(self):
        prefix = f"{self.opts.app_label}_{self.opts.model_name}"
        wrap = self.admin_site.admin_view

        def batched(view):
            # each batch commits on its own (ATOMIC_REQUESTS would make a 10 s slice one transaction)
            return transaction.non_atomic_requests(wrap(view))

        extra = [
            path("export/", wrap(self.export_view), name=f"{prefix}_export"),
            path("import/", batched(self.import_view), name=f"{prefix}_import"),
            path("import/<str:token>/", batched(self.import_progress_view), name=f"{prefix}_import_progress"),
            path("import/<str:token>/errors.csv", wrap(self.import_errors_view), name=f"{prefix}_import_errors"),
            path(
                "import/<str:token>/cancel/",
                wrap(require_POST(self.import_cancel_view)),
                name=f"{prefix}_import_cancel",
            ),
        ]
        return extra + super().get_urls()

    def changelist_view(self, request, extra_context=None):
        extra_context = {**(extra_context or {}), "can_import": self.may_import(request)}
        return super().changelist_view(request, extra_context)

    # --- permissions ------------------------------------------------------------

    def may_import(self, request, mode: str = MERGE) -> bool:
        allowed = self.has_add_permission(request) and self.has_change_permission(request)
        return allowed and (mode != REPLACE or self.has_delete_permission(request))

    # --- export -------------------------------------------------------------------

    def _export_response(self, queryset, fmt: str) -> StreamingHttpResponse:
        if fmt not in fileformat.FORMATS:
            fmt = fileformat.CSV
        response = StreamingHttpResponse(export_lines(queryset, fmt), content_type=_CONTENT_TYPES[fmt])
        stamp = timezone.now().strftime("%Y%m%d-%H%M")
        response["Content-Disposition"] = f'attachment; filename="redirects-{stamp}.{fmt}"'
        response["X-Content-Type-Options"] = "nosniff"
        return response

    def export_view(self, request):
        if not self.has_view_or_change_permission(request):
            raise Http404
        return self._export_response(Redirect.objects.all(), request.GET.get("format", fileformat.CSV))

    def export_csv(self, request, queryset):
        return self._export_response(queryset, fileformat.CSV)

    export_csv.short_description = _("Export selected redirects as CSV")
    export_csv.allowed_permissions = ("view",)

    def export_jsonl(self, request, queryset):
        return self._export_response(queryset, fileformat.JSONL)

    export_jsonl.short_description = _("Export selected redirects as JSON Lines")
    export_jsonl.allowed_permissions = ("view",)

    # --- import -------------------------------------------------------------------

    def _context(self, request, title: str, **extra) -> dict:
        return {**self.admin_site.each_context(request), "opts": self.opts, "title": title, **extra}

    def import_view(self, request):
        if not self.may_import(request):
            raise Http404
        form = ImportForm(request.POST or None, request.FILES or None)
        if request.method == "POST" and form.is_valid():
            job = self._start_import(request, form)
            if job is not None:
                return self._run_slice(request, job)
        context = self._context(request, gettext("Import redirects"), form=form, max_mb=imports.MAX_UPLOAD_BYTES >> 20)
        return TemplateResponse(request, "seo_suite/admin/redirect_import.html", context)

    def _start_import(self, request, form: ImportForm) -> RedirectImport | None:
        data = form.cleaned_data
        if not self.may_import(request, data["mode"]):
            form.add_error("mode", gettext("Replace mode needs the permission to delete redirects."))
            return None
        problem = _check_upload(data["file"], data["format"])
        if problem:
            form.add_error("file", problem)
            return None
        options = ImportOptions(
            fmt=data["format"],
            mode=data["mode"],
            dry_run=data["dry_run"],
            overwrite=data["overwrite"],
            allowed_hosts=form.hosts(),
            allow_regex=request.user.has_perm(f"{self.opts.app_label}.change_regex_redirect"),
        )
        token = imports.new_token()
        try:
            name = imports.store_upload(data["file"], token)
        except Exception:  # noqa: BLE001 - a storage error (or an unknown alias, check E023) is a form error
            logger.exception("seo_suite: could not store an uploaded redirect import")
            form.add_error(
                "file",
                gettext("The file could not be stored. Check SEO_SUITE['REDIRECTS_IMPORT_STORAGE'] and the storage."),
            )
            return None
        return RedirectImport.objects.create(
            token=token,
            user_id=request.user.pk,
            file_name=name,
            original_name=(data["file"].name or "")[-255:],
            options=options.as_dict(),
            options_key=options.key(),
        )

    def _job(self, request, token: str) -> RedirectImport:
        if not self.may_import(request):
            raise Http404
        job = get_object_or_404(RedirectImport, token=token, user_id=request.user.pk)
        options = ImportOptions.from_dict(job.options)
        regex_perm = f"{self.opts.app_label}.change_regex_redirect"
        lost_regex = options.allow_regex and not request.user.has_perm(regex_perm)
        if not job.finished and (lost_regex or not self.may_import(request, options.mode)):
            raise Http404  # a permission taken away since the import started
        return job

    def import_progress_view(self, request, token: str):
        job = self._job(request, token)
        if not job.finished and (request.method == "POST" or request.GET.get("continue")):
            # GET with continue=1 is the page's meta refresh: the token in the URL is
            # known only to the user who started the import.
            return self._run_slice(request, job)
        return self._progress_page(request, job)

    def _run_slice(self, request, job: RedirectImport):
        now = timezone.now()
        claimed = (
            RedirectImport.objects.filter(pk=job.pk)
            .filter(Q(slice_until__isnull=True) | Q(slice_until__lt=now))
            .update(slice_until=now + SLICE_LEASE)
        )
        job.refresh_from_db()  # what the last slice saved, not what was read before the claim
        if not claimed or job.finished:  # another request is running a slice, or it just ended
            if claimed:
                RedirectImport.objects.filter(pk=job.pk, slice_until=job.slice_until).update(slice_until=None)
            return self._progress_page(request, job)
        try:
            self._import_slice(job)
        finally:
            # only our own lease: a slice that overran it must not free another request's
            RedirectImport.objects.filter(pk=job.pk, slice_until=job.slice_until).update(slice_until=None)
        job.refresh_from_db()
        if job.finished:
            imports.finish(job)
        return self._progress_page(request, job)

    def _import_slice(self, job: RedirectImport) -> None:
        options = ImportOptions.from_dict(job.options)
        importer = Importer(
            lambda: imports.open_stored(job.file_name),
            options,
            job=job,
            limits=RunLimits(max_seconds=SLICE_SECONDS, lease=SLICE_LEASE),
        )
        try:
            importer.run()
        except fileformat.FileError as exc:
            self._fail(job, str(exc))
        except OSError:
            self._fail(job, gettext("The stored upload is missing; start the import again."))
        except Exception:  # noqa: BLE001 - an import that fails the same way on every slice must end
            logger.exception("seo_suite: redirect import %s failed", job.token)
            self._fail(job, gettext("The import failed with an unexpected error (see the server log)."))

    @staticmethod
    def _fail(job: RedirectImport, message: str) -> None:
        if not RedirectImport.objects.filter(pk=job.pk).exists():
            return  # cancelled meanwhile
        job.refresh_from_db()
        job.errors = [*job.errors, {"row": 0, "line": 0, "level": "error", "message": message}][-1000:]
        job.counts["errors"] = job.counts.get("errors", 0) + 1
        job.phase = RedirectImport.PHASE_DONE
        job.finished_at = timezone.now()
        job.save(update_fields=["errors", "counts", "phase", "finished_at", "updated_at"])

    def _progress_page(self, request, job: RedirectImport):
        options = ImportOptions.from_dict(job.options)
        context = self._context(
            request,
            gettext("Import redirects: %(name)s") % {"name": job.original_name or job.token},
            job=job,
            options=options,
            counts={name: job.counts.get(name, 0) for name in COUNTERS},
            problems=job.errors[:50],
            more_problems=max(len(job.errors) - 50, 0),
            changelist_url=reverse(f"admin:{self.opts.app_label}_{self.opts.model_name}_changelist"),
        )
        return TemplateResponse(request, "seo_suite/admin/redirect_import_progress.html", context)

    def import_errors_view(self, request, token: str):
        job = self._job(request, token)
        response = StreamingHttpResponse(iter_problems_csv(job.errors), content_type=_CONTENT_TYPES[fileformat.CSV])
        response["Content-Disposition"] = 'attachment; filename="redirect-import-problems.csv"'
        response["X-Content-Type-Options"] = "nosniff"
        return response

    def import_cancel_view(self, request, token: str):
        job = self._job(request, token)
        if job.slice_until and job.slice_until > timezone.now():
            self.message_user(
                request, gettext("A part of the import is running; cancel it in a moment."), messages.WARNING
            )
            return HttpResponseRedirect(
                reverse(f"admin:{self.opts.app_label}_{self.opts.model_name}_import_progress", args=[job.token])
            )
        imports.discard(job)
        self.message_user(request, gettext("The import was cancelled; rows already imported stay."), messages.INFO)
        return HttpResponseRedirect(reverse(f"admin:{self.opts.app_label}_{self.opts.model_name}_changelist"))
