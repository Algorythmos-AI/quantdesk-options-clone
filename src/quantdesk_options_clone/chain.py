# Ported from trading-lab-research@96b66c09 src/wt/options/chain.py; changes: package renamed, record ids removed; quote_stale_flat_s (60) replaced by the blocking quote_max_age_s (5), a future-dated quote is refused before the age check and `Quote.fresh` added (#725); the entry limit goes out on the gateway's option grid, rounded up (finding 23); a quote keeps market-data's quality codes for the decision log
"""The options clone's contract choice. Pure: no network, no clock (callers pass the time).

It reads the broker's option snapshots as they come (`latestQuote` with a timestamp, `greeks`, `impliedVolatility`,
`dailyBar`), measures how old each quote is, and picks one contract of the name's expiry for the day (same-day, or
the nearest listed one under ) or says why there is none. A modelled price is never treated as executable:
the entry limit comes from the live ask, capped.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import math
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from typing import Any

from quantdesk_options_clone.levels import HALF_DAYS
from quantdesk_options_clone.regime import NEW_YORK

OCC = re.compile(r"(?P<root>[A-Z]{1,6})(?P<yy>\d{2})(?P<mm>\d{2})(?P<dd>\d{2})(?P<cp>[CP])(?P<k>\d{8})")


FUTURE_QUOTE_S = 2.0  # a quote stamped more than this ahead of the host clock is refused, not counted fresh (#725)


@dataclass(frozen=True)
class Contract:
    symbol: str
    root: str
    expiry: dt.date
    side: str  # call | put
    strike: float


def parse_occ(symbol: str) -> Contract | None:
    """A standard contract symbol, or None (an adjusted contract has a digit in its root and is left out)."""
    m = OCC.fullmatch(symbol)
    if m is None:
        return None
    try:
        exp = dt.date(2000 + int(m["yy"]), int(m["mm"]), int(m["dd"]))
    except ValueError:
        return None
    return Contract(symbol, m["root"], exp, "call" if m["cp"] == "C" else "put", int(m["k"]) / 1000)


@dataclass(frozen=True)
class Quote:
    contract: Contract
    bid: float | None
    ask: float | None
    quoted_at: dt.datetime | None
    delta: float | None
    iv: float | None
    volume: float
    modelled: bool = False  # delta and iv worked out here from the quote's mid (the feed sent none)
    usable: bool | None = None  # market-data's `usable` flag: the only word that an entry may use this quote
    codes: tuple[str, ...] | None = None  # market-data's quality codes for it (`quality_codes`): logged, never read

    @property
    def mid(self) -> float | None:
        return (self.bid + self.ask) / 2 if self.bid is not None and self.ask is not None else None

    def age_s(self, now: dt.datetime) -> float | None:
        return None if self.quoted_at is None else (now - self.quoted_at).total_seconds()

    def fresh(self, now: dt.datetime, max_age_s: float) -> bool:
        """A quote no older than `max_age_s` and not stamped ahead of `now` by more than FUTURE_QUOTE_S (#725): a
        future-dated quote has a negative age, and an age check that only looks at the upper bound counts it fresh."""
        age = self.age_s(now)
        return age is not None and -FUTURE_QUOTE_S <= age <= max_age_s


def stamped_during(quotes: Iterable[Quote], start: dt.datetime, asked: dt.datetime, after: dt.datetime) -> list[Quote]:
    """The quotes of one read in a poll of clock `start`: the read was asked at `asked` and answered at `after`, both
    on the host's own clock. A quote stamped more than FUTURE_QUOTE_S ahead of `start`, but not of `after`, is not
    stamped ahead of the clock: the poll was slow. It counts as old as it was when its own read was asked, stamped at
    `start` less the time from its stamp to `asked`. So one made during its own read is stamped at `start` (age 0), and
    one from before it, made while an earlier read of the same poll ran, is no newer than it was when asked. Every
    other quote, and every rule, keeps the poll's own clock: a slow read makes no quote older and moves no time gate."""
    ahead = dt.timedelta(seconds=FUTURE_QUOTE_S)
    out: list[Quote] = []
    for q in quotes:
        at = q.quoted_at
        if at is not None and start + ahead < at <= after + ahead:
            q = dataclasses.replace(q, quoted_at=start - max(asked - at, dt.timedelta(0)))
        out.append(q)
    return out


def _num(v: Any) -> float | None:
    if isinstance(v, bool):
        return None
    try:
        f = float(v)
    except (TypeError, ValueError, OverflowError):  # OverflowError: a whole number too large for a float
        return None
    return f if math.isfinite(f) else None


def _when(t: Any) -> dt.datetime | None:
    try:
        at = dt.datetime.fromisoformat(str(t).replace("Z", "+00:00"))
    except ValueError:
        return None
    return at if at.tzinfo is not None else None


def _obj(v: Any) -> Mapping[str, Any]:
    return v if isinstance(v, Mapping) else {}


def quality_codes(v: Any) -> tuple[str, ...] | None:
    """market-data's quality codes for one quote exactly as it sent them: every one, in its order. A list that holds
    anything but text, or no list at all, is None ("none that can be read"): a code is never dropped, sorted or
    deduplicated, because a reader tells "stale" from "stale and crossed" by the whole list."""
    return tuple(v) if isinstance(v, list) and all(isinstance(c, str) for c in v) else None


def parse_snapshots(raw: Mapping[str, Any]) -> list[Quote]:
    """The `snapshots` object of `/v1beta1/options/snapshots`, as quotes. A row that cannot be read is left out; a
    missing bid, ask or greek stays None (a blank is honest, a made-up number is not)."""
    out: list[Quote] = []
    for sym, snap in raw.items():
        c = parse_occ(str(sym))
        if c is None or not isinstance(snap, Mapping):
            continue
        q, gk, day = (_obj(snap.get(k)) for k in ("latestQuote", "greeks", "dailyBar"))
        bid, ask = _num(q.get("bp")), _num(q.get("ap"))
        bid = bid if bid is not None and bid > 0 else None
        ask = ask if ask is not None and ask > 0 else None
        if bid is not None and ask is not None and bid > ask:  # a crossed quote is no quote
            bid = ask = None
        out.append(
            Quote(
                c,
                bid,
                ask,
                _when(q.get("t")),
                _num(gk.get("delta")),
                _num(snap.get("impliedVolatility")),
                _num(day.get("v")) or 0.0,
                False,
                snap.get("usable") if isinstance(snap.get("usable"), bool) else None,
                quality_codes(snap.get("quality_codes")),
            )
        )
    return out


def expiry_close(expiry: dt.date) -> dt.datetime:
    """When a contract expiring on `expiry` stops trading: 16:00 New York, 13:00 on a half day."""
    return dt.datetime.combine(expiry, dt.time(13 if expiry.isoformat() in HALF_DAYS else 16), NEW_YORK)


def minutes_to_expiry(expiry: dt.date, now: dt.datetime) -> float:
    """Calendar minutes from `now` to `expiry`'s close, at least one (: `quantdesk_options_clone.bs` counts a 365-day
    calendar year, so the volatility and the delta are solved on the same clock)."""
    return max((expiry_close(expiry) - now).total_seconds() / 60, 1.0)


def with_model(quotes: Sequence[Quote], spot: float, now: dt.datetime) -> list[Quote]:
    """The quotes with a missing implied volatility and delta worked out from the two-sided quote's mid
    (`quantdesk_options_clone.bs`, no rates, no dividend), each to its own contract's expiry close (`minutes_to_expiry`). The
    broker's feed sends no greeks for contracts expiring the same day; without this no same-day contract could pass
    the delta floor. A quote that cannot be solved is left as it is."""
    from quantdesk_options_clone import bs

    out: list[Quote] = []
    for q in quotes:
        mid = q.mid
        minutes_left = minutes_to_expiry(q.contract.expiry, now)
        if (q.delta is None or q.iv is None) and mid and mid > 0 and spot > 0:
            kind: bs.Kind = "call" if q.contract.side == "call" else "put"
            iv = q.iv if q.iv else bs.implied_vol(mid, spot, q.contract.strike, minutes_left, kind)
            g = bs.greeks(spot, q.contract.strike, minutes_left, iv, kind) if iv else None
            if iv and g is not None:
                q = Quote(
                    q.contract,
                    q.bid,
                    q.ask,
                    q.quoted_at,
                    q.delta if q.delta is not None else g.delta,
                    iv,
                    q.volume,
                    True,
                    q.usable,
                    q.codes,
                )
        out.append(q)
    return out


_NICKEL = Decimal("0.05")
_DIME = Decimal("0.10")
_THREE = Decimal(3)


def option_tick(price: float) -> Decimal:
    """The gateway's option grid at `price` (execution `broker/ticks.py`, E10): $0.05 under $3, $0.10 from $3, the
    coarser grid of each band, valid for penny and nickel classes alike."""
    return _NICKEL if Decimal(str(price)) < _THREE else _DIME


def on_grid(price: float, up: bool) -> float:
    """`price` on the gateway's option grid, rounded up or down. A price that rounds down to nothing is 0.0."""
    d = Decimal(str(round(float(price), 6)))
    inc = option_tick(float(d))
    return float((d / inc).to_integral_value(rounding=ROUND_CEILING if up else ROUND_FLOOR) * inc)


def entry_limit(ask: float, buffer_pct: float, cap: float) -> float:
    """The entry limit, on the gateway's option grid: the highest grid price within the live ask plus `buffer_pct`, or,
    when the buffer reaches no grid price at or above the ask, the first one at or above the ask; never above `cap`
    rounded down onto the grid. The gateway rounds a buy limit down to its grid (never paying more than asked), so a
    limit sent off the grid can land below the ask (1.04 goes out as 1.00 against a 1.03 bid, finding 23) and never
    fill. On the grid, the gateway sends it as it is."""
    limit = on_grid(ask * (1 + buffer_pct / 100), up=False)
    if limit < ask:
        limit = on_grid(ask, up=True)
    return min(limit, on_grid(cap, up=False))


def stop_below_limit(stop: float, limit: float) -> bool:
    """Whether the gateway takes this entry: its stop rounded up onto the grid must sit below its limit rounded down
    (execution ENTRY_STOP_NOT_BELOW). A cheap contract can fail it: a 0.15 limit with a 25 % stop rests at 0.15."""
    return stop > 0 and limit > 0 and on_grid(stop, up=True) < on_grid(limit, up=False)


@dataclass(frozen=True)
class Choice:
    quote: Quote | None
    reasons: dict[str, int]  # why each refused contract was refused, counted
    miss: dict[str, Any] | None = None  # when none passed: the refused contract nearest the stock, why, its numbers


def contract_detail(q: Quote) -> dict[str, Any]:
    """What the decision log keeps of a contract: its expiry, whether its greeks were modelled here, its delta."""
    return {
        "expiry": q.contract.expiry.isoformat(),
        "modelled": q.modelled,
        "delta": None if q.delta is None else round(abs(q.delta), 4),
    }


def pick(
    quotes: Sequence[Quote],
    root: str,
    side: str,
    expiry: dt.date,
    spot: float,
    now: dt.datetime,
    cfg: Mapping[str, Any],
    open_interest: Mapping[str, float],
    held: set[str],
    late: bool,
) -> Choice:
    """The contract to buy, or None with the reasons counted.

    Among `root`'s `side` contracts expiring on `expiry` (the name's expiry for the day), with a fresh two-sided
    quote: delta at least the floor, ask at most `max_ask`, spread within both caps, volume and open interest at
    their floors, not a contract the account holds. Of those that pass, the one whose strike is nearest the stock."""
    floor = float(cfg["min_delta_late" if late else "min_delta"])
    min_vol = float(cfg["min_volume_index"] if root in cfg.get("index_names", ()) else cfg["min_volume"])
    stale_s = float(cfg["quote_max_age_s"])  # the blocking quote-age limit; there is no default to fall back on
    reasons: dict[str, int] = {}
    ok: list[Quote] = []
    near: tuple[float, float, str, Quote] | None = None

    def no(why: str) -> None:
        nonlocal near
        reasons[why] = reasons.get(why, 0) + 1
        key = (abs(q.contract.strike - spot), q.contract.strike, why, q)
        if near is None or key[:2] < near[:2]:
            near = key

    for q in quotes:
        c = q.contract
        if c.root != root or c.side != side or c.expiry != expiry:
            continue
        age = q.age_s(now)
        if q.bid is None or q.ask is None:
            no("no-two-sided-quote")
        elif q.usable is not True:  # market-data's flag is the only "may enter" word; absent or false refuses
            no("quote-not-usable")
        elif age is not None and age < -FUTURE_QUOTE_S:  # stamped ahead of this clock: its age can't be told
            no("future-quote")
        elif age is None or age > stale_s:
            no("stale-quote")
        elif q.delta is None:
            no("no-delta")
        elif abs(q.delta) < floor:
            no("delta-below-floor")
        elif q.ask > float(cfg["max_ask"]):
            no("premium-over-cap")
        elif (q.ask - q.bid) > float(cfg["max_spread"]) or (
            q.mid and (q.ask - q.bid) / q.mid * 100 > float(cfg["max_spread_pct_of_mid"])
        ):
            no("spread-too-wide")
        elif q.volume < min_vol:
            no("volume-below-floor")
        elif open_interest.get(c.symbol, 0.0) < float(cfg["min_open_interest"]):
            no("open-interest-below-floor")
        elif c.symbol in held:
            no("already-held")
        else:
            ok.append(q)
    if not ok:
        return Choice(
            None,
            reasons or {"no-contract-of-the-expiry": 1},
            None if near is None else _miss(near[3], near[2], now, cfg, floor, min_vol, stale_s, open_interest),
        )
    return Choice(min(ok, key=lambda q: (abs(q.contract.strike - spot), q.contract.strike)), reasons)


def _miss(
    q: Quote,
    why: str,
    now: dt.datetime,
    cfg: Mapping[str, Any],
    floor: float,
    min_vol: float,
    stale_s: float,
    open_interest: Mapping[str, float],
) -> dict[str, Any]:
    """The refused contract nearest the stock: why, and the number against the gate that refused it."""
    out: dict[str, Any] = {"reason": why, **contract_detail(q)}
    age = q.age_s(now)
    if why == "stale-quote":
        out |= {"age_s": None if age is None else round(age, 1), "max_s": stale_s}
    elif why == "quote-not-usable":  # why market-data failed it and its age on this clock, unrounded: logging only
        out |= {"codes": None if q.codes is None else list(q.codes), "age_s": age}
    elif why == "delta-below-floor":
        out |= {"floor": floor}
    elif why == "premium-over-cap":
        out |= {"ask": q.ask, "max": float(cfg["max_ask"])}
    elif why == "spread-too-wide" and q.ask is not None and q.bid is not None:
        out |= {
            "spread": round(q.ask - q.bid, 4),
            "max": float(cfg["max_spread"]),
            "spread_pct": round((q.ask - q.bid) / q.mid * 100, 2) if q.mid else None,
            "max_pct": float(cfg["max_spread_pct_of_mid"]),
        }
    elif why == "volume-below-floor":
        out |= {"volume": q.volume, "min": min_vol}
    elif why == "open-interest-below-floor":
        out |= {"open_interest": open_interest.get(q.contract.symbol, 0.0), "min": float(cfg["min_open_interest"])}
    return out
