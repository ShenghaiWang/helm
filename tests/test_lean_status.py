"""A long-lived project's status and lead brief stay short and keep real work."""

from __future__ import annotations

import contextlib
import copy
import io
import subprocess
import sys

from helm import cli
from helm.values import SAFE_TEXT_LIMIT, STATUS_LIST_SHOWN
from tests.support import HelmTestCase

COMMIT = (
    "from pathlib import Path; import subprocess; "
    "Path('change.txt').write_text('worker'); "
    "subprocess.run(['git','add','change.txt'],check=True); "
    "subprocess.run(['git','commit','-m','worker change'],check=True)"
)


class LeanStatusTests(HelmTestCase):
    def test_four_hundred_finished_tasks_leave_a_short_brief_that_still_names_real_work(self) -> None:
        root = self.repo("longlived")
        project = self.coordinator.register_project("Long Lived", str(root), project_id="longlived")
        real = self.coordinator.create_task(project["id"], "REAL-1 change that awaits merge")
        self.coordinator.launch_worker(real["id"], [sys.executable, "-c", COMMIT])
        nothing = self.coordinator.create_task(project["id"], "round that committed nothing")
        self.coordinator.launch_worker(nothing["id"], [sys.executable, "-c", ""])

        data = self.coordinator.store.load()
        self.assertEqual(data["tasks"][real["id"]]["status"], "completed")
        self.assertEqual(data["tasks"][nothing["id"]]["status"], "completed")
        template = data["tasks"][real["id"]]
        for n in range(400):
            task = copy.deepcopy(template)
            task["id"] = f"t-old{n:04d}"
            task["ticket"] = None
            task["brief"] = f"OLD-{n} finished long ago"
            task["created_at"] = f"2020-01-01T00:00:{n % 60:02d}+00:00"
            kind = n % 4
            if kind == 0:
                task["read_only"], task["was_state_changing"] = True, False
            elif kind == 1:
                task["workspace_removed"] = True
            elif kind == 2:
                task["branch"] = f"helm/longlived/t-old{n:04d}"
            else:
                task["role"] = "reviewer"
            data["tasks"][task["id"]] = task
        # More real work than one view shows, newer than the noise and older
        # than the real task.
        for n in range(STATUS_LIST_SHOWN + 2):
            task = copy.deepcopy(template)
            task["id"] = f"t-live{n:04d}"
            task["ticket"] = None
            task["brief"] = f"LIVE-{n} another change"
            task["created_at"] = f"2021-01-01T00:00:{n:02d}+00:00"
            data["tasks"][task["id"]] = task
        self.coordinator.store.save(data)

        status = self.coordinator.project_status(project["id"])
        unmerged = {entry["task_id"] for entry in status["unmerged"]}
        self.assertIn(real["id"], unmerged)
        self.assertNotIn(nothing["id"], unmerged, "a branch with no commits is not work to merge")
        self.assertFalse({t for t in unmerged if t.startswith("t-old")}, "finished tasks listed as unmerged")
        self.assertEqual(len(unmerged), STATUS_LIST_SHOWN + 3)

        brief = self.coordinator.foreman_brief(project["id"])
        self.assertLess(len(brief), SAFE_TEXT_LIMIT // 2)
        self.assertNotIn("OLD-", brief)
        self.assertIn(real["id"], brief)
        self.assertIn(f"- and 3 more: helm project status {project['id']} --all", brief)

        shown = io.StringIO()
        with contextlib.redirect_stdout(shown):
            cli._print_project_status(status)
        self.assertIn(f"(3 older not shown: helm project status {project['id']} --all)", shown.getvalue())
        everything = io.StringIO()
        with contextlib.redirect_stdout(everything):
            cli._print_project_status(status, show_all=True)
        self.assertEqual(
            sum(" t-" in line for line in everything.getvalue().splitlines() if line.startswith("    [")),
            STATUS_LIST_SHOWN + 3,
        )

    def test_a_deleted_branch_is_listed_only_while_its_pr_is_open(self) -> None:
        root = self.repo("gonebranch")
        project = self.coordinator.register_project("Gone", str(root), project_id="gonebranch")
        task = self.coordinator.create_task(project["id"], "change whose branch went away")
        self.coordinator.launch_worker(task["id"], [sys.executable, "-c", COMMIT])
        data = self.coordinator.store.load()
        record = data["tasks"][task["id"]]
        subprocess.run(["git", "-C", record["workspace"], "checkout", "-q", "--detach"], check=True)
        subprocess.run(["git", "-C", str(root), "branch", "-q", "-D", record["branch"]], check=True)

        self.assertFalse(self.coordinator.task_awaits_merge(record, data["projects"][project["id"]]))
        record["status"] = "pr-open"
        self.assertTrue(self.coordinator.task_awaits_merge(record, data["projects"][project["id"]]))
