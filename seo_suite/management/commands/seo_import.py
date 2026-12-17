"""``manage.py seo_import redirects FILE``: import redirect rules from CSV or JSON Lines.

The file is checked whole first (UTF-8, header), so a broken file writes
nothing. Rows are then imported in committed batches of at most 500. With
``--max-seconds`` a run stops after the batch that runs out of time and records
where it stopped: the same command line run again (from cron) continues there.
``--start-row`` starts elsewhere, ``--restart`` from the beginning. Rows are
idempotent by their key (site, language, match type, source), so a repeated
run changes nothing it already did. One run at a time works on an import: a
second copy started meanwhile (an overlapping cron run) exits 2 and leaves it be.

Exit codes: 2 stopped by ``--max-seconds`` with rows left, or another run is
busy with the import; otherwise 0 done (or already imported) and 1 failed: a
file or header error, a usage error, or rows of the import not imported (row
errors, refused loops, a skipped replace), counted over all its runs.
"""

from __future__ import annotations

import argparse
import csv
import os
import sys
from datetime import timedelta

from django.core.management.base import BaseCommand, CommandError

from .seo_export import KINDS, require_redirects_app
from .seo_purge import _ExitOneParser, _positive_int, _seconds

EXIT_DONE, EXIT_FAILED, EXIT_WORK_LEFT = 0, 1, 2
#: Problems printed to stderr; ``--errors FILE`` gets all of them.
SHOWN_PROBLEMS = 20
#: How long a run holds an import without saving a batch before another run may take it over.
LEASE = timedelta(minutes=10)


def _site_id(text: str) -> int | None:
    if text.lower() in ("all", "none", ""):
        return None
    if not text.isdigit() or int(text) < 1:
        raise argparse.ArgumentTypeError(f"site ids are 1 or more, or 'all', not {text!r}")
    return int(text)


def _site_pair(value: str) -> tuple[int | None, int | None]:
    old, sep, new = value.partition(":")
    if not sep:
        raise argparse.ArgumentTypeError(f"use OLD:NEW (site ids, or 'all'), not {value!r}")
    return _site_id(old), _site_id(new)


def _hosts(value: str) -> list[str]:
    hosts = [host.strip().lower() for host in value.split(",") if host.strip()]
    if not hosts:
        raise argparse.ArgumentTypeError("name at least one host")
    return hosts


