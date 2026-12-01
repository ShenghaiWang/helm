"""The root coordinator's edit guard: a PreToolUse hook fed hook JSON on stdin."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import unittest

from tests.support import REPO_ROOT

GUARD = REPO_ROOT / "tools" / "hooks" / "root_edit_guard.py"


def run_guard(event: object, worker_id: str | None = None, raw: str | None = None) -> dict | None:
    env = {k: v for k, v in os.environ.items() if k != "HELM_WORKER_ID"}
    if worker_id is not None:
        env["HELM_WORKER_ID"] = worker_id
    result = subprocess.run(
        [sys.executable, str(GUARD)],
        input=raw if raw is not None else json.dumps(event),
        capture_output=True, text=True, env=env, cwd=REPO_ROOT, check=False,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout) if result.stdout.strip() else None


def edit(path: str, tool: str = "Edit", cwd: str | None = None) -> dict:
    key = "notebook_path" if tool == "NotebookEdit" else "file_path"
    return {
        "hook_event_name": "PreToolUse",
        "tool_name": tool,
        "tool_input": {key: path},
        "cwd": cwd or str(REPO_ROOT),
    }


class RootEditGuardTests(unittest.TestCase):
    def assertDenied(self, decision: dict | None) -> None:
        self.assertIsNotNone(decision)
        output = decision["hookSpecificOutput"]
        self.assertEqual(output["hookEventName"], "PreToolUse")
        self.assertEqual(output["permissionDecision"], "deny")
        self.assertIn("helm route", output["permissionDecisionReason"])

    def test_root_is_denied_project_and_state_edits_for_every_editing_tool(self) -> None:
        for tool in ("Edit", "Write", "NotebookEdit"):
            for target in (
                REPO_ROOT / "projects" / "example" / "src" / "main.py",
                REPO_ROOT / "projects" / "example" / ".helm" / "knowledge.md",
                REPO_ROOT / "state" / "state.json",
                REPO_ROOT / "state" / "worktrees" / "t-x" / "notes.ipynb",
            ):
                with self.subTest(tool=tool, target=str(target)):
                    self.assertDenied(run_guard(edit(str(target), tool)))

    def test_relative_and_dotted_paths_resolve_before_the_check(self) -> None:
        self.assertDenied(run_guard(edit("projects/example/file.txt")))
        self.assertDenied(run_guard(edit("docs/../state/x.json")))
        self.assertDenied(run_guard(edit("../state/x.json", cwd=str(REPO_ROOT / "docs"))))

    def test_root_may_edit_helm_itself_and_paths_outside_the_root(self) -> None:
        for target in (
            REPO_ROOT / "helm" / "cli.py",
            REPO_ROOT / "AGENTS.md",
            REPO_ROOT / "preferences.json",
            REPO_ROOT / "projectsX" / "lookalike.txt",
            REPO_ROOT.parent / "scratchpad" / "notes.md",
            "/tmp/scratch/notes.md",
        ):
            with self.subTest(target=str(target)):
                self.assertIsNone(run_guard(edit(str(target), "Write")))

    def test_a_helm_worker_or_lead_is_never_blocked(self) -> None:
        for target in (
            REPO_ROOT / "state" / "worktrees" / "t-x" / "src" / "main.py",
            REPO_ROOT / "projects" / "example" / "file.txt",
        ):
            with self.subTest(target=str(target)):
                self.assertIsNone(run_guard(edit(str(target)), worker_id="w-lead"))

    def test_other_tools_and_malformed_input_are_allowed(self) -> None:
        self.assertIsNone(run_guard({"tool_name": "Read", "tool_input": {"path": "x"}}))
        self.assertIsNone(run_guard({"tool_name": "Edit", "tool_input": "nonsense"}))
        self.assertIsNone(run_guard(None, raw="not json"))
        self.assertIsNone(run_guard(None, raw="[]"))

    def test_settings_wire_the_guard_on_every_editing_tool(self) -> None:
        settings = json.loads((REPO_ROOT / ".claude" / "settings.json").read_text(encoding="utf-8"))
        entries = settings["hooks"]["PreToolUse"]
        wired = [e for e in entries if any("root_edit_guard.py" in h["command"] for h in e["hooks"])]
        self.assertEqual(len(wired), 1)
        matcher = set(wired[0]["matcher"].split("|"))
        self.assertLessEqual({"Edit", "Write", "NotebookEdit"}, matcher)


if __name__ == "__main__":
    unittest.main()
