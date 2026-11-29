# Ported from trading-lab-research@96b66c09 src/wt/risk/events.py; changes: package renamed, record ids removed
"""Macro-event and earnings rows: what a well-formed row is, how far the files reach, and the entry policy checks.

Nothing here reads a file by itself: callers pass rows (`load_rows`), so a missing or unreadable file is the caller's
fail-closed decision, never a silent empty calendar."""

from __future__ import annotations

import csv
import datetime as dt
import re
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any, NamedTuple

from quantdesk_core.clock import MacroRowError

BLACKOUT_BEFORE_MIN, BLACKOUT_AFTER_MIN = 15, 30

# The event types that recur on a schedule and so must keep reaching into the future. One-off types
# (`fomc_emergency`) are left out: they are recorded after the fact and never scheduled ahead.
RECURRING_TYPES = ("cpi", "nfp", "fomc_decision", "fomc_minutes", "quad_witching")


class TypeCoverage(NamedTuple):
    ok: bool  # the type's rows reach at least `days_ahead` beyond `today`
    last: dt.date | None  # the type's latest date, None when it has no rows


def coverage_ok(rows: Iterable[Mapping[str, Any]], today: dt.date, days_ahead: int = 30) -> bool:
    """Entries stay off unless the calendar reaches >= days_ahead into the future. An empty calendar does not."""
    dates = [e["date"] for e in rows]
    return bool(dates) and max(dates) >= today + dt.timedelta(days=days_ahead)


def coverage_by_type(
    today: dt.date,
    days_ahead: int,
    types: Iterable[str] = RECURRING_TYPES,
    rows: Iterable[Mapping[str, Any]] | None = None,
) -> dict[str, TypeCoverage]:
    """Per event type: whether its rows reach at least `days_ahead` days beyond `today`, and its last date.

    Unlike `coverage_ok`, which looks at the latest row of any type, one type running out shows here even while
    another reaches years ahead. A type with no rows is not covered. Rows of a type not in
    `types` are passed over."""
    if isinstance(types, str):
        raise TypeError("types must be a collection of event types, not one string")
    horizon = today + dt.timedelta(days=days_ahead)
    last: dict[str, dt.date | None] = {t: None for t in types}
    if rows is None:
        raise ValueError("rows are required: this module reads no file by itself")
    for e in rows:
        t, d = e["type"], e["date"]
        if t in last:
            prev = last[t]
            last[t] = d if prev is None or d > prev else prev
    return {t: TypeCoverage(d is not None and d >= horizon, d) for t, d in last.items()}


EARNINGS_MAX_AGE_DAYS = 75

# The columns of each hand-kept file, as csv.DictReader reads them, and what a well-formed row holds. Shared by the
# CI checks (tests/unit/test_event_coverage.py) and the nightly host check (quantdesk_options_clone.pipeline_check), so the two
# never disagree on what counts as a row.
#
# A row is well-formed only when every reader takes it the same way. The clone's `session.event_block` compares the
# raw strings (`str(date) == today.isoformat()`, `str(symbol).upper() == root`, `type == "fomc_decision"`,
# `policy == "skip"`), so a date with a space, or in the basic form 20270225 that `date.fromisoformat` also reads,
# would pass a parsing check yet never match there: the clone would trade through the event. So the date must be
# exactly YYYY-MM-DD, the symbol exactly its trimmed upper-case self, the type a bare code, the time exactly HH:MM.
MACRO_COLUMNS = ("date", "time_et", "type", "severity", "policy", "source", "quality")
EARNINGS_COLUMNS = ("symbol", "date", "when", "source", "quality")
# The furthest a row may lie after the session before it is taken for a typo: a far date would otherwise stand as
# the type's or the name's latest row and hide that it ran out. Earnings: the next report is about 91 days off and
# is entered once announced, so 120 days leaves a month of margin. Macro: the file runs about 14 months ahead (BLS
# and the Fed publish a year at a time, the Fed's tentative dates a year further); three years is beyond any
# published schedule.
EARNINGS_MAX_AHEAD_DAYS = 120
MACRO_MAX_AHEAD_DAYS = 3 * 365
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}", re.ASCII)
_TIME = re.compile(r"([01]\d|2[0-3]):[0-5]\d", re.ASCII)
_CODE = re.compile(r"[a-z][a-z0-9_]{0,39}", re.ASCII)  # scripts/build_market_calendar.py CODE


