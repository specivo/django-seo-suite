"""``seo_check --links``: collect every page's links, check each distinct target once, report per link.

Three steps, each streaming through the work file (nothing grows in memory with the site):

1. **collect** (with each evaluated page, in the page's batch transaction): the links of
   every 200 HTML page (:func:`~.linkparse.extract_links`), deduplicated per page, are
   classified and stored: a distinct target once in ``link_targets``, one integer row per
   page and target in ``links``.
2. **check** (after the last page, before the site-wide rules; resumable, bounded by
   ``--max-seconds``): each target not checked yet, in id order:

   - ``internal``: one hop at a time through ``run.target()`` (rendered in-process, rolled
     back, or fetched from ``--base-url``; cached per cycle, so a target that was evaluated
     as a page costs nothing), at most :data:`MAX_HOPS` hops;
   - ``static`` (render mode): ``staticfiles_storage.exists()``, or the staticfiles finders;
   - ``media`` (render mode, ``--media`` only): ``default_storage.exists()``;
   - ``external`` (``--external`` only): :class:`~.external.ExternalChecker` in a thread
     pool, one host per worker at a time.

   It runs under F40's write guard; requests made through ``run.target()`` are rolled back.
3. **report** (the ``links.*`` rules' ``finish``): one finding per page and target, from SQL
   over the two tables; failures of a whole external host once per host.
"""

from __future__ import annotations

import json
import logging
import threading
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from urllib.parse import unquote, urljoin, urlsplit

from ..conf import get_settings
from .linkparse import extract_links
from .registry import Finding

logger = logging.getLogger("seo_suite")

__all__ = ["MAX_HOPS", "LinkPhase"]

MAX_HOPS = 5
#: Links held in memory before the page batch is committed early.
LINKS_PER_BATCH = 20_000
#: Longest wait for an external worker before the main thread commits (and renews the lease).
WAIT_SECONDS = 30.0
#: Targets checked between two commits.
COMMIT_EVERY = 200
#: External targets given to one worker at a time (all on one host).
HOST_SLICE = 50
#: Internal 4xx answers that mean "not for this visitor" rather than "gone".
UNVERIFIED = frozenset({401, 403, 429, 451})


def _prefix(value) -> tuple[str | None, str] | None:
    if not value:
        return None
    parts = urlsplit(str(value))
    path = parts.path if parts.path.startswith("/") else "/" + parts.path
    return ((parts.hostname or "").lower() or None, path)


def _redirect_rule(path: str, site_id) -> int | None:
    """The redirect manager rule that matches ``path``, when the app is installed."""
    from django.apps import apps

    if not apps.is_installed("seo_suite.contrib.redirects"):
        return None
    try:
        from ..contrib.redirects.lookup import match

        found = match(path, site_id)
    except Exception:  # noqa: BLE001 - naming the rule is a nicety, never a failure
        logger.debug("seo_suite: redirect lookup for %s failed", path, exc_info=True)
        return None
    return found.rule_id if found is not None else None


