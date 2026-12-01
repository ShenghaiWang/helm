#!/usr/bin/env python3
"""Claude Code PreToolUse hook: the root coordinator never edits project files.

AGENTS.md says the coordinator delegates every substantive change. This makes
that structural for the one session it binds: a file-editing tool call from the
root session (no HELM_WORKER_ID in its environment) whose target resolves under
<helm-root>/projects/ or <helm-root>/state/ is denied, with a reason pointing
at `helm route`. Every agent Helm starts inherits HELM_WORKER_ID, so workers
and task leads, which work in task worktrees under state/worktrees/, are never
blocked. Anything else, including the root's own memory and scratchpad, is
allowed. Malformed input is allowed too: a guard that bricks the session on a
harness change costs more than the edit it would have stopped.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

HELM_ROOT = Path(__file__).resolve().parents[2]
GUARDED = ("projects", "state")
PATH_KEYS = ("file_path", "notebook_path")

REASON = (
    "Helm's root coordinator does not edit {area}/ itself. Delegate the change: "
    "`helm route <project-id> \"<request>\"` hands it to a task lead, which "
    "creates the task worktree and a worker. Project files, Helm state and "
    "task worktrees are written by workers and by helm commands, not by the root."
)


def guarded_area(target: str, cwd: str) -> str | None:
    path = Path(os.path.realpath(os.path.join(cwd, os.path.expanduser(target))))
    root = Path(os.path.realpath(HELM_ROOT))
    for area in GUARDED:
        if path.is_relative_to(root / area):
            return area
    return None


def decide(event: dict, environ: dict) -> dict | None:
    if environ.get("HELM_WORKER_ID"):
        return None
    tool_input = event.get("tool_input")
    if not isinstance(tool_input, dict):
        return None
    cwd = event.get("cwd") if isinstance(event.get("cwd"), str) else os.getcwd()
    for key in PATH_KEYS:
        target = tool_input.get(key)
        if isinstance(target, str) and target:
            area = guarded_area(target, cwd)
            if area:
                return {
                    "hookSpecificOutput": {
                        "hookEventName": "PreToolUse",
                        "permissionDecision": "deny",
                        "permissionDecisionReason": REASON.format(area=area),
                    }
                }
    return None


def main() -> int:
    try:
        event = json.load(sys.stdin)
    except (ValueError, OSError):
        return 0
    if not isinstance(event, dict):
        return 0
    decision = decide(event, dict(os.environ))
    if decision:
        json.dump(decision, sys.stdout)
    return 0


if __name__ == "__main__":
    sys.exit(main())
