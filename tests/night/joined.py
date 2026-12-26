"""The joined rig: this repository's real `Runner`, `HttpGateway` and `HttpMarketData` against quantdesk-execution's real
gateway, OMS, outbox, journal and HTTP handler, in one process, on one test clock. Nothing here opens a socket.

What is real: every line of both programs between the runner's `step()` and the broker call. What is a double: the
broker (execution's own `doubles.fake_broker`), the lease store and the owner's arming (execution's own `doubles.rig`),
the pager and the api (this repository's `tests.doubles`), and market-data, which is one small service here that both
programs read over their real clients. Prices are the ported world's script (`tests.ported.world`): synthetic.

Execution is found through the installed `quantdesk_execution` package (an editable install of a checkout beside this
one); its test doubles are read from that checkout's `tests/` folder. Every execution name is loaded with importlib, so
this module type-checks whether or not execution is installed, and the tests skip when it is not.

Execution's own serve loop (`__main__.serve_loop`) drives the night: its `wait` and `monotonic` seams are given the
test clock, so its real cadence holds (a poll 2 s after the last one ended). Two things the runner's session job does
cannot be given a clock and are done here by the driver, line for line (the seams are listed in the tests' module
docstring): the session job's loop and its heartbeat thread. Their cadences are kept: a runner poll `feeds.poll_s`
after the last one started, a heartbeat every 5 s.

One thread stands in for two processes, so the gateway lock is modelled: a runner poll that began while a gateway poll
was running starts at its own time, and its first request for a locked route waits until that poll ended, giving up
after its own timeout exactly as the real client does. The reverse is not modelled: while the runner waits on a slow
answer the gateway does not poll.
"""

from __future__ import annotations

import datetime as dt
import importlib
import importlib.util
import json
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any, Final

import httpx
import yaml
from quantdesk_core import ledger

from quantdesk_options_clone import session_job
from quantdesk_options_clone.intents import ENGINE, HttpGateway
from quantdesk_options_clone.journal import Journal
from quantdesk_options_clone.limits import Limits
from quantdesk_options_clone.marketdata import FEED_HEADER, HttpMarketData
from quantdesk_options_clone.regime import NEW_YORK
from quantdesk_options_clone.runner import ARM_AT, Runner
from tests import doubles as d
from tests import scenario as sc

GATEWAY_POLL_S: Final = 2.0  # quantdesk-execution __main__.POLL_STREAM_UP_S; checked against it in `load`
HEARTBEAT_S: Final = 5.0  # session_job.Heartbeat's default `every_s`
VERSION: Final = "offline-night"
KEY_ID: Final = "oc-1"  # execution's own test key for this engine (tests/unit/test_integration.py KEYS)
LOCKED_ROUTES: Final = ("/v1/intents", "/v1/state/", "/health")  # the routes that take the gateway lock
MARKET_OPEN, MARKET_CLOSE = dt.time(9, 30), dt.time(16, 0)


# ---------------------------------------------------------------- execution, loaded by name
@dataclass(frozen=True)
class Execution:
    """The execution modules the rig uses. Typed `Any`: they are another repository's."""

    rig: Any  # tests/doubles/rig.py
    http_api: Any
    quotes: Any
    runtime: Any
    jobs: Any
    statuses: Any
    base: Any  # broker/base.py (TransportError)
    manager: Any  # oms/manager.py (OmsConfig)
    main: Any  # __main__.py (serve_loop)
    keys: Any  # tests/unit/test_integration.py KEYS
    root: Path


class NotInstalled(ImportError):
    """quantdesk-execution is not in this environment as a checkout: the one reason the night's tests skip."""


def load() -> Execution:
    """Import execution and its test doubles. Raises NotInstalled when the package is missing or is not a checkout
    with its `tests/` folder beside `src/` (the doubles ship in no wheel); anything else wrong is an error."""
    spec = importlib.util.find_spec("quantdesk_execution")
    if spec is None or spec.origin is None:
        raise NotInstalled("quantdesk_execution is not installed")
    root = Path(spec.origin).resolve().parents[2]
    tests = root / "tests"
    if not (tests / "doubles" / "rig.py").exists():
        raise NotInstalled("quantdesk_execution is installed without its checkout: no tests/doubles beside it")
    if str(tests) not in sys.path:
        sys.path.append(str(tests))  # appended: execution's `doubles` and `unit`; this repository's `tests` stays first
    mod = importlib.import_module
    main = mod("quantdesk_execution.__main__")
    if float(main.POLL_STREAM_UP_S) != GATEWAY_POLL_S or float(main.POLL_STREAM_DOWN_S) != GATEWAY_POLL_S:
        raise RuntimeError("execution's poll cadence changed: update GATEWAY_POLL_S")
    return Execution(
        rig=mod("doubles.rig"),
        http_api=mod("quantdesk_execution.http_api"),
        quotes=mod("quantdesk_execution.quotes"),
        runtime=mod("quantdesk_execution.runtime"),
        jobs=mod("quantdesk_execution.jobs"),
        statuses=mod("quantdesk_execution.broker.statuses"),
        base=mod("quantdesk_execution.broker.base"),
        manager=mod("quantdesk_execution.oms.manager"),
        main=main,
        keys=mod("unit.test_integration").KEYS,
        root=root,
    )