def _blank(v: Any) -> bool:
    return not isinstance(v, str) or not v.strip()


def exact_date(v: Any) -> dt.date | None:
    """`v` as a date when it is exactly YYYY-MM-DD and a real calendar day, else None."""
    if not isinstance(v, str) or not _DATE.fullmatch(v):
        return None
    try:
        return dt.date.fromisoformat(v)
    except ValueError:
        return None


def _date_problem(v: Any, today: dt.date | None, max_ahead: int) -> str | None:
    d = exact_date(v)
    if d is None:
        return "date not exactly YYYY-MM-DD"
    if today is not None and d > today + dt.timedelta(days=max_ahead):
        return f"date more than {max_ahead} days ahead"
    return None


def macro_row_problem(r: Mapping[str, Any], today: dt.date | None = None) -> str | None:
    """Why a macro_events.csv row (a csv.DictReader row) is malformed, in fixed words, or None when it is not.
    With `today`, a date more than MACRO_MAX_AHEAD_DAYS after it is malformed too."""
    if None in r or any(r.get(c) is None for c in MACRO_COLUMNS):
        return "wrong number of fields"
    if why := _date_problem(r["date"], today, MACRO_MAX_AHEAD_DAYS):
        return why
    if not _TIME.fullmatch(str(r["time_et"])):
        return "time_et not exactly HH:MM"
    if not _CODE.fullmatch(str(r["type"])):
        return "type not a bare code"
    if r["severity"] not in ("high", "medium"):
        return "unknown severity"
    if r["policy"] not in ("reduce", "blackout_window", "skip"):
        return "unknown policy"
    if r["quality"] not in ("exact", "approx", "derived"):
        return "unknown quality"
    if _blank(r["source"]):
        return "no source"
    return None


def earnings_row_problem(r: Mapping[str, Any], today: dt.date | None = None) -> str | None:
    """Why an earnings.csv row (a csv.DictReader row, comment lines skipped) is malformed, in fixed words, or None.
    With `today`, a date more than EARNINGS_MAX_AHEAD_DAYS after it is malformed too."""
    if None in r or any(r.get(c) is None for c in EARNINGS_COLUMNS):
        return "wrong number of fields"
    if why := _date_problem(r["date"], today, EARNINGS_MAX_AHEAD_DAYS):
        return why
    sym = r["symbol"]
    if _blank(sym):
        return "no symbol"
    if sym != sym.strip().upper():
        return "symbol not exactly upper case without spaces"
    if r["when"] not in ("bmo", "amc", "during"):
        return "unknown when"
    if r["quality"] not in ("confirmed", "expected"):
        return "unknown quality"
    if _blank(r["source"]):
        return "no source"
    return None


def single_names(names: Iterable[Any], index_names: Iterable[Any]) -> list[str]:
    """The desk's single-stock names, in order: `names` less the index funds (options_clone.yaml
    contract.index_names, SPY and QQQ), which report no earnings and are never required a row."""
    index = {str(n).strip().upper() for n in index_names}
    return [str(n) for n in names if str(n).strip().upper() not in index]


def latest_earnings(rows: Iterable[Mapping[str, Any]]) -> dict[str, dt.date]:
    """Each symbol's latest earnings date (upper-cased, trimmed), passing over a row whose date cannot be read."""
    latest: dict[str, dt.date] = {}
    for r in rows:
        try:
            d = dt.date.fromisoformat(str(r.get("date") or "").strip())
        except ValueError:
            continue
        sym = str(r.get("symbol") or "").strip().upper()
        latest[sym] = max(d, latest.get(sym, d))
    return latest


