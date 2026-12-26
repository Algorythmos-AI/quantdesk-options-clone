# Ported from trading-lab-research@96b66c09 tests/unit/test_options_clone_session.py; changes: the scripted market answers as market-data and the api, the paper broker is a gateway that fills intents, record ids removed
"""The scripted market and the paper gateway the runner suites drive a whole session with, on a test clock.

The market is the paper desk's script (a steady rise under 581, the break, the retest, the close away: a retest signal on
the 10:26 bar), served the way market-data serves it. The gateway fills intents the way the paper desk's broker filled
orders: a marketable limit buy at once at the ask, a sell limit when the bid reaches it, and the stop that rides on the
entry rests until the bid falls to it (`option_resting_stop`). Nothing here reaches a network.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import math
from collections.abc import Callable
from pathlib import Path
from typing import Any

import yaml
from quantdesk_core import ledger

from quantdesk_options_clone import intents as it
from quantdesk_options_clone import levels as lv
from quantdesk_options_clone.clone_names import read_desk
from quantdesk_options_clone.halt import HaltState
from quantdesk_options_clone.journal import Journal
from quantdesk_options_clone.limits import Limits
from quantdesk_options_clone.marketdata import BarsQuality, DataError, LastLook
from quantdesk_options_clone.regime import NEW_YORK
from quantdesk_options_clone.runner import Name, Runner
from quantdesk_options_clone.setups import Mark
from tests import doubles as d

ROOT = Path(__file__).resolve().parents[2]
CFG: dict[str, Any] = yaml.safe_load((ROOT / "config" / "options_clone.yaml").read_text())
CFG["gateway"]["account_ref"] = "live-main"  # the owner's account.yaml on the host; never in the shipped file
OI_CFG = {**CFG, "contract": {**CFG["contract"], "min_open_interest": 1000}}
LIM = dataclasses.replace(  # the paper desk's loss stops, which these ported tests were written against
    Limits.from_risk(yaml.safe_load((ROOT / "config" / "risk.yaml").read_text())),
    day_loss_latch=750.0,
    week_loss_latch=2250.0,
    drawdown_latch=3750.0,
)
DESK = read_desk(ROOT / "config" / "options_desk.yaml")
DAY = d.DAY  # 2026-12-02, a Wednesday: the script's contracts expire today
YYMMDD = DAY.strftime("%y%m%d")
OPEN = dt.datetime.combine(DAY, dt.time(9, 30), NEW_YORK)
L, NEXT = 581.0, 584.0
SAME_DAY = {**CFG, "names": {**CFG["names"], "expiry": "same_day"}}
NO_STANDING = {**CFG, "names": {**CFG["names"], "standing": []}}
CONTRACT = f"SPY{YYMMDD}C00581000"


def at(hhmm: str, s: int = 0, day: dt.date = DAY) -> dt.datetime:
    h, m = (int(x) for x in hhmm.split(":"))
    return dt.datetime.combine(day, dt.time(h, m, s), NEW_YORK)


def iso(t: dt.datetime) -> str:
    return t.astimezone(dt.UTC).isoformat().replace("+00:00", "Z")


# ---------------------------------------------------------------- the scripted market
def closes() -> list[float]:
    """2-minute closes: a steady rise under 581, the break, the retest, the close away (the signal at 10:26)."""
    rise = [579.0 + 1.9 * i / 24 for i in range(25)]  # 09:30 .. 10:20
    return [*rise, 581.25, 581.15, 581.4]  # 10:22 break, 10:24 touch, 10:26 away


class Market:
    """market-data and the api over the script: minute bars, the chain, quotes, open interest, halts and the clock."""

    def __init__(self) -> None:
        self.now = at("09:20")
        self.path = closes()
        self.after: float | None = None  # where the stock goes after the script (a flat line by default)
        self.bid_fn: Callable[[dt.datetime], float] = lambda t: 1.40  # the held contract's bid
        self.quote_age_s = 2.0
        self.oi = 5000.0
        self.feed_greeks = True
        self.exp = YYMMDD  # the expiry of the contracts the chain lists
        self.chain_calls: list[dt.date] = []
        self.cal = d.calendar(DAY)
        self.focus_doc: Any = None
        self.focus_session: str | None = None
        self.edition_doc: Any = None
        self.down = False  # every market-data read fails

    def stock(self, i: int) -> float:
        if i < len(self.path):
            return self.path[i]
        return self.after if self.after is not None else self.path[-1]

    def minutes(self, symbols, start, end) -> dict[str, list[dict[str, Any]]]:
        if self.down:
            raise DataError("down")
        rows = []
        t = OPEN
        k = 0
        prev = self.path[0]
        while t + dt.timedelta(minutes=1) <= end:
            i = k // 2
            c = self.stock(i)
            mid = (prev + c) / 2
            o, cl = (prev, mid) if k % 2 == 0 else (mid, c)
            lo = min(o, cl) - 0.2
            if i == 26:
                lo = min(lo, 580.95)  # the retest touches the level
            rows.append({"t": iso(t), "o": o, "h": max(o, cl) + 0.2, "l": lo, "c": cl, "v": 1000})
            if k % 2 == 1:
                prev = c
            k += 1
            t += dt.timedelta(minutes=1)
        return {s: rows for s in symbols}

    def minutes_checked(self, symbols, start, end):
        rows = self.minutes(symbols, start, end)
        return rows, BarsQuality(dict.fromkeys(symbols, True), {s: () for s in symbols})

    def daily(self, symbols, start, end):
        if self.down:
            raise DataError("down")
        return {}

    def daily_checked(self, symbols, start, end):
        rows = self.daily(symbols, start, end)
        return rows, BarsQuality(dict.fromkeys(symbols, True), {s: () for s in symbols})

    def spot(self) -> float:
        i = int((self.now - OPEN).total_seconds() // 120)
        return self.stock(max(i - 1, 0))

    def snap(self, k: float, side: str) -> tuple[str, dict[str, Any]]:
        s = self.spot()
        m = (s - k) if side == "C" else (k - s)
        delta = max(0.05, min(0.95, 0.5 + 0.15 * m))
        ask = round(max(0.05, 1.20 + 0.5 * m), 2)
        sym = f"SPY{self.exp}{side}{int(k * 1000):08d}"
        t = iso(self.now - dt.timedelta(seconds=self.quote_age_s))
        if not self.feed_greeks:  # what the feed sends for a same-day contract
            return sym, {
                "latestQuote": {"bp": round(ask - 0.02, 2), "ap": ask, "t": t},
                "dailyBar": {"v": 20000},
                "usable": True,
            }
        return sym, {
            "latestQuote": {"bp": round(ask - 0.02, 2), "ap": ask, "t": t},
            "greeks": {"delta": delta if side == "C" else -delta},
            "impliedVolatility": 0.15,
            "dailyBar": {"v": 20000},
            "usable": True,
        }

    def ask(self, occ: str) -> float:
        return float(self.snap(int(occ[-8:]) / 1000, occ[-9])[1]["latestQuote"]["ap"])

    def chain(self, root, expiry):
        if self.down:
            raise DataError("down")
        self.chain_calls.append(expiry)
        return dict(self.snap(k, side) for k in range(576, 587) for side in ("C", "P"))

    def quotes(self, symbols):
        if self.down:
            raise DataError("down")
        out = {}
        for sym in symbols:
            b = self.bid_fn(self.now)
            t = iso(self.now - dt.timedelta(seconds=self.quote_age_s))
            out[sym] = {
                "latestQuote": {"bp": b, "ap": round(b + 0.02, 2), "t": t},
                "greeks": {"delta": 0.5},
                "impliedVolatility": 0.15,
                "dailyBar": {"v": 20000},
                "usable": True,
            }
        return out

    def contracts(self, root, expiry, last=None):
        return {f"SPY{self.exp}{side}{k * 1000:08d}": self.oi for k in range(576, 587) for side in ("C", "P")}

    def halt(self, symbol):
        return HaltState(False)

    def usable(self, occ):
        return True

    def last_look(self, occ):
        return LastLook(True)

    def calendar(self):
        return self.cal, self.now

    # the api's half: the focus block and the options edition
    def focus(self):
        return self.focus_doc, self.focus_session

    def edition(self, session, kind="options"):
        return self.edition_doc


# ---------------------------------------------------------------- the paper gateway
def grid_up(x: float) -> float:
    """The gateway rests a stop rounded up onto the option grid ($0.05 under $3, $0.10 from $3)."""
    tick = 0.05 if x < 3 else 0.10
    return round(math.ceil(round(x / tick, 6)) * tick, 2)


class PaperGateway:
    """The gateway over a paper broker: every intent is recorded and filled the way the paper desk filled orders."""

    def __init__(self, market: Market) -> None:
        self.m = market
        self.sent: list[dict[str, Any]] = []
        self.rec: dict[str, dict[str, Any]] = {}  # intent id -> its record
        self.pos: dict[str, int] = {}  # contracts the engine opened
        self.other: list[it.HeldPosition] = []  # positions the engine did not open
        self.unknown: list[str] = []
        self.armed = True
        self.ok = True
        self.ledger_ok = True
        self.kill_state = 0
        self.refuse = ""
        self.entry_fill: float | None = (
            None  # fill an entry at this price instead of the ask (a fill the limit did not bound)
        )
        self.account_fn: Callable[[], None] | None = None  # raise from it to make the account unreadable

    # -- what the engine posts
    def submit(self, intent):
        doc = dict(intent)
        self.sent.append(doc)
        iid = str(doc["intent_id"])
        if self.refuse:
            return it.Ack("refused", iid, self.refuse, (self.refuse,))
        if iid in self.rec:
            return it.Ack("duplicate", iid)
        kind, now = doc["kind"], self.m.now
        r: dict[str, Any] = {"doc": doc, "state": "working", "filled": 0, "px": None, "at": None, "sent": now}
        self.rec[iid] = r
        if kind == "entry":
            r["stop"] = {"state": "none", "price": grid_up(float(doc["protection"]["stop_price"]))}
            ask = self.m.ask(doc["occ"])
            if float(doc["order"]["limit_price"]) >= ask - 1e-9:
                self._fill(r, ask if self.entry_fill is None else self.entry_fill)
        elif kind == "protect":
            r["price"] = grid_up(float(doc["protection"]["stop_price"]))
        elif kind in ("exit", "flatten"):
            self._cancel_stops(doc["occ"])  # the gateway cancels the resting stop before it sells
            self._try_sell(r)
        elif kind == "cancel":
            t = self.rec.get(str(doc["target_intent_id"]))
            if t is not None and t["state"] == "working":
                t["state"] = "cancelled"
            r["state"] = "filled"
        return it.Ack("accepted", iid)

    def _fill(self, r: dict[str, Any], px: float) -> None:
        doc = r["doc"]
        r.update(state="filled", filled=int(doc["qty"]), px=px, at=iso(self.m.now))
        occ = doc["occ"]
        if doc["kind"] == "entry":
            self.pos[occ] = self.pos.get(occ, 0) + int(doc["qty"])
            r["stop"]["state"] = "resting"
        else:
            self.pos[occ] = max(self.pos.get(occ, 0) - int(doc["qty"]), 0)

    def _cancel_stops(self, occ: str) -> None:
        for r in self.rec.values():
            doc = r["doc"]
            if doc["occ"] != occ:
                continue
            if doc["kind"] == "entry" and r["stop"]["state"] == "resting":
                r["stop"]["state"] = "none"
            if doc["kind"] == "protect" and r["state"] == "working":
                r["state"] = "cancelled"

    def _try_sell(self, r: dict[str, Any]) -> None:
        b = self.m.bid_fn(self.m.now)
        if r["state"] == "working" and b >= float(r["doc"]["order"]["limit_price"]) - 1e-9:
            self._fill(r, b)

    def tick(self) -> None:
        """One step of the broker: resting sells fill when the bid reaches them; a stop when the bid falls to it."""
        b, now = self.m.bid_fn(self.m.now), self.m.now
        for r in list(self.rec.values()):
            doc, kind = r["doc"], r["doc"]["kind"]
            if kind in ("exit", "flatten"):
                self._try_sell(r)
            elif kind == "entry":
                if r["state"] == "working" and now >= r["sent"] + dt.timedelta(seconds=int(doc["order"]["ttl_s"])):
                    r["state"] = "expired"
                s = r["stop"]
                if s["state"] == "resting" and b <= s["price"] + 1e-9 and self.pos.get(doc["occ"], 0) > 0:
                    s.update(state="filled", qty=self.pos[doc["occ"]], px=b, at=iso(now))
                    self.pos[doc["occ"]] = 0
            elif kind == "protect" and r["state"] == "working" and b <= r["price"] + 1e-9:
                if self.pos.get(doc["occ"], 0) > 0:
                    self._fill(r, b)

    # -- what the engine reads: the gateway's reply bodies (docs/gateway-contract.md, execution's engine API), read
    # through the engine's own parsers (intents.parse_status, parse_state), as HttpGateway reads them
    def _leg(self, r: dict[str, Any], kind: str, state: str, qty: int, px: float | None) -> dict[str, Any]:
        broker = {"working": "new", "filled": "filled", "cancelled": "canceled", "expired": "expired"}.get(state, "new")
        return {
            "client_order_id": f"{r['doc']['intent_id']}-{kind[0]}0",
            "broker_order_id": None,
            "kind": kind,
            "state": "sent" if state == "working" else state,
            "broker_status": broker,
            "qty": int(r["doc"]["qty"]),
            "filled_qty": qty,
            "avg_price": px,
        }

    def body(self, intent_id: str) -> dict[str, Any] | None:
        r = self.rec.get(intent_id)
        if r is None:
            return None  # a 404: never "not placed" (C1)
        doc, kind = r["doc"], r["doc"]["kind"]
        out: dict[str, Any] = {"intent_id": intent_id, "kind": kind, "status": "accepted", "codes": []}
        if kind == "entry":
            s = r["stop"]
            legs = [self._leg(r, "entry", r["state"], r["filled"], r["px"])]
            if r["filled"]:
                stop_state = {"resting": "oto_leg", "filled": "filled", "none": "cancelled"}[s["state"]]
                legs.append(
                    self._leg(r, "protect", stop_state, s.get("qty", 0) if s["state"] == "filled" else 0, s.get("px"))
                )
                legs[-1]["state"] = stop_state
            state = (
                ("open" if self.pos.get(doc["occ"], 0) > 0 else "closed")
                if r["filled"]
                else {"working": "entering", "expired": "aborted", "cancelled": "aborted"}[r["state"]]
            )
            return {**out, "state": state, "filled_qty": r["filled"], "avg_entry": r["px"], "legs": legs}
        if kind == "cancel":
            return {**out, "state": "done", "filled_qty": 0, "legs": []}
        leg_kind = "protect" if kind == "protect" else "exit"
        live = r["state"] == "working"
        return {
            **out,
            "state": "working" if live else "done",
            "filled_qty": r["filled"],
            "legs": [self._leg(r, leg_kind, r["state"], r["filled"], r["px"])],
        }

    def status(self, intent_id):
        body = self.body(intent_id)
        if body is None:
            return it.IntentStatus(intent_id, "unknown")
        protected = None
        if body["kind"] == "entry" and body["state"] in ("open", "exiting"):
            protected = any(p.protected and p.intent_id == intent_id for p in self.account().positions)
        return it.parse_status(intent_id, body, protected)

    def resting(self, occ: str) -> bool:
        for r in self.rec.values():
            doc = r["doc"]
            if doc["occ"] == occ and doc["kind"] == "entry" and r["stop"]["state"] == "resting":
                return True
            if doc["occ"] == occ and doc["kind"] == "protect" and r["state"] == "working":
                return True
        return False

    def state_body(self) -> dict[str, Any]:
        mine = [
            {
                "intent_id": self.entry_of(occ),
                "asset_class": "option",
                "symbol": occ[:3],
                "occ": occ,
                "qty": q,
                "protected_at_broker": self.resting(occ),
            }
            for occ, q in self.pos.items()
            if q
        ]
        other = [
            {
                "intent_id": x.intent_id,
                "asset_class": x.asset_class,
                "symbol": x.symbol,
                "occ": x.symbol,
                "qty": x.qty,
                "protected_at_broker": x.protected,
            }
            for x in self.other
        ]
        return {
            "as_of": self.m.now.isoformat(),
            "positions_read_at": self.m.now.isoformat(),
            "engine": "options_clone",
            "armed": self.armed,
            "kill_state": self.kill_state,
            "entries_off_codes": [],
            "ledger_ok": self.ledger_ok,
            "positions": [*mine, *other],
            "reconcile": self.reconcile_body(),
        }

    def reconcile_body(self) -> dict[str, Any]:
        clean = self.ok and not self.unknown
        return {
            "clean": clean,
            "codes": list(self.unknown) or ([] if clean else ["RECONCILE_MISMATCH"]),
            "as_of": self.m.now.isoformat(),
        }

    def account(self):
        if self.account_fn is not None:
            self.account_fn()
        return it.parse_state(self.state_body())

    def entry_of(self, occ: str) -> str:
        return next((i for i, r in self.rec.items() if r["doc"]["kind"] == "entry" and r["doc"]["occ"] == occ), "")

    def reconcile(self):
        if self.account_fn is not None:
            self.account_fn()
        b = self.reconcile_body()
        return it.Reconcile(b["clean"], tuple(b["codes"]), dt.datetime.fromisoformat(b["as_of"]))

    def heartbeat(self):
        return True

    def buys(self) -> list[dict[str, Any]]:
        return [x for x in self.sent if x["kind"] == "entry"]


# ---------------------------------------------------------------- the world
class World:
    """The market, the gateway, the pages and a runner factory over one state folder and one journal."""

    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        self.m = Market()
        self.b = PaperGateway(self.m)
        self.pager = d.Pages()
        self.state = tmp / "state"
        self.jpath = tmp / "journal" / "options_clone.jsonl"
        j = Journal(self.jpath, now=lambda: self.m.now)
        if not j.exists():
            j.init()

    def __getitem__(self, k: str) -> Any:
        return getattr(self, k)

    @property
    def pages(self) -> list[str]:
        return self.pager.keys()

    @property
    def rows(self) -> list[dict[str, Any]]:
        return [x for x in ledger.read(self.jpath) if x.get("event") != "journal_created"]

    def make(self, cfg: dict[str, Any] = CFG, scripted_names: bool = True, **kw: Any) -> Runner:
        m = self.m
        r = Runner(
            DAY,
            cfg,
            LIM,
            m,
            m,
            self.b,
            m.cal,
            lambda: m.now,
            lambda s: None,
            self.pager,
            Journal(self.jpath, now=lambda: m.now),
            self.state,
            desk=kw.pop("desk", DESK),
            steady=lambda: m.now.timestamp(),
            **kw,
        )
        if scripted_names:
            r.prepare = lambda: r.names.update(  # type: ignore[method-assign]
                SPY=Name("SPY", [Mark("PDL", 576.0), Mark("PDH", L), Mark("PWH", NEXT)], m.contracts("SPY", DAY))
            )
        return r

    def decisions(self) -> list[dict[str, Any]]:
        import json

        f = self.state / "decisions" / f"{DAY.isoformat()}.jsonl"
        return [json.loads(x) for x in f.read_text().splitlines()] if f.exists() else []


def run_until(r: Runner, m: Market, b: PaperGateway, end: dt.datetime, step_s: int = 10) -> None:
    while m.now < end:
        m.now += dt.timedelta(seconds=step_s)
        b.tick()
        r.step()


def events(rows: list[dict[str, Any]], name: str) -> list[dict[str, Any]]:
    return [r for r in rows if r["event"] == name]


def entered(w: World) -> tuple[Runner, Any]:
    r = w.make()
    w.m.now = at("09:25")
    assert r.arm()
    run_until(r, w.m, w.b, at("10:26", 10))
    (p,) = r.today()
    assert p.state == "open" and p.setup == "retest" and p.side == "call" and p.symbol == CONTRACT
    return r, p


def daily_rows(last: str) -> list[dict[str, Any]]:
    """Eighty daily bars ending on the session `last`."""
    days, x = [], last
    for _ in range(80):
        days.append(x)
        x = lv.prev_session(x)
    days.reverse()
    return [
        {
            "t": f"{x}T05:00:00Z",
            "o": 570 + i * 0.1,
            "h": 571 + i * 0.1,
            "l": 569 + i * 0.1,
            "c": 570.5 + i * 0.1,
            "v": 1e6,
        }
        for i, x in enumerate(days)
    ]


PREV = lv.prev_session(DAY.isoformat())
