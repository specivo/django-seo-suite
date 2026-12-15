"""``response.*``: what the URL answered (render and http modes)."""

from __future__ import annotations

from ..registry import Finding, Rule

FETCHED = frozenset({"render", "http"})


class Failed(Rule):
    id = "response.failed"
    severity = "error"
    description = "The URL could not be fetched (network error, timeout, refused target)."
    hint = "Check that the URL answers; over HTTP, check the host, TLS and firewall."
    modes = FETCHED

    def check_page(self, page, run):
        if page.status is None and page.error:
            yield Finding(self.id, page.url, page.error, detail={"error": page.error})


class ClientError(Rule):
    id = "response.error"
    severity = "error"
    description = "A sitemap URL answers 4xx."
    hint = "Remove the URL from the sitemap, or restore the page."
    modes = FETCHED

    def check_page(self, page, run):
        if page.in_sitemap and page.status is not None and 400 <= page.status < 500:
            yield Finding(self.id, page.url, f"status {page.status}", detail={"status": page.status})


class ServerError(Rule):
    id = "response.server_error"
    severity = "error"
    description = "The URL answers 5xx (error for sitemap URLs, warning for others)."
    hint = "Fix the server error; the exception is in the project's log (admin mail is not sent for check requests)."
    modes = FETCHED

    def check_page(self, page, run):
        if page.status is not None and page.status >= 500:
            severity = "error" if page.in_sitemap else "warning"
            yield Finding(self.id, page.url, f"status {page.status}", severity, {"status": page.status})


class Redirect(Rule):
    id = "response.redirect"
    severity = "warning"
    description = "A sitemap URL redirects."
    hint = "List the final URL in the sitemap instead of the one that redirects."
    modes = FETCHED

    def check_page(self, page, run):
        if page.in_sitemap and page.status is not None and 300 <= page.status < 400:
            yield Finding(
                self.id, page.url, f"status {page.status} to {page.redirect_to or '(no Location)'}",
                detail={"status": page.status, "location": page.redirect_to},
            )  # fmt: skip


class TooLarge(Rule):
    id = "response.too_large"
    severity = "info"
    description = "The body is larger than CHECKS['MAX_PAGE_BYTES'], so it was not checked."
    hint = "Raise CHECKS['MAX_PAGE_BYTES'] if this page is meant to be that large."
    modes = FETCHED

    def check_page(self, page, run):
        if page.truncated:
            yield Finding(self.id, page.url, f"more than {run.settings.max_page_bytes:,} bytes")


RULES = (Failed(), ClientError(), ServerError(), Redirect(), TooLarge())
