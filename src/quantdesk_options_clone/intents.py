"""The engine's only way to trade: order intents posted to the execution gateway's intent server.

An intent is a document of core's `intent` contract (`asset_class: option`, `occ` set). Its id is derived from its
terms by `quantdesk_core.ids.intent_id_for`, so sending the same decision twice sends the same id and the gateway
compares the terms of a duplicate (H3). The engine never talks to a broker: this module and `HttpGateway` are the whole
order path. Execution's published API (quantdesk-execution docs/engine-api.md) is what `HttpGateway` speaks.

  entry     a limit buy, one bar of time to live, `protection.stop_price` at the premium-stop level: the gateway rests a
            single-leg stop at the broker once the entry fills (C2)
  protect   a stop sell for a lot whose resting stop is missing (#716)
  exit      a collared limit sell: marketable, but never further than the collar from the bid it was priced on
  flatten   the same sell for a forced close (flatten deadline, expiry day); `DNE_EXPIRY` asks the gateway to also send
            the do-not-exercise instruction for a contract that expires today (H8)
"""

from __future__ import annotations

import datetime as dt
import math
import re
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Final, Protocol

import httpx
from pydantic import SecretStr
from quantdesk_core import contracts, ids
from quantdesk_core.clock import ET
from quantdesk_core.publish import KEY_HEADER, SIG_HEADER, TS_HEADER, sign

from quantdesk_options_clone import chain

ENGINE: Final = "options_clone"
STOCK_ROOT_RE: Final = re.compile(r"[A-Z][A-Z0-9.]{0,9}")
REASON_RE: Final = re.compile(r"[A-Z0-9_]{2,32}")
DNE_REASON: Final = "DNE_EXPIRY"
PASSING_CODES: Final = frozenset({"BROKER_UNREADABLE", "EXIT_FAILED"})
STOP_ALREADY_THERE: Final = frozenset({"STOP_NOT_RAISED"})

# Refusals the gateway answers before any order of the intent reaches the broker (quantdesk-execution gateway.py `_submit`
# up to `oms.open_trade` for an entry, `_manage` up to `move_stop`'s first send for a protect and up to the DNE
# instruction for an exit or flatten; read at quantdesk-execution a6a63cf). Such an id sent nothing, so it does not count
# toward the day's orders. Exact codes only: anything else (BROKER_REJECTED_*, NOT_PLACED, SEND_FAILED, EXIT_FAILED,
# DUPLICATE_TERMS_DIFFER, OUTCOME_UNKNOWN, STOP_MOVE_*, JOURNAL_FAILURE and the lease codes, which the gateway may also give
# for an error after the send, a code this list does not know, or no code at all) counts.
_REFUSED_ON_ARRIVAL: Final = frozenset(
    {
        "NOT_JSON",
        "NOT_AN_OBJECT",
        "INTENT_INVALID",
        "BODY_TOO_LARGE",
        "ENGINE_NOT_AUTHENTICATED",
        "ENGINE_UNKNOWN",
        "ACCOUNT_REF_MISMATCH",
        "INTENT_NOT_TODAY",
        "ID_MALFORMED",
        "ID_ENGINE_MISMATCH",
        "ID_TERMS_MISMATCH",
        "ID_NOT_CANONICAL",
        "ID_BAD_ENGINE",
        "ID_BAD_DATE",
        "ID_BAD_LEG",
        "ID_BAD_SEQ",
    }
)
_ENTRY_GUARD: Final = frozenset(
    {
        # arming and the account
        "NOT_ARMED",
        "ARM_NOT_STARTED",
        "ARM_EXPIRED",
        "ARM_INVALID",
        "ENV_MISMATCH",
        "CLOCK_NAIVE",
        "ACCOUNT_UNREADABLE",
        "ACCOUNT_NOT_TRADABLE",
        "ACCOUNT_FACTS_MISMATCH",
        "ACCOUNT_MISMATCH",
        "ACCOUNT_DENYLISTED",
        "ACCOUNT_IS_PAPER",
        "ACCOUNT_REF_NOT_ALLOWED",
        "DISARMED_LATCH",
        "DISARMED_JOURNAL_FAILURE",
        "DISARMED_RECONCILE_MISMATCH",
        "DISARMED_CLOCK_SKEW",
        "DISARMED_ENTITLEMENT_LOST",
        "DISARMED_CONTRACT_MISMATCH",
        "DISARMED_ARM_SOURCE_UNREACHABLE",
        "DISARMED_OWNER",
        # pauses, kill and state
        "ENTITLEMENT_LOST",
        "PAGE_LOST",
        "KILL_1",
        "KILL_2",
        "KILL_3",
        "KILL_UNREADABLE",
        "MARKET_WIDE_HALT",
        "ENGINE_HEARTBEAT_LOST",
        "LATCH_DAY",
        "LATCH_WEEK",
        "LATCH_CORRELATED",
        "LATCH_ENGINE",
        # standing latches: they stay until the owner removes the file, so refused entries must not use up the cap
        "LATCH_UNPROTECTED",
        "LATCH_STOP_SLIPPAGE",
        "LEASE_NOT_HELD",
        "RECONCILE_UNCLEAN",
        "BROKER_VIEW_STALE",
        "BROKER_CLOCK_STALE",
        # time, quote and size
        "CALENDAR_NOT_COVERED",
        "MARKET_CLOSED",
        "OUTSIDE_ENTRY_WINDOW",
        "EXPIRY_NO_OPENINGS",
        "QUOTE_MISSING",
        "QUOTE_STALE",
        "QUOTE_FUTURE_DATED",
        "QUOTE_BEFORE_OPEN",
        "QUOTE_FEED_NOT_ALLOWED",
        "QUOTE_NOT_USABLE",
        "QUOTE_CROSSED_OR_LOCKED",
        "SPREAD_TOO_WIDE",
        "PRICE_COLLAR",
        "HALTED",
        "SIZE_ZERO",
        "MAX_POSITIONS",
        "CONCENTRATION",
        "ORDER_RATE",
        "MARGIN_DEFICIT",
        "MARGIN_UNREADABLE",
        "ALREADY_HELD",
        "ENTRY_WITHOUT_PROTECTION",
        "ENTRY_STOP_NOT_BELOW",
        "ENTRY_STOP_LIMIT_ABOVE_STOP",
        "ENTRY_STOP_AT_BID",  # execution G-D5: the stop, as sent, is not below the bid; refused before any send
        "ENTRY_NOT_A_BUY",
    }
)
REFUSED_BEFORE_SEND: Final = {
    "entry": _REFUSED_ON_ARRIVAL | _ENTRY_GUARD,
    # BROKER_UNREADABLE and LEASE_* are passing for these kinds: the same id is posted again and the gateway runs it then,
    # so it may still send; the lease is also checked after an exit's do-not-exercise instruction may have gone out
    "protect": _REFUSED_ON_ARRIVAL | {"NO_TRADE", "NOT_OPEN", "STOP_NOT_RAISED"},
    "exit": _REFUSED_ON_ARRIVAL | {"NO_TRADE"},
    "flatten": _REFUSED_ON_ARRIVAL | {"NO_TRADE"},
}


