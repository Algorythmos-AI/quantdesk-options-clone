"""Whole nights with something going wrong in the order service, on the joined rig (`tests/night/joined.py`).

What this adds to the rig: the night's real order (the bot is up at 09:25 and the owner's arming comes at 09:48, resting
on the bot's own heartbeats), the end of the order-service process at a chosen moment and its next start, a stop whose
cancel the broker confirms late, and a lost option quote with every other read healthy. Both programs are untouched.

A process that ends takes everything in its memory with it: the request in hand gets no answer, the engine's calls are
refused a connection until the next process is up, and that process starts from the same disk and the same broker under
a new lease holder, as in production, so it may not write until the dead one's lease has run out.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Callable
from decimal import Decimal
from pathlib import Path
from typing import Any, Final

import httpx

from tests.night import joined

ARMED_AT: Final = "09:48"


class ProcessDied(BaseException):
    """The order service's process ended here. Not an `Exception`: no handler in it may survive its own end."""


class KeptAnswers(dict[str, Any]):
    """The gateway's kept state answers (its `_kept`), with every change noted with its time. The rig's gateway poll is
    over before the bot's poll that began inside it runs, so what was kept at a moment inside it is looked up here."""

    def __init__(self, now: Any, clock: Callable[[], dt.datetime]) -> None:
        super().__init__(now)
        self.clock = clock
        self.past = [(clock(), dict(self))]

    def _changed(self) -> None:
        self.past.append((self.clock(), dict(self)))

    def __setitem__(self, k: str, v: Any) -> None:
        super().__setitem__(k, v)
        self._changed()

    def __delitem__(self, k: str) -> None:
        super().__delitem__(k)
        self._changed()

    def pop(self, k: str, *default: Any) -> Any:
        v = super().pop(k, *default)
        self._changed()
        return v

    def clear(self) -> None:
        super().clear()
        self._changed()

    def at(self, t: dt.datetime) -> dict[str, Any]:
        return next((d for when, d in reversed(self.past) if when <= t), {})


class HeldLock:
    """The gateway lock as the bot's state read finds it while a gateway poll has it until `free_at`: a wait moves the
    night's clock, and a client that gives up first gets no answer."""

    def __init__(self, n: FaultedNight, free_at: dt.datetime, give_up: dt.datetime) -> None:
        self.n, self.free_at, self.give_up, self.real = n, free_at, give_up, n.rig.gw.lock
        self.after = n.rig.gw._kept

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        until = self.free_at if timeout < 0 else min(self.free_at, self.n.clock() + dt.timedelta(seconds=timeout))
        if until > self.give_up:
            self.n.clock.t = self.give_up
            raise GaveUp
        self.n.clock.t = max(self.n.clock(), until)
        if until < self.free_at:
            self.n.rig.gw._kept = self.after.at(self.n.clock())
            return False
        self.n.rig.gw._kept = self.after
        return bool(self.real.acquire())

    def release(self) -> None:
        self.real.release()

    def __enter__(self) -> bool:
        return self.acquire()

    def __exit__(self, *_: object) -> None:
        self.release()


class GaveUp(BaseException):
    """The client's read timeout ran out. Not an `Exception`: the service does not notice, and answers nobody."""


