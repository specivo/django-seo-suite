"""Shared helpers of the IndexNow tests: a scripted opener instead of the network."""

from __future__ import annotations

import email.message
import io
import json
import urllib.error
from types import SimpleNamespace

KEY = "0123456789abcdef0123456789abcdef"
HOST = "example.com"


class FakeResponse:
    def __init__(self, status: int):
        self.status = status

    def read(self, size=-1):
        return b"ok"

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeOpener:
    """Answers each ``open()`` with the next scripted answer (a status, ``(status, headers)`` or an exception)."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.requests = []

    def open(self, request, timeout=None):
        self.requests.append(
            SimpleNamespace(
                url=request.full_url,
                method=request.get_method(),
                headers={name.lower(): value for name, value in request.header_items()},
                body=json.loads(request.data.decode("utf-8")),
                raw=request.data,
                timeout=timeout,
            )
        )
        answer = self.answers.pop(0) if self.answers else 200
        if isinstance(answer, BaseException):
            raise answer
        status, headers = answer if isinstance(answer, tuple) else (answer, {})
        if 200 <= status < 300:
            return FakeResponse(status)
        message = email.message.Message()
        for name, value in headers.items():
            message[name] = value
        raise urllib.error.HTTPError(request.full_url, status, "answer", message, io.BytesIO(b"body"))

    @property
    def urls(self) -> list[str]:
        return [url for request in self.requests for url in request.body["urlList"]]


def indexnow_settings(base: dict, **indexnow) -> dict:
    """``SEO_SUITE`` with IndexNow on for ``example.com``."""
    return {
        **base,
        "CANONICAL_DOMAIN": HOST,
        "INDEXNOW": {"KEY": KEY, **indexnow},
    }
