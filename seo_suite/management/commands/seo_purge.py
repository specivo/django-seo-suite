"""``manage.py seo_purge``: empty or prune the tables that grow, in small committed batches.

::

    manage.py seo_purge <target> (--all | --older-than DAYS | --over-cap)
    manage.py seo_purge --retention        # every target by its own retention setting (cron)

    manage.py seo_purge --list             # targets, row counts, retention

A target with evictable rows (the 404 log) has them purged while it is at its
row cap: after the retention purge with ``--retention`` (also when retention is
off), and before the trim with ``--over-cap``, which trims nothing while
evictable rows are left.

Options: ``--batch-size N``, ``--sleep SECONDS``, ``--max-seconds N``,
``--dry-run``, ``--no-input``.

Exit codes: 0 done or nothing to do; 1 failed (including usage errors);
2 stopped by ``--max-seconds`` with work left (cron can ignore it and finish
on the next run). With ``--retention`` a failing target is reported and the
others still run; the exit code is then 1. ``call_command`` callers read the
code from the command instance's ``exit_code`` attribute. Progress goes to stderr, the result to stdout;
``--verbosity 0`` prints nothing.
"""

from __future__ import annotations

import argparse
import sys
import time

from django.core.management.base import BaseCommand, CommandError, CommandParser
from django.db import DatabaseError

from ...maintenance import (
    PurgeResult,
    PurgeTarget,
    _check_autocommit,
    _check_queryset,
    _KeyWindowWalk,
    _write_alias,
    default_batch_size,
    default_sleep,
    logger,
    purge_registry,
)

EXIT_DONE = 0
EXIT_FAILED = 1
EXIT_WORK_LEFT = 2

# Seconds between two progress lines at --verbosity 2.
PROGRESS_INTERVAL = 5.0


class _ExitOneParser(CommandParser):
    """Usage errors exit with 1, not argparse's 2: 2 means "work left" and cron may ignore it."""

    def error(self, message):
        if self.called_from_command_line:
            self.print_usage(sys.stderr)
            self.exit(EXIT_FAILED, f"{self.prog}: error: {message}\n")
        super().error(message)


def _positive_int(value: str) -> int:
    try:
        number = int(value)
    except ValueError:
        number = 0
    if number < 1:
        raise argparse.ArgumentTypeError(f"must be a positive whole number, not {value!r}")
    return number


def _seconds(value: str) -> float:
    try:
        number = float(value)
    except ValueError:
        number = -1.0
    if not number >= 0 or number == float("inf"):
        raise argparse.ArgumentTypeError(f"must be a number of seconds of 0 or more, not {value!r}")
    return number


