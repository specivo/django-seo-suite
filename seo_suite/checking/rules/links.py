"""``links.*``: broken and redirected links (``seo_check --links``; opt-in, render and http modes).

Each rule is site-wide (``finish``): the link phase of the run (``checking/linkphase.py``)
stored every link and checked every distinct target once; a rule reads the targets with its
outcome and reports one finding per page and target (``url`` the page, ``path`` the
target), or once per host for an external host that could not be reached or whose
robots.txt disallows checking. Severities follow the SEO specialist's review: internal
problems that lose a page are errors; external ones never fail a deploy gate on their own.
"""

from __future__ import annotations

from ..registry import Rule

FETCHED = frozenset({"render", "http"})


class LinkRule(Rule):
    modes = FETCHED
    default_enabled = False

    def finish(self, run):
        phase = run._runner.links
        return phase.findings(self) if phase is not None else ()


def _rule(rule_id: str, severity: str, description: str, hint: str) -> LinkRule:
    return type(
        "LinkRule_" + rule_id.split(".", 1)[1],
        (LinkRule,),
        {"id": rule_id, "severity": severity, "description": description, "hint": hint},
    )()


RULES = (
    _rule("links.broken", "error",
          "A link points to a page that answers 404 or 410 (warning for other 4xx and srcset candidates), "
          "or to a missing static file.",
          "Fix or remove the link; with the redirect manager installed, add a redirect for the old URL."),
    _rule("links.server_error", "error", "A link points to a page that answers 5xx or fails.",
          "Fix the server error of the target (its exception is in the project's log)."),
    _rule("links.redirect", "warning",
          "A link points to a URL that redirects once (info for 302/307); the finding names the final URL.",
          "Link to the final URL directly."),
    _rule("links.redirect_chain", "warning", "A link points to a URL that redirects more than once.",
          "Link to the final URL, and make the first redirect go there in one hop."),
    _rule("links.redirect_loop", "error", "A link points to a redirect loop, or to more than 5 redirects.",
          "Fix the redirects of the target (the redirect manager's flatten action helps)."),
    _rule("links.redirect_offsite", "warning", "An internal link redirects to another site.",
          "Link to the other site directly, or mark the link as an outbound redirect on purpose."),
    _rule("links.to_noindex", "info", "A link points to a noindex page.",
          "Fine for login, cart or search pages; otherwise link to an indexable page or drop noindex."),
    _rule("links.to_disallowed", "info", "A link points to a page the site's robots.txt disallows.",
          "Crawlers cannot follow the link; allow the path or stop linking it."),
    _rule("links.unverified", "info",
          "The target answers 401, 403, 429 or 451 (or 999): it needs a login or blocks checkers.",
          "Nothing to do when the page is meant to be private or the site blocks robots; check it in a browser."),
    _rule("links.insecure", "warning", "An http: link to this site on an https site.",
          "Link to the https URL (FORCE_HTTPS_CANONICAL); browsers warn on mixed content."),
    _rule("links.external_broken", "warning",
          "An external link answers 4xx or 5xx, fails, or loops (a host that cannot be reached: once per host).",
          "Fix or remove the link. External problems never fail a deploy gate on their own (--fail-on warning does)."),
    _rule("links.external_redirect", "info", "An external link redirects permanently (301/308).",
          "Update the link to the final URL."),
    _rule("links.external_refused", "info",
          "An external link was not checked: a private address, a port other than 80/443, credentials, "
          "or the host's robots.txt (once per host).",
          "A link to a private address does not work for visitors; otherwise nothing to do."),
)  # fmt: skip
