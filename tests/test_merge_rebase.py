"""`helm task merge --rebase`: a moved base no longer costs a hand-run rebase round.

The approval is bound to an exact revision. A rebase makes a new one, so the
approval may follow it only when the replayed commits carry the patch that
was reviewed, and a crash part-way must never leave a state merge accepts.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from unittest import mock

from helm.coordinator import protection
from helm.errors import HelmError, SafetyError

from helm.herdr import HerdrAdapter
from tests.support import FakeHerdr, HelmTestCase


_COMMIT_SCRIPT = """
import json, subprocess, sys
from pathlib import Path
for files in json.loads(sys.argv[1]):
    for name, text in files.items():
        Path(name).write_text(text)
        subprocess.run(['git', 'add', name], check=True)
    subprocess.run(['git', 'commit', '-qm', 'worker: ' + ', '.join(files)], check=True)
"""


class MergeRebaseTests(HelmTestCase):
    def _approved(self, name: str, commits: list[dict[str, str]], *, shape: str | None = None):
        root = self.repo(name)
        project = self.coordinator.register_project(name, str(root), project_id=name)
        task = self.coordinator.create_task(project["id"], "commit a change", shape=shape)
        worker = self.coordinator.launch_worker(
            task["id"], [sys.executable, "-c", _COMMIT_SCRIPT, json.dumps(commits)]
        )
        self.assertEqual(worker["status"], "completed")
        task = self.coordinator.inspect_task(task["id"])["task"]
        if shape == "critical":
            self.coordinator.record_task_evidence(
                task["id"], tip=self._tip(task), command="python3 -m unittest", exit_code=0, cases=3
            )
        self._review(task)
        self.coordinator.approve_task(task["id"], "reviewed")
        return root, task

    def _tip(self, task: dict) -> str:
        return self._run_git(Path(task["workspace"]), "rev-parse", f"refs/heads/{task['branch']}")

    def _advance_base(self, root: Path, files: dict[str, str]) -> str:
        for name, text in files.items():
            (root / name).write_text(text)
            self._run_git(root, "add", name)
        self._run_git(root, "commit", "-qm", "base moved on")
        return self._run_git(root, "rev-parse", "HEAD")

    def _assert_untouched(self, task: dict, reviewed: str) -> None:
        workspace = Path(task["workspace"])
        self.assertEqual(self._tip(task), reviewed)
        self.assertEqual(self._run_git(workspace, "rev-parse", "HEAD"), reviewed)
        self.assertEqual(self._run_git(workspace, "symbolic-ref", "HEAD"), f"refs/heads/{task['branch']}")
        self.assertEqual(self._run_git(workspace, "status", "--porcelain"), "")
        record = self.coordinator.inspect_task(task["id"])["task"]
        self.assertEqual(record["status"], "approved")
        self.assertEqual(record["approval"]["revision"], reviewed)
        self.assertNotIn("pending_rebase", record["approval"])
        self.assertNotIn("helm-rebase-", self._run_git(workspace, "worktree", "list"))

    def test_a_moved_base_is_rebased_merged_and_the_approval_records_where_it_came_from(self) -> None:
        root, task = self._approved("clean", [{"change.txt": "worker\n"}])
        reviewed = self._tip(task)
        old_base = self._run_git(root, "merge-base", "HEAD", reviewed)
        reviewed_patch = subprocess.run(
            ["git", "-C", str(root), "patch-id", "--stable"],
            input=self._run_git(root, "diff", old_base, reviewed) + "\n",
            capture_output=True, text=True, check=True,
        ).stdout.split()[0]
        base_tip = self._advance_base(root, {"other.txt": "base\n"})

        with self.assertRaisesRegex(SafetyError, rf"cannot fast-forward.*helm task merge {task['id']} --rebase"):
            self.coordinator.merge_task(task["id"])
        self._assert_untouched(task, reviewed)

        merged = self.coordinator.merge_task(task["id"], rebase=True)
        self.assertEqual(merged["status"], "merged")
        self.assertEqual((root / "change.txt").read_text(), "worker\n")
        self.assertEqual((root / "other.txt").read_text(), "base\n")
        self.assertEqual(self._run_git(root, "rev-parse", "HEAD~1"), base_tip)
        approval = merged["approval"]
        self.assertEqual(approval["rebased_from"], reviewed)
        self.assertEqual(approval["approved_revision"], reviewed)
        self.assertEqual(approval["rebased_onto"], base_tip)
        self.assertEqual(approval["patch_id"], reviewed_patch)
        self.assertEqual(approval["revision"], self._run_git(root, "rev-parse", "HEAD"))
        self.assertEqual(approval["tree"], self._run_git(root, "rev-parse", "HEAD^{tree}"))
        self.assertEqual(approval["review_base"], old_base)
        self.assertEqual(approval["reviewed_fingerprint"]["patch_id"], reviewed_patch)
        audit = [
            message for message in self.coordinator.inspect_task(task["id"])["messages"]
            if message["kind"] == "approval-rebased"
        ]
        self.assertEqual(len(audit), 1)
        self.assertEqual(audit[0]["payload"]["rebased_from"], reviewed)

    def test_a_branch_that_already_fast_forwards_is_merged_without_a_rebase(self) -> None:
        root, task = self._approved("ff", [{"change.txt": "worker\n"}])
        reviewed = self._tip(task)
        merged = self.coordinator.merge_task(task["id"], rebase=True)
        self.assertEqual(merged["status"], "merged")
        self.assertEqual(self._run_git(root, "rev-parse", "HEAD"), reviewed)
        self.assertNotIn("rebased_from", merged["approval"])

    def test_a_conflicting_rebase_refuses_and_leaves_the_reviewed_tip(self) -> None:
        root, task = self._approved("conflict", [{"README.txt": "the worker's line\n"}])
        reviewed = self._tip(task)
        self._advance_base(root, {"README.txt": "the base's line\n"})
        with self.assertRaisesRegex(
            SafetyError,
            rf"conflicts.*helm task continue {task['id']} --state-changing --brief \"rebase onto",
        ):
            self.coordinator.merge_task(task["id"], rebase=True)
        self._assert_untouched(task, reviewed)

    def test_a_base_that_already_holds_part_of_the_change_refuses(self) -> None:
        root, task = self._approved(
            "partial", [{"a.txt": "first half\n"}, {"b.txt": "second half\n"}]
        )
        reviewed = self._tip(task)
        self._advance_base(root, {"a.txt": "first half\n"})
        with self.assertRaisesRegex(SafetyError, r"no longer carries the patch that was reviewed"):
            self.coordinator.merge_task(task["id"], rebase=True)
        self._assert_untouched(task, reviewed)
        self.assertFalse((root / "b.txt").exists())

    def test_a_critical_task_refuses_because_the_rebased_tip_has_no_suite_evidence(self) -> None:
        root, task = self._approved("critical", [{"change.txt": "worker\n"}], shape="critical")
        reviewed = self._tip(task)
        self._advance_base(root, {"other.txt": "base\n"})
        with self.assertRaisesRegex(SafetyError, r"shaped critical.*fresh suite evidence.*helm task continue"):
            self.coordinator.merge_task(task["id"], rebase=True)
        self._assert_untouched(task, reviewed)

    def _crash_on(self, task: dict, failing) -> None:
        real = protection._git

        def crashing(cwd, *args, **kwargs):
            if failing(args):
                raise HelmError("simulated crash")
            return real(cwd, *args, **kwargs)

        with mock.patch.object(protection, "_git", crashing):
            with self.assertRaisesRegex(HelmError, "simulated crash"):
                self.coordinator.merge_task(task["id"], rebase=True)

    def test_a_merge_after_a_crash_mid_move_finishes_the_verified_rebase(self) -> None:
        crash_points = {
            "crash-ref-moved": lambda args: args[:1] == ("read-tree",),
            "crash-files-moved": lambda args: args[:1] == ("rev-parse",)
            and args[-1].endswith("^{tree}") and args[-1] != "HEAD^{tree}",
        }
        for name, failing in crash_points.items():
            with self.subTest(name):
                root, task = self._approved(name, [{"change.txt": "worker\n"}])
                reviewed = self._tip(task)
                base_tip = self._advance_base(root, {"other.txt": "base\n"})
                self._crash_on(task, failing)
                record = self.coordinator.inspect_task(task["id"])["task"]
                self.assertEqual(record["approval"]["revision"], reviewed)
                self.assertIn("pending_rebase", record["approval"])
                self.assertNotEqual(self._tip(task), reviewed)
                # The plain merge a commander would retry with converges too:
                # the rebase it finishes was verified before anything moved.
                merged = self.coordinator.merge_task(task["id"])
                self.assertEqual(merged["status"], "merged")
                self.assertEqual(merged["approval"]["rebased_from"], reviewed)
                self.assertEqual(self._run_git(root, "rev-parse", "HEAD~1"), base_tip)
                self.assertEqual((root / "change.txt").read_text(), "worker\n")

    def test_a_crash_before_anything_moved_leaves_the_reviewed_approval_usable(self) -> None:
        root, task = self._approved("crash-early", [{"change.txt": "worker\n"}])
        reviewed = self._tip(task)
        self._advance_base(root, {"other.txt": "base\n"})
        self._crash_on(task, lambda args: args[:1] == ("update-ref",))
        with self.assertRaisesRegex(SafetyError, r"cannot fast-forward"):
            self.coordinator.merge_task(task["id"])
        self._assert_untouched(task, reviewed)
        self.assertEqual(self.coordinator.merge_task(task["id"], rebase=True)["status"], "merged")

    def test_a_crashed_move_that_was_touched_since_is_not_merged(self) -> None:
        root, task = self._approved("crash-touched", [{"change.txt": "worker\n"}])
        self._advance_base(root, {"other.txt": "base\n"})
        self._crash_on(task, lambda args: args[:1] == ("read-tree",))
        (Path(task["workspace"]) / "change.txt").write_text("edited after the crash\n")
        with self.assertRaisesRegex(SafetyError, r"re-review is required"):
            self.coordinator.merge_task(task["id"])
        record = self.coordinator.inspect_task(task["id"])["task"]
        self.assertEqual(record["status"], "approval-needed")
        self.assertIsNone(record["approval"])
        self.assertFalse((root / "change.txt").exists())

    def test_a_base_rewritten_under_the_task_refuses_rather_than_reintroducing_dropped_commits(self) -> None:
        root = self.repo("rewritten")
        (root / "secret.txt").write_text("leaked\n")
        self._run_git(root, "add", "secret.txt")
        self._run_git(root, "commit", "-qm", "oops")
        project = self.coordinator.register_project("rewritten", str(root), project_id="rewritten")
        task = self.coordinator.create_task(project["id"], "commit a change")
        worker = self.coordinator.launch_worker(
            task["id"], [sys.executable, "-c", _COMMIT_SCRIPT, json.dumps([{"change.txt": "worker\n"}])]
        )
        self.assertEqual(worker["status"], "completed")
        task = self.coordinator.inspect_task(task["id"])["task"]
        self._review(task)
        self.coordinator.approve_task(task["id"], "reviewed")
        reviewed = self._tip(task)
        self._run_git(root, "reset", "-q", "--hard", "HEAD~1")
        self._advance_base(root, {"other.txt": "base\n"})
        with self.assertRaisesRegex(SafetyError, r"rewritten.*--state-changing"):
            self.coordinator.merge_task(task["id"], rebase=True)
        self._assert_untouched(task, reviewed)
        self.assertFalse((root / "secret.txt").exists())

    def test_a_pending_rebase_from_another_revision_than_the_approval_is_discarded(self) -> None:
        root, task = self._approved("stale-pending", [{"change.txt": "worker\n"}])
        base_tip = self._advance_base(root, {"other.txt": "base\n"})
        self._crash_on(task, lambda args: args[:1] == ("read-tree",))
        with self.coordinator.store.locked() as data:
            approval = data["tasks"][task["id"]]["approval"]
            approval["revision"] = approval["branch_tip"] = base_tip
        with self.assertRaisesRegex(SafetyError, r"pending rebase"):
            self.coordinator.merge_task(task["id"])
        record = self.coordinator.inspect_task(task["id"])["task"]
        self.assertNotIn("pending_rebase", record["approval"])
        self.assertFalse((root / "change.txt").exists())

    def test_the_patch_fingerprint_covers_binary_content(self) -> None:
        root = self.repo("binary")
        base = self._run_git(root, "rev-parse", "HEAD")
        tips = []
        for content in (b"\x00one\x00", b"\x00two\x00"):
            self._run_git(root, "checkout", "-q", "--detach", base)
            (root / "blob.bin").write_bytes(content)
            self._run_git(root, "add", "blob.bin")
            self._run_git(root, "commit", "-qm", "binary")
            tips.append(self._run_git(root, "rev-parse", "HEAD"))
        self.assertNotEqual(
            protection._patch_fingerprint(root, base, tips[0]),
            protection._patch_fingerprint(root, base, tips[1]),
        )

    def test_a_rebase_that_would_overwrite_an_ignored_file_refuses(self) -> None:
        root = self.repo("ignored")
        (root / ".gitignore").write_text("*.out\n")
        self._run_git(root, "add", ".gitignore")
        self._run_git(root, "commit", "-qm", "ignore outputs")
        project = self.coordinator.register_project("ignored", str(root), project_id="ignored")
        task = self.coordinator.create_task(project["id"], "commit a change")
        worker = self.coordinator.launch_worker(
            task["id"], [sys.executable, "-c", _COMMIT_SCRIPT, json.dumps([{"change.txt": "worker\n"}])]
        )
        self.assertEqual(worker["status"], "completed")
        task = self.coordinator.inspect_task(task["id"])["task"]
        self._review(task)
        self.coordinator.approve_task(task["id"], "reviewed")
        reviewed = self._tip(task)
        output = Path(task["workspace"]) / "render.out"
        output.write_text("the worker's build output\n")
        (root / "render.out").write_text("the base's file\n")
        self._run_git(root, "add", "-f", "render.out")
        self._run_git(root, "commit", "-qm", "track an output")
        with self.assertRaisesRegex(SafetyError, r"render\.out"):
            self.coordinator.merge_task(task["id"], rebase=True)
        self.assertEqual(output.read_text(), "the worker's build output\n")
        self._assert_untouched(task, reviewed)

    def test_a_signing_configuration_does_not_break_the_replay(self) -> None:
        root, task = self._approved("signing", [{"change.txt": "worker\n"}])
        self._advance_base(root, {"other.txt": "base\n"})
        self._run_git(root, "config", "commit.gpgsign", "true")
        self._run_git(root, "config", "gpg.program", str(Path(self.temp.name) / "no-such-gpg"))
        self.assertEqual(self.coordinator.merge_task(task["id"], rebase=True)["status"], "merged")

    def test_a_base_rewritten_after_a_round_rebased_the_branch_onto_it_refuses(self) -> None:
        root = self.repo("round-rebased")
        project = self.coordinator.register_project("round-rebased", str(root), project_id="round-rebased")
        task = self.coordinator.create_task(project["id"], "commit a change")
        worker = self.coordinator.launch_worker(
            task["id"], [sys.executable, "-c", _COMMIT_SCRIPT, json.dumps([{"change.txt": "worker\n"}])]
        )
        self.assertEqual(worker["status"], "completed")
        task = self.coordinator.inspect_task(task["id"])["task"]
        cut = self._run_git(root, "rev-parse", "HEAD")
        self._advance_base(root, {"secret.txt": "leaked\n"})
        # A later round rebased the branch onto the base holding the secret,
        # so the reviewer's base..branch diff never showed it.
        self._run_git(Path(task["workspace"]), "rebase", "-q", task["base_branch"])
        self._review(task)
        self.coordinator.approve_task(task["id"], "reviewed")
        reviewed = self._tip(task)
        self._run_git(root, "reset", "-q", "--hard", cut)
        self._advance_base(root, {"other.txt": "base\n"})
        with self.assertRaisesRegex(SafetyError, r"review base is not pinned.*--state-changing"):
            self.coordinator.merge_task(task["id"], rebase=True)
        self._assert_untouched(task, reviewed)
        self.assertFalse((root / "secret.txt").exists())

    def test_an_approval_without_its_review_record_refuses_rebase(self) -> None:
        for field in ("review_base", "reviewed_fingerprint"):
            with self.subTest(field):
                root, task = self._approved(f"unrecorded-{field.replace('_', '-')}", [{"change.txt": "worker\n"}])
                reviewed = self._tip(task)
                self._advance_base(root, {"other.txt": "base\n"})
                with self.coordinator.store.locked() as data:
                    del data["tasks"][task["id"]]["approval"][field]
                with self.assertRaisesRegex(SafetyError, r"review base is not pinned.*--state-changing"):
                    self.coordinator.merge_task(task["id"], rebase=True)
                self._assert_untouched(task, reviewed)

    def test_ignored_collisions_fold_case_on_a_case_insensitive_checkout(self) -> None:
        root = self.repo("casefold")
        (root / ".gitignore").write_text("*.out\n")
        (root / "Render.out").write_text("tracked\n")
        self._run_git(root, "add", ".gitignore")
        self._run_git(root, "add", "-f", "Render.out")
        self._run_git(root, "commit", "-qm", "track an output")
        tip = self._run_git(root, "rev-parse", "HEAD")
        self._run_git(root, "rm", "-q", "--cached", "Render.out")
        self._run_git(root, "commit", "-qm", "untrack")
        (root / "Render.out").unlink()
        (root / "render.out").write_text("ignored\n")
        self._run_git(root, "config", "core.ignorecase", "true")
        self.assertEqual(protection._ignored_collisions(root, tip), ["render.out"])

    def test_a_base_rewritten_before_approval_refuses_rather_than_landing_what_review_never_saw(self) -> None:
        root = self.repo("rewritten-early")
        (root / "secret.txt").write_text("leaked\n")
        self._run_git(root, "add", "secret.txt")
        self._run_git(root, "commit", "-qm", "oops")
        project = self.coordinator.register_project("rewritten-early", str(root), project_id="rewritten-early")
        task = self.coordinator.create_task(project["id"], "commit a change")
        worker = self.coordinator.launch_worker(
            task["id"], [sys.executable, "-c", _COMMIT_SCRIPT, json.dumps([{"change.txt": "worker\n"}])]
        )
        self.assertEqual(worker["status"], "completed")
        task = self.coordinator.inspect_task(task["id"])["task"]
        # The reviewer diffed from the cut point, which already held secret.txt,
        # so the review never showed it; then the base dropped it.
        self._review(task)
        self._run_git(root, "reset", "-q", "--hard", "HEAD~1")
        self.coordinator.approve_task(task["id"], "reviewed")
        reviewed = self._tip(task)
        self._advance_base(root, {"other.txt": "base\n"})
        with self.assertRaisesRegex(SafetyError, r"rewritten.*--state-changing"):
            self.coordinator.merge_task(task["id"], rebase=True)
        self._assert_untouched(task, reviewed)
        self.assertFalse((root / "secret.txt").exists())

    def _reviewed_unapproved(self, name: str, *, secret: bool = False):
        root = self.repo(name)
        if secret:
            (root / "secret.txt").write_text("leaked\n")
            self._run_git(root, "add", "secret.txt")
            self._run_git(root, "commit", "-qm", "oops")
        project = self.coordinator.register_project(name, str(root), project_id=name)
        task = self.coordinator.create_task(project["id"], "commit a change")
        worker = self.coordinator.launch_worker(
            task["id"], [sys.executable, "-c", _COMMIT_SCRIPT, json.dumps([{"change.txt": "worker\n"}])]
        )
        self.assertEqual(worker["status"], "completed")
        return root, self.coordinator.inspect_task(task["id"])["task"]

    def _review(self, task: dict) -> str:
        """Resolve and record one review round the way the review loop does."""
        data = self.coordinator.store.load()
        record = data["tasks"][task["id"]]
        adapter = HerdrAdapter(self.coordinator, FakeHerdr())
        base = adapter._review_target(data["projects"][record["project_id"]], record)
        adapter._review_round_tip(record, base)
        return base

    def test_the_recorded_review_base_does_not_follow_refs_moved_after_the_review(self) -> None:
        root, task = self._reviewed_unapproved("review-base")
        reviewed_from = self._review(task)
        self._advance_base(root, {"dropped.txt": "rewritten away\n"})
        self._run_git(root, "reset", "-q", "--hard", "HEAD~1")
        self._advance_base(root, {"other.txt": "base\n"})
        self.coordinator.approve_task(task["id"], "reviewed")
        record = self.coordinator.inspect_task(task["id"])["task"]
        self.assertEqual(record["approval"]["review_base"], reviewed_from)

    def test_an_unpinned_review_base_reset_before_approval_refuses_rather_than_landing_what_review_never_saw(
        self,
    ) -> None:
        for pin in ("missing", "not-an-ancestor"):
            with self.subTest(pin):
                root, task = self._reviewed_unapproved(f"unpinned-{pin}", secret=True)
                with self.coordinator.store.locked() as data:
                    record = data["tasks"][task["id"]]
                    if pin == "missing":
                        record["base_revision"] = None
                    else:
                        record["base_revision"] = self._run_git(
                            root, "commit-tree", "-m", "elsewhere", f"{record['base_revision']}^{{tree}}"
                        )
                # The review fell back to the merge-base, which held secret.txt,
                # so its diff never showed it; then the base dropped it.
                self.assertEqual(self._review(task), self._run_git(root, "rev-parse", "HEAD"))
                self._run_git(root, "reset", "-q", "--hard", "HEAD~1")
                self.coordinator.approve_task(task["id"], "reviewed")
                reviewed = self._tip(task)
                self._advance_base(root, {"other.txt": "base\n"})
                with self.assertRaisesRegex(SafetyError, r"review base is not pinned.*--state-changing"):
                    self.coordinator.merge_task(task["id"], rebase=True)
                self._assert_untouched(task, reviewed)
                self.assertFalse((root / "secret.txt").exists())

    def test_the_replay_is_checked_against_the_fingerprint_recorded_at_approval(self) -> None:
        root, task = self._approved("stored-fingerprint", [{"change.txt": "worker\n"}])
        reviewed = self._tip(task)
        self._advance_base(root, {"other.txt": "base\n"})
        with self.coordinator.store.locked() as data:
            data["tasks"][task["id"]]["approval"]["reviewed_fingerprint"]["patch_id"] = "0" * 40
        with self.assertRaisesRegex(SafetyError, r"no longer carries the patch that was reviewed \(patch_id differ\)"):
            self.coordinator.merge_task(task["id"], rebase=True)
        self._assert_untouched(task, reviewed)

    def test_an_ignored_file_differing_only_in_case_refuses_the_rebase(self) -> None:
        root = self.repo("casefold-merge")
        (root / ".gitignore").write_text("*.out\n")
        self._run_git(root, "add", ".gitignore")
        self._run_git(root, "commit", "-qm", "ignore outputs")
        self._run_git(root, "config", "core.ignorecase", "true")
        project = self.coordinator.register_project("casefold-merge", str(root), project_id="casefold-merge")
        task = self.coordinator.create_task(project["id"], "commit a change")
        worker = self.coordinator.launch_worker(
            task["id"], [sys.executable, "-c", _COMMIT_SCRIPT, json.dumps([{"change.txt": "worker\n"}])]
        )
        self.assertEqual(worker["status"], "completed")
        task = self.coordinator.inspect_task(task["id"])["task"]
        self._review(task)
        self.coordinator.approve_task(task["id"], "reviewed")
        reviewed = self._tip(task)
        output = Path(task["workspace"]) / "render.out"
        output.write_text("the worker's build output\n")
        (root / "Render.out").write_text("the base's file\n")
        self._run_git(root, "add", "-f", "Render.out")
        self._run_git(root, "commit", "-qm", "track an output")
        with self.assertRaisesRegex(SafetyError, r"render\.out"):
            self.coordinator.merge_task(task["id"], rebase=True)
        self.assertEqual(output.read_text(), "the worker's build output\n")
        self._assert_untouched(task, reviewed)

    def test_a_round_rebased_onto_a_base_reset_before_approval_refuses_rather_than_landing_what_review_never_saw(
        self,
    ) -> None:
        root, task = self._reviewed_unapproved("round-rebased-reset")
        cut = self._run_git(root, "rev-parse", "HEAD")
        secret = self._advance_base(root, {"secret.txt": "leaked\n"})
        self._run_git(Path(task["workspace"]), "rebase", "-q", task["base_branch"])
        # The review diffed from the base holding the secret, so it never
        # showed it; then the base dropped it, so the pin reads as an ancestor
        # nothing advanced past. Only the review's own record tells them apart.
        self.assertEqual(self._review(task), secret)
        self._run_git(root, "reset", "-q", "--hard", cut)
        self.coordinator.approve_task(task["id"], "reviewed")
        reviewed = self._tip(task)
        self.assertIsNone(self.coordinator.inspect_task(task["id"])["task"]["approval"]["review_base"])
        self._advance_base(root, {"other.txt": "base\n"})
        with self.assertRaisesRegex(SafetyError, r"review base is not pinned.*--state-changing"):
            self.coordinator.merge_task(task["id"], rebase=True)
        self._assert_untouched(task, reviewed)
        self.assertFalse((root / "secret.txt").exists())

    def test_an_approval_of_a_revision_no_review_recorded_refuses_rebase(self) -> None:
        root, task = self._reviewed_unapproved("unreviewed-revision")
        self._review(task)
        workspace = Path(task["workspace"])
        (workspace / "late.txt").write_text("after the review\n")
        self._run_git(workspace, "add", "late.txt")
        self._run_git(workspace, "commit", "-qm", "unreviewed")
        self.coordinator.approve_task(task["id"], "reviewed")
        reviewed = self._tip(task)
        self.assertIsNone(self.coordinator.inspect_task(task["id"])["task"]["approval"]["review_base"])
        self._advance_base(root, {"other.txt": "base\n"})
        with self.assertRaisesRegex(SafetyError, r"review base is not pinned.*--state-changing"):
            self.coordinator.merge_task(task["id"], rebase=True)
        self._assert_untouched(task, reviewed)
