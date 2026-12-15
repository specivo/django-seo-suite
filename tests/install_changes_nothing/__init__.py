"""Proof that installing or upgrading the package changes no existing response.

``scenario`` holds a representative set of pages, built only from APIs that
0.4.0 already had. ``capture.py`` recorded their responses under 0.4.0 into
``baseline/``; ``tests/test_install_changes_nothing.py`` renders the same set on
the current code and compares. ``plain_site.py`` is a separate project that adds
the package with only ``INSTALLED_APPS`` and its migrations.
"""
