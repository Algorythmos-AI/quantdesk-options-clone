"""The engine's reads from quantdesk-api: the day's focus names and the latest options edition.

  GET /api/focus            {"session": "YYYY-MM-DD", "items": [{"symbol", "rank", "bias"}], "as_of"}
  GET /api/edition/{date}   the options edition document of that session (ingest_options_edition contract), or 404
  GET /api/editions/{kind}  {"edition": {...}} for kind radar or options (used by the pipeline check; not yet in the api's list)

Machine auth: core's headers, signed over the request line `GET /path?query` (`quantdesk_core.publish.sign`). A failure is
`(None, None)` / None, and the runner then trades its fallback names, as it did when the dashboard could not be read.
"""

from __future__ import annotations

import datetime as dt
import time
from collections.abc import Callable, Mapping
from typing import Any, Protocol

import httpx
from pydantic import SecretStr
from quantdesk_core.publish import KEY_HEADER, SIG_HEADER, TS_HEADER, sign


class Api(Protocol):
    def focus(self) -> tuple[Mapping[str, Any] | None, str | None]: ...
    def edition(self, session: dt.date) -> Mapping[str, Any] | None: ...
    def latest_edition(self, kind: str) -> Mapping[str, Any] | None: ...


class HttpApi:
    def __init__(
        self,
        base_url: str,
        timeout_s: float = 5.0,
        client: httpx.Client | None = None,
        key_id: str = "",
        key: SecretStr | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.base = base_url.rstrip("/")
        self._c = client or httpx.Client(timeout=timeout_s, follow_redirects=False)
        self._key_id, self._key, self._clock = key_id, key, clock

    def _headers(self, line: str) -> dict[str, str]:
        if not self._key_id or self._key is None:
            return {}
        ts = int(self._clock())
        return {TS_HEADER: str(ts), KEY_HEADER: self._key_id, SIG_HEADER: sign(line.encode("utf-8"), self._key, ts)}

    def _get(self, path: str) -> Any:
        try:
            r = self._c.get(self.base + path, headers=self._headers(f"GET {path}"))
            if r.status_code != 200:
                return None
            return r.json()
        except (httpx.HTTPError, ValueError):
            return None

    def focus(self) -> tuple[Mapping[str, Any] | None, str | None]:
        got = self._get("/api/focus")
        if not isinstance(got, dict) or not isinstance(got.get("items"), list):
            return None, None
        session = got.get("session")
        return {"items": got["items"]}, (session if isinstance(session, str) else None)

    def edition(self, session: dt.date) -> Mapping[str, Any] | None:
        got = self._get(f"/api/edition/{session.isoformat()}")
        return got if isinstance(got, dict) else None

    def latest_edition(self, kind: str) -> Mapping[str, Any] | None:
        got = self._get(f"/api/editions/{kind}")
        ed = got.get("edition") if isinstance(got, dict) else None
        return ed if isinstance(ed, dict) else None
