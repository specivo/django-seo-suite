"""Rule validation shared by the admin form, ``Redirect.clean()`` and bulk writers.

:func:`validate_rule` returns errors (the rule must not be saved) and warnings
(it may be saved, but the maintainer should know). A save costs at most
:data:`MAX_HOPS` indexed queries for the chain walk, plus one for duplicates.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from urllib.parse import unquote

from django.core.exceptions import ValidationError
from django.utils.translation import gettext as _

from . import normalise
from .lookup import query_exact_rule
from .regex import pattern_problem, template_kind, template_problem

#: The longest chain the save-time walk follows before it reports a loop.
MAX_HOPS = 10

#: The ``language`` column's length.
LANGUAGE_MAX_LENGTH = 10
LANGUAGE_PATTERN = re.compile(r"^[a-z]{2,3}(-[a-z0-9]{1,8})*$")


@dataclass
class ValidationResult:
    errors: dict[str, list[str]] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)

    def error(self, name: str, message: str) -> None:
        self.errors.setdefault(name, []).append(message)

    @property
    def ok(self) -> bool:
        return not self.errors


def validate_rule(rule, *, raise_errors: bool = False) -> ValidationResult:
    """Check ``rule`` (a ``Redirect``, saved or not); normalise its source and language in place.

    The field checks of :func:`check_rule_fields`, then the checks that read the
    database: duplicates, self redirects, loops and chains, URL patterns. With
    ``raise_errors`` a ``ValidationError`` (keyed by field) is raised when there
    are errors; warnings are returned either way.
    """
    result = check_rule_fields(rule)
    if result.ok:
        _check_duplicate(rule, result)
        if rule.match_type == normalise.EXACT:
            _check_chain(rule, result)
            _check_url_pattern(rule, result)
    if raise_errors and result.errors:
        raise ValidationError(result.errors)
    return result


def check_rule_fields(rule) -> ValidationResult:
    """The checks of :func:`validate_rule` that need no database: language, source, target.

    Normalises ``source`` and ``language`` in place and, when there is no error,
    computes the key columns (``compute_keys``). Bulk writers (the import) use it
    for every row and walk loops for a whole batch at once instead of per rule.
    """
    result = ValidationResult()
    _check_language(rule, result)
    source_ok = _check_source(rule, result)
    target_ok = _check_target(rule, result)
    if source_ok and target_ok and result.ok:
        rule.compute_keys()
    return result


def _check_language(rule, result: ValidationResult) -> None:
    rule.language = normalise.normalise_language(rule.language)
    if rule.language and (len(rule.language) > LANGUAGE_MAX_LENGTH or not LANGUAGE_PATTERN.match(rule.language)):
        result.error("language", _("Enter a language code such as en or pt-br, or leave it blank for all languages."))


def _source_problem(rule) -> str | None:
    source = rule.source or ""
    if not source:
        return _("Enter a source.")
    if len(source) > normalise.MAX_LENGTH:
        return _("The source is longer than %(max)s characters.") % {"max": normalise.MAX_LENGTH}
    if rule.match_type == normalise.REGEX:
        problem = pattern_problem(source)
        return _("This regular expression cannot be used: %(problem)s.") % {"problem": problem} if problem else None
    if "?" in source or "#" in source:
        return _("Enter a path only, without a query string or fragment ('?' or '#').")
    return _encoding_problem(source)


def _encoding_problem(source: str) -> str | None:
    try:
        decoded = unquote(source, errors="strict")
    except UnicodeDecodeError:
        return _("The source has percent-escapes that are not UTF-8; no request can reach it.")
    if normalise.has_control_characters(decoded):
        return _("The source contains control characters.")
    return None


def _regex_source_warnings(source: str) -> list[str]:
    """Patterns that are valid but can never match the normalised path they are tested on."""
    warnings = []
    if source != "/" and source.rstrip("$").endswith("/"):
        warnings.append(_("Paths are matched without their trailing slash, so this pattern never matches."))
    if not source.isascii():
        warnings.append(_("Paths are matched percent-encoded (é is %C3%A9), so non-ASCII letters never match."))
    return warnings


def _check_source(rule, result: ValidationResult) -> bool:
    problem = _source_problem(rule)
    if problem:
        result.error("source", problem)
        return False
    if rule.match_type == normalise.REGEX:
        result.warnings.extend(_regex_source_warnings(rule.source))
    if rule.match_type == normalise.EXACT:
        rule.source = normalise.normalise_path(rule.source)
        if len(rule.source) > normalise.MAX_LENGTH:  # encoding can lengthen it (é becomes %C3%A9)
            result.error(
                "source", _("The encoded source is longer than %(max)s characters.") % {"max": normalise.MAX_LENGTH}
            )
            return False
    return True


def _redirect_target_problem(rule, target: str) -> str | None:
    regex = rule.match_type == normalise.REGEX
    kind = template_kind(target) if regex else normalise.target_kind(target)
    if kind == normalise.TARGET_NONE:
        return _("A redirect needs a target.")
    if len(target) > normalise.MAX_LENGTH:
        return _("The target is longer than %(max)s characters.") % {"max": normalise.MAX_LENGTH}
    if kind == normalise.TARGET_INVALID:
        return _("Enter a path that starts with a single '/', or a full http:// or https:// URL, without spaces.")
    if regex:
        problem = template_problem(rule.source, target)
        if problem:
            return _("This target cannot be used: %(problem)s.") % {"problem": problem}
    return None


def _check_target(rule, result: ValidationResult) -> bool:
    target = rule.target or ""
    if rule.status in rule.NO_TARGET_STATUSES:
        problem = _("Leave the target blank for status %(status)s.") % {"status": rule.status} if target else None
    else:
        problem = _redirect_target_problem(rule, target)
    if problem:
        result.error("target", problem)
        return False
    return True


def _check_duplicate(rule, result: ValidationResult) -> None:
    qs = type(rule)._default_manager.filter(match_key=rule.match_key, site_scope=rule.site_scope)
    if rule.pk is not None:
        qs = qs.exclude(pk=rule.pk)
    if qs.exists():
        result.error("source", _("A rule for this source, site and language already exists."))


#: Most finer (site, language) scopes a save walks; beyond it the save warns to run the check command.
MAX_SCOPES = 20


def _scopes(rule) -> tuple[list[tuple[int | None, str]], bool]:
    """The rule's own scope, then the finer ones it also answers (a site or language of its "all").

    A rule for all sites or all languages also applies where finer rules live, so a
    loop can close there only. Returns the scopes and whether the list was cut.
    """
    from .models import Redirect

    rows = Redirect.objects.filter(match_type=normalise.EXACT, enabled=True)
    sites = [rule.site_id]
    if rule.site_id is None:
        sites += list(rows.exclude(site_scope=0).values_list("site_scope", flat=True).distinct()[: MAX_SCOPES + 1])
    languages = [rule.language]
    if not rule.language:
        languages += list(rows.exclude(language="").values_list("language", flat=True).distinct()[: MAX_SCOPES + 1])
    scopes = [(site, lang) for site in sites for lang in languages]
    return scopes[: MAX_SCOPES + 1], len(scopes) > MAX_SCOPES + 1


def _shadowed(rule, site_id, language) -> bool:
    """A more specific rule for the same source answers this scope instead of ``rule``."""
    other = query_exact_rule(rule.source, site_id, language, exclude_pk=rule.pk)
    mine = normalise.specificity(rule.site_id, rule.language, site_id, language)
    return other is not None and normalise.specificity(other.site_id, other.language, site_id, language) > mine


def _walk(rule, path: str, site_id, language) -> tuple[str | None, str | None]:
    """Follow ``path`` in one scope: (problem, final target)."""
    final = None
    for _hop in range(MAX_HOPS):
        nxt = query_exact_rule(path, site_id, language, exclude_pk=rule.pk)
        if nxt is None:
            return None, final
        final = nxt.target or str(nxt.status)
        path = normalise.target_path(nxt.target)
        if path is None:
            return None, final
        if path == rule.source:
            return "loop", final
    return "long", final


def _check_chain(rule, result: ValidationResult) -> None:
    """Refuse self redirects and loops (in every scope the rule answers); warn about chains."""
    path = normalise.target_path(rule.target)
    if path is None:
        return
    if path == rule.source:
        result.error("target", _("The target is the source itself."))
        return
    scopes, cut = _scopes(rule)
    for index, (site_id, language) in enumerate(scopes):
        if index and _shadowed(rule, site_id, language):
            continue
        problem, final = _walk(rule, path, site_id, language)
        if problem == "loop":
            result.error("target", _("The target redirects back to the source: this would be a loop."))
            return
        if problem == "long":
            result.error("target", _("The target starts a chain of more than %(max)s redirects.") % {"max": MAX_HOPS})
            return
        if index == 0 and final is not None:
            result.warnings.append(
                _("The target %(target)s is redirected again; visitors end at %(final)s.")
                % {"target": rule.target, "final": final}
            )
    if cut:
        result.warnings.append(
            _("Rules for many sites or languages exist: run manage.py seo_redirects check for loops.")
        )


def _check_url_pattern(rule, result: ValidationResult) -> None:
    from django.urls import Resolver404, resolve

    path = unquote(rule.source)
    for candidate in (path, path.rstrip("/") + "/"):
        try:
            resolve(candidate)
        except Resolver404:
            continue
        except Exception:  # noqa: BLE001 - a broken URLconf is not this rule's problem
            return
        result.warnings.append(
            _("%(source)s matches a URL pattern of the site: the rule fires only when that view answers 404.")
            % {"source": rule.source}
        )
        return
