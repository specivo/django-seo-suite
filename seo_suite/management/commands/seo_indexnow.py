"""``manage.py seo_indexnow``: IndexNow key, submissions and the queue.

::

    manage.py seo_indexnow genkey                       # print a new random key (never stored)
    manage.py seo_indexnow submit URL [URL ...]         # post these URLs (own hosts only)
    manage.py seo_indexnow submit --since 2026-12-01T00:00 [--section NAME ...]
    manage.py seo_indexnow submit --since-minutes 60    # what the public sitemap lists, changed since
    manage.py seo_indexnow send                         # the queue (seo_suite.contrib.indexnow)
    manage.py seo_indexnow status

``submit`` and ``send`` take ``--max-seconds N`` (default: 60 for ``send``, 300
for ``submit --since``) and ``--dry-run``. ``submit`` needs no table; ``send``
and ``status`` need ``seo_suite.contrib.indexnow``.

Exit codes: 0 done, nothing to do, or the endpoint asked to wait (the queue
retries); 1 failed (not configured, key rejected, usage errors, ``submit``
stopped by an error); 2 stopped by ``--max-seconds`` with work left.
``call_command`` callers read ``exit_code``. The key is never printed except by ``genkey``.
"""

from __future__ import annotations

import argparse
import secrets
import sys
import time
from datetime import datetime, timedelta

from django.apps import apps
from django.core.management.base import BaseCommand, CommandParser
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime

from ...indexnow.config import indexnow_config

EXIT_DONE = 0
EXIT_FAILED = 1
EXIT_WORK_LEFT = 2
#: ``submit --since`` stops after this many seconds unless ``--max-seconds`` says otherwise.
DEFAULT_SUBMIT_SECONDS = 300

_APP = "seo_suite.contrib.indexnow"


class _ExitOneParser(CommandParser):
    """Usage errors exit with 1, not argparse's 2: 2 means "work left" and cron may ignore it."""

    def error(self, message):
        if self.called_from_command_line:
            self.print_usage(sys.stderr)
            self.exit(EXIT_FAILED, f"{self.prog}: error: {message}\n")
        super().error(message)


def _seconds(value: str) -> float:
    try:
        number = float(value)
    except ValueError:
        number = -1.0
    if not number > 0 or number == float("inf"):
        raise argparse.ArgumentTypeError(f"must be a number of seconds above 0, not {value!r}")
    return number


#: ``--since-minutes`` at most: ten years.
MAX_SINCE_MINUTES = 10 * 366 * 24 * 60


def _minutes(value: str) -> int:
    if not (value.isascii() and value.isdigit()) or not 1 <= int(value) <= MAX_SINCE_MINUTES:
        raise argparse.ArgumentTypeError(
            f"must be a whole number of minutes from 1 to {MAX_SINCE_MINUTES}, not {value!r}"
        )
    return int(value)


def _moment(value: str) -> datetime:
    """An ISO 8601 date or datetime; a naive one is in the current time zone."""
    moment = parse_datetime(value)
    if moment is None:
        day = parse_date(value)
        if day is None:
            raise argparse.ArgumentTypeError(f"must be an ISO 8601 date or datetime, not {value!r}")
        moment = datetime(day.year, day.month, day.day)
    if timezone.is_naive(moment):
        moment = timezone.make_aware(moment)
    return moment


