"""``manage.py seo_check``: find technical SEO mistakes in the site's output, grouped by rule.

::

    manage.py seo_check                                  # render every sitemap and path-rule URL in-process
    manage.py seo_check --mode resolve --fail-on error   # metadata only: fast, for CI on big sites
    manage.py seo_check --sample-per-pattern 20          # a stable sample per URL pattern
    manage.py seo_check --format jsonl --output findings.jsonl
    manage.py seo_check --state check.sqlite3 --max-seconds 240 --format jsonl --output findings.jsonl  # cron
    manage.py seo_check --base-url https://www.example.com --urls-file urls.txt   # over HTTP
    manage.py seo_check --links                          # also broken and redirected links (internal)
    manage.py seo_check --links --external               # and external links (SSRF-guarded, polite)
    manage.py seo_check --list-rules

Read-only: in-process requests are rolled back; resolving runs under a guard that refuses
writes. Exit codes (a deploy gate): 0 nothing at or above ``--fail-on`` (default ``error``),
a chunk of a ``--state`` run with work left, or another copy holds the work file;
1 at least one finding at or above ``--fail-on``; 2 usage or configuration error.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from django.conf import settings
from django.core.management.base import CommandError

from ...adoption.command import AdoptionCommand, positive_float, positive_int, seconds
from ...adoption.fetch import ContainmentLost, FetchOptions, parse_base_url
from ...adoption.workfile import OptionsChanged
from ...checking.config import BUILTIN_SOURCES, load_settings, settings_errors
from ...checking.evaluate import user_agent
from ...checking.registry import MODES, SEVERITIES, rule_registry
from ...checking.run import CheckOptions, ReadOnlyError, SourceFailed, run_check
from ...checking.workfile import NotACheckWorkFile
from ...conf import get_settings
from .seo_snapshot import default_host

#: Upper bound of ``--external-workers`` (each worker has one request, and its watchdog, in flight).
MAX_EXTERNAL_WORKERS = 32


def _usage(message: str) -> CommandError:
    return CommandError(message, returncode=2)


class Command(AdoptionCommand):
    help = (
        "Check the site's SEO output for mistakes (status, titles, descriptions, canonicals, robots, hreflang, "
        "sitemaps), grouped by rule. Exit 1 when a finding is at or above --fail-on; 2 on a usage error."
    )
    usage_exit = 2

    def add_arguments(self, parser):
        how = parser.add_argument_group("how pages are evaluated")
        how.add_argument("--mode", choices=sorted(MODES), help="render (default; in-process), resolve, http.")
        how.add_argument("--base-url", help="http mode: the site to fetch (only its host is requested).")
        how.add_argument("--host", help="render/resolve: Host of the requests (default: CANONICAL_DOMAIN).")
        how.add_argument("--http", action="store_true", help="render: plain http instead of https.")
        how.add_argument("--site-id", type=positive_int, help="resolve: the site id metadata is resolved for.")
        how.add_argument("--language", help="resolve: language code (default: from the path).")
        how.add_argument("--rate", type=positive_float, default=2.0, help="http: requests per second (2).")
        how.add_argument("--concurrency", type=positive_int, default=1, help="http: parallel requests (1).")
        how.add_argument(
            "--timeout", type=positive_float, default=10.0, help="http and --external: seconds per request (10)."
        )
        how.add_argument("--use-env-proxy", action="store_true", help="http: use HTTP(S)_PROXY (ignored by default).")
        urls = parser.add_argument_group("which URLs")
        urls.add_argument(
            "--source", action="append", default=None, metavar="NAME",
            help=f"URL source ({', '.join(BUILTIN_SOURCES)} or a dotted callable; repeatable; "
            "default CHECKS['URL_SOURCES']).",
        )  # fmt: skip
        urls.add_argument("--url", action="append", default=[], metavar="PATH", help="Check this URL (repeatable).")
        urls.add_argument(
            "--urls-file", action="append", default=[], metavar="FILE", help="URLs, one per line ('-': stdin)."
        )
        urls.add_argument("--show-hidden", action="store_true", help="Also hidden sitemap sections, and their paths.")
        urls.add_argument("--sample", type=positive_int, metavar="N", help="Check a stable sample of N URLs.")
        urls.add_argument("--sample-per-pattern", type=positive_int, metavar="N", help="Check N URLs per pattern.")
        links = parser.add_argument_group("links (opt-in)")
        links.add_argument("--links", action="store_true", help="Also check every page's links (links.* rules).")
        links.add_argument(
            "--external", action="store_true",
            help="With --links: also check external links (off by default; private addresses are refused).",
        )  # fmt: skip
        links.add_argument(
            "--media", action="store_true",
            help="With --links: check MEDIA_URL files (render mode; http mode requests them anyway).",
        )  # fmt: skip
        links.add_argument(
            "--external-workers", type=positive_int, default=4, help="--external: parallel hosts (4, at most 32)."
        )
        links.add_argument(
            "--external-delay", type=positive_float, default=1.0,
            help="--external: seconds between two requests to one host (1; a larger Crawl-delay wins, up to 10).",
        )  # fmt: skip
        rules = parser.add_argument_group("rules and output")
        rules.add_argument("--select", action="append", default=[], metavar="RULE", help="Only these rules/prefixes.")
        rules.add_argument("--ignore", action="append", default=[], metavar="RULE", help="Not these rules/prefixes.")
        rules.add_argument("--list-rules", action="store_true", help="List the rules and exit.")
        rules.add_argument("--format", choices=["text", "jsonl", "csv"], default="text")
        rules.add_argument("--output", "-o", help="Write to this file (jsonl/csv append across chunks).")
        rules.add_argument("--fail-on", choices=[*SEVERITIES, "never"], default="error")
        rules.add_argument("--max-examples", type=positive_int, default=3, help="Example URLs per group (3).")
        run = parser.add_argument_group("bounds")
        run.add_argument("--limit", type=positive_int, metavar="N", help="Check at most N URLs in this run.")
        run.add_argument("--max-seconds", type=seconds, metavar="N", help="Stop after the URL that runs out of time.")
        run.add_argument("--state", help="Work file that makes the run resumable in chunks (cron).")
        run.add_argument("--restart", action="store_true", help="Forget the --state cycle and start over.")

    # -- options ---------------------------------------------------------------------------------
    def _mode(self, options) -> str:
        mode = options["mode"] or ("http" if options["base_url"] else "render")
        if mode == "http":
            if not options["base_url"]:
                raise _usage("--mode http needs --base-url.")
            try:
                parse_base_url(options["base_url"])
            except ValueError as exc:
                raise _usage(str(exc)) from None
        elif options["base_url"]:
            raise _usage("--base-url is only for --mode http.")
        return mode

    def _host(self, options) -> str:
        from django.http.request import validate_host

        host = options["host"]
        if host is None:
            return default_host()
        allowed = list(settings.ALLOWED_HOSTS) or ([".localhost", "127.0.0.1", "[::1]"] if settings.DEBUG else [])
        if not validate_host(host, allowed):
            raise _usage(f"--host {host} is not allowed by ALLOWED_HOSTS.")
        return host

    def _validate(self, options) -> None:
        problems = settings_errors()
        if problems:
            raise _usage("SEO_SUITE['CHECKS'] is not usable: " + "; ".join(problems) + " (see manage.py check).")
        language = options["language"]
        if language and language not in {code for code, _name in settings.LANGUAGES}:
            raise _usage(f"--language {language!r} is not in settings.LANGUAGES.")
        for selector in options["select"] + options["ignore"]:
            if not rule_registry.known(selector):
                raise _usage(f"{selector!r} names no rule; see --list-rules.")
        for path in options["urls_file"]:
            if path != "-" and not Path(path).is_file():
                raise _usage(f"--urls-file {path}: no such file.")
        if options["restart"] and not options["state"]:
            raise _usage("--restart needs --state.")
        self._validate_links(options)
        if options["state"] and "-" in options["urls_file"]:
            raise _usage("--urls-file - (stdin) cannot be resumed; use a file with --state.")

    def _validate_links(self, options) -> None:
        if (options["external"] or options["media"]) and not options["links"]:
            raise _usage("--external and --media need --links.")
        if options["external_workers"] > MAX_EXTERNAL_WORKERS:
            raise _usage(f"--external-workers is at most {MAX_EXTERNAL_WORKERS}.")
        if options["links"] and options["mode"] == "resolve":
            raise _usage("--links needs rendered pages: use --mode render (default) or http.")

    def _options(self, options) -> CheckOptions:
        self._validate(options)
        mode = self._mode(options)
        secure = not options["http"] and bool(get_settings().get("FORCE_HTTPS_CANONICAL", True))
        fetch = FetchOptions(
            host=self._host(options), secure=secure, max_bytes=load_settings().max_page_bytes,
            timeout=options["timeout"], rate=options["rate"], concurrency=options["concurrency"],
            use_env_proxy=options["use_env_proxy"], agent=user_agent(),
        )  # fmt: skip
        return CheckOptions(
            mode=mode, base_url=options["base_url"], fetch=fetch, sources=options["source"], urls=options["url"],
            url_files=options["urls_file"], select=options["select"], ignore=options["ignore"],
            output_format=options["format"], output=Path(options["output"]) if options["output"] else None,
            fail_on=options["fail_on"], limit=options["limit"], max_seconds=options["max_seconds"],
            state=Path(options["state"]) if options["state"] else None, restart=options["restart"],
            max_examples=options["max_examples"], site_id=options["site_id"], language=options["language"],
            show_hidden=options["show_hidden"], sample=options["sample"],
            sample_per_pattern=options["sample_per_pattern"], enable=["links"] if options["links"] else [],
            external=options["external"], media=options["media"], external_workers=options["external_workers"],
            external_delay=options["external_delay"],
        )  # fmt: skip

    # -- run ---------------------------------------------------------------------------------------
    def handle(self, *args, **options):
        if options["list_rules"]:
            self._list_rules()
            return
        check = self._options(options)
        try:
            result = run_check(check, out=self.stdout, progress=self.progress)
        except OptionsChanged as exc:
            raise _usage(f"{check.state} was made with other options ({exc}); add --restart to start over.") from None
        except ContainmentLost as exc:
            raise _usage(
                f"A request closed the database connection ({exc}), so writes after it were not rolled back. "
                "The check stopped; leave that URL out (--url / --urls-file) and run again."
            ) from None
        except ReadOnlyError as exc:
            raise _usage(f"seo_check is read-only, but {exc}; nothing was checked.") from None
        except SourceFailed as exc:
            raise _usage(
                f"{exc} (traceback in the seo_suite log); fix it or leave the source out (--source)."
            ) from None
        except NotACheckWorkFile as exc:
            raise _usage(f"{exc}; give --state a new file.") from None
        except sqlite3.Error as exc:
            raise _usage(f"work file {check.state or '(temporary)'}: {exc}") from None
        except OSError as exc:
            raise _usage(str(exc)) from None
        self._report(check, result)

    def _list_rules(self) -> None:
        current = load_settings()
        for rule in sorted(rule_registry.all(), key=lambda r: r.id):
            severity = current.severity_for(rule.id, rule.severity)
            modes = ",".join(sorted(rule.modes))
            self.stdout.write(f"{rule.id:34} {severity:8} {modes:20} {rule.description}")

    def _report(self, check: CheckOptions, result) -> None:
        if result.status == "busy":
            self.result("Another seo_check run holds the work file; nothing done.")
            return
        if result.status == "chunk":
            self.result(
                f"seo_check: {result.evaluated:,}/{result.selected:,} URLs checked; run the same command again "
                "to continue (the report comes when every URL is done)."
            )
            return
        if check.output_format == "text":
            if check.output is not None:
                check.output.write_text(result.report + "\n", encoding="utf-8")
            else:
                self.result(result.report)
        else:
            totals = ", ".join(f"{result.counts.get(s, 0):,} {s}" for s in SEVERITIES)
            partial = (
                f" (partial: {result.evaluated:,} of {result.selected:,} URLs)" if result.status == "partial" else ""
            )
            self.stderr.write(f"seo_check: {result.evaluated:,} URLs checked{partial}; findings: {totals}")
            for message in result.messages:
                self.stderr.write(message)
        self.exit_code = result.exit_code
