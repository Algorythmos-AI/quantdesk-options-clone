# Mirrors quantdesk-research@cdc4ba0a src/quantdesk_research/replay/protocol.py (the SessionDecider contract); changes: none to the types. A test compares it with the installed original, so the two cannot drift.
"""The contract between this repository and the engine repositories.

An engine implements `SessionDecider`: a pure function from the recorded inputs of one session to a `DecisionTrace`.
Pure means: the same inputs give the same trace, and the call reads no clock, network, file, or environment.
The harness runs it twice and refuses an engine whose two traces differ.

A trace has four decision fields and one execution field:

  candidates         the ranked names the engine considered for the day
  signals            each signal the engine saw, with its code and bar time
  entries            each entry decision: enter or not, side, the reason code, and the entry, stop and target levels
  execution_notes    where the order path (the gateway) differs from the paper desk, under a code registered in the
                     QD-DEC-0001 record. Quantity is an execution field and is not in a trace.

A name may produce several signals and several entry decisions in one session (a refused signal, a later attempt).
A signal is identified by (key, code, at) and an entry decision by (key, at); each must be unique within a trace.

`key` is an opaque, stable id the engine gives a candidate. It may embed a symbol, so a key is never printed in a
report or a log line (it stays inside a trace).
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Protocol, runtime_checkable

STOCK_FEED = "sip"
OPTION_FEED = "opra"
ALLOWED_FEEDS: Mapping[str, str] = {"stocks": STOCK_FEED, "options": OPTION_FEED}


@dataclass(frozen=True)
class Bar:
    t: dt.datetime  # bar start, timezone-aware
    o: Decimal
    h: Decimal
    low: Decimal
    c: Decimal
    v: int


@dataclass(frozen=True)
class Quote:
    t: dt.datetime  # timezone-aware
    bid: Decimal
    ask: Decimal
    bid_size: int
    ask_size: int


@dataclass(frozen=True)
class SessionInputs:
    engine: str
    session: dt.date  # the New York session date
    feeds: Mapping[str, str]  # {"stocks": "sip", "options": "opra"}, as the manifest names them
    bars: Mapping[str, tuple[Bar, ...]]
    quotes: Mapping[str, tuple[Quote, ...]]
    plan: Mapping[str, Any]  # the day's plan, passed through to the engine as recorded


@dataclass(frozen=True)
class Candidate:
    key: str
    rank: int


@dataclass(frozen=True)
class Signal:
    key: str
    code: str
    at: dt.datetime


@dataclass(frozen=True)
class EntryDecision:
    key: str
    at: dt.datetime  # the bar time of the signal this decision answers (the decision time when there was no signal)
    enter: bool
    reason: str  # a lowercase snake code
    side: str | None = None  # "long" or "short" when enter
    entry_level: Decimal | None = None
    stop_level: Decimal | None = None
    target_level: Decimal | None = None


@dataclass(frozen=True)
class ExecutionNote:
    key: str
    code: str  # must be registered in QD-DEC-0001


@runtime_checkable
class DecisionTrace(Protocol):
    @property
    def engine(self) -> str: ...
    @property
    def session(self) -> dt.date: ...
    @property
    def candidates(self) -> Sequence[Candidate]: ...
    @property
    def signals(self) -> Sequence[Signal]: ...
    @property
    def entries(self) -> Sequence[EntryDecision]: ...
    @property
    def execution_notes(self) -> Sequence[ExecutionNote]: ...


class SessionDecider(Protocol):
    def decide(self, inputs: SessionInputs) -> DecisionTrace: ...


@dataclass(frozen=True)
class TraceData:
    """A plain trace. The reference trace is one; an engine may return its own type that satisfies the protocol."""

    engine: str
    session: dt.date
    candidates: tuple[Candidate, ...] = ()
    signals: tuple[Signal, ...] = ()
    entries: tuple[EntryDecision, ...] = ()
    execution_notes: tuple[ExecutionNote, ...] = field(default_factory=tuple)


def freeze(trace: DecisionTrace) -> TraceData:
    """Copy any object satisfying the protocol into an immutable TraceData."""
    return TraceData(
        trace.engine,
        trace.session,
        tuple(trace.candidates),
        tuple(trace.signals),
        tuple(trace.entries),
        tuple(trace.execution_notes),
    )