def earnings_gaps(
    rows: Iterable[Mapping[str, Any]], names: Iterable[str], today: dt.date, max_age_days: int = EARNINGS_MAX_AGE_DAYS
) -> dict[str, dt.date | None]:
    """The names whose earnings dates (config/events/earnings.csv rows: `symbol`, `date`) have gone stale.

    For each of `names`, in order, whose latest row is more than `max_age_days` before `today`, that row's date;
    None for a name with no row. A name with a row inside the window, or a future one, is left out. A row whose
    date cannot be read is passed over. The next report of a name is due about a quarter after its last one, so a
    gap means its next date was never added."""
    if isinstance(names, str):
        raise TypeError("names must be a collection of symbols, not one string")
    latest = latest_earnings(rows)
    oldest = today - dt.timedelta(days=max_age_days)
    return {n: latest.get(n) for n in names if n not in latest or latest[n] < oldest}


def policy(rows: Iterable[Mapping[str, Any]], now_et: dt.datetime) -> tuple[str, str | None]:
    """Return ('ok'|'skip'|'reduce'|'blackout', event_type) for an entry at now_et. `rows` carry a `date` as dt.date."""
    d = now_et.date()
    worst: tuple[str, str | None] = ("ok", None)
    for e in rows:
        if e["date"] != d:
            continue
        if e["policy"] == "skip":
            return "skip", e["type"]
        if e["policy"] == "blackout_window":
            h, m = map(int, e["time_et"].split(":"))
            t = now_et.replace(hour=h, minute=m, second=0, microsecond=0)
            if t - dt.timedelta(minutes=BLACKOUT_BEFORE_MIN) <= now_et <= t + dt.timedelta(minutes=BLACKOUT_AFTER_MIN):
                return "blackout", e["type"]
        if e["policy"] == "reduce":
            worst = ("reduce", e["type"])
    return worst


class EventFileError(MacroRowError):
    """An event file that cannot be read, or holds a row that is not well-formed. Entries stay off (#725)."""


def load_rows(path: Path, kind: str, today: dt.date | None = None) -> list[dict[str, str]]:
    """Every row of a hand-kept event file (`macro` or `earnings`), comment lines skipped, or EventFileError.

    Fail closed: one malformed row, a short or long row, an unreadable file or an unknown column set refuses the whole
    file. The paper desk skipped such a row, and the blackout it carried went with it."""
    if kind not in ("macro", "earnings"):
        raise ValueError(kind)
    columns = MACRO_COLUMNS if kind == "macro" else EARNINGS_COLUMNS
    check = macro_row_problem if kind == "macro" else earnings_row_problem
    try:
        with path.open(newline="", encoding="utf-8") as fh:
            reader = csv.DictReader(line for line in fh if not line.startswith("#"))
            if tuple(reader.fieldnames or ()) != columns:
                raise EventFileError("MACRO_ROW_UNREADABLE", f"{path.name}: unexpected columns")
            rows = list(reader)
    except OSError as e:
        raise EventFileError("MACRO_FILE_UNREADABLE", e.__class__.__name__) from e
    except csv.Error as e:
        raise EventFileError("MACRO_ROW_UNREADABLE", f"{path.name}: malformed CSV") from e
    for i, r in enumerate(rows, 1):
        why = check(r, today)
        if why:
            raise EventFileError("MACRO_ROW_UNREADABLE", f"{path.name}: row {i}: {why}")
    return [{k: str(v) for k, v in r.items()} for r in rows]


def desk_single_names(desk: Path | None = None, clone_config: Path | None = None) -> list[str]:
    """The Options desk's single-stock names: the desk file's `names` less the clone's index names (`contract.index_names`).
    Raises (OSError, KeyError, TypeError, yaml.YAMLError) when either file cannot be read as expected."""
    import yaml

    from quantdesk_options_clone import paths

    desk = desk or paths.CONFIG_DIR / "options_desk.yaml"
    clone_config = clone_config or paths.CONFIG_DIR / "options_clone.yaml"
    names = yaml.safe_load(desk.read_text())["names"]
    index = yaml.safe_load(clone_config.read_text())["contract"]["index_names"]
    return single_names(names, index)
