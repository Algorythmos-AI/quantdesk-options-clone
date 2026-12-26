# Ported from trading-lab-research@96b66c09 src/wt/live/runner_o.py (entries, refusal, exit_reason); changes: the decision of one finished bar and the exit rules lifted out of the session loop into pure functions; halt pause, shock pause and expiry-day gates added
"""The pure decision logic of the options clone.

Everything here is a function of its arguments: no clock, no network, no file, no environment, no module state. The
session loop (`runner.py`) gathers the inputs, calls these, and turns the answers into intents. A golden replay calls
`OptionsCloneDecider.decide`, the `SessionDecider` of quantdesk-research, on recorded inputs and gets the same trace
every time (`tests/test_purity.py` runs it twice and scans this file for anything that could read the world).

Order of a bar's decision: the tape and the setups, the contract, then the gates (the strategy's own, then the blocks
the runner passes from its state, then the pauses this module reads from the recorded bars and halts).
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Final

from quantdesk_options_clone import chain, regime, session, setups
from quantdesk_options_clone.halt import HaltState
from quantdesk_options_clone.regime import NEW_YORK
from quantdesk_options_clone.replay_types import (
    Candidate,
    EntryDecision,
    ExecutionNote,
    SessionInputs,
    TraceData,
)
from quantdesk_options_clone.replay_types import Quote as ReplayQuote
from quantdesk_options_clone.replay_types import Signal as ReplaySignal

ENGINE: Final = "options_clone"
# What closes entries for everyone first, then the strategy's gates, then the contract. The decision log names the first
# that failed; `gates` keeps every one.
REASON_ORDER: Final = (
    "kill",
    "entries-off-file",
    "latch",
    "off",
    "open-position",
    "loss-pause",
    "cooldown",
    "stalled",
    "event",
    "halt",
    "expiry-day",
    "trend",
    "extension",
    "room",
    "reach",
    "shock",
    "contract",
)
REASON_CODE: Final = {"off": "entries-off", "stalled": "stock-feed-stalled", "expiry-day": "expiry-day-cutoff"}
# A 2-minute bar is judged once its second minute is in, or this long after its end when that minute never comes.
LAST_MINUTE_GRACE: Final = dt.timedelta(seconds=15)
# H8: Alpaca's do-not-exercise instruction must be in before 15:00 New York on a contract's last trading day. So on that day
# nothing opens after 14:30 and the book is flat by 14:45 (the gateway's do-not-exercise sweep runs at 14:55). On a half day
# the close-relative offsets (90 and 75 minutes) apply when they are earlier (11:30 and 11:45). Code, not config: a config value may only
# be earlier than these. Days that are not an expiry day keep the configured times.
EXPIRY_NO_OPEN_AT: Final = dt.time(14, 30)
EXPIRY_FLAT_AT: Final = dt.time(14, 45)
HALF_DAY_NO_OPEN_BEFORE_CLOSE: Final = dt.timedelta(
    minutes=90
)  # execution's close-relative rule: 11:30 on a 13:00 close
HALF_DAY_FLAT_BEFORE_CLOSE: Final = dt.timedelta(minutes=75)  # 11:45; execution's do-not-exercise sweep is 11:55


def expiry_no_open_from(ck: session.Clock) -> dt.datetime:
    return min(
        dt.datetime.combine(ck.close.date(), EXPIRY_NO_OPEN_AT, ck.close.tzinfo),
        ck.close - HALF_DAY_NO_OPEN_BEFORE_CLOSE,
    )


def expiry_flat_by(ck: session.Clock) -> dt.datetime:
    return min(
        dt.datetime.combine(ck.close.date(), EXPIRY_FLAT_AT, ck.close.tzinfo), ck.close - HALF_DAY_FLAT_BEFORE_CLOSE
    )


def flatten_at(ck: session.Clock, expiry_day: bool) -> dt.datetime:
    """The time the book must be flat: the configured flatten time, or on an expiry day 14:45 (earlier on a half day) if
    that is earlier."""
    return min(ck.flatten, expiry_flat_by(ck)) if expiry_day else ck.flatten


# ---------------------------------------------------------------- pauses read from the recorded bars and halts
def shock_until(
    two: Sequence[regime.Bar], cfg: Mapping[str, Any], now: dt.datetime, pause_min: float
) -> dt.datetime | None:
    """When the pause after the latest shock bar ends, if it has not yet: the end of the latest bar whose range was
    more than `gates.shock_bar_atr` ATRs, plus `gates.shock_pause_min`. Worked out from the bars alone, so it is the same
    in a replay and in a session."""
    b = cfg["bars"]
    latest: dt.datetime | None = None
    for i in range(len(two)):
        t = regime.read(
            two[: i + 1],
            int(b["atr_period"]),
            int(b["ema_fast"]),
            int(b["ema_slow"]),
            float(cfg["gates"]["shock_bar_atr"]),
        )
        if t is not None and t.word == "shock":
            latest = two[i].end
    if latest is None:
        return None
    until = latest + dt.timedelta(minutes=pause_min)
    return until if now < until else None


def halt_block(halt: HaltState | None, now: dt.datetime, pause_min: float) -> str | None:
    """Why a halt closes entries in a name now: it is halted, its state is unknown, or it resumed less than
    `gates.halt_pause_min` ago. None when it is open and has been for long enough."""
    if halt is None:
        return "halt-unknown"
    if halt.halted:
        return "halted"
    if halt.resumed_at is not None and now < halt.resumed_at + dt.timedelta(minutes=pause_min):
        return "resumed"
    return None


# ---------------------------------------------------------------- one finished bar
@dataclass(frozen=True)
class BarInputs:
    now: dt.datetime
    root: str
    two: Sequence[regime.Bar]
    tape: regime.Tape | None
    spy: regime.Tape | None
    marks: Sequence[setups.Mark]
    expiry: dt.date
    expiry_day: bool
    quotes: Sequence[chain.Quote] | None  # None: the chain could not be read
    open_interest: Mapping[str, float]
    held: frozenset[str]
    acted: frozenset[
        tuple[str, str, str, str]
    ]  # (root, bar end, setup, side) already acted on: a restart sees a bar again
    blocks: Mapping[
        str, str
    ]  # state the runner holds: kill, entries-off-file, latch, off, open-position, loss-pause, cooldown, stalled
    block_why: Mapping[str, Mapping[str, Any]]
    halt: HaltState | None
    macro: Sequence[Mapping[str, Any]]
    earnings: Sequence[Mapping[str, Any]]
    clock: session.Clock
    cfg: Mapping[str, Any]
    late: bool


@dataclass
class SignalOutcome:
    sig: setups.Signal
    gates: setups.Gates
    choice: chain.Choice
    one: dict[str, Any]
    ok: bool


@dataclass
class BarDecision:
    rec: dict[str, Any]
    outcomes: list[SignalOutcome] = field(default_factory=list)
    entered: SignalOutcome | None = None
    signals: list[setups.Signal] = field(default_factory=list)


def find_signals(
    two: Sequence[regime.Bar], tape: regime.Tape | None, marks: Sequence[setups.Mark], cfg: Mapping[str, Any]
) -> tuple[list[setups.Mark], list[setups.Signal]]:
    """The marks the close is near and the setups this bar completes (retest, rejection)."""
    if tape is None or tape.atr is None or tape.atr <= 0:
        return [], []
    near = setups.near_level(tape.close, marks, tape.atr, float(cfg["levels"]["tolerance_atr"]))
    sigs = setups.retest(two, near, tape.atr, cfg["setups"]["retest"]) + setups.rejection(
        two, near, cfg["setups"]["rejection"]
    )
    return near, sigs


def decide_bar(x: BarInputs) -> BarDecision:
    """The decision on the bar that just finished for one name: the decision line, every signal with its gates, and the
    first signal that passes all of them (the one to enter), or none."""
    cfg, root, tape = x.cfg, x.root, x.tape
    rec: dict[str, Any] = {
        "bar": x.two[-1].end.strftime("%H:%M") if x.two else "",
        "root": root,
        "word": tape.word if tape else None,
    }
    if tape is None or tape.atr is None or tape.atr <= 0:
        rec["action"] = "warming-up"
        return BarDecision(rec)
    blocks = {k: v for k, v in x.blocks.items() if v}
    ev = session.event_block(x.now, root, x.macro, x.earnings, cfg["gates"], cfg["contract"]["index_names"])
    if ev:
        blocks["event"] = ev
    hb = halt_block(x.halt, x.now, float(cfg["gates"]["halt_pause_min"]))
    if hb:
        blocks["halt"] = hb
    if x.expiry_day and x.now >= expiry_no_open_from(x.clock):
        blocks["expiry-day"] = expiry_no_open_from(x.clock).strftime("%H:%M")
    paused_until = shock_until(x.two, cfg, x.now, float(cfg["gates"]["shock_pause_min"]))
    _, sigs = find_signals(x.two, tape, x.marks, cfg)
    rec["signals"] = []
    outcomes: list[SignalOutcome] = []
    entered: SignalOutcome | None = None
    cc = {**cfg["contract"], "quote_max_age_s": cfg["feeds"]["quote_max_age_s"]}
    for sig in sigs:
        if entered is not None:
            break
        if (root, sig.bar_end, sig.setup, sig.side) in x.acted:
            rec["signals"].append({"setup": sig.setup, "side": sig.side, "already": True})
            continue
        quotes: Sequence[chain.Quote] = x.quotes if x.quotes is not None else []
        chain_ok = x.quotes is not None
        atm = min(
            (q for q in quotes if q.contract.side == sig.side and q.iv),
            key=lambda q: abs(q.contract.strike - tape.close),
            default=None,
        )
        iv = atm.iv if atm else None
        g = setups.gate(
            sig,
            tape,
            x.spy,
            x.marks,
            session.remaining_move(tape.close, iv, x.now, x.clock),
            cfg["gates"],
        )
        if paused_until is not None and tape.word != "shock":
            g.add("shock", False, {"word": tape.word, "paused_until": paused_until.strftime("%H:%M")})
        for k, v in blocks.items():
            g.add(k, False, v)
        choice = chain.pick(
            quotes, root, sig.side, x.expiry, tape.close, x.now, cc, x.open_interest, set(x.held), x.late
        )
        g.add("contract", choice.quote is not None, choice.reasons)
        one: dict[str, Any] = {
            "setup": sig.setup,
            "side": sig.side,
            "level": sig.level.name,
            "entry": sig.entry,
            "gates": g.as_json(),
            **_logged_refusal(g, sig, root, x.expiry, choice, chain_ok, x),
        }
        out = SignalOutcome(sig, g, choice, one, g.ok and choice.quote is not None and choice.quote.ask is not None)
        outcomes.append(out)
        rec["signals"].append(one)
        if out.ok:
            entered = out
    rec["action"] = "entered" if entered else ("signal-refused" if sigs else "no-setup")
    return BarDecision(rec, outcomes, entered, sigs)


def _logged_refusal(*a: Any) -> dict[str, Any]:
    try:
        return refusal(*a)
    except Exception as e:
        return {"log_fault": e.__class__.__name__}  # no `reason`: the review counts it unlogged


def refusal(
    g: setups.Gates,
    sig: setups.Signal,
    root: str,
    expiry: dt.date,
    choice: chain.Choice,
    chain_ok: bool,
    x: BarInputs,
) -> dict[str, Any]:
    """The decision log's account of one signal: the contract it would have bought, and when refused, the first gate that
    refused it (REASON_ORDER) as a code, every gate that refused it, and the numbers against the first. Logging only:
    nothing here decides anything."""
    contract = (
        chain.contract_detail(choice.quote)
        if choice.quote is not None
        else {k: choice.miss[k] for k in ("expiry", "modelled", "delta")}
        if choice.miss is not None
        else {"expiry": expiry.isoformat(), "modelled": None, "delta": None}
    )
    out: dict[str, Any] = {"contract": contract, "reason": None, "failed": [], "why": {}}
    if choice.quote is None and choice.miss is not None:
        out["contract_miss"] = {**choice.miss, "candidates": sum(choice.reasons.values())}
    failed: list[str] = [k for k in REASON_ORDER if k in g.checks and not g.checks[k][0]]
    failed += [k for k in g.failed if k not in failed]
    if not failed:
        return out
    first = failed[0]
    value = g.checks[first][1]
    gc = x.cfg["gates"]
    why: dict[str, Any] = dict(x.block_why.get(first, {}))
    code = REASON_CODE.get(first, first)
    if first == "event":
        why = {"event": value}
    elif first == "halt":
        why = {"state": value}
    elif first == "expiry-day":
        why = {"no_open_from": value}
    elif first == "trend":
        why = dict(value) if isinstance(value, Mapping) else {}
    elif first == "extension":
        why = {"atr": value, "max": float(gc["max_extension_atr"])}
    elif first == "room":
        why = {
            "multiple": value.get("multiple") if isinstance(value, Mapping) else None,
            "min": float(gc["min_room_multiple"]),
        }
    elif first == "reach":
        nxt = setups.next_level(sig.side, sig.entry, x.marks, sig.level.price)
        why = {"distance": None if nxt is None else round(abs(nxt.price - sig.entry), 4), "remaining_move": value}
        if value is None and not chain_ok:  # no chain, so no volatility, so no reach: the chain is the cause
            code = "chain-unavailable"
    elif first == "shock":
        why = dict(value) if isinstance(value, Mapping) else {"word": value}
    elif first == "contract":
        if not chain_ok:
            code = "chain-unavailable"
        elif choice.miss is not None:
            code = str(choice.miss["reason"])
            # the miss's numbers; its `codes` stay in `contract_miss` alone: `why.codes` is the `off` gate's list
            why = {k: v for k, v in choice.miss.items() if k not in ("reason", "expiry", "modelled", "delta", "codes")}
            if code == "delta-below-floor":
                why["delta"] = choice.miss.get("delta")
        else:
            code = next(iter(choice.reasons), "no-contract-of-the-expiry")
        why["candidates"] = sum(choice.reasons.values()) if choice.miss is not None else 0
    out |= {"reason": code, "failed": failed, "why": why}
    return out


# ---------------------------------------------------------------- the exit rules
@dataclass(frozen=True)
class ExitInputs:
    now: dt.datetime
    side: str  # call | put
    fill: float
    filled_at: dt.datetime
    breakeven: bool
    invalidation: float
    next_level: float | None
    bid: float | None
    quote_age_s: float | None
    bars: Sequence[regime.Bar]
    tape: regime.Tape | None
    stalled: bool
    day_pnl: float
    day_loss_latch: float
    flatten: dt.datetime
    target_resting: bool = False  # the engine's trade has no resting target: the target is a software exit
    bars_ok: bool = True  # market-data's verdict on this root's bars; false is treated as a stalled stock feed


def exit_reason(x: ExitInputs, cfg: Mapping[str, Any]) -> str | None:
    """The first exit rule that applies, in the registered order."""
    ex = cfg["exits"]
    if x.now >= x.flatten:
        return "flatten"
    if x.day_pnl <= -x.day_loss_latch:
        return "day-loss"
    if x.bid is None or x.quote_age_s is None or x.quote_age_s > float(cfg["feeds"]["blind_exit_s"]):
        return "blind"
    if x.stalled or not x.bars_ok:
        return "stock-feed-stalled"
    s = 1 if x.side == "call" else -1
    last = next((b for b in reversed(x.bars) if b.end > x.filled_at), None)
    if last is not None and (last.c - x.invalidation) * s < 0:
        return "chart"
    stop = x.fill if x.breakeven else x.fill * (1 - float(ex["premium_stop_pct"]) / 100)
    if x.bid <= stop + 1e-9:
        return "breakeven" if x.breakeven else "premium"
    if x.now - x.filled_at >= dt.timedelta(minutes=float(ex["time_stop_min"])) and x.bid <= x.fill + 1e-9:
        return "time"
    if (
        ex.get("take_profit_at_next_level")
        and x.next_level is not None
        and x.tape is not None
        and (x.tape.close - x.next_level) * s >= 0
    ):
        return "next-level"
    if not x.target_resting and x.bid >= x.fill * (1 + float(ex["target_pct"]) / 100) - 1e-9:
        return "target"
    return None


# ---------------------------------------------------------------- the SessionDecider for golden replays
def _f(v: Any) -> float:
    return float(v)


def _minute_rows(bars: Sequence[Any]) -> list[dict[str, Any]]:
    return [{"t": b.t.isoformat(), "o": _f(b.o), "h": _f(b.h), "l": _f(b.low), "c": _f(b.c), "v": b.v} for b in bars]


def _option_quote(root_plan: Mapping[str, Mapping[str, Any]], occ: str, q: ReplayQuote) -> chain.Quote | None:
    c = chain.parse_occ(occ)
    if c is None:
        return None
    bid, ask = _f(q.bid), _f(q.ask)
    bid_n = bid if bid > 0 else None
    ask_n = ask if ask > 0 else None
    if bid_n is not None and ask_n is not None and bid_n > ask_n:
        bid_n = ask_n = None  # a crossed quote is no quote
    info = root_plan.get(occ, {})
    return chain.Quote(c, bid_n, ask_n, q.t, None, None, float(info.get("volume", 0) or 0), False, True)


# ---------------------------------------------------------------- the replay's labels for registered decision changes
# QD-DEC-0001 (quantdesk-research) registers the port's deliberate decision changes. The replay trace names one on a name
# as an execution note keyed by the name only when it altered that bar's decision: the trace rows the bar records with
# the change in force differ from the rows it records with the change undone (its gate passed, or production's rule in
# its place). The harness reads a label as "a registered change was in play" on that name for the whole session, so a
# label on a bar the change did not decide would hide a real difference; a label never excuses one (QD-EXP-0002).
# Replay only: the runner calls `decide_bar`, never this.
DECISION_CHANGE_CODES: Final = ("shock_pause", "halt_pause", "expiry_cutoff", "quote_max_age", "macro_row_fail_closed")
PRODUCTION_QUOTE_MAX_AGE_S: Final = 60.0  # the 60-second stale-flat limit that `quote_max_age_s` replaces (QD-DEC-0001)

# What a bar records in the trace: its signals and its entry decision (none without a signal).
TraceRows = tuple[tuple[ReplaySignal, ...], EntryDecision | None]


def trace_rows(dec: BarDecision, x: BarInputs) -> TraceRows:
    """The trace rows of one name's bar, as its decision line records them.

    Signals: those `decide_bar` recorded, which stop at the one entered (a signal after it was never weighed). The entry
    decision answers the entered signal, else the first refused one, with the first refusal code in `REASON_ORDER`;
    production records a stop and a target only for an order it sent, so a refused decision carries neither."""
    if not x.two:
        return (), None
    at = x.two[-1].end
    shown = dec.signals[: len(dec.rec.get("signals", []))]
    sigs = tuple(ReplaySignal(x.root, f"{s.setup}_{s.side}_{s.level.name.lower()}", at) for s in shown)
    if not dec.signals:
        return sigs, None
    first = dec.entered or (dec.outcomes[0] if dec.outcomes else None)
    sig = first.sig if first else dec.signals[0]
    nxt = setups.next_level(sig.side, sig.entry, x.marks, sig.level.price)
    entered = dec.entered is not None
    return sigs, EntryDecision(
        x.root,
        at,
        entered,
        "entered" if entered else _first_reason(dec),
        "long" if sig.side == "call" else "short",
        _dec(sig.entry),
        _dec(sig.invalidation) if entered else None,
        None if nxt is None or not entered else _dec(nxt.price),
    )


def _malformed_event(value: Any) -> bool:
    """The event gate refused on a row it cannot read: the fail-closed rule (#725), not production's own blackout."""
    v = str(value)
    return v.startswith("macro-malformed") or v == "earnings-malformed"


def _in_play(dec: BarDecision) -> list[str]:
    """The registered changes whose gate refused at least one weighed signal on this bar, in `DECISION_CHANGE_CODES`
    order. Only these can have altered the decision; each is then tried undone."""
    found: set[str] = set()
    for o in dec.outcomes:
        checks = o.gates.checks
        shock = checks.get("shock")
        if shock is not None and not shock[0] and isinstance(shock[1], Mapping) and "paused_until" in shock[1]:
            found.add("shock_pause")  # the pause after a shock bar; a shock bar itself is production's own gate
        if "halt" in checks and not checks["halt"][0]:
            found.add("halt_pause")
        if "expiry-day" in checks and not checks["expiry-day"][0]:
            found.add("expiry_cutoff")
        if o.choice.reasons.get("stale-quote", 0):
            found.add("quote_max_age")
        if "event" in checks and not checks["event"][0] and _malformed_event(checks["event"][1]):
            found.add("macro_row_fail_closed")
    return [c for c in DECISION_CHANGE_CODES if c in found]


def _readable_rows(x: BarInputs) -> tuple[list[Mapping[str, Any]], list[Mapping[str, Any]]]:
    """The event rows production would have read: those the fail-closed rule refuses are dropped (the paper desk skipped
    such a row and traded through it, #725); every other row still closes what it closes."""
    gates, idx = x.cfg["gates"], x.cfg["contract"]["index_names"]
    macro = [e for e in x.macro if not _malformed_event(session.event_block(x.now, x.root, [e], [], gates, idx))]
    earnings = [r for r in x.earnings if not _malformed_event(session.event_block(x.now, x.root, [], [r], gates, idx))]
    return macro, earnings


def _undone(x: BarInputs, codes: Sequence[str]) -> BarInputs:
    """The same bar with these registered changes undone: their gates passed, production's 60 s quote limit."""
    cfg: dict[str, Any] = dict(x.cfg)
    changes: dict[str, Any] = {}
    if "shock_pause" in codes:
        cfg["gates"] = {**cfg["gates"], "shock_pause_min": 0}  # a pause of no length: the shock bar's own gate stays
    if "quote_max_age" in codes:
        cfg["feeds"] = {**cfg["feeds"], "quote_max_age_s": PRODUCTION_QUOTE_MAX_AGE_S}
    if "halt_pause" in codes:
        changes["halt"] = HaltState(False)
    if "expiry_cutoff" in codes:
        changes["expiry_day"] = False
    if "macro_row_fail_closed" in codes:
        changes["macro"], changes["earnings"] = _readable_rows(x)
    return dataclasses.replace(x, cfg=cfg, **changes)


def decision_change_codes(x: BarInputs, dec: BarDecision) -> list[str]:
    """The registered decision changes that altered this bar's decision, once each, in `DECISION_CHANGE_CODES` order.

    A change in play (its gate refused a weighed signal) is named when the bar's trace rows with it undone differ from
    the rows `dec` records. A change that refused only after another gate had already decided (an open position, a
    latch, an earlier gate in `REASON_ORDER`), or a quote limit under which the same decision is reached on another
    contract, alters nothing and is not named. Of two changes that both refused, the first in `REASON_ORDER` is the
    recorded reason, so undoing it alone alters the rows and it is named. `future_dated_quote` is never named: the
    replay reads only quotes stamped at or before the decision (`_chain_at`), so that refusal cannot occur here."""
    codes = _in_play(dec)
    if not codes:
        return []
    actual = trace_rows(dec, x)
    return [c for c in codes if trace_rows(decide_bar(_undone(x, [c])), x) != actual]


class OptionsCloneDecider:
    """`SessionDecider` of quantdesk-research for the options clone.

    `inputs.plan` (see docs/replay-inputs.md) holds what the engine recorded for the day:
      names            ranked roots
      marks            {root: [{name, price, strong}]}   levels as marked before the open
      expiry           {root: "YYYY-MM-DD"}
      contracts        {OCC: {volume, open_interest}}
      macro, earnings  the event rows the engine read
      halts            {root: {halted, halted_at, resumed_at}}  (absent: not halted)
      half_day         bool, from the broker calendar
      expiry_days      [root, ...] names whose expiry for the day is its last trading day
      state_blocks     {root: {"HH:MM": {block: value}}}  the state blocks the runner held at each bar end (a kill
                       switch, an open position, a latch, a pause, a cooldown, a stalled feed), as its decision
                       lines recorded them; absent: no block held
    `inputs.bars[root]` are 1-minute bars (SPY included); `inputs.quotes[OCC]` are the option quotes over the day.
    A replay has no fills, so the blocks the runner derived from them come in with the plan (`state_blocks`), and a bar
    with no recorded block is decided as if the engine were free to enter. Each bar is decided at its end plus
    `LAST_MINUTE_GRACE`, an upper bound on production's decision instant, on each contract's latest quote stamped at or
    before that instant (`_chain_at`); the trace rows are `trace_rows`, the labels `decision_change_codes`."""

    def __init__(self, cfg: Mapping[str, Any]) -> None:
        self.cfg = cfg

    def decide(self, inputs: SessionInputs) -> TraceData:
        cfg, plan = self.cfg, inputs.plan
        day = inputs.session
        ck = session.clock(day.isoformat(), cfg["day"], bool(plan.get("half_day", False)))
        names = [str(n) for n in plan.get("names", [])]
        marks = {
            r: tuple(setups.Mark(str(m["name"]), float(m["price"]), bool(m.get("strong", False))) for m in ms)
            for r, ms in dict(plan.get("marks", {})).items()
        }
        expiry = {r: dt.date.fromisoformat(str(v)) for r, v in dict(plan.get("expiry", {})).items()}
        contracts_info: Mapping[str, Mapping[str, Any]] = plan.get("contracts", {})
        oi = {k: float(v.get("open_interest", 0) or 0) for k, v in contracts_info.items()}
        macro = [dict(r) for r in plan.get("macro", [])]
        earnings = [dict(r) for r in plan.get("earnings", [])]
        expiry_days = set(plan.get("expiry_days", []))
        halts = dict(plan.get("halts", {}))
        state_blocks = {str(r): dict(v) for r, v in dict(plan.get("state_blocks", {})).items()}
        minutes = {r: regime.minute_bars(_minute_rows(bs), day) for r, bs in inputs.bars.items()}
        width = int(cfg["bars"]["minutes"])
        ends = sorted({b.end for r in names if r in minutes for b in regime.resample(minutes[r], width, ck.close)})
        cands = tuple(Candidate(r, i + 1) for i, r in enumerate(names))
        sigs_out: list[ReplaySignal] = []
        entries: list[EntryDecision] = []
        notes: list[ExecutionNote] = []
        acted: set[tuple[str, str, str, str]] = set()
        b = cfg["bars"]
        for end in ends:
            now = end + LAST_MINUTE_GRACE
            if not ck.first_entry <= now <= ck.last_entry + LAST_MINUTE_GRACE:
                continue
            bars: dict[str, list[regime.Bar]] = {}
            tapes: dict[str, regime.Tape] = {}
            for r in {*names, "SPY"}:
                two = regime.resample(minutes.get(r, []), width, now, LAST_MINUTE_GRACE)
                bars[r] = two
                t = regime.read(
                    two,
                    int(b["atr_period"]),
                    int(b["ema_fast"]),
                    int(b["ema_slow"]),
                    float(cfg["gates"]["shock_bar_atr"]),
                )
                if t is not None:
                    tapes[r] = t
            late = now.astimezone(NEW_YORK).strftime("%H:%M") >= str(cfg["contract"]["late_from"])
            for root in names:
                two = bars.get(root, [])
                if not two or two[-1].end != end or root not in marks or root not in expiry:
                    continue
                tape = tapes.get(root)
                held: frozenset[str] = frozenset()
                quotes = _chain_at(inputs, contracts_info, root, expiry[root], tape.close if tape else 0.0, now)
                h = halts.get(root)
                halt = (
                    HaltState(False)
                    if h is None
                    else HaltState(
                        bool(h.get("halted")),
                        dt.datetime.fromisoformat(h["halted_at"]) if h.get("halted_at") else None,
                        dt.datetime.fromisoformat(h["resumed_at"]) if h.get("resumed_at") else None,
                    )
                )
                held_blocks = dict(state_blocks.get(root, {}).get(end.astimezone(NEW_YORK).strftime("%H:%M"), {}))
                x = BarInputs(
                    now,
                    root,
                    two,
                    tape,
                    tapes.get("SPY"),
                    marks[root],
                    expiry[root],
                    root in expiry_days,
                    quotes,
                    oi,
                    held,
                    frozenset(acted),
                    {str(k): str(v) for k, v in held_blocks.items()},
                    {},
                    halt,
                    macro,
                    earnings,
                    ck,
                    cfg,
                    late,
                )
                dec = decide_bar(x)
                if dec.entered is not None:
                    s = dec.entered.sig
                    acted.add((root, s.bar_end, s.setup, s.side))
                rows, entry = trace_rows(dec, x)
                sigs_out += rows
                if entry is not None:
                    entries.append(entry)
                    if entry.enter:
                        notes.append(ExecutionNote(root, "option_resting_stop"))
                    elif entry.reason == "stale_quote":
                        notes.append(ExecutionNote(root, "blocking_quote_check"))
                    elif entry.reason == "expiry_day_cutoff":
                        notes.append(ExecutionNote(root, "flat_deadline"))
                    notes += [ExecutionNote(root, code) for code in decision_change_codes(x, dec)]
        return TraceData(ENGINE, day, cands, tuple(sigs_out), tuple(entries), tuple(notes))


def _dec(x: float) -> Decimal:
    return Decimal(repr(round(float(x), 6)))


def _first_reason(dec: BarDecision) -> str:
    for o in dec.outcomes:
        r = o.one.get("reason")
        if r:
            return str(r).replace("-", "_")
    return "refused"


def _chain_at(
    inputs: SessionInputs,
    info: Mapping[str, Mapping[str, Any]],
    root: str,
    expiry: dt.date,
    spot: float,
    now: dt.datetime,
) -> list[chain.Quote] | None:
    """The chain as the recorded option quotes show it at `now`: each contract's latest quote at or before `now`, with
    the delta and volatility worked out from its mid as the session does."""
    rows: list[chain.Quote] = []
    for occ, qs in inputs.quotes.items():
        c = chain.parse_occ(occ)
        if c is None or c.root != root or c.expiry != expiry:
            continue
        # Only quotes that existed when the bar was decided: a quote stamped later had not arrived. Reaching ahead
        # (it once took quotes up to 3 s later) handed the gate a quote it then refused as future-dated, so on a dense
        # tape every entry was refused where production had used the quote before it.
        past = [q for q in qs if q.t <= now]
        if not past:
            continue
        got = _option_quote(info, occ, max(past, key=lambda q: q.t))
        if got is not None:
            rows.append(got)
    if not rows:
        return None
    return chain.with_model(rows, spot, now) if spot > 0 and math.isfinite(spot) else rows
