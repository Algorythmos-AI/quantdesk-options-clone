"""A stand-in for the lease database, for whole nights on the simulated clock: execution's own `PostgresLeaseStore` runs
on it, through connections that can be refused, hang or be cut. It knows the statements that store sends and no others.

What it keeps of Postgres: the row with the server's own time, one session per connection, and the session-level advisory
lock, which a session holds until the server knows that session has ended. What it is not: Postgres. The short tests of
execution's database rule run against a real one; the times here (how long a dead session lingers) are chosen by a test.

  refuse   the server is down: every open connection is broken, its session and its lock are gone, nobody can connect
  hang     the server is frozen: a call on an open connection returns only when the server does, or after `limit_s` when
           the caller keeps a limit of its own; a new connection is given up after its connect timeout. Sessions and
           locks stay, those of connections the caller closed meanwhile included
  drop     the open connections are cut and the server is up: new ones are taken at once, while the cut ones' sessions
           keep their locks for `lingers_s`
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Final

CONNECT_TIMEOUT_S: Final = 5.0  # execution's lease/connect.py
MODES: Final = ("refuse", "hang", "drop")


class OperationalError(Exception):
    """What psycopg raises when the server cannot be reached or the connection is gone."""


@dataclass
class Outage:
    start: dt.datetime
    end: dt.datetime
    mode: str
    lingers_s: float = 0.0
    fired: int = 0  # calls and connects that met it
    begun: bool = False


@dataclass
class Session:
    until: dt.datetime | None = None  # its client is gone: the server ends it then
    locks: set[int] = field(default_factory=set)


class Database:
    def __init__(self, clock: Callable[[], dt.datetime], wait: Callable[[float], None]) -> None:
        self.clock, self.wait = clock, wait
        self.limit_s: float | None = None  # a limit the caller keeps on its own calls (None: none, as today)
        self.rows: dict[str, tuple[str, int, dt.datetime]] = {}
        self.sessions: list[Session] = []
        self.connections: list[Connection] = []
        self.outages: list[Outage] = []
        self.waited: list[tuple[dt.datetime, float]] = []  # each call or connect that had to wait: when, seconds

    def outage(self, start: dt.datetime, seconds: float, mode: str, lingers_s: float = 0.0) -> Outage:
        if mode not in MODES:
            raise ValueError(mode)
        o = Outage(start, start + dt.timedelta(seconds=seconds), mode, lingers_s)
        self.outages.append(o)
        return o

    def _now(self) -> Outage | None:
        """The outage of this moment, with what its start did to the open connections and what has ended since."""
        now = self.clock()
        for o in self.outages:
            if now >= o.start and not o.begun:
                o.begun = True
                if o.mode != "hang":
                    for c in self.connections:
                        c.cut = True
                        c.session.until = now if o.mode == "refuse" else now + dt.timedelta(seconds=o.lingers_s)
                    self.connections = []
        current = next((o for o in self.outages if o.start <= now < o.end and o.mode != "drop"), None)
        if current is None or current.mode != "hang":  # a frozen server ends no session
            self.sessions = [s for s in self.sessions if s.until is None or s.until > now]
        return current

    def _through(self, limit: float | None) -> None:
        """Returns when the server answers; raises when it is down or the caller's `limit` runs out first."""
        began, o = self.clock(), self._now()
        while o is not None:
            o.fired += 1
            if o.mode == "refuse":
                raise OperationalError("connection refused")
            while (now := self.clock()) < o.end:
                spent = (now - began).total_seconds()
                if limit is not None and spent >= limit:
                    self.waited.append((began, spent))
                    raise OperationalError("timeout expired")
                left = (o.end - now).total_seconds()
                self.wait(min(1.0, left, left if limit is None else limit - spent))
            o = self._now()
        if (spent := (self.clock() - began).total_seconds()) > 0:
            self.waited.append((began, spent))

    def connect(self) -> Connection:
        self._through(CONNECT_TIMEOUT_S if self.limit_s is None else min(CONNECT_TIMEOUT_S, self.limit_s))
        c = Connection(self, Session())
        self.sessions.append(c.session)
        self.connections.append(c)
        return c

    def process_died(self) -> None:
        """The client's process ended: its sockets are closed, and the server ends those sessions when it runs."""
        for c in list(self.connections):
            c.close()

    def answer(self, session: Session, sql: str, p: dict[str, Any]) -> tuple[Any, ...] | None:
        now = self.clock()
        if "pg_try_advisory_lock" in sql:
            key = p["k"]
            if any(key in s.locks for s in self.sessions if s is not session):
                return (False,)
            session.locks.add(key)
            return (True,)
        if sql.lstrip().startswith("INSERT INTO qd_execution_lease"):
            ref, holder = p["ref"], p["holder"]
            ttl = dt.timedelta(seconds=int(str(p["ttl"]).removesuffix(" seconds")))
            row = self.rows.get(ref)
            if row is None:
                token = 1
            elif row[0] == holder or row[2] <= now:
                token = row[1] if row[0] == holder and row[2] > now else row[1] + 1
            else:
                return None
            self.rows[ref] = (holder, token, now + ttl)
            return token, now + ttl
        if sql.startswith("SELECT holder, token, expires_at > now()"):
            row = self.rows.get(p["ref"])
            return None if row is None else (row[0], row[1], row[2] > now)
        if sql.lstrip().startswith(("SET statement_timeout", "CREATE TABLE IF NOT EXISTS qd_execution_lease")):
            return None
        raise AssertionError(f"a statement this stand-in does not know: {sql}")


