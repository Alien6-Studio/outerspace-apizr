"""Verify that the parent watcher can only stop its own qualified session."""

import os
import runpy
import signal

import pytest

from apizr.experiments import parent_watch


@pytest.mark.parametrize("parent,session", [(23, 23), (24, 23), (23, 24)])
def test_watch_signals_only_its_worker_group_after_pipe_closes(
    monkeypatch, parent, session
):
    observed = []
    with monkeypatch.context() as patch:
        patch.setattr(os, "getpgrp", lambda: 23)
        patch.setattr(os, "getppid", lambda: parent)
        patch.setattr(os, "getsid", lambda pid: session)
        patch.setattr(
            os, "write", lambda fd, data: observed.append(("write", fd, data))
        )
        patch.setattr(
            os, "read", lambda fd, size: observed.append(("read", fd, size)) or b""
        )
        patch.setattr(
            os, "killpg", lambda group, sig: observed.append(("signal", group, sig))
        )
        if parent == session == 23:
            runpy.run_path(parent_watch.__file__, run_name="__main__")
        else:
            with pytest.raises(SystemExit) as refused:
                parent_watch.main()
            assert refused.value.code == 2
    assert observed == (
        [("write", 1, b"\x00"), ("read", 0, 1), ("signal", 23, signal.SIGKILL)]
        if parent == session == 23
        else []
    )
