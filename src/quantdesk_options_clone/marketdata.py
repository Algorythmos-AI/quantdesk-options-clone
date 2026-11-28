# Ported from trading-lab-research@96b66c09 src/wt/live/runner_o.py (AlpacaFeeds); changes: the Alpaca calls become requests to quantdesk-market-data, which alone names the feed; the engine names none and refuses any answer not stamped sip or opra
"""The engine's market-data reads, all from quantdesk-market-data over HTTP. GET only.

The engine never names a feed (market-data names SIP for stocks and OPRA for options, and refuses every other). It checks
the stamp market-data puts on each answer, `x-qd-feed`, and refuses an answer stamped anything else or nothing (no
fallback, no guess). The shapes of the answers are in docs/market-data-contract.md.

  GET /bars?symbols=&timeframe=&start=&end=&adjustment=&page_token=   {"bars": {SYM: [{t,o,h,l,c,v,vw?}]}, "next_page_token"}
  GET /quote/{symbol}                                                  {"symbol", "bp", "ap", "t"}
  GET /option/quote/{occ}                                              {"snapshots": {OCC: <snapshot>}}
  GET /option/chain/{root}?expiry=YYYY-MM-DD                           {"snapshots": {OCC: <snapshot>}, "next_page_token"}
  GET /option/contracts/{root}?expiry=&last=                           {"open_interest": {OCC: n}}
  GET /halt/{symbol}                                                   {"symbol", "halted", "halted_at", "resumed_at"}
  GET /calendar                                                        {"as_of", "broker_time", "start", "end", "days": [...]}
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Mapping, Sequence
from typing import Any, Final, Protocol

import httpx
from quantdesk_core.clock import ET, Calendar

from quantdesk_options_clone import netcompat
from quantdesk_options_clone.halt import HaltState

ALLOWED_FEEDS: Final = ("sip", "opra")
FEED_HEADER: Final = "x-qd-feed"
MAX_PAGES: Final = 12


class DataError(Exception):
    """A market-data read that failed: unreachable, refused, unreadable or stamped with a feed this desk does not take.
    Every caller treats it as "no data": entries stay off where they would for an unreachable feed; exits are still
    managed."""


class FeedRefused(DataError, netcompat.RequestException):
    """An answer stamped with a feed this desk does not take, or not stamped at all (no fallback, no guess)."""


class MarketData(Protocol):
    def minutes(
        self, symbols: Sequence[str], start: dt.datetime, end: dt.datetime
    ) -> dict[str, list[dict[str, Any]]]: ...
    def daily(
        self, symbols: Sequence[str], start: dt.datetime, end: dt.datetime
    ) -> dict[str, list[dict[str, Any]]]: ...
    def chain(self, root: str, expiry: dt.date) -> dict[str, Any]: ...
    def quotes(self, symbols: Sequence[str]) -> dict[str, Any]: ...
    def contracts(self, root: str, expiry: dt.date, last: dt.date | None = None) -> dict[str, float]: ...
    def halt(self, symbol: str) -> HaltState: ...
    def calendar(self) -> tuple[Calendar, dt.datetime]: ...


def _z(t: dt.datetime) -> str:
    return t.astimezone(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _when(v: Any) -> dt.datetime | None:
    if v in (None, ""):
        return None
    try:
        at = dt.datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except ValueError as e:
        raise DataError("unreadable time") from e
    if at.tzinfo is None:
        raise DataError("naive time")
    return at


class HttpMarketData:
    def __init__(self, base_url: str, timeout_s: float = 5.0, client: httpx.Client | None = None) -> None:
        self.base = base_url.rstrip("/")
        self._c = client or httpx.Client(timeout=timeout_s, follow_redirects=False)

    def _get(self, path: str, params: Mapping[str, str] | None = None) -> Any:
        if params and "feed" in params:
            raise DataError("the engine does not name a feed")
        try:
            r = self._c.get(self.base + path, params=dict(params or {}))
        except httpx.HTTPError as e:
            raise DataError(f"unreachable ({e.__class__.__name__})") from e
        if r.status_code != 200:
            raise DataError(f"http-{r.status_code}")
        feed = r.headers.get(FEED_HEADER)
        if feed not in ALLOWED_FEEDS and not path.startswith(("/halt", "/calendar", "/option/contracts")):
            raise FeedRefused("feed-not-allowed")
        try:
            return r.json()
        except ValueError as e:
            raise DataError("answer is not JSON") from e

    def _paged(self, path: str, params: dict[str, str], key: str) -> Any:
        out: Any = None
        for _ in range(MAX_PAGES):
            got = self._get(path, params)
            part = got.get(key) if isinstance(got, dict) else None
            if isinstance(part, dict):
                out = out or {}
                for k, v in part.items():
                    if isinstance(v, list):
                        out.setdefault(k, []).extend(v)
                    else:
                        out[k] = v
            elif isinstance(part, list):
                out = (out or []) + part
            token = got.get("next_page_token") if isinstance(got, dict) else None
            if not token:
                return out if out is not None else {}
            params = {**params, "page_token": str(token)}
        raise DataError("too-many-pages")

    def _bars(
        self, symbols: Sequence[str], timeframe: str, start: dt.datetime, end: dt.datetime, adj: str
    ) -> dict[str, list[dict[str, Any]]]:
        p = {"symbols": ",".join(symbols), "timeframe": timeframe, "start": _z(start), "end": _z(end)}
        if adj:
            p["adjustment"] = adj
        return dict(self._paged("/bars", p, "bars"))

    def minutes(self, symbols: Sequence[str], start: dt.datetime, end: dt.datetime) -> dict[str, list[dict[str, Any]]]:
        return self._bars(symbols, "1Min", start, end, "")

    def daily(self, symbols: Sequence[str], start: dt.datetime, end: dt.datetime) -> dict[str, list[dict[str, Any]]]:
        return self._bars(symbols, "1Day", start, end, "split")

    def chain(self, root: str, expiry: dt.date) -> dict[str, Any]:
        return dict(self._paged(f"/option/chain/{root}", {"expiry": expiry.isoformat()}, "snapshots"))

    def quotes(self, symbols: Sequence[str]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for occ in symbols:
            got = self._get(f"/option/quote/{occ}")
            snaps = got.get("snapshots") if isinstance(got, dict) else None
            if isinstance(snaps, dict):
                out.update(snaps)
        return out

    def contracts(self, root: str, expiry: dt.date, last: dt.date | None = None) -> dict[str, float]:
        p = {"expiry": expiry.isoformat()}
        if last is not None:
            p["last"] = last.isoformat()
        got = self._get(f"/option/contracts/{root}", p)
        raw = got.get("open_interest") if isinstance(got, dict) else None
        out: dict[str, float] = {}
        for k, v in (raw if isinstance(raw, dict) else {}).items():
            try:
                out[str(k)] = float(v or 0)
            except (TypeError, ValueError):
                continue
        return out

    def halt(self, symbol: str) -> HaltState:
        got = self._get(f"/halt/{symbol}")
        if not isinstance(got, dict) or not isinstance(got.get("halted"), bool):
            raise DataError("halt answer unreadable")
        return HaltState(got["halted"], _when(got.get("halted_at")), _when(got.get("resumed_at")))

    def calendar(self) -> tuple[Calendar, dt.datetime]:
        """The broker's calendar as a core Calendar, and the broker's own clock (for the skew check)."""
        got = self._get("/calendar")
        try:
            cal = Calendar(
                got["days"], dt.date.fromisoformat(str(got["start"])), dt.date.fromisoformat(str(got["end"]))
            )
            broker_time = _when(got["broker_time"])
        except (KeyError, TypeError, ValueError) as e:
            raise DataError("calendar answer unreadable") from e
        except Exception as e:  # CalendarError and ClockError are fail-closed errors of core: one cause for the caller
            raise DataError("calendar refused") from e
        if broker_time is None:
            raise DataError("calendar has no broker time")
        return cal, broker_time.astimezone(ET)


# ---------------------------------------------------------------- the pipeline jobs' view
ROUTES: Final = {
    "/v2/stocks/bars": "/bars",
    "/v2/stocks/snapshots": "/snapshots",
    "/v1/corporate-actions": "/corporate_actions",
    "/v1beta1/news": "/news",
    "/v2/options/contracts": "/option/contracts",
}


def route(path: str) -> str:
    """The market-data route of a path the pipeline jobs use (their paths keep the names the broker's own API gave them).
    Anything else is refused: the jobs have no other way to reach the network."""
    if path in ROUTES:
        return ROUTES[path]
    if path.startswith("/v1beta1/options/snapshots/"):
        return "/option/chain/" + path.rsplit("/", 1)[1]
    raise DataError(f"no market-data route for {path}")


class PipelineGet:
    """A `get` with the shape of `requests.get`, answered by quantdesk-market-data. It sends no feed and no key; it
    returns the answer's stamp in the `x-qd-feed` header, which the fetchers record as the feed the answer came from.
    An answer stamped with a feed other than SIP or OPRA is refused."""

    def __init__(self, base_url: str, client: httpx.Client | None = None, timeout_s: float = 20.0) -> None:
        self.base = base_url.rstrip("/")
        self._c = client or httpx.Client(timeout=timeout_s, follow_redirects=False)

    def __call__(
        self, url: str, params: Mapping[str, Any] | None = None, timeout: Any = None, **_: Any
    ) -> netcompat.Response:
        q = {k: str(v) for k, v in dict(params or {}).items()}
        if "feed" in q:
            raise DataError("the engine does not name a feed")
        path = route(url)
        try:
            r = self._c.get(self.base + path, params=q, timeout=_timeout(timeout))
        except httpx.TimeoutException as e:
            raise netcompat.Timeout(e.__class__.__name__) from e
        except httpx.TransportError as e:
            raise netcompat.ConnectionError(e.__class__.__name__) from e
        feed = r.headers.get(FEED_HEADER)
        data_route = path in ("/bars", "/snapshots") or path.startswith("/option/chain/")
        if (feed is not None and feed not in ALLOWED_FEEDS) or (feed is None and data_route):
            raise FeedRefused("feed-not-allowed")
        return netcompat.Response(r.status_code, r.content, dict(r.headers))

    def get_response(
        self,
        url: str,
        params: Mapping[str, Any] | None = None,
        timeout: float = 60,
        stream: bool = False,
        remaining: Any = None,
    ) -> netcompat.Response:
        return self(url, params, timeout=timeout)


def _timeout(t: Any) -> float | None:
    if isinstance(t, tuple):
        return float(max(t))
    return None if t is None else float(t)
