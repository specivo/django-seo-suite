"""The ``SeoMetadata`` value object and its merge/finalize semantics.

A single immutable-ish dataclass carries every renderable SEO attribute. Several
*providers* each produce a partial ``SeoMetadata`` and the resolver merges them
in precedence order (low -> high).

Three-state fields are the crux of the design. Every field defaults to the
``UNSET`` sentinel:

* ``UNSET``  -> "this provider has no opinion": the lower-precedence value
  survives the merge.
* ``None`` / ``""`` -> "explicit empty": wins over lower precedence and renders
  nothing (e.g. a page that deliberately emits no meta description).

This distinction is why fields cannot simply default to ``None``.

The three states hold for every field kind:

* scalars: the higher value wins unless it is ``UNSET``.
* ``og`` / ``twitter`` (dicts): deep-merged key by key. ``None`` for the whole
  dict clears it (the result is ``{}``); ``{}`` changes nothing; a key set to
  ``None`` clears only that key.
* ``jsonld`` / ``extra_head`` (lists): accumulated, lower entries then higher.
  ``None`` clears what came from below (the result is ``[]``); ``[]`` adds
  nothing.
* ``hreflang``: replaced wholesale by the higher layer.
* ``og_image``: a layer that sets it (to a value or an explicit empty) writes it
  into the merged ``og['image']`` and ``twitter['image']``, overriding every
  lower layer, unless the same layer also sets that dict's ``image`` key (the
  explicit key wins within a layer). An explicit empty removes the image.

A clear only affects the layers below; a still higher layer can set values again.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, fields, replace
from typing import Any, NamedTuple

from django.utils.functional import Promise

from .conf import get_settings
from .robots import RobotsDirectives, _normalised_text

logger = logging.getLogger("seo_suite")


class _Unset:
    """Sentinel meaning 'no opinion expressed'. Falsy, singleton-ish."""

    _instance = None

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __bool__(self) -> bool:
        return False

    def __repr__(self) -> str:
        return "UNSET"

    def __reduce__(self):
        return (_Unset, ())


UNSET = _Unset()


class HreflangAlt(NamedTuple):
    """One ``<link rel="alternate" hreflang>`` entry. ``lang`` may be 'x-default'."""

    lang: str
    href: str


# Fields whose value is a dict and should be deep-merged key-by-key.
_DICT_FIELDS = ("og", "twitter")
# Fields whose value is a list and should be accumulated (appended) on merge.
_ACCUMULATE_FIELDS = ("jsonld", "extra_head")
# Fields whose value is a list and should be replaced wholesale (higher wins).
_REPLACE_LIST_FIELDS = ("hreflang",)


@dataclass(frozen=True)
class SeoMetadata:
    """Partial or complete SEO metadata for a page."""

    title: Any = UNSET
    title_suffix: Any = UNSET
    h1: Any = UNSET
    meta_description: Any = UNSET
    meta_keywords: Any = UNSET
    robots: Any = UNSET
    canonical_url: Any = UNSET
    hreflang: Any = UNSET          # list[HreflangAlt]
    og: Any = UNSET                # dict[str, str]
    twitter: Any = UNSET           # dict[str, str]
    og_image: Any = UNSET          # str (url); folded into og/twitter on finalize
    jsonld: Any = UNSET            # list[dict]
    extra_head: Any = UNSET        # list[str | SafeString]

    # ------------------------------------------------------------------ build
    @classmethod
    def partial(cls, **kwargs: Any) -> SeoMetadata:
        """Construct metadata setting only the named fields (rest stay UNSET)."""
        unknown = set(kwargs) - {f.name for f in fields(cls)}
        if unknown:
            raise TypeError(f"Unknown SeoMetadata field(s): {', '.join(sorted(unknown))}")
        return cls(**kwargs)

    # ------------------------------------------------------------------ merge
    @classmethod
    def merge(cls, lower: SeoMetadata, higher: SeoMetadata) -> SeoMetadata:
        """Merge two layers; ``higher`` wins per-field where it has an opinion.

        Scalars: higher wins unless UNSET (so explicit None/"" overrides).
        og/twitter: deep-merged key by key (UNSET values skipped); ``None``
        clears the whole dict, ``{}`` changes nothing.
        hreflang: replaced wholesale when higher provides a list.
        jsonld/extra_head: accumulated (lower then higher); ``None`` clears the
        lower entries, ``[]`` adds nothing.
        og_image: merged as a scalar, and when ``higher`` sets it (value or
        explicit empty) it is also written into the merged ``og['image']`` and
        ``twitter['image']`` so it beats any lower layer's image. A dict of the
        same layer that sets its own ``image`` key keeps that key. An explicit
        empty is written as ``None``, which clears the image.
        """
        merged = {
            f.name: _merge_field(f.name, getattr(lower, f.name), getattr(higher, f.name)) for f in fields(cls)
        }
        _apply_og_image(merged, higher)
        return cls(**merged)

    @classmethod
    def merge_all(cls, layers: list[SeoMetadata]) -> SeoMetadata:
        """Fold a low->high ordered list of layers into one."""
        result = cls()
        for layer in layers:
            if layer is None:
                continue
            result = cls.merge(result, layer)
        return result

    # --------------------------------------------------------------- finalize
    def finalize(self, *, canonicalizer=None) -> FinalizedSeoMetadata:
        """Resolve derived values and turn UNSET into render-ready blanks.

        * folds ``og_image`` into ``og['image']`` / ``twitter['image']`` when
          the dict has no ``image`` key (a fallback for metadata finalized
          without going through ``merge``; ``merge`` already wrote the image
          of the highest layer that set one, or ``None`` to clear it),
        * auto-fills ``og`` title/description/url and ``twitter``
          title/description from page-level values when blank,
        * drops ``og`` / ``twitter`` keys whose value is ``None`` or ``""``
          (explicit empties render nothing),
        * defaults ``twitter['card']`` based on image presence (``summary``
          when the image was cleared),
        * absolutizes ``canonical_url`` and the final ``og['image']``,
          ``og['url']`` and ``twitter['image']`` via the optional
          ``canonicalizer`` (non-string and ``data:`` values are left alone),
        * turns ``robots`` into a string: a dict or ``RobotsDirectives`` is
          serialised; a string is kept as written unless
          ``SEO_SUITE["ROBOTS_NORMALISE"]`` is on (``"index,follow"`` ->
          ``"index, follow"``),
        * converts remaining UNSET scalars to ``None`` and lists/dicts to empty.
        """
        title = _clean(self.title)
        description = _clean(self.meta_description)
        canonical = _finalize_canonical(self.canonical_url, canonicalizer)

        og = _as_dict(self.og)
        twitter = _as_dict(self.twitter)
        image = self.og_image if self.og_image not in (UNSET, None, "") else og.get("image")

        _fill_og(og, image=image, title=title, description=description, canonical=canonical)
        _fill_twitter(twitter, og, image=image)

        og = _drop_empty(og)
        twitter = _drop_empty(twitter)
        _default_twitter_card(twitter, og)
        _absolutize_social(og, twitter, canonicalizer)

        return FinalizedSeoMetadata(
            title=title,
            title_suffix=_clean(self.title_suffix) or "",
            h1=_clean(self.h1),
            meta_description=_clean(self.meta_description),
            meta_keywords=_clean(self.meta_keywords),
            robots=_finalize_robots(self.robots),
            canonical_url=canonical,
            hreflang=_as_list(self.hreflang),
            og=og,
            twitter=twitter,
            jsonld=_as_list(self.jsonld),
            extra_head=_as_list(self.extra_head),
        )

    def with_values(self, **kwargs: Any) -> SeoMetadata:
        """Return a copy with the given fields replaced."""
        return replace(self, **kwargs)


def _clean(value: Any) -> Any:
    """UNSET -> None; otherwise pass through (None/"" preserved as explicit empty)."""
    return None if value is UNSET else value


def _finalize_robots(value: Any) -> str | None:
    """The robots string; ``UNSET`` and ``None`` give ``None``, ``""`` stays ``""``.

    A string is returned as written, so an upgrade renders every stored value
    exactly as before; with ``SEO_SUITE["ROBOTS_NORMALISE"]`` it is normalised
    (``"index,follow"`` -> ``"index, follow"``). A dict or a ``RobotsDirectives``
    is always serialised. A value of an unsupported type is logged and dropped
    (``None``): bad data must not break the page.
    """
    if value is UNSET or value is None:
        return None
    if isinstance(value, Promise):
        value = str(value)  # a lazy translation
    try:
        if isinstance(value, str):
            if not value or not get_settings()["ROBOTS_NORMALISE"]:
                return value
            return _normalised_text(value)
        return RobotsDirectives.from_value(value).serialise()
    except TypeError:
        logger.warning("Ignoring robots value of unsupported type %s", type(value).__name__)
    except Exception:  # noqa: BLE001 - bad data must not break the page
        logger.exception("Ignoring robots value %r that could not be read", value)
    return None


def _drop_empty(data: dict) -> dict:
    """Remove keys whose value is an explicit empty (``None``/``""``) or UNSET."""
    return {key: value for key, value in data.items() if not (value is UNSET or value is None or value == "")}


def _as_dict(value: Any) -> dict:
    """A shallow copy of ``value`` if it is a dict, else ``{}``."""
    return dict(value) if isinstance(value, dict) else {}


def _as_list(value: Any) -> list:
    """A shallow copy of ``value`` if it is a list, else ``[]``."""
    return list(value) if isinstance(value, list) else []


# ------------------------------------------------------------- merge steps
def _merge_field(name: str, lo: Any, hi: Any) -> Any:
    """Merge one field by its kind: dict deep-merge, list accumulate, else higher wins."""
    if name in _DICT_FIELDS:
        return _merge_dict(lo, hi)
    if name in _ACCUMULATE_FIELDS:
        return _merge_accumulate(lo, hi)
    # Scalars and replace-wholesale lists (``_REPLACE_LIST_FIELDS``): higher wins unless UNSET.
    return hi if hi is not UNSET else lo


def _apply_og_image(merged: dict[str, Any], higher: SeoMetadata) -> None:
    """Write ``higher.og_image`` into the merged ``og``/``twitter`` ``image`` key.

    Only when ``higher`` sets ``og_image`` (an explicit empty is written as
    ``None``, which clears the image). A dict of the same layer that sets its
    own ``image`` key keeps it: the explicit key wins within the layer.
    """
    if higher.og_image is UNSET:
        return
    image = higher.og_image if higher.og_image not in (None, "") else None
    for name in _DICT_FIELDS:
        own = getattr(higher, name)
        if isinstance(own, dict) and own.get("image", UNSET) is not UNSET:
            continue  # the layer's explicit key wins within the layer
        target = _as_dict(merged[name])
        target["image"] = image
        merged[name] = target


# ---------------------------------------------------------- finalize steps
def _finalize_canonical(value: Any, canonicalizer) -> Any:
    """UNSET -> ``None``; a non-empty canonical goes through ``canonicalizer`` if given."""
    canonical = _clean(value)
    if canonical and canonicalizer is not None:
        canonical = canonicalizer(canonical)
    return canonical


def _fill_og(og: dict, *, image: Any, title: Any, description: Any, canonical: Any) -> None:
    """Fill blank ``og`` image/title/description/url from page-level values (in place)."""
    # Only fill a missing key: a key present with None/"" is an explicit
    # clear (possibly by a higher layer) and must not be resurrected from
    # a lower layer's ``og_image`` scalar.
    if image and og.get("image", UNSET) is UNSET:
        og["image"] = image
    # Auto-populate the obvious social fields from page-level metadata so a
    # minimal page still produces decent OG/Twitter output. Explicit og/twitter
    # values always win (we only fill blanks).
    if title and not og.get("title"):
        og["title"] = title
    if description and not og.get("description"):
        og["description"] = description
    if canonical and not og.get("url"):
        og["url"] = canonical


def _fill_twitter(twitter: dict, og: dict, *, image: Any) -> None:
    """Fill a missing ``twitter`` image and blank title/description from ``og`` (in place)."""
    if image and twitter.get("image", UNSET) is UNSET:
        twitter["image"] = image
    if not twitter.get("title") and og.get("title"):
        twitter["title"] = og["title"]
    if not twitter.get("description") and og.get("description"):
        twitter["description"] = og["description"]


def _default_twitter_card(twitter: dict, og: dict) -> None:
    """Set ``twitter['card']`` if absent: a large-image card only when there is an image."""
    if "card" not in twitter:
        twitter["card"] = "summary_large_image" if (twitter.get("image") or og.get("image")) else "summary"


def _absolutize_social(og: dict, twitter: dict, canonicalizer) -> None:
    """Pass the final og:image, og:url and twitter:image through ``canonicalizer`` (in place).

    Crawlers need absolute URLs: these use the same canonicalizer as the
    canonical (absolute values keep their host; only http -> https may change).
    Non-string, empty and ``data:`` values are left alone.
    """
    if canonicalizer is None:
        return
    for data, key in ((og, "image"), (og, "url"), (twitter, "image")):
        value = data.get(key)
        if isinstance(value, str) and value and value[:5].lower() != "data:":
            data[key] = canonicalizer(value)


def _merge_dict(lo: Any, hi: Any) -> Any:
    """Deep-merge ``hi`` over ``lo``. ``hi=None`` clears (returns ``{}``)."""
    if hi is UNSET:
        return lo
    if hi is None:
        return {}
    base = dict(lo) if isinstance(lo, dict) else {}
    if isinstance(hi, dict):
        for key, value in hi.items():
            if value is UNSET:
                continue
            base[key] = value
    return base


def _merge_accumulate(lo: Any, hi: Any) -> Any:
    """Append ``hi`` to ``lo``. ``hi=None`` clears the lower entries (returns ``[]``)."""
    if lo is UNSET and hi is UNSET:
        return UNSET
    if hi is None:
        return []
    combined: list[Any] = []
    if isinstance(lo, list):
        combined.extend(lo)
    if isinstance(hi, list):
        combined.extend(hi)
    return combined


@dataclass
class FinalizedSeoMetadata:
    """Render-ready metadata: no UNSET, derived fields filled. What templates see.

    Unlike :class:`SeoMetadata` this object is mutable, so receivers of
    ``seo_metadata_resolved`` can adjust it per request (for example
    ``metadata.title = ...``). That is safe for the resolution cache: the signal
    fires after the cache step, and cache backends hand back a fresh copy.

    ``robots`` is a string (or ``None`` / ``""``): as written, or normalised
    with ``SEO_SUITE["ROBOTS_NORMALISE"]``. A receiver may assign a string, a
    dict or a ``RobotsDirectives``: ``BaseResolver.resolve`` turns it into a
    string after the signal (:meth:`normalise_robots`).
    ``robots_directives`` gives the parsed value.
    """

    title: Any
    title_suffix: str
    h1: Any
    meta_description: Any
    meta_keywords: Any
    robots: Any
    canonical_url: Any
    hreflang: list
    og: dict
    twitter: dict
    jsonld: list
    extra_head: list

    def normalise_robots(self) -> None:
        """Write ``robots`` back as a string (after a receiver assigned a dict or a
        ``RobotsDirectives``); a string is normalised only with ``ROBOTS_NORMALISE``.
        ``BaseResolver.resolve`` calls it."""
        self.robots = _finalize_robots(self.robots)

    @property
    def robots_directives(self) -> RobotsDirectives:
        """``robots`` parsed into a :class:`~seo_suite.robots.RobotsDirectives` (empty when unset)."""
        try:
            return RobotsDirectives.from_value(self.robots)
        except Exception:  # noqa: BLE001 - a receiver may have assigned anything
            return RobotsDirectives.parse(str(self.robots))

    @property
    def full_title(self) -> str:
        """``title`` with the suffix appended (empty string when no title)."""
        if not self.title:
            return ""
        return f"{self.title}{self.title_suffix or ''}"

    def as_dict(self) -> dict:
        from dataclasses import asdict

        return asdict(self)
