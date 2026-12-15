"""``manage.py seo_pin BEFORE AFTER``: keep the site's earlier titles, descriptions, canonicals and robots.

::

    manage.py seo_pin before.jsonl after.jsonl              # dry run: what would be written
    manage.py seo_pin before.jsonl after.jsonl --apply      # write the rules
    manage.py seo_pin --list                                # rules seo_pin wrote
    manage.py seo_pin --remove --apply                      # delete them (edited ones stay)

Writes path rules (``seo_suite.contrib.seopath``) or object rules
(``seo_suite.contrib.seoobject``) for the URLs whose values changed, marked so they
can be listed and removed; never changes a rule a person wrote. Exit codes: 0 done,
1 failed, 2 stopped by ``--max-seconds`` with work left (run again to continue).
"""

from __future__ import annotations

from pathlib import Path

from django.apps import apps
from django.core.management.base import CommandError

from ...adoption.command import AdoptionCommand, seconds
from ...adoption.pin import PinOptions, remove_pins, run_pin
from ...adoption.readers import FORMATS, InputError
from ...adoption.sides import SortedSides
from ...sites import get_current_site_id
from .seo_compare import sort_options, url_pattern_of

_APPS = ("seo_suite.contrib.seopath", "seo_suite.contrib.seoobject")


class Command(AdoptionCommand):
    help = (
        "Turn the 'before' values of URLs whose SEO output changed into path or object rules, so the site keeps "
        "its earlier titles, descriptions, canonicals and robots values. Dry run unless --apply."
    )

    def add_arguments(self, parser):
        parser.add_argument("before", nargs="?", help="Snapshot or crawl export before the change.")
        parser.add_argument("after", nargs="?", help="Snapshot after the change.")
        mode = parser.add_mutually_exclusive_group()
        mode.add_argument("--list", action="store_true", help="List the rules seo_pin wrote.")
        mode.add_argument("--remove", action="store_true", help="Delete the rules seo_pin wrote and nobody edited.")
        parser.add_argument("--apply", action="store_true", help="Write (or delete); without it nothing changes.")
        parser.add_argument("--dry-run", action="store_true", help="The default; accepted for clarity.")
        parser.add_argument("--include-patterns", action="store_true", help="Also pin pattern-wide changes per URL.")
        parser.add_argument("--site-id", type=int, help="Site of the rules (default: the current site, else all).")
        parser.add_argument("--language", default="", help="Language of the rules (default: all languages).")
        parser.add_argument("--before-format", default="auto", choices=FORMATS)
        parser.add_argument("--after-format", default="auto", choices=FORMATS)
        parser.add_argument("--columns", help="Column map for a generic CSV.")
        parser.add_argument("--match-host", action="store_true", help="Match URLs by host too.")
        parser.add_argument(
            "--max-seconds", type=seconds, metavar="N", help="Stop after the batch that runs out of time."
        )
        parser.add_argument("--tmp-dir", help="Directory for the sort's temporary files.")
        parser.add_argument(
            "--allow-incomplete", action="store_true", help="Accept a snapshot that was stopped before the end."
        )

    def handle(self, *args, **options):
        _check_usage(options)
        site_id = options["site_id"] if options["site_id"] is not None else get_current_site_id(None)
        pin = PinOptions(
            apply=options["apply"], include_patterns=options["include_patterns"], site_id=site_id,
            language=options["language"], max_seconds=options["max_seconds"],
        )  # fmt: skip
        if options["list"]:
            self._list(pin if options["site_id"] is not None or options["language"] else None)
        elif options["remove"]:
            deleted, kept = remove_pins(pin)
            verb = "Deleted" if pin.apply else "Would delete"
            self.result(f"{verb} {deleted:,} pinned rules; kept {kept:,} edited since.")
        else:
            self._pin(options, pin)

    def _list(self, scope: PinOptions | None) -> None:
        """Count pinned rules: every site and language, or only those of ``--site-id``/``--language``."""
        from ...site_scope import site_scope

        total = 0
        for name, label in zip(_APPS, ("seo_suite_seopath.SeoPath", "seo_suite_seoobject.SeoObject"), strict=True):
            if not apps.is_installed(name):
                continue
            model = apps.get_model(label)
            pinned = model.objects.exclude(pin_digest="")
            if scope is not None:
                pinned = pinned.filter(site_scope=site_scope(scope.site_id), language=scope.language)
            count = pinned.count()
            total += count
            self.result(f"{model._meta.verbose_name_plural}: {count:,} pinned")
            for row in pinned.order_by("pk")[:20]:
                self.result(f"  {row}: {row.title or row.description or row.robots or row.canonical}"[:160])
        if not total:
            self.result("No rules were written by seo_pin.")

    def _pin(self, options, pin: PinOptions) -> None:
        if not options["before"] or not options["after"]:
            raise CommandError("Name the BEFORE and AFTER files (or use --list / --remove).")
        for name in ("before", "after"):
            if not Path(options[name]).is_file():
                raise CommandError(f"{options[name]}: no such file")
        try:
            with SortedSides(options["before"], options["after"], sort_options(options, reusable=True)) as sides:
                sides.check_comparable(allow_incomplete=options["allow_incomplete"])
                result = run_pin(sides, pin, pattern_of=url_pattern_of)
        except (InputError, OSError) as exc:
            raise CommandError(str(exc)) from None
        self._report(result)

    def _report(self, result) -> None:
        verb = "Created" if result.applied else "Would create"
        update = "updated" if result.applied else "would update"
        self.result(
            f"{verb} {result.created:,} rules, {update} {result.updated:,}; {result.unchanged:,} already pinned; "
            f"kept {result.kept_person:,} written by a person and {result.kept_edited:,} edited since."
        )
        if result.pattern_groups:
            self.result(
                f"{result.pattern_groups:,} changes are the same for a whole URL pattern and were not pinned per URL: "
                "fix them once in the template or defaults (see seo_compare), or use --include-patterns."
            )
        for reason, count in sorted(result.skipped.items()):
            self.result(f"Skipped {count:,}: {reason}.")
        if not result.applied:
            self.result("Dry run: nothing was written. Add --apply to write.")
        if not result.done:
            self.exit_code = 2
            self.result("Stopped by --max-seconds with work left; run again to continue.")


def _check_usage(options) -> None:
    if not any(apps.is_installed(name) for name in _APPS):
        raise CommandError("seo_pin needs seo_suite.contrib.seopath or seo_suite.contrib.seoobject installed.")
    if options["apply"] and options["dry_run"]:
        raise CommandError("--apply and --dry-run contradict each other.")
    _check_scope(options)
    if (options["list"] or options["remove"]) and (options["before"] or options["after"]):
        raise CommandError("--list and --remove take no BEFORE/AFTER files.")


def _check_scope(options) -> None:
    """``--site-id`` is a real site (1 or more); ``--language`` fits the rules' column."""
    if options["site_id"] is not None and options["site_id"] < 1:
        raise CommandError("--site-id must be 1 or more (leave it out for the current site, or all sites).")
    language = options["language"]
    if len(language) > 10 or not all(ch.isalnum() or ch in "-_" for ch in language):
        raise CommandError("--language must be a language code of at most 10 characters, such as en or pt-br.")