def refused_before_send(kind: str, codes: tuple[str, ...]) -> bool:
    """True when a refusal of an intent of `kind` with these codes sent nothing towards the broker. Every code must be
    one the gateway gives before sending; no code, or any code not listed, is taken as sent (fail closed)."""
    allowed = REFUSED_BEFORE_SEND.get(kind, frozenset())
    return bool(codes) and all(c in allowed for c in codes)


class GatewayError(RuntimeError):
    """The gateway could not be asked, or answered something this client cannot read."""


class GatewayUnknown(GatewayError):
    """A send whose outcome is not known (timeout, lost answer). Never read as "not placed" (C1): resolve it by the
    intent's id, or send the identical intent again (same terms, same id)."""


class RecordUnreadable(GatewayError):
    """An intent's own record came and cannot be read as it is. `known` is what it still says without the lists that cannot be
    read; None when that cannot be told either. `ended`: the intent has ended, and its legs, read whole, say how: only its
    codes are missing."""

    def __init__(self, known: IntentStatus | None = None, ended: bool = False) -> None:
        super().__init__("intent record unreadable")
        self.known = known
        self.ended = ended


@dataclass(frozen=True)
class Ack:
    status: str  # accepted | duplicate | already_protected | refused
    intent_id: str
    code: str = ""  # the first refusal code, "" when accepted
    codes: tuple[str, ...] = ()
    flat: bool | None = None  # an exit or flatten accepted with flat false could not go out yet: read the intent

    @property
    def refused(self) -> bool:
        return self.status == "refused"

    @property
    def passing(self) -> bool:
        """A refusal that is only passing: an exit, flatten or protect refused for one of these is run again when the same
        intent is re-posted (re-signed), so the engine re-posts it unchanged instead of widening the collar."""
        return self.refused and any(c in PASSING_CODES or c.startswith("LEASE_") for c in self.codes)


@dataclass(frozen=True)
class ProtectionView:
    state: str = "none"  # none | resting | missing | filled | given_up
    filled_qty: int = 0
    avg_fill_price: float | None = None
    filled_at: str | None = None


