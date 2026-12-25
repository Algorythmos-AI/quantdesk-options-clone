# Ported from trading-lab-research@96b66c09 src/wt/risk/options_guard.py; changes: only the engine's decision-side checks and the loss latches (the paper-lock and broker order checks are the gateway's now), latch files written through os.fsync as before
"""The engine's pre-intent checks and its loss latches (config/risk.yaml, key O).

Every entry intent passes `check_entry` first; a refusal raises EntryRefused and nothing is sent. Limits and latches
never block an exit (an exit intent does not pass here). The gateway applies its own, dollar-denominated limits on
top: this module only keeps the strategy's own counts.

Latches are files, written and fsynced before anything else happens, so a crash can never forget one. One the disk does
not take holds in memory and is written as soon as it can be; only a restart before that forgets it. The day latch
ends with the session; the week latch with the week; the drawdown latch only when the owner removes it.
"""

from __future__ import annotations

import datetime as dt
import json
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

KINDS = ("day", "week", "drawdown")


class EntryRefused(Exception):
    """The engine refused to send an entry. `code` names the check, `detail` holds its numbers for the log."""

    def __init__(self, msg: str, code: str = "other", detail: Mapping[str, Any] | None = None) -> None:
        super().__init__(msg)
        self.code = code
        self.detail = dict(detail or {})


@dataclass(frozen=True)
class Limits:
    max_contracts: int
    max_premium: float
    max_limit_price: float
    max_entries_per_day: int
    max_attempts_per_name: int
    max_orders_per_day: int
    max_open_positions: int
    day_loss_latch: float
    week_loss_latch: float
    drawdown_latch: float

    @classmethod
    def from_risk(cls, risk: Mapping[str, Any]) -> Limits:
        o = risk["O"]
        return cls(
            int(o["max_contracts"]),
            float(o["max_premium"]),
            float(o["max_limit_price"]),
            int(o["max_entries_per_day"]),
            int(o["max_attempts_per_name"]),
            int(o["max_orders_per_day"]),
            int(o["max_open_positions"]),
            float(o["day_loss_latch"]),
            float(o["week_loss_latch"]),
            float(o["drawdown_latch"]),
        )


@dataclass
class Context:
    """What the check needs to know at the moment of an entry, gathered by the runner."""

    now: dt.datetime
    names_today: set[str]
    entries_today: int = 0
    attempts: dict[str, int] = field(default_factory=dict)  # filled entries per underlying today
    orders_today: int = 0
    open_positions: int = 0
    unknown_outstanding: bool = False  # an intent whose outcome is not yet known
    entering: set[str] = field(default_factory=set)  # the trades that is said of, when the runner named them
    account_holds: set[str] = field(default_factory=set)  # every option symbol the account holds
    entries_off_file: bool = False
    latched: str | None = None
    entries_off: str | None = None  # any other reason the runner closed entries
    market_open: bool = True
    last_entry: dt.datetime | None = None


def check_entry(qty: int, limit_price: float, ctx: Context, lim: Limits, symbol: str, root: str) -> None:
    """Refuse an entry of `qty` at `limit_price` for contract `symbol` of `root`, with the reason, or return."""
    if qty < 1 or qty > lim.max_contracts:
        raise EntryRefused(f"quantity {qty}", "quantity", {"qty": qty, "max": lim.max_contracts})
    if ctx.orders_today >= lim.max_orders_per_day:
        raise EntryRefused("order cap", "max-orders", {"orders": ctx.orders_today, "max": lim.max_orders_per_day})
    if limit_price > lim.max_limit_price or limit_price * 100 * qty > lim.max_premium:
        raise EntryRefused(
            "limit over cap",
            "limit-over-cap",
            {"limit": limit_price, "max": lim.max_limit_price, "max_premium": lim.max_premium},
        )
    for why, code in (
        (("entries-off file" if ctx.entries_off_file else None), "entries-off-file"),
        (ctx.latched and f"latched: {ctx.latched}", "latch"),
        (ctx.entries_off, "entries-off"),
        ((None if ctx.market_open else "the market is closed"), "market-closed"),
        (("an intent's outcome is still unknown" if ctx.unknown_outstanding else None), "outcome-unknown"),
    ):
        if why:
            raise EntryRefused(why, code)
    if ctx.last_entry is not None and ctx.now > ctx.last_entry:
        raise EntryRefused("past the last entry time", "past-last-entry")
    if root not in ctx.names_today:
        raise EntryRefused(f"{root} is not one of today's names", "not-todays-name")
    if symbol in ctx.account_holds:
        raise EntryRefused("the account already holds the contract", "already-held")
    if ctx.open_positions >= lim.max_open_positions:
        raise EntryRefused(
            "a position is already open", "open-position", {"open": ctx.open_positions, "max": lim.max_open_positions}
        )
    if ctx.entries_today >= lim.max_entries_per_day:
        raise EntryRefused("entries cap", "max-entries", {"entries": ctx.entries_today, "max": lim.max_entries_per_day})
    if ctx.attempts.get(root, 0) >= lim.max_attempts_per_name:
        raise EntryRefused(
            "attempts cap",
            "max-attempts",
            {"attempts": ctx.attempts.get(root, 0), "max": lim.max_attempts_per_name},
        )


