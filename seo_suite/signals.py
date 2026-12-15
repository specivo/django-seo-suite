"""Public signals — extension points for reacting to / mutating resolution.

* ``seo_metadata_resolved`` — sent after the resolver finalizes metadata, before
  render, on every resolution (cache hit or miss). Receivers MAY mutate the
  ``metadata`` (a ``FinalizedSeoMetadata``) in place, e.g. ``metadata.title = ...``;
  the signal fires after the cache step, so the change never reaches the cache.
* ``seo_cache_invalidate`` — request to drop a cached resolution by ``instance``
  or ``identity``.
* ``seo_head_rendering`` — sent by ``{% seo_head %}`` / ``{% seo_extra_head %}``;
  receivers may return a head fragment (or a list of them).

``seo_metadata_resolved`` and ``seo_head_rendering`` are dispatched with
``send_robust``: a receiver that raises is logged on the ``seo_suite`` logger
and the page still renders.

Signal kwargs are part of the public contract. New kwargs may be added over time;
receivers must accept ``**kwargs``.
"""

from django.dispatch import Signal

# kwargs: sender (the resolver class), metadata (FinalizedSeoMetadata, mutable),
# context (seo_suite.providers.Context)
seo_metadata_resolved = Signal()

# kwargs: sender, instance (model instance) or identity ("app_label.model_name:pk")
seo_cache_invalidate = Signal()

# kwargs: sender (None), request (HttpRequest or None), metadata (FinalizedSeoMetadata or None)
seo_head_rendering = Signal()
