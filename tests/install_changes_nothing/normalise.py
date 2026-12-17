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

One more, applied by the test only on MySQL, MariaDB and PostgreSQL
(``same_jsonld_key_order``):

* The key order of a JSON-LD object read back from a ``JSONField``. MySQL's JSON
  and PostgreSQL's ``jsonb`` store it in a binary format and return an object's
  keys sorted by length, then bytewise, so the ``extra_jsonld`` of a path rule
  renders as ``{"name": ..., "@type": ..., "@context": ...}`` there, with 0.4.0
  (the same ``JSONField``) and with the current code alike. The baseline was
  recorded on SQLite, which keeps the order as written. A JSON-LD block of the
  response is replaced by the baseline's block only when both parse to the same
  JSON and are made of the same characters (a key order change only moves
  ``"key": value`` pairs around), so a change of a value, of the escaping
  (``\\u003c``) or of the separators still fails the comparison. Every other
  byte of the body is compared as recorded.
"""

from __future__ import annotations

import json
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


_JSONLD_BLOCK = re.compile(r'(<script type="application/ld\+json">)(.*?)(</script>)', re.DOTALL)


def same_jsonld_key_order(expected_body: str, actual_body: str) -> str:
    """``actual_body`` with each JSON-LD block that differs from ``expected_body``'s only by key order replaced.

    Blocks are paired in order; a body with a different number of blocks, or a
    block that differs in anything else, is returned unchanged so the byte
    comparison reports it.
    """
    expected = [match.group(2) for match in _JSONLD_BLOCK.finditer(expected_body)]
    actual = [match.group(2) for match in _JSONLD_BLOCK.finditer(actual_body)]
    if len(expected) != len(actual):
        return actual_body
    blocks = iter(expected)

    def replace(match: re.Match) -> str:
        want, got = next(blocks), match.group(2)
        if got != want and sorted(got) == sorted(want) and json.loads(got) == json.loads(want):
            got = want
        return f"{match.group(1)}{got}{match.group(3)}"

    return _JSONLD_BLOCK.sub(replace, actual_body)
