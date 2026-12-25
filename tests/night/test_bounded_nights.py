"""Nights with the lease database slow, frozen or gone below execution's own time limit (`tests/night/bounded_time.py`),
so what that limit does with a late answer is part of the night. Two rigs:

  * the whole night of both programs (`FaultedNight`): one trade, bought after 10:26 and due out at 10:31;
  * execution alone with one to four trades, for what the night's script has no trade for: a long outage with no exit
    due, one over 14:45, when an option that expires that day is flattened, and exits the engine posts every 5 s.

Every night prints what it measured (`-rA`): the orders, the longest time without a stop and with neither a stop nor a
sell, the pages, the latch, and the arming. Asserted is what must hold whatever the rule: never more sold or on sale
than held, nothing entered while the database is lost or after the latch, and a stop or nothing held at the end."""

from __future__ import annotations

import datetime as dt
import json
from importlib import import_module
from pathlib import Path
from typing import Any

import pytest

from tests.night import joined

try:
    X = joined.load()
except joined.NotInstalled as e:
    pytest.skip(f"needs a quantdesk-execution checkout installed editable: {e}", allow_module_level=True)
try:
    import_module("quantdesk_execution.lease.bounded")
    LIMITED = True
except ImportError:
    LIMITED = False  # without a time limit on the lease store only the nights with no outage mean anything

from tests.night.bounded_time import Parked, bounded
from tests.night.faulted import FaultedNight
from tests.night.test_faulted_nights import Prop, _night_of, _record

NEEDS_LIMIT = "this checkout of quantdesk-execution has no time limit on its lease store"
RIG: Any = import_module("doubles.rig")
OCC: str = RIG.OCC
ENGINE = "options_clone"
LATCH = "database_lost"
LOST_S = 45.0  # execution's lease/lease.py: from here on nothing is entered and the open trades are closed
POLL_S = 2.0
BARE_S = 30.0  # between a stop's end and the next sell or stop, the longest seen is 23 s
QUIET_S = 90.0  # at the end of a night the engine asks for nothing more

# kind, start, seconds
Outage = tuple[str, str, float]


def _apply(p: Parked, at: Any, outages: list[Outage]) -> None:
    for kind, start, seconds in outages:
        if kind == "slow":
            p.delay_s = seconds
        else:
            (p.freeze if kind == "frozen" else p.drop)(at(start), seconds)


def _latched(gw: Any, clock: Any) -> bool:
    return LATCH in gw.latches.active(gw.ny_date())


NIGHTS: dict[str, list[Outage]] = {
    "slow 0.5 s": [("slow", "", 0.5)],
    "slow 1.5 s": [("slow", "", 1.5)],
    "frozen 5 s, so the next poll has the late answer": [("frozen", "10:27", 5)],
    "frozen 30 s, no exit due": [("frozen", "10:29", 30)],
    "frozen 90 s, no exit due": [("frozen", "10:28", 90)],
    "frozen 30 s over the exit": [("frozen", "10:31", 30)],
    "frozen 90 s over the exit": [("frozen", "10:30", 90)],
    "frozen 300 s over the exit": [("frozen", "10:29", 300)],
    "gone 30 s, no exit due": [("gone", "10:29", 30)],
    "gone 30 s over the exit": [("gone", "10:31", 30)],
    "gone 300 s over the exit": [("gone", "10:29", 300)],
    "back for one poll and gone again": [("gone", "10:28", 60), ("gone", "10:29:03", 300)],
    "two outages of 40 s": [("gone", "10:28", 40), ("frozen", "10:30:45", 40)],
    "two outages of 90 s": [("frozen", "09:55", 90), ("gone", "10:30", 90)],
    "frozen 90 s over the purchase": [("frozen", "10:26", 90)],
    "gone 90 s over the purchase": [("gone", "10:26", 90)],
    "frozen 90 s right after the purchase was sent": [("frozen", "sent", 90)],
}


