"""A stopped worker is stopped: its agent, everything the agent started, and its voice."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from unittest import mock

from helm.errors import SafetyError
from tests.support import HelmTestCase

# Behaves like a real agent CLI under a stop: it ignores SIGTERM, runs a
# helper in its own process group, and runs a tool command in a session of
# its own, the way Claude Code runs its Bash tool. Each ignores SIGTERM too.
FAKE_AGENT = """
import os, signal, subprocess, sys, time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
stubborn = [sys.executable, "-c", "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(120)"]
helper = subprocess.Popen(stubborn)
tool = subprocess.Popen(stubborn, start_new_session=True)
with open(sys.argv[1] + ".tmp", "w") as f:
    f.write(f"{os.getpid()} {helper.pid} {tool.pid}\\n")
os.rename(sys.argv[1] + ".tmp", sys.argv[1])
time.sleep(120)
"""


def running(pid: int) -> bool:
    state = subprocess.run(
        ["ps", "-o", "stat=", "-p", str(pid)], text=True, capture_output=True
    ).stdout.strip()
    return bool(state) and not state.startswith("Z")


class WorkerStopTests(HelmTestCase):
    def _launch_agent(self, name: str) -> tuple[dict, list[int]]:
        root = self.repo(name)
        project = self.coordinator.register_project(name.title(), str(root), project_id=name)
        task = self.coordinator.create_task(project["id"], f"{name} work")
        pid_file = Path(tempfile.mkdtemp(prefix="helm-stop-")) / "pids"
        worker = self.coordinator.launch_worker(
            task["id"], [sys.executable, "-c", FAKE_AGENT, str(pid_file)], wait=False
        )
        deadline = time.monotonic() + 15
        while not pid_file.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        pids = [int(p) for p in pid_file.read_text().split()]
        self.addCleanup(self._kill_all, pids + [worker["pid"]])
        return worker, pids

    @staticmethod
    def _kill_all(pids: list[int]) -> None:
        for pid in pids:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass

    def test_stop_ends_the_agent_and_every_process_it_started(self) -> None:
        worker, pids = self._launch_agent("tree")
        self.assertTrue(all(running(pid) for pid in pids))
        stopped = self.coordinator.stop_worker(worker["id"], "test over", grace=0.5)
        self.assertEqual(
            [pid for pid in pids if running(pid)],
            [],
            "a stopped worker's agent or the processes it started are still running",
        )
        self.assertFalse(running(worker["pid"]))
        self.assertTrue(stopped["signalled"])
        self.assertNotEqual(stopped["status"], "running")

    def test_stop_leaves_a_process_helm_did_not_start_alone(self) -> None:
        bystander = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True
        )
        self.addCleanup(bystander.wait)
        self.addCleanup(bystander.kill)
        worker, _ = self._launch_agent("bystander")
        self.coordinator.stop_worker(worker["id"], "test over", grace=0.5)
        self.assertIsNone(bystander.poll(), "stop killed a process outside the worker's tree")

    def test_stop_never_walks_a_recycled_pid(self) -> None:
        bystander = subprocess.Popen(
            [sys.executable, "-c", "import subprocess, time; subprocess.Popen(['sleep', '60']); time.sleep(60)"],
            start_new_session=True,
        )
        self.addCleanup(bystander.wait)
        self.addCleanup(lambda: os.killpg(bystander.pid, signal.SIGKILL))
        worker, _ = self._launch_agent("recycled")
        self.coordinator.stop_worker(worker["id"], "test over", grace=0.5)
        data = self.coordinator.store.load()
        data["workers"][worker["id"]]["pid"] = bystander.pid
        self.coordinator.store.save(data)
        self.coordinator.stop_worker(worker["id"], "again", grace=0.5)
        self.assertIsNone(bystander.poll(), "stop killed whatever now holds a settled worker's old pid")

    def test_a_stopped_lead_can_no_longer_create_tasks(self) -> None:
        root = self.repo("lead")
        project = self.coordinator.register_project("Lead", str(root), project_id="lead")
        lead_task = self.coordinator.create_foreman_task(project["id"])
        lead = self.coordinator.launch_worker(lead_task["id"], ["sleep", "60"], wait=False)
        self.addCleanup(self._kill_all, [lead["pid"]])
        self.coordinator.stop_worker(lead["id"], "test over", grace=0.5)
        before = set(self.coordinator.store.load()["tasks"])
        with mock.patch.dict(os.environ, {"HELM_WORKER_ID": lead["id"]}):
            with self.assertRaisesRegex(SafetyError, "stopped"):
                self.coordinator.create_task(project["id"], "made after the stop", read_only=True)
        self.assertEqual(set(self.coordinator.store.load()["tasks"]), before)
