# Ported from trading-lab-research@96b66c09 src/wt/live/runner_o.py (AlpacaFeeds); changes: the Alpaca calls become requests to quantdesk-market-data, which alone names the feed; the engine names none and refuses any answer not stamped sip or opra
"""The engine's market-data reads, all from quantdesk-market-data over HTTP. GET only.

The engine never names a feed (market-data names SIP for stocks and OPRA for options, and refuses every other). It checks
the stamp market-data puts on each answer, `x-qd-feed`, and refuses an answer stamped anything else or nothing (no
fallback, no guess). The shapes of the answers are in docs/market-data-contract.md.

  GET /bars?symbols=&timeframe=&start=&end=&adjustment=&page_token=   {"bars": {SYM: [{t,o,h,l,c,v,vw?}]},
      "quality": {"ok", "codes", "symbols": {SYM: {"ok", "codes"}}}, "notes": [CODE], "next_page_token"}
  GET /quote/{symbol}                                                  {"symbol", "bp", "ap", "t"}
  GET /option/quote/{occ}                                              {"snapshots": {OCC: <snapshot>}, "usable", "t",
      "quality": {"ok", "codes"}, "halt": {"state", "market_wide": {"halted"}}}
  GET /option/chain/{root}?expiry=YYYY-MM-DD                           {"snapshots": {OCC: <snapshot>},
      "quality_failures": {OCC: [CODE]}, "next_page_token"}
  GET /option/contracts/{root}?expiry=&last=                           {"open_interest": {OCC: n}}
  GET /halt/{symbol}                                                   {"symbol", "halted", "halted_at", "resumed_at"}
  GET /calendar                                                        {"as_of", "broker_time", "start", "end", "days": [...]}
"""

from __future__ import annotations

import datetime as dt
import json
import re
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final, Protocol

import httpx
from quantdesk_core.clock import ET, Calendar

from quantdesk_options_clone import netcompat
from quantdesk_options_clone.chain import quality_codes
from quantdesk_options_clone.halt import HaltState

ALLOWED_FEEDS: Final = ("sip", "opra")
FEED_HEADER: Final = "x-qd-feed"
MAX_PAGES: Final = 12
# Market-data holds its calendar from 10 days before its own UTC date (LOOK_BACK_DAYS in calendar_source.py) and answers
# 503 for a range that reaches before it. In the New York evening its UTC date is a day ahead, so 9 days back is the most
# it always covers; 7 leaves room. 21 back was refused on every call and stopped the session job (21 Dec 2026).
CALENDAR_DAYS_BACK: Final = 7
CALENDAR_DAYS_AHEAD: Final = 21


class DataError(Exception):
    """A market-data read that failed: unreachable, refused, unreadable or stamped with a feed this desk does not take.
    Every caller treats it as "no data": entries stay off where they would for an unreachable feed; exits are still
    managed."""


class FeedRefused(DataError, netcompat.RequestException):
    """An answer stamped with a feed this desk does not take, or not stamped at all (no fallback, no guess)."""


_CODE: Final = re.compile(r"[A-Z][A-Z0-9_]{0,63}")


@dataclass(frozen=True)
class BarsQuality:
    """What market-data said about the bars of each symbol asked for. `ok` is true for a symbol only when an answer named
    it with `ok: true` and no code; a symbol no answer named, or one named with anything else, is not ok (a missing or
    malformed quality block is never read as clean). `notes` holds codes only, never free text."""

    ok: Mapping[str, bool]
    codes: Mapping[str, tuple[str, ...]]
    notes: tuple[str, ...] = ()


def _codes(v: Any) -> list[str]:
    return [c for c in v if isinstance(c, str) and _CODE.fullmatch(c)] if isinstance(v, list) else []


