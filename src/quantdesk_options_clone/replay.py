"""The research harness's way in: `qd-research replay --engine options_clone --decider quantdesk_options_clone.replay:factory`.

The one place a replay reads the world: the configuration shipped with the package (config/options_clone.yaml), read
once here before any decision. `decide.py` stays as rule 6 of AGENTS.md has it, with no file reader in it; the decider
it returns reads nothing while deciding (tests/test_factory.py).
"""

from __future__ import annotations

from quantdesk_options_clone.config import load_config
from quantdesk_options_clone.decide import OptionsCloneDecider
from quantdesk_options_clone.paths import CONFIG_DIR


def factory() -> OptionsCloneDecider:
    return OptionsCloneDecider(load_config(CONFIG_DIR / "options_clone.yaml"))


__all__ = ["factory"]
