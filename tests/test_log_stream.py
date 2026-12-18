"""A broken or closed log stream never stops the session job: its log lines are dropped, as the journal drops them."""

from __future__ import annotations

import sys

import pytest

from quantdesk_options_clone.session_job import log


class _Broken:
    def write(self, *a: object) -> int:
        raise BrokenPipeError(32, "EPIPE")

    def flush(self) -> None:
        raise ValueError("closed")


def test_the_session_jobs_log_line_survives_a_broken_stream(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "stdout", _Broken())
    log("calendar_read_failed", attempt=1, error="DataError")  # raised BrokenPipeError before
