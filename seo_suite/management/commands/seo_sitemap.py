"""``manage.py seo_sitemap``: sitemap tools.

::

    manage.py seo_sitemap build --output DIR [--base-url URL] [--section NAME ...]
                                [--max-seconds N] [--gzip] [--dry-run] [--hidden]
    manage.py seo_sitemap secret [--length N]
    manage.py seo_sitemap explain URL-OR-PATH [--site ID] [--language xx] [--section NAME ...]
                                  [--max-seconds N] [--limit N] [--json] [--show-hidden]
    manage.py seo_sitemap coverage [--site ID] [--section NAME ...] [--max-seconds N] [--limit N]
                                   [--format text|json|jsonl] [--examples N] [--show-hidden]

``build`` writes the index and the page files of ``SEO_SUITE["SITEMAPS"]`` into
``DIR`` (see ``seo_suite.sitemaps.build``). ``--base-url`` is the URL ``DIR`` is
served under (default: ``https://<CANONICAL_DOMAIN>/`` or the current ``Site``).
``--hidden`` builds only the sections hidden by ``SEO_SUITE["SITEMAP_HIDDEN"]``
into a directory the site serves under the secret folder; ``--base-url`` (the
secret URL) is then required and the output directory is not printed.
``secret`` prints a random folder name for ``SITEMAP_HIDDEN["secret_path"]``.

``explain`` says why one URL is in or out of the sitemap: the section that
holds its item, one verdict per sitemap rule in the order they run, and the
``<loc>``, ``lastmod``, images and page it would get (``seo_suite.sitemaps.explain``).
A full URL is cut to its path; an unknown host is an error; nothing is fetched.
``coverage`` counts every section's URLs by status (listed, or the rule that left
them out) with example paths; ``--format jsonl`` streams one line per URL.
Both are read-only (a write by the project's sitemap code stops them with exit
code 1) and list hidden sections, or print their paths, only with ``--show-hidden``.

Exit codes: 0 done; 1 failed (a configuration or usage error, or a section or
page that could not be written; for ``explain`` a bad URL, host, site or
language); 2 stopped by ``--max-seconds`` (or ``--limit``) with work left (for
``build`` the next run writes the oldest files first; cron can ignore 2). Two overlapping runs
are harmless: every file is replaced atomically. ``call_command`` callers read
the code from the command instance's ``exit_code``. Progress goes to stderr,
the result to stdout; ``--verbosity 0`` prints nothing.
"""

from __future__ import annotations

import argparse
import sys

from django.core.management.base import BaseCommand, CommandParser

from ...sitemaps.build import BuildError, BuildOptions, SitemapBuilder, default_base_url
from ...sitemaps.hidden import DEFAULT_SECRET_LENGTH, SECRET_LENGTH_RANGE, generate_secret_path
from ._sitemap_explain import (
    EXIT_DONE,
    EXIT_FAILED,
    EXIT_WORK_LEFT,
    add_coverage_arguments,
    add_explain_arguments,
    run_coverage,
    run_explain,
)


class _ExitOneParser(CommandParser):
    """Usage errors exit with 1, not argparse's 2: 2 means "work left" and cron may ignore it."""

    def error(self, message):
        if self.called_from_command_line:
            self.print_usage(sys.stderr)
            self.exit(EXIT_FAILED, f"{self.prog}: error: {message}\n")
        super().error(message)


def _length(value: str) -> int:
    try:
        number = int(value)
    except ValueError:
        number = 0
    low, high = SECRET_LENGTH_RANGE
    if not low <= number <= high:
        raise argparse.ArgumentTypeError(f"must be a whole number from {low} to {high}, not {value!r}")
    return number


def _seconds(value: str) -> float:
    try:
        number = float(value)
    except ValueError:
        number = -1.0
    if not number > 0 or number == float("inf"):
        raise argparse.ArgumentTypeError(f"must be a number of seconds above 0, not {value!r}")
    return number


