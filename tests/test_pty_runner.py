"""The pane runner keeps the worker's terminal the size of the pane it runs in."""
from __future__ import annotations

import fcntl
import os
import pty
import re
import select
import struct
import sys
import termios
import textwrap
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

WORKER = textwrap.dedent(
    """\
    import fcntl, signal, struct, sys, termios, time
    def report(*_):
        rows, cols = struct.unpack("HHHH", fcntl.ioctl(1, termios.TIOCGWINSZ, b"\\0" * 8))[:2]
        sys.stdout.write("SIZE %d %d\\n" % (rows, cols)); sys.stdout.flush()
    signal.signal(signal.SIGWINCH, report)
    report()
    time.sleep(8)
    """
)

RUNNER = textwrap.dedent(
    """\
    import io, sys
    sys.path.insert(0, {root!r})
    from helm.cli import _run_worker_on_pty
    _run_worker_on_pty([sys.executable, "-c", {worker!r}], ".", None, io.StringIO())
    """
)


def set_size(fd: int, rows: int, cols: int) -> None:
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))


class PaneResizeTests(unittest.TestCase):
    def read_until(self, fd: int, pattern: str, seen: list[str], timeout: float = 6.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if re.search(pattern, "".join(seen)):
                return True
            readable, _, _ = select.select([fd], [], [], 0.1)
            if readable:
                try:
                    seen.append(os.read(fd, 4096).decode(errors="replace"))
                except OSError:
                    break
        return bool(re.search(pattern, "".join(seen)))

    def test_resizing_the_pane_resizes_the_workers_terminal(self) -> None:
        pid, pane = pty.fork()
        if pid == 0:
            os.execv(sys.executable, [
                sys.executable, "-c", RUNNER.format(root=str(ROOT), worker=WORKER),
            ])
        self.addCleanup(self.reap, pid, pane)
        set_size(pane, 24, 80)
        seen: list[str] = []
        self.assertTrue(self.read_until(pane, r"SIZE 24 80", seen), "".join(seen))

        set_size(pane, 41, 133)

        self.assertTrue(self.read_until(pane, r"SIZE 41 133", seen), "".join(seen))

    @staticmethod
    def reap(pid: int, fd: int) -> None:
        try:
            os.kill(pid, 9)
        except ProcessLookupError:
            pass
        os.waitpid(pid, 0)
        os.close(fd)


if __name__ == "__main__":
    unittest.main()
