"""The end-of-session review (jobs.yaml: 16:30 New York): verifies the engine's journal chain and writes the day's counts.

Counts, ids and statuses only (the SAFE data class): no name, no price, no headline. The statistics of the trades are the
job of quantdesk-research; this job proves the evidence is whole and says how the day went in numbers.
"""

from __future__ import annotations

import datetime as dt
import json
from collections import Counter
from pathlib import Path
from typing import Any

from quantdesk_core import ledger

from quantdesk_options_clone.regime import NEW_YORK


def build(journal: Path, day: dt.date) -> dict[str, Any]:
    breaks = ledger.verify_chain(journal)
    rows = [] if breaks else ledger.read(journal)
    key = day.isoformat()
    todays = [r for r in rows if str(r.get("ts", ""))[:10] >= key or str(r.get("trade_id", "")).startswith(key)]
    events = Counter(
        str(r.get("event"))
        for r in todays
        if str(r.get("ts", "")).startswith(key) or str(r.get("trade_id", "")).startswith(key)
    )
    trades = [r for r in rows if r.get("event") == "trade_closed" and str(r.get("trade_id", "")).startswith(key)]
    return {
        "schema": "quantdesk/options-clone-review@1",
        "session": key,
        "chain_ok": not breaks,
        "chain_breaks": len(breaks),
        "anchor": ledger.anchor(journal),
        "events": dict(sorted(events.items())),
        "trades": len(trades),
        "trades_counted": sum(1 for r in trades if r.get("counts")),
        "wins": sum(1 for r in trades if (r.get("pnl") or 0) > 0),
        "losses": sum(1 for r in trades if (r.get("pnl") or 0) < 0),
        "exit_reasons": dict(sorted(Counter(str(r.get("exit_reason")) for r in trades).items())),
    }


def main(data: Path, day: dt.date | None = None) -> int:
    day = day or dt.datetime.now(NEW_YORK).date()
    doc = build(data / "journal" / "options_clone.jsonl", day)
    out = data / "review" / f"{day.isoformat()}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(doc, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps({"event": "review", "session": doc["session"], "chain_ok": doc["chain_ok"]}))
    return 0 if doc["chain_ok"] else 1
