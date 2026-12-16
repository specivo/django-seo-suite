"""The core rules of ``seo_check``, registered on import (the registry imports this on first read).

An extension that registers a rule with a core id replaces it: core rules are added with
``register_default``.
"""

from ..registry import rule_registry
from . import canonical, hreflang, indexing, jsonld, links, meta, response, robots, sitemap

for _module in (response, meta, canonical, robots, hreflang, sitemap, indexing, jsonld, links):
    for _rule in _module.RULES:
        rule_registry.register_default(_rule)
