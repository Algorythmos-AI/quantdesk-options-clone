"""Where the pipeline jobs keep their files: the configuration shipped with the code and the mounted data folder.

`set_data_dir` is called once by the command line (`--data`); nothing here reads the environment.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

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


def make_alerts() -> Any:
    """Pages for the pipeline jobs: through the api's internal relay (these containers have no egress)."""
    from quantdesk_core.alerts import Alerts

    if _relay is None:
        raise RuntimeError("no alert relay is configured")
    return Alerts.for_relay(var("alerts"), _relay[0], key_id=_relay[1], key=_relay[2])


def data_dir() -> Path:
    return _data


def var(*parts: str) -> Path:
    """A folder under the data folder, for the pipeline's records."""
    return _data.joinpath("var", *parts)
