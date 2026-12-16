"""The boundary between Helm and a workbench that shows its workers.

A workbench host (Herdr, hc, Orca) presents a worker's session, says what the
agent in it is doing, wakes it, and closes what Helm opened. It never holds
authority: Helm's inbox and status record are the source of truth, and nothing
arriving through a host can approve, merge or decide a gate.

`HerdrAdapter` drives whichever host `default_client()` picks through this
protocol. The verbs map onto it like this:

- present: `workspace_create` (one space per project), `tab_create` (one tab
  per ticket) and, optionally, `pane_split` (one pane per agent).
- status: `pane_status` -> `{"result": {"pane": {...}}}` with `alive` and,
  when the host knows it, `agent_status` (idle, working, blocked) and
  `blocked_reason`.
- wake: the typing pair `pane_send_text` + `pane_send_keys("Enter")`, unless
  the host offers a native `wake` (below), which Helm then uses instead.
- close: `tab_close`, `workspace_close` and, optionally, `pane_close`. A host
  closes only what Helm recorded opening.

Optional capabilities, each found with `getattr` and skipped when absent:

- `wake(pane_id, pointer) -> "pinged" | "held"`: deliver a one-line pointer
  at Helm's inbox without typing it. `held` means the host queued it because
  the session is at a prompt or cannot be verified to accept input.
- `mirror_status(workspace_id, text)`: show `text` on the host's own card for
  the project's space ("" clears what Helm set).
- `places_in_home = True`: `workspace_create` also takes `home=`, the
  project's Helm worktree folder, for a host that places terminals only in a
  folder registered with it.
- `pane_split`, `pane_close`, `pane_rename`: finer layout.
- `pane_send_keys("Escape")`: interrupt.
- `worker_environment()`: what a worker's scrubbed environment needs to reach
  the same host.
- `bind_state(directory)`: where the host keeps its ownership ledger.

Feedback from a host's own surface (a review comment sent to the agent, a
line the commander types) is not read from the host: it reaches Helm through
the worker's prompt hook as unverified pane input. See docs/workbench-hosts.md.
"""
from __future__ import annotations

from typing import Any, Protocol


class WorkbenchHost(Protocol):
    """What `HerdrAdapter` needs from a host. Optional verbs are above."""

    presentation: str

    def available(self) -> bool: ...

    def workspace_get(self, workspace_id: str) -> dict[str, Any]: ...

    def workspace_create(self, label: str, cwd: str | None = None) -> dict[str, Any]: ...

    def tab_create(self, workspace_id: str, label: str, cwd: str) -> dict[str, Any]: ...

    def workspace_rename(self, workspace_id: str, label: str) -> dict[str, Any]: ...

    def tab_rename(self, tab_id: str, label: str) -> dict[str, Any]: ...

    def pane_run(self, pane_id: str, command: str) -> dict[str, Any]: ...

    def pane_send_text(self, pane_id: str, text: str) -> dict[str, Any]: ...

    def pane_send_keys(self, pane_id: str, keys: str) -> dict[str, Any]: ...

    def pane_status(self, pane_id: str) -> dict[str, Any]: ...

    def tab_close(self, tab_id: str) -> dict[str, Any]: ...

    def workspace_close(self, workspace_id: str) -> dict[str, Any]: ...