def week_key(d: dt.date) -> str:
    y, w, _ = d.isocalendar()
    return f"{y}-W{w:02d}"


class Latches:
    """The three loss latches as files under `root`. Writing is durable before it returns."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.owed: dict[str, tuple[str, str, dt.datetime]] = {}  # reached and not on disk yet: key, reason, time
        self.unsaved: OSError | None = None  # why the last `save` left one owed

    def _path(self, kind: str) -> Path:
        if kind not in KINDS:
            raise ValueError(kind)
        return self.root / kind

    def trip(self, kind: str, key: str, reason: str, at: dt.datetime) -> None:
        p = self._path(kind)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(f".{p.name}.tmp")
        with tmp.open("w") as fh:
            fh.write(json.dumps({"key": key, "reason": reason, "at": at.isoformat()}))
            fh.flush()
            os.fsync(fh.fileno())
        tmp.replace(p)
        dfd = os.open(p.parent, os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)

    def reach(self, kind: str, key: str, reason: str, at: dt.datetime) -> None:
        """A limit was reached: the latch is in force from here on, whether or not the disk takes it."""
        self.owed.setdefault(kind, (key, reason, at))  # the first time it was reached stands
        self.save()

    def save(self) -> None:
        """Write every latch still owed, as of the time it was reached. Never raises for the disk: see `unsaved`."""
        self.unsaved = None
        for kind, what in list(self.owed.items()):
            try:
                self.trip(kind, *what)
            except OSError as e:
                self.unsaved = e
            else:
                del self.owed[kind]

    def active(self, day: dt.date) -> str | None:
        """The latch in force on `day`, or None. A latch file that cannot be read counts as in force."""
        for kind in ("drawdown", "week", "day"):
            p = self._path(kind)
            if kind in self.owed:
                key = self.owed[kind][0]
            elif not p.exists():
                continue
            else:
                try:
                    key = str(json.loads(p.read_text())["key"])
                except (OSError, ValueError, KeyError, TypeError):
                    return f"{kind} (unreadable latch file)"
            if (
                kind == "drawdown"
                or (kind == "week" and key == week_key(day))
                or (kind == "day" and key == day.isoformat())
            ):
                return kind
        return None

    def check(
        self, day: dt.date, now: dt.datetime, lim: Limits, day_pnl: float, week_pnl: float, from_peak: float
    ) -> str | None:
        """Trip whichever latch the numbers reach (losses are negative) and return the one in force."""
        if from_peak <= -lim.drawdown_latch and self.active(day) != "drawdown":
            self.reach("drawdown", "since " + day.isoformat(), f"{from_peak:.2f} from the high-water mark", now)
        if week_pnl <= -lim.week_loss_latch and self.active(day) not in ("drawdown", "week"):
            self.reach("week", week_key(day), f"week {week_pnl:.2f}", now)
        if day_pnl <= -lim.day_loss_latch and self.active(day) is None:
            self.reach("day", day.isoformat(), f"day {day_pnl:.2f}", now)
        return self.active(day)