class FaultedNight(joined.Night):
    def __init__(self, tmp: Path) -> None:
        super().__init__(tmp)
        self.died_at: list[dt.datetime] = []
        self.up_at: list[dt.datetime] = []  # when each next process started
        self.lease_at: list[dt.datetime] = []  # the first look that found the next process holding the lease
        self.down_s = 0.0
        self.arming: list[tuple[dt.datetime, bool, tuple[str, ...]]] = []  # on change: when, armed, refusal codes
        self.cancel_asked: dt.datetime | None = None
        self.cancel_done: dt.datetime | None = None  # when the broker confirmed that first, late cancel
        self.lookups_back: dt.datetime | None = None  # when single orders can be looked up again
        self.state_waits: list[tuple[dt.datetime, float, str]] = []  # a state read that met a held lock: when, how
        # long it waited, and what it got: "kept", "built" (it had the lock in the end) or "timed out"
        self._down_until: dt.datetime | None = None
        self._through = self.wire.handle_request
        self.wire.handle_request = self._engine_request  # type: ignore[method-assign]
        self.clock.on_sleep.append(self.look)  # also while a program waits, not only between polls

    # ---- the night's real order
    def owner_arms(self) -> None:
        """The arming record alone. The heartbeat and the polls it needs are the bot's and the gateway's own."""
        self.rig.verify_pager()
        self.rig.arm_record = self.rig.arm_doc()

    def look(self) -> None:
        super().look()
        gw = self.rig.gw
        now = (gw.arming is not None, tuple(gw.arm_refused))
        if not self._down() and (not self.arming or self.arming[-1][1:] != now):
            self.arming.append((self.clock(), *now))
        if len(self.lease_at) < len(self.up_at) and self.rig.lease.held():
            self.lease_at.append(self.clock())

    # ---- the end of the process, and the next one
    def _down(self) -> bool:
        return self._down_until is not None

    def _died(self) -> None:
        self.died_at.append(self.clock())
        self._down_until = self.clock() + dt.timedelta(seconds=self.down_s)

    def _next_process(self) -> None:
        self._down_until = None
        self.rig.holder = f"execution.serve.{len(self.died_at) + 1}"
        self.rig.restart()
        self.handler = self.x.http_api.handler(self.rig.gw, self.x.keys, joined.VERSION, clock=self._epoch)
        self.wire.handler_cls = self.handler
        self.up_at.append(self.clock())

    def _engine_request(self, request: httpx.Request) -> httpx.Response:
        if self._down():
            self.api_log.append((self.clock(), request.method, request.url.path, 0))
            raise httpx.ConnectError("connection refused", request=request)
        try:
            free_at = self.wire.free_at
            if request.url.path.startswith("/v1/state/") and free_at is not None and free_at > self.clock():
                if isinstance(getattr(self.rig.gw, "_kept", None), KeptAnswers):
                    return self._state_read(request, free_at)
            return self._through(request)
        except ProcessDied:
            self._died()
            self.api_log.append((self.clock(), request.method, request.url.path, 0))
            raise httpx.ReadError("connection reset", request=request) from None

    def _state_read(self, request: httpx.Request, free_at: dt.datetime) -> httpx.Response:
        """A state read while the gateway's poll has the lock, by the gateway's own `engine_state`: how long it waits
        and what it may give are the code's, on the night's clock."""
        gw, arrived = self.rig.gw, self.clock()
        lock = HeldLock(self, free_at, arrived + dt.timedelta(seconds=joined._read_timeout(request)))
        gw.lock, self.wire.free_at = lock, None
        got = "timed out"
        try:
            r = self._through(request)
            got = "built" if self.clock() >= free_at else "kept"
            return r
        except GaveUp:
            self.api_log.append((self.clock(), request.method, request.url.path, 0))
            raise httpx.ReadTimeout("execution did not answer", request=request) from None
        finally:
            gw.lock, gw._kept, self.wire.free_at = lock.real, lock.after, free_at
            self.state_waits.append((arrived, (self.clock() - arrived).total_seconds(), got))

    def _relay(self, target: str) -> Any:
        if self._down():
            raise RuntimeError("relay: connection refused")
        return super()._relay(target)

    def gateway_poll(self) -> Exception | None:
        if self._down_until is not None:
            if self.clock() < self._down_until:
                return None
            self._next_process()
        kept = getattr(self.rig.gw, "_kept", None)
        if kept is not None and not isinstance(kept, KeptAnswers):  # an order service that keeps its answers
            self.rig.gw._kept = KeptAnswers(kept, self.clock)
        try:
            return super().gateway_poll()
        except ProcessDied:
            self._died()
            return None

    def dies_at(self, when: dt.datetime, down_s: float) -> None:
        """Between two polls, with nothing in hand."""
        self.down_s = down_s
        armed = [True]

        def end() -> None:
            if armed[0] and self.clock() >= when:
                armed[0] = False
                self._died()

        real = self.match
        self.match = lambda: (end(), real())[1]  # type: ignore[method-assign,func-returns-value]

    def dies_after_accept(self, wanted: Callable[[Any], bool], down_s: float) -> None:
        """Right after the broker took the first order `wanted`, before its answer is on the order service's disk."""
        self.down_s = down_s
        place = self.b.place

        def dies(req: Any) -> Any:
            order = place(req)
            if wanted(req):
                self.b.place = place
                raise ProcessDied
            return order

        self.b.place = dies

    def dies_sending(self, wanted: Callable[[Any], bool], down_s: float, lookups_lost_s: float) -> None:
        """As it sends the first order `wanted`: the order is written down here and never reaches the broker. From then
        on every lookup of a single order goes unanswered for `lookups_lost_s`; the account, the open orders and the
        positions still read."""
        self.down_s = down_s
        place = self.b.place

        def dies(req: Any) -> Any:
            if wanted(req):
                self.b.place = place
                self.b.fail_gets = 10**6
                self.lookups_back = self.clock() + dt.timedelta(seconds=lookups_lost_s)
                raise ProcessDied
            return place(req)

        def back() -> None:
            if self.lookups_back is not None and self.clock() >= self.lookups_back:
                self.b.fail_gets = 0

        self.b.place = dies
        self.clock.on_sleep.append(back)
        real = self.match
        self.match = lambda: (back(), real())[1]  # type: ignore[method-assign,func-returns-value]

    # ---- the broker and market-data
    def cancels_confirmed_after(self, seconds: float) -> None:
        """The first cancel asked of the broker is confirmed only `seconds` later; the later ones at once."""
        self.b.slow_cancel = True
        cancel = self.b.cancel

        def asked(*a: Any, **k: Any) -> Any:
            if self.cancel_asked is None:
                self.cancel_asked = self.clock()
            return cancel(*a, **k)

        def confirm() -> None:
            late = self.cancel_asked is not None and (self.clock() - self.cancel_asked).total_seconds() >= seconds
            if late and self.b.slow_cancel:
                self.b.slow_cancel = False
                self.b.settle()
                self.cancel_done = self.clock()

        self.b.cancel = asked
        self.clock.on_sleep.append(confirm)
        real = self.match
        self.match = lambda: (confirm(), real())[1]  # type: ignore[method-assign,func-returns-value]

    def option_quotes_lost(self, start: dt.datetime, seconds: float) -> joined.Fault:
        """Market-data answers 503 for the option quote alone; bars, chain, halts and the calendar stay healthy."""
        fault = joined.Fault("option_quote", "failing", start, start + dt.timedelta(seconds=seconds))
        route = self.md.route

        def answer(request: httpx.Request) -> httpx.Response:
            if request.url.path.startswith("/option/quote/") and fault.on(self.clock()):
                fault.fired += 1
                return httpx.Response(503, json={"error": {"codes": ["UPSTREAM_TRANSPORT"], "detail": ""}})
            return route(request)

        self.md.route = answer  # type: ignore[method-assign]
        return fault

    def broker_marks(self, occ: str, price: Callable[[dt.datetime], str]) -> None:
        """The broker's own mark for the position, as its positions rows give it."""

        def mark() -> None:
            self.b.marks[occ] = Decimal(price(self.clock()))

        mark()
        self.at_every_step(mark)

    def quotes_aged(self, start: dt.datetime, seconds: float) -> None:
        """From `start` on every option quote is `seconds` old. The market itself goes on trading at its bid."""

        def ages() -> None:
            if self.clock() >= start:
                self.script.quote_age_s = seconds

        self.at_every_step(ages)

    def at_every_step(self, act: Callable[[], None]) -> None:
        """Each time the night's clock moves: while a program waits, and between the polls."""
        self.clock.on_sleep.append(act)
        real = self.match
        self.match = lambda: (act(), real())[1]  # type: ignore[method-assign,func-returns-value]

    def contract_expires(self, day: dt.date) -> str:
        """The script's contracts expire on `day` and not on the session's own day. Returns the signal's contract."""
        self.script.m.exp = day.strftime("%y%m%d")
        route = self.md.route

        def answer(request: httpx.Request) -> httpx.Response:
            q = request.url.params
            if request.url.path.startswith("/option/contracts/"):
                first = q.get("expiry") or q.get("expiry_gte", "")
                last = q.get("expiry") or q.get("expiry_lte", "")
                if not first <= day.isoformat() <= last:
                    return httpx.Response(200, json={"root": "", "contracts": [], "open_interest": {}})
            return route(request)

        self.md.route = answer  # type: ignore[method-assign]
        return f"SPY{self.script.m.exp}C00581000"

    # ---- reading the night back
    def armed_at(self) -> list[dt.datetime]:
        """Each moment the gateway was found newly armed."""
        out, was = [], False
        for at, armed, _ in self.arming:
            if armed and not was:
                out.append(at)
            was = armed
        return out

    def without_a_stop(self) -> list[tuple[dt.datetime, float]]:
        """Every stretch in which something was held and no stop was resting at the broker: when it began, seconds."""
        out: list[tuple[dt.datetime, float]] = []
        since: dt.datetime | None = None
        for at, _, held, stops in self.seen.states:
            bare = held > 0 and stops == 0
            if bare and since is None:
                since = at
            elif not bare and since is not None:
                out.append((since, (at - since).total_seconds()))
                since = None
        if since is not None:
            out.append((since, float("inf")))
        return out

    def refusals(self) -> list[tuple[str, tuple[str, ...]]]:
        """(time, reason codes) of every `rejected` row in execution's journal: what the session's scorer reads."""
        return [
            (str(x["ts"]), tuple(x.get("reason_codes") or [x.get("reason_code")]))
            for x in self.execution_rows()
            if x.get("event") == "rejected"
        ]
