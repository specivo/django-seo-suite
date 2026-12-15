"""IndexNow: tell participating search engines which public URLs changed.

Off until ``SEO_SUITE["INDEXNOW"]["KEY"]`` is set: no key file is served, no
request is made and nothing is queued. Once set:

* ``seo_suite.urls`` serves the key file ``/<KEY>.txt`` (``X-Robots-Tag: noindex``).
* ``manage.py seo_indexnow submit`` posts given URLs, or the URLs of items
  changed since a time (no table needed).
* With ``seo_suite.contrib.indexnow`` installed, saves and deletes of the
  sitemap sections' models are queued after commit and ``seo_indexnow send``
  (cron) or an admin action posts them. Nothing is sent inside a save or a request.

Only URLs the public sitemap lists are submitted: never a hidden section, a URL
under the hidden folder, a draft or noindex page, another host, or anything
while the indexing guard covers the host.

Public names (SemVer): :data:`ENDPOINTS`, :class:`IndexNowConfig`,
:func:`indexnow_config`, :func:`post_urls`, :class:`SubmitResult`,
:data:`MAX_URLS_PER_REQUEST`, :class:`IndexNowKeyView`. The other modules are internal.
"""

from .client import MAX_URLS_PER_REQUEST, SubmitResult, post_urls
from .config import ENDPOINTS, IndexNowConfig, indexnow_config
from .views import IndexNowKeyView

__all__ = [
    "ENDPOINTS",
    "MAX_URLS_PER_REQUEST",
    "IndexNowConfig",
    "IndexNowKeyView",
    "SubmitResult",
    "indexnow_config",
    "post_urls",
]