# ---------------------------------------------------------------- faults
@dataclass
class Fault:
    """One fault on one double for a clock interval `[start, end)`.

    `mode`: `failing` answers an error at once; `silent` never answers (the caller's own timeout runs out); `slow`
    answers after `seconds` (or times the caller out when that is longer than its timeout). `calls` narrows a broker
    fault to the named reads; empty means every read. `fired` counts the calls it met."""

    target: str  # market_data | broker
    mode: str  # failing | silent | slow
    start: dt.datetime
    end: dt.datetime
    seconds: float = 0.0
    calls: tuple[str, ...] = ()
    fired: int = 0

    def on(self, now: dt.datetime, call: str = "") -> bool:
        return self.start <= now < self.end and (not self.calls or call in self.calls)


@dataclass
class Faults:
    rows: list[Fault] = field(default_factory=list)

    def add(
        self,
        target: str,
        mode: str,
        start: dt.datetime,
        seconds_long: float,
        *,
        seconds: float = 0.0,
        calls: tuple[str, ...] = (),
    ) -> Fault:
        if target not in ("market_data", "broker") or mode not in ("failing", "silent", "slow"):
            raise ValueError("unknown fault")
        f = Fault(target, mode, start, start + dt.timedelta(seconds=seconds_long), seconds, calls)
        self.rows.append(f)
        return f

    def active(self, target: str, now: dt.datetime, call: str = "") -> Fault | None:
        return next((f for f in self.rows if f.target == target and f.on(now, call)), None)


# ---------------------------------------------------------------- the scripted day
class Script:
    """The day's prices, read at the shared clock: the ported world's market (a rise under the level, the break, the
    retest, the close away at 10:26, then a flat line) and, per contract, an optional path for its bid."""

    def __init__(self, clock: Callable[[], dt.datetime], day: dt.date) -> None:
        from tests.ported import world

        if day != world.DAY:
            raise ValueError("the ported script is written for its own day")
        self.clock, self.day = clock, day
        self.world: Any = world
        self.m: Any = world.Market()
        self.quote_age_s = 2.0
        self.bid_paths: dict[str, Callable[[dt.datetime], float]] = {}
        self.entry_signal = True  # False: the stock never breaks the level, so the day has no signal
        self._minutes: dict[tuple[tuple[str, ...], str], dict[str, list[dict[str, Any]]]] = {}

    def now(self) -> Any:
        """The world's market, its copy of the time set to the shared clock."""
        self.m.now = self.clock()
        if not self.entry_signal:
            self.m.path = [579.0 + 1.5 * i / 27 for i in range(28)]  # a rise that stops under the level
        return self.m

    def minutes(self, symbols: tuple[str, ...], end: dt.datetime) -> dict[str, list[dict[str, Any]]]:
        key = (symbols, end.astimezone(NEW_YORK).strftime("%H:%M"))
        if key not in self._minutes:
            self._minutes = {key: self.now().minutes(list(symbols), None, end)}
        return self._minutes[key]

    def daily(self, symbols: tuple[str, ...]) -> dict[str, list[dict[str, Any]]]:
        """Eighty daily bars to the session before the day, shaped so the real `prepare` marks the script's levels: the
        day before's high is the level the script breaks (581) and its low 576, last week's high is the next level (584),
        and every other marked level lies under the day's range."""
        lv = self.world.lv
        days, x = [], lv.prev_session(self.day.isoformat())
        for _ in range(80):
            days.append(x)
            x = lv.prev_session(x)
        days.reverse()
        this_week = lv.week_key(self.day.isoformat())
        weeks = sorted({lv.week_key(x) for x in days if lv.week_key(x) < this_week})
        rows = []
        for x in days:
            o, h, low, c = 569.5, 571.0, 568.0, 570.0
            if lv.week_key(x) == weeks[-1] and x == max(y for y in days if lv.week_key(y) == weeks[-1]):
                h = self.world.NEXT  # the last session of last week printed the next level
            if x == days[-1]:
                o, h, low, c = 577.0, self.world.L, 576.0, 579.0
            rows.append({"t": f"{x}T05:00:00Z", "o": o, "h": h, "l": low, "c": c, "v": 1e6})
        return {s: rows for s in symbols}

    def quote(self, occ: str) -> tuple[float, float] | None:
        """(bid, ask) of a contract now, or None for a contract the script does not list."""
        m = self.now()
        try:
            strike, side = int(occ[-8:]) / 1000, occ[-9]
        except ValueError:
            return None
        sym, snap = m.snap(strike, side)
        if sym != occ:
            return None
        if occ in self.bid_paths:
            bid = round(float(self.bid_paths[occ](self.clock())), 2)
            return bid, round(bid + 0.02, 2)
        q = snap["latestQuote"]
        return float(q["bp"]), float(q["ap"])

    def stamp(self) -> str:
        return str(self.world.iso(self.clock() - dt.timedelta(seconds=self.quote_age_s)))

    def snapshot(self, occ: str) -> dict[str, Any] | None:
        px = self.quote(occ)
        if px is None:
            return None
        _, snap = self.now().snap(int(occ[-8:]) / 1000, occ[-9])
        return {**snap, "latestQuote": {"bp": px[0], "ap": px[1], "t": self.stamp()}}

    def chain(self, root: str) -> dict[str, Any]:
        return {occ: self.snapshot(occ) for occ in self.now().chain(root, self.day)}

    def contracts(self, root: str) -> dict[str, float]:
        return dict(self.now().contracts(root, self.day)) if root == "SPY" else {}