@dataclass(frozen=True)
class IntentStatus:
    intent_id: str
    state: str  # unknown | pending | working | filled | partially_filled | cancelled | expired | rejected | unresolved
    filled_qty: int = 0
    avg_fill_price: float | None = None
    filled_at: str | None = None
    code: str = ""
    protection: ProtectionView = ProtectionView()
    codes: tuple[str, ...] = ()
    answer: str = ""  # the answer the intent got: accepted | refused | unknown | already_protected
    # An entry whose trade the gateway closed itself (its flatten at the expiry cut-off, at the session's end or on a
    # kill): the contracts those legs sold and their average price. None for any other close and for every other intent.
    gateway_close: tuple[int, float | None] | None = None

    @property
    def terminal(self) -> bool:
        return self.state in ("filled", "cancelled", "expired", "rejected", "unresolved")


@dataclass(frozen=True)
class HeldPosition:
    symbol: str
    qty: int
    asset_class: str = "option"
    mark: float | None = None
    ours: bool = False
    protected: bool = False
    intent_id: str = ""
    mark_at: dt.datetime | None = None  # when the gateway read the mark from the broker


@dataclass(frozen=True)
class AccountView:
    """The account as the gateway reads it (GET /reconcile)."""

    as_of: dt.datetime
    armed: bool
    ok: bool
    ledger_ok: bool
    positions: tuple[HeldPosition, ...]
    unknown_positions: tuple[str, ...]
    kill_state: int = 0
    entries_off_codes: tuple[str, ...] = ()
    kill_unreadable: bool = False
    positions_read_at: dt.datetime | None = None  # the gateway's last good broker positions read; None: not known

    def held(self) -> set[str]:
        return {p.symbol for p in self.positions if p.qty}

    def marks(self) -> dict[str, float]:
        return {p.symbol: p.mark for p in self.positions if p.qty and p.mark is not None}

    def marks_read_at(self) -> dict[str, dt.datetime]:
        """The times of `marks()`: the same rows, so an empty row never lends its newer time."""
        return {p.symbol: p.mark_at for p in self.positions if p.qty and p.mark is not None and p.mark_at is not None}


class Gateway(Protocol):
    def submit(self, intent: Mapping[str, Any]) -> Ack: ...
    def status(self, intent_id: str) -> IntentStatus: ...
    def account(self) -> AccountView: ...
    def reconcile(self) -> Reconcile: ...
    def heartbeat(self) -> bool: ...


# ---------------------------------------------------------------- building intents
def price(x: float) -> float:
    """A price to the cent, never below a cent."""
    return max(round(float(x), 2), 0.01)


def collared_limit(reference: float, collar_pct: float) -> float:
    """The limit of a sell priced on `reference` (the bid): marketable for any fill down to the collar, and no lower."""
    return price(reference * (1 - collar_pct / 100))


def reason(prefix: str, what: str = "", attempt: int = 0) -> str:
    """`ENTRY_RETEST`, `EXIT_STOCK_FEED_STALLED`, `PROTECT_R2`: a code the schema accepts, 32 characters at most. A
    resend of the same decision with a different price or quantity is a different intent; `attempt` keeps a resend of
    the same terms distinguishable when the first one ended."""
    body = "_".join(x for x in (prefix, re.sub(r"[^A-Z0-9]+", "_", what.upper()).strip("_")) if x)
    tail = f"_R{attempt}" if attempt else ""
    code = body[: 32 - len(tail)] + tail
    if not REASON_RE.fullmatch(code):
        raise ValueError("reason code")
    return code


def build_intent(
    *,
    account_ref: str,
    session: dt.date,
    root: str,
    occ: str,
    kind: str,
    side: str,
    qty: int,
    order_type: str,
    limit_price: float | None,
    stop_price: float | None,
    tif: str,
    ttl_s: int | None,
    protection_stop: float | None,
    max_loss_usd: float,
    decision_price: float,
    decision_ts: dt.datetime,
    reason_code: str,
    now: dt.datetime,
) -> dict[str, Any]:
    """One intent document, id derived and contract-checked. Raises ContractError for anything the contract refuses."""
    doc: dict[str, Any] = {
        "schema": "quantdesk/intent@1",
        "engine": ENGINE,
        "account_ref": account_ref,
        "asset_class": "option",
        "symbol": root,
        "occ": occ,
        "side": side,
        "kind": kind,
        "order": {
            "type": order_type,
            "limit_price": None if limit_price is None else price(limit_price),
            "stop_price": None if stop_price is None else price(stop_price),
            "tif": tif,
            "ttl_s": ttl_s,
        },
        "qty": qty,
        "protection": None
        if protection_stop is None
        else {"stop_price": price(protection_stop), "stop_limit_price": None},
        "risk": {
            "max_loss_usd": round(max_loss_usd, 2),
            "decision_price": price(decision_price),
            "decision_ts": decision_ts.astimezone(dt.UTC).isoformat(),
        },
        "reason_code": reason_code,
        "created_at": now.astimezone(dt.UTC).isoformat(),
    }
    doc["intent_id"] = ids.intent_id_for(doc, session)
    contracts.validate("intent", doc)
    return doc