class Command(BaseCommand):
    help = (
        "Import redirect rules from CSV or JSON Lines in committed batches; resumable with --max-seconds. "
        "Exit code 2: stopped by --max-seconds with rows left."
    )
    requires_system_checks = []

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.exit_code = EXIT_DONE

    def create_parser(self, prog_name, subcommand, **kwargs):
        parser = super().create_parser(prog_name, subcommand, **kwargs)
        parser.__class__ = _ExitOneParser
        return parser

    def add_arguments(self, parser):
        parser.add_argument("kind", choices=KINDS, help="What to import.")
        parser.add_argument("file", help="The CSV or JSON Lines file.")
        parser.add_argument("--format", choices=("csv", "jsonl"), help="Default: from the file name.")
        parser.add_argument(
            "--mode",
            choices=("merge", "replace"),
            default="merge",
            help="merge: add and update; replace: also delete the rules the file does not hold.",
        )
        parser.add_argument("--dry-run", action="store_true", help="Check every row and count; write nothing.")
        parser.add_argument("--overwrite", action="store_true", help="Also update rules written by people.")
        parser.add_argument(
            "--batch-size", type=_positive_int, default=500, metavar="N", help="Rows per batch (≤ 500)."
        )
        parser.add_argument("--max-seconds", type=_seconds, metavar="N", help="Stop after the batch that runs out.")
        parser.add_argument("--start-row", type=_positive_int, metavar="N", help="Start at data row N (1 = first).")
        parser.add_argument("--restart", action="store_true", help="Ignore an earlier run of this file; start over.")
        parser.add_argument("--errors", metavar="FILE", help="Write every problem to FILE as CSV.")
        parser.add_argument(
            "--site-map", type=_site_pair, action="append", default=[], metavar="OLD:NEW", help="Rename a site id."
        )
        parser.add_argument(
            "--allow-external-hosts",
            type=_hosts,
            default=[],
            metavar="HOSTS",
            help="Comma-separated hosts external targets may point at ('.example.com' for subdomains, '*' for any).",
        )

    def run_from_argv(self, argv):
        super().run_from_argv(argv)
        if self.exit_code:
            sys.exit(self.exit_code)

    def handle(self, *args, **options):
        self.exit_code = EXIT_DONE
        require_redirects_app()
        from seo_suite.contrib.redirects import fileformat
        from seo_suite.contrib.redirects.importer import ImportOptions

        path = options["file"]
        fmt = options["format"] or fileformat.guess_format(path)
        if fmt is None:
            raise CommandError("Cannot tell the format from the file name: pass --format csv or --format jsonl.")
        try:
            import_options = ImportOptions(
                fmt=fmt,
                mode=options["mode"],
                dry_run=options["dry_run"],
                overwrite=options["overwrite"],
                batch_size=options["batch_size"],
                site_map=tuple(options["site_map"]),
                allowed_hosts=tuple(options["allow_external_hosts"]),
            )
        except ValueError as exc:
            raise CommandError(str(exc)) from exc
        if options["start_row"] not in (None, 1) and import_options.mode == "replace":
            raise CommandError("--start-row cannot be used with --mode replace: replace reads the file from row 1.")
        info = self._inspect(path, fileformat, import_options.fmt)
        job = self._job(info.sha256, import_options, options)
        if job is False:
            return
        try:
            self._run(path, import_options, job, options)
        finally:
            if job is not None:
                _release(job)

    # ------------------------------------------------------------------ steps

    @staticmethod
    def _inspect(path: str, fileformat, fmt: str):
        """Check the encoding and the structure of the whole file before anything is written."""
        try:
            with open(path, "rb") as stream:
                info = fileformat.inspect_file(stream)
                stream.seek(0)
                fileformat.check_structure(stream, fmt)
                return info
        except OSError as exc:
            raise CommandError(f"Cannot read {path}: {exc.strerror}.") from exc
        except fileformat.FileError as exc:
            raise CommandError(f"{path}: {exc} Nothing was imported.") from exc

    def _job(self, fingerprint: str, import_options, options):
        """The import row this run continues or starts; ``None`` in a dry run, ``False`` if already done."""
        if import_options.dry_run:
            return None
        from seo_suite.contrib.redirects.imports import command_job, new_token
        from seo_suite.contrib.redirects.models import RedirectImport

        job = None if options["restart"] else command_job(fingerprint, import_options.key())
        if job is not None and job.finished and options["start_row"] is None:
            failed = job.counts.get("errors", 0)
            self._result(
                f"Already imported ({job.finished_at:%Y-%m-%d %H:%M})"
                + (f" with {failed:,} rows not imported" if failed else "")
                + "; nothing to do. Use --restart to import it again."
            )
            self.exit_code = EXIT_FAILED if failed else EXIT_DONE
            return False
        if job is None or job.finished:
            job = RedirectImport.objects.create(
                token=new_token(),
                fingerprint=fingerprint,
                options_key=import_options.key(),
                options=import_options.as_dict(),
                original_name=str(options["file"])[-255:],
            )
        if not _claim(job):
            self._result("Another run is importing this file; this one leaves it be.")
            self.exit_code = EXIT_WORK_LEFT
            return False
        job.refresh_from_db()  # the state the last run left, not the one read before the claim
        if options["start_row"] is None and job.next_row > 1:
            self._progress(f"Continuing at row {job.next_row:,} (--restart to start over).")
        return job

    def _run(self, path: str, import_options, job, options) -> None:
        from seo_suite.contrib.redirects import fileformat
        from seo_suite.contrib.redirects.importer import Importer, RunLimits

        continuing = job is not None and job.next_row > 1 and options["start_row"] is None
        errors_file = self._open_errors(options["errors"], append=continuing)
        try:
            importer = Importer(
                lambda: open(path, "rb"),  # noqa: SIM115 - the importer closes it
                import_options,
                job=job,
                limits=RunLimits(
                    start_row=options["start_row"],
                    max_seconds=options["max_seconds"],
                    lease=LEASE if job is not None else None,
                ),
                on_problem=errors_file.write if errors_file else None,
            )
            try:
                report = importer.run()
            except fileformat.FileError as exc:
                # the whole file was read before the first batch, so it changed while it was imported
                message = f"{path}: {exc} The file changed during the import; rows before it were imported."
                raise CommandError(message) from exc
        finally:
            if errors_file:
                errors_file.close()
        self._summary(report, job)

    def _open_errors(self, name: str | None, *, append: bool):
        if not name:
            return None
        try:
            return _ProblemFile(name, append=append)
        except OSError as exc:
            raise CommandError(f"Cannot write {name}: {exc.strerror}.") from exc

    # ------------------------------------------------------------------ output

    def _summary(self, report, job) -> None:
        for problem in report.problems[:SHOWN_PROBLEMS]:
            self._progress(f"{problem.level.upper()}: {problem.message}")
        if len(report.problems) > SHOWN_PROBLEMS:
            self._progress(f"… {len(report.problems) - SHOWN_PROBLEMS:,} more (write them all with --errors FILE).")
        counts = report.counts
        verb = "would be " if report.dry_run else ""
        parts = [
            f"{counts['read']:,} rows read",
            f"{counts['created']:,} {verb}created",
            f"{counts['updated']:,} {verb}updated",
            f"{counts['unchanged']:,} unchanged",
        ]
        for name, label in (("kept", "kept (written by people; --overwrite)"), ("errors", "not imported")):
            if counts[name]:
                parts.append(f"{counts[name]:,} {label}")
        if report.sweep in ("done", "partial"):
            parts.append(f"{counts['deleted']:,} {verb}deleted")
        elif report.sweep == "skipped":
            parts.append("replace skipped (see the problems above): no rule was deleted")
        line = ", ".join(parts) + "."
        if not report.done and report.dry_run:
            # a dry run keeps no progress, so only --start-row continues it
            line += f" Stopped by --max-seconds: check the rest with --start-row {report.next_row}."
        elif not report.done:
            line += f" Stopped by --max-seconds: run the same command again, or with --start-row {report.next_row}."
        self._result(line)
        # rows left come first (cron repeats while it sees 2); then every run of the import counts
        failed = job.counts.get("errors", 0) if job is not None else counts["errors"]
        if not report.done:
            self.exit_code = EXIT_WORK_LEFT
        elif failed or report.sweep == "skipped":
            self.exit_code = EXIT_FAILED

    def _result(self, line: str) -> None:
        if self.verbosity >= 1:
            self.stdout.write(line)

    def _progress(self, line: str) -> None:
        if self.verbosity >= 1:
            self.stderr.write(line)

    @property
    def verbosity(self) -> int:
        return getattr(self, "_verbosity", 1)

    def execute(self, *args, **options):
        self._verbosity = options.get("verbosity", 1)
        return super().execute(*args, **options)