class Command(BaseCommand):
    help = "IndexNow: genkey, submit URLs or recent changes, send the queue, status. Exit code 2: work left."
    requires_system_checks = []

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.exit_code = EXIT_DONE

    def create_parser(self, prog_name, subcommand, **kwargs):
        parser = super().create_parser(prog_name, subcommand, **kwargs)
        parser.__class__ = _ExitOneParser
        return parser

    def add_arguments(self, parser):
        actions = parser.add_subparsers(dest="action", required=True, parser_class=_ExitOneParser)
        actions.add_parser("genkey", help="Print a new random key for SEO_SUITE['INDEXNOW']['KEY'].")
        submit = actions.add_parser("submit", help="Post URLs, or the listed URLs of items changed since a time.")
        submit.add_argument("urls", nargs="*", metavar="URL", help="Absolute URLs on the site's own hosts.")
        since = submit.add_mutually_exclusive_group()
        since.add_argument("--since", type=_moment, metavar="ISO", help="Items whose lastmod is at or after this.")
        since.add_argument("--since-minutes", type=_minutes, metavar="N", help="Items changed in the last N minutes.")
        submit.add_argument(
            "--section", action="append", dest="sections", metavar="NAME", help="Only this public section (repeatable)."
        )
        send = actions.add_parser("send", help="Post the queued changes (needs seo_suite.contrib.indexnow).")
        for sub in (submit, send):
            sub.add_argument(
                "--max-seconds", type=_seconds, metavar="N", help="Stop after N seconds; exit 2 if work is left."
            )
            sub.add_argument("--dry-run", action="store_true", help="Report what would be sent; send nothing.")
        actions.add_parser("status", help="Configuration and queue counts (the key is not printed).")

    def run_from_argv(self, argv):
        super().run_from_argv(argv)
        if self.exit_code:
            sys.exit(self.exit_code)

    def handle(self, *args, **options):
        self.exit_code = EXIT_DONE
        self.verbosity = options["verbosity"]
        action = options["action"]
        if action == "genkey":
            self.stdout.write(secrets.token_hex(16))
            return
        handler = {"submit": self._submit, "send": self._send, "status": self._status}[action]
        self.exit_code = handler(options)

    def _say(self, message: str, *, err: bool = False) -> None:
        if self.verbosity >= 1:
            (self.stderr if err else self.stdout).write(message)

    def _configured(self) -> bool:
        if indexnow_config().enabled:
            return True
        self._say("IndexNow is not configured: set SEO_SUITE['INDEXNOW']['KEY'] (see 'manage.py check').", err=True)
        return False

    # -- submit ------------------------------------------------------------------------------------
    def _submit(self, options) -> int:
        from ...indexnow.submit import Submitter

        since = options["since"]
        if options["since_minutes"]:
            since = timezone.now() - timedelta(minutes=options["since_minutes"])
        if bool(options["urls"]) == bool(since):
            self._say("Give URLs or --since/--since-minutes (not both).", err=True)
            return EXIT_FAILED
        if not self._configured():
            return EXIT_FAILED
        submitter = Submitter(indexnow_config(), dry_run=options["dry_run"])
        if options["urls"]:
            submitter.add(options["urls"])
        elif not self._add_changed(submitter, since, options):
            return EXIT_FAILED
        return self._submit_result(submitter.flush())

    def _add_changed(self, submitter, since, options) -> bool:
        """Add the listed URLs of items changed since ``since``; ``False`` on a usage problem."""
        from ...indexnow.building import default_site, public_sections
        from ...indexnow.submit import submit_changed

        site = default_site()
        if site is None:
            self._say("No host: set SEO_SUITE['CANONICAL_DOMAIN'] or install django.contrib.sites.", err=True)
            return False
        sections = public_sections()
        wanted = options["sections"] or ()
        unknown = sorted(set(wanted) - set(sections))
        if unknown:
            self._say(f"Unknown or hidden section(s): {', '.join(unknown)}.", err=True)
            return False
        if wanted:
            sections = {name: sitemap for name, sitemap in sections.items() if name in wanted}
        max_seconds = options["max_seconds"] or DEFAULT_SUBMIT_SECONDS
        deadline = time.monotonic() + max_seconds
        submitter.pacer.deadline = deadline
        for skipped in submit_changed(sections, since, site, submitter, deadline=deadline):
            self._say(f"Skipped section {skipped}.", err=True)
        return True

    def _submit_result(self, report) -> int:
        verb = "Would submit" if report.dry_run else "Submitted"
        hosts = ", ".join(f"{host}: {count}" for host, count in sorted(report.by_host.items())) or "none"
        self._say(f"{verb} {report.sent} URL(s) in {report.batches} request(s) ({hosts}); {report.dropped} dropped.")
        if report.rejected:
            self._say(f"{report.rejected} URL(s) refused by the endpoint (HTTP 400/422).", err=True)
        if report.failure is not None:
            status = report.failure.status if report.failure.status is not None else report.failure.error
            self._say(f"Stopped: the endpoint answered {status}. Try again later.", err=True)
            return EXIT_FAILED
        if report.rejected:
            return EXIT_FAILED
        if report.limit_reached:
            self._say("Stopped after the maximum number of requests per run; run it again for the rest.")
        elif report.out_of_time:
            self._say("Stopped: the pause before the next request would pass --max-seconds; run it again for the rest.")
        return EXIT_WORK_LEFT if report.work_left else EXIT_DONE

    # -- the queue --------------------------------------------------------------------------------
    def _need_app(self) -> bool:
        if apps.is_installed(_APP):
            return True
        self._say(f"'send' and 'status' need {_APP} in INSTALLED_APPS.", err=True)
        return False

    def _send(self, options) -> int:
        if not self._need_app() or not self._configured():
            return EXIT_FAILED
        from ...contrib.indexnow.sending import Outcome, send

        max_seconds = options["max_seconds"] if options["max_seconds"] else 60
        report = send(max_seconds=max_seconds, dry_run=options["dry_run"])
        if report.batches == 0 and report.outcome is Outcome.NOTHING:
            self._say("Nothing to send.")
            return report.exit_code
        verb = "Would send" if report.dry_run else "Sent"
        self._say(
            f"{verb} {report.urls_sent} URL(s) in {report.requests or report.batches} request(s); "
            f"{report.rows_done} change(s) done, {report.urls_dropped} URL(s) dropped, "
            f"{report.urls_rejected} refused, {report.rows_given_up} given up, {report.rows_expired} expired."
        )
        if report.outcome is Outcome.BACKED_OFF:
            when = f" retry from {report.retry_at.isoformat(timespec='minutes')}" if report.retry_at else ""
            self._say(f"The endpoint asked to wait or did not answer;{when or ' the failed changes were dropped'}.")
        if report.outcome is Outcome.OUT_OF_TIME:
            self._say("The batch took too long; the rest is left for the next run.")
        if report.outcome is Outcome.REQUEST_LIMIT:
            self._say("Stopped after the maximum number of requests per run; the rest is left for the next run.")
        if report.outcome is Outcome.KEY_REJECTED:
            self._say("The endpoint says the key is not valid (HTTP 403): is the key file served?", err=True)
        return report.exit_code

    def _status(self, options) -> int:
        from ...indexnow.building import key_file_path

        config = indexnow_config()
        self._say(f"IndexNow: {'on' if config.enabled else 'off'}; endpoint {config.endpoint}.")
        if config.enabled:
            path = key_file_path(config)
            served = "not routed" if path is None else ("/<KEY>.txt" if path == f"/{config.key}.txt" else "elsewhere")
            self._say(f"Key: {len(config.key)} characters; key file {served}.")
        if not apps.is_installed(_APP):
            self._say(f"Queue: {_APP} is not installed.")
            return EXIT_DONE
        from ...contrib.indexnow.models import PendingUrl

        now = timezone.now()
        rows = PendingUrl.objects
        self._say(
            f"Queue: {rows.count()} row(s); {rows.filter(next_attempt_at__lte=now).count()} due, "
            f"{rows.filter(next_attempt_at__gt=now).count()} waiting to retry, "
            f"{rows.filter(claimed_until__gt=now).count()} being sent."
        )
        return EXIT_DONE