class Command(BaseCommand):
    help = (
        "Sitemap tools. 'build' writes the sitemap index and its pages as static files. "
        "Exit code 2: stopped by --max-seconds with files left."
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
        subcommands = parser.add_subparsers(dest="action", required=True, parser_class=_ExitOneParser)
        build = subcommands.add_parser("build", help="Write sitemap.xml and the page files into a directory.")
        build.add_argument("--output", required=True, metavar="DIR", help="Directory the files are written to.")
        build.add_argument(
            "--base-url", metavar="URL", help="URL the directory is served under (default: the canonical domain)."
        )
        build.add_argument(
            "--section", action="append", dest="sections", metavar="NAME", help="Only this section (repeatable)."
        )
        build.add_argument(
            "--max-seconds",
            type=_seconds,
            metavar="N",
            help="Stop after the page that runs out of time; exit code 2 if files are left.",
        )
        build.add_argument("--gzip", action="store_true", help="Write the page files gzip-compressed (.xml.gz).")
        build.add_argument("--dry-run", action="store_true", help="List the files that would be written.")
        build.add_argument(
            "--hidden",
            action="store_true",
            help="Build only the hidden sections (SITEMAP_HIDDEN); needs --base-url, the secret URL.",
        )
        secret = subcommands.add_parser("secret", help="Print a random folder name for SITEMAP_HIDDEN['secret_path'].")
        secret.add_argument(
            "--length", type=_length, default=DEFAULT_SECRET_LENGTH, help="Characters, 16 to 128 (default 24)."
        )
        # --- explain and coverage (read-only) ---
        add_explain_arguments(
            subcommands.add_parser("explain", help="Explain why one URL is in or out of the sitemap (read-only)."),
            _seconds,
        )
        add_coverage_arguments(
            subcommands.add_parser("coverage", help="Count every section's URLs by status, with examples (read-only)."),
            _seconds,
        )

    def run_from_argv(self, argv):
        super().run_from_argv(argv)
        if self.exit_code:
            sys.exit(self.exit_code)

    def handle(self, *args, **options):
        self.exit_code = EXIT_DONE
        self.verbosity = options["verbosity"]
        if options["action"] == "build":
            self.exit_code = self._build(options)
        elif options["action"] == "secret":
            self.stdout.write(generate_secret_path(options["length"]))
        elif options["action"] == "explain":
            self.exit_code = run_explain(self, options)
        elif options["action"] == "coverage":
            self.exit_code = run_coverage(self, options)

    def _say(self, message: str, *, level: int = 1, err: bool = False) -> None:
        if self.verbosity >= level:
            (self.stderr if err else self.stdout).write(message)

    @staticmethod
    def _builder(options) -> SitemapBuilder:
        if options["hidden"] and not options["base_url"]:
            raise BuildError("--hidden needs --base-url: the secret URL the output directory is served under")
        base_url = options["base_url"] or default_base_url()
        if not base_url:
            raise BuildError("no --base-url given and neither CANONICAL_DOMAIN nor django.contrib.sites is set")
        return SitemapBuilder(
            options["output"],
            base_url,
            BuildOptions(
                sections=tuple(options["sections"] or ()),
                compress=options["gzip"],
                max_seconds=options["max_seconds"],
                dry_run=options["dry_run"],
                hidden=options["hidden"],
            ),
        )

    def _build(self, options) -> int:
        try:
            builder = self._builder(options)
            result = builder.run()
        except (BuildError, OSError) as exc:
            if isinstance(exc, OSError) and options["hidden"]:
                exc = exc.strerror or type(exc).__name__  # the path may hold the secret folder
            self._say(f"seo_sitemap build: {exc}", err=True)
            return EXIT_FAILED
        verb = "Would write" if result.dry_run else "Wrote"
        where = "" if options["hidden"] else f" to {builder.output}"  # the hidden directory may hold the secret
        self._say(f"{verb} {len(result.written)} file(s){where}.")
        for name in result.written:
            self._say(f"  {name}", level=2, err=True)
        if result.removed:
            self._say(f"{'Would remove' if result.dry_run else 'Removed'} {len(result.removed)} stale file(s).")
        if result.failed:
            self._say(f"Failed: {', '.join(result.failed)} (see the seo_suite log).", err=True)
            return EXIT_FAILED
        if result.pending:
            self._say(f"{len(result.pending)} page file(s) left for the next run.")
            return EXIT_WORK_LEFT
        return EXIT_DONE