# ---------------------------------------------------------------- market-data, one service for both programs
class MarketDataService:
    """quantdesk-market-data as both programs read it (its docs/api.md): bars, chain, contracts, halts and the calendar
    for the runner; `/option/quote`, `/halt`, `/entitlement` and `/arrival` for execution. One handler behind both
    clients' transports, so a fault here is a fault for both. The calendar and the broker's clock come from execution's
    own relay, as in production."""

    def __init__(
        self,
        script: Script,
        clock: Any,
        faults: Faults,
        relay: Callable[[str], Any],
        log: list[tuple[dt.datetime, str, str, int]],
    ) -> None:
        self.script, self.clock, self.faults, self.relay, self.log = script, clock, faults, relay, log

    def __call__(self, request: httpx.Request) -> httpx.Response:
        who = str(request.extensions.get("qd_reader", "?"))
        f = self.faults.active("market_data", self.clock())
        if f is not None:
            f.fired += 1
            limit = _read_timeout(request)
            if f.mode == "failing":
                self.log.append((self.clock(), who, request.url.path, 503))
                return _json(503, {"error": {"codes": ["UPSTREAM_TRANSPORT"], "detail": ""}})
            if f.mode == "silent" or f.seconds > limit:
                self.clock.sleep(limit)
                self.log.append((self.clock(), who, request.url.path, 0))
                raise httpx.ReadTimeout("market-data did not answer", request=request)
            self.clock.sleep(f.seconds)
        r = self.route(request)
        self.log.append((self.clock(), who, request.url.path, r.status_code))
        return r

    def route(self, request: httpx.Request) -> httpx.Response:
        path, q = request.url.path, request.url.params
        s = self.script
        if path == "/bars":
            symbols = tuple(x for x in q.get("symbols", "").split(",") if x)
            end = dt.datetime.fromisoformat(q["end"].replace("Z", "+00:00"))
            rows = s.daily(symbols) if q.get("timeframe") == "1Day" else s.minutes(symbols, end)
            quality = {"ok": True, "codes": [], "symbols": {x: {"ok": True, "codes": []} for x in symbols}}
            return _json(200, {"bars": rows, "quality": quality, "notes": [], "next_page_token": None}, "sip")
        if path.startswith("/option/quote/"):
            occ = path.rsplit("/", 1)[1]
            snap = s.snapshot(occ)
            if snap is None:
                return _json(404, {"error": {"codes": ["QUOTE_NOT_FOUND"], "detail": ""}})
            lq = snap["latestQuote"]
            ts = str(lq["t"]).replace("Z", "+00:00")
            doc = {
                "symbol": occ,
                "feed": "opra",
                "source": "stream",
                "bid": lq["bp"],
                "ask": lq["ap"],
                "mid": round((lq["bp"] + lq["ap"]) / 2, 4),
                "ts": ts,
                "age_s": s.quote_age_s,
                "quality": {"ok": True, "codes": []},
                "halt": self.halt("SPY"),
                "usable": True,
                "bp": lq["bp"],
                "ap": lq["ap"],
                "t": lq["t"],
                "snapshots": {occ: {"latestQuote": lq}},
            }
            return _json(200, doc, "opra")
        if path.startswith("/option/chain/"):
            return _json(200, {"snapshots": s.chain(path.rsplit("/", 1)[1]), "next_page_token": None}, "opra")
        if path.startswith("/option/contracts/"):
            root = path.rsplit("/", 1)[1]
            return _json(200, {"root": root, "contracts": [], "open_interest": s.contracts(root)})
        if path.startswith("/halt/"):
            return _json(200, self.halt(path.rsplit("/", 1)[1]))
        if path == "/entitlement":
            return _json(200, {"ok": True})
        if path == "/arrival" and request.method == "POST":
            return _json(200, {"intent_id": json.loads(request.content).get("intent_id")})
        if path == "/calendar":
            return self.calendar()
        return _json(404, {"error": {"codes": ["NOT_FOUND"], "detail": ""}})

    @staticmethod
    def halt(symbol: str) -> dict[str, Any]:
        return {
            "symbol": symbol,
            "state": "trading",
            "halted": False,
            "halted_at": None,
            "resumed_at": None,
            "market_wide": {"halted": False, "level": None, "at": None},
            "covered": True,
        }

    def calendar(self) -> httpx.Response:
        """The window the runner would ask for had it read the test clock (marketdata.py reads the host's date for the
        range, so the range in the request is ignored), from execution's `/calendar` and `/clock` relays."""
        today = self.clock().astimezone(NEW_YORK).date()
        start, end = today - dt.timedelta(days=7), today + dt.timedelta(days=21)
        try:
            days = self.relay(f"/calendar?start={start.isoformat()}&end={end.isoformat()}")
        except RuntimeError:
            return _json(503, {"error": {"codes": ["CALENDAR_UNAVAILABLE"], "detail": ""}})
        try:
            broker_time = self.relay("/clock")["timestamp"]
        except (RuntimeError, KeyError, TypeError):
            broker_time = None
        doc = {
            "as_of": self.clock().astimezone(dt.UTC).isoformat(),
            "broker_time": broker_time,
            "start": start.isoformat(),
            "end": end.isoformat(),
            "days": days,
        }
        return _json(200, doc)


