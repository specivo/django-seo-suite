"""The three evaluators: each turns a URL of the work file into a :class:`~.page.Page`.

=========  ==================================================================================
resolve    the package's resolver computes the metadata (``compute``: no cache, no signal) for
           the path and the sitemap item; nothing is rendered. Runs under the sitemap tools'
           read-only guard: a provider that writes is refused and reported.
render     the project's own WSGI handler answers a GET in-process (the snapshot's fetcher):
           every database alias in a rolled-back ``atomic()``, ``META["SEO_SUITE_CHECK"]``,
           no cookies, mail discarded, ``django.request`` records of the request dropped.
http       a real HTTP GET to one host (``--base-url``), redirects not followed.
=========  ==================================================================================
"""

from __future__ import annotations

import json
import logging
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from urllib.parse import urljoin

from django.apps import apps

from .. import __version__
from ..adoption.fetch import Fetched, FetchOptions, HttpFetcher, InProcessFetcher
from ..htmlpage import PageData, jsonld_block, parse_page
from .page import Page
from .registry import Finding
from .workfile import origin_names

logger = logging.getLogger("seo_suite")

__all__ = ["Evaluator", "Row", "TargetFacts", "make_evaluator", "user_agent"]


def user_agent() -> str:
    return f"django-seo-suite-check/{__version__} (+https://pypi.org/project/django-seo-suite/)"


@dataclass(frozen=True)
class Row:
    """One URL of the work file."""

    seq: int
    target: str
    in_sitemap: bool | None
    section: str | None
    pattern: str
    obj: str | None
    origins: frozenset
    listed_host: str | None

    @classmethod
    def from_db(cls, row: tuple) -> Row:
        seq, target, in_sitemap, section, pattern, obj, origins, listed_host = row
        return cls(
            seq, target, None if in_sitemap is None else bool(in_sitemap), section, pattern or "", obj,
            origin_names(origins or 0), listed_host,
        )  # fmt: skip


@dataclass(frozen=True)
class TargetFacts:
    """What a canonical or link target answered, one hop: status, ``Location`` (as sent), noindex.

    ``error`` says why there is no status when the request failed (``status`` is also
    ``None`` in resolve mode, with no error). Adding a field is minor.
    """

    url: str
    status: int | None
    location: str | None
    noindex: bool
    error: str | None = None


def _tuple_headers(headers: dict) -> dict[str, tuple[str, ...]]:
    return {name: tuple(values) for name, values in headers.items()}


def page_from_fetched(fetched: Fetched, row: Row, mode: str) -> Page:
    headers = _tuple_headers(fetched.headers)
    status = fetched.status
    location = (headers.get("location") or (None,))[0] if status is not None and 300 <= status < 400 else None
    content_type = (headers.get("content-type") or ("",))[0].lower()
    html = fetched.body if fetched.body is not None and "html" in content_type and not fetched.truncated else None
    head = parse_page(html, fetched.url) if html is not None else None
    return Page(
        url=fetched.url, path=row.target, mode=mode, status=status, headers=headers, redirect_to=location,
        head=head, html=html, origins=row.origins, in_sitemap=row.in_sitemap, section=row.section,
        listed_host=row.listed_host, pattern=row.pattern, error=fetched.error, truncated=fetched.truncated,
    )  # fmt: skip


class Evaluator:
    """Base: ``evaluate(rows)`` yields ``(page, findings)``; ``lookup(path)`` answers a target."""

    mode = ""

    def __init__(self, fetcher):
        self.fetcher = fetcher

    def __enter__(self):
        self.fetcher.__enter__()
        return self

    def __exit__(self, *exc):
        return self.fetcher.__exit__(*exc)

    def url_for(self, target: str) -> str:
        return self.fetcher.url_for(target)

    def robots_txt(self) -> tuple[int, str] | None:
        return self.fetcher.fetch_text("/robots.txt")

    def evaluate(self, rows: list[Row]):
        for row in rows:
            yield page_from_fetched(self.fetcher.fetch_response(row.target), row, self.mode), ()

    def lookup(self, target: str) -> TargetFacts:
        page = page_from_fetched(
            self.fetcher.fetch_response(target), Row(0, target, None, None, "", None, frozenset(), None), self.mode
        )
        return TargetFacts(page.url, page.status, page.redirect_to, page.noindex, page.error)


class RenderEvaluator(Evaluator):
    mode = "render"


class HttpEvaluator(Evaluator):
    mode = "http"

    def evaluate(self, rows: list[Row]):
        workers = max(1, self.fetcher.options.concurrency)
        if workers == 1:
            yield from super().evaluate(rows)
            return
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for row, fetched in zip(rows, pool.map(lambda r: self.fetcher.fetch_response(r.target), rows), strict=True):
                yield page_from_fetched(fetched, row, self.mode), ()


# -- resolve ------------------------------------------------------------------------------------
def _load_objects(labels) -> dict[str, object]:
    """``"app_label.model_name:pk"`` -> instance, one query per model."""
    by_model: dict[str, list[str]] = defaultdict(list)
    for label in labels:
        if label and ":" in label:
            model_label, _, pk = label.partition(":")
            by_model[model_label].append(pk)
    found: dict[str, object] = {}
    for model_label, pks in by_model.items():
        try:
            model = apps.get_model(model_label)
            keys = [model._meta.pk.to_python(pk) for pk in pks]
            for pk, obj in model._default_manager.in_bulk(keys).items():
                found[f"{model_label}:{pk}"] = obj
        except Exception:  # noqa: BLE001 - an item that cannot be loaded is resolved by its path alone
            logger.debug("seo_suite: could not load %s objects for seo_check", model_label, exc_info=True)
    return found


