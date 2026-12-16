"""Local JSON-LD validation: :func:`validate_jsonld` (public, also from ``seo_suite.schema``).

It checks what search engines need and a project can get wrong: valid JSON, the
shape of the document, ``@context``, ``@type``, the required and recommended
properties of the types in :mod:`seo_suite.schema.types`, absolute URLs, ISO 8601
dates and ``@id`` consistency. Nothing is fetched: ``@context`` and every URL are
only read as text. Depth and node limits stop a crafted document early.

Each problem is a :class:`~seo_suite.checking.Finding` with ``url=None``, a
``severity`` and a JSON ``path`` such as ``$.offers.priceCurrency``. The rule ids
are the ``jsonld.*`` rules of ``seo_check`` (:data:`RULES`).
"""

from __future__ import annotations

import datetime
import json
import logging
import re
from collections.abc import Iterable
from typing import Any
from urllib.parse import urlsplit

from ..checking.registry import Finding
from .types import ALIASES, RETIRED, TypeSpec, type_table

__all__ = ["MAX_DEPTH", "MAX_NODES", "RULES", "TOO_LARGE", "validate_blocks", "validate_jsonld"]

logger = logging.getLogger("seo_suite")

#: Stands for a block too large to read in :func:`validate_blocks`.
TOO_LARGE = object()
#: Nesting depth and number of objects and arrays per block; past either, the block's check stops.
MAX_DEPTH = 32
MAX_NODES = 10_000
#: Characters of JSON text read per block (as ``seo_suite.htmlpage`` keeps).
MAX_CHARS = 1_000_000
#: ``@id`` references kept per validation for the dangling check.
MAX_REFERENCES = 10_000

#: Rule id -> (severity, description, hint). ``seo_check`` registers one rule per entry.
RULES = {
    "jsonld.syntax": ("error", "A JSON-LD script is not valid JSON.",
                      "Fix the JSON (a custom JSONLD_SERIALIZER, or raw extra_jsonld / template text)."),
    "jsonld.shape": ("error", "A JSON-LD document is not an object, a list of objects or an object with @graph.",
                     "Write each block as one object, a list of objects, or {\"@context\": ..., \"@graph\": [...]}."),
    "jsonld.context": ("error", "A top-level JSON-LD object has no @context, or not https://schema.org.",
                       "Set \"@context\": \"https://schema.org\" on every top-level object."),
    "jsonld.type": ("error", "A JSON-LD object has no @type, or one that is not a string or a list of strings.",
                    "Give every top-level object a schema.org @type such as \"Article\"."),
    "jsonld.required": ("error", "A property Google requires for the type is missing, empty or malformed.",
                        "Add the property (see Google's structured data docs for the type)."),
    "jsonld.recommended": ("info", "A property Google recommends for the type is missing.",
                           "Optional: adding it can make the rich result more complete."),
    "jsonld.url": ("error", "A URL property is relative, or not http(s).",
                   "Use absolute https URLs (set CANONICAL_DOMAIN so the package's own URLs are absolute)."),
    "jsonld.date": ("error", "A date property is not an ISO 8601 date or date-time.",
                    "Write dates as 2026-05-07 or 2026-05-07T08:00:00+02:00."),
    "jsonld.date_no_timezone": ("info", "datePublished or dateModified is a date-time without a time zone.",
                                "Add an offset (+02:00 or Z); Google otherwise assumes Googlebot's time zone."),
    "jsonld.id_conflict": ("warning", "The same @id names two objects of different @type on one page.",
                           "Give each object its own @id, or the same @type everywhere it is described."),
    "jsonld.id_dangling": ("info", "An {\"@id\": ...} reference names no object on the page.",
                           "Describe the object on the page, or check the id for a typo."),
    "jsonld.empty_value": ("warning", "A property is set to \"\", [] or {}.",
                           "Leave the property out when there is no value."),
    "jsonld.retired": ("warning", "The type's rich result is retired (FAQPage, HowTo): valid, but no rich result.",
                       "Keep it if it is useful to you; Google no longer shows a rich result for it."),
    "jsonld.unknown_type": ("info", "A @type the validator has no table for: only its structure was checked.",
                            "Use Google's Rich Results Test for types outside the package's table."),
    "jsonld.too_deep": ("warning", "A JSON-LD block nests deeper than 32 levels, has more than 10,000 objects "
                        "or is too large; its check stopped.",
                        "Split or flatten the block (use @graph and @id references)."),
}  # fmt: skip