class LinkPhase:
    """The link checker of one run (created by the runner when a ``links.*`` rule is active)."""

    def __init__(self, runner):
        from django.conf import settings

        self.runner = runner
        self.run = runner.run
        options = runner.options
        self.external = options.external
        self.media = options.media
        self.prefixes = [
            (kind, prefix)
            for kind, prefix in (("static", _prefix(settings.STATIC_URL)), ("media", _prefix(settings.MEDIA_URL)))
            if prefix is not None and prefix[1] != "/"
        ]
        self.checker = None
        self.stop = threading.Event()

    # -- 1. collect ------------------------------------------------------------------------
    def own(self, url: str) -> bool:
        """Relative, or on the checked host or ``CANONICAL_DOMAIN``: rendered here.

        Other hosts ``ALLOWED_HOSTS`` accepts may be other sites (``.example.com``): their
        links are external, never answered by this site's views.
        """
        try:
            host = urlsplit(url).hostname
        except ValueError:
            return False
        if host is None:
            return True
        canonical = str(get_settings().get("CANONICAL_DOMAIN") or "").lower()
        return host.lower().rstrip(".") in (self.runner.host.lower(), canonical)

    def classify(self, url: str) -> tuple[str, str]:
        """``(kind, host)`` of an absolute http(s) link target."""
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        internal = self.own(url)
        for kind, (prefix_host, prefix_path) in self.prefixes:
            if parts.path.startswith(prefix_path) and (host == prefix_host if prefix_host else internal):
                return kind, host
        return ("internal" if internal else "external"), host

    def collect(self, page) -> None:
        """Queue the links of ``page`` for the batch's commit (200 HTML pages only)."""
        if page.html is None or page.status != 200:
            return
        try:
            self._collect(page)
        except Exception:  # noqa: BLE001 - a page whose links cannot be read must not stop the run
            logger.exception("seo_suite: seo_check could not read the links of %s", page.url)

    def _collect(self, page) -> None:
        seen: set[str] = set()
        pending = self.runner.pending.links
        for link in extract_links(page.html, page.url):
            if link.url in seen:
                continue
            seen.add(link.url)
            kind, host = self.classify(link.url)
            insecure = int(self.run.secure and kind != "external" and link.url.startswith("http:"))
            pending.append((page.path, link.url, kind, host, insecure, link.tag))

    def batch_full(self) -> bool:
        return len(self.runner.pending.links) >= LINKS_PER_BATCH

    # -- 2. check --------------------------------------------------------------------------
    def check_targets(self, commit) -> bool:
        """Check targets until done or out of time; ``True`` when every target is checked."""
        work = self.runner.work
        if not self.external:
            work.db.execute("UPDATE link_targets SET checked = 1, outcome = 'skip:external' WHERE checked = 0"
                            " AND kind = 'external'")  # fmt: skip
        if not self.media and self.run.mode == "render":
            work.db.execute("UPDATE link_targets SET checked = 1, outcome = 'skip:media' WHERE checked = 0"
                            " AND kind = 'media'")  # fmt: skip
        commit()  # with the lease check, like every other write of the run
        with self.runner.guard.installed():
            for kind in ("internal", "static", "media"):
                if not self._check_kind(kind, commit):
                    return False
        return self._check_external(commit) if self.external else True

    def _check_kind(self, kind: str, commit) -> bool:
        work, after = self.runner.work, 0
        while rows := work.unchecked_link_targets(kind, COMMIT_EVERY, after):
            for target_id, url, _kind, _host in rows:
                if self.runner.out_of_time():
                    commit()
                    return False
                self._save(target_id, self._check_local(url, kind))
            after = rows[-1][0]
            commit()
        return True

    def _save(self, target_id: int, result: tuple) -> None:
        """``result``: ``(outcome, severity, status, final, detail)``, shorter when the rest is ``None``."""
        outcome, severity, status, final, detail = (*result, None, None, None, None)[:5]
        text = json.dumps(detail, ensure_ascii=False, default=str) if detail else None
        self.runner.pending.link_results.append((outcome, severity, status, final, text, target_id))

    def _check_local(self, url: str, kind: str) -> tuple:
        from .run import STOP_THE_RUN

        if kind in ("static", "media") and self.run.mode == "render":
            return self._check_file(url, kind)
        try:
            return self._check_internal(url)
        except STOP_THE_RUN:  # containment, lease and work-file failures stop the run
            raise
        except Exception:  # noqa: BLE001 - one target must not stop the others
            logger.exception("seo_suite: seo_check could not check the link target %s", url)
            return (None, None, None, None, {"error": "the check failed (see the seo_suite log)"})

    def _check_file(self, url: str, kind: str) -> tuple:
        prefix = dict(self.prefixes)[kind][1]
        name = unquote(urlsplit(url).path[len(prefix) :])
        try:
            found = _file_exists(name, kind)
        except Exception:  # noqa: BLE001 - a storage that fails is not a broken link
            logger.warning("seo_suite: seo_check could not look up the %s file %s", kind, name, exc_info=True)
            return (None, None, None, None, {"error": f"the {kind} storage failed"})
        if found is not False:  # there, or no way to tell
            return (None,)
        return ("links.broken", None, None, None, {"message": f"missing {kind} file {name}", kind: name})

    def _check_internal(self, url: str) -> tuple:
        run = self.run
        hops: list[str] = []
        seen = {run.key(url)}
        current, first_status = url, None
        for _hop in range(MAX_HOPS + 1):
            facts = run.target(current)
            if facts is None:
                return (None,)
            if facts.status is None:
                return ("links.server_error", None, None, current, {"message": f"the request failed: {facts.error}",
                                                                    "hops": hops})  # fmt: skip
            if not (300 <= facts.status < 400 and facts.location):
                return self._final(url, facts, hops, first_status)
            first_status = first_status or facts.status
            following = urljoin(current, facts.location)
            if not self.own(following):
                return ("links.redirect_offsite", None, facts.status, following,
                        {"message": f"redirects off the site to {following}", "hops": [*hops, following]})  # fmt: skip
            if run.key(following) in seen:
                return ("links.redirect_loop", None, facts.status, following,
                        {"message": f"redirect loop at {following}", "hops": [*hops, following]})  # fmt: skip
            seen.add(run.key(following))
            hops.append(following)
            current = following
        return ("links.redirect_loop", None, None, current,
                {"message": f"more than {MAX_HOPS} redirects", "hops": hops})  # fmt: skip

    def _final(self, url: str, facts, hops: list[str], first_status) -> tuple:
        status, final = facts.status, facts.url if hops else None
        detail = {"hops": hops} if hops else {}
        if status >= 400:
            return (*_failed(status), status, final, {**detail, "message": f"answers {status}"})
        if hops:
            return self._redirected(url, hops, first_status, status, detail)
        if facts.noindex:
            return ("links.to_noindex", None, status, None, {"message": "the target is noindex"})
        if self.run.robots_allowed(self.run.key(url)) is False:
            return ("links.to_disallowed", None, status, None, {"message": "robots.txt disallows the target"})
        return (None, None, status)

    def _redirected(self, url: str, hops: list[str], first_status, status, detail) -> tuple:
        run = self.run
        if len(hops) > 1:
            return ("links.redirect_chain", None, status, hops[-1],
                    {**detail, "message": f"{len(hops)} redirects to {hops[-1]}"})  # fmt: skip
        if run.secure and url.startswith("http:") and run.key(url) == run.key(hops[0]):
            return (None, None, status, hops[0], detail)  # http -> https of the same URL: links.insecure says it
        severity = None if first_status in (301, 308) else "info"
        rule = _redirect_rule(urlsplit(url).path, run.site_id)
        if rule is not None:
            detail["redirect_rule"] = rule
        return ("links.redirect", severity, status, hops[0],
                {**detail, "message": f"redirects ({first_status}) to {hops[0]}"})  # fmt: skip

    # -- external ---------------------------------------------------------------------------
    def _make_checker(self):
        from .external import ExternalChecker, ExternalOptions

        runner = self.runner
        limit = runner.options.max_seconds
        options = ExternalOptions(
            runner.settings.link_user_agent, runner.options.fetch.timeout, runner.options.external_delay,
            runner.settings.external_hosts, None if limit is None else runner.started + limit,
        )  # fmt: skip
        return ExternalChecker(options, **runner.options._external_testing)

    def _check_external(self, commit) -> bool:
        work = self.runner.work
        self.checker = checker = self.checker or self._make_checker()
        workers = max(1, self.runner.options.external_workers)
        running: dict = {}
        self.stop.clear()
        pool = ThreadPoolExecutor(max_workers=workers)
        try:
            while True:
                if not checker.out_of_time():
                    self._start_hosts(pool, running, workers)
                if not running:
                    break
                done, _pending = wait(running, timeout=WAIT_SECONDS, return_when=FIRST_COMPLETED)
                for future in done:
                    del running[future]
                    for target_id, result in future.result():
                        self._save_external(target_id, result)
                commit()  # also renews the lease while slow hosts are still running
        finally:  # an error or Ctrl-C: workers stop after their current URL, nobody waits for them
            self.stop.set()
            pool.shutdown(wait=False, cancel_futures=True)
        return not work.unchecked_hosts(1)

    def _start_hosts(self, pool, running: dict, workers: int) -> None:
        """Give idle workers a slice of a host no other worker has (one request in flight per host)."""
        work = self.runner.work
        busy = set(running.values())
        for host in work.unchecked_hosts(len(busy) + workers):
            if len(running) >= workers:
                return
            if host in busy:
                continue
            rows = work.db.execute(
                "SELECT id, url FROM link_targets WHERE checked = 0 AND kind = 'external' AND host = ?"
                " ORDER BY id LIMIT ?",
                (host, HOST_SLICE),
            ).fetchall()
            running[pool.submit(self._check_host, rows)] = host
            busy.add(host)

    def _check_host(self, rows) -> list:
        from .external import OutOfTime

        results = []
        for target_id, url in rows:
            if self.stop.is_set():
                break
            try:
                results.append((target_id, self.checker.check(url)))
            except OutOfTime:  # left unchecked for the next run
                break
            except Exception:  # noqa: BLE001 - one URL must not stop the others
                logger.exception("seo_suite: seo_check could not check the external link %s", url)
                from .external import ExternalResult

                results.append((target_id, ExternalResult(None, message="the check failed (see the seo_suite log)")))
        return results

    def _save_external(self, target_id: int, result) -> None:
        detail = {"message": result.message} if result.message else {}
        if result.hops:
            detail["hops"] = list(result.hops)
        final = result.final if result.hops else None
        self._save(target_id, (result.outcome, None, result.status, final, detail or None))

    # -- 3. report ---------------------------------------------------------------------------
    def findings(self, rule):
        """The findings of ``rule`` (a ``links.*`` rule), one per page and target, from the work file."""
        if rule.id in HOST_LEVEL:
            yield from self._host_findings(rule, HOST_LEVEL[rule.id])
        where, params = ("t.insecure = 1", ()) if rule.id == "links.insecure" else ("t.outcome = ?", (rule.id,))
        rows = self.runner.work.db.execute(
            "SELECT t.url, t.status, t.final, t.severity, t.detail, l.tag, u.target FROM link_targets t"
            " JOIN links l ON l.target = t.id JOIN urls u ON u.seq = l.source"
            f" WHERE {where} ORDER BY t.id, l.rowid",  # noqa: S608 - fixed text
            params,
        )
        url_for = self.runner.evaluator.url_for
        for url, status, final, severity, detail_text, tag, source in rows:
            detail = json.loads(detail_text) if detail_text else {}
            message = detail.pop("message", None) or ("http: link on an https site" if rule.id == "links.insecure"
                                                      else rule.description)  # fmt: skip
            if rule.id == "links.insecure":
                severity, message = None, "http: link to this site on an https site"
            elif rule.id == "links.broken" and tag == "srcset" and severity is None:
                severity = "warning"  # one candidate of several: the browser can pick another
            yield Finding(
                rule.id, url_for(source), f"{tag} link to {url}: {message}", severity,
                {"target": url, "tag": tag, "status": status, "final": final, **detail}, path=url,
            )  # fmt: skip

    def _host_findings(self, rule, outcome: str):
        rows = self.runner.work.db.execute(
            "SELECT t.host, COUNT(*), COUNT(DISTINCT l.source), MIN(u.target), MIN(t.detail) FROM link_targets t"
            " JOIN links l ON l.target = t.id JOIN urls u ON u.seq = l.source WHERE t.outcome = ?"
            " GROUP BY t.host ORDER BY t.host",
            (outcome,),
        )
        url_for = self.runner.evaluator.url_for
        for host, links, pages, example, detail_text in rows:
            reason = (json.loads(detail_text) if detail_text else {}).get("message", "")
            yield Finding(
                rule.id, url_for(example), f"{host}: {reason}; {links:,} links on {pages:,} pages (once per host)",
                None, {"host": host, "links": links, "pages": pages, "reason": reason}, path=host,
            )  # fmt: skip

    def messages(self) -> list[str]:
        """Lines for the end of the report: what was left out, and why."""
        db = self.runner.work.db
        counts = dict(db.execute("SELECT outcome, COUNT(*) FROM link_targets WHERE outcome LIKE 'skip:%'"
                                 " GROUP BY outcome"))  # fmt: skip
        total, links = db.execute("SELECT (SELECT COUNT(*) FROM link_targets), (SELECT COUNT(*) FROM links)").fetchone()
        unchecked = db.execute("SELECT COUNT(*) FROM link_targets WHERE checked = 0").fetchone()[0]
        lines = [f"Links: {links:,} links to {total:,} distinct targets."]
        notes = {
            "skip:external": "external link targets not checked (add --external)",
            "skip:media": "media link targets not checked (add --media)",
            "skip:not_allowed": "external link targets on hosts outside CHECKS['EXTERNAL_HOSTS'] not checked",
        }
        lines += [f"{counts[key]:,} {text}." for key, text in notes.items() if counts.get(key)]
        if unchecked:
            lines.append(f"{unchecked:,} link targets not checked yet: run the same command again.")
        hosts, dead = db.execute(
            "SELECT COUNT(DISTINCT host), COUNT(DISTINCT CASE WHEN outcome = 'host:unreachable' THEN host END)"
            " FROM link_targets WHERE kind = 'external' AND checked = 1"
            " AND (outcome IS NULL OR outcome NOT LIKE 'skip:%')"
        ).fetchone()
        if hosts and hosts == dead:
            lines.append("No external host could be reached: this server may block outbound HTTP.")
        return lines


