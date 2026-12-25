"""Whole nights in which the lease database is refused, hangs or drops its connections (`tests/night/database.py`),
with the script's trade open. They record what the order service of the checkout does. Asserted: that the fault
happened, and what holds whatever the rule for a lost database is (never more sold than held, no order over another)."""

from __future__ import annotations

import datetime as dt
import json
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests.night import joined

try:
    joined.load()
except joined.NotInstalled as e:
    pytest.skip(f"needs a quantdesk-execution checkout installed editable: {e}", allow_module_level=True)

from tests.night.database import Database, OperationalError, SlowStore
from tests.night.faulted import FaultedNight
from tests.night.test_faulted_nights import Prop, _night_of, _record

PostgresLeaseStore: Any = import_module("quantdesk_execution.lease.lease").PostgresLeaseStore
T0 = dt.datetime(2026, 12, 2, 15, 0, tzinfo=dt.UTC)
TTL = dt.timedelta(seconds=120)


def _db() -> tuple[Any, Database, Any]:
    c = SimpleNamespace(t=T0)

    def wait(s: float) -> None:
        c.t += dt.timedelta(seconds=s)

    db = Database(lambda: c.t, wait)
    return c, db, PostgresLeaseStore(db.connect)


def test_the_lease_goes_to_one_holder_and_to_the_next_with_a_higher_token() -> None:
    c, db, a = _db()
    b = PostgresLeaseStore(db.connect)
    assert a.acquire("x", "a", TTL).token == 1 and a.acquire("x", "a", TTL).token == 1
    assert b.acquire("x", "b", TTL) is None and a.current("x") == ("a", 1, True)
    db.connections[0].close()
    assert b.acquire("x", "b", TTL) is None  # the lock is free, the row still runs
    c.t += TTL
    assert b.acquire("x", "b", TTL).token == 2


def test_a_refused_database_answers_nothing_at_once_and_is_connected_to_again() -> None:
    c, db, s = _db()
    s.acquire("x", "a", TTL)
    db.outage(T0, 30, "refuse")
    for _ in range(3):
        with pytest.raises(OperationalError):
            s.acquire("x", "a", TTL)
    assert c.t == T0
    c.t += dt.timedelta(seconds=30)
    assert s.acquire("x", "a", TTL).token == 1


def test_a_frozen_database_holds_a_call_until_it_is_back_or_the_callers_own_limit() -> None:
    c, db, s = _db()
    s.acquire("x", "a", TTL)
    db.outage(T0, 30, "hang")
    assert s.current("x") == ("a", 1, True) and c.t == T0 + dt.timedelta(seconds=30)
    db.outage(c.t, 30, "hang")
    db.limit_s, began = 2.0, c.t
    with pytest.raises(OperationalError):
        s.current("x")
    assert (c.t - began).total_seconds() == 2 and [x for _, x in db.waited] == [30, 2]
    db.limit_s, began = None, c.t
    with pytest.raises(OperationalError):
        db.connect()
    assert (c.t - began).total_seconds() == 5


def test_a_cut_connection_s_session_keeps_the_lock_while_it_lingers() -> None:
    c, db, s = _db()
    s.acquire("x", "a", TTL)
    db.outage(T0, 1, "drop", lingers_s=20)
    with pytest.raises(OperationalError):
        s.acquire("x", "a", TTL)
    assert s.acquire("x", "a", TTL) is None and s.current("x") == ("a", 1, True)  # refused by its own dead session
    c.t += dt.timedelta(seconds=20)
    assert s.acquire("x", "a", TTL).token == 1


class DatabaseNight(FaultedNight):
    """The faulted night with its lease in the stand-in. A new process has a store, and connections, of its own."""

    def __init__(self, tmp: Path) -> None:
        super().__init__(tmp)
        self.db = Database(self.clock, self._wait)
        self._on_database()

    def _wait(self, seconds: float) -> None:
        self.clock.sleep(seconds)
        self.match()  # the market goes on while the order service waits

    def _on_database(self) -> None:
        self.rig.lease_store = PostgresLeaseStore(self.db.connect)
        self.rig.lease.store = self.rig.lease_store

    def _died(self) -> None:
        self.db.process_died()
        super()._died()

    def _next_process(self) -> None:
        self.rig.lease_store = PostgresLeaseStore(self.db.connect)
        super()._next_process()


