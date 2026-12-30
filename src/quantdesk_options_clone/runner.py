# Ported from trading-lab-research@0ffb8d28 src/wt/live/runner_o.py; changes: decision logic moved to decide.py, every broker call is an intent (intent_book.py), data from market-data, focus and edition from quantdesk-api, the flat check reads the gateway's reconcile answer, the kill-file reads become a local entries_off file, the chain-broken flag reads core's ledger verification, blocking quote age, halt and shock pauses, clock skew and expiry-day rules enforced, research arms and dashboard publishing not ported; the day's order count leaves out intents refused before sending; a restart reuses the session's saved names (no top-up) and rebuilds loss cooldowns; the exit bid ages only a price and takes the lower of bid and mark, a future-dated bid not counted; a restart re-sends today's entry and exit pages it never raised, problem page keys are dated and exit-failed is per trade, entry and exit pages say when (HH:MM ET); page keys joined with -, raised before their journal row; names.expiry has no default and a third word, after_last_day (no contract on its last trading day, a page on a day without a purchase); the flat check also runs once at the end of a session that did not reach it, and then sends nothing
"""The options clone's session loop: one same-day or nearest-expiry call or put at a time, by the registered rules.

One session, from arm (09:25 New York) to the close. Every 10 seconds it reads the account from the gateway, the stock bars
and the quotes of what it holds; it manages an open trade first and looks for an entry only on a 2-minute bar that has
just finished. Its own checks run while it trades: a failed check narrows what it may do (no new entries, exits only,
flatten) and pages, and never waits for an answer. It places no order: it posts intents (`intents.py`), and the gateway
alone decides whether and how they reach the broker.

Records: the hash-chained journal `<data>/journal/options_clone.jsonl` (arm, intents, fills, exits, trades, latches,
feed checks, pages) and one decision line per name per finished bar in `<state>/decisions/<date>.jsonl`.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import json
import os
import statistics
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

from quantdesk_core import sanitise as pg
from quantdesk_core.alerts import PageLostError
from quantdesk_core.clock import Calendar, CalendarError, ClockError, SkewMonitor, is_expiry_day, last_trading_day

from quantdesk_options_clone import chain, clone_names, decide, regime, session, setups
from quantdesk_options_clone import levels as lv
from quantdesk_options_clone.apiclient import Api
from quantdesk_options_clone.halt import HaltState
from quantdesk_options_clone.intent_book import DEADLINE_PASSED, IntentBook
from quantdesk_options_clone.intents import AccountView, Gateway, GatewayError
from quantdesk_options_clone.intraday import daily_raw
from quantdesk_options_clone.journal import Journal
from quantdesk_options_clone.limits import KINDS as LATCH_KINDS
from quantdesk_options_clone.limits import Context, Latches, Limits, week_key
from quantdesk_options_clone.marketdata import BarsQuality, DataError, MarketData, look_miss
from quantdesk_options_clone.plan import OptionPlan, PlanStore, book
from quantdesk_options_clone.regime import NEW_YORK

SIDES: Final = ("call", "put")  # what a page may say about a position
FEED_UNFIT: Final = ("quote age", "entry slippage")
ARM_AT: Final = dt.time(9, 25)
AFTER_LAST_DAY: Final = "after_last_day"
EXPIRY_POLICIES: Final = ("same_day", "nearest", AFTER_LAST_DAY)
NO_NAME: Final = "no name to trade"
NO_PURCHASE: Final = "Options clone: no purchase today"
# The refusals of an entry that are about its price: this engine's own cap, and the order service's two sizes
TOO_DEAR: Final = ("limit-over-cap", "SIZE_ZERO", "CONCENTRATION")
LAST_MINUTE_GRACE: Final = decide.LAST_MINUTE_GRACE
# The consolidated tape is the clone's only stock feed (market-data names it). The pre-market high and low are those of
# 04:00 to 09:30 New York; the clone arms before 09:30, so it reads the range once more after the open, no sooner than it
# would read any minute bar (3 s, or `feeds.bar_settle_s` when that is longer), and that read is final for the day.
PREMARKET_FINAL_AFTER_S: Final = 3.0
PREMARKET_MARKS: Final = ("PMKH", "PMKL")
LEVELS_BARS_QUALITY: Final = "levels_bars_quality"  # QD-DEC-0001 decision change
NAME_SOURCES: Final = ("focus", "focus+top-up", "fallback", "fallback+top-up")  # what `prepare` may save as source
# A gateway or levels failure at arm is tried again this often until this long before `day.first_entry`, then paged.
ARM_RETRY_EVERY: Final = dt.timedelta(seconds=60)
ARM_RETRY_STOP_BEFORE: Final = dt.timedelta(minutes=2)
# The flat check: how old the gateway's broker positions read may be when it answers. It polls the broker every 2 s
# (execution's `POLL_STREAM_UP_S` and `POLL_STREAM_DOWN_S`) and calls its own view stale after 10 s (`STALE_VIEW_S`).
POSITIONS_READ_MAX_S: Final = 10.0
FLAT_WAIT: Final = dt.timedelta(seconds=60)  # how long the flat check asks again while an old read is all that is wrong
EXIT_STUCK_S: Final = 300.0  # an exit that has not filled after this long is paged, never replaced while it works
SKEW_EVERY: Final = dt.timedelta(seconds=30)
EXIT_REASONS_DEFERRED_BY_HALT: Final = frozenset(
    {"blind", "premium", "breakeven", "time", "chart", "next-level", "target", "stock-feed-stalled"}
)


def ny(t: dt.datetime) -> dt.datetime:
    return t.astimezone(NEW_YORK)


KEY_PREFIX: Final = "options-clone-"  # every page key; `-` throughout, see `Runner.fire`


def trade_key(trade_id: str) -> str:
    """A trade id as a page key carries it, `<date>-trade-<n>`: core's scrubber reads the `O` of `<date>-O-<n>` as a
    symbol. Unique per trade, so per day."""
    day, sep, n = trade_id.rpartition("-O-")
    return f"{day}-trade-{n}" if sep else trade_id


def trade_number(p: OptionPlan) -> int | None:
    """The `n` of `<date>-O-<n>`, for a page that names the trade in its text."""
    n = p.trade_id.rpartition("-O-")[2]
    return int(n) if n.isdecimal() else None


LATE: Final = " Sent late, after a restart."  # a caught-up page says so: its time is the event's, not the page's


def when(at: object) -> str:
    """` at HH:MM ET` for an aware time or an ISO-8601 string with an offset, read in New York; "" for anything else
    (no zone, unreadable). Never raises: it is on the fill path."""
    try:
        t = dt.datetime.fromisoformat(at) if isinstance(at, str) else at
        if not isinstance(t, dt.datetime) or t.tzinfo is None:
            return ""
        return f" at {pg.hhmm(t.astimezone(NEW_YORK))} ET"
    except (ValueError, TypeError, OverflowError):
        return ""


@dataclass
class Name:
    root: str
    marks: list[setups.Mark]
    oi: dict[str, float]  # open interest of the contracts of `expiry`
    expiry: dt.date | None = None  # the expiry it trades today; None: the session's
    last_bar: str = ""  # the end (HH:MM) of the last finished bar looked at
    last_close: float | None = None  # that bar's close when it was looked at (a later change is logged)
    revised: str = ""  # the end (HH:MM) of the last bar whose close was logged as revised
    cooldown_until: dt.datetime | None = None


@dataclass
class Runner:
    day: dt.date
    cfg: Mapping[str, Any]
    lim: Limits
    data: MarketData
    api: Api
    gateway: Gateway
    calendar: Calendar
    now: Callable[[], dt.datetime]
    sleep: Callable[[float], None]
    pager: Any
    journal: Journal
    state: Path
    desk: Sequence[str] = ()
    macro: Sequence[Mapping[str, Any]] = ()
    earnings: Sequence[Mapping[str, Any]] = ()
    event_files_ok: bool = True
    exits_only: str | None = None
    hc: Any = None
    names: dict[str, Name] = field(default_factory=dict)
    plans: list[OptionPlan] = field(default_factory=list)
    journaled: set[str] = field(default_factory=set)
    account_holds: set[str] = field(default_factory=set)
    off: dict[str, str] = field(default_factory=dict)  # why entries are off for the rest of the session
    quote_ages: list[tuple[dt.datetime, float]] = field(default_factory=list)
    mark_seen: dict[str, tuple[float, dt.datetime]] = field(default_factory=dict)
    mark_trade: dict[str, str] = field(default_factory=dict)  # the trade `mark_seen` was read for, by symbol
    gateway_faults: int = 0
    gateway_down_since: dt.datetime | None = None
    last_bid: dict[str, float] = field(default_factory=dict)
    last_ref: dict[str, float] = field(default_factory=dict)
    paged_exit: set[str] = field(default_factory=set)
    paged_by_hand: set[str] = field(default_factory=set)
    cooled: set[str] = field(default_factory=set)  # closed trades whose loss was looked at for the name's cooldown
    unsaved: set[str] = field(default_factory=set)  # trades whose last save failed (`IntentBook.try_save`, `settle`)
    verified: bool = False
    steady: Callable[[], float] = time.monotonic  # seconds that passed: no setting of the wall clock moves it
    flat_wait_ends: float | None = None  # on `steady`: until when the flat check asks again when it met an old read
    flat: bool | None = None  # what the flat check read; None until one has completed
    sending: str = ""
    paged_critical: bool = False
    short_since: dict[str, float] = field(default_factory=dict)  # trades on one short list, and since when (`steady`)
    short: dict[str, list[dt.datetime]] = field(
        default_factory=dict
    )  # by trade (`ask_account`): its short reads' times
    sure: bool = False  # the last flat check read a clean verdict, and it and the list of positions were proven recent
    names_source: str | None = None
    arm_failed: dict[str, Exception] = field(default_factory=dict)
    arm_tries: int = 0
    next_arm_try: dt.datetime | None = None
    arm_gave_up: bool = False
    pm_final: bool = False
    pm_paged: bool = False
    bars_quality_seen: tuple[str, tuple[str, ...]] = ("{}", ())
    acct: AccountView | None = None
    halts: dict[str, HaltState | None] = field(default_factory=dict)
    transient_off: dict[str, str] = field(default_factory=dict)
    last_skew_at: dt.datetime | None = None
    exit_held: set[str] = field(default_factory=set)
    raised: set[str] = field(default_factory=set)  # entry and exit page keys raised (journal `page` rows)

    def __post_init__(self) -> None:
        self.session = self.day.isoformat()
        cal_day = self.calendar.session_for(self.day)  # CalendarError outside the covered range (M4): no guess
        self.cal_day = cal_day
        half = None if cal_day is None else cal_day.half_day
        self.ck = session.clock(self.session, self.cfg["day"], half)
        self.store = PlanStore(self.state / "plans")
        self.latches = Latches(self.state / "latches")
        self.fee = float(self.cfg["costs"]["fee_per_contract_each_way"])
        self.book = IntentBook(self.gateway, self.store, self.lim, self.context, self.now, self.cfg, self.day)
        self.book.held = self.held_qty
        self.book.unsaved = self.unsaved
        self.book.short_twice = self.short_twice
        self.book.refused_now = self.entry_refused_now
        self.book.on_last_day = self.on_last_day
        self.policy = str(self.cfg["names"]["expiry"])
        if self.policy not in EXPIRY_POLICIES:
            raise ValueError(f"names.expiry: {self.policy!r} is not one of {EXPIRY_POLICIES}")
        self.skew = SkewMonitor(max_s=float(self.cfg["feeds"]["max_skew_s"]), max_age_s=SKEW_EVERY.total_seconds() * 4)
        self.write = self.journal.write

    # ---- helpers -----------------------------------------------------------------------------
    def today(self) -> list[OptionPlan]:
        return [p for p in self.plans if p.date == self.session]

    def fire(self, key: str, title: str, msg: str, prio: int = 4) -> None:
        """A problem page under a key that carries the New York date, so a key is never shared between days (nothing
        here resolves a key; core latches it per 30-minute window). The callers page once per session. The date is
        joined with `-`: core's scrubber, which the api runs on every key before its once-per-day rule, replaces a word
        stuck to a `:`, and `latched-day:` and `latched-week:` came out the same."""
        self.raw_fire(f"{KEY_PREFIX}{key}-{self.session}", title, msg, prio)

    def raw_fire(self, key: str, title: str, msg: str, prio: int = 4) -> bool:
        """A page under its own key (a per-trade key carries the date in the trade), lost-page aware. True when the
        pager took it: core's Pager counts a page its full queue dropped in `dropped`. Taken means queued, not
        delivered."""
        before = getattr(self.pager, "dropped", 0)
        try:
            self.pager.fire(key, title, msg, prio)
        except PageLostError:  # an earlier priority-5 page was lost; this one was queued before the check
            self.pages_lost()
        return getattr(self.pager, "dropped", 0) == before

    def check_pages(self) -> None:
        """Core's pager contract: a priority-5 page it could neither deliver nor spool is re-raised by `check()`, and the
        loop must fail closed (entries off for the day, exits still managed). Doubles without `check` are left alone.

        Authority: QD-DEC-0004 (`page_lost_fail_closed`, ACCEPTED 2026-12-20). With core 0.3.1 a
        priority-5 page the api's relay answers 503 `PAGE_LOST` (the api could neither send nor spool it) is lost too,
        and so is one sent on no channel within 60 s; both turn entries off here."""
        check = getattr(self.pager, "check", None)
        if check is None:
            return
        try:
            check()
        except PageLostError:
            self.pages_lost()

    def pages_lost(self) -> None:
        if "pages-lost" not in self.off:
            self.off["pages-lost"] = "a critical page was lost"
            self.write("page_lost")

    def page(self, key: str, title: str, msg: str, prio: int = 4) -> None:
        self.fire(key, title, msg, prio)
        self.write("page", key=key, title=title)

    def trade_page(self, kind: str, p: OptionPlan, title: str, msg: str, prio: int, late: bool = False) -> None:
        """A trade's page, at most once per process: raised first, then its journal `page` row (what `catch_up_pages`
        reads), so a stop between the two leaves no row and the page goes again, late, under the same key, which the
        api's once-per-day rule suppresses. A page the pager dropped writes no row. A row means queued, not delivered."""
        key = f"{kind}-{p.trade_id}"
        if key in self.raised:
            return
        if not self.raw_fire(f"{KEY_PREFIX}{kind}-{trade_key(p.trade_id)}", title, msg, prio):
            self.write("page_dropped", key=key)
            return
        self.raised.add(key)
        self.write("page", key=key, title=title, late=late)

    def entry_page(self, p: OptionPlan, late: bool = False) -> None:
        """The entry page of a trade (`trade_page`)."""
        self.trade_page(
            "entry",
            p,
            "Options clone entered",
            f"The {pg.word(p.side, SIDES, 'option')} entry filled{when(p.filled_at)}. The journal's filled record and the plan file have the name, the setup and the level."
            + (LATE if late else ""),
            3,
            late,
        )

    def exit_page(self, p: OptionPlan, late: bool = False) -> None:
        """The exit page of a trade (`trade_page`)."""
        rop = p.return_on_premium(self.fee)
        self.trade_page(
            "exit",
            p,
            "Options clone exited",
            f"The {pg.word(p.side, SIDES, 'option')} position closed{when(p.exit_at)}"
            + ("" if rop is None else f", {pg.pct(rop)} on premium")
            + ". The journal's trade_closed record has the name and the reason."
            + (LATE if late else ""),
            3,
            late,
        )

    def catch_up_pages(self) -> None:
        """After arm, and again once a gateway that was down at arm is back: today's entry and exit pages that were never
        raised (the engine stopped between a fill or a close and its page, or the fill or close was found by the restart's
        reconcile, which never pages), each once. A page whose journal row exists is never raised again, so a second
        restart sends nothing. For a trade of an earlier day the journal decides: one whose `trade_closed` row was written
        today and that has no exit page row gets that page. A journal that cannot be read sends nothing. Never raises; a
        fault in one plan is logged under its trade id and the next plan is still caught up."""
        try:
            keys = self.journal.page_keys()
            rows = self.journal.booked_trades(self.day, NEW_YORK)
        except Exception as e:  # a catch-up must never cost the session its arm or a poll
            self.write("page_catch_up_fault", error=e.__class__.__name__)
            return
        if keys is None:
            self.write("page_catch_up", skipped="journal unreadable")
            return
        self.raised |= keys
        for p in self.plans:
            today = p.date == self.session
            try:
                if p.fill is not None and today:
                    self.entry_page(p, late=True)
                if p.state in ("closed", "unresolved"):
                    booked = p.recorded or p.trade_id in self.unsaved  # the arm saw its row and could not save that
                    if not booked and self.record(p):  # as `finish`: record first
                        rows.add(p.trade_id)  # written now: one with a row already was marked recorded at the arm
                        booked = True
                    if booked and (today or p.trade_id in rows):
                        self.exit_page(p, late=True)
            except Exception as e:
                self.write("page_catch_up_fault", trade_id=p.trade_id, error=e.__class__.__name__)

    def decision(self, rec: dict[str, Any]) -> None:
        p = self.state / "decisions" / f"{self.session}.jsonl"
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            with p.open("a") as fh:
                fh.write(json.dumps(rec, default=str) + "\n")
        except OSError:
            pass

    @property
    def entries_off_path(self) -> Path:
        return self.state / "entries_off"

    def entries_off_file(self) -> bool:
        """The local entries-off file: any content or none, its presence turns new entries off. The kill states are the
        gateway's; this is the engine's own switch (the owner or a runbook touches it)."""
        return self.entries_off_path.exists()

    def expiry_day(self, symbol: str) -> bool:
        c = chain.parse_occ(symbol)
        return c is not None and is_expiry_day(c.expiry, self.day, self.calendar)

    def trades_after_today(self, expiry: dt.date) -> bool:
        """Whether a contract of `expiry` still trades after today. Not when the calendar cannot answer for the date."""
        try:
            return last_trading_day(expiry, self.calendar) > self.day
        except CalendarError:
            return False

    def on_last_day(self, symbol: str) -> bool:
        """The question of a purchase, where `expiry_day` is that of a sale: whether `after_last_day` keeps the engine from
        buying the contract. It does on the contract's last trading day, and when that day cannot be told. The other words
        never do."""
        if self.policy != AFTER_LAST_DAY:
            return False
        c = chain.parse_occ(symbol)
        return c is None or not self.trades_after_today(c.expiry)

    def flatten_for(self, p: OptionPlan) -> dt.datetime:
        return decide.flatten_at(self.ck, self.expiry_day(p.symbol))

    def day_at_end(self) -> float:
        """Today's dollars for the session's last line: `pnl_view`'s, but a trade that could not be booked (`waits`) counts at
        its stop, or at its last bid when that was lower."""
        day = self.pnl_view()[0]
        for p in self.plans:
            if self.waits(p) and p.fill is not None:
                bid = self.last_bid.get(p.trade_id)
                stop = p.stop_price or p.fill * (1 - float(self.cfg["exits"]["premium_stop_pct"]) / 100)
                day += ((stop if bid is None else min(bid, stop)) - p.fill) * 100 - self.fee
                day -= 0.0 if bid is None else (bid - p.fill) * 100 - self.fee  # what `pnl_view` counted it at
        return day

    def results_unknown(self) -> tuple[list[str], bool]:
        """The trades whose result this day is not known, and whether `day_at_end` leaves one of them out: it counts a trade
        that could not be booked at its stop, and an open one at its last bid."""
        names, uncounted = [], False
        for p in self.plans:
            counted = p.fill is not None and (self.waits(p) or p.trade_id in self.last_bid)
            if p.active:
                unknown = self.waits(p) or not counted
            else:
                priced = p.pnl(self.fee) is not None
                unknown = p.state == "unresolved" and (p.date == self.session or self.taken_today(p))
                unknown = unknown or (p.state == "closed" and p.date == self.session and not priced)
                counted = False
            if unknown:
                names.append(p.trade_id)
                uncounted = uncounted or not counted
        return names, uncounted

    def pnl_view(self) -> tuple[float, float, float]:
        """(today's dollars incl. the open trade's mark, this week's, the distance from the high-water mark)."""
        closed = sorted(
            (p for p in self.plans if p.state == "closed" and p.pnl(self.fee) is not None), key=lambda p: p.exit_at
        )
        open_now = sum(
            (self.last_bid[p.trade_id] - p.fill) * 100 - self.fee
            for p in self.plans
            if p.state in ("open", "exiting") and p.fill is not None and p.trade_id in self.last_bid
        )
        day = sum(p.pnl(self.fee) or 0.0 for p in closed if p.date == self.session) + open_now
        wk = week_key(self.day)
        week = sum(p.pnl(self.fee) or 0.0 for p in closed if week_key(dt.date.fromisoformat(p.date)) == wk) + open_now
        cum, peak = 0.0, 0.0
        for p in closed:
            cum += p.pnl(self.fee) or 0.0
            peak = max(peak, cum)
        return day, week, cum + open_now - peak

    def losing_streak(self) -> tuple[int, dt.datetime | None]:
        done = sorted((p for p in self.today() if p.state == "closed"), key=lambda p: p.exit_at)
        n, last = 0, None
        for p in reversed(done):
            if (p.pnl(self.fee) or 0.0) < 0:
                n += 1
                last = last or dt.datetime.fromisoformat(p.exit_at)
            else:
                break
        return n, last

    def all_off(self) -> dict[str, str]:
        return {**self.off, **self.transient_off}

    def context(self) -> Context:
        today = self.today()
        filled = [p for p in today if p.fill is not None]
        attempts: dict[str, int] = {}
        for p in filled:
            attempts[p.root] = attempts.get(p.root, 0) + 1
        off = self.all_off()
        return Context(
            now=self.now(),
            names_today=set(self.names),
            entries_today=len(filled),
            attempts=attempts,
            orders_today=sum(p.seq - p.held_back for p in today),
            open_positions=sum(p.state in ("open", "exiting") for p in self.plans),
            unknown_outstanding=any(p.state == "entering" and p.trade_id != self.sending for p in self.plans),
            entering={p.trade_id for p in self.plans if p.state == "entering"},
            account_holds=set(self.account_holds),
            entries_off_file=self.entries_off_file(),
            latched=self.latches.active(self.day),
            entries_off="; ".join(sorted(set(off.values()))) or None,
            market_open=self.ck.open <= self.now() < self.ck.close,
            last_entry=self.last_entry_for_names(),
        )

    def entry_refused_now(self, p: OptionPlan) -> str | None:
        """Why an entry like the plan's would be refused if it were made now, or None: the entry check without the plan
        itself, and the pauses after losses, which an entry already decided on has not met."""
        streak, last_loss = self.losing_streak()
        if streak >= int(self.cfg["day"]["done_after_losses"]):
            return "losses"
        if self.loss_paused(streak, last_loss, self.now()):
            return "loss-pause"
        nm = self.names.get(p.root)
        if nm is not None and nm.cooldown_until is not None and self.now() < nm.cooldown_until:
            return "cooldown"
        return self.book.refused_by_check(p)

    def loss_paused(self, streak: int, last_loss: dt.datetime | None, now: dt.datetime) -> bool:
        d = self.cfg["day"]
        return (
            streak >= int(d["loss_pause_after"])
            and last_loss is not None
            and now < last_loss + dt.timedelta(minutes=float(d["loss_pause_min"]))
        )

    def last_entry_for_names(self) -> dt.datetime:
        return self.ck.last_entry

    # ---- arm ---------------------------------------------------------------------------------
    def arm(self) -> bool:
        """Verify the evidence, reconcile with the gateway, book anything finished, choose today's names, mark their
        levels. False: no entries today (exits are still managed by `step`)."""
        breaks = self.journal.broken()
        if breaks:  # the journal's chain is broken: core's verification result turns entries off (#717)
            self.off["evidence-chain"] = "evidence chain broken"
            self.page(
                "chain-broken",
                "Options clone: journal chain broken",
                f"Breaks in the chain: {pg.count(len(breaks))}; entries are off.",
                5,
            )
        try:
            self.plans = self.store.load_all()
        except OSError as e:  # the folder itself
            self.off["plans"] = "plans unreadable"
            self.page("plans-unreadable", "Options clone: plan files unreadable", pg.exc_name(e), 5)
            return False
        if self.store.damaged:  # the trades that can be read go on: each still gets its exits
            self.off["plans"] = "plans unreadable"
            self.page(
                "plans-unreadable",
                "Options clone: plan files unreadable",
                f"Plan files that cannot be read: {pg.count(len(self.store.damaged))}. Entries are off. Every other trade is managed and closed as usual, but one in such a file is not: see the options clone runbook.",
                5,
            )
        self.journaled = self.journal.booked_trades()
        with contextlib.suppress(Exception):  # `settle` raises none of them again, however the arm goes
            self.raised |= self.journal.page_keys() or set()
        for p in self.plans:
            self.note_result_unknown(p)
            if not p.recorded:
                self.record(p)
        if self.exits_only:
            self.off["exits-only"] = self.exits_only
        if any(
            p.fill is not None and p.fill > float(self.cfg["contract"]["max_ask"]) + 1e-9 for p in self.today()
        ):  # the same latch `on_fill` set before the restart (#718)
            self.off["fill-over-cap"] = "a fill above the premium cap"
        if self.journal.has_event("feed_unfit", self.day, NEW_YORK):
            self.off["quotes"] = "quotes-unfit"  # `check_feed_fit` turned entries off earlier today
        if not self.event_files_ok:
            self.off["events"] = "event files unreadable"
        if self.entries_off_file():
            self.off["entries-off-file"] = "entries-off file"
        bad = calendar_disagreements(self.calendar, self.day)
        if bad:
            self.off["calendar"] = "calendar differs from the broker's"
            self.page(
                "calendar",
                "Options clone: calendar differs",
                f"Days that differ from the broker's: {pg.count(len(bad))}.",
                5,
            )
        if self.journal.failed:
            self.off["journal"] = "journal write failed"
        self.arm_tries = 1
        self.next_arm_try = self.now() + ARM_RETRY_EVERY
        if self.connect_at_arm():
            self.finish_arm()
        if self.arm_failed and self.now() >= self.arm_deadline():
            self.give_up_arm()
        self.catch_up_pages()
        return not self.all_off()

    def connect_at_arm(self) -> bool:
        """Read the account from the gateway, resolve the loaded plans by id, and check the clock. False, with
        `off["gateway"]` set and the failure kept for `retry_arm`, when the gateway cannot be reached."""
        try:  # a later try reads the account in the same poll as `read_account`: the two count as one
            self.acct = self.ask_account(counts=self.arm_tries < 2)
            self.book.reconcile_plans(self.plans)
            self.observe_skew(force=True)
        except (GatewayError, DataError) as e:
            self.off["gateway"] = "gateway unreachable at arm"
            self.arm_failed["gateway"] = e
            with contextlib.suppress(OSError, ValueError):  # a broken log stream is no reason to give up the retry
                print(json.dumps({"event": "gateway_unreachable_at_arm", "error": e.__class__.__name__}), flush=True)
            return False
        a = self.acct
        self.account_holds = a.held()
        if not a.ledger_ok:
            self.off["evidence-chain"] = "evidence chain broken"
            self.page("chain-broken", "Options clone: gateway journal chain broken", "Entries are off.", 5)
        if not a.ok:
            self.off["reconcile"] = "reconcile mismatch"
        stock = [x for x in a.positions if x.asset_class == "stock" and x.qty]
        if stock or a.unknown_positions:
            self.off["position-at-arm"] = "a position no plan knows"
            self.page(
                "flatten-required",
                "Options clone: a position no plan knows",
                "Entries are off today. See the options clone runbook.",
                5,
            )
        return True

    def observe_skew(self, force: bool = False) -> None:
        """The host clock against the broker's, read from market-data. Over `feeds.max_skew_s` (or unread) entries are
        off until it is back inside: a transient block, never a latch."""
        now = self.now()
        if not force and self.last_skew_at is not None and now - self.last_skew_at < SKEW_EVERY:
            return
        self.last_skew_at = now
        try:
            _, broker_time = self.data.calendar()
            self.skew.observe(broker_time, now)
        except ClockError:
            if "clock-skew" not in self.transient_off:
                self.write("clock_skew", limit_s=float(self.cfg["feeds"]["max_skew_s"]))
                self.fire(
                    "clock-skew",
                    "Options clone: clock skew",
                    "Entries are off until the clocks agree.",
                    4,
                )
            self.transient_off["clock-skew"] = "clock skew over the limit"
            return
        except DataError:
            self.transient_off["clock-skew"] = "clock not comparable"
            return
        except Exception:  # not a fault this read knows: the poll fails, and the clocks stay not compared
            self.transient_off["clock-skew"] = "clock not comparable"
            raise
        self.transient_off.pop("clock-skew", None)

    def finish_arm(self) -> None:
        """Mark today's names and write the armed line: once, after the gateway part of arm has succeeded."""
        self.prepare()
        a = self.acct
        self.write(
            "armed",
            session=self.session,
            names=sorted(self.names),
            off=sorted(self.all_off()),
            armed=a.armed if a else None,
            plans_open=[p.trade_id for p in self.plans if p.active],
            half_day=self.ck.half_day,
        )
        if self.hc is not None:
            self.hc.ping_async("qd-options-clone-armed", "", f"names {len(self.names)}")

    def arm_deadline(self) -> dt.datetime:
        return self.ck.first_entry - ARM_RETRY_STOP_BEFORE

    def retry_arm(self, now: dt.datetime) -> None:
        """Try again what failed at arm: once a minute until `arm_deadline`, only the part that failed, never re-reading or
        re-booking a plan. A success removes only the off-switch the failure set; still failing at the deadline, one page
        and entries stay off for the day."""
        if not self.arm_failed or self.arm_gave_up or self.next_arm_try is None or now < self.next_arm_try:
            return
        before_failed, before_off = dict(self.arm_failed), dict(self.off)
        try:
            self.arm_tries += 1
            self.next_arm_try = now + ARM_RETRY_EVERY
            was = sorted(self.arm_failed)
            if "gateway" in self.arm_failed:
                del self.arm_failed["gateway"]
                self.off.pop("gateway", None)
                if self.connect_at_arm():
                    self.finish_arm()
                    self.catch_up_pages()  # the reconcile just run may have found a fill or a close
            elif "levels" in self.arm_failed:
                del self.arm_failed["levels"]
                self.off.pop("levels", None)
                self.prepare()
            back = [k for k in was if k not in self.arm_failed]
            if back:
                self.write(
                    "arm_retry",
                    tries=self.arm_tries,
                    recovered=back,
                    still=sorted(self.arm_failed),
                    names=sorted(self.names),
                    off=sorted(self.all_off()),
                )
            if self.arm_failed and now >= self.arm_deadline():
                self.give_up_arm()
        except Exception as e:
            for k, v in before_failed.items():
                self.arm_failed.setdefault(k, v)
                self.off.setdefault(k, before_off.get(k, "failure at arm"))
            self.write("arm_retry_fault", error=e.__class__.__name__)
            self.give_up_arm()

    def give_up_arm(self) -> None:
        self.arm_gave_up = True
        self.write(
            "arm_retry",
            tries=self.arm_tries,
            recovered=[],
            still=sorted(self.arm_failed),
            names=sorted(self.names),
            off=sorted(self.all_off()),
            gave_up=True,
        )
        if "gateway" in self.arm_failed:
            self.page(
                "arm-gateway",
                "Options clone: gateway unreachable at arm",
                f"{pg.exc_name(self.arm_failed['gateway'])}; entries are off today.",
                4,
            )
        if "levels" in self.arm_failed:
            self.page("levels", "Options clone: no levels today", pg.exc_name(self.arm_failed["levels"]), 4)

    def expiry_for(self, root: str) -> tuple[dt.date | None, dict[str, float]]:
        """The expiry `root` trades today and its contracts' open interest, or (None, {}) if it has none. Today's when one
        is listed; under `nearest`, otherwise the first listed within `names.nearest_within_days`. Under `after_last_day`
        today's is never asked for: it is the first within those days whose contracts still trade after today."""
        if self.policy != AFTER_LAST_DAY:
            oi = self.data.contracts(root, self.day)
            if oi:
                return self.day, oi
            if self.policy != "nearest":
                return None, {}
        last = self.day + dt.timedelta(days=int(self.cfg["names"]["nearest_within_days"]))
        listed = self.data.contracts(root, self.day + dt.timedelta(days=1), last)
        by_expiry: dict[dt.date, dict[str, float]] = {}
        for sym, n in listed.items():
            c = chain.parse_occ(sym)
            if c is not None and c.root == root and self.day < c.expiry <= last:
                by_expiry.setdefault(c.expiry, {})[sym] = n
        if self.policy == AFTER_LAST_DAY:
            by_expiry = {day: found for day, found in by_expiry.items() if self.trades_after_today(day)}
        if not by_expiry:
            return None, {}
        first = min(by_expiry)
        return first, by_expiry[first]

    def prepare(self) -> None:
        """Today's names: the focus names that can be traded today (an expiry under `names.expiry`, readable levels), then
        the standing names, topped up from `names.top_up` in order until at least `names.min_names` can be traded."""
        cfg_n = self.cfg["names"]
        cap = int(cfg_n["max_names"])
        # A restart (this session already journaled its names, or saved them: a names record whose write failed must
        # not turn a restart into a first arm) once entries could have run (the first entry time has passed, or a plan
        # exists today) keeps the names the session chose; before that it chooses afresh, as a first arm does. A first
        # arm that starts late has neither yet and chooses as usual.
        restart = (self.journal.has_event("names", self.day, NEW_YORK) or self.names_path().exists()) and (
            self.now() >= self.ck.first_entry or bool(self.today())
        )
        chosen = self.chosen_names() if restart else None
        if restart and chosen is None:
            self.unusable_names()
            return
        if chosen is not None:
            wanted, source = chosen
            # The desk is checked again; a name from the configured lists is never off the desk. An unreadable desk
            # cannot be told from an empty one here, so it leaves only those names, as at a first arm, and says so.
            listed = {str(x).upper() for k in ("fallback", "standing", "top_up") for x in cfg_n.get(k, [])}
            on = {str(x).upper() for x in self.desk}
            if not on:
                self.write("restart_desk_empty")
            off_desk = [r for r in wanted if r not in on and r not in listed]
            wanted = [r for r in wanted if r not in off_desk]
            standing = [r for r in dict.fromkeys(str(x).upper() for x in cfg_n.get("standing", [])) if r in wanted]
            top_up: list[str] = []  # a restart never adds a name the first arm did not choose
        else:
            focus, edition = self.api.focus()
            focus, off_desk = clone_names.on_desk(focus, self.desk)  # only the desk's names; unreadable desk: none
            wanted, source = session.names(focus, edition, self.session, cfg_n["fallback"], cap)
            off_desk = off_desk if edition == self.session else []
            standing = [r for r in dict.fromkeys(str(x).upper() for x in cfg_n.get("standing", [])) if r not in wanted]
            wanted = [*wanted, *standing]  # outside the cap: a standing name never displaces a focus name
            top_up = [r for r in cfg_n.get("top_up", []) if r not in wanted]
        start = dt.datetime.combine(self.day - dt.timedelta(days=420), dt.time(0), dt.UTC)
        end = dt.datetime.combine(self.day, dt.time(0), dt.UTC) - dt.timedelta(seconds=1)
        every = list(dict.fromkeys([*wanted, *top_up]))
        daily: dict[str, list[dict[str, Any]]] = {}
        pre: dict[str, list[dict[str, Any]]] = {}
        daily_q = pre_q = BarsQuality({}, {})
        try:
            if every:  # a restart that kept no name reads nothing
                daily, daily_q = self.data.daily_checked(every, start, end)
                pre_start = dt.datetime.combine(self.day, dt.time(4, 0), NEW_YORK)
                pre, pre_q = self.data.minutes_checked(every, pre_start, min(self.now(), self.ck.open))
        except DataError as e:
            self.off["levels"] = "levels unavailable"
            self.arm_failed["levels"] = e  # retried until arm_deadline, paged there
            return
        dropped: dict[str, str] = {}
        ed = self.api.edition(self.day)
        from_edition = (
            {str(x.get("symbol")): x for x in (ed or {}).get("tickers") or [] if isinstance(x, Mapping)}
            if isinstance(ed, Mapping) and ed.get("session") == self.session
            else {}
        )
        bars_codes: dict[str, list[str]] = {}
        level_source: dict[str, str] = {}
        level_diffs: dict[str, list[str]] = {}
        expiries: dict[str, str] = {}

        def add(root: str) -> bool:
            try:
                if not (daily_q.ok.get(root, False) and pre_q.ok.get(root, False)):
                    # levels_bars_quality: market-data did not vouch for this root's bars, so none are computed from them
                    dropped[root] = LEVELS_BARS_QUALITY
                    bars_codes[root] = sorted({*daily_q.codes.get(root, ()), *pre_q.codes.get(root, ())})
                    return False
                expiry, oi = self.expiry_for(root)
                if expiry is None:
                    dropped[root] = (
                        "no same-day expiry"
                        if self.policy == "same_day"
                        else f"no expiry that trades after today within {cfg_n['nearest_within_days']} days"
                        if self.policy == AFTER_LAST_DAY
                        else f"no expiry within {cfg_n['nearest_within_days']} days"
                    )
                    return False
                loaded = lv.load_ibkr(daily_raw([b for b in daily.get(root, []) if isinstance(b, dict)]))
                if loaded.problems or not loaded.bars:
                    dropped[root] = "daily bars"
                    return False
                own = lv.levels_for(loaded.bars, self.session)
                theirs = session.levelset_from_edition(from_edition[root]) if root in from_edition else None
                levels = theirs or own
                level_source[root] = "edition" if theirs else "tape"
                if theirs:  # the cross-check the edition asks for, journaled
                    mine = {x.name: x.price for x in own["levels"]}
                    level_diffs[root] = [
                        f"{x.name} {round(x.price, 2)} vs {round(mine[x.name], 2)}"
                        for x in theirs["levels"]
                        if x.name in self.cfg["levels"]["names"]
                        and x.name in mine
                        and abs(x.price - mine[x.name]) > 0.05
                    ]
                pm = (
                    session.premarket_range(pre.get(root, []), self.day)
                    if self.cfg["levels"].get("premarket")
                    else None
                )
                marks = session.marks(levels, self.cfg["levels"]["names"], self.cfg["levels"]["strong"], pm)
                self.names[root] = Name(root, marks, oi, expiry)
                expiries[root] = expiry.isoformat()
                return True
            except (ValueError, TypeError, KeyError, DataError) as e:
                dropped[root] = e.__class__.__name__
                return False

        for root in wanted:
            add(root)
        topped: list[str] = []
        for root in top_up:
            if len(self.names) >= min(int(cfg_n.get("min_names", 0)), cap):
                break
            if add(root):
                topped.append(root)
        if topped and not source.endswith("+top-up"):
            source = f"{source}+top-up"
        self.names_source = source
        if chosen is None or sorted(self.names) != sorted(chosen[0]):
            self.save_names(source)  # what this session trades, even none: a restart never brings a dropped name back
        if source.startswith("fallback"):
            self.page(
                "names-fallback",
                "Options clone: trading the fallback names",
                "No focus edition for today could be read: the api is unreachable, unsigned, or has no edition.",
                4,
            )
        self.write(
            "names",
            source=source,
            names=sorted(self.names),
            dropped=dropped,
            topped_up=topped,
            off_desk=off_desk,
            restart=chosen is not None,
            standing=[r for r in standing if r in self.names],
            policy=self.policy,
            expiries=expiries,
            level_source=level_source,
            level_diffs={k: v for k, v in level_diffs.items() if v},
            **({LEVELS_BARS_QUALITY: bars_codes} if bars_codes else {}),
        )
        if not self.names:
            self.off["names"] = NO_NAME
        self.restore_cooldowns()

    def unusable_names(self) -> None:
        """A restart whose saved names cannot be used takes no name: entries are off for the day, open plans are still
        managed to their exits, and the owner is paged."""
        self.names_source = None
        self.write("names", source=None, names=[], restart=True, saved="unusable")
        self.off["names"] = "saved names unusable"
        self.page(
            "names-unusable",
            "Options clone: saved names unusable",
            "After a restart the session's saved names could not be used; entries are off today, exits go on.",
            4,
        )

    def names_path(self) -> Path:
        return self.state / "names" / f"{self.session}.json"

    def save_names(self, source: str) -> None:
        """Keep the names this session trades (`<state>/names/<date>.json`, written atomically) for a later restart."""
        path = self.names_path()
        doc = {
            "session": self.session,
            "source": source,
            "names": sorted(self.names),
            "saved_at": self.now().astimezone(dt.UTC).isoformat(),
        }
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(f".{path.name}.tmp")
            with tmp.open("w") as fh:
                fh.write(json.dumps(doc))
                fh.flush()
                os.fsync(fh.fileno())
            tmp.replace(path)
        except OSError as e:
            self.write("names_not_saved", error=e.__class__.__name__)
            self.page(
                "names-not-saved",
                "Options clone: today's names not saved",
                f"{pg.exc_name(e)}; a restart later today will keep entries off.",
                4,
            )

    def chosen_names(self) -> tuple[list[str], str] | None:
        """The names an earlier arm of this session kept, and their source; None when there is no such file or it cannot
        be used (unreadable, another session's, an unknown source). An empty list is kept: every name was dropped, and a
        restart must not bring one back."""
        error: str | None = None
        try:
            raw: Any = json.loads(self.names_path().read_text())
        except FileNotFoundError:
            reason = "missing"
        except (OSError, ValueError) as e:
            reason, error = "unreadable", e.__class__.__name__
        else:
            names = raw.get("names") if isinstance(raw, dict) else None
            if not isinstance(raw, dict) or not isinstance(names, list) or not all(isinstance(x, str) for x in names):
                reason = "shape"
            elif raw.get("session") != self.session:
                reason = "session"
            elif raw.get("source") not in NAME_SOURCES:
                reason = "source"
            else:
                return list(dict.fromkeys(x.upper() for x in names)), str(raw["source"])
        self.write("names_not_restored", reason=reason, **({"error": error} if error else {}))
        return None

    def restore_cooldowns(self) -> None:
        """Rebuild each name's cooldown after a losing trade from today's closed plans: the exit time plus
        `day.name_cooldown_after_loss_min`, where that is still ahead."""
        cool = dt.timedelta(minutes=float(self.cfg["day"]["name_cooldown_after_loss_min"]))
        now = self.now()
        for p in self.today():
            nm = self.names.get(p.root)
            if nm is None or p.state != "closed" or (p.pnl(self.fee) or 0.0) >= 0 or not p.exit_at:
                continue
            try:
                until = dt.datetime.fromisoformat(p.exit_at) + cool
                later = until > now and (nm.cooldown_until is None or until > nm.cooldown_until)
            except (TypeError, ValueError):  # unreadable, or a time without its offset
                continue
            if later:
                nm.cooldown_until = until

    # ---- one poll ----------------------------------------------------------------------------
    def read_account(self, now: dt.datetime) -> dict[str, float] | None:
        """The account from the gateway, as its position marks. None when it cannot be read (the poll then only counts
        the fault). A mark whose read time is more than FUTURE_QUOTE_S ahead of the moment the state was answered, on
        this host's clock, is no mark: the gateway cannot have read the broker after it answered."""
        try:
            self.acct = self.ask_account()
            latest = self.now() + dt.timedelta(seconds=chain.FUTURE_QUOTE_S)
        except GatewayError:
            self.gateway_faults += 1
            self.gateway_down_since = self.gateway_down_since or now
            if self.gateway_faults == 3:
                self.page("gateway", "Options clone: gateway unreachable", "Three polls in a row.", 4)
            if any(p.state in ("open", "exiting") for p in self.plans) and now - self.gateway_down_since > dt.timedelta(
                minutes=5
            ):
                self.critical("gateway unreachable for five minutes with a position open")
            return None
        if self.gateway_down_since is not None:
            self.write("gateway_back")
        self.gateway_faults, self.gateway_down_since = 0, None
        self.account_holds = self.acct.held()
        if not self.acct.ledger_ok:
            self.off["evidence-chain"] = "evidence chain broken"
        if self.acct.kill_state > 0 or self.acct.kill_unreadable:
            self.transient_off["kill"] = "kill state on"  # the gateway's kill states are its own; entries wait for them
        else:
            self.transient_off.pop("kill", None)
        if (
            self.acct.entries_off_codes
        ):  # a pause that ends by itself (ENTITLEMENT_LOST, PAGE_LOST): not a disarm, not a latch
            self.transient_off["gateway-pause"] = "entries paused: " + ",".join(self.acct.entries_off_codes)
        else:
            self.transient_off.pop("gateway-pause", None)
        if self.acct.armed:
            self.transient_off.pop("not-armed", None)
        else:
            self.transient_off["not-armed"] = "gateway not armed"
        read_at = self.acct.marks_read_at()
        return {sym: px for sym, px in self.acct.marks().items() if sym not in read_at or read_at[sym] <= latest}

    def step(self) -> None:
        now = self.now()
        self.latches.save()  # one the disk did not take when its limit was reached
        self.check_pages()  # a lost critical page turns entries off before anything else is read
        self.retry_arm(now)  # first: it must run while the gateway is still down
        marks = self.read_account(now)
        if marks is None:
            return
        faults: list[
            Exception
        ] = []  # what no one expected of a market-data read (`market_read`) or at one trade: no other trade waits for it
        self.market_read(faults, self.observe_skew)
        if self.journal.failed:
            self.off["journal"] = "journal write failed"  # H4: entries stop until the journal is back; exits go on
        for p in [p for p in self.plans if p.active]:
            if self.mark_trade.get(p.symbol) != p.trade_id:  # a new trade never goes by an earlier trade's mark
                self.mark_seen.pop(p.symbol, None)
                self.mark_trade[p.symbol] = p.trade_id
        read_at = self.acct.marks_read_at() if self.acct is not None else {}
        for sym, px in marks.items():
            if self.mark_seen.get(sym, (None, now))[0] != px:
                self.mark_seen[sym] = (px, min(now, read_at.get(sym, now)))  # never younger than the broker read
        self.market_read(faults, self.read_halts)
        self.market_read(faults, lambda: self.finalise_premarket(now))
        tape = self.market_read(faults, lambda: self.read_tape(now))
        bars, tapes, stalled, bars_ok = tape if tape is not None else self.no_tape()
        failed: set[str] = set()
        for work in ([p for p in self.plans if p.active], self.plans):  # all are managed first, then all are settled
            for p in work:
                try:
                    if work is self.plans:
                        self.settle(p)
                    else:
                        self.manage(p, now, bars, tapes, stalled, bars_ok)
                except Exception as e:  # its own and no other trade's; the poll still counts as failed, below
                    if isinstance(e, OSError):
                        self.unsaved.add(p.trade_id)
                    if p.trade_id not in failed:
                        failed.add(p.trade_id)
                        faults.append(e)
                        self.trade_error(p, e)
        day_pnl, week_pnl, from_peak = self.pnl_view()
        latched = self.latches.check(self.day, now, self.lim, day_pnl, week_pnl, from_peak)
        if latched and "latch" not in self.off:
            self.off["latch"] = f"{latched} latch"
            self.write(
                "latched", kind=latched, day=round(day_pnl, 2), week=round(week_pnl, 2), from_peak=round(from_peak, 2)
            )
            self.fire(
                f"latched-{latched}",
                "Options clone latched",
                f"The {pg.word(latched, LATCH_KINDS, 'loss')} loss latch is on; no new entries.",
                4,
            )
        if self.latches.unsaved is not None:
            faults.append(self.latches.unsaved)  # in force all the same, and the poll goes on
        if now >= self.ck.verify_flat and not self.verified:
            self.verify(now, may_wait=True)
        if now >= self.ck.critical:
            # not one the account no longer holds: there is nothing to close by hand (`not_flat_page` names it)
            sure = self.account_sure()
            held = [
                p
                for p in self.plans
                if (p.state in ("open", "exiting") and not (sure and self.waits(p)))
                or (p.state == "entering" and self.held_qty(p))  # it filled, and only its record does not say so
            ]
            if held:
                self.critical(f"{pg.count(len(held))} position still open at {pg.hhmm(self.ck.critical)}")
        self.say_no_purchase(now)
        if faults:
            raise faults[0]  # the poll failed: the session job journals it, counts it and pages at the third; no entry
        if self.ck.first_entry <= now <= self.ck.last_entry:
            if self.pm_final:
                self.look_for_entries(now, bars, tapes, stalled, bars_ok)
            elif not self.pm_paged:  # a failed data read: no entry on levels that are not final
                self.pm_paged = True
                self.write("premarket_unavailable")
                self.page(
                    "premarket-unavailable",
                    "Options clone: pre-market levels unavailable",
                    "The 04:00 to 09:30 range could not be read. No entries until it is.",
                    4,
                )

    def say_no_purchase(self, now: dt.datetime) -> None:
        """Under `after_last_day`, a page on a day without a purchase, each once a day: from the first entry time on when no
        name can be traded, and after the last entry time when every entry tried was refused for its price. None on a day
        that had a purchase or may have had one: an entry without an end, or a plan file that cannot be read."""
        tried = self.today()
        if (
            self.policy != AFTER_LAST_DAY
            or self.store.damaged
            or any(p.state not in ("rejected", "cancelled") for p in tried)
        ):
            return
        key = f"no-name-{self.session}"
        if now >= self.ck.first_entry and self.off.get("names") == NO_NAME and key not in self.raised:
            msg = "No name can be traded; the reasons are in the journal."
            self.day_told(key, self.raw_fire(f"{KEY_PREFIX}no-name-{self.session}", NO_PURCHASE, msg, 3))
        key = f"too-dear-{self.session}"
        dear = bool(tried) and all(self.too_dear(p) for p in tried)
        if now > self.ck.last_entry and dear and key not in self.raised:
            why = "Every contract tried was over the money allowed for it."
            self.day_told(key, self.raw_fire(f"{KEY_PREFIX}too-dear-{self.session}", NO_PURCHASE, why, 3))

    def day_told(self, key: str, taken: bool) -> None:
        """The journal row of a page about the day, as `trade_page` writes a trade's: a restart reads it back into `raised`.
        One the pager dropped has none, and is raised again at the next poll."""
        if not taken:
            self.write("page_dropped", key=key)
            return
        self.raised.add(key)
        self.write("page", key=key, title=NO_PURCHASE)

    @staticmethod
    def too_dear(p: OptionPlan) -> bool:
        """Whether the entry was refused and its price is among the reasons, wherever in the answer it stands."""
        return p.state == "rejected" and any(
            code in TOO_DEAR for n in p.notes if n[1] in ("entry-refused", "entry-unfilled") for code in n[2:]
        )

    def market_read[T](self, faults: list[Exception], read: Callable[[], T]) -> T | None:
        """One of the poll's reads that come before its trades are managed. Its own errors it handles itself; any other is
        kept in `faults` for the end of the poll, so that no answer of market-data can hold back the forced close."""
        try:
            return read()
        except Exception as e:
            faults.append(e)
            return None

    def read_halts(self) -> None:
        """The halt state of every name traded or held, once per poll. A name whose state cannot be read is unknown:
        entries in it stay off; an exit in it is still tried."""
        roots = set(self.names) | {p.root for p in self.plans if p.active}
        for root in roots:
            try:
                self.halts[root] = self.data.halt(root)
            except DataError:
                self.halts[root] = None

    def critical(self, why: str) -> None:
        if not self.paged_critical:
            self.paged_critical = True
            self.page(
                "flatten-required",
                "Options clone: FLATTEN REQUIRED",
                why + ". Do not close it by hand. Call the lead; see the options clone runbook.",
                5,
            )

    def finalise_premarket(self, now: dt.datetime) -> None:
        """Once, after the open, replace each name's pre-market high and low with those of the whole 04:00 to 09:30 range.
        A failed read is tried again at the next poll and no entry is looked for until one succeeds; a name with no
        pre-market bar is left without those two marks, and the journal says so."""
        if self.pm_final:
            return
        if not self.cfg["levels"].get("premarket") or not self.names:
            self.pm_final = True
            return
        wait = max(float(self.cfg["feeds"].get("bar_settle_s", 0.0)), PREMARKET_FINAL_AFTER_S)
        if now < self.ck.open + dt.timedelta(seconds=wait):
            return
        roots = sorted(self.names)
        try:
            pre, pre_q = self.data.minutes_checked(
                roots, dt.datetime.combine(self.day, dt.time(4, 0), NEW_YORK), self.ck.open
            )
        except DataError:
            return
        found: dict[str, list[float] | None] = {}
        minutes: dict[str, int] = {}
        excluded: dict[str, list[str]] = {}
        for root in roots:
            if not pre_q.ok.get(root, False):
                # levels_bars_quality: no pre-market levels from bars market-data did not vouch for; the name is out for
                # the day. After a restart a plan may be open on it: `read_tape` still reads its root, so it is managed
                # to its exit as before
                excluded[root] = list(pre_q.codes.get(root, ()))
                del self.names[root]
                continue
            rows = [r for r in pre.get(root, []) if isinstance(r, Mapping)]
            pm = session.premarket_range(rows, self.day)
            nm = self.names[root]
            kept = [m for m in nm.marks if m.name not in PREMARKET_MARKS]
            if pm is not None:
                kept += [setups.Mark(PREMARKET_MARKS[0], pm[0], False), setups.Mark(PREMARKET_MARKS[1], pm[1], False)]
            nm.marks = sorted(kept, key=lambda m: m.price)
            found[root] = [round(pm[0], 4), round(pm[1], 4)] if pm is not None else None
            minutes[root] = len(rows)
        self.pm_final = True
        self.write(
            "premarket",
            window="04:00-09:30",
            high_low=found,
            minutes=minutes,
            **({LEVELS_BARS_QUALITY: excluded} if excluded else {}),
        )
        if excluded and self.names_source and self.names_path().exists():
            self.save_names(self.names_source)  # a restart must not bring an excluded name back
        if excluded and not self.names:
            self.off["names"] = NO_NAME

    def read_tape(
        self, now: dt.datetime
    ) -> tuple[dict[str, list[regime.Bar]], dict[str, regime.Tape], set[str], dict[str, bool]]:
        """The 2-minute bars, tapes, the roots whose feed has stalled, and market-data's verdict on each root's bars
        (`bars_ok`; a root whose bars it did not vouch for is false, never assumed clean). The deciders treat a root with
        `bars_ok` false exactly as a stalled one: no entry on it, an open position on it exits `stock-feed-stalled`."""
        # An open plan's root is read even when the root is no longer one of today's names, so it is managed as before.
        roots = self.tape_roots()
        bars: dict[str, list[regime.Bar]] = {}
        tapes: dict[str, regime.Tape] = {}
        stalled: set[str] = set()
        if now < self.ck.open:
            return bars, tapes, stalled, dict.fromkeys(roots, True)  # no bars asked for yet: nothing to vouch for
        try:
            rows, quality = self.data.minutes_checked(roots, self.ck.open, now)
        except DataError:
            return self.no_tape()
        bars_ok = {root: quality.ok.get(root, False) for root in roots}
        self.note_bars_quality(bars_ok, quality)
        b = self.cfg["bars"]
        stall = dt.timedelta(seconds=float(self.cfg["feeds"]["bar_stall_s"]))
        settle = dt.timedelta(seconds=float(self.cfg["feeds"].get("bar_settle_s", 0.0)))
        for root in roots:
            ms = regime.minute_bars(rows.get(root, []), self.day)
            if settle:
                ms = [m for m in ms if m.end + settle <= now]
            if not ms or now - ms[-1].end > stall:
                stalled.add(root)
            two = regime.resample(ms, int(b["minutes"]), now, LAST_MINUTE_GRACE)
            bars[root] = two
            t = regime.read(
                two,
                int(b["atr_period"]),
                int(b["ema_fast"]),
                int(b["ema_slow"]),
                float(self.cfg["gates"]["shock_bar_atr"]),
            )
            if t is not None:
                tapes[root] = t
        return bars, tapes, stalled, bars_ok

    def tape_roots(self) -> list[str]:
        return sorted(set(self.names) | {"SPY"} | {p.root for p in self.plans if p.active})

    def no_tape(self) -> tuple[dict[str, list[regime.Bar]], dict[str, regime.Tape], set[str], dict[str, bool]]:
        """`read_tape` of a poll whose bars could not be read: every root stalled, none vouched for."""
        roots = self.tape_roots()
        return {}, {}, set(roots), dict.fromkeys(roots, False)

    def note_bars_quality(self, bars_ok: Mapping[str, bool], quality: BarsQuality) -> None:
        """Journal, when it changes, the roots whose bars market-data did not vouch for (their codes) and its notes (codes
        only)."""
        bad = {r: list(quality.codes.get(r, ())) for r, ok in sorted(bars_ok.items()) if not ok}
        seen = (json.dumps(bad, sort_keys=True), quality.notes)
        if seen != self.bars_quality_seen:
            self.bars_quality_seen = seen
            if bad or quality.notes:
                self.write("bars_quality", bad=bad, notes=list(quality.notes))

    # ---- managing a trade --------------------------------------------------------------------
    def manage(
        self,
        p: OptionPlan,
        now: dt.datetime,
        bars: Mapping[str, list[regime.Bar]],
        tapes: Mapping[str, regime.Tape],
        stalled: set[str],
        bars_ok: Mapping[str, bool] | None = None,
    ) -> None:
        lost: OSError | None = None
        try:
            if p.state == "entering":
                try:
                    over = now >= self.entry_deadline(p) + dt.timedelta(seconds=30)
                    try:
                        self.book.sync_entry(p)
                        if p.state == "entering" and over and self.book.entry_overrun(p):
                            over = False  # its end is known: it still works, and is withdrawn
                            self.page(
                                "entry-overrun",
                                "Options clone: an entry is still working",
                                "Past its time to live; entries stay off until it ends.",
                                4,
                            )
                    except GatewayError as e:  # a record that cannot be had is no answer either
                        self.write("manage_fault", trade_id=p.trade_id, error=str(e)[:80])
                    if p.state == "entering" and over:
                        self.trade_page(
                            "entry-unknown",
                            p,
                            "Options clone: how an entry ended is not known",
                            "The order service has no answer about an entry past its time to live. It is not sent again, only read, and no new entry is made until its record shows up. If it filled after all, the trade is taken over and closed like any other once the record can be read; until then its stop at the broker holds it. The plan file names it.",
                            4,
                        )
                except OSError as e:  # what it found stands, and what follows from it is done once, here
                    lost = e
                if p.state == "open":
                    self.on_fill(p)
                elif p.state in ("cancelled", "rejected"):
                    self.write("entry_unfilled", trade_id=p.trade_id, state=p.state)
                if lost is not None:
                    raise lost
                return
            try:
                failed = self.book.sync_open(p, self.position_protected(p), self.held_qty(p))
            except OSError as e:  # a save about the stop or a close it found: the exit rules come first
                failed, lost = None, e
            if p.state == "closed":
                self.finish(p)
                return
            if p.fill is None:
                return
            if self.waits(p):
                if p.exit_ids:  # its own exit may have sold it: that record says so
                    self.exit(p, p.exit_reason or "retry", now, None)
                return
            bid, age = self.bid(p, now)
            if bid is not None:
                self.last_bid[p.trade_id] = bid
                self.last_ref[p.trade_id] = bid
                p.best_bid = max(p.best_bid or bid, bid)
                p.worst_bid = min(p.worst_bid if p.worst_bid is not None else bid, bid)
                if not p.breakeven and p.best_bid >= p.fill * (
                    1 + float(self.cfg["exits"]["breakeven_after_pct"]) / 100
                ):
                    p.breakeven = True
                    self.write("breakeven", trade_id=p.trade_id)
                lost = self.book.try_save(p) or lost
            if failed:
                self.raw_fire(
                    f"{KEY_PREFIX}protect-failed-{trade_key(p.trade_id)}",
                    "Options clone: the stop could not be rested",
                    "The position is being closed.",
                    5,
                )
                self.write("protect_failed", trade_id=p.trade_id)
            reason = failed or self.exit_reason(
                p,
                now,
                bid,
                age,
                bars.get(p.root, []),
                tapes.get(p.root),
                p.root in stalled,
                True if bars_ok is None else bars_ok.get(p.root, False),
            )
            if reason or p.state == "exiting":
                self.exit(p, reason or p.exit_reason or "retry", now, bid)
        except GatewayError as e:
            self.write("manage_fault", trade_id=p.trade_id, error=str(e)[:80])
            if p.state == "exiting":  # an exit was sent, and whether it filled cannot be read
                self.exit_stuck(p, now)
        finally:
            self.cool_down(p)
            if p.trade_id in self.book.unreadable:  # after the exit, which goes first
                self.trade_page(
                    "record-unreadable",
                    p,
                    "Options clone: an order record cannot be read",
                    "The order service's record of an order of one trade cannot be read. The trade's exits still go out, unless it is the record of an exit already sent, or the account holds none of the contract. The plan file names the trade.",
                    4,
                )

            since = self.short_since.get(p.trade_id)
            stuck = since is not None and self.steady() - since >= EXIT_STUCK_S
            if stuck and p.active and p.trade_id not in self.paged_exit:
                self.trade_page(
                    "short-list",
                    p,
                    "Options clone: whether one trade is still held is not known",
                    "The order service lists fewer contracts than the engine bought, and for some minutes no later read of the broker has said so again. No new exit is sent and nothing is booked until one does. Look at the account; the plan file names the trade.",
                    4,
                )

        if lost is not None:  # the exit rules have had their turn: the poll counts as failed, and makes no entry
            raise lost

    def settle(self, p: OptionPlan) -> None:
        """What a poll still owes a trade once every trade has been managed. One that closed while its plan could not be
        saved, or while the journal took no record, gets its record and its exit page, each once; one of an earlier day
        that has its record gets no page here (`catch_up_pages` decides that). A plan whose last save failed is saved
        again, and the poll counts as failed while it cannot be. An entry's is not: `sync_entry` saves it before a post,
        and a plan on disk with a document that was never posted would read, after a restart, as one that may have been."""
        over = p.state in ("closed", "unresolved") and not p.recorded
        if over and (p.date == self.session or p.trade_id not in self.journaled):
            self.finish(p)
        if p.trade_id in self.unsaved and p.state != "entering":
            lost = self.book.try_save(p)
            if lost is not None:
                raise lost

    def trade_error(self, p: OptionPlan, e: Exception) -> None:
        """An error that no one expected, at one trade: journaled at every poll that has it, paged once a trade."""
        self.write("manage_error", trade_id=p.trade_id, error=f"{e.__class__.__name__}: {str(e)[:160]}")
        try:
            self.trade_page(
                "trade-error",
                p,
                "Options clone: an error at one trade",
                "An error that no one expected stopped the engine's work on one trade in this poll, so its exits may not go out. It is tried again at every poll, and the other trades go on. No entry is made in such a poll. The plan file names the trade; see the options clone runbook.",
                5,
            )
        except Exception as lost:  # nor does a pager hold back the next trade
            self.write("page_error", key="trade-error", error=f"{lost.__class__.__name__}: {str(lost)[:160]}")

    def ask_account(self, counts: bool = True) -> AccountView:
        """Read the account, and count for each open trade the reads in a row that list fewer contracts than the engine's.
        Only a broker positions read later than the last one counted is another one: an answer made from the same kept list,
        or one that gives no time, says nothing new. A read that fails ends the row. `counts`: False for the flat check's own
        read and for that of a later try of the arm, which come in the same poll as another: such a read may end a row, and
        is never one of the two."""
        try:
            self.acct = acct = self.gateway.account()
        except Exception:
            self.short.clear()
            raise
        at = acct.positions_read_at
        for p in self.plans:
            held = self.held_qty(p)
            # an entry of an earlier session ends on the same two lists (`sync_entry`)
            own = (
                1
                if p.state == "entering" and p.date != self.session
                else p.own_qty
                if p.state in ("open", "exiting")
                else 0
            )
            if held is None or held >= own:
                self.short.pop(p.trade_id, None)
                continue
            seen = self.short.get(p.trade_id, [])
            if counts and at is not None and (not seen or at > seen[-1]):
                self.short[p.trade_id] = [*seen, at][-2:]
        waiting = {t.trade_id for t in self.plans if self.one_short_list(t)}
        self.short_since = {t: self.short_since.get(t, self.steady()) for t in waiting}
        return acct

    def one_short_list(self, p: OptionPlan) -> bool:
        """Whether the account lists fewer contracts than the engine's and no second list, read later, has said so."""
        held = self.held_qty(p)
        return p.state in ("open", "exiting") and held is not None and held < p.own_qty and not self.short_twice(p)

    def short_twice(self, p: OptionPlan) -> bool:
        return len(self.short.get(p.trade_id, [])) == 2

    def held_qty(self, p: OptionPlan) -> int | None:
        """What the account holds of the plan's contract; None when it was not read."""
        return None if self.acct is None else sum(x.qty for x in self.acct.positions if x.symbol == p.symbol)

    def waits(self, p: OptionPlan) -> bool:
        """An open trade that is over by the account's word, and whose record cannot be read whole (`IntentBook.waits`)."""
        return p.state in ("open", "exiting") and self.book.waits(p, self.held_qty(p))

    def account_sure(self) -> bool:
        """Whether the reconcile was clean at the flat check, with both its reads of the broker proven recent
        (`read_proves`), and is clean in the account read last: an order service that is not sure of its account, or that
        looked at it long ago, may miss a row of it, and a trade that seems over may still be held."""
        return self.sure and self.acct is not None and self.acct.ok

    def position_protected(self, p: OptionPlan) -> bool | None:
        """`protected_at_broker` of the engine's own position in the contract; None when the account was not read or
        holds none of it."""
        if self.acct is None:
            return None
        mine = [x for x in self.acct.positions if x.symbol == p.symbol and x.qty > 0 and x.ours]
        return any(x.protected for x in mine) if mine else None

    def entry_deadline(self, p: OptionPlan) -> dt.datetime:
        h, m = (int(x) for x in p.signal_bar.split(":"))
        ttl = int(self.cfg["order"]["entry_ttl_bars"]) * int(self.cfg["bars"]["minutes"])
        return dt.datetime.combine(dt.date.fromisoformat(p.date), dt.time(h, m), NEW_YORK) + dt.timedelta(minutes=ttl)

    def on_fill(self, p: OptionPlan) -> None:
        self.short.pop(p.trade_id, None)  # lists from before the fill say nothing about what it holds now
        slip = None if not p.quoted_ask or p.fill is None else round((p.fill - p.quoted_ask) / p.quoted_ask * 100, 2)
        self.write(
            "filled",
            trade_id=p.trade_id,
            symbol=p.symbol,
            setup=p.setup,
            side=p.side,
            fill=p.fill,
            quoted_ask=p.quoted_ask,
            slippage_pct=slip,
        )
        self.entry_page(p)
        if p.fill is not None and p.fill > float(self.cfg["contract"]["max_ask"]) + 1e-9:
            self.off["fill-over-cap"] = "a fill above the premium cap"
            self.exit(p, "operational", self.now(), p.fill)
        self.check_feed_fit()

    def bid(self, p: OptionPlan, now: dt.datetime) -> tuple[float | None, float | None]:
        """The price a seller gets now, and its age in seconds: the live quote's bid when fresh (not older than
        `feeds.quote_max_age_s`, not stamped ahead of the clock: #725), else the lower of the latest quote's bid and the
        gateway's position mark, aged by the newer of the two. The age is what decides `blind` (`feeds.blind_exit_s`), so
        a quote a few seconds past fresh never closes a trade. `now` is the poll's start; a quote made while a slow poll
        ran is not stamped ahead of the clock: it is as old as it was when this read was asked
        (`chain.stamped_during`)."""
        asked = self.now()  # this read's own start: an earlier read of the poll may have been slow
        try:
            raw = self.data.quotes([p.symbol])
        except DataError:
            raw = {}
        q = next(iter(chain.stamped_during(chain.parse_snapshots(raw), now, asked, self.now())), None)
        age = q.age_s(now) if q is not None else None
        if q is not None and q.bid is not None and age is not None:
            self.quote_ages.append((now, age))
            if q.fresh(now, float(self.cfg["feeds"]["quote_max_age_s"])):
                return q.bid, max(age, 0.0)
        # Only something with a price has an age here: a quote without a bid must not lend its fresh stamp to a mark
        # that has stood still for minutes, or the blind exit never comes. A future-dated quote has no age, so its bid
        # is left out (#725). Between a stale bid and the mark the lower price is taken: a bid under the stop is not
        # masked by a higher mark, and a bid above the mark never arms breakeven or reaches the target. (A mark's age
        # counts from its last change, so a mark that has not moved may still be right: neither price wins outright.)
        priced: list[tuple[float, float]] = []
        if q is not None and q.bid is not None and age is not None and age >= -chain.FUTURE_QUOTE_S:
            priced.append((max(age, 0.0), q.bid))
        seen = self.mark_seen.get(p.symbol)
        if seen is not None:
            priced.append(((now - seen[1]).total_seconds(), seen[0]))
        if not priced:
            return None, None
        return min(px for _, px in priced), min(a for a, _ in priced)

    def exit_reason(
        self,
        p: OptionPlan,
        now: dt.datetime,
        bid: float | None,
        age: float | None,
        bars: Sequence[regime.Bar],
        tape: regime.Tape | None,
        stalled: bool,
        bars_ok: bool = True,
    ) -> str | None:
        """The first exit rule that applies, in the registered order."""
        assert p.fill is not None
        day_pnl, _, _ = self.pnl_view()
        return decide.exit_reason(
            decide.ExitInputs(
                now,
                p.side,
                p.fill,
                dt.datetime.fromisoformat(p.filled_at),
                p.breakeven,
                p.invalidation,
                p.next_level,
                bid,
                age,
                bars,
                tape,
                stalled,
                day_pnl,
                self.lim.day_loss_latch,
                self.flatten_for(p),
                bars_ok=bars_ok,
            ),
            self.cfg,
        )

    def exit(self, p: OptionPlan, reason: str, now: dt.datetime, bid: float | None) -> None:
        h = self.halts.get(p.root)
        if h is not None and h.halted and reason in EXIT_REASONS_DEFERRED_BY_HALT:
            # A discretionary exit waits for the halt to lift: the resting stop stays, and it is tried again once trading
            # resumes (collared). A forced one (flatten, protect-failed, operational, day-loss) goes out regardless.
            if p.trade_id not in self.exit_held:
                self.exit_held.add(p.trade_id)
                self.write("exit_held_halt", trade_id=p.trade_id, reason=reason)
            return
        self.exit_held.discard(p.trade_id)
        ref = bid if bid is not None else self.last_ref.get(p.trade_id) or (self.mark_seen.get(p.symbol) or (None,))[0]
        blind = bid is None or reason == "blind"  # no bid, or one older than `feeds.blind_exit_s`: the wider collar
        try:
            done = self.book.exit_now(p, reason, ref, self.held_qty(p), self.expiry_day(p.symbol), blind=blind)
        finally:  # it may have closed the trade and then failed to save it
            self.cool_down(p)
        if done:
            self.finish(p)
            return
        self.exit_stuck(p, now)

    def exit_stuck(self, p: OptionPlan, now: dt.datetime) -> None:
        """The page of an exit that does not end, once a trade: refused, held, or with a record that cannot be read."""
        tries = len(p.exit_ids)
        waited = (now - dt.datetime.fromisoformat(p.exit_sent_at)).total_seconds() if p.exit_sent_at else 0.0
        unrecorded = len(p.exit_pending_codes)  # re-posts the gateway refused without a record: a configuration fault
        if p.trade_id not in self.paged_exit and (tries >= 3 or waited >= EXIT_STUCK_S or unrecorded >= 3):
            self.paged_exit.add(p.trade_id)
            self.book.tell(p, "exit-failed-paged")
            title = "Options clone: an exit has not filled"
            self.raw_fire(  # per trade (its id, never the contract): two stuck exits page twice
                f"{KEY_PREFIX}exit-failed-{trade_key(p.trade_id)}",
                title,
                f"The {pg.word(p.side, SIDES, 'option')} exit: {pg.count(tries)} tries. The plan file names the position.",
                4,
            )
            self.write("page", key=f"exit-failed-{p.trade_id}", title=title)

    def cool_down(self, p: OptionPlan) -> None:
        """A loss closes its name to entries for a while (the streak is read from the plans). Set once, when the trade has
        closed, before anything that can fail: neither a page nor a full disk may leave the name open."""
        if p.state != "closed" or p.trade_id in self.cooled:
            return
        self.cooled.add(p.trade_id)
        if (p.pnl(self.fee) or 0.0) < 0 and p.root in self.names:
            self.names[p.root].cooldown_until = self.now() + dt.timedelta(
                minutes=float(self.cfg["day"]["name_cooldown_after_loss_min"])
            )

    def record(self, p: OptionPlan) -> bool:
        """Put a finished trade on the journal, once; True once it is there. Its plan says so only when the disk took it."""
        if not book(p, self.journaled, self.write, self.fee):
            return False
        p.recorded = True
        p.recorded = self.book.try_save(p) is None
        return True

    def finish(self, p: OptionPlan) -> None:
        """The record of a trade that is over and its pages, each once: `settle` comes back until the record is saved."""
        self.record(p)  # first: the pages below point at it
        self.note_result_unknown(p)
        if p.state == "unresolved" and p.trade_id not in self.paged_by_hand:
            self.paged_by_hand.add(p.trade_id)
            self.page(
                "lot-taken-by-hand",
                "Options clone: a sale by an exit this engine has no record of",
                "The order service holds less of one name than the engine bought, and no order the engine knows of sold it. Booked as unresolved, without a price: the day's result is not known, so entries are off for the rest of the day. The journal's trade_closed record and its plan file name it.",
                5,
            )
        self.exit_page(p)

    def note_result_unknown(self, p: OptionPlan) -> None:
        """No new entry on the day a lot was found sold by an exit that no record of the engine's knows: a loss in it would be
        missing from every limit. Read from the plan, so a restart on that day says the same."""
        if p.state == "unresolved" and self.taken_today(p):
            self.off["result-unknown"] = "a trade's result is not known"

    def taken_today(self, p: OptionPlan) -> bool:
        return any(
            n[1] == "lot-taken-by-hand" and dt.datetime.fromisoformat(n[0]).astimezone(NEW_YORK).date() == self.day
            for n in p.notes
        )

    def read_proves(self, read_at: dt.datetime | None, answered: dt.datetime, now: dt.datetime) -> bool | None:
        """Whether a broker read of `read_at` can prove the account flat in an answer of `answered` (both on the gateway's
        clock; `now` is the same moment on this one). True: at most POSITIONS_READ_MAX_S old and not from before the
        engine's last exit was sent, or sent again. False: older than either, so a later answer may do. None: no time is given, or one
        later than the answer. Only the age crosses to this clock, so a difference between the two never makes a read
        look later than the exit."""
        if read_at is None or read_at > answered:
            return None
        age = answered - read_at
        # the plans hold both times, so also after a restart
        sent = [dt.datetime.fromisoformat(t) for p in self.plans for t in (p.exit_sent_at, p.exit_posted_at) if t]
        return age <= dt.timedelta(seconds=POSITIONS_READ_MAX_S) and all(now - age >= t for t in sent)

    def flat_wait_left(self, now: dt.datetime) -> dt.timedelta:
        """How much longer the flat check may ask again. The wait begins once a session: its first moment is journaled,
        so a restart goes on with the same one: only then is the wall clock read, once, and never for more than the whole
        wait. All else is measured on `steady`."""
        if self.flat_wait_ends is None:
            began = self.journal.first_at("verify_flat_wait", self.day, NEW_YORK)
            left = FLAT_WAIT if began is None else min(began + FLAT_WAIT - now, FLAT_WAIT)
            self.flat_wait_ends = self.steady() + left.total_seconds()
            if began is None:
                self.write("verify_flat_wait")
        return dt.timedelta(seconds=self.flat_wait_ends - self.steady())

    def verify(self, now: dt.datetime, ended: bool = False, may_wait: bool = False) -> None:
        """The flat check (#717): the account's own word, from the gateway's reconcile answer, never the plans alone. A
        plan that could not be loaded, or a fill no plan saw, must never read as flat; an account that cannot be read is
        not flat, and neither is one whose broker positions read or reconcile verdict is old, undated or from before the
        last exit (`read_proves`). The page goes out first. Then, on an expiry day, each trade still held is sent as a
        do-not-exercise flatten (H8). The first error of all these is raised at the end.

        `ended`: the session job's check after its loop, for a session that ended before a poll ran this one. It only
        reads, writes its line and pages: no intent goes out once the loop that would follow it is over.

        `may_wait`: when the age of the positions read or of the verdict (or one from before the last exit) is all between the
        account and flat, decide nothing yet, for at most FLAT_WAIT: `flat` stays None and the caller asks again. One slow
        broker read is then no page. Everything else decides at once."""
        self.verified = True
        own = {p.symbol for p in self.plans if p.state in ("open", "exiting", "entering")}
        held = own & self.account_holds
        account: set[str] | None
        clean: bool | None = None
        proofs: list[bool | None] = [None, None]  # of the positions read and of the reconcile verdict
        errors: list[Exception] = []
        try:
            asked = self.now()
            self.acct = self.ask_account(counts=False)
            proofs[0] = self.read_proves(self.acct.positions_read_at, self.acct.as_of, asked)
            account = self.acct.held() | set(self.acct.unknown_positions)
            verdict = self.gateway.reconcile()  # the gateway's own reconcile verdict against the broker (#717)
            clean = verdict.clean
            # That answer does not say when it was given: it was the state's own time plus, at most, what passed here since.
            since = max(self.now() - asked, dt.timedelta(0))
            proofs[1] = self.read_proves(verdict.as_of, self.acct.as_of + since, asked + since)
        except GatewayError:
            account = None  # unread is unknown, never "flat"
        except Exception as e:  # nor is an answer that breaks the read: not flat, and its page goes out in this poll
            if ended:
                raise  # the session job pages that the check itself failed
            account = None
            errors.append(e)
        self.sure = account is not None and clean is True and all(proofs)
        unplanned = sorted(account - own) if account is not None else []
        # entries past their time of which this read lists nothing: how they ended is not known, and there is no lot
        lost = {p.symbol for p in self.plans if p.state == "entering" and now >= self.entry_deadline(p)}
        lost -= {p.symbol for p in self.plans if p.state in ("open", "exiting")} | (account or set())
        looks_flat = own <= lost and account is not None and not unplanned and clean is True
        proven = all(proofs)
        only_old = looks_flat and not proven and None not in proofs
        if may_wait and only_old and self.flat_wait_left(now) > dt.timedelta(0):
            self.verified = False
            return
        flat = looks_flat and proven and not own
        self.flat = flat
        if not self.sure:
            lost = set()  # nothing shows that there is no lot
        self.write(
            "verify_flat",
            flat=flat,
            own_open=sorted(own),
            held=sorted(held),
            unplanned=len(unplanned),
            account_read=account is not None,
            reconcile_clean=clean,
            positions_read_proven=proofs[0] is True,
            reconcile_read_proven=proofs[1] is True,
        )
        try:
            # first: no flatten's error may take it away
            self.not_flat_page(now, len(own - lost), len(unplanned), looks_flat and proven, ended)
            if lost:
                self.entry_lost_page(len(lost))
        except Exception as e:
            errors.append(e)
        for p in self.plans:
            if not ended and p.state in ("open", "exiting") and self.expiry_day(p.symbol):
                try:
                    self.exit(p, "flatten", now, self.last_bid.get(p.trade_id))  # a do-not-exercise flatten (H8)
                except Exception as e:  # the next trade still gets its own
                    errors.append(e)
        if errors:
            raise errors[0]  # the caller journals it, as any error of the poll

    def entry_lost_page(self, n: int) -> None:
        """In place of the flat check's page, and it does not ring: there is nothing to close."""
        self.page(
            "entry-outcome",
            "Options clone: entry outcome unknown",
            f"Entries without an answer from the order service: {pg.count(n)}. The account was just read and holds nothing from them. Nothing is to be done now; no new entry is made until the record shows up.",
            3,
        )

    def not_flat_page(self, now: dt.datetime, own: int, unplanned: int, flat: bool, ended: bool) -> None:
        """The flat check's page: `own` trades of the engine still open, or an account not shown to be flat."""
        if own:
            then = "the session has ended, see the options clone runbook" if ended else "retrying"
            gone = self.not_booked()
            what = (
                "The account no longer holds"
                if self.account_sure()
                else "The account is not shown to be right and does not list"
            )
            named = (
                f" {what} {pg.count(len(gone))} of them, with an order record that cannot be read; the first is trade {pg.count(trade_number(gone[0]))} of {pg.day(gone[0].date)}."
                if gone
                else ""
            )
            self.page(
                "not-flat", "Options clone: not flat", f"{pg.count(own)} open at {pg.hhmm(now)}; {then}.{named}", 5
            )
        elif not flat:
            self.page(
                "not-flat-unplanned",
                "Options clone: not flat, positions no plan holds",
                f"Positions in the account at {pg.hhmm(now)} that no loaded plan holds: {pg.count(unplanned)}, or the account could not be read, or was last read from the broker too long ago. See the options clone runbook.",
                5,
            )

    def not_booked(self) -> list[OptionPlan]:
        """The trades that wait for a record (`waits`)."""
        return [p for p in self.plans if self.waits(p)]

    def not_booked_page(self) -> None:
        """At the session's end: a trade that is over and could not be booked is never silently no loss."""
        what = (
            "The account no longer holds"
            if self.account_sure()
            else "The account is not shown to be right and does not list"
        )
        for p in self.not_booked():
            self.trade_page(
                "not-booked",
                p,
                "Options clone: a trade has ended and is not booked",
                f"{what} trade {pg.count(trade_number(p))} of {pg.day(p.date)}, and an order record of it cannot be read. It stays open in the books, and no entry is made, until it can. Its result is not known; the day's figure counts its stop. See the options clone runbook.",
                5,
            )

    def check_feed_fit(self) -> None:
        now = self.now()
        recent = [a for t, a in self.quote_ages if now - t <= dt.timedelta(minutes=10)]
        slips = [
            (p.fill - p.quoted_ask) / p.quoted_ask * 100 for p in self.today() if p.fill is not None and p.quoted_ask
        ][-10:]
        f = self.cfg["feeds"]
        why, what, value = None, "", 0.0
        if len(recent) >= 5 and statistics.median(recent) > float(f["unfit_median_quote_age_s"]):
            what, value = "quote age", statistics.median(recent)
            why = f"median quote age {value:.1f}s"
        elif len(slips) >= 3 and statistics.median(slips) > float(f["unfit_median_slippage_pct"]):
            what, value = "entry slippage", statistics.median(slips)
            why = f"median entry slippage {value:.1f}%"
        if why and "quotes" not in self.off:
            self.off["quotes"] = "quotes-unfit"
            self.write("feed_unfit", why=why)
            self.fire(
                "feed-unfit",
                "Options clone: feed unfit, entries off",
                f"Median {pg.word(what, FEED_UNFIT, 'feed measure')} over its limit.",
                4,
            )

    # ---- entries -----------------------------------------------------------------------------
    def look_for_entries(
        self,
        now: dt.datetime,
        bars: Mapping[str, list[regime.Bar]],
        tapes: Mapping[str, regime.Tape],
        stalled: set[str],
        bars_ok: Mapping[str, bool] | None = None,
    ) -> None:
        self.check_feed_fit()
        streak, last_loss = self.losing_streak()
        dcfg = self.cfg["day"]
        if streak >= int(dcfg["done_after_losses"]):
            self.off.setdefault("losses", f"{streak} losses in a row")
        paused = self.loss_paused(streak, last_loss, now)
        late = now.astimezone(NEW_YORK).strftime("%H:%M") >= str(self.cfg["contract"]["late_from"])
        self.entries(now, bars, tapes, stalled, streak, last_loss, paused, late, bars_ok)

    def note_revised(self, nm: Name, two: Sequence[regime.Bar]) -> None:
        """Journal once when the bar last looked at now has another close: the feed changed a bar after the engine judged
        it. Only the last bar judged and only its close are compared, inside the entry window."""
        if not nm.last_bar or nm.last_close is None or nm.revised == nm.last_bar:
            return
        for b in reversed(two):
            end = b.end.strftime("%H:%M")
            if end == nm.last_bar:
                if b.c != nm.last_close:
                    nm.revised = end
                    self.write("bar_revised", root=nm.root, bar=end, judged=nm.last_close, now=b.c)
                return
            if end < nm.last_bar:
                return

    def blocks(
        self,
        root: str,
        nm: Name,
        now: dt.datetime,
        stalled: set[str],
        paused: bool,
        streak: int,
        last_loss: dt.datetime | None,
        bars_ok: Mapping[str, bool] | None = None,
    ) -> tuple[dict[str, str], dict[str, dict[str, Any]]]:
        off = self.all_off()
        bars_bad = bars_ok is not None and not bars_ok.get(root, False)
        blocks = {
            k: v
            for k, v in {
                "off": "; ".join(sorted(set(off.values()))) or None,
                "entries-off-file": "entries-off file" if self.entries_off_file() else None,
                "latch": self.latches.active(self.day),
                "open-position": "open" if any(p.active for p in self.plans) else None,
                "loss-pause": "paused" if paused else None,
                "cooldown": "cooldown" if nm.cooldown_until and now < nm.cooldown_until else None,
                "stalled": "stalled" if root in stalled or bars_bad else None,
            }.items()
            if v
        }
        why: dict[str, dict[str, Any]] = {
            "latch": {"kind": blocks.get("latch")},
            "off": {"codes": sorted(off)},
            "open-position": {"open": sum(p.active for p in self.plans), "max": self.lim.max_open_positions},
            "stalled": {"max_s": float(self.cfg["feeds"]["bar_stall_s"])},
        }
        if last_loss is not None:
            until = last_loss + dt.timedelta(minutes=float(self.cfg["day"]["loss_pause_min"]))
            why["loss-pause"] = {"losses": streak, "until": until.astimezone(NEW_YORK).strftime("%H:%M")}
        if nm.cooldown_until is not None:
            why["cooldown"] = {"until": nm.cooldown_until.astimezone(NEW_YORK).strftime("%H:%M")}
        return blocks, why

    def entries(
        self,
        now: dt.datetime,
        bars: Mapping[str, list[regime.Bar]],
        tapes: Mapping[str, regime.Tape],
        stalled: set[str],
        streak: int,
        last_loss: dt.datetime | None,
        paused: bool,
        late: bool,
        bars_ok: Mapping[str, bool] | None = None,
    ) -> None:
        """The decision on each name's new bar (decide.decide_bar), and the intent for the first signal that passes."""
        for root, nm in sorted(self.names.items()):
            two = bars.get(root, [])
            self.note_revised(nm, two)
            if not two or two[-1].end.strftime("%H:%M") == nm.last_bar:
                continue
            nm.last_bar = two[-1].end.strftime("%H:%M")
            nm.last_close = two[-1].c
            tape = tapes.get(root)
            expiry = nm.expiry or (None if self.policy == AFTER_LAST_DAY else self.day)
            if expiry is None:  # no name is chosen without its date: were there one, today's contracts are not its own
                self.write("name_without_expiry", root=root)
                continue
            acted = frozenset((q.root, q.signal_bar, q.setup, q.side) for q in self.today())
            blocks, why = self.blocks(root, nm, now, stalled, paused, streak, last_loss, bars_ok)
            _, sigs = decide.find_signals(two, tape, nm.marks, self.cfg)
            quotes: list[chain.Quote] | None = None
            if tape is not None and sigs:
                asked = self.now()  # this name's own read: the read of a name before it may have been slow
                try:
                    raw = self.data.chain(root, expiry)
                    read = chain.stamped_during(chain.parse_snapshots(raw), now, asked, self.now())  # as in `bid`
                    quotes = chain.with_model(read, tape.close, now)
                except DataError:
                    quotes = None
            dec = decide.decide_bar(
                decide.BarInputs(
                    now,
                    root,
                    two,
                    tape,
                    tapes.get("SPY"),
                    nm.marks,
                    expiry,
                    is_expiry_day(expiry, self.day, self.calendar),
                    quotes,
                    nm.oi,
                    frozenset(self.account_holds),
                    acted,
                    blocks,
                    why,
                    self.halts.get(root),
                    self.macro,
                    self.earnings,
                    self.ck,
                    self.cfg,
                    late,
                )
            )
            rec = dec.rec
            if dec.entered is not None:
                self.send_entry(dec.entered, root, nm, now, tape, rec)
            self.decision(rec)

    def send_entry(
        self,
        out: decide.SignalOutcome,
        root: str,
        nm: Name,
        now: dt.datetime,
        tape: regime.Tape | None,
        rec: dict[str, Any],
    ) -> None:
        sig, choice = out.sig, out.choice
        q = choice.quote
        assert q is not None and q.ask is not None and tape is not None
        try:  # market-data's `usable` on the contract's own quote is the only "may enter" word (halt state included)
            look = self.data.last_look(q.contract.symbol)
        except DataError:
            look = None
        if look is None or not look.usable:
            out.one.update({"reason": "quote-not-usable", "failed": ["contract"], "why": {}})
            out.one["contract_miss"] = look_miss(look, max(now, self.now()))  # logged: its codes, age and halt
            rec["action"] = "entry-refused"
            return
        age = q.age_s(now)
        if age is not None:
            self.quote_ages.append((now, age))
        nxt = setups.next_level(sig.side, sig.entry, nm.marks, sig.level.price)
        n = len(self.today()) + 1
        p = OptionPlan(
            f"{self.session}-O-{n}",
            self.session,
            root,
            q.contract.symbol,
            sig.side,
            sig.setup,
            sig.level.name,
            sig.level.price,
            sig.invalidation,
            nxt.price if nxt else None,
            chain.entry_limit(
                q.ask, float(self.cfg["order"]["entry_buffer_pct"]), float(self.cfg["contract"]["max_ask"])
            ),
            q.ask,
            age,
            sig.bar_end,
        )
        self.plans.append(p)
        self.sending = p.trade_id
        try:
            self.book.enter(p, self.entry_deadline(p), now)
        finally:
            self.sending = ""
        late = self.book.refused is not None and self.book.refused["code"] == DEADLINE_PASSED
        if late:
            self.write("entry_not_sent", trade_id=p.trade_id, code=DEADLINE_PASSED)
        else:
            self.write_entry_sent(p, q.bid, age)
        if p.state == "rejected" and self.book.refused is not None:  # the guard or the gateway said no
            why = dict(self.book.refused)
            by, code = why.pop("by"), why.pop("code")
            out.one.update({"reason": code if by == "gateway" else f"guard-{code}", "failed": [by], "why": why})
            rec["action"] = "entry-refused"
        if p.state == "open":
            self.on_fill(p)

    def write_entry_sent(self, p: OptionPlan, bid: float | None, age: float | None) -> None:
        self.write(
            "entry_sent",
            trade_id=p.trade_id,
            symbol=p.symbol,
            setup=p.setup,
            side=p.side,
            level=p.level,
            limit=p.limit,
            stop=p.stop_price,
            quoted_ask=p.quoted_ask,
            quoted_bid=bid,
            quote_age_s=age,
            state=p.state,
            intent=p.entry_id,
        )

    # ---- the session -------------------------------------------------------------------------
    def done(self) -> bool:
        now = self.now()
        return now >= self.ck.close + dt.timedelta(minutes=5) or (
            now >= self.ck.verify_flat and not any(p.active for p in self.plans)
        )


def calendar_disagreements(cal: Calendar, day: dt.date, span: int = 10) -> list[dt.date]:
    """Days within `span` of `day` on which the broker's calendar and the engine's level table disagree about whether
    the market was open or closed early. The table (`levels.HOLIDAYS`, `levels.HALF_DAYS`) orders the daily bars the levels
    are built from; a day on which it differs from the broker's would put a wrong prior session under every level."""
    out: list[dt.date] = []
    for i in range(-span, span + 1):
        d = day + dt.timedelta(days=i)
        if not cal.covers(d):
            continue
        s = cal.session_for(d)
        table_open = lv.is_session(d.isoformat())
        if (s is not None) != table_open or (s is not None and s.half_day != (d.isoformat() in lv.HALF_DAYS)):
            out.append(d)
    return out
