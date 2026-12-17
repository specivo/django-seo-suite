"""Loop detection for a batch of rules about to be written (the import, F09).

The admin checks one rule with :func:`validation._check_chain`: one query per hop
and per scope. An import of 500,000 rows cannot afford that, so this module
applies the same rule to a whole batch with a few queries:

1. The paths to look at are the targets of the batch's rules and, round by round,
   the targets of the rules found for them (at most :data:`~.validation.MAX_HOPS`
   rounds, one ``match_key IN (...)`` query per 500 keys and round).
2. The batch is laid over what the database holds: a row of the batch replaces
   the stored rule with the same key (a disabled one removes it).
3. Each rule is walked in its own scope and in every finer site and language scope
   it also answers, with the lookup's own precedence (:func:`normalise.specificity`).
   Reaching the rule's source again within the hop limit is a loop.

Only exact, enabled rules with an internal target take part, as in the admin.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass

from . import normalise
from .validation import MAX_HOPS, MAX_SCOPES

#: Most keys in one ``IN`` list (the shared-hosting database rules).
IN_CHUNK = 500


@dataclass(frozen=True)
class Hop:
    """A rule as the walk sees it."""

    key: tuple[str, int]  # (match_key, site_scope)
    source: str
    site_id: int | None
    language: str
    target_path: str | None  # normalised internal target, or None (external, 410, 451)


def _hop(rule) -> Hop:
    return Hop(
        key=(rule.match_key, rule.site_scope),
        source=rule.source,
        site_id=rule.site_id,
        language=rule.language,
        target_path=normalise.target_path(rule.target),
    )


class ScopeCatalogue:
    """The site scopes and languages exact rules use (read once per import, at most :data:`MAX_SCOPES` each)."""

    def __init__(self, model, using: str | None = None):
        rows = model._default_manager.db_manager(using).filter(match_type=normalise.EXACT, enabled=True)
        self.sites = set(rows.exclude(site_scope=0).values_list("site_scope", flat=True).distinct()[:MAX_SCOPES])
        self.languages = set(rows.exclude(language="").values_list("language", flat=True).distinct()[:MAX_SCOPES])

    def add(self, rules) -> None:
        for rule in rules:
            if rule.site_id is not None and len(self.sites) < MAX_SCOPES:
                self.sites.add(rule.site_id)
            if rule.language and len(self.languages) < MAX_SCOPES:
                self.languages.add(rule.language)

    def scopes(self, hop: Hop) -> list[tuple[int | None, str]]:
        """The rule's own scope first, then the finer ones its "all sites" or "all languages" reaches."""
        sites = [hop.site_id] + (sorted(self.sites) if hop.site_id is None else [])
        languages = [hop.language] + (sorted(self.languages) if not hop.language else [])
        return [(site, language) for site in sites for language in languages]

    def key_languages(self) -> list[str]:
        """Every language a key may carry: all (``""``), the known ones and their base languages."""
        languages = {""}
        for language in self.languages:
            languages.update(normalise.language_candidates(language))
        return sorted(languages)


def find_loops(model, rules, catalogue: ScopeCatalogue, using: str | None = None) -> dict[int, str]:
    """Rules of ``rules`` (saved or not) that would close a loop or start an over-long chain.

    Returns ``{index in rules: "loop" | "self" | "long"}``. ``rules`` must have
    their keys computed (``check_rule_fields``). ``using`` is the database the
    rules are written to (the walk must see the batches written before).
    """
    batch = [_hop(rule) if rule.enabled and rule.match_type == normalise.EXACT else None for rule in rules]
    walked = [(index, hop) for index, hop in enumerate(batch) if hop is not None and hop.target_path is not None]
    if not walked:
        return {}
    catalogue.add(rules)
    graph = _Graph(model, catalogue, rules, using)
    graph.load({hop.target_path for _index, hop in walked} | {hop.source for _index, hop in walked})
    problems = {}
    for index, hop in walked:
        problem = graph.problem(hop, catalogue)
        if problem:
            problems[index] = problem
    return problems


class _Graph:
    """Exact, enabled rules by source path: the database's, with the batch laid over them."""

    def __init__(self, model, catalogue: ScopeCatalogue, rules, using: str | None = None):
        self.manager = model._default_manager.db_manager(using)
        self.languages = catalogue.key_languages()
        self.by_path: dict[str, list[Hop]] = defaultdict(list)
        self.loaded: set[str] = set()
        self.batch_keys = {(rule.match_key, rule.site_scope) for rule in rules}
        for rule in rules:
            if rule.enabled and rule.match_type == normalise.EXACT:
                self.by_path[rule.source].append(_hop(rule))

    def load(self, paths: set[str]) -> None:
        """Fetch the stored rules for ``paths`` and, round by round, for the paths they lead to."""
        for _round in range(MAX_HOPS + 1):
            paths = {path for path in paths if path not in self.loaded}
            if not paths:
                return
            self.loaded.update(paths)
            found = self._fetch(paths)
            paths = {hop.target_path for hop in found if hop.target_path is not None}

    def _fetch(self, paths: set[str]) -> list[Hop]:
        keys = [
            normalise.match_key(normalise.EXACT, language, path)
            for path in sorted(paths)
            for language in self.languages
        ]
        found = []
        for start in range(0, len(keys), IN_CHUNK):
            # by key alone, so every database uses the unique key index (SQLite would pick the
            # type/enabled index and read every exact rule); type and state are checked here
            rows = self.manager.filter(match_key__in=keys[start : start + IN_CHUNK]).values_list(
                "match_key", "site_scope", "source", "site_id", "language", "target", "match_type", "enabled"
            )
            for match_key, scope, source, site_id, language, target, match_type, enabled in rows:
                if match_type != normalise.EXACT or not enabled:
                    continue
                if (match_key, scope) in self.batch_keys or source not in paths:
                    continue  # the batch's version wins; a hash collision is ignored
                hop = Hop((match_key, scope), source, site_id, language, normalise.target_path(target))
                self.by_path[source].append(hop)
                found.append(hop)
        return found

    def best(self, path: str, site_id, language: str) -> Hop | None:
        """The rule the lookup would pick for ``path`` in this scope."""
        best, best_rank = None, -1
        for hop in self.by_path.get(path, ()):
            if hop.site_id not in (None, site_id) or not normalise.language_applies(hop.language, language):
                continue
            rank = normalise.specificity(hop.site_id, hop.language, site_id, language)
            if rank > best_rank:
                best, best_rank = hop, rank
        return best

    def problem(self, hop: Hop, catalogue: ScopeCatalogue) -> str | None:
        if hop.target_path == hop.source:
            return "self"
        for index, (site_id, language) in enumerate(catalogue.scopes(hop)):
            if index and self.best(hop.source, site_id, language) != hop:
                continue  # a finer rule answers the source here
            problem = self._walk(hop, site_id, language)
            if problem:
                return problem
        return None

    def _walk(self, hop: Hop, site_id, language: str) -> str | None:
        path = hop.target_path
        for _hop_number in range(MAX_HOPS):
            if path not in self.loaded:
                self.load({path})
            nxt = self.best(path, site_id, language)
            if nxt is None or nxt.target_path is None:
                return None
            path = nxt.target_path
            if path == hop.source:
                return "loop"
        return "long"
