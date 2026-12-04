"""`quantdesk_options_clone.decide:factory` gives the research harness the decider on the shipped configuration."""

from __future__ import annotations

import builtins
import importlib
from pathlib import Path
from typing import Any

import pytest

from quantdesk_options_clone import decide
from quantdesk_options_clone.config import load_config
from quantdesk_options_clone.decide import OptionsCloneDecider
from tests import scenario as sc
from tests.test_purity import _session_inputs


def _as_the_cli_does(spec: str) -> Any:
    mod, _, attr = spec.partition(":")
    fn = getattr(importlib.import_module(mod), attr)
    assert callable(fn)
    return fn


def test_factory_returns_the_decider_on_the_package_configuration() -> None:
    dec = decide.factory()
    assert isinstance(dec, OptionsCloneDecider)
    assert dec.cfg == load_config(sc.ROOT / "config" / "options_clone.yaml")


def test_the_plain_decider_argument_resolves_through_importlib() -> None:
    dec = _as_the_cli_does("quantdesk_options_clone.decide:factory")()
    assert isinstance(dec, OptionsCloneDecider)
    trace = dec.decide(_session_inputs())
    assert trace.engine == "options_clone" and trace.session == sc.DAY


def test_the_configuration_is_read_in_the_factory_not_at_decide_time(monkeypatch: pytest.MonkeyPatch) -> None:
    dec = decide.factory()

    def boom(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("the decider read a file")

    monkeypatch.setattr(builtins, "open", boom)
    monkeypatch.setattr(Path, "read_text", boom)
    dec.decide(_session_inputs())
    with pytest.raises(AssertionError):
        decide.factory()  # the factory itself does read the file: that is its one job
