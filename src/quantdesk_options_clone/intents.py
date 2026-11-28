"""The engine's only way to trade: order intents posted to the execution gateway's intent server.

An intent is a document of core's `intent` contract (`asset_class: option`, `occ` set). Its id is derived from its
terms by `quantdesk_core.ids.intent_id_for`, so sending the same decision twice sends the same id and the gateway
compares the terms of a duplicate (H3). The engine never talks to a broker: this module and `HttpGateway` are the whole
order path. The shapes of the three gateway answers are in docs/gateway-contract.md.

  entry     a limit buy, one bar of time to live, `protection.stop_price` at the premium-stop level: the gateway rests a
            single-leg stop at the broker once the entry fills (C2)
  protect   a stop sell for a lot whose resting stop is missing (#716)
  exit      a collared limit sell: marketable, but never further than the collar from the bid it was priced on
  flatten   the same sell for a forced close (flatten deadline, expiry day); `DNE_EXPIRY` asks the gateway to also send
            the do-not-exercise instruction for a contract that expires today (H8)
"""

from __future__ import annotations

import datetime as dt
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Final, Protocol

import httpx
from quantdesk_core import contracts, ids
from quantdesk_core.clock import ET

ENGINE: Final = "options_clone"
STOCK_ROOT_RE: Final = re.compile(r"[A-Z][A-Z0-9.]{0,9}")
REASON_RE: Final = re.compile(r"[A-Z0-9_]{2,32}")
DNE_REASON: Final = "DNE_EXPIRY"


class GatewayError(RuntimeError):
    """The gateway could not be asked, or answered something this client cannot read."""


class GatewayUnknown(GatewayError):
    """A send whose outcome is not known (timeout, lost answer). Never read as "not placed" (C1): resolve it by the
    intent's id, or send the identical intent again (same terms, same id)."""


@dataclass(frozen=True)
class Ack:
    status: str  # accepted | duplicate | refused
    intent_id: str
    code: str = ""  # the refusal's reason code, "" when accepted

    @property
    def refused(self) -> bool:
        return self.status == "refused"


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


@dataclass(frozen=True)
class AccountView:
    """The account as the gateway reads it (GET /reconcile)."""

    as_of: dt.datetime
    armed: bool
    ok: bool
    ledger_ok: bool
    positions: tuple[HeldPosition, ...]
    unknown_positions: tuple[str, ...]

    def held(self) -> set[str]:
        return {p.symbol for p in self.positions if p.qty}

    def marks(self) -> dict[str, float]:
        return {p.symbol: p.mark for p in self.positions if p.qty and p.mark is not None}


class Gateway(Protocol):
    def submit(self, intent: Mapping[str, Any]) -> Ack: ...
    def status(self, intent_id: str) -> IntentStatus: ...
    def account(self) -> AccountView: ...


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
    """A stop sell for a lot whose resting stop is missing (#716). `attempt` 0 is the first re-rest."""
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
        protection_stop=None,
        max_loss_usd=max((fill - stop) * 100 * qty, 0.0),
        decision_price=fill,
        decision_ts=now,
        reason_code=reason("PROTECT", "", attempt),
        now=now,
    )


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
    reason is `DNE_EXPIRY` so the gateway also sends the do-not-exercise instruction (H8)."""
    what = "" if why == "flatten" else why
    code = (
        reason(
            "DNE", "EXPIRY", attempt
        )  # DNE_EXPIRY, then DNE_EXPIRY_R1: every forced close of an expiring contract asks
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


def parse_status(intent_id: str, body: Mapping[str, Any]) -> IntentStatus:
    prot = body.get("protection") if isinstance(body.get("protection"), Mapping) else {}
    assert isinstance(prot, Mapping)
    return IntentStatus(
        intent_id=intent_id,
        state=str(body.get("state", "unknown")),
        filled_qty=int(body.get("filled_qty") or 0),
        avg_fill_price=_num(body.get("avg_fill_price")),
        filled_at=None if body.get("filled_at") in (None, "") else str(body["filled_at"]),
        code=str(body.get("code") or ""),
        protection=ProtectionView(
            state=str(prot.get("state", "none")),
            filled_qty=int(prot.get("filled_qty") or 0),
            avg_fill_price=_num(prot.get("avg_fill_price")),
            filled_at=None if prot.get("filled_at") in (None, "") else str(prot["filled_at"]),
        ),
    )


def parse_account(body: Mapping[str, Any]) -> AccountView:
    try:
        as_of = dt.datetime.fromisoformat(str(body["as_of"]))
        if as_of.tzinfo is None:
            raise ValueError("naive as_of")
        positions = tuple(
            HeldPosition(
                symbol=str(p["symbol"]),
                qty=int(p["qty"]),
                asset_class=str(p.get("asset_class", "option")),
                mark=_num(p.get("mark")),
                ours=bool(p.get("ours", False)),
            )
            for p in body["positions"]
        )
        return AccountView(
            as_of=as_of.astimezone(ET),
            armed=bool(body["armed"]),
            ok=bool(body["ok"]),
            ledger_ok=bool(body["ledger_ok"]),
            positions=positions,
            unknown_positions=tuple(str(x) for x in body.get("unknown_positions", [])),
        )
    except (KeyError, TypeError, ValueError) as e:
        raise GatewayError("reconcile answer unreadable") from e


class HttpGateway:
    """`POST {base}{intents_path}`, `GET {base}{intents_path}/{id}`, `GET {base}{reconcile_path}`.

    Sends are made once: a timeout or a lost answer raises GatewayUnknown and is never retried here. Reads are retried
    twice. Redirects are refused."""

    def __init__(
        self,
        base_url: str,
        intents_path: str,
        reconcile_path: str,
        timeout_s: float = 5.0,
        client: httpx.Client | None = None,
    ) -> None:
        self.base = base_url.rstrip("/")
        self.intents_path = "/" + intents_path.strip("/")
        self.reconcile_path = "/" + reconcile_path.strip("/")
        self._c = client or httpx.Client(timeout=timeout_s, follow_redirects=False)

    def submit(self, intent: Mapping[str, Any]) -> Ack:
        contracts.validate("intent", dict(intent))
        iid = str(intent["intent_id"])
        try:
            r = self._c.post(self.base + self.intents_path, json=dict(intent))
        except httpx.HTTPError as e:
            raise GatewayUnknown(f"send outcome unknown ({e.__class__.__name__})") from e
        if r.status_code in (200, 201, 202):
            body = _json(r)
            return Ack(str(body.get("status", "accepted")), iid)
        if r.status_code in (400, 403, 409, 422):
            body = _json(r)
            return Ack("refused", iid, str(body.get("code") or f"HTTP_{r.status_code}")[:40])
        raise GatewayUnknown(f"send outcome unknown (http {r.status_code})")

    def _get(self, path: str) -> httpx.Response:
        last: Exception | None = None
        for _ in range(3):
            try:
                return self._c.get(self.base + path)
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
        return parse_status(intent_id, _json(r))

    def account(self) -> AccountView:
        r = self._get(self.reconcile_path)
        if r.status_code != 200:
            raise GatewayError(f"reconcile read: http {r.status_code}")
        return parse_account(_json(r))


def _json(r: httpx.Response) -> Mapping[str, Any]:
    try:
        body = r.json()
    except ValueError as e:
        raise GatewayError("answer is not JSON") from e
    if not isinstance(body, dict):
        raise GatewayError("answer is not an object")
    return body