def entry_intent(
    *,
    account_ref: str,
    session: dt.date,
    root: str,
    occ: str,
    setup: str,
    qty: int,
    limit: float,
    stop: float,
    ask: float,
    ttl_s: int,
    decided: dt.datetime,
    now: dt.datetime,
) -> dict[str, Any]:
    """A limit buy with one bar of time to live; `stop` is the level the gateway rests a stop at once it fills."""
    return build_intent(
        account_ref=account_ref,
        session=session,
        root=root,
        occ=occ,
        kind="entry",
        side="buy",
        qty=qty,
        order_type="limit",
        limit_price=limit,
        stop_price=None,
        tif="day",
        ttl_s=max(1, ttl_s),
        protection_stop=stop,
        max_loss_usd=limit * 100 * qty,  # the premium is the most a long option can lose, stop gapped through
        decision_price=ask,
        decision_ts=decided,
        reason_code=reason("ENTRY", setup),
        now=now,
    )


def protect_intent(
    *,
    account_ref: str,
    session: dt.date,
    root: str,
    occ: str,
    qty: int,
    stop: float,
    fill: float,
    attempt: int,
    now: dt.datetime,
) -> dict[str, Any]:
    """Ask the gateway to (re)rest the trade's stop at `stop` (#716): `protection.stop_price` carries the level, the order
    is the stop sell itself. `attempt` 0 is the first re-rest."""
    return build_intent(
        account_ref=account_ref,
        session=session,
        root=root,
        occ=occ,
        kind="protect",
        side="sell",
        qty=qty,
        order_type="stop",
        limit_price=None,
        stop_price=stop,
        tif="day",
        ttl_s=None,
        protection_stop=stop,
        max_loss_usd=max((fill - stop) * 100 * qty, 0.0),
        decision_price=fill,
        decision_ts=now,
        reason_code=reason("PROTECT", "", attempt),
        now=now,
    )


def cancel_intent(
    *,
    account_ref: str,
    session: dt.date,
    root: str,
    occ: str,
    target: str,
    price_hint: float,
    now: dt.datetime,
    decided: dt.datetime | None = None,
) -> dict[str, Any]:
    """Withdraw the working orders of the entry `target` (`kind: cancel`). Its `ttl_s` stays the backstop."""
    doc: dict[str, Any] = {
        "schema": "quantdesk/intent@1",
        "engine": ENGINE,
        "account_ref": account_ref,
        "asset_class": "option",
        "symbol": root,
        "occ": occ,
        "side": "buy",
        "kind": "cancel",
        "target_intent_id": target,
        "risk": {
            "max_loss_usd": 0.0,
            "decision_price": price(price_hint),
            "decision_ts": (decided or now).astimezone(dt.UTC).isoformat(),
        },
        "reason_code": "CANCEL_ENTRY",
        "created_at": now.astimezone(dt.UTC).isoformat(),
    }
    doc["intent_id"] = ids.intent_id_for(doc, session)
    contracts.validate("intent", doc)
    return doc


def exit_intent(
    *,
    account_ref: str,
    session: dt.date,
    root: str,
    occ: str,
    qty: int,
    reference: float,
    collar_pct: float,
    why: str,
    attempt: int,
    forced: bool,
    now: dt.datetime,
    expiry_day: bool = False,
    decided: dt.datetime | None = None,
) -> dict[str, Any]:
    """A collared limit sell. `forced` (flatten deadline, expiry day) makes it a `flatten` intent; on an expiry day the
    reason is `DNE_EXPIRY` so the gateway also sends the do-not-exercise instruction (H8). The gateway matches that reason
    exactly, so every attempt carries it unchanged (an attempt suffix would send no do-not-exercise)."""
    what = "" if why == "flatten" else why
    code = (
        "DNE_EXPIRY"  # every forced close of an expiring contract asks, attempt after attempt
        if (forced and expiry_day)
        else reason("FLATTEN" if forced else "EXIT", what, attempt)
    )
    return build_intent(
        account_ref=account_ref,
        session=session,
        root=root,
        occ=occ,
        kind="flatten" if forced else "exit",
        side="sell",
        qty=qty,
        order_type="limit",
        limit_price=collared_limit(reference, collar_pct),
        stop_price=None,
        tif="day",
        ttl_s=None,
        protection_stop=None,
        max_loss_usd=0.0,
        decision_price=reference,
        decision_ts=decided or now,
        reason_code=code,
        now=now,
    )


