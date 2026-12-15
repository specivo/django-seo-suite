"""What the three adoption commands share: exit codes, argument types, output streams."""

from __future__ import annotations

import argparse
import sys
import time

from django.core.management.base import BaseCommand, CommandParser

__all__ = ["AdoptionCommand", "positive_int", "seconds", "positive_float"]


class _Parser(CommandParser):
    """Usage errors exit with the command's ``usage_exit`` code, not argparse's 2."""

    usage_exit = 1

    def error(self, message):
        if self.called_from_command_line:
            self.print_usage(sys.stderr)
            self.exit(self.usage_exit, f"{self.prog}: error: {message}\n")
        super().error(message)


def positive_int(value: str) -> int:
    try:
        number = int(value)
    except ValueError:
        number = 0
    if number < 1:
        raise argparse.ArgumentTypeError(f"must be a positive whole number, not {value!r}")
    return number


def positive_float(value: str) -> float:
    try:
        number = float(value)
    except ValueError:
        number = 0.0
    if not 0 < number < float("inf"):
        raise argparse.ArgumentTypeError(f"must be a number above 0, not {value!r}")
    return number


def seconds(value: str) -> float:
    try:
        number = float(value)
    except ValueError:
        number = -1.0
    if not 0 <= number < float("inf"):
        raise argparse.ArgumentTypeError(f"must be a number of seconds of 0 or more, not {value!r}")
    return number


class AdoptionCommand(BaseCommand):
    """Base: ``exit_code`` for ``call_command`` callers, progress on stderr every few seconds."""

    requires_system_checks = []
    #: Exit code of a usage error.
    usage_exit = 1
    progress_interval = 5.0

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.exit_code = 0
        self._last_progress = 0.0
        self.verbosity = 1

    def create_parser(self, prog_name, subcommand, **kwargs):
        parser = super().create_parser(prog_name, subcommand, **kwargs)
        parser.__class__ = _Parser
        parser.usage_exit = self.usage_exit
        return parser

    def run_from_argv(self, argv):
        super().run_from_argv(argv)
        if self.exit_code:
            sys.exit(self.exit_code)

    def execute(self, *args, **options):
        self.verbosity = options.get("verbosity", 1)
        return super().execute(*args, **options)

    def result(self, message: str) -> None:
        if self.verbosity:
            self.stdout.write(message)

    def progress(self, message: str, *, force: bool = False) -> None:
        now = time.monotonic()
        if self.verbosity >= 1 and (force or now - self._last_progress >= self.progress_interval):
            self._last_progress = now
            self.stderr.write(message)
