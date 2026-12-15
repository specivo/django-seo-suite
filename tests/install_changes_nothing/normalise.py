"""What is replaced before two recorded responses are compared, and why.

Only values that differ between two runs of the same code are replaced; every
other byte is compared as recorded.

* CSRF tokens (the ``csrfmiddlewaretoken`` form field and the ``csrftoken``
  cookie): random per request.
* The session cookie value: random per session.
* ``Expires``/``Date``/``Last-Modified`` headers computed from the clock. None of
  the scenario's pages sends one from the clock: the sitemap ``Last-Modified``
  header comes from fixed ``lastmod`` values and is compared as recorded, so it
  is not in this list.

The scenario uses fixed timestamps and no primary key in any URL, so dates and
ids need no normalisation.
"""

from __future__ import annotations

import re

_CSRF_FIELD = re.compile(r'(name="csrfmiddlewaretoken" value=")[^"]+(")')
_COOKIE_VALUES = re.compile(r"\b(csrftoken|sessionid)=[^;]+")
_CLOCK_HEADERS = {"date", "expires"}


def normalise(record: dict) -> dict:
    headers = []
    for key, value in record["headers"]:
        if key.lower() in _CLOCK_HEADERS:
            value = "<clock>"
        elif key.lower() == "set-cookie":
            value = _COOKIE_VALUES.sub(r"\1=<random>", value)
        headers.append([key, value])
    body = _CSRF_FIELD.sub(r"\1<random>\2", record["body"])
    return {**record, "headers": headers, "body": body}
