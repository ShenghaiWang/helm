"""The worker/task lifecycle state machine: convergence under event ordering.

The contract these assert is written down in `docs/worker-lifecycle.md`. Every
test here applies the same event set in both orders and compares the *whole*
settled state -- worker record, task status, hold, messages -- rather than the
task status alone, because the bug this suite exists for was two orders that
agreed on one field and disagreed on the rest.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

from typing import Any
from unittest import mock

from helm import core, launching
from helm.core import Coordinator, HelmError, StateStore

from tests.support import HelmTestCase, wait_for_exit


class WorkerLifecycleConvergenceTests(HelmTestCase):
    def _worker(self, name: str) -> tuple[dict, dict, dict]:
        """A project, task and a worker record, with no process behind it.

        Every ordering permutation here is about *when Helm learns* the two
        facts, not about a real race, so the exit record is written by the
        test. An external worker gives exactly that: `poll_worker` reads its
        exit file normally, and no runner is spawned to be left behind. The two
        tests that genuinely need a live process say so themselves.
        """
        root = self.repo(name)
        project = self.coordinator.register_project(
            name.title(), str(root), project_id=name
        )
        task = self.coordinator.create_task(project["id"], f"{name} work")
        worker = self.coordinator.prepare_external_worker(
            task["id"], [sys.executable, "-c", ""]
        )
        # Several orderings here ask to publish; a standard branch may only
        # be published once a review approved its tip, and these tests are
        # about what happens to the hold after that.
        self.pass_review(task)
        return project, task, worker

    def _local_worker(self, name: str) -> tuple[dict, dict, dict]:
        """The same, with a real lingering runner Helm owns.

        Only for the two cases about a process as such: a pid that vanished,
        and what `wait_worker` does while a settled session is still open.
        """
        root = self.repo(name)
        project = self.coordinator.register_project(
            name.title(), str(root), project_id=name
        )
        task = self.coordinator.create_task(project["id"], f"{name} work")
        worker = self.coordinator.launch_worker(
            task["id"], [sys.executable, "-c", "import time; time.sleep(120)"], wait=False
        )
        self.addCleanup(self._kill, worker.get("pid"))
        Path(worker["exit_file"]).unlink(missing_ok=True)
        return project, task, worker

    @staticmethod
    def _kill(pid: int | None, *, wait: bool = True) -> None:
        """Kill the runner *and* the command it is hosting.

        Killing the runner alone orphans its child, which is how a suite ends
        up with a pile of sleeping processes outliving it. The runner leads its
        own process group, so the group is what gets signalled.
        """
        if not pid:
            return
        pid = int(pid)
        for send in (
            lambda: os.killpg(os.getpgid(pid), signal.SIGKILL),
            lambda: os.kill(pid, signal.SIGKILL),
        ):
            try:
                send()
            except (ProcessLookupError, PermissionError, OSError):
                continue
            break
        if not wait:
            return
        wait_for_exit(pid)

    def _exit(self, worker: dict, code: int) -> None:
        Path(worker["exit_file"]).write_text(
            json.dumps({"returncode": code}) + "\n", encoding="utf-8"
        )

    def _kinds(self, task_id: str, *, fallback: bool = False) -> dict[str, int]:
        """Message kinds, by default excluding the process fallback's own.

        Superseding an outcome does not erase the history of having held it, so
        an exit-first ordering legitimately keeps the fallback record of the
        exit it acted on. Those carry `source: process-fallback`, which is what
        makes them separable here instead of a silent difference.
        """
        counts: dict[str, int] = {}
        for message in self.coordinator.inspect_task(task_id)["messages"]:
            is_fallback = message.get("payload", {}).get("source") == "process-fallback"
            if is_fallback is not fallback:
                continue
            counts[message["kind"]] = counts.get(message["kind"], 0) + 1
        return counts

    def _state(self, task_id: str) -> dict:
        """Everything the contract says both orders must agree on."""
        inspected = self.coordinator.inspect_task(task_id)
        worker = inspected["workers"][0]
        task = inspected["task"]
        return {
            "task_status": task["status"],
            "worker_status": worker["status"],
            "exit_code": worker["exit_code"],
            "protocol_outcome": worker.get("protocol_outcome"),
            "outcome_source": worker.get("outcome_source"),
            "exit_observed": bool(worker.get("exit_observed")),
            "process_exit_code": worker.get("process_exit_code"),
            "holds": [h["status"] for h in task.get("holds", [])],
            "kinds": self._kinds(task_id),
        }

    # ---------- the six required permutations ----------

    def _converges(
        self, name: str, kind: str, code: int, expected_task: str
    ) -> dict:
        """The same terminal message and the same exit, in both orders."""
        _, first_task, first_worker = self._worker(f"{name}-protocol-first")
        payload = {"action": "publish"} if kind == "approval-needed" else {}
        self.coordinator.record_worker_message(
            first_worker["id"], kind, "the worker's own word", payload=payload
        )
        self._exit(first_worker, code)
        self.coordinator.poll_worker(first_worker["id"])
        protocol_first = self._state(first_task["id"])

        _, second_task, second_worker = self._worker(f"{name}-exit-first")
        self._exit(second_worker, code)
        self.coordinator.poll_worker(second_worker["id"])
        self.coordinator.record_worker_message(
            second_worker["id"], kind, "the worker's own word", payload=payload
        )
        exit_first = self._state(second_task["id"])

        self.assertEqual(protocol_first, exit_first)
        self.assertEqual(protocol_first["task_status"], expected_task)
        # The one difference the orders may leave: the exit-first run acted on
        # the exit before the worker's word arrived, and says so.
        self.assertEqual(self._kinds(first_task["id"], fallback=True), {})
        self.assertTrue(self._kinds(second_task["id"], fallback=True))
        return protocol_first

    def test_a_result_and_a_nonzero_exit_converge_on_completed(self) -> None:
        state = self._converges("result", "result", 1, "completed")
        # The worker's word decides; the return code stands beside it as
        # evidence rather than turning a completed task into a failed one.
        self.assertEqual(state["worker_status"], "completed")
        self.assertEqual(state["exit_code"], 0)
        self.assertEqual(state["protocol_outcome"], "result")
        self.assertEqual(state["outcome_source"], "protocol")
        self.assertTrue(state["exit_observed"])
        self.assertEqual(state["process_exit_code"], 1)
        self.assertEqual(state["kinds"].get("exit-evidence"), 1)

    def test_a_blocker_and_a_zero_exit_converge_on_blocked(self) -> None:
        state = self._converges("blocker", "blocker", 0, "blocked")
        self.assertEqual(state["worker_status"], "failed")
        self.assertEqual(state["exit_code"], 1)
        self.assertEqual(state["protocol_outcome"], "blocker")
        self.assertEqual(state["process_exit_code"], 0)
        self.assertEqual(state["kinds"].get("exit-evidence"), 1)
        # An orderly exit must not be read back as success the worker never
        # claimed -- this is the defect the state machine was written for.
        self.assertEqual(state["kinds"].get("result"), None)

    def test_a_failure_and_a_zero_exit_converge_on_failed(self) -> None:
        state = self._converges("failure", "failure", 0, "failed")
        self.assertEqual(state["worker_status"], "failed")
        self.assertEqual(state["protocol_outcome"], "failure")
        self.assertEqual(state["process_exit_code"], 0)
        self.assertEqual(state["kinds"].get("exit-evidence"), 1)

    def test_approval_needed_and_an_exit_converge_on_an_abandoned_hold(self) -> None:
        state = self._converges("hold", "approval-needed", 0, "failed")
        # A dead session cannot spend an authorization, so the hold is let go
        # of -- explicitly, with its reason recorded, in either order.
        self.assertEqual(state["holds"], ["abandoned"])
        self.assertEqual(state["protocol_outcome"], None)
        self.assertEqual(state["kinds"].get("approval-abandoned"), 1)
        self.assertEqual(state["kinds"].get("approval-needed"), 1)

    def test_an_abandoned_hold_leaves_no_stale_commander_action(self) -> None:
        """In both orders. The item is keyed to the hold, so it must close."""
        for order in ("approval-first", "exit-first"):
            with self.subTest(order=order):
                project, task, worker = self._worker(f"attention-{order}")
                if order == "approval-first":
                    self.coordinator.record_worker_message(
                        worker["id"], "approval-needed", "publish the build",
                        payload={"action": "publish"},
                    )
                    opened = self.coordinator.project_status(project["id"])
                    self.assertTrue([
                        i for i in opened["action_items"]
                        if "Authorize or refuse" in i["text"]
                    ])
                    self._exit(worker, 0)
                    self.coordinator.poll_worker(worker["id"])
                else:
                    self._exit(worker, 0)
                    self.coordinator.poll_worker(worker["id"])
                    self.coordinator.record_worker_message(
                        worker["id"], "approval-needed", "publish the build",
                        payload={"action": "publish"},
                    )
                settled = self.coordinator.project_status(project["id"])
                self.assertEqual(
                    [i for i in settled["action_items"]
                     if "Authorize or refuse" in i["text"]],
                    [],
                )
                self.assertEqual(
                    self.coordinator.inspect_task(task["id"])["task"]["status"], "failed"
                )

    def test_exit_alone_still_settles_the_task_either_way(self) -> None:
        for code, expected in ((0, "completed"), (3, "failed")):
            with self.subTest(code=code):
                _, task, worker = self._worker(f"exit-only-{code}")
                self._exit(worker, code)
                self.coordinator.poll_worker(worker["id"])
                state = self._state(task["id"])
                self.assertEqual(state["task_status"], expected)
                self.assertEqual(state["exit_code"], code)
                # The fallback synthesizes the message, but it is never the
                # worker's word: nothing may read it back as a protocol outcome.
                self.assertIsNone(state["protocol_outcome"])
                self.assertEqual(state["outcome_source"], "process")

    def test_a_runner_that_vanished_without_a_record_fails_the_task(self) -> None:
        _, task, worker = self._local_worker("vanished")
        self._kill(worker["pid"])
        self.coordinator.poll_worker(worker["id"])
        state = self._state(task["id"])
        self.assertEqual(state["task_status"], "failed")
        self.assertEqual(state["worker_status"], "failed")
        self.assertIsNone(state["protocol_outcome"])
        self.assertEqual(self._kinds(task["id"], fallback=True), {"failure": 2})

    def test_a_protocol_settled_session_that_vanished_is_kept_as_evidence(self) -> None:
        """No return code, but the session ending is still a fact worth having."""
        _, task, worker = self._local_worker("vanished-after-result")
        self.coordinator.record_worker_message(worker["id"], "result", "done")
        self._kill(worker["pid"])
        self.coordinator.poll_worker(worker["id"])
        state = self._state(task["id"])
        self.assertEqual(state["task_status"], "completed")
        self.assertTrue(state["exit_observed"])
        self.assertIsNone(state["process_exit_code"])
        self.assertEqual(state["kinds"].get("exit-evidence"), 1)
        # And it is not concluded from: an unknown code is not a mismatch.
        self.coordinator.poll_worker(worker["id"])
        self.assertEqual(self._state(task["id"]), state)

    # ---------- idempotence ----------

    def test_repeated_events_change_nothing(self) -> None:
        _, task, worker = self._worker("repeats")
        self.coordinator.record_worker_message(worker["id"], "blocker", "stuck")
        self._exit(worker, 0)
        self.coordinator.poll_worker(worker["id"])
        settled = self._state(task["id"])
        for _ in range(3):
            self.coordinator.poll_worker(worker["id"])
        self.assertEqual(self._state(task["id"]), settled)
        # Saying the same terminal thing again records nothing new rather than
        # raising: a retrying worker must not be able to worsen the record.
        self.coordinator.record_worker_message(worker["id"], "blocker", "stuck")
        self.assertEqual(self._state(task["id"]), settled)

    def test_a_duplicate_late_push_is_a_no_op(self) -> None:
        _, task, worker = self._worker("late-duplicate")
        self._exit(worker, 1)
        self.coordinator.poll_worker(worker["id"])
        self.coordinator.record_worker_message(worker["id"], "result", "done anyway")
        once = self._state(task["id"])
        self.coordinator.record_worker_message(worker["id"], "result", "done anyway")
        self.assertEqual(self._state(task["id"]), once)
        self.assertEqual(once["kinds"].get("exit-evidence"), 1)
        self.assertEqual(once["task_status"], "completed")

        # A second, contradicting verdict never overwrites the first, and says
        # so exactly once.
        self.coordinator.record_worker_message(worker["id"], "failure", "no, broken")
        conflicted = self._state(task["id"])
        self.assertEqual(conflicted["protocol_outcome"], "result")
        self.assertEqual(conflicted["task_status"], "completed")
        self.assertEqual(conflicted["kinds"].get("protocol-conflict"), 1)
        self.coordinator.record_worker_message(worker["id"], "failure", "no, broken")
        self.assertEqual(self._state(task["id"]), conflicted)

    def test_a_duplicate_terminal_line_in_the_log_is_a_no_op(self) -> None:
        """The stdout route reaches the same intake, so it is covered too."""
        _, task, worker = self._worker("duplicate-lines")
        line = json.dumps({"helm": 1, "type": "blocker", "text": "needs a key"})
        Path(worker["log_file"]).write_text(f"{line}\n{line}\n", encoding="utf-8")
        self.coordinator.poll_worker(worker["id"])
        state = self._state(task["id"])
        self.assertEqual(state["task_status"], "blocked")
        self.assertEqual(state["kinds"].get("blocker"), 1)

    def test_ordinary_late_messages_stay_refused(self) -> None:
        _, _, worker = self._worker("late-nonterminal")
        self._exit(worker, 0)
        self.coordinator.poll_worker(worker["id"])
        for kind in ("status", "question", "artifact"):
            with self.subTest(kind=kind):
                with self.assertRaisesRegex(HelmError, "no longer running"):
                    self.coordinator.record_worker_message(
                        worker["id"], kind, "still here"
                    )

    def test_a_stopped_worker_is_not_a_process_observation(self) -> None:
        """`stop` writes returncode null; that must not open the late path."""
        _, task, worker = self._worker("stopped")
        self.coordinator.stop_worker(worker["id"], "commander stopped it")
        state = self._state(task["id"])
        self.assertFalse(state["exit_observed"])
        self.assertIsNone(state["protocol_outcome"])
        with self.assertRaisesRegex(HelmError, "no longer running"):
            self.coordinator.record_worker_message(worker["id"], "result", "too late")
        self.coordinator.poll_worker(worker["id"])
        self.assertEqual(self._state(task["id"]), state)

    def test_reopening_a_worker_starts_a_new_episode(self) -> None:
        """A reviewer kept live for round two must get to answer round two.

        Reopened the way the review loop reopens one -- the loop's own path is
        covered in tests/test_review.py; what matters here is that clearing the
        episode is what makes the second verdict a verdict rather than a
        duplicate folded away.
        """
        _, task, worker = self._worker("reopened")
        self.coordinator.record_worker_message(worker["id"], "result", "round one")
        self._exit(worker, 0)
        self.coordinator.poll_worker(worker["id"])
        self.assertTrue(self._state(task["id"])["exit_observed"])

        with self.coordinator.store.locked() as data:
            live = data["workers"][worker["id"]]
            live["status"] = "running"
            live["exit_code"] = None
            live["ended_at"] = None
            self.coordinator.begin_worker_episode(live)
        Path(worker["exit_file"]).unlink()

        self.coordinator.record_worker_message(worker["id"], "blocker", "round two")
        state = self._state(task["id"])
        self.assertEqual(state["protocol_outcome"], "blocker")
        self.assertEqual(state["task_status"], "blocked")
        self.assertEqual(self._kinds(task["id"]).get("blocker"), 1)
        # And the next exit is a new observation, not one already folded in.
        self._exit(worker, 0)
        self.coordinator.poll_worker(worker["id"])
        reobserved = self._state(task["id"])
        self.assertTrue(reobserved["exit_observed"])
        self.assertEqual(reobserved["task_status"], "blocked")
        self.assertEqual(reobserved["kinds"].get("exit-evidence"), 1)

    def test_a_reopened_worker_is_not_read_as_already_reported(self) -> None:
        """History is cumulative; an episode is not.

        Round one's `result` stays in the record forever, so every reader that
        judges liveness by scanning for a terminal message would call round two
        finished before it had said anything.
        """
        _, task, worker = self._worker("reopen-readers")
        self.coordinator.record_worker_message(worker["id"], "result", "round one")
        reported = {e["worker_id"]: e for e in self.coordinator.worker_health()}
        if worker["id"] in reported:
            self.assertEqual(reported[worker["id"]]["verdict"], "reported")

        with self.coordinator.store.locked() as data:
            live = data["workers"][worker["id"]]
            live["status"] = "running"
            live["exit_code"] = None
            live["ended_at"] = None
            self.coordinator.begin_worker_episode(live)
            data["tasks"][task["id"]]["status"] = "running"

        health = {e["worker_id"]: e for e in self.coordinator.worker_health()}
        self.assertIn(worker["id"], health)
        self.assertNotEqual(health[worker["id"]]["verdict"], "reported")
        # And nothing settles this round on the previous round's verdict.
        with self.assertRaisesRegex(HelmError, r"not delivered a terminal message"):
            self.coordinator.settle_reported_worker(worker["id"])
        self.assertEqual(
            self.coordinator.inspect_task(task["id"])["task"]["status"], "running"
        )

        self.coordinator.record_worker_message(worker["id"], "blocker", "round two")
        settled = {e["worker_id"]: e for e in self.coordinator.worker_health()}
        if worker["id"] in settled:
            self.assertEqual(settled[worker["id"]]["verdict"], "reported")

    def test_a_turn_killed_by_a_signal_is_not_reported_as_a_live_session(self) -> None:
        """Liveness is probed from the pane, and a pane outlives its process.

        A worker SIGKILLed at 16:10 was reported alive and merely quiet for
        three and a half hours. "The session is alive" about a dead process is
        an assertion of fact that is simply wrong, on the one channel the
        commander is told to trust. The turns runner records each turn's exit,
        so there is a direct observation to prefer over the proxy.
        """
        _, task, worker = self._worker("killed-turn")
        with self.coordinator.store.locked() as data:
            live = data["workers"][worker["id"]]
            live["execution_mode"] = "turns"
            live["turns"] = [{"turn": 1, "exit": -9, "at": core.now()}]

        health = {
            entry["worker_id"]: entry
            for entry in self.coordinator.worker_health(liveness=lambda _w: True)
        }
        entry = health[worker["id"]]
        self.assertEqual(entry["verdict"], "died")
        self.assertIn("killed by a signal", entry["detail"])
        self.assertNotIn("the session is alive", entry["detail"])

    def test_a_clean_turn_outranks_failure_text_in_the_scrollback(self) -> None:
        """A worker DISCUSSING failure is not a worker IN failure.

        `worker_failures` greps the rendered transcript, which for an agent
        holds its tool output and its own prose. Two live leads were reported
        as `erroring` on exactly that: one had run a command macOS does not
        ship ("command not found: timeout", with exit=0 right after), the
        other had written a design note about re-arming behaviour. Both had
        just ended a turn cleanly.
        """
        _, task, worker = self._worker("scrollback")
        log = Path(self.coordinator.store.load()["workers"][worker["id"]]["log_file"])
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text(
            '{"type":"tool_result","content":"(eval):1: command not found: timeout\\nexit=0"}',
            encoding="utf-8",
        )
        stale = time.time() - 4_000
        os.utime(log, (stale, stale))
        self.assertTrue(self.coordinator.worker_failures(worker["id"]))

        def verdict_for():
            return {
                entry["worker_id"]: entry
                for entry in self.coordinator.worker_health(liveness=lambda _w: True)
            }[worker["id"]]

        # A turns worker whose last turn exited 0 has a direct statement of its
        # own execution outcome, and it outranks the text.
        with self.coordinator.store.locked() as data:
            live = data["workers"][worker["id"]]
            live["execution_mode"] = "turns"
            live["turns"] = [{"turn": 4, "exit": 0, "at": core.now()}]
        self.assertEqual(verdict_for()["verdict"], "between-turns")

        # A turn that did NOT end cleanly leaves the scrollback as the best
        # evidence available, and it is used.
        with self.coordinator.store.locked() as data:
            data["workers"][worker["id"]]["turns"] = [
                {"turn": 4, "exit": 1, "at": core.now()}
            ]
        self.assertEqual(verdict_for()["verdict"], "erroring")

    def test_a_lead_between_turns_is_idle_not_stalled(self) -> None:
        """Between turns is not silence, and Helm already knows the difference.

        A turns worker runs one process per turn and exits cleanly between
        them, so there is no output, no process, and nothing in its pane --
        which read as `stalled` and, in a panel listing live agents, as gone
        altogether. The commander asked "did you kill it?" about a lead that
        was working correctly.
        """
        _, task, worker = self._worker("betweenturns")
        with self.coordinator.store.locked() as data:
            live = data["workers"][worker["id"]]
            live["execution_mode"] = "turns"
            live["turns"] = [{"turn": 2, "exit": 0, "at": core.now()}]

        def verdict_for():
            return {
                entry["worker_id"]: entry
                for entry in self.coordinator.worker_health(liveness=lambda _w: True)
            }[worker["id"]]

        entry = verdict_for()
        self.assertEqual(entry["verdict"], "between-turns")
        self.assertIn("turn 2 ended cleanly", entry["detail"])
        self.assertIn("idle, not stuck", entry["detail"])

        # A PROMPT JUST QUEUED IS NOT A FAULT. A runner needs a moment to
        # notice one, and it writes output while it starts the turn. This
        # shipped with no grace and no such check, and cried wolf twenty
        # seconds in on a runner that was alive and had written 0.8s earlier.
        self.coordinator.deliver_turn(worker["id"], "carry on")
        self.assertEqual(verdict_for()["verdict"], "between-turns")

        # Aged past the grace period, with nothing written since it landed,
        # it IS the fault the old `stalled` verdict caught by accident.
        queued = self.coordinator.turns_dir(worker["id"]) / "next.json"
        stale = time.time() - (self.coordinator.TURN_PICKUP_GRACE_SECONDS + 60)
        os.utime(queued, (stale, stale))
        log = Path(self.coordinator.store.load()["workers"][worker["id"]]["log_file"])
        log.parent.mkdir(parents=True, exist_ok=True)
        log.touch()
        os.utime(log, (stale - 60, stale - 60))
        entry = verdict_for()
        self.assertEqual(entry["verdict"], "runner-stopped")
        self.assertIn("started no turn", entry["detail"])

        # ...and a runner that IS writing since the prompt landed is working
        # on it, however long the prompt has been there -- AND THE LINE MUST
        # SAY SO. The first version asserted "nothing is queued for it" in this
        # branch without checking, and a task lead read that, concluded its
        # round had never been picked up, and declared itself blocked on a
        # round that was executing while it wrote the escalation.
        log.touch()
        entry = verdict_for()
        self.assertEqual(entry["verdict"], "between-turns")
        self.assertIn("1 prompt(s) are queued", entry["detail"])
        self.assertIn("working on them", entry["detail"])
        self.assertNotIn("nothing is queued", entry["detail"])

        # With the queue empty, the other sentence is the true one.
        queued.unlink()
        entry = verdict_for()
        self.assertEqual(entry["verdict"], "between-turns")
        self.assertIn("nothing is queued", entry["detail"])

    def test_a_worker_recorded_before_the_episode_fields_still_settles(self) -> None:
        """The scan survives only as a fallback, and only for those records."""
        _, task, worker = self._worker("legacy")
        self.coordinator.record_worker_message(worker["id"], "result", "done")
        with self.coordinator.store.locked() as data:
            old = data["workers"][worker["id"]]
            for field in self.coordinator._EPISODE_FIELDS:
                old.pop(field, None)
            old["status"] = "running"
        self.coordinator.settle_reported_worker(worker["id"])
        self.assertEqual(
            self.coordinator.inspect_task(task["id"])["task"]["status"], "completed"
        )

    # ---------- persistence and concurrency ----------

    def test_the_settled_state_survives_a_reload(self) -> None:
        _, task, worker = self._worker("reload")
        self.coordinator.record_worker_message(worker["id"], "blocker", "stuck")
        self._exit(worker, 0)
        self.coordinator.poll_worker(worker["id"])
        before = self._state(task["id"])

        # A fresh coordinator over the same store: the state machine lives in
        # the document, not in this process's memory.
        self.coordinator = Coordinator(StateStore(self.state.directory))
        self.assertEqual(self._state(task["id"]), before)
        self.coordinator.poll_worker(worker["id"])
        self.assertEqual(self._state(task["id"]), before)
        with self.assertRaisesRegex(HelmError, "no longer running"):
            self.coordinator.record_worker_message(worker["id"], "status", "hi")

    def test_a_push_racing_its_own_exit_converges_whoever_wins_the_lock(self) -> None:
        """The real race: a push and a poll contending for the state lock.

        Whichever gets there first, the worker's `blocker` is the outcome and
        the exit is evidence -- so the assertion is on the converged state, not
        on which thread happened to win.
        """
        for attempt in range(5):
            with self.subTest(attempt=attempt):
                _, task, worker = self._worker(f"race-{attempt}")
                self._exit(worker, 0)
                start = threading.Barrier(2)
                errors: list[Exception] = []

                def push() -> None:
                    start.wait()
                    try:
                        self.coordinator.record_worker_message(
                            worker["id"], "blocker", "needs a credential"
                        )
                    except Exception as exc:  # pragma: no cover - reported below
                        errors.append(exc)

                def poll() -> None:
                    start.wait()
                    try:
                        self.coordinator.poll_worker(worker["id"])
                    except Exception as exc:  # pragma: no cover - reported below
                        errors.append(exc)

                threads = [threading.Thread(target=push), threading.Thread(target=poll)]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join(30)
                self.assertEqual(errors, [])
                state = self._state(task["id"])
                self.assertEqual(state["task_status"], "blocked")
                self.assertEqual(state["protocol_outcome"], "blocker")
                self.assertEqual(state["worker_status"], "failed")
                self.assertEqual(state["process_exit_code"], 0)
                self.assertEqual(state["kinds"].get("exit-evidence"), 1)

    def _open_items(self, project_id: str) -> list[dict]:
        return [
            item
            for item in self.coordinator.project_status(project_id)["action_items"]
            if item.get("status", "open") == "open"
            and "Authorize or refuse" in item["text"]
        ]

    def _latest_situation(self, project_id: str) -> str:
        live = [
            entry
            for entry in self.coordinator.project_status(project_id)["situation"]
            if not entry.get("superseded_by")
        ]
        return live[-1]["text"] if live else ""

    def test_a_request_whose_hold_is_abandoned_mid_flight_reconciles(self) -> None:
        """The request's effects run with the state lock released.

        So a poll can abandon the hold in the gap, and the two dangerous
        interleavings are different failures:

        `item` -- the request's situation is already written, the poll then
        abandons and resolves an action item that does not exist yet, and the
        request creates it afterwards: a pause left on the commander's list
        that nothing will ever close.

        `situation` -- the poll gets there first and writes "abandoned", and
        the delayed request then appends "Approval request" as the newest word
        about a task that has already failed.

        Both gates fire every run rather than once in a thousand.
        """
        for gate_on in ("item", "situation"):
            with self.subTest(gate=gate_on):
                self._abandon_mid_flight(gate_on)

    def _abandon_mid_flight(self, gate_on: str) -> None:
        project, task, worker = self._worker(f"mid-flight-{gate_on}")
        self._exit(worker, 0)
        abandoned = threading.Event()
        failures: list[BaseException] = []
        original_situation = self.coordinator.record_situation
        original_item = self.coordinator.record_project_action_item

        def gate(which: str) -> None:
            # Only in the pushing thread, so the poll's own effects run freely
            # rather than deadlocking against their own gate.
            if which == gate_on and threading.current_thread() is pusher:
                self.assertTrue(abandoned.wait(30))

        def gated_situation(*args: Any, **kwargs: Any):
            gate("situation")
            return original_situation(*args, **kwargs)

        def gated_item(*args: Any, **kwargs: Any):
            gate("item")
            return original_item(*args, **kwargs)

        def push() -> None:
            try:
                self.coordinator.record_worker_message(
                    worker["id"], "approval-needed", "publish the build",
                    payload={"action": "publish"},
                )
            except BaseException as exc:  # pragma: no cover - asserted below
                # An exception that only printed would let this test pass on
                # assertions that happen to hold for the wrong reason.
                failures.append(exc)

        pusher = threading.Thread(target=push)
        for patch in (
            mock.patch.object(
                self.coordinator, "record_situation", side_effect=gated_situation
            ),
            mock.patch.object(
                self.coordinator, "record_project_action_item",
                side_effect=gated_item,
            ),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        pusher.start()
        # Wait for the hold itself, which the request writes under the lock --
        # so the poll below really does abandon this request's hold.
        deadline = time.monotonic() + 30
        while not self.coordinator.inspect_task(task["id"])["task"].get("holds"):
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.01)
        self.coordinator.poll_worker(worker["id"])
        abandoned.set()
        pusher.join(30)
        self.assertFalse(pusher.is_alive())
        self.assertEqual(failures, [])

        # Newest word first, because that is the half the `situation` gate is
        # about; the stale item is what the `item` gate is about.
        self.assertIn("abandoned", self._latest_situation(project["id"]))
        self.assertEqual(self._open_items(project["id"]), [])
        state = self._state(task["id"])
        self.assertEqual(state["task_status"], "failed")
        self.assertEqual(state["holds"], ["abandoned"])

    def test_the_exit_first_request_says_abandoned_not_paused(self) -> None:
        """The same reconciliation, reached sequentially."""
        project, task, worker = self._worker("exit-first-record")
        self._exit(worker, 0)
        self.coordinator.poll_worker(worker["id"])
        self.coordinator.record_worker_message(
            worker["id"], "approval-needed", "publish the build",
            payload={"action": "publish"},
        )
        self.assertEqual(self._open_items(project["id"]), [])
        self.assertIn("abandoned", self._latest_situation(project["id"]))
        self.assertEqual(self._state(task["id"])["task_status"], "failed")
        # Saying it twice records nothing more, and cannot reopen the pause.
        before = self.coordinator.project_status(project["id"])
        self.coordinator.record_worker_message(
            worker["id"], "approval-needed", "publish the build",
            payload={"action": "publish"},
        )
        self.assertEqual(self.coordinator.project_status(project["id"]), before)
        self.assertEqual(self._state(task["id"])["holds"], ["abandoned"])

    def test_the_default_wait_returns_on_a_session_that_stays_open(self) -> None:
        """A result settles the worker; its agent may sit there for hours.

        The default is `timeout=None`, which is the path that mattered: it used
        to reap the pid with a blocking `waitpid` and hang for as long as the
        agent kept its session open. A bounded timeout would have hidden that
        by expiring, so this asks for no timeout at all.
        """
        _, _, worker = self._local_worker("lingering")
        self.coordinator.record_worker_message(worker["id"], "result", "done")
        started = time.monotonic()
        waited = self.coordinator.wait_worker(worker["id"])
        self.assertLess(time.monotonic() - started, 5.0)
        self.assertEqual(waited["status"], "completed")
        self.assertFalse(waited.get("exit_observed"))
        # And the session really is still there: the wait returned on the
        # worker's word, not because the process had quietly gone.
        self.assertTrue(self.coordinator._pid_alive(worker["pid"]))

    def test_launching_with_wait_returns_on_the_workers_own_word(self) -> None:
        """`launch_worker(wait=True)` waited on the Popen after the wait path.

        So even a wait that returned promptly was followed by a block on the
        very process the contract says need not exit. The runner is detached
        instead, exactly as an async launch detaches it.
        """
        root = self.repo("wait-launch")
        project = self.coordinator.register_project(
            "Wait", str(root), project_id="wait-launch"
        )
        task = self.coordinator.create_task(project["id"], "report then linger")
        reported = threading.Event()
        launched: dict[str, Any] = {}

        def report_once_it_is_running() -> None:
            # The worker record exists as soon as the launch has taken the
            # lock; push its result from outside, which is what a real agent's
            # own `helm worker message` does.
            while not launched:
                time.sleep(0.01)
            self.coordinator.record_worker_message(
                launched["id"], "result", "done, session stays open"
            )
            reported.set()

        original = self.coordinator._prepare_worker_locked

        def capture(*args, **kwargs):
            worker, command = original(*args, **kwargs)
            launched.update(worker)
            return worker, command

        pusher = threading.Thread(target=report_once_it_is_running)
        with mock.patch.object(
            self.coordinator, "_prepare_worker_locked", side_effect=capture
        ):
            pusher.start()
            started = time.monotonic()
            worker = self.coordinator.launch_worker(
                task["id"],
                [sys.executable, "-c", "import time; time.sleep(120)"],
                wait=True,
            )
        pusher.join(30)
        self.addCleanup(self._kill, worker.get("pid"))
        self.assertTrue(reported.is_set())
        self.assertLess(time.monotonic() - started, 30.0)
        self.assertEqual(worker["status"], "completed")
        self.assertEqual(
            self.coordinator.inspect_task(task["id"])["task"]["status"], "completed"
        )

    def test_polling_reaps_a_local_child_rather_than_leaving_a_zombie(self) -> None:
        """Nothing has to call `wait_worker`, so polling cannot leave zombies.

        And an unreaped child is not merely untidy: `kill(pid, 0)` says a
        zombie is alive, so the worker never settled at all.
        """
        _, task, worker = self._local_worker("reaped")
        self._kill(worker["pid"], wait=False)
        settled = self.coordinator.poll_worker(worker["id"])
        self.assertNotEqual(settled["status"], "running")
        self.assertTrue(settled["exit_observed"])
        self.assertEqual(
            self.coordinator.inspect_task(task["id"])["task"]["status"], "failed"
        )
        with self.assertRaises(ChildProcessError):
            # Never this process's child to reap: the runner detaches at
            # launch and init collects it, which is what keeps a caller's
            # process-tree walk from reaching the worker.
            os.waitpid(int(worker["pid"]), 0)

    def test_a_fresh_workspace_is_trusted_before_the_runtime_asks(self) -> None:
        """The trust dialog is certain, and it is a deadlock in a pane.

        Claude Code asks whether the directory it started in is trusted, and
        skips the question only in non-interactive mode. Every Helm task gets a
        fresh worktree, so the answer is never already on file and an
        interactive worker stops dead before reading its assignment --
        `--permission-mode bypassPermissions` does not cover it and neither
        does `--dangerously-skip-permissions`.

        The write has to be surgical, because it is the commander's own file.
        """
        base = self._helm_root("trust")
        config = base / "fake.claude.json"
        config.write_text(
            json.dumps({"projects": {"/already": {"lastCost": 3}}, "keepMe": "yes"})
        )
        # `_pretrust_workspace` reads this from its own module, so setting the
        # re-export on `core` would rebind a name nothing looks at.
        original = launching._TRUST_CONFIGS
        launching._TRUST_CONFIGS = {"claude": (config, "hasTrustDialogAccepted")}
        try:
            workspace = base / "fresh-worktree"
            workspace.mkdir()
            core._pretrust_workspace("claude", workspace)
            written = json.loads(config.read_text())
            self.assertTrue(
                written["projects"][str(core.canonical(workspace))][
                    "hasTrustDialogAccepted"
                ]
            )
            # Nothing else in the commander's file is touched.
            self.assertEqual(written["keepMe"], "yes")
            self.assertEqual(written["projects"]["/already"], {"lastCost": 3})

            # A runtime with no such dialog is left alone entirely.
            core._pretrust_workspace("codex", base / "other")
            self.assertEqual(len(json.loads(config.read_text())["projects"]), 2)

            # And an unwritable config costs a prompt, never a launch.
            launching._TRUST_CONFIGS = {"claude": (Path("/nonexistent/dir/x.json"), "k")}
            core._pretrust_workspace("claude", workspace)
        finally:
            launching._TRUST_CONFIGS = original


class WorkerRoundTests(HelmTestCase):
    def _task_with_resident(self, name: str):
        import sys
        from helm.herdr import HerdrAdapter
        from tests.support import FakeHerdr
        root = self.repo(name)
        project = self.coordinator.register_project(name.title(), str(root), project_id=name)
        task = self.coordinator.create_task(project["id"], "first round")
        herdr = FakeHerdr()
        adapter = HerdrAdapter(self.coordinator, herdr)
        worker = adapter.launch_task(
            task["id"], [sys.executable, "-c", "import time; time.sleep(60)"], wait=False
        )
        return project, task, worker, adapter

    def test_a_round_reuses_the_named_resident_worker(self) -> None:
        """A live worker blocks a plain round but not one that names it as the
        resident the round is being delivered into."""
        _project, task, worker, _adapter = self._task_with_resident("residentround")
        from helm.core import SafetyError
        with self.coordinator.store.locked() as data:
            data["tasks"][task["id"]]["status"] = "completed"
        with self.assertRaisesRegex(SafetyError, "still running"):
            self.coordinator.continue_task(task["id"], "round two")
        reopened = self.coordinator.continue_task(
            task["id"], "round two", reuse_worker=worker["id"]
        )
        self.assertEqual(reopened["status"], "allocated")
        self.assertEqual(reopened["brief"], "round two")
        self.coordinator.stop_worker(worker["id"], reason="test cleanup")

    def test_a_round_still_refuses_a_live_worker_it_did_not_name(self) -> None:
        _project, task, worker, _adapter = self._task_with_resident("wrongresident")
        from helm.core import SafetyError
        with self.coordinator.store.locked() as data:
            data["tasks"][task["id"]]["status"] = "completed"
        with self.assertRaisesRegex(SafetyError, "still running"):
            self.coordinator.continue_task(
                task["id"], "round two", reuse_worker="w-notthisone"
            )
        self.coordinator.stop_worker(worker["id"], reason="test cleanup")

    def test_a_failed_delivery_still_launches_a_fresh_worker(self) -> None:
        """When the resident session does not accept the round, stopping it
        must not strand the round: the task stays continuable and a fresh
        worker is launched instead of a silent no-op."""
        import contextlib as _ctx
        import io
        from unittest import mock
        from helm import cli
        _project, task, worker, adapter = self._task_with_resident("deadresident")
        with self.coordinator.store.locked() as data:
            data["tasks"][task["id"]]["status"] = "completed"
        output = io.StringIO()
        with _ctx.redirect_stdout(output), mock.patch.object(
            cli, "HerdrAdapter", return_value=adapter
        ), mock.patch.object(adapter, "answer_worker", return_value=False), \
                mock.patch.object(
                    adapter, "launch_task",
                    side_effect=lambda tid, _cmd, **kw: type(adapter).launch_task(
                        adapter, tid, [sys.executable, "-c", ""], **kw
                    ),
                ):
            code = cli.main([
                "--state-dir", str(self.state.directory),
                "worker", "round", task["id"],
                "--state-changing", "--brief", "round two",
            ])
        self.assertEqual(code, 0)
        text = output.getvalue()
        self.assertIn("did not accept the round", text)
        self.assertIn("fresh worker", text)
        data = self.coordinator.store.load()
        self.assertNotEqual(data["tasks"][task["id"]]["status"], "failed")
        fresh = [
            w for w in data["workers"].values()
            if w["task_id"] == task["id"] and w["id"] != worker["id"]
        ]
        self.assertTrue(fresh)
        for w in fresh:
            self.coordinator.stop_worker(w["id"], reason="test cleanup")

    def test_a_vanished_pane_mid_delivery_still_launches_a_fresh_worker(self) -> None:
        """A pane error raised during delivery is a refused round, not a raw
        provider error stranding the task."""
        import contextlib as _ctx
        import io
        from unittest import mock
        from helm import cli
        from helm.herdr import HerdrUnavailable
        _project, task, worker, adapter = self._task_with_resident("vanishedpane")
        with self.coordinator.store.locked() as data:
            data["tasks"][task["id"]]["status"] = "completed"
        output = io.StringIO()
        with _ctx.redirect_stdout(output), mock.patch.object(
            cli, "HerdrAdapter", return_value=adapter
        ), mock.patch.object(
            adapter, "answer_worker", side_effect=HerdrUnavailable("pane gone")
        ), mock.patch.object(
            adapter, "launch_task",
            side_effect=lambda tid, _cmd, **kw: type(adapter).launch_task(
                adapter, tid, [sys.executable, "-c", ""], **kw
            ),
        ):
            code = cli.main([
                "--state-dir", str(self.state.directory),
                "worker", "round", task["id"],
                "--state-changing", "--brief", "round two",
            ])
        self.assertEqual(code, 0)
        self.assertIn("fresh worker", output.getvalue())
        data = self.coordinator.store.load()
        for w in data["workers"].values():
            if w["task_id"] == task["id"] and w.get("status") == "running":
                self.coordinator.stop_worker(w["id"], reason="test cleanup")

    def test_a_failed_launch_restores_the_round_to_continuable(self) -> None:
        """When the fresh launch itself dies, the task must not be stranded
        in `allocated` where no later round can continue it."""
        import contextlib as _ctx
        import io
        from unittest import mock
        from helm import cli
        from helm.herdr import HerdrUnavailable
        _project, task, worker, adapter = self._task_with_resident("launchdies")
        self.coordinator.stop_worker(worker["id"], reason="clear resident")
        with self.coordinator.store.locked() as data:
            data["tasks"][task["id"]]["status"] = "completed"
        with _ctx.redirect_stdout(io.StringIO()), _ctx.redirect_stderr(io.StringIO()), \
                mock.patch.object(cli, "HerdrAdapter", return_value=adapter), \
                mock.patch.object(
                    adapter, "launch_task", side_effect=HerdrUnavailable("no pane")
                ):
            code = cli.main([
                "--state-dir", str(self.state.directory),
                "worker", "round", task["id"],
                "--state-changing", "--fresh", "--brief", "round two",
            ])
        self.assertNotEqual(code, 0)
        data = self.coordinator.store.load()
        self.assertEqual(data["tasks"][task["id"]]["status"], "completed")

    def test_a_launch_reconciles_a_worktree_left_locked(self) -> None:
        """The read-only lock and the task flag can drift — a crash between
        them, or a record repaired by hand. A state-changing launch must not
        start in a worktree it cannot write, because that surfaces as EACCES
        inside the suite and reads as a broken change."""
        import os
        root = self.repo("lockdrift")
        project = self.coordinator.register_project(
            "Drift", str(root), project_id="lockdrift"
        )
        task = self.coordinator.create_task(project["id"], "write the code")
        workspace = Path(
            self.coordinator.store.load()["tasks"][task["id"]]["workspace"]
        )
        # The drift: locked on disk, state-changing in the record.
        self.coordinator._set_workspace_writable(workspace, writable=False)
        self.assertFalse(os.access(workspace, os.W_OK))

        worker = self.coordinator.launch_worker(
            task["id"], [sys.executable, "-c", ""], wait=False
        )

        self.assertTrue(os.access(workspace, os.W_OK))
        self.coordinator.stop_worker(worker["id"], reason="test cleanup")

    def test_the_worker_context_tells_the_author_to_stay_resident(self) -> None:
        root = self.repo("residencycontract")
        project = self.coordinator.register_project(
            "Residency", str(root), project_id="residencycontract"
        )
        task = self.coordinator.create_task(project["id"], "write the code")
        import sys, json
        worker = self.coordinator.launch_worker(
            task["id"], [sys.executable, "-c", ""], wait=False
        )
        context_path = (
            self.coordinator.store.directory / "workers" / worker["id"] / "context.json"
        )
        text = context_path.read_text(encoding="utf-8")
        self.assertIn("STAY in this session", text)
        self.assertIn("stand down", text)


class RoundEffortTests(HelmTestCase):
    """A round states its own level.

    A rebase or an evidence run rarely wants what the authoring round wanted,
    and inheriting the author's level silently is how a mechanical replay ends
    up billed at the level chosen for correctness-critical work.
    """

    def test_a_round_can_lower_the_effort_the_task_carried(self) -> None:
        root = self.repo("roundeffort")
        project = self.coordinator.register_project(
            "RoundEffort", str(root), project_id="roundeffort"
        )
        task = self.coordinator.create_task(
            project["id"], "author the change", effort="high"
        )
        self.coordinator.launch_worker(task["id"], [sys.executable, "-c", ""], wait=True)
        with self.coordinator.store.locked() as data:
            data["tasks"][task["id"]]["status"] = "completed"

        self.coordinator.continue_task(
            task["id"], "rebase only", read_only=False, effort="low"
        )
        self.assertEqual(
            self.coordinator.store.load()["tasks"][task["id"]]["effort"], "low"
        )

    def test_a_round_that_says_nothing_keeps_what_the_task_had(self) -> None:
        root = self.repo("roundeffortkeep")
        project = self.coordinator.register_project(
            "Keep", str(root), project_id="roundeffortkeep"
        )
        task = self.coordinator.create_task(
            project["id"], "author the change", effort="high"
        )
        self.coordinator.launch_worker(task["id"], [sys.executable, "-c", ""], wait=True)
        with self.coordinator.store.locked() as data:
            data["tasks"][task["id"]]["status"] = "completed"

        self.coordinator.continue_task(task["id"], "another round", read_only=False)
        self.assertEqual(
            self.coordinator.store.load()["tasks"][task["id"]]["effort"], "high"
        )


class AForemansBlockerPausesRatherThanKillsItTests(HelmTestCase):
    """The escalation must not destroy the escalator.

    Every foreman death on this root that recorded an outcome was a `blocker`
    -- twenty-two of them. A foreman is a long-lived driver whose whole job is
    to meet obstacles and escalate them, and `blocker` was the only verb it had
    for "I need something from you", so the act of reporting settled the
    reporter. One reported a corrupt worktree in the same breath as "I am
    telling you immediately rather than retrying silently", and died of it;
    the project then sat driverless until a replacement was appointed and
    re-briefed from nothing.
    """

    def _foreman(self, name: str):
        root = self.repo(name)
        project = self.coordinator.register_project(
            name.title(), str(root), project_id=name
        )
        task = self.coordinator.create_foreman_task(project["id"])
        worker = self.coordinator.launch_worker(
            task["id"], [sys.executable, "-c", "import time; time.sleep(30)"], wait=False
        )
        return task, worker

    def test_a_foreman_stays_live_and_addressable_after_a_blocker(self) -> None:
        task, worker = self._foreman("foremanblock")

        self.coordinator.record_worker_message(
            worker["id"], "blocker", "launch refused: the workspace already exists"
        )

        data = self.coordinator.store.load()
        settled = data["workers"][worker["id"]]
        # Live: the session is still there and an answer can still reach it.
        self.assertEqual(settled["status"], "running")
        self.assertIsNone(settled.get("protocol_outcome"))
        # Blocked: the root must still see that something is owed.
        self.assertEqual(data["tasks"][task["id"]]["status"], "blocked")

    def test_a_paused_foreman_whose_session_dies_says_so(self) -> None:
        """The pause is only an improvement while it stays distinguishable from death.

        `blocked` is in neither branch of the process-exit handler, so a clean
        exit after a foreman blocker used to fall through both: the worker was
        recorded `completed`, no message was written, and the task sat blocked
        beside a worker that looked finished and was gone. A reader could not
        tell "waiting for an answer" from "nobody is listening", which is worse
        than an honest failure -- they believe an answer will reach someone.
        """
        task, worker = self._foreman("foremandies")
        self.coordinator.record_worker_message(
            worker["id"], "blocker", "needs a human"
        )

        # The session then ends cleanly, as an agent CLI does at end of turn.
        Path(worker["exit_file"]).write_text(
            json.dumps({"returncode": 0}) + "\n", encoding="utf-8"
        )
        self.coordinator.poll_worker(worker["id"])

        data = self.coordinator.store.load()
        self.assertEqual(data["workers"][worker["id"]]["status"], "failed")
        # The escalation still stands and still needs a human.
        self.assertEqual(data["tasks"][task["id"]]["status"], "blocked")
        self.assertTrue(
            any(
                m.get("kind") == "failure"
                and "nothing is listening" in (m.get("text") or "")
                for m in data["messages"]
                if m.get("worker_id") == worker["id"]
            ),
            "the reason the pause ended must be on the record",
        )

    def test_a_plain_workers_blocker_still_ends_its_assignment(self) -> None:
        """The exemption is the foreman's alone.

        A worker that cannot do the one thing it was made for HAS failed, and
        the answer is a new task rather than a revived one. Widening the pause
        to every worker would leave dead assignments looking live.
        """
        root = self.repo("workerblock")
        project = self.coordinator.register_project(
            "Workerblock", str(root), project_id="workerblock"
        )
        task = self.coordinator.create_task(project["id"], "do the thing")
        worker = self.coordinator.launch_worker(
            task["id"], [sys.executable, "-c", "import time; time.sleep(30)"], wait=False
        )

        self.coordinator.record_worker_message(
            worker["id"], "blocker", "cannot reach the tracker"
        )

        data = self.coordinator.store.load()
        self.assertEqual(data["workers"][worker["id"]]["status"], "failed")
        self.assertEqual(data["workers"][worker["id"]]["protocol_outcome"], "blocker")
        self.assertEqual(data["tasks"][task["id"]]["status"], "blocked")

    def test_a_foremans_failure_still_ends_it(self) -> None:
        """Only `blocker` is reinterpreted; `failure` still means failure."""
        task, worker = self._foreman("foremanfail")

        self.coordinator.record_worker_message(
            worker["id"], "failure", "I cannot drive this project"
        )

        data = self.coordinator.store.load()
        self.assertEqual(data["workers"][worker["id"]]["status"], "failed")
        self.assertEqual(data["tasks"][task["id"]]["status"], "failed")


class VanishedSurfaceOverLiveProcessTests(HelmTestCase):
    """A closed pane is not a finished agent.

    A provider-launched worker had no pid on its record, so liveness came only
    from asking the provider about its *pane*. Closing one recorded the worker
    `failed` and its task `failed` while the agent kept running: `worker
    answer` then refused it as gone, `worker stop` had nothing to signal, and
    the process could only be killed by hand.
    """

    def _external(self, name: str) -> tuple[dict, dict]:
        root = self.repo(name)
        project = self.coordinator.register_project(
            name.title(), str(root), project_id=name
        )
        task = self.coordinator.create_task(project["id"], f"{name} work")
        worker = self.coordinator.prepare_external_worker(
            task["id"], [sys.executable, "-c", ""]
        )
        return task, worker

    def test_the_scan_finds_a_live_agent_by_its_own_state_path(self) -> None:
        """And the bare worker id is deliberately not enough to match.

        `helm worker answer <id>` carries the bare id too, so matching that
        would let a coordinator command be mistaken for the worker it is
        addressing.
        """
        _, worker = self._external("scanfind")
        state = self.coordinator.store.directory
        marker = str(Path(state) / "workers" / worker["id"] / "context.json")

        agent = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(120)", marker]
        )
        self.addCleanup(self._reap, agent)
        for _ in range(50):
            if core._scan_worker_pid(worker["id"], state) is not None:
                break
            time.sleep(0.1)

        self.assertEqual(core._scan_worker_pid(worker["id"], state), agent.pid)

        bare_only = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(120)", worker["id"]]
        )
        self.addCleanup(self._reap, bare_only)
        self.assertNotEqual(core._scan_worker_pid(worker["id"], state), bare_only.pid)

        agent.kill()
        agent.wait()
        for _ in range(50):
            if core._scan_worker_pid(worker["id"], state) is None:
                break
            time.sleep(0.1)
        self.assertIsNone(core._scan_worker_pid(worker["id"], state))

    def test_a_dead_process_behind_a_gone_pane_still_fails_the_task(self) -> None:
        """The change must not spare a worker that is genuinely gone."""
        task, worker = self._external("gonepane")

        self.coordinator.mark_worker_lost(worker["id"], "pane disappeared")

        data = self.coordinator.store.load()
        self.assertEqual(data["workers"][worker["id"]]["status"], "failed")
        self.assertEqual(data["tasks"][task["id"]]["status"], "failed")

    def test_an_orphaned_worker_keeps_its_task_alive_and_says_where_it_went(self) -> None:
        task, worker = self._external("orphaned")

        self.coordinator.mark_worker_orphaned(worker["id"])

        data = self.coordinator.store.load()
        record = data["workers"][worker["id"]]
        self.assertEqual(record["status"], "running")
        self.assertTrue(record.get("orphaned_at"))
        # Not a terminal state: the agent may still finish and report, and
        # failing here would also abandon a hold the session can still spend.
        self.assertEqual(data["tasks"][task["id"]]["status"], "running")
        said = [
            m for m in data["messages"]
            if m.get("worker_id") == worker["id"] and "still running" in (m.get("text") or "")
        ]
        self.assertTrue(said, "an orphaned worker must say so; it has no visible surface")

    def test_stopping_an_orphan_signals_the_process_the_record_never_held(self) -> None:
        """The pid is found at stop time, so a stop that claims to stop, does."""
        _, worker = self._external("stoporphan")
        state = self.coordinator.store.directory
        marker = str(Path(state) / "workers" / worker["id"] / "context.json")

        agent = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(120)", marker]
        )
        self.addCleanup(self._reap, agent)
        for _ in range(50):
            if core._scan_worker_pid(worker["id"], state) is not None:
                break
            time.sleep(0.1)

        self.assertIsNone(self.coordinator.store.load()["workers"][worker["id"]]["pid"])
        stopped = self.coordinator.stop_worker(worker["id"], "orphan test")

        self.assertTrue(stopped.get("signalled"))
        for _ in range(50):
            if agent.poll() is not None:
                break
            time.sleep(0.1)
        self.assertIsNotNone(agent.poll(), "the agent behind the gone pane must be signalled")

    @staticmethod
    def _reap(process: subprocess.Popen) -> None:
        if process.poll() is None:
            process.kill()
        with contextlib.suppress(Exception):
            process.wait(timeout=5)


class UnreapedChildrenTests(HelmTestCase):
    """A worker that dies without reporting must stop reading as alive.

    Helm disowns a child it must not block on, which means nothing ever waits
    on it. Once such a child exits it becomes a zombie, and a zombie is still
    in the process table -- `os.kill(pid, 0)` succeeds for one. So the liveness
    check that decides "the session is gone and left no return code" was being
    asked about a corpse and answered "still running", for as long as the
    coordinator lived.
    """

    @staticmethod
    def _is_zombie(pid: int) -> bool:
        state = subprocess.run(
            ["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True
        ).stdout.strip()
        return state.startswith("Z")

    def test_a_worker_that_died_without_reporting_is_settled(self) -> None:
        root = self.repo("unreaped")
        project = self.coordinator.register_project(
            "Unreaped", str(root), project_id="unreaped"
        )
        task = self.coordinator.create_task(project["id"], "dies quietly")
        worker = self.coordinator.launch_worker(
            task["id"], [sys.executable, "-c", ""], wait=False
        )
        self.coordinator.record_worker_message(worker["id"], "result", "done")

        # Wait for the child to become a zombie WITHOUT reaping it here --
        # reaping in the test would do the fix's job and the test would pass
        # either way.
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not self._is_zombie(worker["pid"]):
            time.sleep(0.05)
        if not self._is_zombie(worker["pid"]):
            self.skipTest("child was reaped by something else; nothing to assert")

        # The zombie is the whole point: already dead, still answering to
        # os.kill(pid, 0), which is what `_pid_alive` asks.
        self.assertTrue(
            self.coordinator._pid_alive(worker["pid"]),
            "a zombie should still answer os.kill(pid, 0) -- if not, this test "
            "is no longer reproducing the condition it was written for",
        )
        # No exit record: the runner died before writing one, which is what a
        # kill, an OOM, or a crash mid-write leaves behind.
        exit_file = Path(worker["exit_file"])
        if exit_file.exists():
            exit_file.unlink()

        settled = self.coordinator.poll_worker(worker["id"])
        self.assertTrue(
            settled.get("exit_observed"),
            "a worker whose process is gone was never observed to have exited, "
            "so its task stays running for the life of the coordinator",
        )


class ProviderWorkersDieTooTests(HelmTestCase):
    """A pane is not a process: a Herdr worker whose agent is gone is gone."""

    def test_a_herdr_worker_with_a_dead_pid_and_no_record_fails_its_task(self) -> None:
        from helm.herdr import HerdrAdapter
        from tests.support import FakeHerdr
        root = self.repo("slept")
        project = self.coordinator.register_project("Slept", str(root), project_id="slept")
        task = self.coordinator.create_task(project["id"], "survive the night")
        herdr = FakeHerdr()
        adapter = HerdrAdapter(self.coordinator, herdr)
        worker = adapter.launch_task(task["id"], [sys.executable, "-c", ""], wait=False)
        # The agent's own process, adopted at launch; then the OS kills it.
        agent = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        with self.state.locked() as data:
            data["workers"][worker["id"]]["pid"] = agent.pid
        self.assertTrue(adapter._provider_worker_alive({**worker, "pid": agent.pid}))
        agent.kill()
        agent.wait()
        self.assertFalse(adapter._provider_worker_alive({**worker, "pid": agent.pid}))
        settled = self.coordinator.poll_worker(worker["id"])
        self.assertEqual(settled["status"], "failed")
        self.assertTrue(settled["exit_observed"])
        self.assertEqual(self.coordinator.inspect_task(task["id"])["task"]["status"], "failed")
        kinds = [m["kind"] for m in self.coordinator.inspect_task(task["id"])["messages"]]
        self.assertIn("failure", kinds)

    def test_stopping_a_settled_worker_ends_its_live_session_and_records_the_exit(self) -> None:
        """A result was pushed, the pane stayed open, then somebody ran stop.

        Stop used to leave a live process alone and record nothing for a
        worker that was not `running`; the adapter closed the pane a moment
        later, the process died unrecorded, and `helm task cleanup` then
        refused the task by pointing at the very stop that had just run.
        """
        from helm.herdr import HerdrAdapter
        from tests.support import FakeHerdr
        root = self.repo("lingering")
        project = self.coordinator.register_project("Lingering", str(root), project_id="lingering")
        task = self.coordinator.create_task(project["id"], "finish, then linger")
        herdr = FakeHerdr()
        adapter = HerdrAdapter(self.coordinator, herdr)
        worker = adapter.launch_task(task["id"], [sys.executable, "-c", ""], wait=False)
        # An adopted agent carries its worker's state path in argv; that is
        # how `_scan_worker_pid` found it and how stop knows it is still ours.
        worker_dir = self.coordinator.store.directory / "workers" / worker["id"]
        agent = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)", str(worker_dir)]
        )
        self.addCleanup(lambda: (agent.kill(), agent.wait()))
        with self.state.locked() as data:
            data["workers"][worker["id"]]["pid"] = agent.pid
        self.coordinator.record_worker_message(
            worker["id"], "result", "done", requested_status="completed"
        )
        self.assertFalse(Path(worker["exit_file"]).exists())

        stopped = adapter.stop_worker(worker["id"], "tidy up")

        self.assertEqual(stopped["status"], "completed")
        self.assertTrue(stopped["signalled"], "the session was ended, not merely closed over")
        agent.wait(timeout=10)
        self.assertTrue(Path(worker["exit_file"]).exists())
        # Which is what lets the task be cleaned up on the first try.
        self.coordinator.cleanup_task(task["id"])


class DeadWorkerWakesItsLeadTests(HelmTestCase):
    """A worker that dies reports nothing, so Helm tells the lead that started it.

    A tail-recovery worker was killed seventeen minutes in. Its failure was
    recorded correctly, the lead's last turn had already ended, and nothing
    started another: the lead waited two and a half hours for a report that
    could never come, until the coordinator told it by hand.
    """

    def _lead_and_worker(
        self, name: str, *, role: str | None = None
    ) -> tuple[dict, dict, dict, dict]:
        root = self.repo(name)
        project = self.coordinator.register_project(name.title(), str(root), project_id=name)
        lead_task = self.coordinator.create_task(
            project["id"], "drive the work", no_domain=True, role="foreman", new=True,
            ticket="LEAD-1",
        )
        lead = self.coordinator.prepare_external_worker(
            lead_task["id"], [sys.executable, "-c", ""], execution="external"
        )
        task = self.coordinator.create_task(project["id"], "write the code")
        with self.coordinator.store.locked() as data:
            data["tasks"][task["id"]]["created_by"] = lead["id"]
            data["tasks"][task["id"]]["created_by_task"] = lead["task_id"]
        worker = self.coordinator.prepare_external_worker(
            task["id"], [sys.executable, "-c", ""], execution="external"
        )
        return project, lead, task, worker

    def _die(self, worker: dict, code: int = -9) -> None:
        Path(worker["exit_file"]).write_text(json.dumps({"returncode": code}) + "\n")
        self.coordinator.poll_worker(worker["id"])

    def _death_answers(self, lead_id: str) -> list[dict]:
        return [
            m for m in self.state.load()["messages"]
            if m.get("worker_id") == lead_id and m.get("kind") == "answer"
            and (m.get("payload") or {}).get("via") == "death-notice"
        ]

    def test_a_dead_worker_tells_the_lead_that_started_it_exactly_once(self) -> None:
        from helm.herdr import HerdrAdapter
        from tests.support import FakeHerdr

        _, lead, task, worker = self._lead_and_worker("deadworker")
        self._die(worker)
        settled = self.state.load()["workers"][worker["id"]]
        self.assertEqual(settled["status"], "failed")
        self.assertEqual(settled["death"]["exit_code"], -9)

        adapter = HerdrAdapter(self.coordinator, FakeHerdr())
        delivered = self._reachable(adapter)
        told = adapter.wake_leads_for_deaths()
        self.assertEqual([t["lead_id"] for t in told], [lead["id"]])
        self.assertEqual(told[0]["state"], "delivered")
        notes = self.coordinator.inbox_notes(lead["id"])
        self.assertEqual(len(notes), 1)
        for fragment in (worker["id"], task["id"], "exit -9", "worker"):
            self.assertIn(fragment, notes[0]["text"])
        self.assertEqual(len(self._death_answers(lead["id"])), 1)

        # Once per death, whichever pass or poll comes next.
        self.assertEqual(adapter.wake_leads_for_deaths(), [])
        adapter.poll_worker(worker["id"])
        self.assertEqual(adapter.wake_leads_for_deaths(worker["id"]), [])
        self.assertEqual(len(delivered), 1)
        self.assertEqual(len(self.coordinator.inbox_notes(lead["id"])), 1)
        self.assertEqual(len(self._death_answers(lead["id"])), 1)
        notice = self.state.load()["workers"][worker["id"]]["death"]["notice"]
        self.assertEqual((notice["lead"], notice["state"]), (lead["id"], "delivered"))

    @staticmethod
    def _reachable(adapter) -> list:
        """Make the lead's session take whatever it is sent, and log each send."""
        sent: list = []

        def take(worker_id, text, *, note=None):
            sent.append((worker_id, text))
            adapter.last_wake_outcome = "typed"
            return "typed"

        adapter.answer_worker = take
        return sent

    def test_a_notice_nobody_received_is_retried_then_named_in_pending(self) -> None:
        """A failed delivery used to be marked done; the lead never heard and nobody knew."""
        from helm import cli
        from helm.herdr import HerdrAdapter
        from tests.support import FakeHerdr

        _, lead, _, worker = self._lead_and_worker("untold")
        self._die(worker)
        adapter = HerdrAdapter(self.coordinator, FakeHerdr())
        attempts = self.coordinator.DEATH_NOTICE_ATTEMPTS
        # Its lead has no session Helm can reach: every attempt is a retry...
        for attempt in range(1, attempts):
            told = adapter.wake_leads_for_deaths()
            self.assertEqual([(t["attempt"], t["state"]) for t in told], [(attempt, "retry")])
        # ...until the last, which gives up and says so.
        told = adapter.wake_leads_for_deaths()
        self.assertEqual(told[0]["state"], "undelivered")
        self.assertEqual(adapter.wake_leads_for_deaths(), [])
        # One message on the record and one note in the inbox, however many tries.
        self.assertEqual(len(self._death_answers(lead["id"])), 1)
        self.assertEqual(len(self.coordinator.inbox_notes(lead["id"])), 1)

        out = io.StringIO()
        with contextlib.redirect_stdout(out), mock.patch.dict(os.environ):
            os.environ.pop("HERDR_ENV", None)
            cli.main(["--state-dir", str(self.state.directory), "pending"])
        self.assertIn(f"{worker['id']} died and its task lead {lead['id']} was never told", out.getvalue())
        self.assertIn(f"helm worker answer {lead['id']}", out.getvalue())

        # A turns lead nobody could reach has no runner: an answer would strand
        # too, so the line points at what can start one, or end the lead.
        with self.coordinator.store.locked() as data:
            data["workers"][lead["id"]]["execution_mode"] = "turns"
        out = io.StringIO()
        with contextlib.redirect_stdout(out), mock.patch.dict(os.environ):
            os.environ.pop("HERDR_ENV", None)
            cli.main(["--state-dir", str(self.state.directory), "pending"])
        self.assertIn("helm pending --heal", out.getvalue())
        self.assertIn(f"helm worker stop {lead['id']}", out.getvalue())
        self.assertNotIn(f"helm worker answer {lead['id']}", out.getvalue())
        with self.coordinator.store.locked() as data:
            data["workers"][lead["id"]]["execution_mode"] = "session"

        # Read by the lead, it is no longer an item.
        self.coordinator.read_inbox(lead["id"])
        self.assertEqual(self.coordinator.untold_deaths(), [])

    def test_a_retry_reaches_a_lead_that_becomes_reachable(self) -> None:
        from helm.herdr import HerdrAdapter
        from tests.support import FakeHerdr

        _, lead, _, worker = self._lead_and_worker("latereach")
        self._die(worker)
        adapter = HerdrAdapter(self.coordinator, FakeHerdr())
        self.assertEqual(adapter.wake_leads_for_deaths()[0]["state"], "retry")
        sent = self._reachable(adapter)
        self.assertEqual(adapter.wake_leads_for_deaths()[0]["state"], "delivered")
        self.assertEqual(len(sent), 1)
        self.assertEqual(adapter.wake_leads_for_deaths(), [])

    def test_a_vanished_pane_is_a_death_only_when_a_recorded_pid_is_dead(self) -> None:
        """A pane is not a process: the historic false death is reported as unconfirmed."""
        from helm.herdr import HerdrAdapter
        from tests.support import FakeHerdr

        _, lead, _, unconfirmed = self._lead_and_worker("panegone")
        self.coordinator.mark_worker_lost(unconfirmed["id"], "Herdr pane disappeared")
        death = self.state.load()["workers"][unconfirmed["id"]]["death"]
        self.assertEqual(death["kind"], "unreachable")

        _, other_lead, _, dead = self._lead_and_worker("panegonedead")
        corpse = subprocess.Popen([sys.executable, "-c", ""])
        corpse.wait()
        with self.coordinator.store.locked() as data:
            data["workers"][dead["id"]]["pid"] = corpse.pid
        self.coordinator.mark_worker_lost(dead["id"], "Herdr pane disappeared")
        self.assertEqual(self.state.load()["workers"][dead["id"]]["death"]["kind"], "died")

        adapter = HerdrAdapter(self.coordinator, FakeHerdr())
        self._reachable(adapter)
        texts = {t["lead_id"]: t["text"] for t in adapter.wake_leads_for_deaths()}
        self.assertIn(
            "unreachable: its pane is gone and Helm cannot confirm the process; "
            "check before relaunching",
            texts[lead["id"]],
        )
        self.assertNotIn("DIED", texts[lead["id"]])
        self.assertIn("WORKER DIED", texts[other_lead["id"]])
        self.assertIn(f"pid {corpse.pid}", texts[other_lead["id"]])

    def test_a_session_gone_with_no_exit_record_is_not_reported_as_exit_one(self) -> None:
        _, _, _, worker = self._lead_and_worker("norecord")
        corpse = subprocess.Popen([sys.executable, "-c", ""])
        corpse.wait()
        with self.coordinator.store.locked() as data:
            data["workers"][worker["id"]]["pid"] = corpse.pid
        self.coordinator.poll_worker(worker["id"])
        settled = self.state.load()["workers"][worker["id"]]
        self.assertEqual(settled["status"], "failed")
        self.assertIsNone(settled["death"]["exit_code"])
        self.assertIn("no exit record", settled["death"]["detail"])

    def test_a_dead_reviewer_tells_its_lead_to_run_the_review_again(self) -> None:
        from helm.herdr import HerdrAdapter
        from tests.support import FakeHerdr

        project, lead, task, _author = self._lead_and_worker("deadreviewer")
        self.commit_on_task_branch(task, "the change")
        tip = subprocess.run(
            ["git", "-C", task["workspace"], "rev-parse", "HEAD"],
            check=True, text=True, stdout=subprocess.PIPE,
        ).stdout.strip()
        with mock.patch.dict(os.environ, {"HELM_WORKER_ID": lead["id"]}):
            review = self.coordinator.create_task(
                project["id"], "review it", role="reviewer", reviews=task["id"],
                read_only=True, review_tip=tip,
            )
        reviewer = self.coordinator.prepare_external_worker(
            review["id"], [sys.executable, "-c", ""], execution="external"
        )
        self._die(reviewer, code=137)
        told = HerdrAdapter(self.coordinator, FakeHerdr()).wake_leads_for_deaths()
        self.assertEqual([t["lead_id"] for t in told], [lead["id"]])
        self.assertIn(f"helm review {task['id']}", told[0]["text"])
        self.assertIn("reviewer", told[0]["text"])

    def test_no_lead_is_told_about_a_stop_or_by_a_dead_lead_or_across_projects(self) -> None:
        from helm.herdr import HerdrAdapter
        from tests.support import FakeHerdr

        adapter = HerdrAdapter(self.coordinator, FakeHerdr())
        # A deliberate stop is somebody's decision, not a death.
        _, lead, _, stopped = self._lead_and_worker("stoppedworker")
        self.coordinator.stop_worker(stopped["id"], "not needed after all")
        self.assertEqual(adapter.wake_leads_for_deaths(), [])
        self.assertEqual(self.coordinator.inbox_notes(lead["id"]), [])

        # A lead that is itself gone is not messaged; its replacement reads
        # the record.
        _, gone_lead, _, orphan = self._lead_and_worker("deadlead")
        self.coordinator.stop_worker(gone_lead["id"], "replaced")
        self._die(orphan)
        self.assertEqual(adapter.wake_leads_for_deaths(), [])
        self.assertEqual(self.coordinator.inbox_notes(gone_lead["id"]), [])
        skipped = self.state.load()["workers"][orphan["id"]]["death"]["notice"]
        self.assertIsNone(skipped["lead"])

        # Another project's live lead is never told about this one's worker,
        # and neither is a lead that did not start it.
        _, other_lead, _, _ = self._lead_and_worker("otherproject")
        root = self.repo("leadless")
        project = self.coordinator.register_project("Leadless", str(root), project_id="leadless")
        task = self.coordinator.create_task(project["id"], "root's own work")
        rootless = self.coordinator.prepare_external_worker(
            task["id"], [sys.executable, "-c", ""], execution="external"
        )
        self._die(rootless)
        self.assertEqual(adapter.wake_leads_for_deaths(), [])
        self.assertEqual(self.coordinator.inbox_notes(other_lead["id"]), [])
        self.assertEqual(self.coordinator.inbox_notes(lead["id"]), [])

    def test_a_worker_healed_as_dead_tells_its_lead(self) -> None:
        """The watch settles a provably dead worker with a stop; that stop is not a decision."""
        from helm import cli

        project, lead, _, worker = self._lead_and_worker("healedworker")
        with mock.patch.dict(os.environ):
            # No Herdr here: the lead is reached through its inbox.
            os.environ.pop("HERDR_ENV", None)
            line = cli._heal_dead_worker(
                self.coordinator, {"worker_id": worker["id"], "project_id": project["id"]}
            )
        self.assertIn(f"task lead {lead['id']} not reached yet", line or "")
        self.assertEqual(len(self.coordinator.inbox_notes(lead["id"])), 1)
        self.assertEqual(len(self._death_answers(lead["id"])), 1)

    def test_a_retry_does_not_resend_a_notice_a_restarted_runner_already_took(self) -> None:
        """Stranded, then taken by a runner restarted elsewhere: the retry must not send it twice."""
        from helm import cli
        from helm.herdr import HerdrAdapter
        from tests.support import FakeHerdr

        _, lead, _, worker = self._lead_and_worker("takenlater")
        with self.coordinator.store.locked() as data:
            # A turns lead with no runner Helm can start: attempt 1 strands.
            data["workers"][lead["id"]]["execution_mode"] = "turns"
            data["workers"][lead["id"]].pop("runner_command", None)
        self._die(worker)
        adapter = HerdrAdapter(self.coordinator, FakeHerdr())
        first = adapter.wake_leads_for_deaths()
        self.assertEqual(first[0]["state"], "retry")
        self.assertEqual(self.coordinator.queued_turn_count(lead["id"]), 1)

        # The lead's runner comes back by some other road and takes the prompt.
        turns_dir = self.coordinator.turns_dir(lead["id"])
        state: dict = {"turn": 1, "history": []}
        taken = cli._take_turn_prompt(turns_dir, state, turns_dir / "state.json")
        self.assertIn("WORKER DIED", taken)

        second = adapter.wake_leads_for_deaths()
        self.assertEqual(second[0]["state"], "delivered")
        self.assertIn("taken by its runner", second[0]["outcome"])
        self.assertEqual(self.coordinator.queued_turn_count(lead["id"]), 0, "queued a second copy")
        self.assertEqual(len(self._death_answers(lead["id"])), 1)
        self.assertEqual(adapter.wake_leads_for_deaths(), [])

    def test_a_retry_counts_a_note_the_lead_already_read(self) -> None:
        from helm.herdr import HerdrAdapter
        from tests.support import FakeHerdr

        _, lead, _, worker = self._lead_and_worker("readlater")
        self._die(worker)
        adapter = HerdrAdapter(self.coordinator, FakeHerdr())
        self.assertEqual(adapter.wake_leads_for_deaths()[0]["state"], "retry")
        # The lead ran a helm command, which printed its inbox and marked it read.
        self.coordinator.read_inbox(lead["id"])
        sent = self._reachable(adapter)
        second = adapter.wake_leads_for_deaths()
        self.assertEqual(second[0]["state"], "delivered")
        self.assertEqual(sent, [], "re-sent a note the lead had already read")
        self.assertEqual(self.coordinator.inbox_notes(lead["id"]), [])

    def test_a_read_note_is_never_resurrected_under_its_own_id(self) -> None:
        _, lead, _, _ = self._lead_and_worker("noresurrect")
        note = self.coordinator.leave_inbox_note(lead["id"], "first copy", note_id="m-fixed")
        self.coordinator.mark_inbox_read(lead["id"], note)
        again = self.coordinator.leave_inbox_note(lead["id"], "first copy", note_id="m-fixed")
        self.assertEqual(again.parent.name, "read")
        self.assertEqual(self.coordinator.inbox_notes(lead["id"]), [])
