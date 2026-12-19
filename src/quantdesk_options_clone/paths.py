"""Where the pipeline jobs keep their files: the configuration shipped with the code and the mounted data folder.

`set_data_dir` is called once by the command line (`--data`); nothing here reads the environment.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Final

ROOT = Path(__file__).resolve().parents[2]  # the repository checkout, or /app in the image
CONFIG_DIR = ROOT / "config"
_data = Path("/data")


def set_data_dir(p: Path) -> None:
    global _data
    _data = p


_relay: tuple[str, str, Any] | None = None


def set_alert_relay(url: str, key_id: str, key: Any) -> None:
    global _relay
    _relay = (url, key_id, key)


# The roles this engine's processes page under (core 0.3.1 `Alerts(owner=...)`): a process has first claim on its own
# lost priority-5 pages, and another role takes one only after core's grace. The session runner keeps its alerts under
# `state/alerts`, the pipeline jobs under `var/alerts`.
SESSION_ROLE: Final = "oc-session"
JOBS_ROLE: Final = "oc-jobs"


def relay_alerts(
    root: Path,
    url: str,
    key_id: str,
    key: Any,
    *,
    role: str,
    client: Any = None,
    clock: Callable[[], float] = time.time,
) -> Any:
    """Pages through the api's internal relay (the engine's containers have no egress), under `role`."""
    from quantdesk_core.alerts import Alerts

    return Alerts.for_relay(root, url, key_id=key_id, key=key, client=client, clock=clock, owner=role)


def session_pager(state: Path, url: str, key_id: str, key: Any, *, client: Any = None) -> Any:
    """The session runner's pager: core's Pager over the relay, under `SESSION_ROLE`, kept in `state/alerts`."""
    from quantdesk_core.alerts import Pager

    return Pager(relay_alerts(state / "alerts", url, key_id, key, role=SESSION_ROLE, client=client))


def make_alerts() -> Any:
    """Pages for the pipeline jobs: through the api's internal relay, under `JOBS_ROLE`."""
    if _relay is None:
        raise RuntimeError("no alert relay is configured")
    return relay_alerts(var("alerts"), _relay[0], _relay[1], _relay[2], role=JOBS_ROLE)


def data_dir() -> Path:
    return _data


def var(*parts: str) -> Path:
    """A folder under the data folder, for the pipeline's records."""
    return _data.joinpath("var", *parts)
