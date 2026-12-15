"""``manage.py seo_robots_presets``: list the AI crawler presets, check or refresh the live block.

::

    manage.py seo_robots_presets [--list]                   # the presets as a table
    manage.py seo_robots_presets --check [--site ID]        # findings in the live file
    manage.py seo_robots_presets --refresh [--site ID] [--dry-run]

``--check`` reports, for the robots.txt served to the site (all sites without
``--site``; a site without a file of its own is served the all-sites file): damaged
block markers, a hand-edited block and tokens in the block that are no longer in the
preset list. A data file reviewed more than a year ago, and entries added to the list
after the block was written, are mentioned but are not findings: the first is the
system check ``seo_suite.I030``, and a release never blocks a crawler nobody ticked.

``--refresh`` publishes a new version of the scope's active file (exactly that scope:
all sites without ``--site``) whose managed block is regenerated from the current data:
the same tokens, unknown ones dropped. It changes at most two rows in one transaction,
goes through ``RobotsTxt.activate()``, and does nothing when the block is already
current, so it is safe to repeat and to run twice at once (on PostgreSQL and MySQL the
second copy waits for the first and then finds nothing to do; SQLite cannot lock rows,
so there the second copy may stop with "database is locked" and exit 1, changing
nothing). ``--dry-run`` prints the diff and changes nothing.

Exit codes: 0 done, nothing to do or no findings; 1 findings (``--check``) or failure,
usage errors included. ``call_command`` callers read ``exit_code`` on the command
instance. Results go to stdout, errors to stderr; ``--verbosity 0`` prints nothing.
"""

from __future__ import annotations

import argparse
import difflib
import sys

from django.core.management.base import BaseCommand, CommandError, CommandParser
from django.db import DatabaseError, IntegrityError, router, transaction

from ... import ai_crawlers
from ...models import RobotsTxt

EXIT_DONE = 0
EXIT_FAILED = 1

CREATED_BY = "seo_robots_presets"


class _ExitOneParser(CommandParser):
    """Usage errors exit with 1, not argparse's 2 (2 means "work left" for the package's commands)."""

    def error(self, message):
        if self.called_from_command_line:
            self.print_usage(sys.stderr)
            self.exit(EXIT_FAILED, f"{self.prog}: error: {message}\n")
        super().error(message)


def _site_id(value: str) -> int:
    try:
        number = int(value)
    except ValueError:
        number = 0
    if number < 1:
        raise argparse.ArgumentTypeError(f"must be a site ID of 1 or more, not {value!r}")
    return number


