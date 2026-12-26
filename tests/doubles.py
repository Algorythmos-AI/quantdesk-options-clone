"""Test doubles: they exist only under tests/ and are never in the image."""

from __future__ import annotations

import datetime as dt
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from quantdesk_core.alerts import PageLostError
from quantdesk_core.clock import ET, Calendar

from quantdesk_options_clone import intents as it
from quantdesk_options_clone.halt import HaltState
from quantdesk_options_clone.marketdata import BarsQuality, DataError, LastLook

DAY = dt.date(2026, 12, 2)  # a Wednesday, a regular session
NY = dt.timezone(dt.timedelta(hours=-5))


def calendar(day: dt.date = DAY, half: dt.date | None = None) -> Calendar:
    rows = []
    d = day - dt.timedelta(days=20)
    while d <= day + dt.timedelta(days=20):
        if d.weekday() < 5 and d.isoformat() not in ("2026-11-26", "2026-12-25"):
            close = "13:00" if (d.isoformat() == "2026-11-27" or d == half) else "16:00"
            rows.append({"date": d.isoformat(), "open": "09:30", "close": close})
        d += dt.timedelta(days=1)
    return Calendar(rows, day - dt.timedelta(days=30), day + dt.timedelta(days=30))


@dataclass
class FakeGateway:
    """Records intents; answers statuses and the account from what a test sets."""

    sent: list[dict[str, Any]] = field(default_factory=list)
    statuses: dict[str, it.IntentStatus] = field(default_factory=dict)
    positions: list[it.HeldPosition] = field(default_factory=list)
    unknown: list[str] = field(default_factory=list)
    armed: bool = True
    ok: bool = True
    ledger_ok: bool = True
    refuse: str = ""
    kill_state: int = 0
    entries_off_codes: tuple[str, ...] = ()
    lose_sends: bool = False
    account_down: bool = False
    now: dt.datetime = field(default_factory=lambda: dt.datetime(2026, 12, 2, 15, 0, tzinfo=dt.UTC))

    def submit(self, intent: Mapping[str, Any]) -> it.Ack:
        self.sent.append(dict(intent))
        if self.lose_sends:
            raise it.GatewayUnknown("lost")
        if self.refuse:
            return it.Ack("refused", str(intent["intent_id"]), self.refuse, (self.refuse,))
        return it.Ack("accepted", str(intent["intent_id"]))

    def status(self, intent_id: str) -> it.IntentStatus:
        return self.statuses.get(intent_id, it.IntentStatus(intent_id, "unknown"))

    def account(self) -> it.AccountView:
        if self.account_down:
            raise it.GatewayError("down")
        return it.AccountView(
            self.now,
            self.armed,
            self.ok,
            self.ledger_ok,
            tuple(self.positions),
            tuple(self.unknown),
            self.kill_state,
            self.entries_off_codes,
            positions_read_at=self.now,
        )

    def reconcile(self) -> it.Reconcile:
        if self.account_down:
            raise it.GatewayError("down")
        return it.Reconcile(self.ok, () if self.ok else ("RECONCILE_MISMATCH",), self.now)

    def heartbeat(self) -> bool:
        return True

    def kinds(self) -> list[str]:
        return [str(d["kind"]) for d in self.sent]


