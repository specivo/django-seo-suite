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
_LANGUAGE = re.compile(r"^[a-z]{2,3}(-[a-z0-9]{1,8})*$")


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

    With ``raise_errors`` a ``ValidationError`` (keyed by field) is raised when
    there are errors; warnings are returned either way.
    """
    result = ValidationResult()
    _check_language(rule, result)
    source_ok = _check_source(rule, result)
    target_ok = _check_target(rule, result)
    if source_ok and target_ok and result.ok:
        rule.compute_keys()
        _check_duplicate(rule, result)
        if rule.match_type == normalise.EXACT:
            _check_chain(rule, result)
            _check_url_pattern(rule, result)
    if raise_errors and result.errors:
        raise ValidationError(result.errors)
    return result


def _check_language(rule, result: ValidationResult) -> None:
    rule.language = normalise.normalise_language(rule.language)
    if rule.language and (len(rule.language) > LANGUAGE_MAX_LENGTH or not _LANGUAGE.match(rule.language)):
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
    if normalise.has_control_characters(unquote(source)):
        return _("The source contains control characters.")
    return None


def _check_source(rule, result: ValidationResult) -> bool:
    problem = _source_problem(rule)
    if problem:
        result.error("source", problem)
        return False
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


def _check_chain(rule, result: ValidationResult) -> None:
    """Refuse self redirects and loops; warn about chains, naming the final target."""
    path = normalise.target_path(rule.target)
    if path is None:
        return
    if path == rule.source:
        result.error("target", _("The target is the source itself."))
        return
    final = None
    for _hop in range(MAX_HOPS):
        nxt = query_exact_rule(path, rule.site_id, rule.language, exclude_pk=rule.pk)
        if nxt is None:
            break
        final = nxt.target or str(nxt.status)
        path = normalise.target_path(nxt.target)
        if path is None:
            break
        if path == rule.source:
            result.error("target", _("The target redirects back to the source: this would be a loop."))
            return
    else:
        result.error("target", _("The target starts a chain of more than %(max)s redirects.") % {"max": MAX_HOPS})
        return
    if final is not None:
        result.warnings.append(
            _("The target %(target)s is redirected again; visitors end at %(final)s.")
            % {"target": rule.target, "final": final}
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
