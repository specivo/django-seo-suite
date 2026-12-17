"""``manage.py seo_compare BEFORE AFTER``: compare two snapshots, or a crawl export with a snapshot.

::

    manage.py seo_compare before.jsonl after.jsonl
    manage.py seo_compare internal_html.csv after.jsonl --format csv --output differences.csv
    manage.py seo_compare before.jsonl after.jsonl --fail-on critical   # a deploy gate

Both sides are sorted on disk and merged, so memory stays flat at any size. The
readable report groups differences by kind and URL pattern; ``--format csv|json|jsonl``
streams every difference. Exit codes: 0 nothing at or above ``--fail-on`` (default
``critical``), 1 something is, 2 the inputs could not be compared.
"""

from __future__ import annotations

import sys
from pathlib import Path

from django.core.management.base import CommandError

from ...adoption.command import AdoptionCommand, positive_int
from ...adoption.compare import diff_records, missing_event
from ...adoption.readers import FORMATS, InputError
from ...adoption.report import EventWriter, Summary, render_text
from ...adoption.sides import SortedSides, SortOptions
from ...adoption.sources import url_pattern


class Command(AdoptionCommand):
    help = (
        "Compare the SEO output of two snapshots (or a Screaming Frog / CSV crawl export and a snapshot). "
        "Exit code 1 when a difference at or above --fail-on is found."
    )
    usage_exit = 2

    def add_arguments(self, parser):
        parser.add_argument("before", help="Snapshot or crawl export of the site before the change.")
        parser.add_argument("after", help="Snapshot or crawl export after the change.")
        parser.add_argument("--before-format", default="auto", choices=FORMATS)
        parser.add_argument("--after-format", default="auto", choices=FORMATS)
        parser.add_argument("--columns", help="Column map for a generic CSV: title=Page Title,... or a JSON file.")
        parser.add_argument("--match-host", action="store_true", help="Match URLs by host too, not only path.")
        parser.add_argument("--ignore-missing", action="store_true", help="Do not report URLs found on one side.")
        parser.add_argument("--format", default="text", choices=["text", "csv", "json", "jsonl"])
        parser.add_argument("--output", "-o", help="File for --format csv/json/jsonl (default: standard output).")
        parser.add_argument(
            "--fail-on", default="critical", choices=["critical", "warning", "info", "never"],
            help="Exit code 1 when a difference of this severity or worse is found (default: critical).",
        )  # fmt: skip
        parser.add_argument("--groups", type=positive_int, default=200, help="Groups shown in the report (200).")
        parser.add_argument("--tmp-dir", help="Directory for the sort's temporary files.")
        parser.add_argument(
            "--allow-incomplete",
            action="store_true",
            help="Accept a snapshot that was stopped before the end (otherwise exit 2).",
        )

    def handle(self, *args, **options):
        for name in ("before", "after"):
            if not Path(options[name]).is_file():
                raise CommandError(f"{options[name]}: no such file", returncode=2)
        try:
            summary, sides = self._compare(options)
        except (InputError, OSError) as exc:
            raise CommandError(str(exc), returncode=2) from None
        report = render_text(summary, before_info=sides.before, after_info=sides.after, limit=options["groups"])
        if options["format"] == "text" or options["output"]:
            self.result(report.rstrip("\n"))
        elif self.verbosity:
            self.stderr.write(report.rstrip("\n"))
        if options["fail_on"] != "never" and summary.at_least(options["fail_on"]):
            self.exit_code = 1

    def _compare(self, options):
        with SortedSides(options["before"], options["after"], sort_options(options)) as sides:
            self.progress(f"Sorted {sides.before.records:,} and {sides.after.records:,} records.", force=True)
            sides.check_comparable(allow_incomplete=options["allow_incomplete"])
            summary = Summary()
            writer, handle = self._writer(options)
            try:
                self._walk(sides, summary, writer, options["ignore_missing"])
            finally:
                if writer is not None:
                    writer.close()
                if handle is not None and handle is not sys.stdout:
                    handle.close()
            return summary, sides

    def _writer(self, options):
        if options["format"] == "text":
            return None, None
        if options["output"]:
            handle = open(options["output"], "w", encoding="utf-8", newline="")  # noqa: SIM115 - closed in _compare
            return EventWriter(handle, options["format"]), handle
        return EventWriter(_Unterminated(self.stdout), options["format"]), None

    def _walk(self, sides, summary: Summary, writer, ignore_missing: bool) -> None:
        ctx = sides.context(url_pattern_of)
        for before, after in sides.pairs():
            events = diff_records(before, after, ctx)
            if (before is None or after is None) and not ignore_missing:
                events.append(missing_event(before, after, ctx))
            summary.add(events)
            if writer is not None:
                for event in events:
                    writer.write(event)
            if summary.urls % 50_000 == 0:
                self.progress(f"Compared {summary.urls:,} URLs.")


def sort_options(options: dict, *, reusable: bool = False) -> SortOptions:
    """The :class:`SortOptions` of the shared command-line options."""
    columns = options.get("columns")
    return SortOptions(
        before={"input_format": options["before_format"], "columns": columns},
        after={"input_format": options["after_format"], "columns": columns},
        match_host=options["match_host"],
        tmp_dir=options["tmp_dir"],
        reusable=reusable,
    )


class _Unterminated:
    """``OutputWrapper`` without the newline it adds to every write (the writers add their own)."""

    def __init__(self, wrapper):
        self.wrapper = wrapper

    def write(self, text: str) -> None:
        self.wrapper.write(text, ending="")


def url_pattern_of(url: str) -> str:
    """The URL pattern of a record without one: the project's route, else a guess."""
    from ...adoption.sources import request_target

    found = request_target(url)
    return url_pattern(found[1]) if found else ""
