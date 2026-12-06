"""`python -m quantdesk_options_clone <command>`: session | review | init-journal | reset-latch | radar-select | pipeline-check."""

from __future__ import annotations

import argparse
import datetime as dt
from collections.abc import Sequence
from pathlib import Path


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="quantdesk_options_clone")
    ap.add_argument("--config-dir", type=Path, default=Path("/app/config"))
    ap.add_argument("--data", type=Path, default=Path("/data"))
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("session")
    s.add_argument("--exits-only", action="store_true")
    s.add_argument("--date", type=dt.date.fromisoformat)
    r = sub.add_parser("review")
    r.add_argument("--date", type=dt.date.fromisoformat)
    lt = sub.add_parser("reset-latch")
    lt.add_argument("kind")
    lt.add_argument("reason", nargs="+")
    sub.add_parser("init-journal")
    sub.add_parser("radar-select")
    sub.add_parser("pipeline-check").add_argument("slot", choices=("pre-open", "after-close"))
    a = ap.parse_args(argv)
    cfg_dir: Path = a.config_dir
    if a.cmd == "session":
        from quantdesk_options_clone.session_job import run

        return run(cfg_dir / "options_clone.yaml", cfg_dir / "risk.yaml", a.data, cfg_dir, a.exits_only, a.date)
    if a.cmd == "init-journal":
        from quantdesk_options_clone.session_job import init_journal

        return init_journal(a.data)
    if a.cmd == "reset-latch":
        from quantdesk_options_clone.journal import Journal
        from quantdesk_options_clone.session_job import reset_latch

        return reset_latch(
            a.data / "state", a.kind, " ".join(a.reason), Journal(a.data / "journal" / "options_clone.jsonl")
        )
    if a.cmd == "review":
        from quantdesk_options_clone.review import main as review_main

        return review_main(a.data, a.date)
    return _pipeline(a.cmd, cfg_dir, a.data, getattr(a, "slot", ""))


def _pipeline(cmd: str, cfg_dir: Path, data: Path, slot: str) -> int:
    """The two scheduled pipeline jobs: market-data and the api are reached over HTTP, nothing else."""
    from quantdesk_options_clone import netcompat, paths, pipeline_check
    from quantdesk_options_clone.config import load_config
    from quantdesk_options_clone.marketdata import PipelineGet
    from quantdesk_options_clone.session_job import make_api, read_key

    cfg = load_config(cfg_dir / "options_clone.yaml")
    paths.set_data_dir(data)
    paths.set_alert_relay(cfg["api"]["alert_relay_url"], str(cfg["api"]["key_id"]), read_key())
    netcompat.configure(PipelineGet(cfg["market_data"]["base_url"]))
    pipeline_check.configure_api(make_api(cfg))
    if cmd == "pipeline-check":
        return pipeline_check.run(slot)
    from quantdesk_options_clone import radar_select

    return radar_select.main(["job"])


if __name__ == "__main__":
    raise SystemExit(main())
