"""The request errors and the response shape the pipeline jobs were written against, without a network library.

The pipeline jobs (radar select, the pipeline check, the selection fetchers) were written against `requests`: a `get`
that returns a response with `status_code`, `headers`, `json()`, `raise_for_status()` and `iter_content()`, and a small
family of exceptions. This module gives them those names with no import of any network library; the one real
implementation, which talks to quantdesk-market-data, is `marketdata.PipelineGet`, installed with `configure`. Until it
is, `get` refuses: a job never reaches for a default host.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator, Mapping
from typing import Any


class RequestException(Exception):
    """A request that failed: no answer, or an answer that cannot be used."""

    def __init__(self, *a: Any, response: Response | None = None) -> None:
        super().__init__(*a)
        self.response = response


class ConnectionError(RequestException):
    pass


class Timeout(RequestException):
    pass


class ChunkedEncodingError(RequestException):
    pass


class ContentDecodingError(RequestException):
    pass


class JSONDecodeError(RequestException, ValueError):
    def __init__(self, msg: str = "", doc: str = "", pos: int = 0) -> None:
        super().__init__(msg)
        self.msg, self.doc, self.pos = msg, doc, pos


class HTTPError(RequestException):
    pass


class Response:
    def __init__(self, status_code: int, content: bytes = b"", headers: Mapping[str, str] | None = None) -> None:
        self.status_code = status_code
        self.content = content
        self.headers: dict[str, str] = dict(headers or {})

    def json(self) -> Any:
        try:
            return json.loads(self.content.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as e:
            raise RequestException("answer is not JSON") from e

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise HTTPError(f"http {self.status_code}", response=self)

    def iter_content(self, chunk_size: int = 65536) -> Iterator[bytes]:
        for i in range(0, len(self.content), chunk_size):
            yield self.content[i : i + chunk_size]


Getter = Callable[..., Any]
_impl: Getter | None = None


def configure(impl: Getter | None) -> None:
    global _impl
    _impl = impl


def get(url: str, params: Mapping[str, Any] | None = None, **kw: Any) -> Any:
    if _impl is None:
        raise RequestException("no market-data client is configured")
    return _impl(url, params=params, **kw)


def configured() -> Getter | None:
    return _impl
