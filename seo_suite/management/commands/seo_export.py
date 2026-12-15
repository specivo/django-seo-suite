"""``manage.py seo_export redirects [-o FILE] [--format csv|jsonl] [--site N] [--auto-only|--manual-only]``.

Writes the redirect rules as CSV or JSON Lines, streamed in primary-key order
(memory does not grow with the number of rules). Without ``-o`` the file goes to
stdout. Exit codes: 0 done, 1 failed (also usage errors).
"""

from __future__ import annotations

import argparse

from django.apps import apps
from django.core.management.base import BaseCommand, CommandError

from .seo_purge import _ExitOneParser

KINDS = ("redirects",)
REDIRECTS_APP = "seo_suite.contrib.redirects"


def _site(value: str) -> int:
    if not value.isdigit() or int(value) < 1:
        raise argparse.ArgumentTypeError(f"must be a site id of 1 or more, not {value!r}")
    return int(value)


def require_redirects_app() -> None:
    if not apps.is_installed(REDIRECTS_APP):
        raise CommandError(f"Redirects are exported and imported by {REDIRECTS_APP}: add it to INSTALLED_APPS.")


class Command(BaseCommand):
    help = "Export SEO data (redirect rules) as CSV or JSON Lines."
    requires_system_checks = []

    def create_parser(self, prog_name, subcommand, **kwargs):
        parser = super().create_parser(prog_name, subcommand, **kwargs)
        parser.__class__ = _ExitOneParser
        return parser

    def add_arguments(self, parser):
        parser.add_argument("kind", choices=KINDS, help="What to export.")
        parser.add_argument("-o", "--output", metavar="FILE", help="Write to FILE instead of stdout.")
        parser.add_argument("--format", choices=("csv", "jsonl"), help="Default: from the file name, else csv.")
        parser.add_argument("--site", type=_site, help="Only the rules of this site id (not the all-sites rules).")
        only = parser.add_mutually_exclusive_group()
        only.add_argument("--auto-only", action="store_true", help="Only rules created automatically.")
        only.add_argument("--manual-only", action="store_true", help="Only rules written by people.")

    def handle(self, *args, **options):
        require_redirects_app()
        from seo_suite.contrib.redirects import fileformat
        from seo_suite.contrib.redirects.exporter import export_lines, rules_queryset

        output = options["output"]
        fmt = options["format"] or (fileformat.guess_format(output) if output else None) or fileformat.CSV
        auto = True if options["auto_only"] else False if options["manual_only"] else None
        queryset = rules_queryset(site=options["site"], auto=auto)
        count = 0
        try:
            stream = open(output, "w", encoding="utf-8", newline="") if output else None  # noqa: SIM115
        except OSError as exc:
            raise CommandError(f"Cannot write {output}: {exc.strerror}.") from exc
        try:
            for count, line in enumerate(export_lines(queryset, fmt)):  # noqa: B007 - lines after the header = rules
                if stream:
                    stream.write(line)
                else:
                    self.stdout.write(line, ending="")
        finally:
            if stream:
                stream.close()
        if output and options["verbosity"]:
            self.stdout.write(f"{count:,} redirect rules written to {output} ({fmt}).")