_SCHEMA_PREFIXES = (
    "https://schema.org/", "http://schema.org/", "https://www.schema.org/", "http://www.schema.org/", "schema:"
)  # fmt: skip
_DATE = re.compile(
    r"([0-9]{4})-([0-9]{2})-([0-9]{2})"
    r"(?:T([0-9]{2}):([0-9]{2})(?::([0-9]{2})(?:[.,][0-9]+)?)?(Z|[+-][0-9]{2}(?::?[0-9]{2})?)?)?\Z"
)
_TIMEZONE_FIELDS = frozenset({"datePublished", "dateModified"})
_PLAIN_KEY = re.compile(r"[A-Za-z_@][A-Za-z0-9_@-]*\Z")
_AVAILABILITY = frozenset(
    {"BackOrder", "Discontinued", "InStock", "InStoreOnly", "LimitedAvailability", "MadeToOrder", "OnlineOnly",
     "OutOfStock", "PreOrder", "PreSale", "Reserved", "SoldOut"}
)  # fmt: skip
_EMPTY_TYPES = (str, list, dict)


class _Stop(Exception):
    """The block is too deep or too large: stop checking it."""


def format_path(path: tuple) -> str:
    """``("offers", 0, "price")`` -> ``$.offers[0].price``."""
    parts = ["$"]
    for segment in path:
        if isinstance(segment, int):
            parts.append(f"[{segment}]")
        elif not isinstance(segment, str):  # a non-str dict key from a Python caller
            parts.append(f"[{_short(segment, 40)}]")
        elif _PLAIN_KEY.match(segment):
            parts.append(f".{segment}")
        else:
            parts.append(f"[{json.dumps(segment, ensure_ascii=False)}]")
    return "".join(parts)


def _short(value: Any, limit: int = 80) -> str:
    try:
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    except (TypeError, ValueError, RecursionError):  # huge ints, cycles, deep nesting, odd keys
        text = f"<{type(value).__name__}>"
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _short_type(name: str) -> str:
    for prefix in _SCHEMA_PREFIXES:
        if name.startswith(prefix):
            return name[len(prefix) :]
    return name


def _is_empty(value: Any) -> bool:
    if isinstance(value, str):
        return not value.strip()
    return value is None or (isinstance(value, _EMPTY_TYPES) and not value)


def _lookup(node: dict, dotted: str) -> Any:
    """``node[a][b]`` for ``"a.b"``; ``None`` when a step is missing or not an object."""
    value: Any = node
    for step in dotted.split("."):
        if isinstance(value, list) and value:
            value = value[0]
        if not isinstance(value, dict):
            return None
        value = value.get(step)
    return value


def _schema_org(value: Any) -> str | None:
    """``"https"`` when ``@context`` names https://schema.org, ``"http"`` for http://, else ``None``."""
    if isinstance(value, str):
        text = value.strip().rstrip("/").lower()
        text = text.removesuffix("/docs/jsonldcontext.jsonld").replace("://www.", "://")
        return {"https://schema.org": "https", "http://schema.org": "http"}.get(text)
    values = value if isinstance(value, list) else list(value.values()) if isinstance(value, dict) else []
    found = {_schema_org(item) for item in values if isinstance(item, str | dict | list)}
    return "https" if "https" in found else "http" if "http" in found else None


def _absolute_http(value: str) -> bool:
    try:
        parts = urlsplit(value.strip())
    except ValueError:
        return False
    return parts.scheme.lower() in ("http", "https") and bool(parts.netloc)