def _served_jsonld(blocks: list) -> list[str]:
    """The JSON-LD blocks as the template tag would write them (``JSONLD_SERIALIZER``)."""
    from ..schema import render_jsonld_blocks

    try:
        return [str(text) for text in render_jsonld_blocks(blocks)]
    except Exception:  # noqa: BLE001 - a broken serializer must not stop the check
        logger.exception("seo_suite: JSONLD_SERIALIZER failed; seo_check reads plain json.dumps instead")
        return [json.dumps(block, ensure_ascii=False, default=str) for block in blocks]


def head_from_data(data: dict) -> PageData:
    """The head the package would render for resolved metadata (``headless.to_data`` output)."""
    head = PageData()
    if data.get("full_title"):
        head.titles.append(data["full_title"])
    if data.get("description"):
        head.descriptions.append(data["description"])
    if data.get("robots"):
        head.robots.append(data["robots"])
    if data.get("canonical"):
        head.canonicals.append(data["canonical"])
    head.hreflang.extend((str(item.get("lang", "")), str(item.get("url", ""))) for item in data.get("hreflang") or [])
    for prefix in ("og", "twitter"):
        values = data.get(prefix) or {}
        getattr(head, prefix).update({f"{prefix}:{key}": [str(value)] for key, value in values.items()})
    head.jsonld.extend(jsonld_block(text) for text in _served_jsonld(data.get("jsonld") or []))
    head.h1 = data.get("h1") or None
    return head


class _NoFetcher:
    """Resolve mode asks nothing over a network; robots.txt and targets come from the project in-process."""

    def __init__(self, inprocess: InProcessFetcher):
        self.inprocess = inprocess

    def __enter__(self):
        self.inprocess.__enter__()
        return self

    def __exit__(self, *exc):
        return self.inprocess.__exit__(*exc)

    def url_for(self, target: str) -> str:
        return self.inprocess.url_for(target)

    def fetch_text(self, target: str):
        return self.inprocess.fetch_text(target)


class ResolveEvaluator(Evaluator):
    mode = "resolve"

    def __init__(self, fetcher, *, site_id=None, language=None):
        super().__init__(fetcher)
        self.site_id = site_id
        self.language = language

    def lookup(self, target: str) -> TargetFacts | None:
        return None  # no status without a request

    def _language(self, path: str) -> str | None:
        from django.conf import settings
        from django.utils.translation import get_language_from_path

        if self.language:
            return self.language
        return get_language_from_path(path) if settings.USE_I18N else None

    def evaluate(self, rows: list[Row]):
        from ..adoption.fetch import rolled_back
        from ..sitemaps.inspection import read_only

        # The guard refuses writes; the savepoint keeps a refused (or unseen) write from
        # breaking an enclosing transaction, and rolls back whatever got past the guard.
        with rolled_back(), read_only() as guard:
            objects = _load_objects(row.obj for row in rows)
        refused = len(guard.violations)
        for row in rows:
            with rolled_back(), read_only() as guard:
                page = self._page(row, objects.get(row.obj))
            findings = ()
            if guard.violations or refused:
                findings = (
                    Finding(
                        "internal.write_refused", page.url,
                        f"resolving this URL tried to write to the database ({', '.join(guard.violations) or 'SQL'})",
                        detail={"statements": list(guard.violations)},
                    ),
                )  # fmt: skip
                refused = 0
            yield page, findings

    def _page(self, row: Row, obj) -> Page:
        from ..headless import to_data
        from ..providers import Context
        from ..resolver import get_resolver

        path = row.target.split("?", 1)[0]
        url = self.url_for(row.target)
        common = {
            "url": url, "path": row.target, "mode": self.mode, "origins": row.origins, "in_sitemap": row.in_sitemap,
            "section": row.section, "listed_host": row.listed_host, "pattern": row.pattern,
        }  # fmt: skip
        try:
            context = Context(object=obj, path=path, site_id=self.site_id, language=self._language(path))
            metadata = get_resolver().compute(context)
            data = to_data(metadata)
        except Exception as exc:  # noqa: BLE001 - a broken provider is a finding, not a crash
            logger.exception("seo_suite: seo_check could not resolve %s", path)
            return Page(error=f"{type(exc).__name__}: {exc}"[:300], **common)
        head = head_from_data(data)
        if head.canonicals:
            head.canonicals[0] = urljoin(url, head.canonicals[0])
        return Page(head=head, metadata=metadata, **common)


def make_evaluator(mode: str, options: FetchOptions, *, base_url=None, site_id=None, language=None) -> Evaluator:
    if mode == "http":
        return HttpEvaluator(HttpFetcher(base_url, options))
    if mode == "resolve":
        return ResolveEvaluator(_NoFetcher(InProcessFetcher(options)), site_id=site_id, language=language)
    return RenderEvaluator(InProcessFetcher(options))
