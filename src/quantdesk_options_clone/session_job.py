# Ported from trading-lab-research@cde6f7ae src/wt/live/runner_o.py (run, reset_latch); changes: no mode or role switches, keys and the broker are gone, the gateway and market-data are reached over HTTP, pages through the api relay, no dead-man ping, the owner's latch reset stays; the calendar page keys carry the session date; the flat check runs before session_end when no poll ran it, session_end says what it read, a page lost at the close is journaled
"""The production session job: `python -m quantdesk_options_clone session` (jobs.yaml: 09:00 New York).

Exits 0 on a day with no session, and on a finished session; 2 when it could not start (configuration, calendar, pages);
3 when another session of this engine holds the lock.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import fcntl
import json
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, TextIO

from pydantic import SecretStr
from quantdesk_core import alerts as core_alerts
from quantdesk_core.clock import CalendarError
from quantdesk_core.config import read_secret
from quantdesk_core.errors import FailClosedError

from quantdesk_options_clone import clone_names, events, paths
from quantdesk_options_clone.apiclient import HttpApi
from quantdesk_options_clone.config import load_config, load_yaml, read_account_ref
from quantdesk_options_clone.intents import HttpGateway
from quantdesk_options_clone.journal import Journal
from quantdesk_options_clone.limits import Limits
from quantdesk_options_clone.marketdata import DataError, HttpMarketData
from quantdesk_options_clone.regime import NEW_YORK
from quantdesk_options_clone.runner import ARM_AT, Runner

CONNECT_TRIES, CONNECT_WAIT_S = 5, 60.0
LOOP_ERRORS_PAGED = 3  # polls that raised in a row before the loop pages and turns entries off
LOCK_NAME = "options-clone-session.lock"


def close_pager(pager: Any, journal: Journal) -> bool:
    """Close the pager, before any trading started or at the session's end. With core 0.3.1 `close` raises for a
    priority-5 page it leaves unsent (or that the relay answered `PAGE_LOST`, QD-DEC-0004): journal and log it, and let
    the job exit with its own code rather than a traceback. False when a page was lost."""
    try:
        pager.close()
    except core_alerts.PageLostError:
        journal.write("page_lost")
        log("page_lost")
        return False
    return True


def log(event: str, **kw: Any) -> None:
    """One JSON line on stdout. A broken or closed log stream is ignored, as the journal ignores it: the job must go on
    to manage any open position."""
    with contextlib.suppress(OSError, ValueError):
        print(json.dumps({"event": event, **kw}), flush=True)


def lock(state: Path) -> TextIO | None:
    state.mkdir(parents=True, exist_ok=True)
    fh = (state / LOCK_NAME).open("w")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        return None
    return fh


def make_api(cfg: dict[str, Any], key: SecretStr | None = None) -> HttpApi:
    """The api client, signing with the machine key in the secret file `qd_publish_key` (or the `key` already read).
    Without the secret the client reads unsigned, is refused, and the runner trades its fallback names, paged."""
    if key is None:
        try:
            key = read_secret("qd_publish_key")
        except FailClosedError:
            key = None
    a = cfg["api"]
    return HttpApi(a["base_url"], float(a.get("timeout_s", 5)), key_id=str(a["key_id"]), key=key)


def read_key() -> SecretStr:
    """The machine key (secret file `qd_publish_key`): it signs the gateway calls, the api reads and the page relay."""
    return read_secret("qd_publish_key")


class Heartbeat:
    """Posts the gateway heartbeat every few seconds from its own thread, so a slow poll never lets it lapse (30 s of silence
    is kill state 1 on the gateway: entries off and its working entries cancelled, lifted by itself once heartbeats
    resume). It attests the loop, not the thread: the loop calls `touch()` after every completed poll, and the thread
    stops posting once `stale_after_s` have passed without one, so a hung loop is silent on the gateway's side within
    `stale_after_s` + 30 s. `stale_after_s` is sized to the slowest honest poll (three gateway reads of 5 s each, the
    market-data retry), not to the poll interval, so a slow poll never cancels a working entry."""

    def __init__(
        self,
        gateway: HttpGateway,
        every_s: float = 5.0,
        stale_after_s: float = 120.0,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._g, self._every, self._stale, self._mono = gateway, every_s, stale_after_s, monotonic
        self._touched = monotonic()
        self._stop = threading.Event()
        self._t = threading.Thread(target=self._run, name="heartbeat", daemon=True)

    def touch(self) -> None:
        """The loop completed a poll."""
        self._touched = self._mono()

    def beat(self) -> bool:
        """One heartbeat, if the loop is alive; False when it was withheld."""
        if self._mono() - self._touched > self._stale:
            return False
        self._g.heartbeat()
        return True

    def _run(self) -> None:
        while not self._stop.is_set():
            self.beat()
            self._stop.wait(self._every)

    def start(self) -> None:
        self.touch()  # the loop starts now, not when the object was made (the calendar wait can be long)
        self._t.start()

    def stop(self) -> None:
        self._stop.set()


def run(
    config: Path, risk: Path, data_dir: Path, config_dir: Path, exits_only: bool = False, day: dt.date | None = None
) -> int:
    """The session. `config_dir` holds options_desk.yaml and events/ (the repository's config/ in the image)."""
    try:
        cfg = load_config(config)
        lim = Limits.from_risk(load_yaml(risk))
    except (FailClosedError, KeyError, ValueError) as e:
        log("not_configured", error=e.__class__.__name__)
        return 2
    state = data_dir / "state"
    journal = Journal(data_dir / "journal" / "options_clone.jsonl")
    if not journal.exists():
        log("journal_missing", hint="run init-journal once")
        return 2
    held = lock(state)
    if held is None:
        log("another_session_holds_the_lock")
        return 3
    try:
        data = HttpMarketData(cfg["market_data"]["base_url"], float(cfg["market_data"].get("timeout_s", 5)))
        g = cfg["gateway"]
        try:
            key = read_key()
        except FailClosedError as e:
            log("key_not_configured", codes=list(getattr(e, "codes", ())))
            return 2
        api = make_api(
            cfg, key
        )  # the same machine key signs the api reads: a focus edition is never missed for a secret
        gateway = HttpGateway(
            g["base_url"],
            g["intents_path"],
            g["heartbeat_path"],
            g["state_path"],
            g["reconcile_path"],
            str(g["key_id"]),
            key,
            float(g.get("timeout_s", 5)),
        )
        poll = float(cfg["feeds"]["poll_s"])
        beat = Heartbeat(gateway, stale_after_s=max(120.0, 6 * poll))
        # The engine has no egress: its pages go to the api's internal relay, and it sends no dead-man ping (the
        # off-host check watches the api's snapshots and the host timers).
        pager = paths.session_pager(state, cfg["api"]["alert_relay_url"], str(cfg["api"]["key_id"]), key)
        now = dt.datetime.now(NEW_YORK)
        day = day or now.date()
        try:  # the owner's account label: required, never baked (an intent under another ref is refused at the gateway)
            g["account_ref"] = read_account_ref(data_dir)
        except FailClosedError as e:
            log("account_not_configured", codes=list(e.codes))
            journal.write("account_not_configured", codes=list(e.codes))
            pager.fire(
                f"options-clone-account-{day.isoformat()}",
                "Options clone did not start: the account file",
                "The owner's account file is missing or invalid; the code is in the journal. No session today.",
                5,
            )
            close_pager(pager, journal)
            return 2
        calendar = None
        for attempt in range(CONNECT_TRIES):
            try:
                calendar, _ = data.calendar()
                break
            except DataError as e:
                log("calendar_read_failed", attempt=attempt + 1, error=e.__class__.__name__, detail=str(e)[:64])
                time.sleep(CONNECT_WAIT_S)
        if calendar is None:
            pager.fire(
                f"options-clone-calendar-{day.isoformat()}",
                "Options clone could not read the calendar",
                "Five tries failed.",
                5,
            )
            close_pager(pager, journal)
            return 2
        try:
            if calendar.session_for(day) is None:
                journal.write("no_session", session=day.isoformat())
                close_pager(pager, journal)
                return 0
        except CalendarError:
            pager.fire(
                f"options-clone-calendar-{day.isoformat()}",
                "Options clone: the calendar does not cover today",
                "Entries are off.",
                5,
            )
            close_pager(pager, journal)
            return 2
        files_ok = True
        macro: list[dict[str, str]] = []
        earnings: list[dict[str, str]] = []
        try:
            macro = events.load_rows(config_dir / "events" / "macro_events.csv", "macro")
            earnings = events.load_rows(config_dir / "events" / "earnings.csv", "earnings")
        except FailClosedError as e:  # a malformed row refuses the file, and entries stay off (#725)
            files_ok = False
            journal.write("event_files_unreadable", codes=list(e.codes))
        arm_at = dt.datetime.combine(day, ARM_AT, NEW_YORK)
        while (left := (arm_at - dt.datetime.now(NEW_YORK)).total_seconds()) > 0:
            time.sleep(min(60.0, left))
        r = Runner(
            day,
            cfg,
            lim,
            data,
            api,
            gateway,
            calendar,
            lambda: dt.datetime.now(NEW_YORK),
            time.sleep,
            pager,
            journal,
            state,
            clone_names.read_desk(config_dir / "options_desk.yaml"),
            macro,
            earnings,
            files_ok,
            "exits-only launch" if exits_only else None,
            None,
        )
        beat.start()
        try:
            r.arm()
        except Exception as e:  # an arm that raises must not end the process: the loop still manages exits
            r.off["arm"] = "arm failed"
            journal.write("arm_error", error=f"{e.__class__.__name__}: {str(e)[:160]}")
        errors = 0
        while not r.done():
            started = time.monotonic()
            try:
                r.step()
            except Exception as e:  # one bad poll is journaled; the next one runs
                errors += 1
                journal.write("loop_error", error=f"{e.__class__.__name__}: {str(e)[:160]}", run=errors)
                if errors == LOOP_ERRORS_PAGED:
                    r.off["loop"] = "the poll keeps failing"
                    r.page(
                        "loop-error",
                        "Options clone: the poll keeps failing",
                        "Three polls in a row; entries are off.",
                        5,
                    )
            else:
                errors = 0
                beat.touch()  # the heartbeat attests a completed poll
            time.sleep(max(0.5, poll - (time.monotonic() - started)))
        if r.flat is None:  # no poll completed the flat check: with no active plan the loop ends at the verify time
            try:
                while r.flat is None:
                    r.verify(r.now(), ended=True, may_wait=True)
                    if r.flat is None:  # only an old broker read is in the way: ask again, for 60 s at most
                        beat.touch()
                        time.sleep(max(0.5, min(poll, r.flat_wait_left(r.now()).total_seconds())))
            except Exception as e:  # the session still ends, and says that the account was not checked
                journal.write("verify_flat_error", error=f"{e.__class__.__name__}: {str(e)[:160]}")
                try:
                    r.page(
                        "verify-flat-error",
                        "Options clone: the flat check failed",
                        "Whether the account is flat is not known. See the options clone runbook.",
                        5,
                    )
                except Exception as lost:  # `session_end` is the day's last word: a pager must not take it away
                    journal.write(
                        "page_error", key="verify-flat-error", error=f"{lost.__class__.__name__}: {str(lost)[:160]}"
                    )
        try:
            r.not_booked_page()
        except Exception as lost:
            journal.write("page_error", key="not-booked", error=f"{lost.__class__.__name__}: {str(lost)[:160]}")
        known, (unknown, uncounted) = round(r.day_at_end(), 2), r.results_unknown()
        journal.write(
            "session_end",
            trades=sum(p.fill is not None for p in r.today()),
            day=None if uncounted else known,  # a result that is in no figure is never read as no loss
            day_known=known,
            result_unknown=unknown,
            open=[p.trade_id for p in r.plans if p.active],
            flat_at_check=r.flat,  # the account's word at the flat check, not now; None: no check completed
        )
        beat.stop()
        close_pager(pager, journal)  # the flat check may have paged just now: a loss is journaled
        return 0
    finally:
        held.close()


def init_journal(data_dir: Path) -> int:
    """OWNER or infra, once: create the journal's genesis line. Refused when a journal already exists."""
    j = Journal(data_dir / "journal" / "options_clone.jsonl")
    try:
        j.init()
    except FailClosedError as e:
        print(f"init-journal refused: {','.join(e.codes)}", file=sys.stderr)
        return 1
    print("journal created")
    return 0


def reset_latch(state: Path, kind: str, reason: str, journal: Journal) -> int:
    """OWNER: remove a loss latch. Refused while a session runs."""
    held = lock(state)
    if held is None:
        print("refused: the options clone is running; reset the latch after the close", file=sys.stderr)
        return 1
    try:
        p = state / "latches" / kind
        if kind not in ("day", "week", "drawdown") or not reason.strip():
            print("usage: reset-latch day|week|drawdown REASON", file=sys.stderr)
            return 2
        if not p.exists():
            print(f"no {kind} latch")
            return 0
        p.unlink()
        journal.write("latch_reset", kind=kind, reason=reason[:200])
        print(f"{kind} latch removed")
        return 0
    finally:
        held.close()
