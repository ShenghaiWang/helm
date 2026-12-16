"""Reading the process table to tell a worker's busy silence from a stuck one."""

from __future__ import annotations

import os
import unittest
from unittest import mock

from helm.processes import BusyChild, ProcessRow, _clock_seconds, busy_child, process_table


def _row(pid: int, ppid: int, cpu: float, elapsed: float, command: str) -> ProcessRow:
    return ProcessRow(pid, ppid, cpu, elapsed, command)


def _busy(root, before, after, *, session_depth=0):
    return busy_child(
        root,
        before,
        after,
        window_seconds=1.0,
        settle_seconds=60,
        min_share=0.2,
        session_depth=session_depth,
    )


class ClockTests(unittest.TestCase):
    def test_both_platforms_clock_shapes_read_as_seconds(self) -> None:
        cases = {
            "0:02.72": 2.72,  # macOS cpu time
            "82:05.48": 4925.48,  # macOS cpu time past an hour
            "05:07": 307.0,  # etime under an hour
            "01:02:03": 3723.0,  # procps cpu time, etime over an hour
            "12-23:57:07": 12 * 86400 + 23 * 3600 + 57 * 60 + 7,
        }
        for text, seconds in cases.items():
            self.assertAlmostEqual(_clock_seconds(text), seconds, msg=text)
        self.assertIsNone(_clock_seconds("TIME"))


class BusyChildTests(unittest.TestCase):
    ROOT = 100

    def _sample(self, **cpu: float) -> dict[int, ProcessRow]:
        return {
            self.ROOT: _row(self.ROOT, 1, cpu.get("agent", 5.0), 3_000, "claude"),
            101: _row(101, self.ROOT, cpu.get("server", 1.0), 2_995, "node"),
            102: _row(102, self.ROOT, 0.0, 600, "zsh"),
            103: _row(103, 102, cpu.get("tool", 50.0), 600, "vitest"),
            200: _row(200, 1, cpu.get("stranger", 9.0), 600, "spotlight"),
        }

    def test_a_late_command_burning_cpu_is_named(self) -> None:
        found = _busy(self.ROOT, self._sample(), self._sample(tool=50.9))
        self.assertEqual(found, BusyChild("vitest", 600))

    def test_the_session_ticking_is_not_work(self) -> None:
        # The agent itself and the servers it started with it both use CPU
        # while it idles at a prompt.
        found = _busy(self.ROOT, self._sample(), self._sample(agent=6.0, server=2.0))
        self.assertIsNone(found)

    def test_a_timer_wakeup_is_not_work(self) -> None:
        self.assertIsNone(_busy(self.ROOT, self._sample(), self._sample(tool=50.03)))

    def test_another_tree_burning_cpu_is_not_this_worker(self) -> None:
        self.assertIsNone(_busy(self.ROOT, self._sample(), self._sample(stranger=10.0)))

    def test_a_command_that_appeared_between_samples_is_not_counted(self) -> None:
        after = self._sample()
        after[104] = _row(104, self.ROOT, 3.0, 0.5, "git")
        self.assertIsNone(_busy(self.ROOT, self._sample(), after))

    def test_a_gone_root_is_never_busy(self) -> None:
        self.assertIsNone(_busy(self.ROOT, self._sample(), {}))

    def test_a_turns_runner_measures_from_each_turns_agent(self) -> None:
        # The runner is hours old; this turn's agent and its server started
        # thirty minutes ago, and its test run ten minutes ago.
        def sample(agent: float, server: float, tool: float) -> dict[int, ProcessRow]:
            return {
                10: _row(10, 1, 2.0, 20_000, "python3"),
                11: _row(11, 10, agent, 1_800, "claude"),
                12: _row(12, 11, server, 1_795, "node"),
                13: _row(13, 11, tool, 600, "pytest"),
            }

        idle = _busy(10, sample(40, 3, 9), sample(41, 4, 9), session_depth=1)
        self.assertIsNone(idle)
        working = _busy(10, sample(40, 3, 9), sample(40, 3, 10), session_depth=1)
        self.assertEqual(working, BusyChild("pytest", 600))


class ProcessTableTests(unittest.TestCase):
    LISTING = "\n".join(
        [
            "  100     1   0:05.00    50:00 /usr/local/bin/claude",
            "  103   102   1:40.00    10:00 /Users/me/my tools/node",
            "  bad header line",
        ]
    )

    def test_macos_rows_read_with_spaces_in_the_command(self) -> None:
        done = mock.Mock(stdout=self.LISTING + "\n")
        with mock.patch("helm.processes.subprocess.run", return_value=done), \
                mock.patch("helm.processes.Path.exists", return_value=False):
            table = process_table()
        self.assertEqual(sorted(table), [100, 103])
        self.assertEqual(table[103], _row(103, 102, 100.0, 600.0, "node"))

    def test_the_real_table_reads_this_process(self) -> None:
        self.assertIn(os.getpid(), process_table())


if __name__ == "__main__":
    unittest.main()