class Connection:
    """As much of a psycopg connection (autocommit) as `PostgresLeaseStore` uses."""

    def __init__(self, db: Database, session: Session) -> None:
        self.db, self.session = db, session
        self.cut = False  # by the server or the link: the client learns it at its next call
        self.closed = False
        self._row: tuple[Any, ...] | None = None

    def execute(self, sql: str, params: dict[str, Any] | None = None) -> Connection:
        if self.closed:
            raise OperationalError("the connection is closed")
        self.db._now()
        if self.cut:
            self.closed = True
            raise OperationalError("server closed the connection unexpectedly")
        self.db._through(self.db.limit_s)
        self._row = self.db.answer(self.session, sql, params or {})
        return self

    def fetchone(self) -> tuple[Any, ...] | None:
        return self._row

    def close(self) -> None:
        if not self.closed:
            self.closed = True
            if not self.cut:
                self.session.until = self.db.clock()
                self.db.connections.remove(self)


class SlowStore:
    """A lease store in front of another one, at its two calls (`acquire`, `current`), whatever is behind them and
    whoever bounds them: a settable delay, a freeze and a drop.

      delay_s   each call is answered so much later
      freeze    calls begun or waiting before `end` are answered only then
      drop      calls until `end` fail at once

    The answer is the one of the moment the store gives it, not of the moment it was asked. A call that waits spends
    time through `wait`, on whichever thread the caller makes it."""

    def __init__(self, store: Any, clock: Callable[[], dt.datetime], wait: Callable[[float], None]) -> None:
        self.store, self.clock, self.wait = store, clock, wait
        self.delay_s = 0.0
        self.frozen: list[tuple[dt.datetime, dt.datetime]] = []
        self.dropped: list[tuple[dt.datetime, dt.datetime]] = []
        self.calls: list[tuple[str, dt.datetime, float, str]] = []  # name, begun, seconds waited, "ok" or "dropped"

    def freeze(self, start: dt.datetime, seconds: float) -> None:
        self.frozen.append((start, start + dt.timedelta(seconds=seconds)))

    def drop(self, start: dt.datetime, seconds: float) -> None:
        self.dropped.append((start, start + dt.timedelta(seconds=seconds)))

    def due(self, begun: dt.datetime) -> dt.datetime:
        """When a call begun then is answered."""
        at = begun + dt.timedelta(seconds=self.delay_s)
        for a, b in sorted(self.frozen):
            if a <= at < b:
                at = b
        return at

    def _call(self, name: str, *args: Any) -> Any:
        begun = self.clock()
        if any(a <= begun < b for a, b in self.dropped):
            self.calls.append((name, begun, 0.0, "dropped"))
            raise OperationalError("server closed the connection unexpectedly")
        at = self.due(begun)
        while (left := (at - self.clock()).total_seconds()) > 0:
            self.wait(min(1.0, left))
        self.calls.append((name, begun, (self.clock() - begun).total_seconds(), "ok"))
        return getattr(self.store, name)(*args)

    def acquire(self, account_ref: str, holder: str, ttl: dt.timedelta) -> Any:
        return self._call("acquire", account_ref, holder, ttl)

    def current(self, account_ref: str) -> Any:
        return self._call("current", account_ref)
