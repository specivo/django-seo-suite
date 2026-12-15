"""Compare a site's SEO output before and after adopting the package, and keep the old values.

Three commands share this package:

- ``seo_snapshot`` records the SEO output of a set of URLs into a JSON Lines file
  (:mod:`.snapshot`, :mod:`.sources`, :mod:`.fetch`, :mod:`.workfile`);
- ``seo_compare`` compares two snapshots, or a crawl export against a snapshot
  (:mod:`.readers`, :mod:`.extsort`, :mod:`.compare`, :mod:`.report`);
- ``seo_pin`` turns the "before" values of the URLs that changed into path or object
  rules of the contrib apps (:mod:`.pin`).

Nothing here runs unless one of the commands is run: no setting, no middleware, no
signal, no query on the request path. Records and their normalisation are in
:mod:`.records`; the HTML parser is :mod:`seo_suite.html_head`.
"""
