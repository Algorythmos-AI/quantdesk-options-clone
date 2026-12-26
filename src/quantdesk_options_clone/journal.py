# Ported from trading-lab-research@cde6f7ae src/wt/live/runner_o.py (write, journaled_trades); changes: every line is chained and fsynced by quantdesk_core.ledger, a failed write is reported to the caller (which stops entries, H4), records are canonical JSON; the keys of the pages raised, read back after a restart
"""The engine's hash-chained journal: arm, intents, fills, exits, trades, latches, checks, pages."""

from __future__ import annotations

import contextlib
import datetime as dt
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from quantdesk_core import ledger


class Journal:
    def __init__(self, path: Path, now: Any = None) -> None:
        self.path = path
        self._now = now or (lambda: dt.datetime.now(dt.UTC))
        self.failed = False  # a write has failed: no new entries until the journal is back (H4)

    def init(self) -> str:
        """Start the journal: its genesis line, written once by an explicit command (`init-journal`), never on a start. A
        journal that is missing at session time is a refusal to trade, not a file to create."""
        return ledger.create(self.path, {"ts": self._now().isoformat(), "event": "journal_created"})

    def exists(self) -> bool:
        return self.path.exists()

    def write(self, event: str, **kw: Any) -> bool:
        """Append one record. Never raises: a full disk must not stop an engine that holds a position. A failure sets
        `failed`, and the runner turns entries off."""
        rec: dict[str, Any] = {"ts": self._now().isoformat(), "event": event, **_plain(kw)}
        if (ident := kw.get("trade_id")) and "idem" not in rec:
            rec["idem"] = f"{ident}:{event}"
        try:
            line = ledger.append(self.path, rec)
        except ledger.LedgerWriteError as e:
            self.failed = True
            line = json.dumps({"event": "journal_write_failed", "code": e.codes[0] if e.codes else "?", "for": event})
            ok = False
        else:
            self.failed = False
            ok = True
        with contextlib.suppress(OSError, ValueError):
            print(line, flush=True)
        return ok

    def broken(self) -> list[str]:
        """The breaks in the chain (core's verification result); empty when intact (#717)."""
        return ledger.verify_chain(self.path)

    def has_event(self, event: str, day: dt.date, tz: dt.tzinfo) -> bool:
        """True when a record of `event` was written on `day` (the record's time read in `tz`)."""
        return self.first_at(event, day, tz) is not None

    def first_at(self, event: str, day: dt.date, tz: dt.tzinfo) -> dt.datetime | None:
        """When the first record of `event` on `day` was written (its time read in `tz`), or None."""
        try:
            with self.path.open() as fh:
                for line in fh:
                    try:
                        r = json.loads(line)
                    except ValueError:
                        continue
                    if r.get("event") != event:
                        continue
                    try:
                        at = dt.datetime.fromisoformat(str(r.get("ts")))
                    except ValueError:
                        continue
                    if at.tzinfo is not None and at.astimezone(tz).date() == day:
                        return at.astimezone(tz)
        except FileNotFoundError:
            pass
        return None

    def page_keys(self) -> set[str] | None:
        """The keys of every `page` record: the pages this engine raised. None when the journal cannot be read, so a
        caller that re-sends what is missing sends nothing rather than everything."""
        out: set[str] = set()
        try:
            with self.path.open() as fh:
                for line in fh:
                    try:
                        r = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(r, dict) and r.get("event") == "page" and r.get("key"):
                        out.add(str(r["key"]))
        except (OSError, UnicodeDecodeError):
            return None
        return out

    def booked_trades(self, day: dt.date | None = None, tz: dt.tzinfo | None = None) -> set[str]:
        """The trades with a `trade_closed` record; with `day`, one written on that day (its time read in `tz`)."""
        out: set[str] = set()
        try:
            with self.path.open() as fh:
                for line in fh:
                    try:
                        r = json.loads(line)
                    except ValueError:
                        continue
                    if r.get("event") == "trade_closed" and r.get("trade_id"):
                        if day is not None and not _written_on(r, day, tz):
                            continue
                        out.add(str(r["trade_id"]))
        except FileNotFoundError:
            pass
        return out


def _written_on(r: Mapping[str, Any], day: dt.date, tz: dt.tzinfo | None) -> bool:
    try:
        at = dt.datetime.fromisoformat(str(r.get("ts")))
    except ValueError:
        return False
    return at.tzinfo is not None and at.astimezone(tz).date() == day


def _plain(x: Any) -> Any:
    """Values the canonical JSON of the ledger accepts: sets become sorted lists, times strings, Decimals floats."""
    if isinstance(x, dict):
        return {str(k): _plain(v) for k, v in x.items()}
    if isinstance(x, list | tuple):
        return [_plain(v) for v in x]
    if isinstance(x, set | frozenset):
        return sorted(_plain(v) for v in x)
    if isinstance(x, dt.datetime | dt.date | dt.time):
        return x.isoformat()
    if hasattr(x, "quantize"):
        return float(x)
    return x
