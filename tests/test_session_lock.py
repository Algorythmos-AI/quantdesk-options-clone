"""One session per state folder: the session job's exclusive lock (the counterpart of the paper desk's job lock, which its
lease of lab #734 relied on for two processes on one host; see docs/differences.md item 7a)."""

from __future__ import annotations

from pathlib import Path

from quantdesk_options_clone.session_job import LOCK_NAME, lock


def test_a_second_session_on_the_same_state_folder_is_refused_the_lock(tmp_path: Path) -> None:
    first = lock(tmp_path / "state")
    assert first is not None
    try:
        assert lock(tmp_path / "state") is None
    finally:
        first.close()


def test_the_lock_is_free_again_once_the_session_that_held_it_ends(tmp_path: Path) -> None:
    first = lock(tmp_path / "state")
    assert first is not None
    first.close()
    again = lock(tmp_path / "state")
    assert again is not None
    again.close()
    assert (tmp_path / "state" / LOCK_NAME).exists()


def test_sessions_on_different_state_folders_do_not_exclude_each_other(tmp_path: Path) -> None:
    """The lock covers one state folder only: a second engine with its own folder is kept out by the host's one `session`
    job, not by this lock (docs/differences.md item 7a)."""
    a, b = lock(tmp_path / "a"), lock(tmp_path / "b")
    assert a is not None and b is not None
    a.close()
    b.close()
