"""The root coordinator's edit guard: a PreToolUse hook fed hook JSON on stdin."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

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


def load_guard():
    spec = importlib.util.spec_from_file_location("root_edit_guard_under_test", GUARD)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class GuardPathTests(unittest.TestCase):
    """Case and symlink handling, against a throwaway root."""

    def setUp(self) -> None:
        self.guard = load_guard()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(os.path.realpath(tmp.name))
        self.root = base / "root"
        (self.root / "projects").mkdir(parents=True)
        (self.root / "state").mkdir()
        self.elsewhere = base / "elsewhere-repo"
        self.elsewhere.mkdir()
        os.symlink(self.elsewhere, self.root / "projects" / "linked")
        patcher = mock.patch.object(self.guard, "HELM_ROOT", self.root)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_symlinked_project_is_still_guarded(self) -> None:
        target = self.root / "projects" / "linked" / "src" / "main.py"
        self.assertEqual(self.guard.guarded_area(str(target), "/"), "projects")
        self.assertEqual(self.guard.guarded_area("projects/linked/x.py", str(self.root)), "projects")
        # The link's destination reached by its own name is outside the root.
        self.assertIsNone(self.guard.guarded_area(str(self.elsewhere / "x.py"), "/"))

    def test_case_variants_are_denied_where_case_is_ignored(self) -> None:
        with mock.patch.object(self.guard, "case_insensitive", return_value=True):
            for target in ("PROJECTS/x/file.txt", "State/s.json", "pRoJeCtS/linked/a"):
                with self.subTest(target=target):
                    self.assertIsNotNone(self.guard.guarded_area(target, str(self.root)))
            self.assertIsNone(self.guard.guarded_area("ProjectsX/a", str(self.root)))
        with mock.patch.object(self.guard, "case_insensitive", return_value=False):
            self.assertIsNone(self.guard.guarded_area("PROJECTS/x/file.txt", str(self.root)))

    def test_darwin_counts_as_case_insensitive(self) -> None:
        with mock.patch.object(self.guard.sys, "platform", "darwin"):
            self.assertTrue(self.guard.case_insensitive(str(self.root)))

    @unittest.skipUnless(
        os.path.exists(str(REPO_ROOT).swapcase()), "filesystem is case-sensitive"
    )
    def test_hook_denies_case_variants_on_this_filesystem(self) -> None:
        for target in ("PROJECTS/example/x.txt", "State/s.json"):
            with self.subTest(target=target):
                decision = run_guard(edit(str(REPO_ROOT / target)))
                self.assertEqual(decision["hookSpecificOutput"]["permissionDecision"], "deny")


if __name__ == "__main__":
    unittest.main()
