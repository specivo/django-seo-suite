"""``manage.py seo_snapshot``: record the SEO output of a set of URLs into a JSON Lines file.

::

    manage.py seo_snapshot --sitemaps --output before.jsonl
    manage.py seo_snapshot --urls urls.txt --urls crawl.csv --output after.jsonl --max-seconds 240
    manage.py seo_snapshot --sitemaps --sample-per-pattern 5 --output quick.jsonl
    manage.py seo_snapshot --sitemaps --base-url https://www.example.com --rate 2 --output live.jsonl

In-process by default (Django's test client, every request rolled back); over HTTP to
one host with ``--base-url``. Resumable: run the same line again to continue. Exit
codes: 0 done (or another copy is running), 1 failed, 2 stopped by ``--max-seconds``
or ``--limit`` with URLs left.
"""

from __future__ import annotations

from pathlib import Path

from django.conf import settings
from django.core.management.base import CommandError

from ...adoption.command import AdoptionCommand, positive_float, positive_int, seconds
from ...adoption.fetch import DEFAULT_MAX_BYTES, ContainmentLost, FetchOptions, parse_base_url
from ...adoption.readers import InputError
from ...adoption.snapshot import SnapshotOptions, format_duration, run_snapshot
from ...adoption.workfile import OptionsChanged, OutputExists
from ...conf import get_settings


def default_host() -> str:
    """``CANONICAL_DOMAIN``, else the first ``ALLOWED_HOSTS`` entry without a wildcard, else ``localhost``."""
    domain = get_settings().get("CANONICAL_DOMAIN")
    if domain:
        return str(domain)
    for host in settings.ALLOWED_HOSTS:
        if host and host != "*":
            return host.lstrip(".")
    return "localhost"


class Command(AdoptionCommand):
    help = (
        "Record the SEO output (status, title, description, robots, canonical, hreflang, Open Graph, "
        "JSON-LD...) of the site's URLs into a JSON Lines file, in-process or over HTTP. Resumable; "
        "exit code 2: stopped with URLs left."
    )

    def add_arguments(self, parser):
        parser.add_argument("--output", "-o", required=True, help="Snapshot file to write (JSON Lines).")
        source = parser.add_argument_group("URLs")
        source.add_argument("--sitemaps", action="store_true", help="Every URL of the site's sitemaps.")
        source.add_argument("--include-hidden", action="store_true", help="Also hidden sitemap sections.")
        source.add_argument(
            "--urls", action="append", default=[], metavar="FILE",
            help="A file of URLs or paths (one per line), a snapshot, or a crawl export (repeatable).",
        )  # fmt: skip
        source.add_argument(
            "--urls-format", default="auto", choices=["auto", "text", "snapshot", "screaming-frog", "csv"]
        )
        source.add_argument("--columns", help="Column map of a generic CSV: url=Address,... or a JSON file.")
        source.add_argument("--sample", type=positive_int, metavar="N", help="Snapshot a stable sample of N URLs.")
        source.add_argument(
            "--sample-per-pattern", type=positive_int, metavar="N", help="Snapshot N URLs per URL pattern."
        )
        fetch = parser.add_argument_group("fetching")
        fetch.add_argument("--host", help="In-process: Host header (default: CANONICAL_DOMAIN or ALLOWED_HOSTS).")
        fetch.add_argument("--http", action="store_true", help="In-process: plain http instead of https.")
        fetch.add_argument("--base-url", help="Fetch over HTTP from this site (only its host is requested).")
        fetch.add_argument("--rate", type=positive_float, default=2.0, help="HTTP: requests per second (2).")
        fetch.add_argument("--concurrency", type=positive_int, default=1, help="HTTP: parallel requests (1).")
        fetch.add_argument(
            "--use-env-proxy", action="store_true", help="HTTP: use HTTP_PROXY/HTTPS_PROXY (ignored by default)."
        )
        fetch.add_argument("--timeout", type=positive_float, default=10.0, help="HTTP: seconds per request (10).")
        fetch.add_argument(
            "--max-bytes", type=positive_int, default=DEFAULT_MAX_BYTES, help="Bytes read per response (5,000,000)."
        )
        run = parser.add_argument_group("run")
        run.add_argument("--max-seconds", type=seconds, metavar="N", help="Stop after the batch that runs out of time.")
        run.add_argument("--limit", type=positive_int, metavar="N", help="Fetch at most N URLs in this run.")
        run.add_argument("--dry-run", action="store_true", help="Count the URLs and estimate the time; fetch nothing.")
        run.add_argument("--restart", action="store_true", help="Delete the output and its work file, start over.")
        run.add_argument("--state", help="Work file (default: OUTPUT.state).")

    def _options(self, options) -> SnapshotOptions:
        if not options["sitemaps"] and not options["urls"]:
            raise CommandError("Say which URLs to snapshot: --sitemaps and/or --urls FILE.")
        if options["base_url"]:
            try:
                parse_base_url(options["base_url"])
            except ValueError as exc:
                raise CommandError(str(exc)) from None
        for path in options["urls"]:
            if not Path(path).is_file():
                raise CommandError(f"--urls {path}: no such file")
        fetch = FetchOptions(
            host=options["host"] or default_host(), secure=not options["http"], max_bytes=options["max_bytes"],
            timeout=options["timeout"], rate=options["rate"], concurrency=options["concurrency"],
            use_env_proxy=options["use_env_proxy"],
        )  # fmt: skip
        return SnapshotOptions(
            output=Path(options["output"]), sitemaps=options["sitemaps"], include_hidden=options["include_hidden"],
            url_files=[Path(p) for p in options["urls"]], url_format=options["urls_format"],
            columns=options["columns"], sample=options["sample"], sample_per_pattern=options["sample_per_pattern"],
            limit=options["limit"], max_seconds=options["max_seconds"], dry_run=options["dry_run"],
            restart=options["restart"], base_url=options["base_url"], state=options["state"], fetch=fetch,
        )  # fmt: skip

    def handle(self, *args, **options):
        snapshot = self._options(options)
        try:
            result = run_snapshot(snapshot, progress=self.progress)
        except OptionsChanged as exc:
            raise CommandError(
                f"{snapshot.state_path} was made with other options ({exc}); run with --restart to start over."
            ) from None
        except OutputExists as exc:
            raise CommandError(
                f"{exc} exists and is not an unfinished snapshot; use --restart to overwrite it."
            ) from None
        except ContainmentLost as exc:
            raise CommandError(
                f"A request closed the database connection ({exc}), so writes after it were not rolled back. "
                "The snapshot stopped; exclude that URL and run again."
            ) from None
        except (InputError, OSError) as exc:
            raise CommandError(str(exc)) from None
        self._report(snapshot, result)

    def _report(self, snapshot: SnapshotOptions, result) -> None:
        if result.status == "busy":
            self.result("Another seo_snapshot run holds the work file; nothing done.")
            return
        hosts = f" ({result.skipped_hosts:,} URLs on other hosts skipped)" if result.skipped_hosts else ""
        if result.status == "dry_run":
            eta = format_duration(result.eta_seconds) if result.eta_seconds is not None else "depends on the views"
            self.result(
                f"Would snapshot {result.selected:,} of {result.collected:,} URLs{hosts}; time at the set rate: {eta}."
            )
            return
        line = f"{result.done:,}/{result.selected:,} URLs in {snapshot.output}{hosts}"
        if result.status == "work_left":
            self.exit_code = 2
            self.result(
                f"{line}; stopped with URLs left (ETA {format_duration(result.eta_seconds)}). Run again to continue."
            )
        else:
            self.result(f"{line}; snapshot complete.")