# ---------------------------------------------------------------- the client
def _num(v: Any) -> float | None:
    return float(v) if isinstance(v, int | float) and not isinstance(v, bool) else None


_LEG_DONE = {
    "filled": "filled",
    "canceled": "cancelled",
    "cancelled": "cancelled",
    "expired": "expired",
    "rejected": "rejected",
}


GATEWAY_CLOSE_KINDS: Final = ("exit", "flatten")  # the leg kinds that sell a trade's lots, the stop apart


def _leg_state(leg: Mapping[str, Any]) -> str:
    raw = str(leg.get("broker_status") or leg.get("state") or "").lower()
    return _LEG_DONE.get(raw, "working")


def _list(body: Mapping[str, Any], key: str) -> list[Any]:
    """A list of an answer, empty when absent, or ValueError when it is anything else."""
    v = body.get(key, [])
    if not isinstance(v, list):
        raise ValueError(f"{key} is not a list")
    return v


_UNREADABLE: Final = (KeyError, TypeError, ValueError, OverflowError, RecursionError)


def parse_status(intent_id: str, body: Mapping[str, Any], protected: bool | None = None) -> IntentStatus:
    """An intent's own record in the engine's words (`_status`). A record that cannot be read is a RecordUnreadable and
    nothing else, whatever it holds."""
    try:
        return _status(intent_id, body, protected)
    except _UNREADABLE as e:
        known = _known(intent_id, body, protected)
        raise RecordUnreadable(known, _ended(intent_id, body, protected)) from e


def _known(intent_id: str, body: Mapping[str, Any], protected: bool | None) -> IntentStatus | None:
    """What a record that cannot be read still says: with each list that is no list left empty, else with both."""
    no_list: dict[str, list[Any]] = {k: [] for k in ("codes", "legs") if not isinstance(body.get(k, []), list)}
    both: dict[str, list[Any]] = {"codes": [], "legs": []}
    for empty in (no_list, both):
        try:
            return _status(intent_id, {**body, **empty}, protected)
        except _UNREADABLE:
            continue
    return None


def _ended(intent_id: str, body: Mapping[str, Any], protected: bool | None) -> bool:
    """Whether a record of which only the codes cannot be read tells by its legs how the intent ended: there are some, each
    has ended and has its count, one that filled has more than none, and one that sold has its price."""
    legs = body.get("legs")
    try:
        state = _status(intent_id, {**body, "codes": []}, protected).state
    except _UNREADABLE:
        return False  # more than the codes is damaged
    if state not in ("filled", "cancelled") or not isinstance(legs, list) or not legs:
        return False
    return all(
        isinstance(x, Mapping)
        and type(n := x.get("filled_qty")) is int
        and ((end := _leg_state(x)) != "working" or x.get("state") == "refused")  # refused: it never went to work
        and (n > 0 or end != "filled")
        and (n == 0 or (_num(x.get("avg_price")) or 0) > 0)
        for x in legs
    )