class BoundedNight(FaultedNight):
    """The faulted night with its lease store behind execution's own limit."""

    def __init__(self, tmp: Path, mp: pytest.MonkeyPatch) -> None:
        super().__init__(tmp)

        def wait(seconds: float) -> None:
            self.clock.sleep(seconds)
            self.match()

        self.limit, self.parked = bounded(mp, self.rig.lease_store, self.clock, wait)
        self.rig.lease_store = self.rig.lease.store = self.limit
        self.on: list[tuple[str, bool]] = []  # on change: `Gateway.armed`, which a disarm ends and `arming` does not
        self.clock.on_sleep.append(self.look_armed)

    def look_armed(self) -> None:
        on = bool(self.rig.gw.armed())
        if not self.on or self.on[-1][1] != on:
            self.on.append((self.clock().strftime("%H:%M:%S"), on))

    def when(self, start: str) -> dt.datetime:
        hh, mm, *ss = start.split(":")
        return self.at(f"{hh}:{mm}", int(ss[0]) if ss else 0)


@pytest.mark.skipif(not LIMITED, reason=NEEDS_LIMIT)
@pytest.mark.parametrize("name", list(NIGHTS))
def test_the_database_is_lost_below_the_limit_with_a_trade_open(
    tmp_path: Path, record_property: Prop, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    placed: list[tuple[str, str, bool]] = []

    def prepare(n: BoundedNight) -> None:
        if NIGHTS[name][0][1] == "sent":  # from the moment the broker has the purchase, before its fill is known

            def sent(req: Any) -> None:
                if req.side == "buy" and not n.parked.frozen:
                    n.parked.freeze(n.clock(), NIGHTS[name][0][2])

            n.b.on_place.append(sent)
        else:
            _apply(n.parked, n.when, NIGHTS[name])
        n.b.on_place.append(
            lambda req: placed.append((n.clock().strftime("%H:%M:%S"), f"{req.side} {req.type}", _latched(n.rig.gw, 0)))
        )

    n = _night_of(lambda tmp: BoundedNight(tmp, monkeypatch), tmp_path, prepare)  # type: ignore[arg-type]
    _record(n, record_property)
    seen = {
        "night": name,
        "orders": placed,
        "neither_stop_nor_sell_s": n.seen.unprotected_s,
        "without_a_stop": [(a.strftime("%H:%M:%S"), s) for a, s in n.without_a_stop()],
        "pages": n.rig.pages,
        "latched": _latched(n.rig.gw, 0),
        "armed": n.on,
        "store": {how: sum(h == how for *_, h in n.parked.calls) for how in ("ok", "gone", "cut")},
        "late_answers": sum(
            (over - begun).total_seconds() > 2.0 and how == "ok" for _, begun, over, how in n.parked.calls
        ),
    }
    record_property("bounded", json.dumps(seen, default=str))
    print("BOUNDED", json.dumps(seen, default=str))
    if NIGHTS[name][0][0] != "slow" and not any(
        how != "ok" or (b - a).total_seconds() > 2 for _, a, b, how in n.parked.calls
    ):
        pytest.fail("the database was never lost")
    assert n.seen.violations == [] and n.seen.max_contracts <= 1
    assert not any(what.startswith("buy") and latched for _, what, latched in placed)
    assert all(int(q[0]) == 0 for s, q in n.b.pos.items() if s != "SPY"), "something is held at the end of the day"


# ---------------------------------------------------------------- execution alone, one to four trades
def _occ(sym: str) -> str:
    return OCC.replace("ABC", sym)


SYMS = ("ABC", "DEF", "GHI", "JKL")


class Busy:
    """`trades` options of one contract, each under its stop, over execution's real adapter reads and call budget."""

    def __init__(self, tmp: Path, mp: pytest.MonkeyPatch, trades: int, start: dt.datetime, today: bool) -> None:
        """`start`: when the night begins, a trade open since 25 minutes before it where they expire `today` (none may be
        opened after 14:30), else since two."""
        bought = start - dt.timedelta(minutes=25 if today else 2)
        self.r = r = RIG.Rig(tmp, now=bought, cfg=X.manager.OmsConfig())
        if LIMITED:
            r.lease_store, self.parked = bounded(mp, r.lease_store, r.clock, r.clock.sleep)
        r.build()
        r.arm(per_trade_max_loss_usd=1000, per_day_max_loss_usd=5000, per_week_max_loss_usd=9000)
        self.occ = {s: _occ(s) for s in SYMS[:trades]}
        if today:  # contracts that expire on the night's own day
            day = r.clock().strftime("%y%m%d")
            self.occ = {s: f"{s}{day}C00020000" for s in self.occ}
        self.trades = {}
        for s, occ in self.occ.items():
            r.quotes.set(occ, "1.98", "2.00")
            doc = r.intent(engine=ENGINE, symbol=s, occ=occ, option=True, qty=1, limit=2.0, stop=1.5, max_loss=300)
            res = r.submit(doc)
            assert res.status == "accepted", res.codes
            self.trades[s] = r.trade(doc)
            r.b.fill(self.trades[s].entry_cid, "2.00")
            r.gw.poll()
        self.net = import_module("doubles.real_reads").RealReads(r)
        while (left := (start - r.clock()).total_seconds()) > 0:
            r.clock.sleep(min(20.0, left))
            for q in r.quotes.q.values():
                q["ts"] = None
            r.beat()
            r.gw.poll()
        self.orders: list[tuple[float, str, str]] = []
        self.zero = r.clock()
        self.over, self.bare, self.worst = 0, dict.fromkeys(self.occ, 0.0), 0.0
        self.no_stop, self.worst_no_stop = dict.fromkeys(self.occ, 0.0), 0.0
        self.last = r.clock()
        self.fills = True
        self.armed: list[tuple[float, bool]] = []
        self.entered: list[tuple[float, str, list[str]]] = []
        r.b.on_place.append(lambda q: self.orders.append((self.age, f"{q.side} {q.type}", q.symbol[:3])))
        r.clock.on_sleep.append(self.look)
        r.pages.clear()

    @property
    def age(self) -> float:
        return float((self.r.clock() - self.zero).total_seconds())

    def look(self) -> None:
        now = self.r.clock()
        for s, occ in self.occ.items():
            if self.fills:
                for x in list(self.r.b.working(occ)):
                    if x.side == "sell" and x.type == "limit" and (now - x.submitted_at).total_seconds() >= 0.5:
                        self.r.b.fill(x.id, "1.90")
            held = self.r.b.held_qty(occ)
            work = [x for x in self.r.b.working(occ) if x.side == "sell"]
            stops = [x for x in work if x.type != "limit"]
            self.over = max(self.over, sum(x.qty - x.filled for x in work) - held, -held)
            step = (now - self.last).total_seconds()
            self.bare[s] = self.bare[s] + step if held and not work else 0.0
            self.no_stop[s] = self.no_stop[s] + step if held and not stops else 0.0
            self.worst, self.worst_no_stop = max(self.worst, self.bare[s]), max(self.worst_no_stop, self.no_stop[s])
        self.last = now
        on = bool(self.r.gw.armed())
        if not self.armed or self.armed[-1][1] != on:
            self.armed.append((self.age, on))

    def exits(self) -> None:
        for s, occ in self.occ.items():
            if self.trades[s].active:
                self.r.submit(
                    self.r.intent(
                        "exit",
                        engine=ENGINE,
                        symbol=s,
                        occ=occ,
                        option=True,
                        qty=1,
                        limit=1.9,
                        stop=None,
                        reason="TIME",
                    )
                )

    def tries_an_entry(self) -> None:
        self.r.quotes.set(_occ("XYZ"), "1.98", "2.00")
        res = self.r.submit(
            self.r.intent(
                engine=ENGINE, symbol="XYZ", occ=_occ("XYZ"), option=True, qty=1, limit=2.0, stop=1.5, max_loss=300
            )
        )
        self.entered.append((self.age, res.status, list(res.codes)))

    def run(self, seconds: float, exits_from: float | None, entry: float) -> None:
        """Tries an entry at `entry` and every 30 s after it."""
        asked = 0.0
        while self.age < seconds:
            if exits_from is not None and max(exits_from, asked) <= self.age < seconds - QUIET_S:
                self.exits()
                asked = self.age + 5.0
            if self.age >= entry:
                self.tries_an_entry()
                entry = self.age + 30.0
            self.r.clock.sleep(POLL_S)
            for q in self.r.quotes.q.values():
                q["ts"] = None  # the market goes on quoting
            self.r.beat()
            self.r.gw.poll()


BUSY: dict[str, tuple[list[tuple[str, float, float]], float | None, str]] = {
    # outages (kind, seconds after the start, how long), exits from, the time of day it starts
    "no outage, exits": ([], 20.0, "11:00"),
    "frozen 300 s, no exit due": ([("frozen", 10, 300)], None, "11:00"),
    "gone 300 s, no exit due": ([("gone", 10, 300)], None, "11:00"),
    "frozen 30 s, exits": ([("frozen", 10, 30)], 20.0, "11:00"),
    "frozen 90 s, exits": ([("frozen", 10, 90)], 20.0, "11:00"),
    "frozen 300 s, exits": ([("frozen", 10, 300)], 20.0, "11:00"),
    "gone 300 s, exits": ([("gone", 10, 300)], 20.0, "11:00"),
    "slow 1.5 s, exits": ([("slow", 0, 1.5)], 20.0, "11:00"),
    "one poll back, exits": ([("gone", 10, 50), ("gone", 63, 300)], 20.0, "11:00"),
    "no outage over 14:45": ([], None, "14:43"),
    "frozen 90 s over 14:45": ([("frozen", 30, 90)], None, "14:43"),
    "gone 300 s over 14:45": ([("gone", 30, 300)], None, "14:43"),
}


@pytest.mark.parametrize("fills", [True, False], ids=["sells fill", "sells do not fill"])
@pytest.mark.parametrize("trades", [1, 3, 4])
@pytest.mark.parametrize("name", list(BUSY))
def test_several_trades_through_a_lost_database(
    tmp_path: Path, record_property: Prop, monkeypatch: pytest.MonkeyPatch, name: str, trades: int, fills: bool
) -> None:
    outages, exits_from, start = BUSY[name]
    if outages and not LIMITED:
        pytest.skip(NEEDS_LIMIT)
    hh, mm = map(int, start.split(":"))
    late = start.startswith("14")
    now = RIG.Rig(tmp_path / "clock").clock().replace(hour=hh, minute=mm)
    n = Busy(tmp_path / "night", monkeypatch, trades, now, today=late)
    n.fills = fills
    for kind, after, seconds in outages:
        if kind == "slow":
            n.parked.delay_s = seconds
        else:
            (n.parked.freeze if kind == "frozen" else n.parked.drop)(n.zero + dt.timedelta(seconds=after), seconds)
    lost_from = next((after for kind, after, _ in outages if kind != "slow"), float("inf"))
    n.run(540, exits_from, lost_from + 5)
    kinds = [w for _, w, _ in n.orders]
    held = {s: n.r.b.held_qty(o) for s, o in n.occ.items()}
    seen = {
        "night": f"{name}, {trades} trades, " + ("sells fill" if fills else "sells do not fill"),
        "orders": {k: kinds.count(k) for k in sorted(set(kinds))},
        "sells_by_trade": {s: sum(w == "sell limit" and x == s for _, w, x in n.orders) for s in n.occ},
        "first_orders": n.orders[:24],
        "first_sell_s": next((a for a, w, _ in n.orders if w == "sell limit"), None),
        "neither_stop_nor_sell_s": n.worst,
        "without_a_stop_s": n.worst_no_stop,
        "held_at_the_end": held,
        "pages": sorted(set(n.r.pages)),
        "latched": _latched(n.r.gw, 0),
        "armed": n.armed,
        "entries": n.entered,
    }
    record_property("busy", json.dumps(seen, default=str))
    print("BUSY", json.dumps(seen, default=str))
    assert n.over <= 0
    for s, o in n.occ.items():
        # with the engine quiet a stop rests again; after 14:45 the gateway itself goes on selling, one try after another
        # and the night may end between two of them, so there it is only not bare for long
        assert not held[s] or (n.bare[s] <= BARE_S if late else n.r.b.resting_stops(o)), "held at the end, unprotected"
    if any(kind != "slow" and seconds > LOST_S + 10 for kind, _, seconds in outages):
        assert seen["latched"] and not any(st == "accepted" for a, st, _ in n.entered if a > outages[0][1] + LOST_S + 5)
