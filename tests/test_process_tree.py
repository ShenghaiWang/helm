"""Reading the process table to tell a worker's busy silence from a stuck one."""

from __future__ import annotations

import os
import subprocess
import time
import unittest
from unittest import mock

from helm.processes import ProcessRow, _clock_seconds, process_table, tool_activity


def _row(pid: int, ppid: int, cpu: float, elapsed: float, command: str) -> ProcessRow:
    return ProcessRow(pid, ppid, cpu, elapsed, command)


def _activity(root, before, after, *, session_depth=0, settle_seconds=60, window_seconds=1.0):
    return tool_activity(
        root,
        before,
        after,
        window_seconds=window_seconds,
        settle_seconds=settle_seconds,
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


class ToolActivityTests(unittest.TestCase):
    ROOT = 100

    def _sample(self, **cpu: float) -> dict[int, ProcessRow]:
        return {
            self.ROOT: _row(self.ROOT, 1, cpu.get("agent", 5.0), 3_000, "claude"),
            101: _row(101, self.ROOT, cpu.get("server", 1.0), 2_995, "node"),
            102: _row(102, self.ROOT, 0.0, 600, "zsh"),
            103: _row(103, 102, cpu.get("tool", 50.0), 600, "vitest"),
            200: _row(200, 1, cpu.get("stranger", 9.0), 600, "spotlight"),
        }

    def test_a_late_command_burning_cpu_is_named_and_active(self) -> None:
        found = _activity(self.ROOT, self._sample(), self._sample(tool=50.9))
        self.assertEqual((found.command, found.running_seconds, found.active), ("vitest", 600, True))
        self.assertEqual(found.pids, {102, 103})

    def test_the_session_ticking_is_not_work(self) -> None:
        # The agent itself and the servers it started with it both use CPU
        # while it idles at a prompt.
        found = _activity(self.ROOT, self._sample(), self._sample(agent=6.0, server=2.0))
        self.assertFalse(found.active)

    def test_a_timer_wakeup_is_not_work(self) -> None:
        self.assertFalse(_activity(self.ROOT, self._sample(), self._sample(tool=50.03)).active)

    def test_another_tree_burning_cpu_is_not_this_worker(self) -> None:
        self.assertFalse(_activity(self.ROOT, self._sample(), self._sample(stranger=10.0)).active)

    def test_no_late_process_is_no_tool(self) -> None:
        def sample(agent: float) -> dict[int, ProcessRow]:
            return {self.ROOT: _row(self.ROOT, 1, agent, 3_000, "claude"),
                    101: _row(101, self.ROOT, 1.0, 2_995, "node")}

        self.assertIsNone(_activity(self.ROOT, sample(5.0), sample(9.0)))

    def test_the_sessions_own_housekeeping_is_not_work(self) -> None:
        # An agent at its prompt may run a quick command of its own.
        after = self._sample()
        after[104] = _row(104, self.ROOT, 0.01, 0.5, "zsh")
        after[105] = _row(105, 104, 0.02, 0.4, "git")
        self.assertFalse(_activity(self.ROOT, self._sample(), after).active)

    def test_a_polling_loop_sleeping_is_not_work(self) -> None:
        """A leftover `while :; do sleep 2; done` forks and reaps all day."""
        before = {**self._sample(), 104: _row(104, 102, 0.0, 1.5, "sleep")}
        after = {**self._sample(), 102: _row(102, self.ROOT, 0.002, 601, "zsh"),
                 105: _row(105, 102, 0.0, 0.5, "sleep")}
        self.assertFalse(_activity(self.ROOT, before, after).active)

    def test_work_by_a_process_born_inside_the_window_counts_whole(self) -> None:
        after = self._sample()
        after[104] = _row(104, self.ROOT, 0.6, 0.7, "tsc")
        self.assertTrue(_activity(self.ROOT, self._sample(), after).active)

    def test_a_pool_that_recycles_its_worker_between_samples_is_active(self) -> None:
        """The vitest tree that read as stalled for fifteen minutes mid-suite.

        agent -> zsh -> pnpm -> sh -> sh -> node (vitest, idle) -> watchdog and
        one short-lived worker. The worker in the first sample exits and its
        replacement appears in the second, so no process is busy in both; the
        exited worker's time shows on the vitest process that reaped it.
        """
        base = {
            100: _row(100, 1, 30.0, 5_000, "claude"),
            101: _row(101, 100, 0.1, 1_500, "zsh"),
            102: _row(102, 101, 1.0, 1_500, "pnpm"),
            103: _row(103, 102, 0.0, 1_500, "sh"),
            104: _row(104, 103, 0.0, 1_500, "sh"),
            105: _row(105, 104, 60.0, 1_440, "node"),
            106: _row(106, 105, 0.5, 1_440, "vitest-watchdog"),
        }
        before = {**base, 200: _row(200, 105, 6.0, 31.5, "node")}
        after = {**base, 105: _row(105, 104, 66.3, 1_441, "node"),
                 201: _row(201, 105, 0.15, 0.3, "node")}
        found = _activity(100, before, after)
        self.assertTrue(found.active)
        self.assertEqual(found.command, "node")
        self.assertIn(201, found.pids)
        self.assertEqual(found.running_seconds, 1_500)

    def test_workers_each_under_the_share_add_up_across_the_subtree(self) -> None:
        def sample(cpu: float) -> dict[int, ProcessRow]:
            tree = {100: _row(100, 1, 30.0, 5_000, "claude"),
                    101: _row(101, 100, 0.0, 600, "node")}
            for pid in (110, 111, 112):
                tree[pid] = _row(pid, 101, cpu, 40, "node")
            return tree

        self.assertTrue(_activity(100, sample(5.0), sample(5.1)).active)
        self.assertFalse(_activity(100, sample(5.0), sample(5.01)).active)

    def test_a_gone_root_is_never_busy(self) -> None:
        self.assertIsNone(_activity(self.ROOT, self._sample(), {}))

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

        idle = _activity(10, sample(40, 3, 9), sample(41, 4, 9), session_depth=1)
        self.assertFalse(idle.active)
        working = _activity(10, sample(40, 3, 9), sample(40, 3, 10), session_depth=1)
        self.assertEqual((working.command, working.active), ("pytest", True))


class RealChurningTreeTests(unittest.TestCase):
    """A real idle parent forking short bursts, most of them gone by the next sample."""

    def _spawn(self, script: str) -> subprocess.Popen:
        child = subprocess.Popen(["/bin/sh", "-c", script])
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        return child

    def _windows(self, count: int) -> list[bool | None]:
        seen = []
        for _ in range(count):
            before = process_table()
            time.sleep(1.0)
            found = _activity(os.getpid(), before, process_table(), settle_seconds=0)
            seen.append(None if found is None else found.active)
        return seen

    def test_a_churning_tree_is_active_in_every_window(self) -> None:
        self._spawn("while :; do /bin/sh -c 'i=0; while [ $i -lt 60000 ]; do i=$((i+1)); done'; sleep 0.3; done")
        time.sleep(0.3)
        self.assertEqual(self._windows(5), [True] * 5)

    def test_a_real_polling_loop_is_running_but_not_active(self) -> None:
        self._spawn("while :; do sleep 0.3; done")
        time.sleep(0.3)
        self.assertEqual(self._windows(3), [False] * 3)

    def test_an_idle_child_is_running_but_not_active(self) -> None:
        self._spawn("sleep 30")
        time.sleep(0.3)
        self.assertEqual(self._windows(2), [False] * 2)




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
                mock.patch("helm.processes.Path.exists", return_value=False), \
                mock.patch("helm.processes._darwin_reaped_seconds", return_value=0.0):
            table = process_table()
        self.assertEqual(sorted(table), [100, 103])
        self.assertEqual(table[103], _row(103, 102, 100.0, 600.0, "node"))

    def test_the_real_table_reads_this_process(self) -> None:
        self.assertIn(os.getpid(), process_table())

    def test_a_reaped_childs_time_lands_on_its_parent(self) -> None:
        shell = subprocess.Popen(
            ["/bin/sh", "-c", "/bin/sh -c 'i=0; while [ $i -lt 100000 ]; do i=$((i+1)); done'; sleep 5"]
        )
        self.addCleanup(shell.wait)
        self.addCleanup(shell.kill)
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            row = process_table().get(shell.pid)
            if row is not None and row.cpu_seconds >= 0.05:
                return
            time.sleep(0.2)
        self.fail(f"the burst's CPU never showed on its parent: {row}")


if __name__ == "__main__":
    unittest.main()