def _status(intent_id: str, body: Mapping[str, Any], protected: bool | None) -> IntentStatus:
    """An intent's own record (GET /v1/intents/{id}) in the engine's words. Every intent lists only the legs it caused.

    Entry: `entering` is working (partially_filled once something filled), `open` and `exiting` are filled, `closed` is
    filled whose stop or exit filled, `aborted` is cancelled, a refused entry is rejected with its first code, `absent` and
    an unknown outcome stay unknown (a late fill reopens an absent entry: never "not placed", C1). The entry's stop is its
    leg of kind `protect` (state `oto_leg` for an OTO stop; a filled one is `protection.filled`), and `protected` is the
    position's `protected_at_broker` from the engine state.

    Exit, flatten, protect, cancel: `working` while one of its legs is live, `done` once they have all ended (filled when
    they sold or rested something, cancelled when not), otherwise the answer's status (accepted, refused, unknown,
    already_protected) with nothing sent yet: pending. `filled_qty` is what its own legs sold."""
    state = str(body.get("state", "unknown"))
    answer = str(body.get("status", ""))
    codes = tuple(str(c) for c in _list(body, "codes") if isinstance(c, str))
    legs = [x for x in _list(body, "legs") if isinstance(x, Mapping)]
    filled_qty = int(body.get("filled_qty") or 0)
    avg = _num(body.get("avg_entry"))
    kind = str(body.get("kind", ""))
    first = codes[0] if codes else ""
    protection = ProtectionView()
    stop_leg = next((x for x in legs if x.get("kind") == "protect" and _leg_state(x) == "filled"), None)
    if stop_leg is not None:
        protection = ProtectionView(
            "filled", int(stop_leg.get("filled_qty") or 0), _num(stop_leg.get("avg_price")), None
        )
    elif protected is True:
        protection = ProtectionView("resting")
    elif state in ("open", "exiting"):
        protection = ProtectionView("none")
    if kind != "entry":
        sold = [x for x in legs if int(x.get("filled_qty") or 0) > 0 and x.get("kind") != "protect"] or [
            x for x in legs if int(x.get("filled_qty") or 0) > 0
        ]
        qty = sum(int(x.get("filled_qty") or 0) for x in sold)
        total = sum(float(x.get("avg_price") or 0) * int(x.get("filled_qty") or 0) for x in sold)
        px = (
            total / qty if qty and all((_num(x.get("avg_price")) or 0) > 0 for x in sold) else None
        )  # one without a price: none is told
        if answer == "refused":
            mapped = "rejected"
        elif state == "working":
            mapped = "working"
        elif state == "done":
            mapped = "filled" if qty > 0 else "cancelled"
        elif answer == "already_protected":
            mapped = "working"  # the stop stands at that level
        else:
            mapped = "pending"
        return IntentStatus(intent_id, mapped, qty, px, None, first, protection, codes, answer)
    if answer == "refused":
        return IntentStatus(intent_id, "rejected", 0, None, None, first, protection, codes, answer)
    mapped = {
        "entering": "partially_filled" if filled_qty else "working",
        "open": "filled",
        "exiting": "filled",
        "closed": "filled" if filled_qty else "cancelled",
        "aborted": "cancelled",
        "absent": "unknown",
        "received": "pending",
        "sent": "working",
    }.get(state, "unknown")
    if answer == "unknown":
        mapped = "unknown"
    # An entry lists its own legs and those nobody asked for: a filled exit or flatten leg here is the gateway's own
    # close (an engine's exit is listed under that exit's id, never here). Read only once the trade has closed and no
    # stop filled, so it is taken once and whole.
    own_close = None
    if state == "closed" and stop_leg is None and answer != "unknown":
        sold = [x for x in legs if x.get("kind") in GATEWAY_CLOSE_KINDS and int(x.get("filled_qty") or 0) > 0]
        qty = sum(int(x.get("filled_qty") or 0) for x in sold)
        if qty > 0:
            priced = [x for x in sold if _num(x.get("avg_price")) is not None]
            px = (
                sum(float(x["avg_price"]) * int(x["filled_qty"]) for x in priced) / qty
                if len(priced) == len(sold)
                else None
            )
            own_close = (qty, px)
    return IntentStatus(intent_id, mapped, filled_qty, avg, None, first, protection, codes, answer, own_close)


@dataclass(frozen=True)
class Reconcile:
    clean: bool
    codes: tuple[str, ...]
    as_of: dt.datetime | None = (
        None  # the broker view the verdict was made on, never the answer's time; None: not known
    )


MAX_PRICE: Final = 1_000_000.0  # the highest price an order may carry (core's intent contract, `price`)


def _mark(p: Mapping[str, Any]) -> tuple[float | None, dt.datetime | None]:
    """The broker's own current price of a position (`broker_mark`) and when the gateway read it (`broker_mark_at`), or neither:
    absent or null (an execution release that does not publish them, or a broker that gave no price), not a price, or
    without a readable time (its age cannot be told), or a price no order could carry. Whatever the two fields hold, this
    never raises: a mark is worth less than the state it came with, and the flatten needs that state."""
    try:
        px = _num(p.get("broker_mark"))
        at = dt.datetime.fromisoformat(str(p.get("broker_mark_at")))
        if px is None or not 0 <= px <= MAX_PRICE or at.tzinfo is None:
            return None, None
        return px, at.astimezone(ET)
    except (ValueError, OverflowError):  # a number too large for a float, a time that leaves the calendar in New York
        return None, None


def _read_at(v: Any) -> dt.datetime | None:
    """When the gateway last really read the broker (`positions_read_at`, a reconcile object's `as_of`), or None: absent,
    null (its process has read nothing), or not a time with its offset. Never raises: only the flat check needs it, and
    the exits need the state it came with."""
    try:
        at = dt.datetime.fromisoformat(v) if isinstance(v, str) else None
        return at.astimezone(ET) if at is not None and at.tzinfo is not None else None
    except (ValueError, OverflowError):
        return None


