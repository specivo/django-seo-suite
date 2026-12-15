"""``seo_sitemap explain`` and ``seo_sitemap coverage``: arguments and output (internal).

The engines are ``seo_suite.sitemaps.explain`` and ``seo_suite.sitemaps.coverage``;
both run inside ``inspection.read_only()``.
"""

from __future__ import annotations

import argparse
import json

from ...sitemaps.explain_output import coverage_lines, explain_lines

EXIT_DONE = 0
EXIT_FAILED = 1
EXIT_WORK_LEFT = 2

#: ``--max-seconds`` default of ``explain`` (a search; ``coverage`` has none).
EXPLAIN_MAX_SECONDS = 30.0


def _positive_int(value: str) -> int:
    try:
        number = int(value)
    except ValueError:
        number = 0
    if number < 1:
        raise argparse.ArgumentTypeError(f"must be a whole number above 0, not {value!r}")
    return number


def _examples(value: str) -> int:
    try:
        number = int(value)
    except ValueError:
        number = -1
    if not 0 <= number <= 100:
        raise argparse.ArgumentTypeError(f"must be a whole number from 0 to 100, not {value!r}")
    return number


def _common(parser) -> None:
    parser.add_argument(
        "--site", type=_positive_int, metavar="ID", help="Site id (default: the URL's host, else the current site)."
    )
    parser.add_argument(
        "--section", action="append", dest="sections", metavar="NAME", help="Only this section (repeatable)."
    )
    parser.add_argument(
        "--limit",
        type=_positive_int,
        metavar="N",
        help="Read at most N items (per section for explain); exit 2 if stopped.",
    )
    parser.add_argument(
        "--show-hidden",
        action="store_true",
        help="Include hidden sections (SITEMAP_HIDDEN) and print their paths. The output then holds the secret.",
    )


def add_explain_arguments(parser, seconds_type) -> None:
    parser.add_argument(
        "url", metavar="URL-OR-PATH", help="A path (/articles/foo/) or a full URL on one of the site's hosts."
    )
    parser.add_argument("--language", metavar="CODE", help="Language of the URL (default: from its path prefix).")
    parser.add_argument(
        "--max-seconds",
        type=seconds_type,
        default=EXPLAIN_MAX_SECONDS,
        metavar="N",
        help=f"Stop scanning sections after N seconds (default {EXPLAIN_MAX_SECONDS:g}); exit 2 if stopped.",
    )
    parser.add_argument("--json", action="store_true", help="Print the report as JSON.")
    _common(parser)


def add_coverage_arguments(parser, seconds_type) -> None:
    parser.add_argument(
        "--max-seconds", type=seconds_type, metavar="N", help="Stop after N seconds; exit 2 if stopped."
    )
    parser.add_argument(
        "--format",
        choices=("text", "json", "jsonl"),
        default="text",
        help="text (default) or json: the summary; jsonl: one line per URL as it is read, then the summary.",
    )
    parser.add_argument(
        "--all-urls",
        action="store_true",
        help="With jsonl, also stream listed URLs (default: left out or warned only).",
    )
    parser.add_argument(
        "--examples", type=_examples, default=3, metavar="N", help="Example paths per status (default 3)."
    )
    _common(parser)


def _target(options, url: str = "/"):
    from ...sitemaps.inspection import parse_target

    return parse_target(url, site_id=options["site"], language=options.get("language"))


def _scope(options):
    from ...sitemaps.inspection import Scope

    sections = tuple(options["sections"]) if options["sections"] else None
    return Scope(sections, options["show_hidden"], options["max_seconds"], options["limit"])


def _fail(command, message: str) -> int:
    if command.verbosity >= 1:
        command.stderr.write(f"seo_sitemap {command._seo_action}: {message}")
    return EXIT_FAILED


def _guarded(command, run):
    """``(result, exit code or None)`` of ``run()`` inside ``read_only()``.

    A refused write fails the run even when the package's error handling
    (a broken provider must not break the page) swallowed the exception.
    """
    from ...sitemaps.inspection import ReadOnlyViolation, TargetError, read_only, violation_message

    try:
        with read_only() as guard:
            result = run()
    except (TargetError, ReadOnlyViolation) as exc:
        return None, _fail(command, str(exc))
    if guard.violations:
        return None, _fail(command, violation_message(guard.violations[0]))
    return result, None


def run_explain(command, options) -> int:
    from ...sitemaps.explain import explain

    command._seo_action = "explain"
    report, failed = _guarded(command, lambda: explain(_target(options, options["url"]), _scope(options)))
    if failed is not None:
        return failed
    if command.verbosity >= 1:
        if options["json"]:
            command.stdout.write(json.dumps(report.as_dict(), default=str, indent=2, ensure_ascii=False))
        else:
            for line in explain_lines(report):
                command.stdout.write(line)
    if any(section.error for section in report.sections):
        return EXIT_FAILED
    return EXIT_DONE if report.complete else EXIT_WORK_LEFT


def _url_writer(command, options):
    """The ``on_url`` callback of ``--format jsonl``: one line per URL as it is read."""
    if options["format"] != "jsonl" or command.verbosity < 1:
        return None
    every = options["all_urls"]

    def on_url(record):
        if every or record["status"] != "listed" or record["warnings"]:
            command.stdout.write(json.dumps({"kind": "url", **record}, ensure_ascii=False))

    return on_url


def _progress(command):
    """One stderr line per section done, with ``--verbosity 2``."""
    if command.verbosity < 2:
        return None

    def on_section(section):
        state = "done" if section.complete else ("failed" if section.error else "stopped")
        command.stderr.write(f"seo_sitemap coverage: section {section.name}: {section.items:,} item(s), {state}")

    return on_section


def _write_coverage(command, report, options) -> None:
    fmt = options["format"]
    if fmt == "text":
        for line in coverage_lines(report, examples=options["examples"] > 0):
            command.stdout.write(line)
        return
    summary = report.as_dict()
    if fmt == "jsonl":
        summary = {"kind": "summary", **summary}
    command.stdout.write(json.dumps(summary, default=str, ensure_ascii=False, indent=None if fmt == "jsonl" else 2))


def run_coverage(command, options) -> int:
    from ...sitemaps.coverage import coverage

    command._seo_action = "coverage"
    report, failed = _guarded(
        command,
        lambda: coverage(
            _target(options),
            _scope(options),
            examples=options["examples"],
            on_url=_url_writer(command, options),
            on_section=_progress(command),
        ),
    )
    if failed is not None:
        return failed
    if command.verbosity >= 1:
        _write_coverage(command, report, options)
    if any(section.error for section in report.sections):
        return EXIT_FAILED
    return EXIT_DONE if report.complete else EXIT_WORK_LEFT