def date_problem(value: Any) -> str | None:
    """Why ``value`` is not an ISO 8601 date or date-time (``None`` when it is).

    An own pattern, not ``fromisoformat``: that accepts different forms on Python 3.10 and 3.11+.
    """
    if isinstance(value, datetime.date):  # a dict passed in directly
        if isinstance(value, datetime.datetime):  # the default serializer writes str(value): a space, not "T"
            return f"a Python datetime, written as {str(value)!r}; pass value.isoformat()"
        return None
    match = _DATE.match(value) if isinstance(value, str) else None
    if match is None:
        return "not an ISO 8601 date (YYYY-MM-DD or YYYY-MM-DDThh:mm:ss+hh:mm)"
    return _range_problem(match.groups())


def _range_problem(groups: tuple) -> str | None:
    year, month, day, hour, minute, second, zone = groups
    try:
        datetime.date(int(year), int(month), int(day))
    except ValueError:
        return "not a calendar date"
    if hour is not None and (int(hour) > 23 or int(minute) > 59 or int(second or 0) > 60):
        return "not a valid time of day"
    if zone and zone != "Z" and (int(zone[1:3]) > 23 or int(zone[-2:] if len(zone) > 3 else 0) > 59):
        return "not a valid time zone offset"
    return None


def _no_timezone(value: Any) -> bool:
    match = _DATE.match(value) if isinstance(value, str) else None
    return match is not None and match.group(4) is not None and match.group(7) is None