def _qty(v: Any) -> int:
    """A position's quantity: a finite whole number, or ValueError. `int()` alone reads text, a fraction and `true` as
    a count, and raises OverflowError on an infinite one."""
    if isinstance(v, int) and not isinstance(v, bool):
        return v
    if isinstance(v, float) and math.isfinite(v) and v == int(v):
        return int(v)
    raise ValueError("qty is not a finite whole number")


def _name(p: Mapping[str, Any]) -> str:
    """What a position row holds: an option's `occ`, or the `symbol` of a stock row, whose `occ` is null. ValueError when
    that is not a name, or not a contract's (`chain.parse_occ`) on a row that is not a stock's: an option row's `symbol`
    is its underlying, and that, or a name with a space on it, read as the contract hides the one held."""
    name = p.get("occ")
    stock = p.get("asset_class") == "stock"
    if name is None and stock:
        name = p.get("symbol")
    if not isinstance(name, str) or not name.strip() or not (stock or chain.parse_occ(name)):
        raise ValueError("a position row names no contract")
    return name


def _position(p: Any) -> HeldPosition:
    """One row of the state's positions, or ValueError when the row is not an object or names no contract."""
    if not isinstance(p, Mapping):
        raise ValueError("a position row is not an object")
    mark, mark_at = _mark(p)
    return HeldPosition(
        symbol=_name(p),
        qty=_qty(p["qty"]),
        asset_class=str(p.get("asset_class", "option")),
        mark=mark,
        ours=True,
        protected=bool(p.get("protected_at_broker", False)),
        intent_id=str(p.get("intent_id", "")),
        mark_at=mark_at,
    )


def parse_state(body: Mapping[str, Any]) -> AccountView:
    """GET /v1/state/{engine}: the engine's own view, with its reconcile verdict and ledger check. A state that cannot
    be read is a GatewayError and nothing else, whatever it holds: positions that are not a list (no position is an
    empty list), a position row that is not an object or names no contract, a quantity that is not a finite whole
    number, a number or a time too large to read."""
    try:
        as_of = dt.datetime.fromisoformat(str(body["as_of"]))
        if as_of.tzinfo is None:
            raise ValueError("naive as_of")
        rec = body["reconcile"]
        if not isinstance(body["positions"], list):
            raise ValueError("positions is not a list")
        positions = tuple(_position(p) for p in body["positions"])
        return AccountView(
            as_of=as_of.astimezone(ET),
            armed=bool(body["armed"]),
            ok=bool(rec["clean"]),
            ledger_ok=bool(body["ledger_ok"]),
            positions=positions,
            unknown_positions=tuple(str(c) for c in rec.get("codes", [])) if not rec["clean"] else (),
            kill_state=int(body.get("kill_state") or 0),
            entries_off_codes=tuple(str(c) for c in body.get("entries_off_codes", [])),
            kill_unreadable=bool(body.get("kill_unreadable", False)),
            positions_read_at=_read_at(body.get("positions_read_at")),
        )
    except (KeyError, TypeError, ValueError, OverflowError, RecursionError) as e:
        raise GatewayError("engine state unreadable") from e