def _json(status: int, doc: Any, feed: str | None = None) -> httpx.Response:
    return httpx.Response(status, json=doc, headers={FEED_HEADER: feed} if feed else None)


def _read_timeout(request: httpx.Request) -> float:
    t = request.extensions.get("timeout")
    read = t.get("read") if isinstance(t, Mapping) else None
    return float(read) if isinstance(read, int | float) else 5.0


class _Tagged(httpx.BaseTransport):
    """Marks every request with who sent it, for the service's log."""

    def __init__(self, service: Callable[[httpx.Request], httpx.Response], who: str) -> None:
        self.service, self.who = service, who

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        request.extensions["qd_reader"] = self.who
        return self.service(request)


# ---------------------------------------------------------------- execution's handler with no socket
class _Wire:
    """What `BaseHTTPRequestHandler` needs of a connection: the request's bytes to read, a buffer to answer into."""

    def __init__(self, raw: bytes) -> None:
        import io

        self._in, self.out = io.BytesIO(raw), io.BytesIO()

    def makefile(self, *_a: Any, **_k: Any) -> Any:
        return self._in

    def sendall(self, data: bytes) -> None:
        self.out.write(data)

    def settimeout(self, *_a: Any) -> None:
        return None

    def setsockopt(self, *_a: Any) -> None:
        return None


def serve(handler_cls: Any, request: httpx.Request) -> httpx.Response:
    """One request through execution's own HTTP handler class (`http_api.handler`), in this thread."""
    target = request.url.raw_path.decode("ascii")
    head = [f"{request.method} {target} HTTP/1.0"]
    head += [f"{k}: {v}" for k, v in request.headers.items() if k.lower() != "connection"]
    raw = ("\r\n".join(head) + "\r\n\r\n").encode("latin-1") + request.read()
    wire = _Wire(raw)
    handler_cls(wire, ("in-process", 0), None)
    answer = wire.out.getvalue()
    top, _, body = answer.partition(b"\r\n\r\n")
    lines = top.decode("latin-1").split("\r\n")
    status = int(lines[0].split(" ", 2)[1])
    headers = [tuple(x.split(": ", 1)) for x in lines[1:] if ": " in x]
    return httpx.Response(status, headers=[(k, v) for k, v in headers if k.lower() != "content-length"], content=body)


class EngineWire(httpx.BaseTransport):
    """The runner's transport to execution, with the gateway lock modelled for one thread.

    `free_at` is when the gateway poll that was running when the runner's poll began let go of the lock (the driver
    sets it). A request for a locked route waits until then: the clock moves to that moment, or, when that is further
    off than the request's timeout, only by the timeout, and the request ends as a read timeout (the real client then
    retries or gives up as it does in production). The heartbeat route takes no lock and is served at once."""

    def __init__(self, handler_cls: Any, clock: Any, log: list[tuple[dt.datetime, str, str, int]]) -> None:
        self.handler_cls, self.clock, self.log = handler_cls, clock, log
        self.free_at: dt.datetime | None = None
        self.waits: list[tuple[dt.datetime, str, float, bool]] = []  # when, path, seconds waited, timed out

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        arrived = self.clock()
        if path.startswith(LOCKED_ROUTES) and self.free_at is not None and self.free_at > arrived:
            wait = (self.free_at - arrived).total_seconds()
            limit = _read_timeout(request)
            if wait > limit:
                self.clock.t = arrived + dt.timedelta(seconds=limit)
                self.waits.append((arrived, path, limit, True))
                self.log.append((self.clock(), request.method, path, 0))
                raise httpx.ReadTimeout("execution did not answer", request=request)
            self.clock.t = self.free_at
            self.waits.append((arrived, path, wait, False))
        r = serve(self.handler_cls, request)
        self.log.append((self.clock(), request.method, path, r.status_code))
        return r


# ---------------------------------------------------------------- what the night saw, at the broker
@dataclass
class Seen:
    violations: list[str] = field(default_factory=list)
    placed: list[dict[str, Any]] = field(default_factory=list)  # every order asked of the broker, refused ones too
    states: list[tuple[dt.datetime, int, int, int]] = field(default_factory=list)  # on change: when, positions,
    # contracts held, stops resting
    max_positions: int = 0
    max_contracts: int = 0
    unprotected_s: float = 0.0  # the longest a held lot had neither a resting stop nor a working sell (1 s looks)
    poll_failures: list[str] = field(default_factory=list)
    serve_log: list[str] = field(default_factory=list)  # what execution's serve loop logged
    loop_errors: list[str] = field(default_factory=list)
    gateway_polls: int = 0
    minute_ticks: int = 0
    runner_polls: int = 0
    heartbeats: int = 0
    lock_held_in_slow_read: list[bool] = field(default_factory=list)


