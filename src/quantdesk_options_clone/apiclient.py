"""The engine's reads from quantdesk-api: the day's focus names and the latest options edition.

  GET /api/focus            {"edition": "YYYY-MM-DD" | null, "focus": {"items": [{"symbol", "rank", ...}]} | null}
  GET /api/edition/{date}   the options edition document of that session (ingest_options_edition contract), or 404

Both replace the production dashboard's signed routes. A failure is `(None, None)` / None, and the runner then trades its
fallback names, as it did when the dashboard could not be read.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Mapping
from typing import Any, Protocol

import httpx


class Api(Protocol):
    def focus(self) -> tuple[Mapping[str, Any] | None, str | None]: ...
    def edition(self, session: dt.date) -> Mapping[str, Any] | None: ...
    def latest_edition(self, kind: str) -> Mapping[str, Any] | None: ...


class HttpApi:
    def __init__(self, base_url: str, timeout_s: float = 5.0, client: httpx.Client | None = None) -> None:
        self.base = base_url.rstrip("/")
        self._c = client or httpx.Client(timeout=timeout_s, follow_redirects=False)

    def _get(self, path: str) -> Any:
        try:
            r = self._c.get(self.base + path)
            if r.status_code != 200:
                return None
            return r.json()
        except (httpx.HTTPError, ValueError):
            return None

    def focus(self) -> tuple[Mapping[str, Any] | None, str | None]:
        got = self._get("/api/focus")
        if not isinstance(got, dict):
            return None, None
        focus, ed = got.get("focus"), got.get("edition")
        return (focus if isinstance(focus, dict) else None), (ed if isinstance(ed, str) else None)

    def edition(self, session: dt.date) -> Mapping[str, Any] | None:
        got = self._get(f"/api/edition/{session.isoformat()}")
        return got if isinstance(got, dict) else None

    def latest_edition(self, kind: str) -> Mapping[str, Any] | None:
        """The latest stored edition of `kind` (radar or options): GET /api/editions/{kind} -> {"edition": {...}}."""
        got = self._get(f"/api/editions/{kind}")
        ed = got.get("edition") if isinstance(got, dict) else None
        return ed if isinstance(ed, dict) else None