class HttpGateway:
    """Execution's engine API: `POST /v1/intents`, `POST /v1/heartbeat`, `GET /v1/intents/{id}`, `GET /v1/state/{engine}`,
    `GET /v1/reconcile/{engine}`, signed with core's publish signer: a POST over its body, a GET over the request line
    `GET <path>`. Sends are made once and never retried here (a retry is re-signed at a later second by the caller);
    reads are retried twice. Redirects are refused."""

    def __init__(
        self,
        base_url: str,
        intents_path: str,
        heartbeat_path: str,
        state_path: str,
        reconcile_path: str,
        key_id: str,
        key: SecretStr,
        timeout_s: float = 5.0,
        client: httpx.Client | None = None,
        clock: Callable[[], float] = time.time,
        today: Callable[[], dt.date] = lambda: dt.datetime.now(ET).date(),
    ) -> None:
        self._today = today
        self.base = base_url.rstrip("/")
        self.intents_path = "/" + intents_path.strip("/")
        self.heartbeat_path = "/" + heartbeat_path.strip("/")
        self.state_path = "/" + state_path.strip("/")
        self.reconcile_path = "/" + reconcile_path.strip("/")
        self._key_id, self._key, self._clock = key_id, key, clock
        self._c = client or httpx.Client(timeout=timeout_s, follow_redirects=False)
        self._last_ts = 0
        self._ts_lock = threading.Lock()  # the heartbeat thread and the loop both sign POSTs

    def _headers(self, what: bytes, json_body: bool = False) -> dict[str, str]:
        if json_body:
            with self._ts_lock:
                ts = max(int(self._clock()), self._last_ts + 1)
                self._last_ts = (
                    ts  # an identical POST in the same second is a replay: every send is signed at a new second
                )
        else:
            ts = int(self._clock())
        h = {TS_HEADER: str(ts), KEY_HEADER: self._key_id, SIG_HEADER: sign(what, self._key, ts)}
        if json_body:
            h["content-type"] = "application/json"
        return h

    def _post(self, path: str, body: bytes) -> httpx.Response:
        return self._c.post(self.base + path, content=body, headers=self._headers(body, True))

    def submit(self, intent: Mapping[str, Any]) -> Ack:
        contracts.validate("intent", dict(intent))
        ids.verify_intent_id(intent, session_date=self._today())  # the id matches its terms and is today's session
        iid = str(intent["intent_id"])
        body = ids.canonical_json(dict(intent)).encode("utf-8")
        try:
            r = self._post(self.intents_path, body)
        except httpx.HTTPError as e:
            raise GatewayUnknown(f"send outcome unknown ({e.__class__.__name__})") from e
        try:
            data = _json(r) if r.content else {}
        except GatewayError:
            data = {}
        listed = data.get("codes", [])
        if not isinstance(listed, list) or not all(isinstance(c, str) for c in listed):
            # Unreadable, as an answer that is not JSON: the intent was sent, and the HTTP code says how it ended.
            data, listed = {}, []
        codes = tuple(listed)
        if r.status_code in (200, 202):
            word = str(data.get("status") or ("duplicate" if r.status_code == 200 else "accepted"))
            flat = data.get("flat")
            return Ack(word, iid, "", codes, flat if isinstance(flat, bool) else None)
        if r.status_code == 401 or r.status_code == 503:
            # 401 REPLAYED or UNAUTHENTICATED (a stale clock), 503 OUTCOME_UNKNOWN: never a final answer. The same intent is
            # posted again later, signed at a later second; a new entry for the same idea is never made meanwhile.
            raise GatewayUnknown(f"send outcome unknown (http {r.status_code} {codes[0] if codes else ''})".strip())
        if r.status_code in (400, 403, 409, 413, 422):
            return Ack("refused", iid, (codes[0] if codes else f"HTTP_{r.status_code}")[:40], codes)
        raise GatewayUnknown(f"send outcome unknown (http {r.status_code})")

    def heartbeat(self) -> bool:
        """True when execution took the heartbeat. Never raises: a missed one is the next one's to make up (30 s silence is
        kill state 1 on the gateway's side)."""
        try:
            return self._post(self.heartbeat_path, b"{}").status_code == 200
        except httpx.HTTPError:
            return False

    def _get(self, path: str) -> httpx.Response:
        last: Exception | None = None
        for _ in range(3):
            try:
                return self._c.get(self.base + path, headers=self._headers(f"GET {path}".encode()))
            except httpx.HTTPError as e:
                last = e
        raise GatewayError(f"read failed ({last.__class__.__name__})")

    def status(self, intent_id: str) -> IntentStatus:
        ids.parse_intent_id(intent_id)
        r = self._get(f"{self.intents_path}/{intent_id}")
        if r.status_code == 404:
            return IntentStatus(intent_id, "unknown")  # never "absent" on a 404 (C1): the gateway decides
        if r.status_code != 200:
            raise GatewayError(f"status read: http {r.status_code}")
        body = _json(r)
        protected: bool | None = None
        if body.get("kind") == "entry" and body.get("state") in ("open", "exiting"):
            protected = any(p.protected and p.intent_id == intent_id for p in self.account().positions)
        return parse_status(intent_id, body, protected)

    def account(self) -> AccountView:
        r = self._get(self.state_path)
        if r.status_code != 200:
            raise GatewayError(f"state read: http {r.status_code}")
        return parse_state(_json(r))

    def reconcile(self) -> Reconcile:
        r = self._get(self.reconcile_path)
        if r.status_code != 200:
            raise GatewayError(f"reconcile read: http {r.status_code}")
        body = _json(r)
        if not isinstance(body.get("clean"), bool):
            raise GatewayError("reconcile answer unreadable")
        try:
            return Reconcile(body["clean"], tuple(str(c) for c in _list(body, "codes")), _read_at(body.get("as_of")))
        except (ValueError, RecursionError) as e:
            raise GatewayError("reconcile answer unreadable") from e


def _json(r: httpx.Response) -> Mapping[str, Any]:
    try:
        body = r.json()
    except (ValueError, RecursionError) as e:  # RecursionError: nested too deeply to decode
        raise GatewayError("answer is not JSON") from e
    if not isinstance(body, dict):
        raise GatewayError("answer is not an object")
    return body
