# Ported from trading-lab-research@f1fb813e src/wt/oms/options.py; changes: the plan record, its store and the booking only; every broker call is gone (the plan now follows intents, see intent_book.py); the plan keeps how many of its intents were refused before sending (held_back)
"""One plan per trade: the engine's own record of a trade, saved before an intent is sent and after every change, so a
restart resumes from what was last true and never sends a different intent for the same decision.

The clone's position is the sum of its own fills as the gateway reports them, never the account's row, so a lot the
engine did not open is never managed (unknown positions are the gateway's to refuse, and the engine's to page).
"""

from __future__ import annotations

import datetime as dt
import json
import math
import os
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from types import UnionType
from typing import Any, get_args, get_origin, get_type_hints

from quantdesk_core import ids

from quantdesk_options_clone import chain

ACTIVE = ("entering", "open", "exiting")
DONE = ("closed", "cancelled", "rejected", "unresolved")


@dataclass
class OptionPlan:
    trade_id: str  # <date>-O-<n>
    date: str
    root: str
    symbol: str  # the OCC contract
    side: str  # call | put
    setup: str
    level: str
    level_price: float
    invalidation: float  # the stock price whose 2-minute close ends the trade
    next_level: float | None
    limit: float  # the entry limit, per share
    quoted_ask: float | None
    quote_age_s: float | None
    signal_bar: str  # HH:MM, the bar that completed the setup
    state: str = "new"  # new | entering | open | exiting | closed | cancelled | rejected | unresolved
    seq: int = 0  # every new intent the trade posted
    held_back: int = 0  # of those, the ones refused before any order left: not counted toward the day's orders
    entry_id: str = ""  # the entry intent's id
    entry_sent_at: str = ""
    stop_price: float = 0.0  # the resting stop that rides on the entry intent
    fill: float | None = None
    filled_at: str = ""
    own_qty: int = 0  # the engine's lots, from its own fills as the gateway reports them
    protect_id: str = ""  # the latest protect intent, "" while the entry's own stop stands
    protect_sent: int = 0  # protect intents sent for a stop that was missing
    protect_sent_at: str = ""
    protect_acked: bool = False  # the gateway answered that it took the latest protect intent
    protect_deferred: bool = False  # the gateway deferred a stop move: it is remembered there and never re-posted
    unprotected_since: str = ""  # when the stop was first found missing; cleared once one rests again
    exit_credited_id: str = ""  # the exit whose fills have been taken off own_qty, and how much
    exit_credited_qty: int = 0
    exit_pending_codes: list[str] = field(
        default_factory=list
    )  # codes of re-posts refused before the gateway recorded them
    exit_ids: list[str] = field(default_factory=list)
    exit_unsent: list[str] = field(default_factory=list)  # of those, the held ones a forced close took the place of
    exit_credits: dict[str, int] = field(default_factory=dict)  # what each exit's fills have taken off own_qty
    # exits of a plan an earlier version saved, which kept what it had credited for the last one only: never read again
    exit_settled: list[str] = field(default_factory=list)
    exit_sent_at: str = ""  # when the last new exit was made: what its resend and its stuck page count from
    exit_posted_at: str = ""  # when the last post of an exit began, then ended: a re-post counts, answered or lost
    exit_fill: float | None = None
    exit_at: str = ""
    exit_reason: str = ""
    best_bid: float | None = None  # the highest bid seen in the trade (favourable excursion)
    worst_bid: float | None = None
    breakeven: bool = False
    sent_docs: dict[str, dict[str, Any]] = field(
        default_factory=dict
    )  # every intent sent, kept to re-post it unchanged
    notes: list[list[Any]] = field(default_factory=list)
    recorded: bool = False  # booked into the journal (trade_closed), exactly once

    @property
    def active(self) -> bool:
        return self.state in ACTIVE

    def pnl(self, fee_each_way: float) -> float | None:
        """Dollars, after fees, from the fills. None until both fills exist."""
        if self.fill is None or self.exit_fill is None:
            return None
        return round((self.exit_fill - self.fill) * 100 - 2 * fee_each_way, 2)

    def return_on_premium(self, fee_each_way: float) -> float | None:
        p = self.pnl(fee_each_way)
        return None if p is None or not self.fill else round(p / (self.fill * 100 + fee_each_way), 4)


def _is(v: Any, t: Any) -> bool:
    """Whether a value read from JSON is of a field's own type. A whole number is a price too, and `true` is no number."""
    if isinstance(t, UnionType):
        return any(_is(v, x) for x in get_args(t))
    if get_origin(t) is list:
        return isinstance(v, list) and all(_is(x, get_args(t)[0]) for x in v)
    if get_origin(t) is dict:
        return isinstance(v, dict) and all(_is(x, get_args(t)[1]) for x in v.values())
    if t is Any:
        return True
    if t is float:
        return isinstance(v, int | float) and not isinstance(v, bool) and math.isfinite(float(v))
    if t is int:
        return isinstance(v, int) and not isinstance(v, bool) and 0 <= v < 1_000_000  # each is a count
    return isinstance(v, t)


