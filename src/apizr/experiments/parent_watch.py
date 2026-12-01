"""Stop only the worker's own session group if its controller loses the pipe."""

import os
import signal


def main() -> None:
    group = os.getpgrp()
    if os.getppid() != group or os.getsid(0) != group:
        raise SystemExit(2)
    os.write(1, b"\x00")
    # The controller owns the only writer on this pipe and keeps it open while
    # supervising and cleaning up its worker group.
    os.read(0, 1)
    os.killpg(group, signal.SIGKILL)


if __name__ == "__main__":
    main()