def _failed(status: int) -> tuple[str, str | None]:
    """Outcome and severity of a target that answers 4xx or 5xx."""
    if status >= 500:
        return "links.server_error", None
    if status in UNVERIFIED:
        return "links.unverified", None
    return "links.broken", (None if status in (404, 410) else "warning")


#: Rules that report failures of a whole external host once per host, and the outcome they read.
HOST_LEVEL = {"links.external_broken": "host:unreachable", "links.external_refused": "host:robots"}


def _file_exists(name: str, kind: str) -> bool | None:
    """Whether the file is in its storage; ``None`` when that cannot be told (no STATIC_ROOT, no finders)."""
    if kind == "media":
        from django.core.files.storage import default_storage

        return bool(name) and default_storage.exists(name)
    from django.apps import apps
    from django.contrib.staticfiles.storage import staticfiles_storage
    from django.core.exceptions import ImproperlyConfigured

    if not name:
        return False
    try:
        stored = staticfiles_storage.exists(name)  # collected files (a manifest storage reads its manifest)
    except ImproperlyConfigured:  # no STATIC_ROOT (development)
        stored = None
    if stored:
        return True
    if apps.is_installed("django.contrib.staticfiles"):  # not collected yet: the finders know the sources
        from django.contrib.staticfiles import finders

        return finders.find(name) is not None
    return stored

