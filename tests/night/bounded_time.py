"""Execution's `BoundedStore` (its time limit on the lease store) on the simulated clock of a night.

That limit runs on real time and on a thread of its own, so a night cannot simply put a slow store in its place: the
code under test is the limit itself, and what the next poll does with an answer that came late. Here the real class
runs, thread and all. Only the time it reads and waits by is the night's:

  * `monotonic()` is the night's clock;
  * the caller's wait for an answer moves that clock, in steps, until the answer is there or its limit has passed;
  * the store under it (`Parked`) holds a call until the night's clock has come to the moment it answers, whoever
    moved the clock there: the caller, or the polls after it has gone on.

One side runs at a time, so a night gives the same result every time."""

from __future__ import annotations

import datetime as dt
import threading
from collections.abc import Callable
from importlib import import_module
from types import SimpleNamespace
from typing import Any, Final

STEP_S: Final = 0.25
STUCK_S: Final = 30.0  # of real time: a thread that has not answered by then never will


class Lost(ConnectionError):
    """The connection failed."""


class Parked:
    """A lease store in front of `store`: slow, frozen or gone at chosen times. Called on `BoundedStore`'s thread."""

    def __init__(self, store: Any, clock: Callable[[], dt.datetime]) -> None:
        self.store, self.clock = store, clock
        self.delay_s = 0.0
        self.frozen: list[tuple[dt.datetime, dt.datetime]] = []
        self.gone: list[tuple[dt.datetime, dt.datetime]] = []
        self.calls: list[tuple[str, dt.datetime, dt.datetime, str]] = []  # name, begun, over, how
        self.discarded = 0
        self.cond = threading.Condition()
        self.until: dt.datetime | None = None  # a call is held until then
        self.cutting = False

    def freeze(self, start: dt.datetime, seconds: float) -> None:
        self.frozen.append((start, start + dt.timedelta(seconds=seconds)))

    def drop(self, start: dt.datetime, seconds: float) -> None:
        self.gone.append((start, start + dt.timedelta(seconds=seconds)))

    def _due(self, begun: dt.datetime) -> dt.datetime:
        at = begun + dt.timedelta(seconds=self.delay_s)
        for a, b in sorted(self.frozen):
            if a <= at < b:
                at = b
        return at

    def _call(self, name: str, *args: Any) -> Any:
        begun = self.clock()
        if any(a <= begun < b for a, b in self.gone):
            self.calls.append((name, begun, begun, "gone"))
            raise Lost("connection refused")
        due = self._due(begun)
        with self.cond:
            while self.clock() < due and not self.cutting:
                self.until = due
                self.cond.notify_all()
                self.cond.wait(STUCK_S)
            self.until, cut, self.cutting = None, self.cutting, False
        self.calls.append((name, begun, self.clock(), "cut" if cut else "ok"))
        if cut:
            raise Lost("the connection was shut down")
        return getattr(self.store, name)(*args)

    def acquire(self, account_ref: str, holder: str, ttl: dt.timedelta) -> Any:
        return self._call("acquire", account_ref, holder, ttl)

    def current(self, account_ref: str) -> Any:
        return self._call("current", account_ref)

    # what BoundedStore asks of a store it gives up on
    def cut(self) -> None:
        with self.cond:
            self.cutting = self.until is not None
            self.cond.notify_all()

    def discard(self) -> None:
        self.discarded += 1

    def held(self) -> bool:
        """A call is held, and nothing but time or a cut lets it go."""
        with self.cond:
            if self.until is not None and (self.clock() >= self.until or self.cutting):
                self.cond.notify_all()
                return False
            return self.until is not None


def bounded(monkeypatch: Any, store: Any, clock: Any, wait: Callable[[float], None]) -> tuple[Any, Parked]:
    """(the real `BoundedStore` in front of a `Parked` store, that store). `wait` moves the night's clock."""
    mod: Any = import_module("quantdesk_execution.lease.bounded")
    parked = Parked(store, clock)

    def now() -> float:
        return float(clock().timestamp())

    def settled(over: Callable[[], bool]) -> bool:
        """Real time only: until `over`, or until the thread can do nothing more before the clock moves."""
        for _ in range(int(STUCK_S / 0.001)):
            if over():
                return True
            if parked.held():
                return over()
            threading.Event().wait(0.001)
        raise AssertionError("the store's thread neither ended nor waits")

    def until(over: Callable[[], bool], timeout: float) -> bool:
        end = now() + timeout
        while not settled(over):
            left = end - now()
            if left <= 0:
                return False
            wait(min(STEP_S, left))
        return True

    class Event(threading.Event):
        def wait(self, timeout: float | None = None) -> bool:
            return super().wait() if timeout is None else until(self.is_set, timeout)

    class Condition(threading.Condition):
        def wait_for(self, predicate: Callable[[], Any], timeout: float | None = None) -> bool:  # type: ignore[override]
            if timeout is None:
                return bool(super().wait_for(predicate))
            self.release()
            try:
                return until(lambda: bool(predicate()), timeout)
            finally:
                self.acquire()

    monkeypatch.setattr(mod, "time", SimpleNamespace(monotonic=now))
    monkeypatch.setattr(
        mod,
        "threading",
        SimpleNamespace(Event=Event, Condition=Condition, Thread=threading.Thread, Lock=threading.Lock),
    )
    limit: Any = mod.BoundedStore(parked)

    def catch_up() -> None:
        """The clock has moved: a call whose moment has come ends now, not at the next ask."""
        if parked.until is not None and clock() >= parked.until:
            settled(lambda: limit._call is None)

    clock.on_sleep.append(catch_up)
    return limit, parked