def _check(p: OptionPlan) -> None:
    """ValueError (OverflowError for a number too large) unless every field holds a value the engine could have written: one
    that does not would fail far from here, in work done for every trade at once."""
    for name, t in get_type_hints(OptionPlan).items():
        if not _is(getattr(p, name), t):
            raise ValueError(f"{name} is not of its type")
    dt.date.fromisoformat(p.date)
    dt.time.fromisoformat(p.signal_bar)
    times = [p.entry_sent_at, p.filled_at, p.protect_sent_at, p.unprotected_since]
    times += [p.exit_sent_at, p.exit_posted_at, p.exit_at]
    for n in p.notes:
        if len(n) < 2 or not isinstance(n[0], str) or not n[0]:
            raise ValueError("a note has no time")
        times.append(n[0])
    if any(x and dt.datetime.fromisoformat(x).utcoffset() is None for x in times):
        raise ValueError("a time without an offset")
    if p.state not in ("new", *ACTIVE, *DONE) or chain.parse_occ(p.symbol) is None:
        raise ValueError("not a plan")
    if p.entry_id:
        try:
            ids.parse_intent_id(p.entry_id)
        except ids.IdError as e:
            raise ValueError("an id that is not one") from e


class PlanStore:
    """One JSON file per trade under `root`, written atomically and fsynced."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.damaged: list[str] = []  # the files the last `load_all` could not read as a plan

    def path(self, trade_id: str) -> Path:
        return self.root / f"plan_{trade_id}.json"

    def save(self, p: OptionPlan) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        dst = self.path(p.trade_id)
        tmp = dst.with_name(f".{dst.name}.tmp")
        with tmp.open("w") as fh:
            fh.write(json.dumps(asdict(p), indent=1, default=str))
            fh.flush()
            os.fsync(fh.fileno())
        tmp.replace(dst)

    def load_all(self) -> list[OptionPlan]:
        """Every plan on disk that can be read, oldest first. A file that cannot is named in `damaged` and left as it is: it
        takes no other plan with it, and the runner, which must not guess what was in it, makes no new entry."""
        self.damaged = []
        out = []
        for f in sorted(self.root.glob("plan_*.json")) if self.root.exists() else []:
            try:
                p = self._load(f)
            except (
                OSError,
                ValueError,
                TypeError,
                OverflowError,
                RecursionError,
            ):  # RecursionError: nested too deeply to decode
                self.damaged.append(f.name)
                continue
            out.append(p)
        return out

    def _load(self, f: Path) -> OptionPlan:
        raw = json.loads(f.read_text())
        if not isinstance(raw, dict):
            raise ValueError("not a plan")
        known = {x.name for x in fields(OptionPlan)}
        p = OptionPlan(**{k: v for k, v in raw.items() if k in known})
        _check(p)
        if self.path(p.trade_id).name != f.name:  # it would be saved over another trade's file
            raise ValueError("not a plan")
        if "exit_credits" not in raw:
            if p.exit_credited_id:
                p.exit_credits = {p.exit_credited_id: p.exit_credited_qty}
            p.exit_settled = [x for x in p.exit_ids[:-1] if x not in p.exit_credits]
        return p


def trade_row(p: OptionPlan, fee_each_way: float) -> dict[str, Any]:
    """A finished trade as the journal books it."""
    return {
        "trade_id": p.trade_id,
        "setup": p.setup,
        "root": p.root,
        "side": p.side,
        "symbol": p.symbol,
        "state": p.state,
        "fill": p.fill,
        "exit_fill": p.exit_fill,
        "exit_reason": p.exit_reason,
        "pnl": p.pnl(fee_each_way),
        "rop": p.return_on_premium(fee_each_way),
        "best_bid": p.best_bid,
        "worst_bid": p.worst_bid,
        "counts": p.state == "closed",
    }


def book(p: OptionPlan, journaled: set[str], write: Callable[..., bool], fee_each_way: float) -> bool:
    """Journal a finished trade exactly once. True once it is on the journal."""
    if p.trade_id in journaled or p.state in ("cancelled", "rejected"):
        return True  # booked already, or never a trade (no fill)
    if p.state not in DONE:
        return False
    ok = write("trade_closed", **trade_row(p, fee_each_way))
    if ok:
        journaled.add(p.trade_id)
    return ok