class _Validator:
    """Validates one or more JSON-LD documents of one page; ``@id`` checks span all of them."""

    def __init__(self) -> None:
        self.findings: list[Finding] = []
        self.table = type_table()
        self.ids: dict[str, tuple[frozenset, tuple, int | None]] = {}
        self.conflicts: set[str] = set()
        self.references: list[tuple[str, tuple, int | None]] = []
        self.block: int | None = None
        self.unknown: set[str] = set()
        self.nodes = 0

    # -- reporting ----------------------------------------------------------------------
    def add(self, rule_id: str, path: tuple, message: str, severity: str | None = None, **detail) -> None:
        if self.block is not None:
            detail["block"] = self.block
        self.findings.append(
            Finding(rule_id, None, message, severity or RULES[rule_id][0], detail or None, format_path(path))
        )

    # -- documents ----------------------------------------------------------------------
    def document(self, data: Any, block: int | None = None) -> None:
        """Check one JSON-LD document: JSON text, an object, or a list of objects."""
        self.block, self.unknown, self.nodes = block, set(), 0
        if isinstance(data, str | bytes):
            if len(data) > MAX_CHARS:
                self.add("jsonld.too_deep", (), f"the block is over {MAX_CHARS:,} characters; it was not checked")
                return
            try:
                data = json.loads(data)
            except RecursionError:
                self.add("jsonld.too_deep", (), "the JSON nests too deeply to read")
                return
            except ValueError as exc:
                self.add("jsonld.syntax", (), f"not valid JSON: {_short(str(exc), 160)}")
                return
        try:
            self._top(data)
        except _Stop:
            pass
        except (TypeError, ValueError, RecursionError, AttributeError):
            # Odd Python input (huge ints, cycles); a validator bug must not break the caller.
            logger.warning("seo_suite: a JSON-LD block could not be validated", exc_info=True)
            self.add("jsonld.shape", (), "the block could not be checked (see the seo_suite log)")

    def _top(self, data: Any) -> None:
        if isinstance(data, dict):
            self._context(data, ())
            graph = data.get("@graph")
            if graph is None:
                self.walk(data, (), top=True)
                return
            self._graph(data, graph)
        elif isinstance(data, list) and data and all(isinstance(item, dict) for item in data):
            for index, item in enumerate(data):
                self._context(item, (index,))
                self.walk(item, (index,), top=True)
        else:
            kind = "an empty list" if data == [] else type(data).__name__
            if isinstance(data, list):
                kind = "a list with items that are not objects"
            self.add("jsonld.shape", (), f"the document is {kind}, not an object or a list of objects")

    def _graph(self, data: dict, graph: Any) -> None:
        items = graph if isinstance(graph, list) else [graph]
        if not items or not all(isinstance(item, dict) for item in items):
            self.add("jsonld.shape", ("@graph",), "@graph must hold one or more objects")
            return
        outer = {key: value for key, value in data.items() if key != "@graph"}
        if "@type" in outer:
            self.walk(outer, (), top=True)
        for index, item in enumerate(items):
            self.walk(item, ("@graph", index) if isinstance(graph, list) else ("@graph",), top=True)

    def _context(self, node: dict, path: tuple) -> None:
        if "@context" not in node:
            self.add("jsonld.context", path, 'no @context (expected "https://schema.org")')
            return
        scheme = self._schema_scheme(node["@context"])
        if scheme == "http":
            self.add("jsonld.context", (*path, "@context"), "@context is http://schema.org; https is preferred",
                     severity="info")  # fmt: skip
        elif scheme is None:
            self.add("jsonld.context", (*path, "@context"),
                     f"@context {_short(node['@context'])} is not https://schema.org")  # fmt: skip

    @staticmethod
    def _schema_scheme(value: Any) -> str | None:
        try:
            return _schema_org(value)
        except RecursionError:
            return None

    # -- the walk -----------------------------------------------------------------------
    def walk(self, root: dict, path: tuple, *, top: bool = False) -> None:
        """Every object and array under ``root``, depth first, without recursion."""
        stack: list[tuple[Any, tuple, bool]] = [(root, path, top)]
        while stack:
            value, where, is_top = stack.pop()
            self.nodes += 1
            if self.nodes > MAX_NODES or len(where) > MAX_DEPTH:
                limit = f"more than {MAX_NODES:,} objects" if self.nodes > MAX_NODES else f"deeper than {MAX_DEPTH}"
                self.add("jsonld.too_deep", where, f"the block is {limit}; the rest of it was not checked")
                raise _Stop
            if isinstance(value, list):
                children = enumerate(value)
            else:
                self.node(value, where, is_top)
                children = ((key, item) for key, item in value.items() if key != "@context")
            for key, item in reversed(list(children)):
                if isinstance(item, dict | list):
                    stack.append((item, (*where, key), False))

    def node(self, node: dict, path: tuple, top: bool) -> None:
        keys = node.keys()
        if "@value" in keys:
            return
        if "@id" in keys and keys <= {"@id", "@type"} and not top:
            # A reference ({"@id": ...}, perhaps typed): described elsewhere, so no property checks.
            if isinstance(node["@id"], str) and len(self.references) < MAX_REFERENCES:
                self.references.append((node["@id"], path, self.block))
            if "@type" in keys:
                self._identify(node, path, self._types(node, path, top), described=False)
            return
        names = self._types(node, path, top)
        self._identify(node, path, names)
        specs = self._specs(names, path, top)
        missing: set[str] = set()
        for name, spec in specs:
            missing |= self._required(node, path, name, spec)
            self._recommended(node, path, name, spec)
            self._urls(node, path, spec)
            self._dates(node, path, spec)
        if "BreadcrumbList" in names:
            self._breadcrumbs(node, path)
        if "Offer" in names:
            self._offer(node, path)
        self._empty_values(node, path, missing)

    def _empty_values(self, node: dict, path: tuple, missing: set[str]) -> None:
        for key, value in node.items():
            if not isinstance(key, str) or key.startswith("@") or key in missing:
                continue
            if isinstance(value, _EMPTY_TYPES) and not value:
                self.add("jsonld.empty_value", (*path, key), f"{key} is {json.dumps(value)}; leave it out instead")

    # -- types and ids ------------------------------------------------------------------
    def _types(self, node: dict, path: tuple, top: bool) -> list[str]:
        value = node.get("@type")
        if value is None:
            if top:
                self.add("jsonld.type", path, "no @type")
            return []
        values = value if isinstance(value, list) else [value]
        if not values or not all(isinstance(name, str) and name.strip() for name in values):
            self.add("jsonld.type", (*path, "@type"), f"@type {_short(value)} is not a string or a list of strings")
            return []
        return [_short_type(name.strip()) for name in values]

    def _identify(self, node: dict, path: tuple, names: list[str], *, described: bool = True) -> None:
        """Record a described node's ``@id`` (a typed reference is only compared, not recorded)."""
        node_id = node.get("@id")
        if not isinstance(node_id, str):
            return
        types = frozenset(names)
        seen = self.ids.get(node_id)
        if seen is None:
            if described:
                self.ids[node_id] = (types, path, self.block)
            return
        # Disjoint types only: ["Organization", "LocalBusiness"] and "Organization" are one entity.
        if types and seen[0] and not types & seen[0] and node_id not in self.conflicts:
            self.conflicts.add(node_id)
            self.add("jsonld.id_conflict", (*path, "@id"),
                     f"@id {_short(node_id)} has @type {'/'.join(sorted(types))} here and "
                     f"{'/'.join(sorted(seen[0]))} at {format_path(seen[1])}", other=format_path(seen[1]))  # fmt: skip

    def _specs(self, names: list[str], path: tuple, top: bool) -> list[tuple[str, TypeSpec]]:
        specs = []
        for name in names:
            if name in RETIRED:
                self.add("jsonld.retired", (*path, "@type"), f"{name}: {RETIRED[name]}; the markup is valid")
            spec = self._spec(name)
            if spec is not None:
                specs.append((name, spec))
        unknown = [name for name in names if name not in RETIRED and self._spec(name) is None]
        if not specs and top:  # nested PostalAddress, Review, ... would only add noise
            for name in unknown:
                if name not in self.unknown:
                    self.unknown.add(name)
                    self.add("jsonld.unknown_type", (*path, "@type"), f"{name}: only the structure was checked")
        return specs

    def _spec(self, name: str) -> TypeSpec | None:
        """The type's own entry (an extension may describe an alias), else its alias's."""
        return self.table.get(name) or self.table.get(ALIASES.get(name, name))

    # -- properties ---------------------------------------------------------------------
    def _required(self, node: dict, path: tuple, name: str, spec: TypeSpec) -> set[str]:
        missing: set[str] = set()
        for entry in spec.required:
            choices = entry if isinstance(entry, tuple) else (entry,)
            if any(not _is_empty(_lookup(node, choice)) for choice in choices):
                continue
            first = choices[0].split(".", 1)[0]
            missing.update(choice.split(".", 1)[0] for choice in choices)
            either = f" (or {', '.join(choices[1:])})" if len(choices) > 1 else ""
            state = "empty" if first in node else "missing"
            self.add("jsonld.required", (*path, first), f"{name}: required property {first}{either} is {state}",
                     severity=spec.severity, type=name, property=first)  # fmt: skip
        return missing

    def _recommended(self, node: dict, path: tuple, name: str, spec: TypeSpec) -> None:
        for prop in spec.recommended:
            if prop not in node:
                self.add("jsonld.recommended", (*path, prop), f"{name}: recommended property {prop} is missing",
                         type=name, property=prop)  # fmt: skip

    def _urls(self, node: dict, path: tuple, spec: TypeSpec) -> None:
        for prop in spec.url:
            value = node.get(prop)
            values = value if isinstance(value, list) else [value]
            for index, item in enumerate(values):
                if isinstance(item, str) and item and not _absolute_http(item):
                    where = (*path, prop, index) if isinstance(value, list) else (*path, prop)
                    self.add("jsonld.url", where, f"{prop} {_short(item)} is not an absolute http(s) URL")

    def _dates(self, node: dict, path: tuple, spec: TypeSpec) -> None:
        for prop in spec.date:
            value = node.get(prop)
            if value is None or value == "":
                continue
            problem = date_problem(value)
            if problem is not None:
                self.add("jsonld.date", (*path, prop), f"{prop} {_short(value)} is {problem}")
            elif prop in _TIMEZONE_FIELDS and _no_timezone(value):
                self.add("jsonld.date_no_timezone", (*path, prop), f"{prop} {_short(value)} has no time zone")

    def _offer(self, node: dict, path: tuple) -> None:
        currency = node.get("priceCurrency", _lookup(node, "priceSpecification.priceCurrency"))
        if isinstance(currency, str) and currency and not re.fullmatch(r"[A-Z]{3}", currency):
            self.add("jsonld.required", (*path, "priceCurrency"),
                     f"Offer: priceCurrency {_short(currency)} is not a three-letter ISO 4217 code",
                     type="Offer", property="priceCurrency")  # fmt: skip
        availability = node.get("availability")
        if isinstance(availability, str) and availability and _short_type(availability) not in _AVAILABILITY:
            self.add("jsonld.recommended", (*path, "availability"),
                     f"Offer: availability {_short(availability)} is not a schema.org ItemAvailability value "
                     "such as https://schema.org/InStock", type="Offer", property="availability")  # fmt: skip

    def _breadcrumbs(self, node: dict, path: tuple) -> None:
        elements = node.get("itemListElement")
        if isinstance(elements, dict):
            elements = [elements]
        if not isinstance(elements, list):
            return
        last = 0
        for index, element in enumerate(elements):
            where = (*path, "itemListElement", index)
            if not isinstance(element, dict):
                self.add("jsonld.required", where, "BreadcrumbList: an itemListElement value is not a ListItem")
                continue
            last = self._list_item(element, where, last, final=index == len(elements) - 1)

    def _list_item(self, element: dict, where: tuple, last: int, *, final: bool) -> int:
        position = element.get("position")
        number = int(position) if isinstance(position, str) and re.fullmatch(r"[0-9]{1,9}", position) else position
        if isinstance(number, bool) or not isinstance(number, int) or number < 1 or number <= last:
            self.add("jsonld.required", (*where, "position"),
                     f"ListItem: position {_short(position)} must be a whole number of 1 or more, increasing",
                     type="ListItem", property="position")  # fmt: skip
        item = element.get("item")
        named = not _is_empty(element.get("name")) or (isinstance(item, dict) and not _is_empty(item.get("name")))
        if not named:
            self.add("jsonld.required", (*where, "name"), "ListItem: required property name is missing",
                     type="ListItem", property="name")  # fmt: skip
        if not final and _is_empty(item):
            self.add("jsonld.required", (*where, "item"),
                     "ListItem: required property item is missing (only the last crumb may leave it out)",
                     type="ListItem", property="item")  # fmt: skip
        return number if isinstance(number, int) and not isinstance(number, bool) else last

    # -- end ----------------------------------------------------------------------------
    def close(self) -> list[Finding]:
        self.block = None
        for node_id, path, block in self.references:
            if node_id not in self.ids:
                self.block = block
                self.add("jsonld.id_dangling", path, f'{{"@id": {_short(node_id)}}} names no object on the page')
        self.block = None
        return self.findings


def validate_jsonld(data: Any) -> list[Finding]:
    """Check one JSON-LD document locally and return its problems (``[]`` when there are none).

    ``data`` is JSON text (``str``), an object (``dict``) or a list of objects. Nothing
    is fetched. Findings have ``url=None``, a ``severity`` and a JSON ``path``.
    """
    validator = _Validator()
    validator.document(data)
    return validator.close()


def validate_blocks(blocks: Iterable[Any]) -> list[Finding]:
    """Check the JSON-LD blocks of one page together (``@id`` checks span them).

    Each finding's ``detail["block"]`` is the block's index; :data:`TOO_LARGE` stands for
    a block too large to read. Internal: ``seo_check`` and
    :func:`seo_suite.testing.assert_valid_jsonld` use it.
    """
    validator = _Validator()
    for index, block in enumerate(blocks):
        if block is TOO_LARGE:
            validator.block = index
            validator.add("jsonld.too_deep", (), "the block is too large to read; it was not checked")
        else:
            validator.document(block, index)
    return validator.close()