def bars_quality(pages: Sequence[Any], symbols: Sequence[str]) -> BarsQuality:
    """Fold the quality blocks of every page of one `/bars?symbols=` read into one verdict per symbol (a symbol is ok only
    if no page marks it otherwise). The top-level `quality.ok` is not consulted: it is false when any symbol is, and says
    nothing about this one."""
    seen: dict[str, bool] = {}
    codes: dict[str, set[str]] = {}
    notes: set[str] = set()
    for page in pages:
        if not isinstance(page, dict):
            continue
        notes.update(_codes(page.get("notes")))
        q = page.get("quality")
        per = q.get("symbols") if isinstance(q, dict) else None
        if not isinstance(per, dict):
            continue
        for sym, v in per.items():
            if not isinstance(v, dict):
                seen[str(sym)] = False
                continue
            c = _codes(v.get("codes"))
            bad = v.get("ok") is not True or bool(v.get("codes"))
            seen[str(sym)] = seen.get(str(sym), True) and not bad
            codes.setdefault(str(sym), set()).update(c)
    return BarsQuality(
        {s: seen.get(s, False) for s in symbols},
        {s: tuple(sorted(codes.get(s, ()))) for s in symbols},
        tuple(sorted(notes)),
    )


@dataclass(frozen=True)
class LastLook:
    """market-data's answer on one contract's own quote, read once just before an entry. `usable` is the only word the
    entry reads. The rest is what the same answer says of that quote, kept for the decision log and never weighed:
    its quality codes (`chain.quality_codes`), the quote's own time, and whether the name is halted: False only when
    the answer says it is trading and no market-wide halt is on, True when it says anything else, None when it does
    not say."""

    usable: bool
    codes: tuple[str, ...] | None = None
    quoted_at: dt.datetime | None = None
    halted: bool | None = None


def _halted(halt: Any) -> bool | None:
    if not isinstance(halt, dict) or not isinstance(halt.get("state"), str):
        return None
    wide = halt.get("market_wide")
    wide_halted = wide.get("halted") if isinstance(wide, dict) else None
    if halt["state"] != "trading" or wide_halted is True:
        return True
    return False if wide_halted is False else None


def look_miss(look: LastLook | None, now: dt.datetime) -> dict[str, Any]:
    """The decision log's `contract_miss` of an entry the last look refused (`look` is None when market-data could not
    be read): the codes as received, the quote's age at `now` on this clock, the halt as its own field. Logging only."""
    age = None if look is None or look.quoted_at is None else (now - look.quoted_at).total_seconds()
    return {
        "reason": "quote-not-usable",
        "codes": None if look is None or look.codes is None else list(look.codes),
        "age_s": age,
        "halted": None if look is None else look.halted,
    }


class MarketData(Protocol):
    def minutes(
        self, symbols: Sequence[str], start: dt.datetime, end: dt.datetime
    ) -> dict[str, list[dict[str, Any]]]: ...
    def minutes_checked(
        self, symbols: Sequence[str], start: dt.datetime, end: dt.datetime
    ) -> tuple[dict[str, list[dict[str, Any]]], BarsQuality]: ...
    def daily(
        self, symbols: Sequence[str], start: dt.datetime, end: dt.datetime
    ) -> dict[str, list[dict[str, Any]]]: ...
    def daily_checked(
        self, symbols: Sequence[str], start: dt.datetime, end: dt.datetime
    ) -> tuple[dict[str, list[dict[str, Any]]], BarsQuality]: ...
    def chain(self, root: str, expiry: dt.date) -> dict[str, Any]: ...
    def quotes(self, symbols: Sequence[str]) -> dict[str, Any]: ...
    def contracts(self, root: str, expiry: dt.date, last: dt.date | None = None) -> dict[str, float]: ...
    def halt(self, symbol: str) -> HaltState: ...
    def usable(self, occ: str) -> bool: ...
    def last_look(self, occ: str) -> LastLook: ...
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


RETRY_WAIT_S = 1.0  # one failed read is tried once more: a single dropped bars read must not stall every exit


