"""Watching a worker's process, reading what it wrote, and ending it.

A mixin over `CoordinatorBase`, split out of `status` -- which had grown to
cover seven of these at once. Moved verbatim; it imports nothing from
`helm.core`.
"""

from __future__ import annotations

import contextlib
import datetime as _dt
import json
import os
import re
import signal
import time
from pathlib import Path
from typing import Any

from ..errors import HelmError, SafetyError
from ..paths import _write_private_text, _private_dir, turn_queue_lock, turns_runner_lock_held
from ..processes import _command_of, _process_parents, _process_tree, _scan_worker_pid
from ..values import _safe_text, new_id, now
from .. import costs


class WorkersMixin:
    def _worker_log_path(self, worker_id: str) -> Path | None:
        data = self.store.load()
        worker = data.get("workers", {}).get(worker_id)
        if worker is None:
            raise HelmError(f"unknown worker: {worker_id}")
        path = Path(worker["log_file"]) if worker.get("log_file") else None
        return path if path is not None and path.exists() else None

    def worker_output_mark(self, worker_id: str) -> int:
        """Byte length of a worker's raw output log right now.

        A mark taken before something is asked of the worker, and handed back
        as ``since``, is how a reader tells this round's output from the last
        one's -- the log carries no timestamps to do it with.
        """
        path = self._worker_log_path(worker_id)
        if path is None:
            return 0
        with contextlib.suppress(OSError):
            return path.stat().st_size
        return 0

    def worker_output(self, worker_id: str, lines: int = 40, *, since: int = 0) -> list[str]:
        """Decoded tail of a worker's terminal output.

        A worker's log is a raw PTY capture full of escape sequences, so
        reading it needs stripping every time. Doing that by hand at each
        check is repeated work and repeated tokens; it belongs here once.

        ``since`` is a byte offset from ``worker_output_mark``. Starting
        mid-escape is safe: stripping and replacement decoding both tolerate a
        truncated head, and the cost of a mangled first line is far smaller
        than reading a previous round's output as if it were this one's.
        """
        path = self._worker_log_path(worker_id)
        if path is None:
            return []
        raw = path.read_bytes()
        if since > 0:
            raw = raw[min(since, len(raw)):]
        text = raw.decode("utf-8", "replace")
        # A CSI sequence may carry intermediate bytes before its final letter
        # -- `ESC [ 0 SP q` sets the cursor shape, and agent CLIs emit it
        # constantly. Omitting the space class left "[0 q" littered through
        # every decoded line, which is ugly in `helm tail` and worse in a
        # recovered review verdict, where the litter gets recorded as if the
        # reviewer had written it.
        clean = re.sub(
            r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*\x07|\x1b[@-Z\\-_]"
            r"|[\x00-\x08\x0b\x0c\x0e-\x1f]",
            "",
            text,
        )
        kept = [line.rstrip() for line in clean.splitlines() if line.strip()]
        return kept[-max(1, lines):]

    #: Where the coordinator's messages to a worker land. Files, because a
    #: file is the same message whatever the worker's UI is doing: an agent
    #: reads it when it next acts, and reading it is an act Helm can see.
    INBOX_DIRNAME = "inbox"
    INBOX_READ_DIRNAME = "read"

    def _inbox_dir(self, worker_id: str) -> Path:
        return self.store.directory / "workers" / worker_id / self.INBOX_DIRNAME

    def turns_dir(self, worker_id: str) -> Path:
        return self.store.directory / "workers" / worker_id / "turns"

    def deliver_turn(self, worker_id: str, text: str, *, kind: str = "note") -> Path:
        """Queue the next turn's prompt for a turns worker. The runner picks it up.

        The inbox note is left too, so the record of what was said is the
        same whichever way the worker runs; the queue is what starts the
        turn. Several messages arriving between turns are delivered
        together, in order, as one prompt.

        Written under the same lock the runner holds while it consumes the
        queue: appended unlocked, a prompt written between the runner's read
        and its unlink was deleted unread.
        """
        self.queue_turn_prompt(worker_id, text, kind=kind)
        return self.turns_dir(worker_id) / "next.json"

    def queue_turn_prompt(self, worker_id: str, text: str, *, kind: str = "note") -> str:
        """`deliver_turn`, returning the id of the entry it queued.

        The id is what lets a caller say afterwards whether the runner took
        this prompt, rather than assuming it from having written it.
        """
        directory = self.turns_dir(worker_id)
        _private_dir(directory.parent)
        directory.mkdir(parents=True, exist_ok=True)
        os.chmod(directory, 0o700)
        path = directory / "next.json"
        entry_id = new_id("q")
        with turn_queue_lock(directory):
            queued: list[dict[str, Any]] = []
            with contextlib.suppress(OSError, ValueError):
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, list):
                    queued = loaded
            queued.append({"id": entry_id, "text": _safe_text(text), "kind": kind, "at": now()})
            _write_private_text(path, json.dumps(queued) + "\n")
        return entry_id

    def turn_entry_queued(self, worker_id: str, entry_id: str) -> bool:
        """Whether a prompt `deliver_turn` queued is still waiting in the queue.

        False once the runner has taken it -- which it does in the same locked
        step that records it as the prompt of the turn it is starting.
        """
        directory = self.turns_dir(worker_id)
        path = directory / "next.json"
        if not path.exists():
            return False
        with turn_queue_lock(directory):
            with contextlib.suppress(OSError, ValueError):
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, list):
                    return any(
                        isinstance(entry, dict) and entry.get("id") == entry_id
                        for entry in loaded
                    )
        return False

    def queued_turn_queued_at(self, worker_id: str) -> float:
        """When the waiting prompt was queued, as an epoch float, or 0.

        The reference point for "has anything happened since?". Without it the
        only question available is "how long has it been quiet", which cannot
        tell a runner starting a turn from one that will never start it.
        """
        path = self.turns_dir(worker_id) / "next.json"
        with contextlib.suppress(OSError):
            return path.stat().st_mtime
        return 0.0

    def queued_turn_age(self, worker_id: str) -> float:
        """How long the waiting prompt has been waiting, in seconds, or 0."""
        queued_at = self.queued_turn_queued_at(worker_id)
        return max(0.0, time.time() - queued_at) if queued_at else 0.0

    def worker_output_touched_at(self, worker_id: str) -> float:
        """When this worker's output log was last written, as an epoch float.

        The one cheap, direct observation of "is it doing anything right now".
        Elapsed silence cannot tell a session reading a long brief from one
        that never started; a log still growing settles it.
        """
        with contextlib.suppress(HelmError, OSError):
            path = self._worker_log_path(worker_id)
            if path is not None:
                return path.stat().st_mtime
        return 0.0

    def queued_turn_count(self, worker_id: str) -> int:
        """How many prompts are waiting to open this worker's next turn.

        Zero and "waiting for its next prompt" are the same sentence; nonzero
        and no turn started is a runner that is not picking them up, which is
        a fault. Told apart by reading the queue rather than by how long the
        worker has been quiet, because both look identically quiet.
        """
        path = self.turns_dir(worker_id) / "next.json"
        with contextlib.suppress(OSError, ValueError):
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, list):
                return len(loaded)
        return 0

    def stop_turns(self, worker_id: str) -> None:
        """Tell a turns runner to exit once its current turn ends."""
        directory = self.turns_dir(worker_id)
        with contextlib.suppress(OSError):
            directory.mkdir(parents=True, exist_ok=True)
            _write_private_text(directory / "stop", now() + "\n")

    #: How long a turns runner gets to close the turn in progress once told to
    #: stop, before it is signalled. The agent's last words and the turn record
    #: are worth a short wait; the first trial killed both runners mid-turn
    #: the instant they had reported, and lost every turn record.
    TURN_STOP_GRACE_SECONDS = 30.0

    def _runner_pid(self, worker: dict[str, Any]) -> int | None:
        pid = worker.get("pid")
        if not pid:
            with contextlib.suppress(OSError, ValueError):
                pid = int((self.turns_dir(worker["id"]) / "runner.pid").read_text().strip())
                worker["pid"] = pid
        return pid or None

    def inside_own_turn(self, worker: dict[str, Any]) -> bool:
        """Is this command running inside the turn of the runner it is about?

        A worker reports by running a Helm command in its own session, so the
        command that completes a task is a descendant of that task's runner.
        Every agent Helm starts inherits its worker id in the environment, and
        the runner's pid sits in this process's ancestry; either says so.
        """
        if worker.get("execution_mode") != "turns":
            return False
        if os.environ.get("HELM_WORKER_ID", "").strip() == worker.get("id"):
            return True
        pid = self._runner_pid(worker)
        return bool(pid) and pid in _process_parents(os.getpid())

    def _let_turns_finish(self, worker: dict[str, Any]) -> None:
        """Ask a turns runner to stop after its current turn, and wait for it.

        Not from inside that turn. A foreman's own `report result` releases
        its tab, and waiting here for the runner to exit is waiting for the
        turn this command is part of: the wait ran out its whole grace and the
        pane closed on a turn still writing its record. From inside, the stop
        is left for the runner to find between turns and the call returns.
        """
        if worker.get("execution_mode") != "turns":
            return
        self.stop_turns(worker["id"])
        if self.inside_own_turn(worker):
            return
        # Recorded for the caller, which signals this pid if the grace runs
        # out; the wait itself asks the runner's lock, which a pid cannot
        # answer reliably once its runner is gone.
        pid = self._runner_pid(worker)
        turns_dir = self.turns_dir(worker["id"])
        deadline = time.monotonic() + self.TURN_STOP_GRACE_SECONDS
        while time.monotonic() < deadline:
            held = turns_runner_lock_held(turns_dir)
            alive = held if held is not None else bool(pid) and self._pid_alive(pid)
            if not alive:
                break
            time.sleep(0.2)

    def turn_state(self, worker_id: str) -> dict[str, Any]:
        path = self.turns_dir(worker_id) / "state.json"
        with contextlib.suppress(OSError, ValueError):
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                return loaded
        return {}

    def leave_inbox_note(
        self, worker_id: str, text: str, *, note_id: str | None = None
    ) -> Path:
        """Write a message where the worker will find it whenever it next acts.

        The pane used to be the message: text typed into the agent's session,
        preceded by an Escape so the paste would not be read as an interrupt.
        The Escape *was* the interrupt -- it cancelled whatever tool call the
        agent was inside -- and a keystroke's meaning depends on UI state Helm
        can only guess at. So the note is written first and always, and the
        pane is at most a pointer to it.
        """
        data = self.store.load()
        if worker_id not in data.get("workers", {}):
            raise HelmError(f"unknown worker {worker_id}")
        inbox = self._inbox_dir(worker_id)
        inbox.mkdir(parents=True, exist_ok=True)
        os.chmod(inbox, 0o700)
        note = inbox / f"{note_id or new_id('m')}.md"
        if note_id:
            # A note already read stays read. Rewriting it under the same id
            # put a message the worker had acted on back in front of it.
            already = inbox / self.INBOX_READ_DIRNAME / note.name
            if already.exists():
                return already
        _write_private_text(note, text.rstrip("\n") + "\n")
        return note

    def inbox_notes(
        self, worker_id: str, *, unread_only: bool = True
    ) -> list[dict[str, Any]]:
        """The worker's notes, oldest first; unread ones by default."""
        inbox = self._inbox_dir(worker_id)
        sources = [(inbox, False)]
        if not unread_only:
            sources.append((inbox / self.INBOX_READ_DIRNAME, True))
        notes: list[dict[str, Any]] = []
        for directory, read in sources:
            if not directory.is_dir():
                continue
            for path in directory.glob("*.md"):
                try:
                    stamp = path.stat().st_mtime
                    text = path.read_text(encoding="utf-8")
                except OSError:
                    continue
                notes.append({
                    "id": path.stem,
                    "path": str(path),
                    "created_at": _dt.datetime.fromtimestamp(
                        stamp, _dt.timezone.utc
                    ).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "age_seconds": max(0.0, time.time() - stamp),
                    "read": read,
                    "text": text,
                })
        notes.sort(key=lambda note: (note["created_at"], note["id"]))
        return notes

    def mark_inbox_read(self, worker_id: str, note_path: str | Path) -> bool:
        """Move one note under read/; True when it was unread until now."""
        source = Path(note_path)
        read_dir = self._inbox_dir(worker_id) / self.INBOX_READ_DIRNAME
        if source.parent != read_dir.parent or not source.is_file():
            return False
        try:
            read_dir.mkdir(parents=True, exist_ok=True)
            os.chmod(read_dir, 0o700)
            os.replace(source, read_dir / source.name)
        except OSError:
            return False
        return True

    INBOX_WATCH_MARKER = ".watch"

    def inbox_watch_live(self, worker_id: str, *, fresh_seconds: float = 90.0) -> bool:
        """Whether a watch loop on this inbox has called in recently.

        Evidence, not configuration: the marker is touched by `worker inbox
        --changes` running under the worker's own identity, so it is only ever
        true of a loop that is demonstrably running. A session that never
        armed one, or whose watch died with it, reads as unwatched and gets
        the pane wake instead.
        """
        marker = self._inbox_dir(worker_id) / self.INBOX_WATCH_MARKER
        try:
            return (time.time() - marker.stat().st_mtime) <= fresh_seconds
        except OSError:
            return False

    def read_inbox(self, worker_id: str, *, watch: bool = False) -> list[dict[str, Any]]:
        """Return the unread notes and mark them read.

        Reading is the worker's own act -- this runs under its identity from
        its own session -- so "read" is a fact here, where "delivered" used to
        be inferred from the pane's output growing after an Enter. A watch
        loop says so, and that touch is what `inbox_watch_live` reads.
        """
        if watch:
            with contextlib.suppress(OSError):
                inbox = self._inbox_dir(worker_id)
                inbox.mkdir(parents=True, exist_ok=True)
                os.chmod(inbox, 0o700)
                (inbox / self.INBOX_WATCH_MARKER).touch()
        notes = self.inbox_notes(worker_id)
        for note in notes:
            if self.mark_inbox_read(worker_id, note["path"]):
                note["read"] = True
                note["path"] = str(
                    self._inbox_dir(worker_id) / self.INBOX_READ_DIRNAME
                    / Path(note["path"]).name
                )
        return notes

    def wait_inbox(self, worker_id: str, timeout: float) -> list[dict[str, Any]]:
        """Block until a note arrives or the timeout passes; marks what it returns read."""
        deadline = time.monotonic() + max(0.0, float(timeout))
        while True:
            notes = self.read_inbox(worker_id)
            if notes or time.monotonic() >= deadline:
                return notes
            time.sleep(min(0.5, max(0.05, deadline - time.monotonic())))

    def oldest_unread_inbox_age(self, worker_id: str) -> float | None:
        """Seconds the oldest unread note has waited, or None when nothing waits."""
        notes = self.inbox_notes(worker_id)
        return max(note["age_seconds"] for note in notes) if notes else None

    def note_agent_session(self, worker_id: str, session_id: str) -> bool:
        """Record the runtime's own session id for a worker, once.

        Herdr learns it from the runtime's hook; it is what names the
        transcript `task_usage` reads. Recorded the first time it is seen,
        because a pane is released the moment a clean result lands and the
        id goes with it.
        """
        if not session_id:
            return False
        with self.store.locked() as data:
            worker = data.get("workers", {}).get(worker_id)
            if worker is None or worker.get("agent_session_id"):
                return False
            worker["agent_session_id"] = session_id
        return True

    def task_usage(self, task_id: str, *, with_reviews: bool = True) -> dict[str, Any]:
        """What a task's sessions consumed, from the runtimes' own transcripts.

        Every worker that ran the task, and by default every reviewer task
        that judged it, because a review is part of what the change cost.
        The foreman is not included: it spans tasks, and attributing its
        turns to one of them would be a guess.
        """
        data = self.store.load()
        if task_id not in data.get("tasks", {}):
            return self._archived_task_usage(task_id, with_reviews=with_reviews)
        task_ids = [task_id]
        if with_reviews:
            task_ids.extend(
                candidate_id
                for candidate_id, candidate in data.get("tasks", {}).items()
                if candidate.get("role") == "reviewer" and candidate.get("reviews") == task_id
            )
        workers = [
            worker for worker in data.get("workers", {}).values()
            if worker.get("task_id") in task_ids
        ]
        workers.sort(key=lambda worker: str(worker.get("started_at") or ""))
        entries = [costs.worker_usage(worker) for worker in workers]
        for entry, worker in zip(entries, workers):
            entry["task_id"] = worker.get("task_id")
            entry["role"] = (data["tasks"].get(worker.get("task_id")) or {}).get("role")
        self._price_usage_entries(entries)
        return {"task_id": task_id, "workers": entries, "total": costs.sum_usage(entries)}

    def _price_usage_entries(self, entries: list[dict[str, Any]]) -> None:
        """Fill in dollars from `model.prices` where the runtime reported none."""
        price_for = self.preferences().price_for
        for entry in entries:
            if isinstance(entry.get("cost_usd"), (int, float)):
                continue
            priced = costs.price_usage(entry.get("by_model") or {}, price_for)
            entry["cost_usd"] = priced["cost_usd"]
            entry["cost_source"] = "priced" if priced["cost_usd"] is not None else None
            entry["unpriced_models"] = priced["unpriced"]

    def _archived_task_usage(self, task_id: str, *, with_reviews: bool) -> dict[str, Any]:
        """`task_usage` for a task that has left the live document."""
        record = self.archived_task(task_id)
        if record is None:
            raise HelmError(f"unknown task {task_id}")
        records = [record]
        if with_reviews:
            for reviewer_id in record.get("reviewer_task_ids", []):
                reviewer = self.archived_task(reviewer_id)
                if reviewer is not None:
                    records.append(reviewer)
        workers = [
            worker for entry in records for worker in entry.get("workers", {}).values()
        ]
        workers.sort(key=lambda worker: str(worker.get("started_at") or ""))
        entries = [costs.worker_usage(worker) for worker in workers]
        roles = {entry["task"]["id"]: entry["task"].get("role") for entry in records}
        for entry, worker in zip(entries, workers):
            entry["task_id"] = worker.get("task_id")
            entry["role"] = roles.get(worker.get("task_id"))
        self._price_usage_entries(entries)
        return {"task_id": task_id, "workers": entries, "total": costs.sum_usage(entries), "archived": True}

    def nudge_worker(self, worker_id: str, text: str = "") -> dict[str, Any]:
        """Ask a silent worker for a status push and record that we asked.

        One nudge, recorded: a second round of silence is a fault to report to
        a human, not something to keep poking at.
        """
        message = text or (
            "Helm sees no progress from you. Push a status message now with the "
            "reporting command in your context document, and a question or blocker "
            "if something is stopping you."
        )
        with self.store.locked() as data:
            worker = data["workers"].get(worker_id)
            if worker is None:
                raise HelmError(f"unknown worker: {worker_id}")
            worker["nudged_at"] = now()
        return {"worker_id": worker_id, "text": message}

    def reconcile_worker(self, worker_id: str, evidence: str) -> dict[str, Any]:
        """Set a live-but-recorded-dead worker's record back to running.

        The record and the session can disagree: a liveness probe that cannot
        see inside a pane marks the worker failed while the agent in it keeps
        working, proposes gates, and posts blockers. Every downstream guard
        then believes the record -- `task continue` refuses for want of a
        live foreman, gate decisions report undeliverable, and a coordinator
        acting on the record stops a healthy driver. One mislabelled row
        cascaded into a day of replacements before this command existed.

        Root-only, and it demands written evidence of life -- a message the
        worker posted after the row said failed, a pid, a pane -- because the
        opposite mistake (reviving a genuinely dead worker) recreates the very
        divergence being repaired. The evidence lands in the task's record, so
        a reconciliation is auditable the way a stop is.
        """
        self.authority("reconciling a worker record to running")
        evidence = _safe_text(evidence).strip()
        if not evidence:
            raise HelmError(
                "reconcile requires --evidence: what shows this session is "
                "alive despite the record (a message it posted after the row "
                "said failed, a live pid, a pane)"
            )
        with self.store.locked() as data:
            worker = (data.get("workers") or {}).get(worker_id)
            if worker is None:
                raise HelmError(f"unknown worker: {worker_id}")
            if worker.get("status") == "running":
                raise HelmError(f"worker {worker_id} is already recorded running")
            task = self._task(data, worker["task_id"])
            was_worker, was_task = worker.get("status"), task.get("status")
            worker["status"] = "running"
            for stale in ("exit_code", "stopped_at", "stop_reason"):
                worker.pop(stale, None)
            if task.get("status") in {"failed", "blocked"}:
                task["status"] = "running"
            project = self._project(data, task["project_id"])
            self._message(
                data, project, task, worker, "status",
                f"Commander reconciled worker {worker_id} from {was_worker} to "
                f"running (task {was_task} -> {task['status']}). Evidence: {evidence}",
                {"reconciled_from": was_worker},
            )
        return {"worker": worker_id, "was": was_worker, "task": task["id"]}

    def stop_worker(
        self, worker_id: str, reason: str = "", *, grace: float | None = None
    ) -> dict[str, Any]:
        """Stop a running worker and settle its task.

        Abandoning a task could not be expressed. Helm rightly refuses to tear
        down a project's space while a worker runs, and then offered no way to
        make one stop: the only exits were a worker finishing on its own, or a
        human killing a pane by hand -- which leaves the record saying
        `running` forever, with no command able to correct it. Anything keyed
        on a live worker is then wrong permanently, and a project whose
        foreman was killed that way could never be given another one.

        The record is settled whether or not the process could be signalled,
        because a stop nobody can record is the failure this fixes. The log
        and the worktree are left alone: they are the evidence for why the
        task was abandoned, and `helm task cleanup` removes them deliberately.
        """
        data = self.store.load()
        worker = data.get("workers", {}).get(worker_id)
        if worker is None:
            raise HelmError(f"unknown worker: {worker_id}")
        # Idempotent on purpose: stopping something already stopped is what a
        # person does when they are unsure whether the first one took.
        #
        # It still reconciles the exit record first. A worker that settled on
        # its own -- an agent that pushed a result and exited, or a pane a
        # human closed -- leaves `status` terminal and no exit record, and
        # `_session_still_live` reads an `external` worker with no exit record
        # as live forever. That made `helm task cleanup` permanently
        # impossible for exactly the workers most likely to need it, and
        # returning early here was the reason the documented repair ("end it
        # with helm worker stop") did nothing. Only reconcile when the process
        # is demonstrably gone, so this never papers over a live session.
        if worker.get("status") != "running":
            signalled = False
            self._let_turns_finish(worker)
            if self._pid_alive(worker.get("pid")):
                # A settled worker whose session is still open: it pushed its
                # result and kept its pane. A stop is the request to end that
                # session, so end it. This used to leave a live process alone
                # and write nothing; the adapter closed the pane a moment
                # later, which took the process with it unrecorded, and the
                # cleanup that followed refused the task with the very command
                # that had just been run.
                signalled = self._terminate_process(worker, grace=grace)
            if not self._pid_alive(worker.get("pid")):
                self._record_worker_exit(worker, stopped=True, signalled=signalled)
            worker["signalled"] = signalled
            return worker
        detail = _safe_text(reason).strip() or "stopped by the coordinator"
        # A stop is somebody's decision, not a death: whoever asked for it
        # knows already, so the settlement it leads to wakes no lead.
        with self.store.locked() as live:
            current = live.get("workers", {}).get(worker_id)
            if current is not None and not current.get("stop_requested_at"):
                current["stop_requested_at"] = now()
        self._let_turns_finish(worker)
        # A provider-launched worker never had its pid recorded, so this used
        # to signal nothing and "stopped" meant only that the record changed --
        # the agent kept running, invisible, and had to be killed by hand. Look
        # for it now, so a stop that says it stopped something did.
        if not worker.get("pid"):
            with contextlib.suppress(HelmError, SafetyError, OSError):
                self.adopt_worker_pid(worker_id)
            worker = self.store.load().get("workers", {}).get(worker_id, worker)
        if worker.get("execution_mode") == "turns":
            # The runner was asked to stop after its turn and given time to.
            # If it did, its own exit record is the truth: settle from it
            # rather than overwriting it with a "lost" verdict.
            exit_file = Path(worker.get("exit_file") or "")
            if exit_file.is_file() and not self._pid_alive(worker.get("pid")):
                with contextlib.suppress(OSError, ValueError):
                    recorded = json.loads(exit_file.read_text(encoding="utf-8"))
                    if isinstance(recorded, dict) and not recorded.get("stopped"):
                        settled = self.poll_worker(worker_id)
                        settled["signalled"] = False
                        return settled
        signalled = self._terminate_process(worker, grace=grace)
        # Record the exit here, which is what `_session_still_live` reads
        # before `helm task cleanup` will touch a worktree. Its docstring
        # already said stopping "records the exit this looks for" -- it did
        # not, and the omission deadlocked cleanup: a Herdr-launched worker is
        # `external`, so with no exit record it counts as live forever and its
        # worktree could never be removed. Worktrees accumulated with no
        # supported way to shed them.
        #
        # A stop is the deliberate statement that this session is over, which
        # is exactly the fact the gate needs, so it is the honest place to
        # write it. The record says how it ended, so an exit Helm asserted is
        # never mistaken for one the runner observed.
        self._record_worker_exit(worker, stopped=True, signalled=signalled)
        stopped = self.mark_worker_lost(worker_id, detail, kind="stopped")
        stopped["signalled"] = signalled
        return stopped

    @staticmethod
    def _record_worker_exit(
        worker: dict[str, Any], *, stopped: bool, signalled: bool
    ) -> None:
        """Write the exit record `_session_still_live` reads before cleanup.

        Never overwrites one the runner wrote: a real exit carries the
        process's own returncode, and an exit Helm asserted must not be
        mistaken for one it observed. `stopped` marks the difference.
        """
        exit_file = worker.get("exit_file")
        if not exit_file:
            return
        path = Path(exit_file)
        if path.exists():
            return
        with contextlib.suppress(OSError):
            _write_private_text(
                path,
                json.dumps(
                    {"returncode": None, "stopped": stopped, "signalled": signalled}
                )
                + "\n",
            )

    def _terminate_process(self, worker: dict[str, Any], *, grace: float | None = None) -> bool:
        """End a worker's process and everything it started: ask, then insist.

        False when there was nothing to end. A worker hosted in a Herdr pane
        has no pid Helm owns; closing its tab is the adapter's job, and this
        reporting False is how the caller knows the record was settled
        without a process being touched.

        Signalling the runner alone is what let a stopped agent finish its
        work and push a result: the runner died on SIGTERM without passing it
        on, init adopted the agent, and the stop was recorded over a session
        that carried on. So the whole tree `_process_tree` names is asked,
        then killed, and this raises rather than return while any of it
        still runs, because the caller writes "stopped" next.

        A live pid whose command does not carry this worker's state path is
        not this worker's any more: the OS handed a settled worker's number
        to something else, and walking its tree would kill a stranger's.
        """
        pid = worker.get("pid")
        if not isinstance(pid, int) or pid <= 1:
            return False
        command = _command_of(pid)
        if command is not None and str(self.store.directory / "workers" / worker["id"]) not in command:
            return False
        seen: frozenset[int] = frozenset()

        def still_running() -> set[int]:
            nonlocal seen
            tree = _process_tree(pid, seen)
            if tree is None:
                return set() if self._reaped(pid) else {pid}
            members, running = tree
            seen = frozenset(members)
            return running

        def send(sig: int, pids: set[int]) -> None:
            for member in pids:
                with contextlib.suppress(OSError):
                    os.kill(member, sig)

        alive = still_running()
        if not alive:
            return False
        send(signal.SIGTERM, alive)
        deadline = time.monotonic() + (
            self.STOP_GRACE_SECONDS if grace is None else max(0.0, grace)
        )
        while alive and time.monotonic() < deadline:
            time.sleep(0.1)
            alive = still_running()
        deadline = time.monotonic() + 2.0
        while alive and time.monotonic() < deadline:
            send(signal.SIGKILL, alive)
            time.sleep(0.05)
            alive = still_running()
        if alive:
            raise HelmError(
                f"could not stop pid(s) {sorted(alive)} started for pid {pid}; "
                "they survived SIGKILL, so the stop is not recorded."
            )
        return True

    @staticmethod
    def _process_alive(pid: Any) -> bool:
        """Whether a pid Helm recorded still names a live process.

        Unknown means alive: a worker Helm cannot check is not evidence that
        it died, and calling a working agent dead is the more expensive
        mistake of the two.
        """
        if not isinstance(pid, int) or pid <= 0:
            return True
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except OSError:
            return True
        return True

    @staticmethod
    def _reaped(pid: int) -> bool:
        """Whether the process is gone, reaping it first if it is ours.

        A terminated child that nobody has waited on is a zombie, and a
        zombie still answers signal 0 -- so a liveness check alone would wait
        out the whole grace period and then SIGKILL something already dead.
        """
        with contextlib.suppress(ChildProcessError, OSError):
            reaped, _ = os.waitpid(pid, os.WNOHANG)
            if reaped == pid:
                return True
        try:
            os.kill(pid, 0)
        except OSError:
            return True
        return False

    def adopt_worker_pid(self, worker_id: str) -> int | None:
        """Record the pid of a worker Helm launched through a provider.

        Helm forks a process worker and keeps its pid; a provider-launched one
        runs inside a pane Helm never owns, so its record kept `pid: None` and
        `_pid_alive` answered "dead" for it forever. That left the provider's
        view of the *pane* as the only liveness signal, and a pane is not a
        process -- see `_scan_worker_pid` for what that cost.

        Best-effort and idempotent: a pid already on the record is kept, and a
        failed scan leaves the record untouched rather than writing a guess.
        The pid is an extra witness, never a replacement for the provider's.
        """
        with self.store.locked() as data:
            worker = data.get("workers", {}).get(worker_id)
            if worker is None or worker.get("pid"):
                return worker.get("pid") if worker else None
            pid = _scan_worker_pid(worker_id, self.store.directory)
            if pid is None:
                return None
            worker["pid"] = pid
            self.store.save(data)
            return pid

    def mark_worker_orphaned(self, worker_id: str) -> dict[str, Any]:
        """Record that a worker's surface is gone while its process is not.

        Deliberately not a terminal state. The agent is still running and may
        still finish and report, so failing the task here would discard work
        that is happening -- and `lost` also abandons the task's open hold,
        which is exactly wrong for a session that can still spend it.

        What it does is make the split visible. Before this, a closed pane was
        recorded as `lost` and the surviving agent became unreachable: `worker
        answer` refused it as gone and `worker stop` had nothing to stop, so it
        could only be killed by hand. Naming the state is what lets those two
        commands act on it, and what tells the commander the difference between
        "this ended" and "this is running where nobody can see it".
        """
        with self.store.locked() as data:
            worker = data["workers"].get(worker_id)
            if worker is None:
                raise HelmError(f"unknown worker: {worker_id}")
            if worker.get("status") != "running" or worker.get("orphaned_at"):
                return worker
            worker["orphaned_at"] = now()
            task = self._task(data, worker["task_id"])
            project = self._project(data, worker["project_id"])
            self._message(
                data,
                project,
                task,
                worker,
                "status",
                (
                    f"Worker {worker_id} lost its pane but its process (pid "
                    f"{worker.get('pid')}) is still running. The task is NOT failed "
                    "and the agent may still report. It has no visible surface: read "
                    f"{worker.get('log_file')} to see what it is doing, or "
                    f"`helm worker stop {worker_id}` to end it."
                ),
                {"status": "running", "orphaned": True},
            )
            self.store.save(data)
            return worker

    #: Task states that describe the work, not the session doing it. Ending a
    #: session -- stopped on purpose or lost with its pane -- leaves them alone.
    _STATUS_A_SESSION_CANNOT_END = frozenset({"pr-open", "approval-needed", "approved"})

    def mark_worker_lost(
        self, worker_id: str, detail: str, *, kind: str = "lost"
    ) -> dict[str, Any]:
        """Durably fail an external assignment whose provider disappeared."""
        with self.store.locked() as data:
            worker = data["workers"].get(worker_id)
            if worker is None:
                raise HelmError(f"unknown worker: {worker_id}")
            if worker.get("status") != "running":
                return worker
            task = self._task(data, worker["task_id"])
            project = self._project(data, worker["project_id"])
            with contextlib.suppress(OSError, SafetyError):
                _write_private_text(
                    Path(worker["exit_file"]),
                    json.dumps({"returncode": 1, "error": _safe_text(detail)}) + "\n",
                )
            worker["status"] = "failed"
            worker["exit_code"] = 1
            worker["ended_at"] = now()
            # The worker is settled either way; the task is not always its to
            # fail. A PR, an approval request or an approved branch is a fact
            # about the work, and writing `failed` over it is what let the
            # sweep read a live PR as stale failed residue and delete its
            # branch. An open hold stays open too: `helm approval repair` is
            # the commander's way out of a hold whose session is gone, and it
            # abandons it on the record rather than as a side effect here.
            if task.get("status") not in self._STATUS_A_SESSION_CANNOT_END:
                task["status"] = "failed"
                self._abandon_open_hold(
                    data, project, task, f"its session is gone: {detail}"
                )
            # A task abandoned on purpose and a task whose provider vanished
            # are both failures, and the record should not pretend otherwise
            # -- but it should say which one happened, because only one of
            # them is somebody's decision.
            headline = (
                f"Worker stopped: {detail}"
                if kind == "stopped"
                else f"External worker lost: {detail}"
            )
            self._message(data, project, task, worker, "failure", headline, {"stop_kind": kind})
            if kind == "lost":
                # A pane that is gone is not a process that is gone. Only a
                # recorded pid that is dead proves a death; without one this
                # is the historic false death, and the lead is told it cannot
                # be confirmed rather than told to relaunch over a live agent.
                pid = worker.get("pid")
                if pid and not self._pid_alive(pid):
                    self._note_worker_death(
                        worker, f"its session disappeared and its process (pid {pid}) is gone"
                    )
                else:
                    self._note_worker_death(
                        worker,
                        "its pane is gone and Helm cannot confirm the process; "
                        "check before relaunching",
                        kind="unreachable",
                    )
            return worker

    @staticmethod
    def _note_worker_death(
        worker: dict[str, Any],
        detail: str,
        exit_code: int | None = None,
        *,
        kind: str = "died",
    ) -> None:
        """Mark a settlement as a death the worker's lead has to hear about. Under lock.

        A worker that dies reports nothing, and its lead -- between turns,
        waiting for that report -- was never told: it sat idle until a human
        noticed, two and a half hours once. The mark is what
        `claim_death_notices` turns into one message. A deliberate stop is not
        a death; whoever stopped it already knows. `kind` is `died` when the
        process is known to be gone and `unreachable` when only its surface
        is, which the message says in so many words.
        """
        if worker.get("death") or worker.get("stop_requested_at"):
            return
        worker["death"] = {
            "at": now(),
            "kind": kind,
            "detail": _safe_text(detail)[:400],
            "exit_code": exit_code,
        }

    def record_worker_death(self, worker_id: str, detail: str) -> None:
        """Mark a settled worker as dead even though a stop settled it.

        For the watch's healing, which settles a provably dead worker by
        stopping it: the stop is bookkeeping there, not anybody's decision,
        and the lead that started the worker still has to be told.
        """
        with self.store.locked() as data:
            worker = data.get("workers", {}).get(worker_id)
            if worker is None or worker.get("status") == "running" or worker.get("death"):
                return
            worker["death"] = {
                "at": now(), "kind": "died", "detail": _safe_text(detail)[:400], "exit_code": None,
            }

    #: How many passes try to reach a lead about one death before Helm stops
    #: trying and says so in `pending` instead.
    DEATH_NOTICE_ATTEMPTS = 5
    #: A claim older than this was taken by a pass that never finished it --
    #: killed mid-delivery -- and the next pass may take it over.
    DEATH_NOTICE_CLAIM_SECONDS = 120.0

    def claim_death_notices(self, worker_id: str | None = None) -> list[dict[str, Any]]:
        """Claim the message each newly dead worker owes the lead that started it.

        Under the state lock, so concurrent passes -- a watch, `pending`, the
        watchdog -- never deliver the same attempt twice. The first claim
        records the message on the lead as an answer before anything is
        delivered, so the lead's inbox and the record say the same thing
        whatever delivery then manages; a retry reuses that record. A delivery
        that reaches nobody is retried by the next pass, up to
        `DEATH_NOTICE_ATTEMPTS`, and then left as an `undelivered` notice that
        `pending` names. Only the lead that started the work is told: never a
        guessed lead, never another project's, never a lead that is itself
        gone (the replacement Helm appoints reads the record), and never
        anybody about a lead's own death, which healing handles by replacing
        it.
        """
        claimed: list[dict[str, Any]] = []
        moment = _dt.datetime.now(_dt.timezone.utc).timestamp()

        def claim_live(death: dict[str, Any]) -> bool:
            claim = death.get("claim")
            if not isinstance(claim, dict):
                return False
            return moment - float(claim.get("epoch") or 0) < self.DEATH_NOTICE_CLAIM_SECONDS

        def owed(worker: dict[str, Any] | None) -> bool:
            death = (worker or {}).get("death")
            return (
                isinstance(death, dict) and not death.get("notice")
                and not claim_live(death)
                and (worker or {}).get("status") != "running"
            )

        # Looked for first without the lock: this runs on every `pending`, and
        # taking the lock re-reads the whole state document to find nothing.
        seen = self.store.load().get("workers", {})
        if worker_id is not None:
            if not owed(seen.get(worker_id)):
                return claimed
        elif not any(owed(worker) for worker in seen.values()):
            return claimed
        with self.store.locked() as data:
            workers = data.get("workers", {})
            candidates = (
                [workers.get(worker_id)] if worker_id is not None else list(workers.values())
            )
            for worker in candidates:
                if not owed(worker):
                    continue
                death = worker["death"]
                task = data.get("tasks", {}).get(worker.get("task_id")) or {}
                role = task.get("role") or "worker"
                if death.get("lead"):
                    # A retry: the lead was named on the first claim and the
                    # message is already on its record. It must still be live.
                    lead_record = workers.get(death["lead"]) or {}
                    if lead_record.get("status") != "running":
                        death["notice"] = {
                            "at": now(), "lead": None,
                            "skipped": "its task lead was gone before it could be told",
                        }
                        continue
                else:
                    lead, how = (None, "none")
                    if role != "foreman" and task:
                        lead, how = self.driver_resolution(str(task["id"]), data=data)
                    lead_record = workers.get((lead or {}).get("id") or "") or {}
                    if (
                        role == "foreman"
                        or lead is None
                        or how in {"project", "none"}
                        or lead_record.get("id") == worker.get("id")
                        or lead_record.get("status") != "running"
                        or lead_record.get("project_id") != worker.get("project_id")
                    ):
                        death["notice"] = {
                            "at": now(),
                            "lead": None,
                            "skipped": (
                                "a task lead's death is handled by replacing it"
                                if role == "foreman"
                                else "no live task lead started this work"
                            ),
                        }
                        continue
                    death["lead"] = lead_record["id"]
                    death["text"] = self._death_notice_text(worker, task, role, death)
                    project = self._project(data, worker["project_id"])
                    lead_task = data.get("tasks", {}).get(lead_record.get("task_id")) or None
                    message = self._message(
                        data, project, lead_task, lead_record, "answer", death["text"],
                        {"via": "death-notice", "worker_id": worker["id"], "task_id": task.get("id")},
                    )
                    death["answer_id"] = message["id"]
                death["claim"] = {"at": now(), "epoch": moment}
                claimed.append({
                    "worker_id": worker["id"],
                    "lead_id": death["lead"],
                    "task_id": task.get("id"),
                    "project_id": worker.get("project_id"),
                    "role": role,
                    "kind": death.get("kind") or "died",
                    "text": death["text"],
                    "answer_id": death.get("answer_id"),
                    "entry": death.get("entry"),
                    "attempt": int(death.get("attempts") or 0) + 1,
                })
        return claimed

    @staticmethod
    def _death_notice_text(
        worker: dict[str, Any], task: dict[str, Any], role: str, death: dict[str, Any]
    ) -> str:
        task_id = task.get("id")
        if death.get("kind") == "unreachable":
            return (
                f"WORKER UNREACHABLE -- from Helm: {role} {worker['id']} on task {task_id} "
                "is unreachable: its pane is gone and Helm cannot confirm the process; "
                f"check before relaunching. Read `helm inspect {task_id}` and its log "
                "first -- it may still be working and may still report."
            )
        exit_code = death.get("exit_code")
        exit_words = f" (exit {exit_code})" if exit_code is not None else ""
        if role == "reviewer" and task.get("reviews"):
            next_step = (
                f"Its review of {task['reviews']} did not finish: run `helm "
                f"review {task['reviews']}` again, or escalate."
            )
        else:
            next_step = (
                f"Read `helm inspect {task_id}` and its log, then relaunch "
                "the work or escalate."
            )
        return (
            f"WORKER DIED -- from Helm: {role} {worker['id']} on task {task_id} "
            f"died{exit_words}: {death.get('detail')}. It will not report, so "
            f"nothing else will tell you. {next_step}"
        )

    def death_notice_arrived(self, notice: dict[str, Any]) -> str:
        """Whether an earlier attempt of this death notice reached its lead after all.

        A stranded attempt is not a lost one: its note sits in the lead's
        inbox and its prompt in the lead's queue, and a runner restarted later
        -- by anything -- takes the prompt and reads the note. A retry that
        re-sent then delivered the notice twice. So before re-sending, look
        for the earlier copy having landed: the note read, the queued prompt
        taken, or the text in the turn the lead is running now. Returns how it
        was seen, or "".
        """
        lead_id = notice["lead_id"]
        answer_id = notice.get("answer_id")
        if answer_id:
            read = self._inbox_dir(lead_id) / self.INBOX_READ_DIRNAME / f"{answer_id}.md"
            if read.exists():
                return "an earlier attempt's note was read"
        entry = notice.get("entry")
        if entry and not self.turn_entry_queued(lead_id, entry):
            return "an earlier attempt's prompt was taken by its runner"
        text = str(notice.get("text") or "")
        state = self.turn_state(lead_id)
        if text and text in str(state.get("pending_prompt") or ""):
            return "its turn in progress carries the earlier attempt"
        return ""

    def record_death_notice(
        self, worker_id: str, outcome: str, *, entry: str | None = None
    ) -> dict[str, Any]:
        """Settle one delivery attempt of a death notice; the notice state after it.

        Reached: the notice is `delivered` and done. Not reached: the claim is
        released so the next pass tries again, or, once the attempts are
        spent, the notice is `undelivered` and `pending` names the lead that
        was never told. `entry` is the queued turn prompt an attempt left for
        a turns lead, which a retry reuses rather than queueing it twice.
        """
        with self.store.locked() as data:
            worker = data.get("workers", {}).get(worker_id) or {}
            death = worker.get("death")
            if not isinstance(death, dict):
                return {}
            death.pop("claim", None)
            if entry:
                death["entry"] = entry
            if outcome:
                death["notice"] = {
                    "at": now(), "lead": death.get("lead"), "state": "delivered",
                    "outcome": _safe_text(outcome)[:200],
                }
                return dict(death["notice"])
            death["attempts"] = int(death.get("attempts") or 0) + 1
            if death["attempts"] >= self.DEATH_NOTICE_ATTEMPTS:
                death["notice"] = {
                    "at": now(), "lead": death.get("lead"), "state": "undelivered",
                    "attempts": death["attempts"],
                }
                return dict(death["notice"])
            return {"state": "retry", "attempts": death["attempts"]}

    def untold_deaths(self) -> list[dict[str, Any]]:
        """Deaths whose lead was never reached, while that lead runs and has not read it.

        The `pending` line for a notice every attempt failed to deliver. It
        clears itself once the lead reads its inbox -- the note is the same
        message -- or once the lead is gone, whose replacement reads the record.
        """
        data = self.store.load()
        workers = data.get("workers", {})
        found: list[dict[str, Any]] = []
        for worker in workers.values():
            death = worker.get("death")
            notice = (death or {}).get("notice") if isinstance(death, dict) else None
            if not isinstance(notice, dict) or notice.get("state") != "undelivered":
                continue
            lead = workers.get(notice.get("lead") or "") or {}
            if lead.get("status") != "running":
                continue
            unread = {note.get("id") for note in self.inbox_notes(lead["id"])}
            if death.get("answer_id") not in unread:
                continue
            task = data.get("tasks", {}).get(worker.get("task_id")) or {}
            found.append({
                "worker_id": worker["id"],
                "project_id": worker.get("project_id"),
                "lead_id": lead["id"],
                "lead_turns": lead.get("execution_mode") == "turns",
                "role": task.get("role") or "worker",
                "kind": death.get("kind") or "died",
                "attempts": notice.get("attempts"),
                "at": notice.get("at"),
            })
        return found