class Night:
    """One session of both programs. `run()` steps the clock from 09:20 to 16:05 New York."""

    def __init__(self, tmp: Path, *, day: dt.date = d.DAY, start: str = "09:20") -> None:
        self.x = load()
        self.tmp, self.day = tmp, day
        ex = self.x
        self.seen = Seen()
        self.faults = Faults()
        self.md_log: list[tuple[dt.datetime, str, str, int]] = []
        self.api_log: list[tuple[dt.datetime, str, str, int]] = []
        # ---- execution: its own rig (gateway, OMS, outbox, journal, lease, broker double), production's OMS timings
        self.rig = ex.rig.Rig(
            tmp / "execution", now=sc.at(start, day=day), engines=(ENGINE,), cfg=ex.manager.OmsConfig()
        )
        self.clock = self.rig.clock
        self.b = self.rig.b
        self.script = Script(self.clock, day)
        self.md = MarketDataService(self.script, self.clock, self.faults, self._relay, self.md_log)
        quotes = ex.quotes.MarketData("http://market-data:8081", transport=_Tagged(self.md, "execution"))
        self.rig.quotes = quotes
        self.rig.market = ex.runtime.BrokerMarket(self.b, quotes, self.clock)
        self.rig._arrival = quotes.arrival
        self.rig.build()  # again, now on the real market-data client
        self.handler = ex.http_api.handler(self.rig.gw, ex.keys, VERSION, clock=self._epoch)
        self.wire = EngineWire(self.handler, self.clock, self.api_log)
        self.b.on_place.append(self._on_place)
        self.clock.on_sleep.append(self.match)
        self._slow_broker()
        # ---- the bot: the real runner over its real HTTP clients
        self.cfg = sc.cfg()
        g, m = self.cfg["gateway"], self.cfg["market_data"]
        self.gateway = HttpGateway(
            g["base_url"],
            g["intents_path"],
            g["heartbeat_path"],
            g["state_path"],
            g["reconcile_path"],
            KEY_ID,
            ex.keys.by_id[KEY_ID][1],
            float(g["timeout_s"]),
            client=httpx.Client(transport=self.wire, timeout=float(g["timeout_s"]), follow_redirects=False),
            clock=self._epoch,
            today=lambda: self.clock().astimezone(NEW_YORK).date(),
        )
        self.data = HttpMarketData(
            m["base_url"],
            float(m["timeout_s"]),
            client=httpx.Client(
                transport=_Tagged(self.md, "runner"), timeout=float(m["timeout_s"]), follow_redirects=False
            ),
            sleep=self.clock.sleep,
        )
        self.pages = d.Pages()
        self.journal = Journal(tmp / "bot" / "journal" / "options_clone.jsonl", now=self.clock)
        self.journal.init()
        self.limits = Limits.from_risk(yaml.safe_load((sc.ROOT / "config" / "risk.yaml").read_text()))
        self.poll_s = float(self.cfg["feeds"]["poll_s"])
        self.beat = session_job.Heartbeat(
            self.gateway, HEARTBEAT_S, stale_after_s=max(120.0, 6 * self.poll_s), monotonic=self._epoch
        )
        self.r: Runner | None = None
        self.errors = 0
        self.bot_done = False
        self.arm_at: dt.datetime | None = None
        self.next_step: dt.datetime | None = None
        self.next_beat: dt.datetime | None = None
        self._bare_since: dt.datetime | None = None
        self.eod: int | None = None

    # ---- plumbing --------------------------------------------------------------------------------------------
    def _epoch(self) -> float:
        return float(self.clock().timestamp())

    def _relay(self, target: str) -> Any:
        """One of execution's unauthenticated relay routes, as market-data reads them."""
        r = serve(self.handler, httpx.Request("GET", "http://execution:8000" + target))
        if r.status_code != 200:
            raise RuntimeError(f"relay http {r.status_code}")
        return r.json()

    def at(self, hhmm: str, sec: int = 0) -> dt.datetime:
        return sc.at(hhmm, sec, self.day)

    # ---- the broker double: faults, the market that fills it, and what is asked of it ---------------------------
    def _slow_broker(self) -> None:
        """Wrap the broker double's reads so a `broker` fault can slow, fail or silence them. A slow read is slow on the
        request leg: the answer is read after the wait, so it is fresh when it arrives. While a read waits, a helper
        thread tries the gateway lock once, without blocking, and the result is kept (`seen.lock_held_in_slow_read`)."""
        import threading

        def wrap(name: str) -> None:
            real = getattr(self.b, name)

            def read(*a: Any, **k: Any) -> Any:
                f = self.faults.active("broker", self.clock(), name)
                if f is None:
                    return real(*a, **k)
                f.fired += 1
                if f.mode == "failing":
                    raise self.x.base.TransportError("read failed")
                got: list[bool] = []
                lock = self.rig.gw.lock

                def probe() -> None:
                    free = lock.acquire(blocking=False)
                    if free:
                        lock.release()
                    got.append(not free)

                t = threading.Thread(target=probe)
                t.start()
                t.join()
                self.seen.lock_held_in_slow_read += got
                if f.mode == "silent":
                    self.clock.sleep(float(self.x.base.CALL_READ_S))
                    raise self.x.base.TransportError("read timeout")
                self.clock.sleep(f.seconds)
                return real(*a, **k)

            setattr(self.b, name, read)

        for name in ("account", "open_orders", "positions", "position", "clock", "get", "get_by_client_id"):
            wrap(name)

    def _on_place(self, req: Any) -> None:
        held = int(self.b.pos.get(req.symbol, [0])[0])
        resting = sum(x.qty - x.filled for x in self.b.working(req.symbol) if x.status != "held")
        row = {
            "at": self.clock().isoformat(),
            "symbol": req.symbol,
            "side": req.side,
            "qty": req.qty,
            "type": req.type,
            "asset": str(req.asset_class),
            "limit": None if req.limit_price is None else float(req.limit_price),
            "stop": None if req.stop_price is None else float(req.stop_price),
            "held": held,
            "resting_sells": resting,
        }
        self.seen.placed.append(row)
        if str(req.asset_class) == "option" and req.type == "market":
            self.seen.violations.append(f"market order on an option at {row['at']}")
        if req.side == "sell" and req.qty > held:
            self.seen.violations.append(f"sell of {req.qty} with {held} held at {row['at']}")
        if req.side == "sell" and req.qty > held - resting:
            self.seen.violations.append(f"sell of {req.qty} over {resting} resting with {held} held at {row['at']}")

    def match(self) -> None:
        """The market: inside the session a working buy limit fills at the ask once the ask is at or under it, a sell
        limit at the bid once the bid reaches it, a stop at the bid once the bid is at or under its stop (a stop-limit
        only while the bid is still at or over its limit). The broker double never fills by itself."""
        now = self.clock().astimezone(NEW_YORK)
        if not (MARKET_OPEN <= now.time() < MARKET_CLOSE):
            return
        can_fill = self.x.statuses.can_fill
        for r in list(self.b.orders.values()):
            if not can_fill(r.status) or r.status == "held":
                continue
            px = self.script.quote(r.symbol)
            if px is None:
                continue
            bid, ask = Decimal(str(px[0])), Decimal(str(px[1]))
            if r.side == "buy":
                if r.type == "market" or (r.limit is not None and r.limit >= ask):
                    self.b.fill(r.id, ask)
            elif r.type == "market" or (r.type == "limit" and r.limit is not None and bid >= r.limit):
                self.b.fill(r.id, bid)
            elif r.type in ("stop", "stop_limit") and r.stop is not None and bid <= r.stop:
                if r.type == "stop" or (r.limit is not None and bid >= r.limit):
                    self.b.fill(r.id, bid)

    def look(self) -> None:
        """The invariants read at the broker, at every instant the driver stops at (once a second at least)."""
        held = {s: int(p[0]) for s, p in self.b.pos.items() if int(p[0]) != 0}
        self.seen.max_positions = max(self.seen.max_positions, len(held))
        self.seen.max_contracts = max([self.seen.max_contracts, *held.values()])
        if any(q < 0 for q in held.values()):
            self.seen.violations.append(f"short position at {self.clock().isoformat()}")
        state = (len(held), sum(held.values()), sum(len(self.b.resting_stops(s)) for s in held))
        if not self.seen.states or self.seen.states[-1][1:] != state:
            self.seen.states.append((self.clock(), *state))
        bare = any(sum(x.qty - x.filled for x in self.b.working(s) if x.status != "held") < q for s, q in held.items())
        if bare and self._bare_since is None:
            self._bare_since = self.clock()
        if self._bare_since is not None:  # counted to the first look that finds the lot covered again
            self.seen.unprotected_s = max(self.seen.unprotected_s, (self.clock() - self._bare_since).total_seconds())
        if not bare:
            self._bare_since = None

    # ---- the two loops -----------------------------------------------------------------------------------------
    def gateway_poll(self) -> Exception | None:
        """What execution's `poll` does in its serve loop: the gateway's poll, then the health file. An error is kept
        and handed back, for the serve loop to log and survive as it does in production."""
        self.seen.gateway_polls += 1
        try:
            self.rig.gw.poll()
            self.x.jobs.write_health(self.rig.gw, self.rig.data / "health.json", VERSION)
        except Exception as e:
            self.seen.poll_failures.append(f"{self.clock().isoformat()} {e.__class__.__name__}: {e}")
            return e
        return None

    def owner_arms(self) -> None:
        """The owner's arming, by execution's own test helper (`Rig.arm`): a heartbeat, a poll, the record, a poll."""
        self.rig.arm()

    def bot_starts(self) -> None:
        """What `session_job.run` does between its calendar read and its loop."""
        calendar, _ = self.data.calendar()
        self.r = Runner(
            self.day,
            self.cfg,
            self.limits,
            self.data,
            d.FakeApi(),
            self.gateway,
            calendar,
            self.clock,
            self.clock.sleep,
            self.pages,
            self.journal,
            self.tmp / "bot" / "state",
        )
        self.beat.touch()
        self.next_beat = self.clock()
        try:
            self.r.arm()
        except Exception as e:
            self.r.off["arm"] = "arm failed"
            self.journal.write("arm_error", error=f"{e.__class__.__name__}: {str(e)[:160]}")
        self.next_step = self.clock()

    def bot_step(self) -> None:
        """One pass of the session job's loop body."""
        assert self.r is not None
        started = self.clock()
        try:
            self.r.step()
        except Exception as e:
            self.errors += 1
            self.seen.loop_errors.append(f"{self.clock().isoformat()} {e.__class__.__name__}: {e}")
            self.journal.write("loop_error", error=f"{e.__class__.__name__}: {str(e)[:160]}", run=self.errors)
            if self.errors == session_job.LOOP_ERRORS_PAGED:
                self.r.off["loop"] = "the poll keeps failing"
                self.r.page(
                    "loop-error", "Options clone: the poll keeps failing", "Three polls in a row; entries are off.", 5
                )
        else:
            self.errors = 0
            self.beat.touch()
        self.seen.runner_polls += 1
        took = (self.clock() - started).total_seconds()
        self.next_step = self.clock() + dt.timedelta(seconds=max(0.5, self.poll_s - took))

    def bot_ends(self) -> None:
        """What the session job does after its loop."""
        assert self.r is not None
        r = self.r
        if r.flat is None:
            try:
                r.verify(r.now(), ended=True)
            except Exception as e:
                self.journal.write("verify_flat_error", error=f"{e.__class__.__name__}: {str(e)[:160]}")
        day_pnl, _, _ = r.pnl_view()
        self.journal.write(
            "session_end",
            trades=sum(p.fill is not None for p in r.today()),
            day=round(day_pnl, 2),
            open=[p.trade_id for p in r.plans if p.active],
            flat_at_check=r.flat,
        )
        self.bot_done = True
        self.next_step = self.next_beat = None

    def instant(self, poll: bool) -> Exception | None:
        """Everything due at this instant: the market, the owner's arming, the runner's start, its heartbeat, the
        gateway's poll when the serve loop asked for one, the runner's poll, and a look at the broker. A runner poll
        that fell due while the gateway's poll ran starts at its own time and waits for the lock (see `EngineWire`).
        Returns the gateway poll's error, if it raised."""
        began = self.clock()
        self.match()
        if self.arm_at is not None and began >= self.arm_at:
            self.arm_at = None
            self.owner_arms()
        if self.r is None and began >= dt.datetime.combine(self.day, ARM_AT, NEW_YORK):
            self.bot_starts()
        if self.next_beat is not None and began >= self.next_beat:
            if self.beat.beat():
                self.seen.heartbeats += 1
            self.next_beat = began + dt.timedelta(seconds=HEARTBEAT_S)
        polled = self.clock()
        failed = self.gateway_poll() if poll else None
        ended = self.clock()
        if self.r is not None and self.next_step is not None and ended >= self.next_step:
            if ended > polled:  # the gateway's poll took time: the runner's poll began inside it
                self.wire.free_at = ended
                self.clock.t = max(polled, self.next_step)
            if self.r.done():
                self.bot_ends()
            else:
                self.bot_step()
            self.wire.free_at = None
            self.clock.t = max(self.clock(), ended)
        self.look()
        return failed

    def run(self, until: str = "16:05", *, arm_at: str | None = "09:21") -> None:
        """The session, under execution's own serve loop. The owner arms at `arm_at` (None: never)."""
        import threading

        end = self.at(until)
        self.arm_at = None if arm_at is None else self.at(arm_at)
        stop = threading.Event()
        crashed: list[BaseException] = []

        def poll() -> None:
            try:
                failed = self.instant(True)
            except Exception as e:  # the rig's own error, or a check's: never one for the serve loop to swallow
                crashed.append(e)
                stop.set()
                return
            if failed is not None:
                raise failed

        def tick() -> None:
            self.seen.minute_ticks += 1  # production: the off-host ping and the event publisher; neither runs here

        def wait(seconds: float) -> None:
            target = self.clock() + dt.timedelta(seconds=seconds)
            while not stop.is_set():
                now = self.clock()
                if now >= end:
                    stop.set()
                elif now >= target:
                    return
                else:
                    self.clock.t = min(target, end, now.replace(microsecond=0) + dt.timedelta(seconds=1))
                    if self.clock() < min(target, end):
                        self.instant(False)

        def log(event: str, **kw: Any) -> None:
            self.seen.serve_log.append(f"{self.clock().isoformat()} {event} {kw}")

        self.x.main.serve_loop(
            stop,
            wait,
            poll=poll,
            tick=tick,
            stream_healthy=lambda: bool(self.rig.gw.stream_healthy),
            log=log,
            monotonic=self._epoch,
        )
        if crashed:
            raise crashed[0]

    def end_of_day(self) -> int:
        """Execution's 16:45 job as its own process: a second gateway on the same disk, read-only (`Rig.build(job=True)`),
        then `jobs.eod_reconcile`. Returns the job's exit code (0 is clean)."""
        self.clock.t = max(self.clock(), self.at("16:45"))
        self.rig.build(job=True)
        self.eod = int(self.x.jobs.eod_reconcile(self.rig.gw, self.b, self.rig.data))
        return self.eod

    # ---- reading the night back ----------------------------------------------------------------------------------
    def bot_rows(self, event: str | None = None) -> list[dict[str, Any]]:
        rows = [x for x in ledger.read(self.journal.path) if x.get("event") != "journal_created"]
        return [x for x in rows if event is None or x.get("event") == event]

    def execution_rows(self) -> list[dict[str, Any]]:
        return list(self.rig.journal.records())

    def broker_fills(self) -> dict[str, tuple[int, float]]:
        """Broker order id -> (quantity filled, average price), for every order that filled at the broker."""
        return {x.id: (int(x.filled), float(x.avg)) for x in self.b.orders.values() if x.filled > 0}

    def execution_fills(self) -> dict[str, tuple[int, float]]:
        """The same from execution's journal: the last `fill` evidence it wrote for each broker order."""
        out: dict[str, tuple[int, float]] = {}
        for rec in self.execution_rows():
            if rec.get("schema") == "quantdesk/order_event@1" and rec.get("event") == "fill":
                out[str(rec["broker_order_id"])] = (int(rec["qty_filled"]), float(rec["avg_price"]))
        return out

    def trades_at_broker(self) -> list[tuple[str, int, float, float | None]]:
        """(contract, contracts bought, average buy price, average sell price or None) per contract traded, from the
        broker's fills alone."""
        out = []
        for symbol in dict.fromkeys(f.symbol for f in self.b.fill_log):
            buys = [f for f in self.b.fill_log if f.symbol == symbol and f.side == "buy"]
            sells = [f for f in self.b.fill_log if f.symbol == symbol and f.side == "sell"]
            bought, sold = sum(int(f.qty) for f in buys), sum(int(f.qty) for f in sells)
            buy_px = sum(float(f.price) * int(f.qty) for f in buys) / bought if bought else 0.0
            sell_px = sum(float(f.price) * int(f.qty) for f in sells) / sold if sold else None
            out.append((symbol, bought, round(buy_px, 4), None if sell_px is None else round(sell_px, 4)))
        return out

    def trades_in_bot(self) -> list[tuple[str, int, float, float | None]]:
        """The same from the runner's records: its plans that filled, their quantity from the entry intent it sent."""
        assert self.r is not None
        out = []
        for p in self.r.plans:
            if p.fill is None:
                continue
            qty = int(p.sent_docs[p.entry_id]["qty"])
            out.append((p.symbol, qty, round(float(p.fill), 4), None if p.exit_fill is None else round(p.exit_fill, 4)))
        return out

    def trades_in_bot_journal(self) -> list[tuple[str, float, float | None]]:
        """(contract, entry fill, exit fill) of every trade the runner booked in its journal."""
        return [(str(x["symbol"]), float(x["fill"]), x.get("exit_fill")) for x in self.bot_rows("trade_closed")]

    def stop_delays(self) -> list[float]:
        """Seconds from each entry's fill at the broker to the moment a stop for the lot was resting there."""
        out = []
        for buy in self.b.orders.values():
            if buy.side != "buy" or buy.filled <= 0 or buy.filled_at is None:
                continue
            stops = [
                x.submitted_at
                for x in self.b.orders.values()
                if x.symbol == buy.symbol
                and x.side == "sell"
                and x.type in ("stop", "stop_limit")
                and x.submitted_at is not None
                and x.submitted_at >= buy.filled_at
            ]
            out.append((min(stops) - buy.filled_at).total_seconds() if stops else float("inf"))
        return out

    def state_at(self, when: dt.datetime) -> tuple[int, int, int]:
        """(positions, contracts held, stops resting) at the broker at `when`."""
        last = (0, 0, 0)
        for at, *state in self.seen.states:
            if at > when:
                break
            last = (state[0], state[1], state[2])
        return last

    def sells_between(self, start: dt.datetime, end: dt.datetime) -> list[dict[str, Any]]:
        """The sells asked of the broker in `[start, end)` that were not stops."""
        return [
            x
            for x in self.seen.placed
            if x["side"] == "sell"
            and x["type"] not in ("stop", "stop_limit")
            and start <= dt.datetime.fromisoformat(x["at"]) < end
        ]

    def exits(self) -> list[tuple[str, str]]:
        """(exit reason, exit time HH:MM:SS) of every trade the runner closed."""
        assert self.r is not None
        return [(p.exit_reason, p.exit_at[11:19]) for p in self.r.plans if p.fill is not None and p.exit_at]

    def observed(self) -> dict[str, Any]:
        """What happened to the night's trades, for a faulted night's record."""
        return {
            "orders": [
                f"{str(x.submitted_at)[11:19]} {x.side} {x.type} {x.status}"
                + (f" filled {str(x.filled_at)[11:19]} at {x.avg}" if x.filled else "")
                for x in self.b.orders.values()
            ],
            "exits": self.exits(),
            "engine_requests_that_waited": [
                (str(a)[11:19], p, s, "timed out" if t else "answered") for a, p, s, t in self.wire.waits
            ],
            "lock_held_in_slow_read": self.seen.lock_held_in_slow_read,
            "runner_pages": self.pages.keys(),
            "execution_pages": list(self.rig.pages),
            "runner_poll_errors": len(self.seen.loop_errors),
            "gateway_poll_errors": len(self.seen.poll_failures),
            "flat_at_end": self.flat(),
            "end_of_day": self.eod,
        }

    def flat(self) -> bool:
        """Nothing held and nothing working at the broker, and no open trade on either side."""
        assert self.r is not None
        return (
            all(int(p[0]) == 0 for p in self.b.pos.values())
            and not [x for x in self.b.orders.values() if self.x.statuses.can_fill(x.status)]
            and not self.rig.oms.active()
            and not [p for p in self.r.plans if p.active]
        )

    def resting_stops(self, occ: str) -> int:
        return len(self.b.resting_stops(occ))