class Command(BaseCommand):
    help = "List the AI crawler presets, check the live robots.txt block, or refresh it from the current data."
    requires_system_checks = []

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.exit_code = EXIT_DONE

    def create_parser(self, prog_name, subcommand, **kwargs):
        parser = super().create_parser(prog_name, subcommand, **kwargs)
        parser.__class__ = _ExitOneParser
        return parser

    def add_arguments(self, parser):
        mode = parser.add_mutually_exclusive_group()
        mode.add_argument("--list", action="store_true", help="Print the presets as a table (the default).")
        mode.add_argument("--check", action="store_true", help="Report problems in the live block; exit 1 if any.")
        mode.add_argument(
            "--refresh", action="store_true", help="Publish a new version with the block regenerated from the data."
        )
        parser.add_argument(
            "--site", type=_site_id, metavar="ID", help="Site ID of the robots.txt (default: the all-sites file)."
        )
        parser.add_argument("--dry-run", action="store_true", help="With --refresh: print the diff, change nothing.")

    def run_from_argv(self, argv):
        super().run_from_argv(argv)
        if self.exit_code:
            sys.exit(self.exit_code)

    def handle(self, *args, **options):
        self.exit_code = EXIT_DONE
        self.verbosity = options["verbosity"]
        if options["dry_run"] and not options["refresh"]:
            raise CommandError("--dry-run is only used with --refresh.")
        if options["site"] is not None and not (options["check"] or options["refresh"]):
            raise CommandError("--site is only used with --check or --refresh.")
        try:
            data = ai_crawlers.presets()
        except Exception as exc:  # noqa: BLE001 - a broken install is reported, not a traceback
            self._fail(f"The AI crawler data file cannot be used: {exc}")
            return
        if options["check"]:
            self._check(data, options["site"])
        elif options["refresh"]:
            self._refresh(data, options["site"], dry_run=options["dry_run"])
        else:
            self._list(data)

    # ------------------------------------------------------------------ output

    def _out(self, text: str) -> None:
        if self.verbosity > 0:
            self.stdout.write(text)

    def _fail(self, text: str) -> None:
        self.exit_code = EXIT_FAILED
        if self.verbosity > 0:
            self.stderr.write(text)

    # ------------------------------------------------------------------ --list

    def _list(self, data: ai_crawlers.CrawlerPresets) -> None:
        header = ("TOKEN", "OPERATOR", "PURPOSE", "KIND", "ROBOTS.TXT", "REVIEWED", "SOURCE")
        rows = [header] + [
            (
                crawler.token,
                crawler.operator,
                crawler.purpose + (" (unverified)" if "purpose" in crawler.unverified else ""),
                crawler.kind,
                "yes" if crawler.honours_robots is True else str(crawler.honours_robots),
                crawler.last_reviewed.isoformat(),
                crawler.source,
            )
            for crawler in data.crawlers
        ]
        widths = [max(len(row[column]) for row in rows) for column in range(len(header) - 1)]
        for row in rows:
            cells = [cell.ljust(width) for cell, width in zip(row, widths, strict=False)]
            self._out("  ".join([*cells, row[-1]]))
        self._out(f"Data reviewed {data.reviewed.isoformat()}.")

    # ------------------------------------------------------------------ --check

    def _check(self, data: ai_crawlers.CrawlerPresets, site_id: int | None) -> None:
        findings: list[str] = []
        if ai_crawlers.is_stale(data):
            self._out(
                f"Note: the crawler data was last reviewed on {data.reviewed.isoformat()}, more than a year ago; "
                "upgrade django-seo-suite."
            )
        row = RobotsTxt.get_active(site_id)
        if row is None:
            self._report(findings, f"No active robots.txt for {_scope(site_id)}; nothing to check.")
            return
        scope = _scope(row.site_id)
        if row.site_id != site_id:
            scope += f" (served to {_scope(site_id)}, which has no file of its own)"
        try:
            block = ai_crawlers.parse_block(row.content)
        except ai_crawlers.BlockError as exc:
            findings.append(f"v{row.version}: {exc}")
            block = None
        if block is not None:
            findings += self._block_findings(data, block, row)
            new = sorted(ai_crawlers.new_since(data, block))
            if new:
                self._out(f"Not blocked, added to the presets after this block was written: {', '.join(new)}.")
        self._report(findings, f"robots.txt v{row.version} for {scope}: no findings.")

    @staticmethod
    def _block_findings(data, block: ai_crawlers.ManagedBlock, row: RobotsTxt) -> list[str]:
        findings = [
            f"v{row.version}: {token} is in the managed block but no longer in the presets; "
            "--refresh removes it."
            for token in block.tokens
            if data.get(token) is None
        ]
        if block.hand_edited:
            findings.append(f"v{row.version}: the managed block was edited by hand; --refresh rewrites it.")
        return findings

    def _report(self, findings: list[str], clean: str) -> None:
        for finding in findings:
            self._out(finding)
        if findings:
            self.exit_code = EXIT_FAILED
        else:
            self._out(clean)

    # ------------------------------------------------------------------ --refresh

    def _refresh(self, data: ai_crawlers.CrawlerPresets, site_id: int | None, *, dry_run: bool) -> None:
        using = router.db_for_write(RobotsTxt)
        try:
            with transaction.atomic(using=using):
                # Lock the scope, then read: a second copy running at once waits here and,
                # once the first has published, finds the block current and does nothing.
                RobotsTxt._lock_scope(site_id, using)
                row = RobotsTxt.objects.using(using).filter(site_id=site_id, is_active=True).first()
                new_content = self._refreshed_content(data, row, site_id)
                if new_content is None:
                    return
                self._out(_diff(row, new_content))
                if dry_run:
                    self._out("Dry run: nothing published.")
                    return
                version = RobotsTxt(
                    content=new_content,
                    site_id=site_id,
                    label="AI crawler presets refreshed",
                    note=f"Managed block regenerated from the crawler data of {data.reviewed.isoformat()}.",
                    created_by=CREATED_BY,
                )
                version.save(using=using)
                version.activate(CREATED_BY)
        except IntegrityError:
            self._fail("Another version was published at the same time; nothing was published. Run it again.")
            return
        except DatabaseError as exc:
            self._fail(f"Database error; nothing was published: {exc}")
            return
        self._out(f"Published robots.txt v{version.version} for {_scope(site_id)}.")

    def _refreshed_content(self, data, row: RobotsTxt | None, site_id: int | None) -> str | None:
        """The refreshed content, or ``None`` (with a message) when there is nothing to do."""
        if row is None:
            self._out(f"No active robots.txt for {_scope(site_id)}; nothing to refresh.")
            return None
        try:
            block = ai_crawlers.parse_block(row.content)
        except ai_crawlers.BlockError as exc:
            self._fail(f"v{row.version}: {exc} Fix it in the admin; nothing was published.")
            return None
        if block is None:
            self._out(f"robots.txt v{row.version} has no managed block; nothing to refresh.")
            return None
        tokens = [crawler.token for token in block.tokens if (crawler := data.get(token)) is not None]
        content = ai_crawlers.replace_block(row.content, tokens)
        # Line endings alone are not worth a new version (--check does not count them either).
        if _lf(content) == _lf(row.content):
            self._out(f"robots.txt v{row.version}: the managed block is current; nothing to do.")
            return None
        return content


def _lf(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _scope(site_id: int | None) -> str:
    return "all sites" if site_id is None else f"site {site_id}"


def _diff(row: RobotsTxt, new_content: str) -> str:
    lines = difflib.unified_diff(
        row.content.splitlines(),
        new_content.splitlines(),
        fromfile=f"robots.txt v{row.version}",
        tofile="refreshed",
        lineterm="",
    )
    return "\n".join(lines)