@dataclass
class FakeData:
    minutes_rows: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    daily_rows: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    snapshots: dict[str, Any] = field(default_factory=dict)
    quote_snaps: dict[str, Any] = field(default_factory=dict)
    oi: dict[str, float] = field(default_factory=dict)
    halts: dict[str, HaltState] = field(default_factory=dict)
    cal: Calendar = field(default_factory=calendar)
    broker_time: dt.datetime = field(default_factory=lambda: dt.datetime(2026, 12, 2, 15, 0, tzinfo=dt.UTC))
    down: bool = False
    halt_down: bool = False
    usable_flag: bool = True
    bars_codes: dict[str, list[str]] = field(
        default_factory=dict
    )  # symbol -> quality codes market-data puts on its bars
    bars_unnamed: set[str] = field(default_factory=set)  # symbols the quality block leaves out
    bars_notes: list[str] = field(default_factory=list)
    daily_codes: dict[str, list[str]] = field(default_factory=dict)
    pre_codes: dict[str, list[str]] = field(default_factory=dict)  # codes on minute reads that end by the open

    def minutes(self, symbols: Sequence[str], start: dt.datetime, end: dt.datetime) -> dict[str, list[dict[str, Any]]]:
        if self.down:
            raise DataError("down")
        return {s: self.minutes_rows.get(s, []) for s in symbols}

    def minutes_checked(
        self, symbols: Sequence[str], start: dt.datetime, end: dt.datetime
    ) -> tuple[dict[str, list[dict[str, Any]]], BarsQuality]:
        rows = self.minutes(symbols, start, end)
        source = self.pre_codes if start.astimezone(ET).hour < 9 else self.bars_codes  # the 04:00 read or the session's
        codes = {s: tuple(source.get(s, ())) for s in symbols}
        ok = {s: not codes[s] and s not in self.bars_unnamed for s in symbols}
        return rows, BarsQuality(ok, codes, tuple(self.bars_notes))

    def daily_checked(
        self, symbols: Sequence[str], start: dt.datetime, end: dt.datetime
    ) -> tuple[dict[str, list[dict[str, Any]]], BarsQuality]:
        rows = self.daily(symbols, start, end)
        codes = {s: tuple(self.daily_codes.get(s, ())) for s in symbols}
        return rows, BarsQuality({s: not codes[s] for s in symbols}, codes)

    def daily(self, symbols: Sequence[str], start: dt.datetime, end: dt.datetime) -> dict[str, list[dict[str, Any]]]:
        if self.down:
            raise DataError("down")
        return {s: self.daily_rows.get(s, []) for s in symbols}

    def chain(self, root: str, expiry: dt.date) -> dict[str, Any]:
        return dict(self.snapshots)

    def quotes(self, symbols: Sequence[str]) -> dict[str, Any]:
        return {s: self.quote_snaps[s] for s in symbols if s in self.quote_snaps}

    def contracts(self, root: str, expiry: dt.date, last: dt.date | None = None) -> dict[str, float]:
        return dict(self.oi)

    def halt(self, symbol: str) -> HaltState:
        if self.halt_down:
            raise DataError("down")
        return self.halts.get(symbol, HaltState(False))

    def usable(self, occ: str) -> bool:
        return self.usable_flag

    def last_look(self, occ: str) -> LastLook:
        return LastLook(self.usable_flag)

    def calendar(self) -> tuple[Calendar, dt.datetime]:
        return self.cal, self.broker_time


@dataclass
class FakeApi:
    focus_doc: Mapping[str, Any] | None = None
    edition_name: str | None = None

    def focus(self) -> tuple[Mapping[str, Any] | None, str | None]:
        return self.focus_doc, self.edition_name

    def edition(self, session: dt.date, kind: str = "options") -> Mapping[str, Any] | None:
        return None


class Pages:
    """Core's Pager as the runner sees it: `fire` queues, `check` re-raises a lost priority-5 page once (set `lost`)."""

    def __init__(self) -> None:
        self.fired: list[tuple[str, str]] = []
        self.texts: list[tuple[str, str, str, int]] = []  # every page as fired: key, title, message, priority
        self.lost = False
        self.dropped = 0  # core's count of pages a full queue dropped
        self.full = False  # the queue is full: the next pages are dropped

    def fire(self, key: str, title: str, msg: str, prio: int = 4) -> None:
        if self.full:
            self.dropped += 1
            return
        self.fired.append((key, title))
        self.texts.append((key, title, msg, prio))

    def check(self) -> None:
        if self.lost:
            self.lost = False
            raise PageLostError()

    def keys(self) -> list[str]:
        """The keys as `options-clone:<name>`, without a trailing session date."""
        out = []
        for k, _ in self.fired:
            if k[-10:-6].isdigit() and k[-3] == "-" and k[-11] in ":-":
                k = k[:-11]
            out.append(k.replace("options-clone-", "options-clone:", 1))
        return out


def snapshot(bid: float, ask: float, at: dt.datetime, delta: float = 0.5, vol: float = 9000) -> dict[str, Any]:
    return {
        "latestQuote": {"bp": bid, "ap": ask, "t": at.astimezone(dt.UTC).isoformat()},
        "greeks": {"delta": delta},
        "impliedVolatility": 0.3,
        "dailyBar": {"v": vol},
        "usable": True,
    }


def tmp_state(tmp_path: Path) -> Path:
    return tmp_path / "state"