def _claim(job) -> bool:
    """Take the import for this run unless another run holds it (its lease is renewed with each batch)."""
    from django.db.models import Q
    from django.utils import timezone

    from seo_suite.contrib.redirects.models import RedirectImport

    now = timezone.now()
    free = Q(slice_until__isnull=True) | Q(slice_until__lt=now)
    return bool(RedirectImport.objects.filter(free, pk=job.pk).update(slice_until=now + LEASE))


def _release(job) -> None:
    from seo_suite.contrib.redirects.models import RedirectImport

    RedirectImport.objects.filter(pk=job.pk, slice_until=job.slice_until).update(slice_until=None)


class _ProblemFile:
    """The problems of a run as CSV (row, line, level, message), cells escaped for spreadsheets.

    A run that continues an import appends to the file the earlier runs wrote.
    """

    def __init__(self, name: str, *, append: bool = False):
        from seo_suite.contrib.redirects.fileformat import escape_cell

        self.escape = escape_cell
        new = not (append and os.path.exists(name) and os.path.getsize(name) > 0)
        self.stream = open(name, "w" if new else "a", encoding="utf-8", newline="")  # noqa: SIM115
        self.writer = csv.writer(self.stream)
        if new:
            self.writer.writerow(["row", "line", "level", "message"])

    def write(self, problem) -> None:
        self.writer.writerow([problem.row, problem.line, problem.level, self.escape(problem.message)])

    def close(self) -> None:
        self.stream.close()
