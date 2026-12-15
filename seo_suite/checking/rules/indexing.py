"""``indexing.*``: switches that noindex the whole site."""

from __future__ import annotations

from ..registry import Finding, Rule


class GuardActive(Rule):
    id = "indexing.guard_active"
    severity = "warning"
    description = "The non-production indexing guard applies to the checked host: every page is noindex."
    hint = "Expected on staging; on production set INDEXING_GUARD = False or fix INDEXING_GUARD_HOSTS."

    def finish(self, run):
        from ...guard import indexing_blocked

        if indexing_blocked(host=run.host):
            yield Finding(self.id, None, f"INDEXING_GUARD noindexes {run.host}")


RULES = (GuardActive(),)
