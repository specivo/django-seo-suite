"""``manage.py seo_redirects check|flatten``.

Exit codes (the package's command contract): 0 done, clean, or warnings only;
1 errors found (``check``) or failed; 2 stopped by ``--max-seconds`` with work
left (``flatten``) or a partial check. Cron users can ignore 2.
"""

from __future__ import annotations

import json
import sys

from django.core.management.base import BaseCommand, CommandError

from ...checker import check_redirects
from ...flatten import flatten_redirects


def _positive_float(value: str) -> float:
    number = float(value)
    if number <= 0:
        raise ValueError("must be above 0")
    return number


class Command(BaseCommand):
    help = "Check redirect rules for loops and chains, or point chained rules at the end of their chain."

    def add_arguments(self, parser):
        sub = parser.add_subparsers(dest="action", required=True)

        check = sub.add_parser("check", help="Report loops, chains, self redirects and unusable rules.")
        check.add_argument("--site", type=int, help="Only rules of this site id and of all sites.")
        check.add_argument("--no-regex", action="store_true", help="Skip testing regex rules.")
        check.add_argument("--max-seconds", type=_positive_float, help="Stop the regex step after this long.")
        check.add_argument("--format", choices=("text", "json"), default="text")
        check.add_argument("--fail-on-warning", action="store_true", help="Exit 1 on warnings too.")

        flatten = sub.add_parser("flatten", help="Rewrite A -> B -> C into A -> C.")
        flatten.add_argument("--dry-run", action="store_true", help="Report the changes, write nothing.")
        flatten.add_argument("--batch-size", type=int, default=500, help="Rules per batch (at most 500).")
        flatten.add_argument("--max-seconds", type=_positive_float, help="Stop after the batch running then.")
        flatten.add_argument("--auto-only", action="store_true", help="Only rules created automatically.")

    def handle(self, *args, **options):
        if options["action"] == "check":
            code = self._check(options)
        else:
            code = self._flatten(options)
        if code:
            sys.exit(code)

    # --- check ------------------------------------------------------------------

    def _check(self, options) -> int:
        report = check_redirects(
            site=options["site"], regex=not options["no_regex"], max_seconds=options["max_seconds"]
        )
        if options["format"] == "json":
            payload = {
                "rules": report.rules,
                "partial": report.partial,
                "errors": [f.as_dict() for f in report.errors],
                "warnings": [f.as_dict() for f in report.warnings],
            }
            self.stdout.write(json.dumps(payload, indent=2))
        else:
            for finding in report.findings:
                self.stdout.write(f"{finding.level.upper()}: {finding.message}")
            summary = f"{report.rules} rules: {len(report.errors)} errors, {len(report.warnings)} warnings"
            self.stdout.write(summary + (" (partial: --max-seconds reached)" if report.partial else ""))
        if report.errors or (options["fail_on_warning"] and report.warnings):
            return 1
        return 2 if report.partial else 0

    # --- flatten ----------------------------------------------------------------

    def _flatten(self, options) -> int:
        if options["batch_size"] < 1:
            raise CommandError("--batch-size must be at least 1")
        report = flatten_redirects(
            batch_size=options["batch_size"],
            max_seconds=options["max_seconds"],
            dry_run=options["dry_run"],
            auto_only=options["auto_only"],
        )
        verbosity = options["verbosity"]
        if verbosity >= 2 or options["dry_run"]:
            for rule_id, old, new in report.changes:
                self.stderr.write(f"rule {rule_id}: {old} -> {new}")
        for rule_id in report.loops:
            self.stderr.write(f"rule {rule_id}: left as it is (its chain loops or is too long)")
        verb = "would change" if options["dry_run"] else "changed"
        if verbosity:
            self.stdout.write(
                f"{report.examined} rules examined, {report.changed} {verb}"
                + ("" if report.done else "; stopped by --max-seconds, run again")
            )
        return 0 if report.done else 2