class HttpMarketData:
    def __init__(
        self,
        base_url: str,
        timeout_s: float = 5.0,
        client: httpx.Client | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.base = base_url.rstrip("/")
        self._c = client or httpx.Client(timeout=timeout_s, follow_redirects=False)
        self._sleep = sleep

    def _get(self, path: str, params: Mapping[str, str] | None = None) -> Any:
        if params and "feed" in params:
            raise DataError("the engine does not name a feed")
        r = self._once(path, params)
        if r is None or r.status_code >= 500:
            self._sleep(RETRY_WAIT_S)
            r = self._once(path, params)
        if r is None:
            raise DataError("unreachable")
        if r.status_code != 200:
            raise DataError(f"http-{r.status_code}")
        feed = r.headers.get(FEED_HEADER)
        if feed not in ALLOWED_FEEDS and not path.startswith(("/halt", "/calendar", "/option/contracts")):
            raise FeedRefused("feed-not-allowed")
        try:
            return r.json()
        except (ValueError, RecursionError) as e:  # RecursionError: nested too deeply to decode
            raise DataError("answer is not JSON") from e

    def _once(self, path: str, params: Mapping[str, str] | None) -> httpx.Response | None:
        try:
            return self._c.get(self.base + path, params=dict(params or {}))
        except httpx.HTTPError:
            return None

    def _paged(
        self, path: str, params: dict[str, str], key: str, pages: list[Any] | None = None
    ) -> dict[str, list[Any]]:
        """The lists under `key`, by symbol, of every page. Anything else there is a DataError: a symbol's rows that are no
        list, or rows without their symbols. An absent, null or empty `key` holds nothing."""
        out: dict[str, list[Any]] = {}
        for _ in range(MAX_PAGES):
            got = self._get(path, params)
            if pages is not None:
                pages.append(got)
            part = got.get(key) if isinstance(got, dict) else None
            if isinstance(part, dict):
                for k, v in part.items():
                    if not isinstance(v, list):
                        raise DataError(f"{key} answer unreadable")
                    out.setdefault(k, []).extend(v)
            elif part:
                raise DataError(f"{key} answer unreadable")
            token = got.get("next_page_token") if isinstance(got, dict) else None
            if not token:
                return out
            params = {**params, "page_token": str(token)}
        raise DataError("too-many-pages")

    def _bars_checked(
        self, symbols: Sequence[str], timeframe: str, start: dt.datetime, end: dt.datetime, adj: str
    ) -> tuple[dict[str, list[dict[str, Any]]], BarsQuality]:
        p = {"symbols": ",".join(symbols), "timeframe": timeframe, "start": _z(start), "end": _z(end)}
        if adj:
            p["adjustment"] = adj
        pages: list[Any] = []
        rows = self._paged("/bars", p, "bars", pages)
        return rows, bars_quality(pages, symbols)

    def _bars(
        self, symbols: Sequence[str], timeframe: str, start: dt.datetime, end: dt.datetime, adj: str
    ) -> dict[str, list[dict[str, Any]]]:
        return self._bars_checked(symbols, timeframe, start, end, adj)[0]

    def minutes(self, symbols: Sequence[str], start: dt.datetime, end: dt.datetime) -> dict[str, list[dict[str, Any]]]:
        return self._bars(symbols, "1Min", start, end, "")

    def minutes_checked(
        self, symbols: Sequence[str], start: dt.datetime, end: dt.datetime
    ) -> tuple[dict[str, list[dict[str, Any]]], BarsQuality]:
        """The minute bars and market-data's verdict on each symbol's bars (see `bars_quality`)."""
        return self._bars_checked(symbols, "1Min", start, end, "")

    def daily(self, symbols: Sequence[str], start: dt.datetime, end: dt.datetime) -> dict[str, list[dict[str, Any]]]:
        return self._bars(symbols, "1Day", start, end, "split")

    def daily_checked(
        self, symbols: Sequence[str], start: dt.datetime, end: dt.datetime
    ) -> tuple[dict[str, list[dict[str, Any]]], BarsQuality]:
        """The daily bars and market-data's verdict on each symbol's bars (SPLIT_SUSPECT among the codes)."""
        return self._bars_checked(symbols, "1Day", start, end, "split")

    def chain(self, root: str, expiry: dt.date) -> dict[str, Any]:
        """The chain's snapshots, each marked `usable` unless market-data's quote checks failed it (`quality_failures`),
        with the codes it failed it for as received under `quality_codes` (an empty list when it named none for the
        contract, null when the answer holds no `quality_failures` object; for the decision log only, the flag decides).
        Not the entry flag: the contract's own `/option/quote` says `usable` (halt state included) and is read again just
        before an entry (`last_look`)."""
        out: dict[str, Any] = {}
        params: dict[str, str] = {"expiry": expiry.isoformat()}
        for _ in range(MAX_PAGES):
            got = self._get(f"/option/chain/{root}", params)
            failed = got.get("quality_failures") if isinstance(got, dict) else None
            snaps = got.get("snapshots") if isinstance(got, dict) else None
            for occ, snap in (snaps if isinstance(snaps, dict) else {}).items():
                if isinstance(snap, dict):
                    out[occ] = {**snap, "usable": not (isinstance(failed, dict) and failed.get(occ))}
                    out[occ]["quality_codes"] = failed.get(occ, []) if isinstance(failed, dict) else None
            token = got.get("next_page_token") if isinstance(got, dict) else None
            if not token:
                return out
            params = {**params, "page_token": str(token)}
        raise DataError("too-many-pages")

    def usable(self, occ: str) -> bool:
        """market-data's `usable` on one option quote: true only for a fit quote on a name that is trading."""
        return self.last_look(occ).usable

    def last_look(self, occ: str) -> LastLook:
        """One read of the contract's own quote: `usable` (only the word true counts), and what the same answer says of
        that quote for the decision log. A field that cannot be read is None, never a guess, and never an error: the
        word alone decides."""
        got = self._get(f"/option/quote/{occ}")
        if not isinstance(got, dict):
            return LastLook(False)
        quality = got.get("quality")
        try:
            quoted_at = _when(got.get("t"))
        except DataError:
            quoted_at = None
        return LastLook(
            got.get("usable") is True,
            quality_codes(quality.get("codes") if isinstance(quality, dict) else None),
            quoted_at,
            _halted(got.get("halt")),
        )

    def quotes(self, symbols: Sequence[str]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for occ in symbols:
            got = self._get(f"/option/quote/{occ}")
            snaps = got.get("snapshots") if isinstance(got, dict) else None
            if isinstance(snaps, dict):
                out.update(snaps)
        return out

    def contracts(self, root: str, expiry: dt.date, last: dt.date | None = None) -> dict[str, float]:
        """Open interest per listed contract of `root`: those expiring on `expiry`, or from `expiry` to `last`."""
        p = (
            {"expiry": expiry.isoformat()}
            if last is None
            else {"expiry_gte": expiry.isoformat(), "expiry_lte": last.isoformat()}
        )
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
        today = dt.datetime.now(ET).date()  # a window around today: the calendar defaults to two weeks ahead only
        start, end = today - dt.timedelta(days=CALENDAR_DAYS_BACK), today + dt.timedelta(days=CALENDAR_DAYS_AHEAD)
        got = self._get("/calendar", {"start": start.isoformat(), "end": end.isoformat()})
        try:
            cal = Calendar(
                got["days"], dt.date.fromisoformat(str(got["start"])), dt.date.fromisoformat(str(got["end"]))
            )
            at = _when(got["broker_time"])
            broker_time = at.astimezone(ET) if at is not None else None
        except (KeyError, TypeError, ValueError, OverflowError) as e:  # OverflowError: no such time in New York
            raise DataError("calendar answer unreadable") from e
        except Exception as e:  # CalendarError and ClockError are fail-closed errors of core: one cause for the caller
            raise DataError("calendar refused") from e
        if broker_time is None:
            raise DataError("calendar has no broker time")
        return cal, broker_time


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
        contracts = url == "/v2/options/contracts"
        if contracts:  # market-data's relay route is per root and names the range expiry_gte / expiry_lte
            root = q.pop("underlying_symbols", "")
            q = {
                {
                    "expiration_date_gte": "expiry_gte",
                    "expiration_date_lte": "expiry_lte",
                    "expiration_date": "expiry",
                }.get(k, k): v
                for k, v in q.items()
            }
            path = f"/option/contracts/{root}"
        else:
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
        content = r.content
        if contracts and r.status_code == 200:  # the broker's own shape, which the pipeline check reads
            try:
                body = json.loads(content)
                content = json.dumps(
                    {"option_contracts": body.get("contracts", []), "next_page_token": body.get("next_page_token")}
                ).encode()
            except (ValueError, AttributeError) as e:
                raise netcompat.RequestException("contracts answer unreadable") from e
        return netcompat.Response(r.status_code, content, dict(r.headers))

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
