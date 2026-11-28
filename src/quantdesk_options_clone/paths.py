"""Where the pipeline jobs keep their files: the configuration shipped with the code and the mounted data folder.

`set_data_dir` is called once by the command line (`--data`); nothing here reads the environment.
"""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]  # the repository checkout, or /app in the image
CONFIG_DIR = ROOT / "config"
_data = Path("/data")


def set_data_dir(p: Path) -> None:
    global _data
    _data = p


def data_dir() -> Path:
    return _data


def var(*parts: str) -> Path:
    """A folder under the data folder, for the pipeline's records."""
    return _data.joinpath("var", *parts)
