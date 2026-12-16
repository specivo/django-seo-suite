"""JSON-LD serialization + the schema-profile registry.

The built-in profile *library* lives in :mod:`seo_suite.schema.profiles` and is
registered on import. Extensions register additional (namespaced) profiles,
e.g. ``shop:Product``. :func:`validate_jsonld` (from :mod:`.validation`, loaded on
first use) checks JSON-LD locally.
"""

from __future__ import annotations

import json

from django.utils.safestring import SafeString, mark_safe

from .registry import SchemaProfile, build_profiles, schema_registry

__all__ = [
    "SchemaProfile",
    "schema_registry",
    "build_profiles",
    "default_serializer",
    "render_jsonld_blocks",
    "validate_jsonld",
]


def __getattr__(name: str):
    # The validator is imported on first use: a request never loads it.
    if name == "validate_jsonld":
        from .validation import validate_jsonld

        return validate_jsonld
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _escape_for_script(raw: str) -> str:
    """Replace ``<``, ``>`` and ``&`` with their JSON unicode escapes.

    In serialized JSON these characters can only occur inside string literals,
    where the ``\\uXXXX`` form is equivalent, so the result is still the same JSON.
    """
    return raw.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")


def default_serializer(data) -> SafeString:
    """Serialize one JSON-LD dict to a string safe to embed in <script>.

    Escapes ``<``, ``>`` and ``&`` to their unicode forms so a ``</script>`` in
    user data cannot break out of the script element.
    """
    raw = json.dumps(data, ensure_ascii=False, sort_keys=False, default=str)
    return mark_safe(_escape_for_script(raw))  # noqa: S308 - escaped above


def render_jsonld_blocks(jsonld_list) -> list[SafeString]:
    """Serialize each JSON-LD dict using the configured ``JSONLD_SERIALIZER``.

    Serializer contract: ``serializer(data: dict) -> str``, returning JSON text
    for one block.

    * If it returns a ``SafeString`` (``mark_safe``), the text is inserted into
      the ``<script>`` element exactly as returned; the serializer is then
      responsible for escaping ``<``, ``>`` and ``&``.
    * If it returns a plain ``str`` (for example ``json.dumps(data)``), the same
      escaping as ``default_serializer`` is applied here and the result is marked
      safe, so the template does not HTML-escape it into ``&quot;``.
    """
    from ..conf import get_settings

    serializer = get_settings()["JSONLD_SERIALIZER"]
    blocks = []
    for item in jsonld_list or []:
        if item:
            out = serializer(item)
            if not isinstance(out, SafeString):
                out = mark_safe(_escape_for_script(str(out)))  # noqa: S308 - escaped above
            blocks.append(out)
    return blocks


# Register the built-in profile library.
from . import profiles as _profiles  # noqa: E402,F401