class Command(BaseCommand):
    help = (
        "Delete old or all rows of a table that grows (a log or a queue), in small committed batches "
        "so the site keeps serving. Exit code 2: stopped by --max-seconds with work left."
    )
    # A cron line must stay quiet: project-wide check warnings are not this command's output.
    requires_system_checks = []

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.exit_code = EXIT_DONE
        self._last_done = True

    def create_parser(self, prog_name, subcommand, **kwargs):
        parser = super().create_parser(prog_name, subcommand, **kwargs)
        parser.__class__ = _ExitOneParser
        return parser

    def add_arguments(self, parser):
        parser.add_argument("target", nargs="?", help="Name of the purge target (see --list).")
        mode = parser.add_mutually_exclusive_group()
        mode.add_argument("--all", action="store_true", dest="purge_all", help="Delete every row of the target.")
        mode.add_argument(
            "--older-than",
            type=_positive_int,
            metavar="DAYS",
            help="Delete the rows older than DAYS days (1 or more; use --all for everything).",
        )
        mode.add_argument(
            "--over-cap",
            action="store_true",
            help="Delete the oldest rows above the target's row cap, so it holds at most the cap.",
        )
        mode.add_argument(
            "--retention",
            action="store_true",
            help="Purge every target by its own retention setting (the line to put in cron).",
        )
        mode.add_argument("--list", action="store_true", help="List the targets, their rows and retention.")
        parser.add_argument("--batch-size", type=_positive_int, metavar="N", help="Primary-key values per batch.")
        parser.add_argument("--sleep", type=_seconds, metavar="SECONDS", help="Pause between batches.")
        parser.add_argument(
            "--max-seconds",
            type=_seconds,
            metavar="N",
            help="Stop after the batch that runs out of time; exit code 2 if work is left.",
        )
        parser.add_argument("--dry-run", action="store_true", help="Count what would be deleted; delete nothing.")
        parser.add_argument(
            "--no-input",
            "--noinput",
            action="store_false",
            dest="interactive",
            help="Do not ask for confirmation before --all.",
        )

    def run_from_argv(self, argv):
        super().run_from_argv(argv)
        if self.exit_code:
            sys.exit(self.exit_code)

    # ------------------------------------------------------------------ dispatch

    def handle(self, *args, **options):
        self.exit_code = EXIT_DONE
        self.verbosity = options["verbosity"]
        self.options = options
        if options["list"]:
            self._require_no_target(options, "--list")
            self.list_targets()
        elif options["retention"]:
            self._require_no_target(options, "--retention")
            self.purge_by_retention()
        elif options["purge_all"] or options["older_than"] is not None or options["over_cap"]:
            target = self._target(options["target"])
            self.purge_one(target)
        else:
            raise CommandError(
                "Say what to purge: <target> --all, <target> --older-than DAYS, <target> --over-cap, "
                "--retention or --list."
            )

    @staticmethod
    def _require_no_target(options, flag):
        if options["target"]:
            raise CommandError(f"{flag} takes no target name.")

    def _target(self, name) -> PurgeTarget:
        if not name:
            raise CommandError("Name the target to purge (see seo_purge --list).")
        try:
            return purge_registry.get(name)
        except KeyError:
            known = ", ".join(purge_registry.names()) or "none are registered"
            raise CommandError(f"Unknown purge target {name!r} (targets: {known}).") from None

    # ------------------------------------------------------------------ modes

    def list_targets(self):
        targets = purge_registry.get_all()
        if not targets:
            self._result("No purge targets are registered.")
            return
        for target in targets:
            try:
                self._result(self._describe_target(target))
            except Exception as exc:  # noqa: BLE001 - one broken target must not hide the others
                self._target_failed(target, exc)

    @staticmethod
    def _describe_target(target: PurgeTarget) -> str:
        rows = target.get_queryset().count()
        days = target.retention_days()
        parts = [f"{target.name}: {rows:,} rows", f"keep {days} days" if days else "retention off"]
        cap = target.row_cap_value()
        if cap:
            parts.append(f"row cap {cap:,}")
        if target.description:
            parts.append(str(target.description))
        return ", ".join(parts)

    def purge_one(self, target: PurgeTarget):
        if self.options["purge_all"]:
            queryset = target.get_queryset()
            if not self._confirm_all(target):
                return
        elif self.options["over_cap"]:
            deadline = self._deadline()
            evicted, done = self._evict(target, deadline)
            if not done:
                return  # never trim older rows while rows that should go first are left
            queryset = self._over_cap(target)
            if queryset is None:
                if not evicted:
                    self._result(f"{target.name}: within its row cap, nothing to purge.")
                return
            self._purge(target, queryset, deadline=deadline)
            return
        else:
            if not target.age_field:
                raise CommandError(f"{target.name} has no age field: use --all.")
            queryset = target.older_than(self.options["older_than"])
        self._purge(target, queryset, deadline=self._deadline())

    @staticmethod
    def _over_cap(target: PurgeTarget):
        if not target.age_field or not target.row_cap_value():
            raise CommandError(f"{target.name} has no row cap or no age field: --over-cap cannot trim it.")
        return target.over_cap()

    def purge_by_retention(self):
        deadline = self._deadline()
        purged_any = started = False
        for target in purge_registry.get_all():
            # Like a batch, the first target always runs; later ones only while time is left.
            if started and deadline is not None and time.monotonic() >= deadline:
                self._progress(f"{target.name}: not reached before --max-seconds.", level=2)
                self._set_exit(EXIT_WORK_LEFT)
                continue
            started = True
            try:
                purged_any = self._purge_by_retention(target, deadline) or purged_any
            except Exception as exc:  # noqa: BLE001 - one broken target must not stop the others
                self._target_failed(target, exc)
        if not purged_any and self.exit_code == EXIT_DONE:
            self._result("Nothing to purge.")

    def _purge_by_retention(self, target: PurgeTarget, deadline) -> bool:
        days = target.retention_days()
        purged = False
        if not days or not target.age_field:
            self._progress(f"{target.name}: retention off, skipped.", level=2)
        else:
            purged = self._purge(target, target.older_than(days), deadline=deadline, quiet_when_empty=True)
        if deadline is not None and time.monotonic() >= deadline:
            # Out of time after the retention purge: eviction is work left only if there is any.
            if self._evict_pending(target):
                self._set_exit(EXIT_WORK_LEFT)
            return purged
        evicted, _done = self._evict(target, deadline)
        return evicted or purged

    @staticmethod
    def _evict_pending(target: PurgeTarget) -> bool:
        return target.evictable is not None and target.is_full() and target.evictable().exists()

    def _evict(self, target: PurgeTarget, deadline) -> tuple[bool, bool]:
        """Purge the evictable rows of a target at its row cap: (whether any batch ran, whether it finished).

        Like every purge, the first batch always runs, whatever the deadline.
        """
        if target.evictable is None or not target.is_full():
            return False, True
        ran = self._purge(target, target.evictable(), deadline=deadline, quiet_when_empty=True, label="evicted")
        return ran, self._last_done

    def _target_failed(self, target: PurgeTarget, exc: Exception):
        if not isinstance(exc, CommandError):
            logger.exception("seo_purge: target %s failed", target.name)
        self._progress(f"{target.name}: failed: {exc}")
        self._set_exit(EXIT_FAILED)

    def _set_exit(self, code: int):
        """Record an exit code; a failure wins over "work left", which wins over done."""
        if code == EXIT_FAILED or self.exit_code == EXIT_DONE:
            self.exit_code = code

    # ------------------------------------------------------------------ work

    def _deadline(self) -> float | None:
        seconds = self.options["max_seconds"]
        return None if seconds is None else time.monotonic() + seconds

    def _confirm_all(self, target: PurgeTarget) -> bool:
        if self.options["dry_run"] or not self.options["interactive"]:
            return True
        prompt = f"Delete every row of {target.name}? This cannot be undone. Type 'yes' to continue: "
        try:
            answer = input(prompt)
        except EOFError:
            raise CommandError("No answer to the confirmation: pass --no-input to purge without asking.") from None
        if answer.strip().lower() != "yes":
            self._result("Purge cancelled.")
            return False
        return True

    def _purge(self, target: PurgeTarget, queryset, *, deadline, quiet_when_empty=False, label="") -> bool:
        """Purge one target; return whether it found rows. Sets the exit code when work is left."""
        try:
            _check_queryset(queryset)
            using = _write_alias(queryset)
            _check_autocommit(using)
        except Exception as exc:
            raise CommandError(f"{target.name}: {exc}") from exc
        walk = _KeyWindowWalk(
            queryset,
            batch_size=self.options["batch_size"] or target.batch_size or default_batch_size(using),
            sleep=self.options["sleep"] if self.options["sleep"] is not None else default_sleep(using),
            dry_run=self.options["dry_run"],
        )
        max_seconds = None if deadline is None else max(deadline - time.monotonic(), 0.0)
        reporter = _ProgressReporter(self, target.name)
        try:
            result = walk.run(max_seconds=max_seconds, on_batch=reporter)
        except DatabaseError as exc:
            logger.exception("seo_purge: purging %s failed", target.name)
            raise CommandError(
                f"{target.name}: the database refused a batch ({exc}). Rows deleted so far stay deleted."
            ) from exc
        if not result.dry_run:
            target.run_after_purge()
        self._last_done = result.done
        if not result.done:
            self._set_exit(EXIT_WORK_LEFT)
        if result.batches == 0 and quiet_when_empty:
            return False
        self._result(self._describe(target.name, result, label))
        return result.batches > 0

    @staticmethod
    def _describe(name: str, result: PurgeResult, label: str = "") -> str:
        if result.batches == 0:
            return f"{name}: nothing to purge."
        verb = "would delete" if result.dry_run else "deleted"
        if label:
            verb = f"{verb} ({label})"
        text = f"{name}: {verb} {result.deleted:,} rows in {result.batches:,} batches ({result.elapsed:.1f} s)"
        if not result.done:
            text += "; stopped by --max-seconds, rows are left (run again to continue)"
        return text + "."

    # ------------------------------------------------------------------ output

    def _result(self, line: str):
        if self.verbosity >= 1:
            self.stdout.write(line)

    def _progress(self, line: str, *, level: int = 1):
        if self.verbosity >= level:
            self.stderr.write(line)


class _ProgressReporter:
    """A progress line on stderr at most every :data:`PROGRESS_INTERVAL` seconds (verbosity 2)."""

    def __init__(self, command: Command, name: str):
        self.command = command
        self.name = name
        self.last = time.monotonic()

    def __call__(self, result: PurgeResult) -> None:
        now = time.monotonic()
        if now - self.last < PROGRESS_INTERVAL:
            return
        self.last = now
        verb = "would delete" if result.dry_run else "deleted"
        self.command._progress(
            f"{self.name}: {verb} {result.deleted:,} rows so far ({result.batches:,} batches)", level=2
        )
