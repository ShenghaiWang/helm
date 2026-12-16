"""What reached a worker's prompt from a person, recorded and never trusted.

A worker's session can be typed into: the commander steering it, a
workbench's "send to agent" review comment, or anyone at that keyboard. The
worker's prompt hook records each such prompt on its task as pane input,
attributed to an unverified human surface. It steers the work and shows in
`helm project status`; it never satisfies a gate, an approval or a merge.
`accept_feedback` is the root's way to mark one record as the commander's
own words, and even then it is steering, not authority.

Helm types into sessions too (a short answer, a pointer at the inbox, the
launch prompt). Each is noted first, so the hook can tell Helm's own input
from a person's and does not record it.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import subprocess
import time
from pathlib import Path
from typing import Any

from ..errors import HelmError
from ..paths import _write_private_text
from ..values import _safe_text, new_id, now

FEEDBACK_SOURCE = "pane-input"
UNVERIFIED_AUTHOR = "unverified-human-surface"
VERIFIED_AUTHOR = "commander"


def _digest(text: str) -> str:
    return hashlib.sha256(" ".join(text.split()).encode("utf-8")).hexdigest()


class FeedbackMixin:
    #: Helm's own recent input per worker, by digest. Long enough to cover
    #: the launch prompt and a burst of answers; old entries age out.
    HELM_INPUT_FILE = "helm-input.json"
    HELM_INPUT_KEPT = 64
    HELM_INPUT_TTL_SECONDS = 24 * 3600.0
    #: A host's own wake notice is one short line; a longer prompt that
    #: quotes the phrase is a person's and is recorded.
    HOST_NOTICE_LIMIT = 400
    FEEDBACK_TEXT_LIMIT = 4000
    FEEDBACK_KEPT_PER_TASK = 50
    #: Shown per project in `helm project status`, newest last.
    FEEDBACK_SHOWN = 10

    def _helm_input_path(self, worker_id: str) -> Path:
        return self.store.directory / "workers" / worker_id / self.HELM_INPUT_FILE

    def note_helm_input(self, worker_id: str, text: str, *, prefix: bool = False) -> None:
        """Record that Helm itself is about to put `text` into this session.

        `prefix` marks a notice the host types in its own words, which Helm
        knows only by a phrase in it: a short prompt containing the phrase
        is the host's.
        """
        path = self._helm_input_path(worker_id)
        if not path.parent.exists():
            return
        entries = self._helm_inputs(path)
        entry: dict[str, Any] = {"at": time.time()}
        if prefix:
            entry["prefix"] = " ".join(text.split())
        else:
            entry["digest"] = _digest(text)
        entries = [*entries, entry][-self.HELM_INPUT_KEPT:]
        _write_private_text(path, json.dumps(entries) + "\n")

    def _helm_inputs(self, path: Path) -> list[dict[str, Any]]:
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        horizon = time.time() - self.HELM_INPUT_TTL_SECONDS
        return [e for e in raw if isinstance(e, dict) and float(e.get("at") or 0) >= horizon]

    def is_helm_input(self, worker_id: str, text: str) -> bool:
        flat = " ".join(text.split())
        digest = _digest(text)
        for entry in self._helm_inputs(self._helm_input_path(worker_id)):
            if entry.get("digest") == digest:
                return True
            if (entry.get("prefix") and len(flat) <= self.HOST_NOTICE_LIMIT
                    and entry["prefix"] in flat):
                return True
        return False

    def record_pane_feedback(self, worker_id: str, text: str) -> dict[str, Any] | None:
        """Record one prompt that reached a worker's session; None if it was Helm's.

        Called by the worker's own prompt hook, so the caller may only record
        for itself: a worker naming another worker's session is refused.
        """
        if not text.strip() or self.is_helm_input(worker_id, text):
            return None
        identity = self.caller_identity()
        if identity["role"] != "root" and identity["worker_id"] != worker_id:
            raise HelmError(
                f"worker {identity['worker_id']} may record pane input only for its own session"
            )
        data = self.store.load()
        worker = data.get("workers", {}).get(worker_id)
        if worker is None:
            raise HelmError(f"unknown worker {worker_id}")
        tip = ""
        workspace = worker.get("workspace")
        if workspace and Path(workspace).is_dir():
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                tip = subprocess.run(
                    ["git", "-C", str(workspace), "rev-parse", "HEAD"],
                    text=True, capture_output=True, check=False, timeout=10,
                ).stdout.strip()
        clean = _safe_text(text).strip()
        record = {
            "id": new_id("fb"),
            "at": now(),
            "source": FEEDBACK_SOURCE,
            "author": UNVERIFIED_AUTHOR,
            "task_id": worker.get("task_id"),
            "worker_id": worker_id,
            "project_id": worker.get("project_id"),
            "tip": tip,
            "text": clean[: self.FEEDBACK_TEXT_LIMIT],
        }
        if len(clean) > self.FEEDBACK_TEXT_LIMIT:
            record["truncated"] = True
        with self.store.locked() as current:
            task = current.get("tasks", {}).get(worker.get("task_id"))
            if task is None:
                raise HelmError(f"worker {worker_id} has no task to record pane input on")
            kept = [*task.get("feedback", []), record][-self.FEEDBACK_KEPT_PER_TASK:]
            task["feedback"] = kept
        return record

    def accept_feedback(self, feedback_id: str) -> dict[str, Any]:
        """Mark one pane-input record as the commander's own words.

        Only the root can: the record was typed somewhere anyone could type.
        Verified feedback is still steering. Nothing reads it as a gate
        decision, an approval or a merge.
        """
        authority = self.authority("accepting pane input as the commander's words")
        with self.store.locked() as data:
            for task in data.get("tasks", {}).values():
                for record in task.get("feedback", []):
                    if record.get("id") != feedback_id:
                        continue
                    if record.get("author") != VERIFIED_AUTHOR:
                        record["author"] = VERIFIED_AUTHOR
                        record["accepted"] = {"at": now(), "authority": authority.record()}
                    return dict(record)
        raise HelmError(f"unknown pane input {feedback_id}")

    def project_feedback(self, project_id: str) -> list[dict[str, Any]]:
        """Recent pane input on this project's unfinished tasks, newest last."""
        data = self.store.load()
        records = [
            record
            for task in data.get("tasks", {}).values()
            if task.get("project_id") == project_id
            and task.get("status") not in {"merged", "pr-merged", "discarded"}
            for record in task.get("feedback", [])
        ]
        records.sort(key=lambda r: str(r.get("at") or ""))
        return records[-self.FEEDBACK_SHOWN:]