@pytest.mark.parametrize(
    ("start", "mode", "seconds", "lingers_s"),
    [
        ("10:28", "refuse", 30, 0),
        ("10:28", "refuse", 300, 0),  # over the exit due at 10:31, and longer than the lease
        ("10:28", "hang", 30, 0),
        ("10:30", "hang", 90, 0),  # over the exit
        ("10:28", "drop", 1, 0),
        ("10:30", "drop", 1, 150),  # over the exit: the cut session's lock outlives the lease
    ],
)
def test_the_lease_database_is_lost_with_a_trade_open(
    tmp_path: Path, record_property: Prop, start: str, mode: str, seconds: float, lingers_s: float
) -> None:
    n = _night_of(DatabaseNight, tmp_path, lambda n: n.db.outage(n.at(start), seconds, mode, lingers_s))
    _record(n, record_property)
    poll = max((s for _, s in n.db.waited), default=0.0)
    seen = {"start": start, "mode": mode, "seconds": seconds, "lingers_s": lingers_s, "longest_wait_s": poll}
    record_property("database", json.dumps(seen))
    print("DATABASE", json.dumps(seen), "PAGES", n.rig.pages)
    if not n.db.outages[0].begun or (mode != "drop" and not n.db.outages[0].fired):
        pytest.fail("the database was never lost")
    assert n.seen.violations == [] and n.seen.max_contracts == 1


def test_the_slow_store_delays_freezes_and_drops_each_call() -> None:
    c, db, a = _db()
    s = SlowStore(a, db.clock, db.wait)
    assert s.acquire("x", "a", TTL).token == 1 and c.t == T0
    s.delay_s = 1.5
    assert s.current("x") == ("a", 1, True) and c.t == T0 + dt.timedelta(seconds=1.5)
    s.freeze(c.t + dt.timedelta(seconds=1), 200)  # begins while the call waits, and outlasts the lease
    assert s.current("x") == ("a", 1, False) and c.t == T0 + dt.timedelta(seconds=202.5)
    s.drop(c.t, 10)
    with pytest.raises(OperationalError):
        s.acquire("x", "a", TTL)
    assert [(n, w, how) for n, _, w, how in s.calls][1:] == [
        ("current", 1.5, "ok"),
        ("current", 201.0, "ok"),
        ("acquire", 0.0, "dropped"),
    ]


class SlowStoreNight(FaultedNight):
    """The faulted night with its lease behind a slow store. The store's own state outlives a process."""

    def __init__(self, tmp: Path) -> None:
        super().__init__(tmp)
        self.slow = SlowStore(self.rig.lease_store, self.clock, self._wait)
        self.rig.lease_store = self.rig.lease.store = self.slow

    def _wait(self, seconds: float) -> None:
        self.clock.sleep(seconds)
        self.match()


@pytest.mark.parametrize(
    ("kind", "start", "seconds"),
    [
        ("delay", "09:30", 0.5),
        ("delay", "09:30", 1.5),  # over a poll's wait for the lease, if it keeps one of a second
        ("freeze", "10:30", 90),  # over the exit
        ("freeze", "10:28", 300),  # longer than the lease
        ("drop", "10:28", 30),
        ("drop", "10:28", 300),
    ],
)
def test_the_lease_store_is_slow_frozen_or_dropped_with_a_trade_open(
    tmp_path: Path, record_property: Prop, kind: str, start: str, seconds: float
) -> None:
    def prepare(n: SlowStoreNight) -> None:
        if kind == "delay":
            n.slow.delay_s = seconds
        else:
            getattr(n.slow, kind)(n.at(start), seconds)

    n = _night_of(SlowStoreNight, tmp_path, prepare)
    _record(n, record_property)
    longest = max((w for _, _, w, _ in n.slow.calls), default=0.0)
    dropped = sum(how == "dropped" for *_, how in n.slow.calls)
    seen = {"kind": kind, "start": start, "seconds": seconds, "longest_wait_s": longest, "dropped": dropped}
    record_property("store", json.dumps(seen))
    print("STORE", json.dumps(seen), "PAGES", n.rig.pages)
    assert (dropped if kind == "drop" else longest) > 0
    assert n.seen.violations == [] and n.seen.max_contracts == 1
