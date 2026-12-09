"""Approval holds, standing grants, the authority boundary and safety rules."""

from __future__ import annotations

import contextlib
import io
import os
import json
import re
import signal
import subprocess
import sys
from pathlib import Path
from unittest import mock

from helm import cli
from helm.core import (
    CORE_SAFETY_RULES,
    PROTECTED_ACTIONS,
    ROLE_RULES,
    core_safety_rules,
    Coordinator,
    HelmError,
    SafetyError,
    StateStore,
    inside,
    worker_environment,
)
from helm.herdr import HerdrAdapter

from tests.support import FakeHerdr, HelmTestCase, REPO_ROOT, SHIPPED_DOMAINS


class ApprovalTests(HelmTestCase):
    def _paused_on_approval(
        self,
        name: str,
        action: str = "publish",
        *,
        execution: str = "external",
        artifact: str = "",
    ) -> tuple[dict, dict, dict]:
        """A live worker paused on a protected action, mid-task."""
        root = self.repo(name)
        project = self.coordinator.register_project(name, str(root), project_id=name)
        task = self.coordinator.create_task(project["id"], "produce and publish it")
        worker = self.coordinator.prepare_external_worker(
            task["id"], [sys.executable, "-c", ""], execution=execution
        )
        self.commit_on_task_branch(task, "the thing to publish")
        # A standard task's branch is published only after an independent
        # review approved this tip; these tests are about the hold after that.
        self.pass_review(task)
        if artifact:
            (Path(task["workspace"]) / artifact).write_bytes(b"approved bytes")
            self.coordinator.record_worker_message(
                worker["id"], "artifact", "render", payload={"path": artifact}
            )
        self.coordinator.record_worker_message(
            worker["id"],
            "approval-needed",
            f"ready to {action} the rendered file",
            payload={"action": action},
        )
        return project, task, worker

    def _hold(self, task_id: str) -> dict:
        record = self.coordinator.inspect_task(task_id)["task"]
        return self.coordinator.latest_hold(record) or {}

    def _stage(self, workspace: Path, name: str, text: str) -> None:
        (workspace / name).write_text(text, encoding="utf-8")
        subprocess.run(["git", "-C", str(workspace), "add", name], check=True)

    def _write_delivered(self, workspace: Path, text: str) -> None:
        out = workspace / "out"
        out.mkdir(exist_ok=True)
        (out / "render.bin").write_text(text, encoding="utf-8")

    def test_core_safety_rules_require_delegation_and_project_isolation(self) -> None:
        rules = core_safety_rules("worker").lower()
        self.assertIn("delegated worker", rules)
        self.assertIn("do not delegate it onward", rules)
        self.assertIn("keep this project's knowledge isolated", rules)
        self.assertIn("never import another project's", rules)

    def test_every_role_is_told_to_write_removals_the_safety_check_can_resolve(self) -> None:
        # Claude Code's built-in rm check fires even under bypassPermissions,
        # prompts in a pane nobody watches, and refuses after two minutes. The
        # rule names the three shapes that trip it and the rewrites that do not.
        for role in ("worker", "foreman", "reviewer"):
            rules = core_safety_rules(role)
            self.assertIn("Write every removal so its target can be read", rules)
            for shape in ("rm -f $D/*.docx", "cd dir; rm -f *", "sh -c"):
                self.assertIn(shape, rules)
            self.assertIn('"${D:?}"/*.docx', rules)
            self.assertIn("literal absolute path inside your worktree", rules)
            # How a removal is written, never what may be removed.
            self.assertIn("never what you may\n  remove: the protected-deletion rule above still holds", rules)
        protected = CORE_SAFETY_RULES.index("Protected deletion is deletion that reaches outside")
        self.assertLess(protected, CORE_SAFETY_RULES.index("Write every removal"))

    def test_each_role_reads_its_own_identity_above_one_shared_rule_set(self) -> None:
        # A lead used to open on "do the work here, do not delegate it onward"
        # directly above a brief forbidding it to do the work.
        self.assertNotIn("delegated worker", CORE_SAFETY_RULES)
        self.assertNotIn("do not delegate it onward", CORE_SAFETY_RULES)
        identities = {
            "worker": "delegated worker",
            "foreman": "You are a task lead",
            "reviewer": "independent reviewer",
        }
        self.assertEqual(set(ROLE_RULES), set(identities))
        body = CORE_SAFETY_RULES.split("\n", 1)[1]
        for role, identity in identities.items():
            rules = core_safety_rules(role)
            self.assertTrue(rules.startswith(CORE_SAFETY_RULES.split("\n", 1)[0] + "\n- "))
            self.assertIn(identity, rules.split("- Work only in the assigned project")[0])
            self.assertTrue(rules.endswith(body), role)
            for other, other_identity in identities.items():
                if other != role:
                    self.assertNotIn(other_identity, rules, (role, other))
        self.assertIn("do not do the work yourself", core_safety_rules("foreman"))
        self.assertIn("no task worktree", core_safety_rules("foreman"))
        self.assertIn("read-only", core_safety_rules("reviewer"))
        self.assertEqual(core_safety_rules(None), core_safety_rules("worker"))

        root = self.repo("roles")
        project = self.coordinator.register_project("Roles", str(root), project_id="roles")
        lead = self.coordinator.create_foreman_task(project["id"])
        composed = self.coordinator._context(project, lead, "w-lead")
        self.assertEqual(composed["context_sections"][0]["content"], core_safety_rules("foreman"))
        self.assertNotIn("delegated worker", composed["context_sections"][0]["content"])

        reviewing = self.coordinator._worker_prompt(
            project, {**lead, "role": "reviewer", "brief": "review it"}, Path("c.json")
        )
        self.assertIn("independent reviewer", reviewing)
        self.assertNotIn("work only in the assigned worktree", reviewing)
        ticketed = self.coordinator._worker_prompt(
            project, {**lead, "ticket": "ABC-12"}, Path("c.json")
        )
        self.assertTrue(ticketed.startswith("You are the task lead for ABC-12 in project roles"))

    def test_deleting_inside_the_assigned_worktree_is_work_not_a_protected_action(
        self,
    ) -> None:
        """Unqualified "do not delete" stalls ordinary file edits.

        A worker replacing a file, or clearing a temporary one it made for this
        task, read the protected list and asked -- which is a silent stall,
        because nobody reads a worker's session. The boundary is *where* the
        deletion reaches, not the word.
        """
        root = self.repo("deletescope")
        project = self.coordinator.register_project(
            "Delete scope", str(root), project_id="deletescope"
        )
        task = self.coordinator.create_task(project["id"], "replace a module")
        worker = self.coordinator.prepare_external_worker(
            task["id"], [sys.executable, "-c", ""]
        )
        composed = json.loads(Path(worker["context_file"]).read_text(encoding="utf-8"))
        safety = composed["context_sections"][0]
        self.assertEqual(safety["kind"], "core-safety")
        rules = self._flat(safety["content"])
        self.assertEqual(safety["content"], core_safety_rules("worker"))

        # In scope: the work itself, stated so a worker does not ask.
        self.assertIn(
            "If your role has a task worktree, creating, editing, renaming, "
            "moving, and removing files inside it",
            rules,
        )
        self.assertIn("is ordinary implementation work", rules)
        self.assertIn("a temporary file you made for this task", rules)
        # Out of scope: unchanged, and still explicitly a human's.
        self.assertIn("Protected deletion is deletion that reaches outside", rules)
        for external in (
            "an external or remote resource",
            "a worktree",
            "coordinator or user state",
            "another project",
        ):
            self.assertIn(external, rules, external)
        self.assertIn("Those still require a human", rules)
        # The protected set itself is untouched by any of this wording.
        self.assertIn("delete", PROTECTED_ACTIONS)

    def test_agents_md_states_the_same_deletion_boundary_as_the_safety_rules(
        self,
    ) -> None:
        """Two documents, one boundary: drift here is how a rule stops meaning one thing."""
        agents = self._flat((REPO_ROOT / "AGENTS.md").read_text(encoding="utf-8"))
        self.assertIn("removing or renaming a file *inside* that worktree", agents)
        self.assertIn(
            "Protected deletion means deletion reaching outside the assigned task", agents
        )
        # The escalation list keeps deletion on it.
        self.assertIn("merge, push, publish, delete", agents)

    def test_local_merge_requires_approval_and_fast_forwards(self) -> None:
        root = self.repo("merge")
        project = self.coordinator.register_project("Merge", str(root), project_id="merge")
        task = self.coordinator.create_task(project["id"], "commit a change")
        code = (
            "from pathlib import Path; import subprocess; "
            "Path('change.txt').write_text('worker'); "
            "subprocess.run(['git','add','change.txt'],check=True); "
            "subprocess.run(['git','commit','-m','worker change'],check=True)"
        )
        worker = self.coordinator.launch_worker(task["id"], [sys.executable, "-c", code])
        self.assertEqual(worker["status"], "completed")
        with self.assertRaises(SafetyError):
            self.coordinator.merge_task(task["id"])
        self.coordinator.approve_task(task["id"], "reviewed")
        merged = self.coordinator.merge_task(task["id"])
        self.assertEqual(merged["status"], "merged")
        self.assertEqual((root / "change.txt").read_text(), "worker")

    def test_a_standing_grant_approves_in_advance_and_records_its_authority(self) -> None:
        root, project, task = self._completed_task_awaiting_approval("granted")
        grant = self.coordinator.grant_approval(
            "merge", project_id=project["id"], note="routine task-branch merges for this project"
        )
        self.assertEqual(
            self.coordinator.approval_grant_for("merge", project["id"])["id"], grant["id"]
        )
        approved = self.coordinator.approve_task(task["id"], "", grant_id=grant["id"])
        # The grant is the recorded authority, and the binding to an immutable
        # revision is exactly the same as a person approving in the moment.
        self.assertEqual(approved["approval"]["grant_id"], grant["id"])
        self.assertTrue(approved["approval"]["tree"])
        merged = self.coordinator.merge_task(task["id"])
        self.assertEqual(merged["status"], "merged")
        self.assertEqual((root / "change.txt").read_text(), "worker")

    def test_a_grant_never_widens_beyond_the_scope_a_human_wrote(self) -> None:
        _, project, task = self._completed_task_awaiting_approval("scoped")
        other = self.repo("elsewhere")
        self.coordinator.register_project("Elsewhere", str(other), project_id="elsewhere")
        # Scoped to a different project: says nothing about this one.
        elsewhere = self.coordinator.grant_approval(
            "merge", project_id="elsewhere", note="only that project"
        )
        self.assertIsNone(self.coordinator.approval_grant_for("merge", project["id"]))
        with self.assertRaisesRegex(SafetyError, r"scoped to project elsewhere"):
            self.coordinator.approve_task(task["id"], grant_id=elsewhere["id"])
        # Granting one action never grants another.
        publish = self.coordinator.grant_approval("publish", note="channel uploads are fine")
        self.assertIsNone(self.coordinator.approval_grant_for("merge", project["id"]))
        with self.assertRaisesRegex(SafetyError, r"covers publish, not merge"):
            self.coordinator.approve_task(task["id"], grant_id=publish["id"])
        # An invented grant id is an error, not an absent grant quietly
        # falling back to approving anyway.
        with self.assertRaisesRegex(HelmError, r"unknown approval grant"):
            self.coordinator.approve_task(task["id"], grant_id="g-invented")
        # A grant must say why it exists, and cannot name an unknown action.
        with self.assertRaisesRegex(HelmError, r"requires --note"):
            self.coordinator.grant_approval("merge", note="   ")
        with self.assertRaisesRegex(HelmError, r"protected action must be one of"):
            self.coordinator.grant_approval("anything", note="everything")

    def test_revoking_a_grant_stops_it_approving_anything_further(self) -> None:
        _, project, task = self._completed_task_awaiting_approval("revoked")
        grant = self.coordinator.grant_approval("merge", note="temporary while I am away")
        self.coordinator.revoke_approval_grant(grant["id"], "back now")
        self.assertIsNone(self.coordinator.approval_grant_for("merge", project["id"]))
        self.assertEqual(self.coordinator.list_approval_grants(), [])
        # Revocation is the point of a standing grant being revocable: a
        # withdrawn one must not still approve.
        with self.assertRaisesRegex(SafetyError, r"was revoked"):
            self.coordinator.approve_task(task["id"], grant_id=grant["id"])
        # It stays visible as provenance for what was once permitted.
        history = self.coordinator.list_approval_grants(include_revoked=True)
        self.assertEqual([entry["id"] for entry in history], [grant["id"]])
        self.assertEqual(history[0]["revoked_note"], "back now")

    def test_a_worker_and_a_project_file_can_never_create_a_grant(self) -> None:
        root = self.repo("no-self-grant")
        settings = root / ".helm"
        settings.mkdir()
        # A project file is guidance; it has no path to authority.
        (settings / "project.json").write_text(
            json.dumps({"approval_grants": [{"action": "merge"}], "approvals": "all"})
        )
        project = self.coordinator.register_project("NoSelf", str(root), project_id="no-self-grant")
        task = self.coordinator.create_task(project["id"], "try to self-approve")
        worker = self.coordinator.launch_worker(
            task["id"], [sys.executable, "-c", ""], wait=False
        )
        # The strongest thing a worker can say about approval is still only a
        # message. It cannot ask for a merge at all, and a request it may make
        # pauses the task and stops there.
        with self.assertRaisesRegex(HelmError, r"merging is Helm's own operation"):
            self.coordinator.record_worker_message(
                worker["id"], "approval-needed", "please grant merge for everything",
                payload={"action": "merge"},
            )
        self.pass_review(task)
        self.coordinator.record_worker_message(
            worker["id"], "approval-needed", "publish the build",
            payload={"action": "publish"},
        )
        self.assertEqual(
            self.coordinator.inspect_task(task["id"])["task"]["status"], "approval-needed"
        )
        self.assertEqual(self.coordinator.list_approval_grants(), [])
        self.assertIsNone(self.coordinator.approval_grant_for("merge", project["id"]))

    def test_an_approval_pause_keeps_its_worker_live_and_finishes_after_release(self) -> None:
        """The whole loop: pause, decision, delivery, pre-action gate, outcome."""
        project, task, worker = self._paused_on_approval("paused")
        hold = self._hold(task["id"])
        self.assertEqual(hold["status"], "waiting")
        self.assertEqual(hold["action"], "publish")
        self.assertEqual(hold["worker_id"], worker["id"])
        # A pause is not a failure. The session is sitting there waiting.
        live = self.coordinator.store.load()["workers"][worker["id"]]
        self.assertEqual(live["status"], "running")
        self.assertIsNone(live["ended_at"])
        health = {e["worker_id"]: e for e in self.coordinator.worker_health()}
        self.assertEqual(health[worker["id"]]["verdict"], "awaiting-approval")
        # And it stays addressable, exactly as it was before it asked.
        self.coordinator.record_worker_message(worker["id"], "answer", "looking at it")
        still = self.coordinator.record_worker_message(
            worker["id"], "status", "waiting on the commander"
        )
        self.assertEqual(still["status"], "approval-needed")

        released = self.coordinator.release_task_hold(
            task["id"], action="publish", note="channel upload agreed", confirm=True
        )
        # A decision is not a delivery: the task stays paused until the session
        # itself spends the authorization.
        self.assertEqual(released["status"], "approval-needed")
        self.assertEqual(released["hold"]["status"], "authorized-pending-delivery")
        authorization = released["hold"]["authorization"]
        self.assertTrue(authorization["ticket"])
        self.assertIsNone(authorization["ticket_consumed_at"])
        self.assertEqual(authorization["snapshot"]["branch"], task["branch"])

        started = self.coordinator.start_authorized_action(worker["id"])
        self.assertEqual(started["action"], "publish")
        self.assertEqual(started["status"], "in-flight")
        self.assertEqual(
            self.coordinator.inspect_task(task["id"])["task"]["status"], "running"
        )
        # One use only.
        with self.assertRaisesRegex(SafetyError, r"already been used"):
            self.coordinator.start_authorized_action(worker["id"])

        finished = self.coordinator.record_worker_message(
            worker["id"], "result", "published it",
            payload={"receipt": "remote-object-1"},
        )
        self.assertEqual(finished["status"], "completed")
        closed = self._hold(task["id"])
        self.assertEqual(closed["status"], "closed")
        self.assertEqual(closed["outcome"]["receipts"], ["remote-object-1"])
        self.assertEqual(
            self.coordinator.store.load()["workers"][worker["id"]]["status"], "completed"
        )
        situation = " ".join(
            entry["text"]
            for entry in self.coordinator.project_status(project["id"])["situation"]
        )
        self.assertIn("authorized publish", situation)
        self.assertIn("published it", situation)

    def test_changed_content_breaks_the_binding_even_when_git_status_does_not(self) -> None:
        """DEFECT 1: the binding hashed status text, so bytes could change freely.

        Rewriting an already-untracked file leaves `git status --porcelain`
        byte-identical. The probe published different bytes than the ones the
        commander approved and the hold closed as valid.
        """
        project, task, worker = self._paused_on_approval("bytes", artifact="render.bin")
        self.coordinator.release_task_hold(task["id"], action="publish", confirm=True)
        approved = self._hold(task["id"])["authorization"]["snapshot"]
        self.assertTrue(approved["artifacts"])
        self.assertTrue(approved["untracked"])

        artifact = Path(task["workspace"]) / "render.bin"
        before = subprocess.run(
            ["git", "-C", str(task["workspace"]), "status", "--porcelain=v1",
             "--untracked-files=all"],
            check=True, text=True, capture_output=True,
        ).stdout
        artifact.write_bytes(b"different unapproved bytes!!")
        after = subprocess.run(
            ["git", "-C", str(task["workspace"]), "status", "--porcelain=v1",
             "--untracked-files=all"],
            check=True, text=True, capture_output=True,
        ).stdout
        # The old signal genuinely cannot see this change.
        self.assertEqual(before, after)

        # The pre-action gate can, and it refuses before anything is published.
        with self.assertRaisesRegex(SafetyError, r"do not act"):
            self.coordinator.start_authorized_action(worker["id"])
        stopped = self._hold(task["id"])
        self.assertEqual(stopped["status"], "invalidated")
        self.assertIsNone(stopped["authorization"]["ticket_consumed_at"])
        self.assertEqual(
            self.coordinator.inspect_task(task["id"])["task"]["status"], "approval-needed"
        )

    def test_every_kind_of_content_change_is_bound(self) -> None:
        """Dirty-to-dirty, staged-to-staged, ignored delivery output, artifact set."""
        cases = {
            "dirty": lambda w: (w / "change.txt").write_text("edited", encoding="utf-8"),
            "staged": lambda w: self._stage(w, "staged.txt", "one"),
            "ignored": lambda w: self._write_delivered(w, "second"),
        }
        for name, mutate in cases.items():
            with self.subTest(change=name):
                project, task, worker = self._paused_on_approval(f"bound-{name}")
                workspace = Path(task["workspace"])
                if name == "staged":
                    self._stage(workspace, "staged.txt", "zero")
                if name == "ignored":
                    (workspace / ".gitignore").write_text("out/\n", encoding="utf-8")
                    subprocess.run(["git", "-C", str(workspace), "add", ".gitignore"], check=True)
                    subprocess.run(
                        ["git", "-C", str(workspace), "commit", "-qm", "ignore out"], check=True
                    )
                    self._write_delivered(workspace, "first")
                    (workspace / ".helm").mkdir(exist_ok=True)
                    (workspace / ".helm" / "project.json").write_text(
                        json.dumps({"deliver": ["out"]}), encoding="utf-8"
                    )
                    settings = Path(project["root"]) / ".helm"
                    settings.mkdir(exist_ok=True)
                    (settings / "project.json").write_text(
                        json.dumps({"deliver": ["out"]}), encoding="utf-8"
                    )
                # Re-request so the snapshot covers the pre-mutation state; a
                # setup commit above moved the tip, so it is reviewed again.
                self.pass_review(task)
                self.coordinator.record_worker_message(
                    worker["id"], "approval-needed", "ready", payload={"action": "publish"}
                )
                self.coordinator.release_task_hold(
                    task["id"], action="publish", confirm=True
                )
                mutate(workspace)
                with self.assertRaisesRegex(SafetyError, r"do not act"):
                    self.coordinator.start_authorized_action(worker["id"])

    def test_filing_evidence_does_not_cancel_the_approval_it_waits_on(self) -> None:
        """Declared artifacts are outputs ABOUT the work, not the work.

        Binding them made the behaviour the rest of Helm asks for cancel the
        authorization it was waiting on -- observed twice in ten minutes on one
        push, same commit both times, only the artifact count moving 3 -> 6.
        It can loop: each refusal prompts a report, each report invalidates the
        next approval.
        """
        project, task, worker = self._paused_on_approval("evidence")
        self.coordinator.release_task_hold(task["id"], action="publish", confirm=True)
        before = len(self._hold(task["id"])["snapshot"]["artifacts"])

        # `change.txt` is already committed and does not move. Declaring it as
        # an artifact is a change to the RECORD, not to the tree.
        self.coordinator.record_worker_message(
            worker["id"], "artifact", "the change", payload={"path": "change.txt"}
        )
        self.assertEqual(
            len(self.coordinator._snapshot_now(task["id"])["artifacts"]), before + 1
        )

        started = self.coordinator.start_authorized_action(worker["id"])
        self.assertEqual(started["action"], "publish")

    def test_rewriting_an_approved_artifact_still_refuses(self) -> None:
        """The hole the first version of the artifact fix opened.

        Taking artifacts out of the binding stopped filing evidence from
        cancelling an approval -- and reopened the exact failure the content
        binding exists to close. An IGNORED file outside a declared delivery
        folder is invisible to every other component: `ls-files --others
        --exclude-standard` skips it and `git diff HEAD` never sees it. So its
        bytes could be rewritten under an approval and nothing would notice,
        which is the original comment's own words: "the authorization to
        publish one file silently covered a different one".
        """
        project, task, worker = self._paused_on_approval("tamper")
        workspace = Path(task["workspace"])
        # Ignored, so no other part of the snapshot can see it.
        (workspace / ".gitignore").write_text("render.bin\n", encoding="utf-8")
        (workspace / "render.bin").write_bytes(b"approved bytes")
        for command in (
            ["git", "-C", str(workspace), "add", ".gitignore"],
            ["git", "-C", str(workspace), "commit", "-qm", "ignore the render"],
        ):
            subprocess.run(command, check=True)
        self.coordinator.record_worker_message(
            worker["id"], "artifact", "render", payload={"path": "render.bin"}
        )
        # Prove the premise: the other components cannot see this file at all.
        snapshot = self.coordinator._snapshot_now(task["id"])
        self.assertNotIn("render.bin", [e["path"] for e in snapshot["untracked"]])
        self.assertIn("render.bin", [e["path"] for e in snapshot["artifacts"]])

        self.pass_review(task)
        self.coordinator.record_worker_message(
            worker["id"], "approval-needed", "ready", payload={"action": "publish"}
        )
        self.coordinator.release_task_hold(task["id"], action="publish", confirm=True)

        # Every byte rewritten, nothing else touched.
        (workspace / "render.bin").write_bytes(b"different bytes")
        with self.assertRaises(SafetyError) as caught:
            self.coordinator.start_authorized_action(worker["id"])
        self.assertIn("artifact", str(caught.exception))

    def test_a_refusal_names_the_component_that_moved(self) -> None:
        """A refusal that misdescribes itself teaches distrust of correct ones.

        It printed the requested revision and the current one, which are
        IDENTICAL whenever the tree moved rather than the commit. A reader
        compares two matching hashes and concludes the refusal is wrong; it
        cost a full investigation to find 36 files staged in the index.
        """
        project, task, worker = self._paused_on_approval("named")
        workspace = Path(task["workspace"])
        revision = self._hold(task["id"])["snapshot"]["revision"]

        # Staged, not committed: the commit is unchanged on both sides.
        (workspace / "staged.txt").write_text("staged", encoding="utf-8")
        subprocess.run(["git", "-C", str(workspace), "add", "staged.txt"], check=True)
        with self.assertRaises(SafetyError) as caught:
            self.coordinator.release_task_hold(task["id"], action="publish", confirm=True)
        message = str(caught.exception)
        self.assertIn("the staged index", message)
        self.assertNotIn(revision, message)

    def test_an_authorization_that_arrived_is_not_reported_as_undelivered(self) -> None:
        """"Authorized", "the session has it" and "it spent it" are three facts.

        The verdict read the first as all three: a hold stays
        `authorized-pending-delivery` until action-start consumes it, so an
        authorization that HAD arrived still said "has not reached it" -- wrong
        on nine of eleven occurrences. Each one sent the commander to re-release
        a decision that had landed, which mints a second authorization record
        for one decision in the audit trail meant to be the cleanest thing here.
        """
        project, task, worker = self._paused_on_approval("arrived")

        def verdict_for() -> dict:
            return {
                entry["worker_id"]: entry
                for entry in self.coordinator.worker_health(liveness=lambda _w: True)
            }[worker["id"]]

        self.assertEqual(verdict_for()["verdict"], "awaiting-approval")

        self.coordinator.release_task_hold(task["id"], action="publish", confirm=True)
        # Authorized, but nothing has told the session yet.
        entry = verdict_for()
        self.assertEqual(entry["verdict"], "authorized-undelivered")
        self.assertIn("has not reached the session", entry["detail"])

        # Once it has arrived, the thing waiting is the session spending it.
        self.coordinator.mark_hold_delivered(task["id"], delivered=True)
        entry = verdict_for()
        self.assertEqual(entry["verdict"], "authorized-unspent")
        self.assertIn("the session has it", entry["detail"])
        self.assertNotIn("has not reached", entry["detail"])
        self.assertIn("action-start", entry["detail"])

    def test_a_session_can_take_back_its_own_unspent_request(self) -> None:
        """Every other exit from an open hold costs a root intervention.

        The one that existed -- `helm approval repair` -- abandons the hold and
        FAILS the task, including a task whose work was delivered. So a worker
        told to stand down while holding an unspent request had nothing to do
        and no way to say so. Withdrawing a request authorizes nothing; it
        leaves strictly less permission than before.
        """
        project, task, worker = self._paused_on_approval("withdraw")
        self.assertEqual(self._hold(task["id"])["status"], "waiting")

        with mock.patch.dict(os.environ, {"HELM_WORKER_ID": worker["id"]}):
            withdrawn = self.coordinator.withdraw_task_hold(
                worker["id"], reason="told to stand down"
            )
        self.assertEqual(withdrawn["action"], "publish")
        hold = self._hold(task["id"])
        self.assertEqual(hold["status"], "abandoned")
        self.assertIsNone(hold["authorization"])
        # The task is answerable again, not failed: the session is still live
        # and still holds the work.
        self.assertEqual(
            self.coordinator.store.load()["tasks"][task["id"]]["status"], "running"
        )
        # And it can now file what it was trying to say.
        self.coordinator.record_worker_message(worker["id"], "result", "stood down")
        self.assertEqual(
            self.coordinator.store.load()["tasks"][task["id"]]["status"], "completed"
        )

    def test_withdrawing_is_refused_for_another_session_and_for_a_spent_hold(self) -> None:
        # Cancelling somebody else's pending decision is a way to make the
        # commander's answer land on nothing.
        project, task, worker = self._paused_on_approval("withdraw-bounds")
        other = self.coordinator.create_task(project["id"], "some other work")
        stranger = self.coordinator.prepare_external_worker(
            other["id"], [sys.executable, "-c", ""], execution="external"
        )
        with mock.patch.dict(os.environ, {"HELM_WORKER_ID": stranger["id"]}):
            with self.assertRaisesRegex(SafetyError, r"may withdraw its approval request"):
                self.coordinator.withdraw_task_hold(worker["id"])

        # Nor by naming the session that asked while running under another's
        # process: the lineage the stranger cannot shed decides, not the marker.
        with self.coordinator.store.locked() as data:
            data["workers"][stranger["id"]]["pid"] = os.getpid()
        with mock.patch.dict(os.environ, {"HELM_WORKER_ID": worker["id"]}):
            with self.assertRaisesRegex(SafetyError, rf"under worker {stranger['id']}"):
                self.coordinator.withdraw_task_hold(worker["id"])
        self.assertEqual(self._hold(task["id"])["status"], "waiting")
        with self.coordinator.store.locked() as data:
            data["workers"][stranger["id"]]["pid"] = None

        # An in-flight hold is reported, not withdrawn: the action may already
        # have happened, and abandoning the record would hide it.
        self.coordinator.release_task_hold(task["id"], action="publish", confirm=True)
        self.coordinator.start_authorized_action(worker["id"])
        self.assertEqual(self._hold(task["id"])["status"], "in-flight")
        with mock.patch.dict(os.environ, {"HELM_WORKER_ID": worker["id"]}):
            with self.assertRaisesRegex(SafetyError, r"in flight"):
                self.coordinator.withdraw_task_hold(worker["id"])

    def test_a_change_between_request_and_release_is_never_silently_rebound(self) -> None:
        """DEFECT 2: release built a fresh binding and authorized a newer revision."""
        project, task, worker = self._paused_on_approval("rebind")
        requested = self._hold(task["id"])["snapshot"]["revision"]
        self.commit_on_task_branch(task, "changed while the commander was deciding")

        with self.assertRaisesRegex(SafetyError, r"changed after it asked"):
            self.coordinator.release_task_hold(
                task["id"], action="publish", confirm=True
            )
        hold = self._hold(task["id"])
        # Nothing authorized, and the stale request is not left waiting either.
        self.assertEqual(hold["status"], "abandoned")
        self.assertIsNone(hold["authorization"])
        self.assertEqual(hold["snapshot"]["revision"], requested)
        kinds = [m["kind"] for m in self.coordinator.inspect_task(task["id"])["messages"]]
        self.assertIn("approval-invalidated", kinds)
        # And the worker can ask again for the state that now exists, once that
        # state has been reviewed in its turn.
        self.pass_review(task)
        self.coordinator.record_worker_message(
            worker["id"], "approval-needed", "ready now", payload={"action": "publish"}
        )
        self.assertNotEqual(self._hold(task["id"])["snapshot"]["revision"], requested)

    def test_an_approval_request_must_name_one_exact_action(self) -> None:
        """DEFECT 3: an unspecified request let the commander authorize anything."""
        root = self.repo("exact")
        project = self.coordinator.register_project("Exact", str(root), project_id="exact")
        task = self.coordinator.create_task(project["id"], "ask for something")
        worker = self.coordinator.prepare_external_worker(
            task["id"], [sys.executable, "-c", ""]
        )
        with self.assertRaisesRegex(HelmError, r"must name the exact protected action"):
            self.coordinator.record_worker_message(
                worker["id"], "approval-needed", "unspecified protected request"
            )
        with self.assertRaisesRegex(HelmError, r"must name the exact protected action"):
            self.coordinator.record_worker_message(
                worker["id"], "approval-needed", "vague", payload={"action": "anything"}
            )
        # No hold, so nothing is releasable in the first place.
        self.assertEqual(
            self.coordinator.inspect_task(task["id"])["task"]["status"], "running"
        )
        with self.assertRaisesRegex(HelmError, r"not waiting on an approval"):
            self.coordinator.release_task_hold(
                task["id"], action="delete", confirm=True
            )
        # `merge` is refused where it is asked for, not left as a dead hold.
        with self.assertRaisesRegex(HelmError, r"merging is Helm's own operation"):
            self.coordinator.record_worker_message(
                worker["id"], "approval-needed", "merge it", payload={"action": "merge"}
            )
        self.assertIsNone(
            self.coordinator.task_hold(self.coordinator.inspect_task(task["id"])["task"])
        )
        # The status route cannot open a hold either: it can never name an action.
        with self.assertRaisesRegex(HelmError, r"--type approval-needed --action"):
            self.coordinator.record_worker_message(
                worker["id"], "status", "pausing", requested_status="approval-needed"
            )

    def test_a_process_worker_is_not_resumable_and_repair_makes_it_cleanable(self) -> None:
        """DEFECT 4: the no-Herdr fallback stranded a task nothing could release."""
        root = self.repo("fallback")
        project = self.coordinator.register_project(
            "Fallback", str(root), project_id="fallback"
        )
        task = self.coordinator.create_task(project["id"], "publish from a process")
        # The branch it would publish is reviewed before the worker asks.
        self.coordinator.allocate_task(task["id"])
        self.pass_review(task)
        code = (
            "import json; print(json.dumps({'helm': 1, 'type': 'approval-needed', "
            "'text': 'publish now', 'payload': {'action': 'publish'}}))"
        )
        worker = self.coordinator.launch_worker(
            task["id"], [sys.executable, "-c", code], wait=True
        )
        # The stdout protocol path is the same intake as a direct push, so the
        # request reached the project's own record instead of vanishing.
        situation = " ".join(
            entry["text"]
            for entry in self.coordinator.project_status(project["id"])["situation"]
        )
        self.assertIn("publish now", situation)
        current = self.coordinator.inspect_task(task["id"])["task"]
        # Its session ended, so no hold survives it and the task is not parked
        # in permanent approval-needed residue.
        self.assertEqual(worker["status"], "completed")
        self.assertEqual(current["status"], "failed")
        self.assertEqual(self._hold(task["id"])["status"], "abandoned")
        with self.assertRaisesRegex(HelmError, r"not waiting on an approval"):
            self.coordinator.release_task_hold(
                task["id"], action="publish", confirm=True
            )
        # Cleanup is possible, which is what "no residue" has to mean.
        cleaned = self.coordinator.cleanup_task(task["id"], delete_branch=True)
        self.assertTrue(cleaned["workspace_removed"])

    def test_a_live_process_worker_refuses_release_without_spending_it(self) -> None:
        """A print-mode session cannot be told, so nothing is authorized into it."""
        project, task, worker = self._paused_on_approval("noinput", execution="process")
        with self.assertRaisesRegex(SafetyError, r"no input channel"):
            self.coordinator.release_task_hold(
                task["id"], action="publish", confirm=True
            )
        # Untouched: an authorization nobody can deliver must not be spent.
        self.assertEqual(self._hold(task["id"])["status"], "waiting")
        repaired = self.coordinator.repair_task_hold(task["id"], session_live=False)
        self.assertEqual(repaired["outcome"], "abandoned")
        self.assertEqual(
            self.coordinator.inspect_task(task["id"])["task"]["status"], "failed"
        )

    def test_an_undelivered_authorization_stays_pending_and_is_retryable(self) -> None:
        """DEFECT 5: a failed delivery resumed the task and closed the escalation."""
        project, task, worker = self._paused_on_approval("undelivered")
        argv = [
            "--state-dir", str(self.state.directory), "approval", "release",
            task["id"], "--action", "publish", "--confirm",
        ]
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            # No Herdr in the suite, so delivery cannot succeed.
            self.assertEqual(cli.main(argv), 1)
        self.assertIn("NOT delivered", output.getvalue())
        hold = self._hold(task["id"])
        self.assertEqual(hold["status"], "authorized-pending-delivery")
        self.assertIsNone(hold["delivery"]["delivered_at"])
        self.assertIsNone(hold["delivery"]["acknowledged_at"])
        # The task is still paused and the escalation is still open, because
        # nobody has been told anything.
        self.assertEqual(
            self.coordinator.inspect_task(task["id"])["task"]["status"], "approval-needed"
        )
        self.assertTrue(
            [e for e in self.coordinator.open_escalations() if e["task_id"] == task["id"]]
        )
        # Retrying is a delivery attempt, not a second decision.
        first = hold["authorization"]["ticket"]
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(argv), 1)
        retried = self._hold(task["id"])
        self.assertEqual(retried["authorization"]["ticket"], first)
        self.assertEqual(retried["delivery"]["attempts"], 2)
        self.assertEqual(
            len([
                m for m in self.coordinator.inspect_task(task["id"])["messages"]
                if m["kind"] == "approval"
            ]),
            1,
        )
        # It is still usable by the session it was meant for.
        self.coordinator.start_authorized_action(worker["id"])
        self.assertEqual(self._hold(task["id"])["status"], "in-flight")

    def test_a_finished_authorized_action_leaves_no_stale_attention(self) -> None:
        """DEFECT 6: the approval item and its pane evidence stayed open forever."""
        project, task, worker = self._paused_on_approval("attention")
        opened = self.coordinator.project_status(project["id"])
        self.assertTrue(
            [i for i in opened["action_items"] if "Authorize or refuse" in i["text"]]
        )
        self.assertTrue(opened["evidence"])

        self.coordinator.release_task_hold(task["id"], action="publish", confirm=True)
        self.coordinator.start_authorized_action(worker["id"])
        self.coordinator.record_worker_message(
            worker["id"], "result", "published", payload={"receipt": "r-1"}
        )
        settled = self.coordinator.project_status(project["id"])
        self.assertEqual(
            [i for i in settled["action_items"] if "Authorize or refuse" in i["text"]], []
        )
        self.assertEqual(settled["evidence"], [])

    def test_a_failed_task_keeps_no_releasable_hold(self) -> None:
        """DEFECT 7: release resurrected a failed task back into `running`."""
        for spelling in ("failed", "blocked"):
            with self.subTest(status=spelling):
                project, task, worker = self._paused_on_approval(f"ended-{spelling}")
                ended = self.coordinator.record_worker_message(
                    worker["id"], "status", spelling, requested_status=spelling
                )
                self.assertEqual(ended["status"], spelling)
                self.assertEqual(self._hold(task["id"])["status"], "abandoned")
                with self.assertRaisesRegex(HelmError, r"not waiting on an approval"):
                    self.coordinator.release_task_hold(
                        task["id"], action="publish", confirm=True
                    )
                self.assertEqual(
                    self.coordinator.inspect_task(task["id"])["task"]["status"], spelling
                )

    def test_a_second_request_never_overwrites_a_live_hold(self) -> None:
        """DEFECT 8: a new request replaced an authorized hold and lost its state."""
        project, task, worker = self._paused_on_approval("repeat")
        first = self._hold(task["id"])["id"]
        # The same unanswered request restated is one thing to decide, not two.
        self.coordinator.record_worker_message(
            worker["id"], "approval-needed", "still ready", payload={"action": "publish"}
        )
        self.assertEqual(self._hold(task["id"])["id"], first)
        self.assertEqual(
            len(self.coordinator.inspect_task(task["id"])["task"]["holds"]), 1
        )
        # A different action while one is open is refused.
        with self.assertRaisesRegex(HelmError, r"already has a waiting hold"):
            self.coordinator.record_worker_message(
                worker["id"], "approval-needed", "delete staging",
                payload={"action": "delete"},
            )
        self.coordinator.release_task_hold(task["id"], action="publish", confirm=True)
        with self.assertRaisesRegex(HelmError, r"already has an? .*hold"):
            self.coordinator.record_worker_message(
                worker["id"], "approval-needed", "delete staging",
                payload={"action": "delete"},
            )
        # The authorized hold survived intact, with its history.
        live = self._hold(task["id"])
        self.assertEqual(live["id"], first)
        self.assertEqual(live["status"], "authorized-pending-delivery")
        self.assertTrue(live["authorization"]["ticket"])

    def test_a_post_action_receipt_never_invalidates_the_authorization_it_used(self) -> None:
        """DEFECT 9: writing a publish receipt invalidated the approval for succeeding."""
        project, task, worker = self._paused_on_approval("receipt")
        self.coordinator.release_task_hold(task["id"], action="publish", confirm=True)
        self.coordinator.start_authorized_action(worker["id"])
        # The action's own side effects land in the worktree after the gate.
        (Path(task["workspace"]) / "publish-receipt.txt").write_text(
            "remote id 123\n", encoding="utf-8"
        )
        result = self.coordinator.record_worker_message(
            worker["id"], "result", "published; receipt recorded",
            payload={"receipt": ["remote id 123"]},
        )
        self.assertEqual(result["status"], "completed")
        closed = self._hold(task["id"])
        self.assertEqual(closed["status"], "closed")
        self.assertEqual(closed["outcome"]["receipts"], ["remote id 123"])
        # Receipts are outcome data, kept outside the pre-action snapshot.
        self.assertNotIn("receipts", closed["authorization"]["snapshot"])

    def test_acting_without_the_gate_is_recorded_as_unauthorized(self) -> None:
        """A receipt with no consumed ticket is not evidence of an approved action."""
        project, task, worker = self._paused_on_approval("ungated")
        self.coordinator.release_task_hold(task["id"], action="publish", confirm=True)
        reported = self.coordinator.record_worker_message(
            worker["id"], "result", "published it anyway",
            payload={"receipt": "remote-2"},
        )
        self.assertEqual(reported["status"], "approval-needed")
        self.assertEqual(self._hold(task["id"])["status"], "invalidated")
        kinds = [m["kind"] for m in self.coordinator.inspect_task(task["id"])["messages"]]
        self.assertIn("approval-invalidated", kinds)

    def test_legacy_approval_state_migrates_and_can_be_repaired(self) -> None:
        """DEFECT 10: the state that motivated this change could not report at all."""
        project, task, worker = self._paused_on_approval("legacy")
        # Rewrite the record in the shape the previous build left behind: schema
        # 1, a single `hold` mapping, and a worker already marked failed.
        raw = json.loads(self.state.state_file.read_text(encoding="utf-8"))
        legacy_hold = raw["tasks"][task["id"]]["holds"][-1]
        legacy_hold["status"] = "authorized"
        raw["version"] = 1
        raw["tasks"][task["id"]].pop("holds")
        raw["tasks"][task["id"]]["hold"] = legacy_hold
        raw["workers"][worker["id"]]["status"] = "failed"
        raw["workers"][worker["id"]]["exit_code"] = 1
        raw["workers"][worker["id"]]["ended_at"] = "legacy"
        self.state.state_file.write_text(json.dumps(raw), encoding="utf-8")

        # It opens rather than being refused as corrupt, and an authorization
        # nobody can vouch for is downgraded, not honoured.
        migrated = self.coordinator.inspect_task(task["id"])["task"]
        self.assertEqual(self.coordinator.store.load()["version"], 2)
        self.assertEqual(migrated["holds"][-1]["status"], "invalidated")

        # A dead session is repaired into something cleanable.
        dead = self.coordinator.repair_task_hold(task["id"], session_live=False)
        self.assertEqual(dead["outcome"], "abandoned")
        self.assertEqual(
            self.coordinator.inspect_task(task["id"])["task"]["status"], "failed"
        )

        # With provider evidence that the same session is live, the hold is
        # reconstructed from the recorded request and that worker revived.
        revived = self.coordinator.repair_task_hold(task["id"], session_live=True)
        self.assertEqual(revived["outcome"], "reconstructed")
        self.assertEqual(revived["hold"]["action"], "publish")
        self.assertEqual(
            self.coordinator.store.load()["workers"][worker["id"]]["status"], "running"
        )
        # And from there the normal path works end to end.
        self.coordinator.release_task_hold(task["id"], action="publish", confirm=True)
        self.coordinator.start_authorized_action(worker["id"])
        done = self.coordinator.record_worker_message(
            worker["id"], "result", "published after repair", payload={"receipt": "r"}
        )
        self.assertEqual(done["status"], "completed")

    def test_repair_never_invents_the_action_it_could_not_read(self) -> None:
        project, task, worker = self._paused_on_approval("restate")
        with self.coordinator.store.locked() as data:
            record = data["tasks"][task["id"]]
            record["holds"] = []
            record["status"] = "approval-needed"
            for message in data["messages"]:
                if message["kind"] == "approval-needed":
                    message["payload"] = {}
        outcome = self.coordinator.repair_task_hold(task["id"], session_live=True)
        self.assertEqual(outcome["outcome"], "restate-requested")
        self.assertIsNone(outcome["hold"])
        answers = [
            m for m in self.coordinator.inspect_task(task["id"])["messages"]
            if m["kind"] == "answer"
        ]
        self.assertIn("--action", answers[-1]["text"])

    def test_an_agent_cannot_authorize_by_clearing_or_spoofing_its_marker(self) -> None:
        """DEFECT 11: `env -u HELM_WORKER_ID` was accepted as the root."""
        project, task, worker = self._paused_on_approval("identity")
        argv = ["--state-dir", str(self.state.directory)]
        release = [
            *argv, "approval", "release", task["id"], "--action", "publish", "--confirm",
        ]
        # Marked: refused, as before.
        with mock.patch.dict(os.environ, {"HELM_WORKER_ID": worker["id"]}):
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(cli.main(release), 2)

        # Unmarked but recorded as this very process: identified by lineage, not
        # by the variable it can edit.
        with self.coordinator.store.locked() as data:
            data["workers"][worker["id"]]["pid"] = os.getpid()
        environment = {k: v for k, v in os.environ.items() if k != "HELM_WORKER_ID"}
        with mock.patch.dict(os.environ, environment, clear=True):
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(cli.main(release), 2)
            # And the core call an agent could make directly, skipping dispatch.
            with self.assertRaisesRegex(SafetyError, r"identified as worker"):
                self.coordinator.release_task_hold(
                    task["id"], action="publish", confirm=True
                )
            with self.assertRaisesRegex(SafetyError, r"identified as worker"):
                self.coordinator.grant_approval("publish", note="self-granted")
        self.assertEqual(self._hold(task["id"])["status"], "waiting")
        self.assertEqual(self.coordinator.list_approval_grants(), [])

    def test_a_spawned_command_inherits_the_workers_lineage(self) -> None:
        """A child process cannot shed its ancestry, whatever it does to its env."""
        project, task, worker = self._paused_on_approval("lineage")
        with self.coordinator.store.locked() as data:
            data["workers"][worker["id"]]["pid"] = os.getpid()
        environment = {k: v for k, v in os.environ.items() if k != "HELM_WORKER_ID"}
        environment["PYTHONPATH"] = str(REPO_ROOT)
        programs = {
            # Through the CLI, whose dispatch check is the readable refusal...
            "cli": (
                "import sys; from helm import cli; "
                f"sys.exit(cli.main(['--state-dir', {str(self.state.directory)!r}, "
                f"'approval', 'release', {task['id']!r}, '--action', 'publish', "
                "'--confirm']))"
            ),
            # ...and straight into core, which is the enforced boundary: an
            # agent that can import Coordinator never reaches dispatch at all.
            "core": (
                "from helm.core import Coordinator, StateStore; "
                f"c = Coordinator(StateStore({str(self.state.directory)!r})); "
                f"c.release_task_hold({task['id']!r}, action='publish', confirm=True)"
            ),
        }
        for route, program in programs.items():
            with self.subTest(route=route):
                finished = subprocess.run(
                    [sys.executable, "-c", program],
                    env=environment, text=True, capture_output=True,
                )
                self.assertNotEqual(finished.returncode, 0)
                combined = finished.stdout + finished.stderr
                self.assertTrue(
                    "identified as worker" in combined
                    or "cannot authorize it for itself" in combined,
                    combined,
                )
        self.assertEqual(self._hold(task["id"])["status"], "waiting")

    def test_a_configured_capability_is_required_and_never_inheritable(self) -> None:
        """The capability is the boundary that survives a stolen identity."""
        project, task, worker = self._paused_on_approval("capability")
        secret = "x" * 48
        path = self.coordinator.configure_authority(secret)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        # It is never in what a worker is given.
        self.assertNotIn("HELM_AUTHORITY", worker_environment({"HELM_AUTHORITY": secret}))
        context = json.loads(Path(worker["context_file"]).read_text(encoding="utf-8"))
        self.assertNotIn(secret, json.dumps(context))

        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("HELM_AUTHORITY", None)
            with self.assertRaisesRegex(SafetyError, r"authorization capability"):
                self.coordinator.release_task_hold(
                    task["id"], action="publish", confirm=True
                )
        with mock.patch.dict(os.environ, {"HELM_AUTHORITY": "wrong"}):
            with self.assertRaisesRegex(SafetyError, r"does not match"):
                self.coordinator.release_task_hold(
                    task["id"], action="publish", confirm=True
                )
        with mock.patch.dict(os.environ, {"HELM_AUTHORITY": secret}):
            released = self.coordinator.release_task_hold(
                task["id"], action="publish", confirm=True
            )
        self.assertEqual(
            released["hold"]["authorization"]["authority"]["mode"], "capability"
        )

    def test_the_hold_transition_table_refuses_every_unwritten_route(self) -> None:
        """One table, enforced: a route that is not written cannot be reached."""
        from helm.core import HOLD_STATUSES, HOLD_TRANSITIONS

        events = sorted({event for _, event in HOLD_TRANSITIONS})
        project, task, worker = self._paused_on_approval("table")
        data = self.coordinator.store.load()
        record = data["tasks"][task["id"]]
        live = self.coordinator.task_hold(record)
        for status in sorted(HOLD_STATUSES):
            for event in events:
                with self.subTest(status=status, event=event):
                    live["status"] = status
                    expected = HOLD_TRANSITIONS.get((status, event))
                    if expected is None:
                        with self.assertRaisesRegex(SafetyError, r"cannot " + event):
                            self.coordinator._move_hold(
                                data,
                                data["projects"][project["id"]],
                                record,
                                live,
                                event,
                            )
                    else:
                        moved = self.coordinator._move_hold(
                            data,
                            data["projects"][project["id"]],
                            record,
                            live,
                            event,
                        )
                        self.assertEqual(moved["status"], expected)

    def test_only_the_asking_session_can_spend_its_authorization(self) -> None:
        project, task, worker = self._paused_on_approval("owner")
        self.coordinator.release_task_hold(task["id"], action="publish", confirm=True)
        other_task = self.coordinator.create_task(project["id"], "another job")
        other = self.coordinator.prepare_external_worker(
            other_task["id"], [sys.executable, "-c", ""]
        )
        with self.assertRaisesRegex(HelmError, r"has no approval hold"):
            self.coordinator.start_authorized_action(other["id"])
        # And a worker cannot act on an authorization that was never given.
        fresh_project, fresh_task, fresh_worker = self._paused_on_approval("unapproved")
        with self.assertRaisesRegex(SafetyError, r"not authorized"):
            self.coordinator.start_authorized_action(fresh_worker["id"])

    def test_release_authorizes_only_the_action_that_was_asked_for(self) -> None:
        project, task, worker = self._paused_on_approval("authorize")
        with self.assertRaisesRegex(SafetyError, r"helm task approve"):
            self.coordinator.release_task_hold(task["id"], action="merge", confirm=True)
        with self.assertRaisesRegex(SafetyError, r"asked for publish, not push"):
            self.coordinator.release_task_hold(task["id"], action="push", confirm=True)
        with self.assertRaisesRegex(SafetyError, r"no standing approval covers publish"):
            self.coordinator.release_task_hold(task["id"], action="publish")
        with self.assertRaisesRegex(HelmError, r"not both"):
            self.coordinator.release_task_hold(
                task["id"], action="publish", confirm=True, grant_id="g-any"
            )
        revoked = self.coordinator.grant_approval("publish", note="while away")
        self.coordinator.revoke_approval_grant(revoked["id"], "back now")
        with self.assertRaisesRegex(SafetyError, r"was revoked"):
            self.coordinator.release_task_hold(
                task["id"], action="publish", grant_id=revoked["id"]
            )
        pushes = self.coordinator.grant_approval("push", note="pushes are fine")
        with self.assertRaisesRegex(SafetyError, r"covers push, not publish"):
            self.coordinator.release_task_hold(
                task["id"], action="publish", grant_id=pushes["id"]
            )
        other = self.repo("elsewhere")
        self.coordinator.register_project("Elsewhere", str(other), project_id="elsewhere")
        elsewhere = self.coordinator.grant_approval(
            "publish", project_id="elsewhere", note="only that project"
        )
        with self.assertRaisesRegex(SafetyError, r"scoped to project elsewhere"):
            self.coordinator.release_task_hold(
                task["id"], action="publish", grant_id=elsewhere["id"]
            )
        with self.assertRaisesRegex(HelmError, r"unknown approval grant"):
            self.coordinator.release_task_hold(
                task["id"], action="publish", grant_id="g-invented"
            )
        self.assertEqual(self._hold(task["id"])["status"], "waiting")
        # An agent cannot release its own hold through the CLI either.
        argv = ["--state-dir", str(self.state.directory)]
        for actor in (worker["id"], "w-someone-else"):
            with mock.patch.dict(os.environ, {"HELM_WORKER_ID": actor}):
                with contextlib.redirect_stderr(io.StringIO()):
                    self.assertEqual(
                        cli.main([*argv, "approval", "release", task["id"],
                                  "--action", "publish", "--confirm"]),
                        2,
                    )
        self.assertEqual(self._hold(task["id"])["status"], "waiting")
        # A standing grant scoped to this project does authorize it.
        good = self.coordinator.grant_approval(
            "publish", project_id=project["id"], note="channel uploads are fine"
        )
        released = self.coordinator.release_task_hold(
            task["id"], action="publish", grant_id=good["id"]
        )
        self.assertEqual(
            released["hold"]["authorization"]["grant_id"], good["id"]
        )

    def test_a_paused_task_keeps_its_space_and_releases_it_once_it_finishes(self) -> None:
        root = self.repo("held-space")
        project = self.coordinator.register_project(
            "Held", str(root), project_id="held-space"
        )
        herdr = FakeHerdr()
        adapter = HerdrAdapter(self.coordinator, herdr)
        task = self.coordinator.create_task(project["id"], "publish something")
        worker = adapter.launch_task(task["id"], [sys.executable, "-c", ""], wait=False)
        self.pass_review(task)
        self.coordinator.record_worker_message(
            worker["id"], "approval-needed", "ready to publish",
            payload={"action": "publish"},
        )

        # A human still has to look, so the pane and the space both stay.
        self.assertEqual(adapter.release_finished_tabs(), [])
        self.assertFalse(adapter.close_project_space_if_finished(project["id"]))
        self.assertEqual(herdr.closed_workspaces, [])
        # Delivery goes to a session the provider says is really there.
        self.assertTrue(adapter.session_reachable(worker["id"]))
        self.coordinator.release_task_hold(task["id"], action="publish", confirm=True)
        self.assertTrue(adapter.answer_worker(worker["id"], "Approved: publish"))
        self.assertIn("Approved: publish", herdr.sent_text[-1][1])
        self.assertEqual(herdr.sent_keys[-1][1], "Enter")
        self.coordinator.mark_hold_delivered(task["id"], delivered=True)

        self.coordinator.start_authorized_action(worker["id"])
        self.coordinator.record_worker_message(
            worker["id"], "result", "published", payload={"receipt": "r-9"}
        )
        # Reported, so the pane has nothing left to show and is released --
        # but the task is `completed`, not delivered, and releasing the tab is
        # the first thing a clean result does. The space stays until somebody
        # has actually decided what happens to the work.
        self.assertEqual(adapter.release_finished_tabs(), [worker["id"]])
        self.assertFalse(adapter.close_project_space_if_finished(project["id"]))
        self.assertEqual(herdr.closed_workspaces, [])

        self.coordinator.cleanup_task(task["id"])
        self.assertTrue(adapter.close_project_space_if_finished(project["id"]))
        self.assertEqual(len(herdr.closed_workspaces), 1)

    def test_a_vanished_pane_is_reconciled_before_anything_is_authorized(self) -> None:
        root = self.repo("vanished")
        project = self.coordinator.register_project(
            "Vanished", str(root), project_id="vanished"
        )

        class VanishedPaneHerdr(FakeHerdr):
            def pane_status(self, pane_id: str) -> dict[str, object]:
                return {"result": {"pane": {"status": "missing"}}}

        herdr = VanishedPaneHerdr()
        adapter = HerdrAdapter(self.coordinator, herdr)
        task = self.coordinator.create_task(project["id"], "publish something")
        worker = adapter.launch_task(task["id"], [sys.executable, "-c", ""], wait=False)
        self.pass_review(task)
        self.coordinator.record_worker_message(
            worker["id"], "approval-needed", "ready", payload={"action": "publish"}
        )
        # The user closed the pane; the record has not caught up yet.
        self.assertFalse(adapter.session_reachable(worker["id"]))
        settled = self.coordinator.store.load()["workers"][worker["id"]]
        self.assertEqual(settled["status"], "failed")
        # Losing the session settles the worker, not the request: the task is
        # still approval-needed and its hold still names what was asked. It
        # cannot be authorized -- nothing could receive it -- and the refusal
        # points at repair, which is where it is abandoned on the record.
        self.assertEqual(
            self.coordinator.inspect_task(task["id"])["task"]["status"], "approval-needed"
        )
        self.assertEqual(self._hold(task["id"])["status"], "waiting")
        with self.assertRaisesRegex(HelmError, r"helm approval repair"):
            self.coordinator.release_task_hold(task["id"], action="publish", confirm=True)
        repaired = self.coordinator.repair_task_hold(task["id"], session_live=False)
        self.assertEqual(repaired["outcome"], "abandoned")
        self.assertEqual(self._hold(task["id"])["status"], "abandoned")

    def test_an_agent_cannot_run_the_commands_its_rules_forbid_it(self) -> None:
        root = self.repo("authority")
        project = self.coordinator.register_project(
            "Auth", str(root), project_id="authority"
        )
        worker_task = self.coordinator.create_task(project["id"], "write the code")
        worker = self.coordinator.prepare_external_worker(
            worker_task["id"], [sys.executable, "-c", ""]
        )
        foreman_task = self.coordinator.create_foreman_task(project["id"])
        foreman = self.coordinator.prepare_external_worker(
            foreman_task["id"], [sys.executable, "-c", ""]
        )
        argv = ["--state-dir", str(self.state.directory)]

        def run_as(worker_id: str, *command: str) -> int:
            with mock.patch.dict(os.environ, {"HELM_WORKER_ID": worker_id}):
                return cli.main([*argv, *command])

        # A grant records the human's own policy. No agent writes one, however
        # convinced it is that the action is fine.
        self.assertEqual(
            run_as(foreman["id"], "approval", "grant", "merge", "--note", "sure"), 2
        )
        self.assertEqual(
            run_as(worker["id"], "approval", "grant", "merge", "--note", "sure"), 2
        )
        self.assertEqual(self.coordinator.list_approval_grants(), [])

        # Delegation is one level deep: the foreman may drive, the worker may
        # not spawn.
        before = len(self.coordinator.store.load()["tasks"])
        self.assertEqual(
            run_as(worker["id"], "task", "create", "--project", project["id"],
                   "--brief", "do more work"), 2
        )
        self.assertEqual(len(self.coordinator.store.load()["tasks"]), before)

        # And what the worker is actually for still works.
        self.assertEqual(
            run_as(worker["id"], "worker", "message", worker["id"],
                   "--type", "status", "--text", "still going"), 0
        )

    def test_implementation_in_an_assigned_worktree_needs_no_further_approval(
        self,
    ) -> None:
        """Delegation would deadlock if the brief were not authority to build.

        `agent-autonomy` and the `software-delivery` guardrails both told a
        worker to wait for an explicit approval before implementing. Nobody
        reads a worker's session, so that approval never arrives: the worker
        stalls looking exactly like one that died, and the spec decision above
        would have been read as the gate it is explicitly not.
        """
        coordinator, project = self._shipped_domains_project("specapproval")
        task = coordinator.create_task(
            project["id"], "implement it", domain="software-delivery"
        )
        blob = self._composed(coordinator, project, task)

        self.assertIn("the assigned task and its brief are the authority to", blob)
        self.assertIn("The assigned brief is the authority to implement", blob)
        for stale in (
            "Explicit approval is required before implementation starts",
            "Wait for explicit approval before implementing",
        ):
            self.assertNotIn(stale, blob, stale)

        # True safety is untouched: planning still asks, and the protected
        # list still stops for a human.
        self.assertIn("understanding and planning, which stop and ask", blob)
        for protected in ("merge", "push", "publish", "delete"):
            self.assertIn(protected, blob, protected)
        self.assertIn("Silence is not approval for any of those", blob)

    def test_approval_binds_terminal_worker_and_immutable_revision(self) -> None:
        root = self.repo("approval-boundary")
        project = self.coordinator.register_project("Approval", str(root), project_id="approval")
        task = self.coordinator.create_task(project["id"], "commit reviewed content")
        code = (
            "from pathlib import Path; import subprocess; "
            "Path('reviewed.txt').write_text('reviewed'); "
            "subprocess.run(['git','add','reviewed.txt'],check=True); "
            "subprocess.run(['git','commit','-qm','reviewed'],check=True)"
        )
        worker = self.coordinator.launch_worker(task["id"], [sys.executable, "-c", code])
        approved = self.coordinator.approve_task(task["id"], "reviewed")
        self.assertEqual(approved["approval"]["worker_id"], worker["id"])
        self.assertTrue(approved["approval"]["branch_tip"])
        self.assertTrue(approved["approval"]["tree"])
        workspace = Path(worker["workspace"])
        (workspace / "unreviewed.txt").write_text("unreviewed")
        subprocess.run(["git", "add", "unreviewed.txt"], cwd=workspace, check=True)
        subprocess.run(["git", "commit", "-qm", "unreviewed"], cwd=workspace, check=True)
        with self.assertRaisesRegex(SafetyError, "re-review"):
            self.coordinator.merge_task(task["id"])
        self.assertIsNone(self.coordinator.inspect_task(task["id"])["task"]["approval"])

    def test_live_worker_blocks_approval_and_cleanup_after_protocol_terminal_message(self) -> None:
        root = self.repo("live-worker")
        project = self.coordinator.register_project("Live", str(root), project_id="live")
        task = self.coordinator.create_task(project["id"], "keep running")
        adapter = HerdrAdapter(self.coordinator, FakeHerdr())
        worker = adapter.launch_task(task["id"], [sys.executable, "-c", ""], wait=False)
        self.coordinator.record_worker_message(
            worker["id"], "status", "reported complete", requested_status="completed"
        )
        # A non-terminal status must not close a still-working provider session
        # or make the task eligible for review/approval.
        self.assertEqual(self.coordinator.inspect_task(task["id"])["workers"][0]["status"], "running")
        with self.assertRaises(SafetyError):
            self.coordinator.approve_task(task["id"])
        with self.assertRaises(SafetyError):
            self.coordinator.cleanup_task(task["id"])
        with self.assertRaises(SafetyError):
            adapter.cleanup_task(task["id"])


class EscalationReconciliationTests(ApprovalTests):
    """`open_escalations` must reflect current unresolved state, not replay history."""

    def _running_task(self, name: str) -> tuple[dict, dict, dict]:
        root = self.repo(name)
        project = self.coordinator.register_project(name, str(root), project_id=name)
        task = self.coordinator.create_task(project["id"], "do the work")
        worker = self.coordinator.launch_worker(
            task["id"], [sys.executable, "-c", ""], wait=False
        )
        return project, task, worker

    def _escalation_task_ids(self, project_id: str | None = None) -> set[str]:
        return {
            e["task_id"] for e in self.coordinator.open_escalations(project_id)
        }

    def test_a_live_question_stays_in_the_queue(self) -> None:
        project, task, worker = self._running_task("live-question")
        self.coordinator.record_worker_message(worker["id"], "question", "which branch?")
        self.assertIn(task["id"], self._escalation_task_ids())
        items = self.coordinator.open_escalations()
        entry = next(e for e in items if e["task_id"] == task["id"])
        self.assertEqual(entry["kind"], "question")

    def test_an_answered_question_leaves_the_queue(self) -> None:
        project, task, worker = self._running_task("answered-question")
        self.coordinator.record_worker_message(worker["id"], "question", "which branch?")
        self.coordinator.record_worker_message(worker["id"], "answer", "main")
        self.assertNotIn(task["id"], self._escalation_task_ids())

    def test_a_question_moot_after_the_task_moves_on_without_an_answer(self) -> None:
        """A worker can report a terminal message without anybody ever answering.

        Replaying the old question after the task has finished would send a
        reader to a prompt nothing is still waiting on.
        """
        project, task, worker = self._running_task("moot-question")
        self.coordinator.record_worker_message(worker["id"], "question", "which branch?")
        self.assertIn(task["id"], self._escalation_task_ids())
        self.coordinator.record_worker_message(worker["id"], "result", "went with main")
        self.assertNotIn(task["id"], self._escalation_task_ids())

    def test_a_live_blocker_stays_in_the_queue(self) -> None:
        project, task, worker = self._running_task("live-blocker")
        self.coordinator.record_worker_message(worker["id"], "blocker", "needs a credential")
        self.assertEqual(
            self.coordinator.inspect_task(task["id"])["task"]["status"], "blocked"
        )
        self.assertIn(task["id"], self._escalation_task_ids())

    def test_an_abandoned_approval_hold_leaves_the_queue(self) -> None:
        """A session that can never be told anything is abandoned, not left
        asking for an answer forever."""
        project, task, worker = self._paused_on_approval("abandon-approval", execution="process")
        self.assertIn(task["id"], self._escalation_task_ids())
        repaired = self.coordinator.repair_task_hold(task["id"], session_live=False)
        self.assertEqual(repaired["outcome"], "abandoned")
        self.assertEqual(
            self.coordinator.inspect_task(task["id"])["task"]["status"], "failed"
        )
        self.assertNotIn(task["id"], self._escalation_task_ids())

    def test_only_the_newest_pending_ask_per_worker_is_shown(self) -> None:
        project, task, worker = self._running_task("repeat-asks")
        # A running worker can ask more than once before either is answered.
        # Only the current ask is a live prompt; an earlier one from the same
        # session is superseded by construction.
        self.coordinator.record_worker_message(worker["id"], "question", "first question")
        self.coordinator.record_worker_message(worker["id"], "question", "second, different question")
        items = [e for e in self.coordinator.open_escalations() if e["task_id"] == task["id"]]
        self.assertEqual(len(items), 1)
        self.assertIn("different question", items[0]["text"])

    def test_an_approval_hold_stays_in_the_queue_until_released(self) -> None:
        project, task, worker = self._paused_on_approval("live-approval")
        self.assertIn(task["id"], self._escalation_task_ids())

    def test_a_released_and_delivered_approval_leaves_the_queue_without_an_answer(self) -> None:
        """DEFECT: `open_escalations` only ever cleared on an `answer` message,
        so a hold released and delivered through `helm approval release` --
        never answered directly -- kept replaying the original prompt forever.
        """
        project, task, worker = self._paused_on_approval("released-approval")
        self.assertIn(task["id"], self._escalation_task_ids())
        self.coordinator.release_task_hold(task["id"], action="publish", confirm=True)
        # Authorized but not yet spent: still a live pause, still visible.
        self.assertIn(task["id"], self._escalation_task_ids())
        self.coordinator.start_authorized_action(worker["id"])
        # The session has spent the authorization and moved on; the original
        # approval-needed prompt is no longer anything to answer.
        self.assertNotIn(task["id"], self._escalation_task_ids())
        self.coordinator.record_worker_message(worker["id"], "result", "published it")
        self.assertNotIn(task["id"], self._escalation_task_ids())

    def test_escalations_stay_scoped_to_their_project(self) -> None:
        _, task_a, worker_a = self._running_task("proj-a")
        _, task_b, worker_b = self._running_task("proj-b")
        self.coordinator.record_worker_message(worker_a["id"], "question", "for a?")
        self.coordinator.record_worker_message(worker_b["id"], "question", "for b?")
        only_a = self._escalation_task_ids("proj-a")
        self.assertIn(task_a["id"], only_a)
        self.assertNotIn(task_b["id"], only_a)

    def test_a_question_stays_visible_while_the_task_is_paused_on_an_approval(self) -> None:
        """A live worker can ask a plain question while its own task sits in
        `approval-needed` on an unrelated hold. Task status is not a valid
        proxy for whether that worker's question is still live, and the
        still-open hold must not be lost either -- both are distinct asks
        from the same live session.
        """
        project, task, worker = self._paused_on_approval("question-during-hold")
        self.assertEqual(
            self.coordinator.inspect_task(task["id"])["task"]["status"], "approval-needed"
        )
        self.coordinator.record_worker_message(
            worker["id"], "question", "should the artifact include the changelog?"
        )
        items = [e for e in self.coordinator.open_escalations() if e["task_id"] == task["id"]]
        kinds = {e["kind"] for e in items}
        self.assertEqual(kinds, {"question", "approval-needed"})

    def test_a_settled_rounds_question_never_returns_under_a_later_round(self) -> None:
        """Round one's worker asks and is never answered, then reports a
        result of its own accord. Round two reopens the same task under a
        fresh worker and the task returns to `running` -- the old question
        must not resurface just because task status matches again.
        """
        root = self.repo("round-question")
        project = self.coordinator.register_project(
            "RoundQuestion", str(root), project_id="round-question"
        )
        task = self.coordinator.create_task(project["id"], "first pass")
        worker_one = self.coordinator.launch_worker(
            task["id"], [sys.executable, "-c", ""], wait=False
        )
        self.coordinator.record_worker_message(worker_one["id"], "question", "which base?")
        self.assertIn(task["id"], self._escalation_task_ids())
        self.coordinator.record_worker_message(worker_one["id"], "result", "used main anyway")
        self.assertNotIn(task["id"], self._escalation_task_ids())

        self.coordinator.continue_task(task["id"], "second pass")
        worker_two = self.coordinator.launch_worker(
            task["id"], [sys.executable, "-c", ""], wait=False
        )
        self.assertEqual(
            self.coordinator.inspect_task(task["id"])["task"]["status"], "running"
        )
        # Task status matches round one's question again, but round one's
        # own worker is settled -- its question must stay gone.
        self.assertNotIn(task["id"], self._escalation_task_ids())
        items = self.coordinator.open_escalations()
        self.assertFalse(any(e["worker_id"] == worker_one["id"] for e in items))

        # A fresh question from round two's own live worker is unaffected.
        self.coordinator.record_worker_message(worker_two["id"], "question", "which base now?")
        self.assertIn(task["id"], self._escalation_task_ids())

    def test_an_unrelated_answer_does_not_clear_a_still_open_approval_hold(self) -> None:
        """A foreman or commander routinely sends `answer` text into a paused
        worker's session without that touching its hold at all -- the hold's
        own status is what decides whether the protected-action decision is
        still open, not the presence of any later `answer` message.
        """
        project, task, worker = self._paused_on_approval("answer-does-not-clear-hold")
        self.assertIn(task["id"], self._escalation_task_ids())
        self.coordinator.record_worker_message(worker["id"], "answer", "looking at it")
        self.assertIn(task["id"], self._escalation_task_ids())
        items = [e for e in self.coordinator.open_escalations() if e["task_id"] == task["id"]]
        self.assertEqual([e["kind"] for e in items], ["approval-needed"])
        # The hold's own resolution still clears it.
        self.coordinator.release_task_hold(task["id"], action="publish", confirm=True)
        self.coordinator.start_authorized_action(worker["id"])
        self.assertNotIn(task["id"], self._escalation_task_ids())

    def test_a_missing_worker_record_is_surfaced_not_silently_dropped(self) -> None:
        """An ask whose worker record has gone missing cannot be proven
        resolved, so it must not vanish from the queue the way a genuinely
        answered one does.
        """
        project, task, worker = self._running_task("orphaned-worker")
        self.coordinator.record_worker_message(worker["id"], "question", "which branch?")
        with self.coordinator.store.locked() as data:
            del data["workers"][worker["id"]]
        items = [
            e for e in self.coordinator.open_escalations() if e["worker_id"] == worker["id"]
        ]
        self.assertEqual(len(items), 1)
        entry = items[0]
        self.assertEqual(entry["kind"], "question")
        self.assertEqual(entry["project_id"], project["id"])
        self.assertEqual(entry["task_id"], task["id"])
        self.assertIn("diagnostic", entry)
        # Still correctly scoped to its project, even without a worker record.
        self.assertTrue(
            any(e["worker_id"] == worker["id"] for e in self.coordinator.open_escalations(project["id"]))
        )

    def test_a_missing_task_record_is_surfaced_not_silently_dropped(self) -> None:
        project, task, worker = self._running_task("orphaned-task")
        self.coordinator.record_worker_message(worker["id"], "blocker", "needs a credential")
        with self.coordinator.store.locked() as data:
            del data["tasks"][task["id"]]
        items = [
            e for e in self.coordinator.open_escalations() if e["worker_id"] == worker["id"]
        ]
        self.assertEqual(len(items), 1)
        self.assertIn("diagnostic", items[0])
        self.assertEqual(items[0]["task_id"], task["id"])
        self.assertEqual(items[0]["project_id"], project["id"])

    def test_a_restated_approval_stays_a_single_live_entry(self) -> None:
        """A worker repeating the exact same unanswered request appends a new
        `approval-needed` message without moving the hold's own `message_id`.
        Matching against "the latest approval-needed message" would miss the
        restated one entirely; this must still show as one live entry.
        """
        project, task, worker = self._paused_on_approval("restated-approval")
        self.coordinator.record_worker_message(
            worker["id"], "approval-needed", "ready to publish the rendered file",
            payload={"action": "publish"},
        )
        items = [e for e in self.coordinator.open_escalations() if e["task_id"] == task["id"]]
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["kind"], "approval-needed")

    def test_a_new_rounds_approval_hold_never_resurrects_an_old_rounds(self) -> None:
        """End to end across two rounds on one task: round one's hold is
        released, spent, and the worker reports its result; round two is then
        continued under a fresh worker that opens its own, different hold.
        Only round two's approval-needed message may appear -- round one's
        already-settled request must never come back just because the task
        is `approval-needed` again.
        """
        project, task, worker_one = self._paused_on_approval(
            "multi-round-approval", action="publish"
        )
        self.assertIn(task["id"], self._escalation_task_ids())

        self.coordinator.release_task_hold(task["id"], action="publish", confirm=True)
        self.coordinator.start_authorized_action(worker_one["id"])
        self.coordinator.record_worker_message(
            worker_one["id"], "result", "published round one",
            payload={"receipt": "round-one-receipt"},
        )
        self.assertEqual(
            self.coordinator.inspect_task(task["id"])["task"]["status"], "completed"
        )
        self.assertNotIn(task["id"], self._escalation_task_ids())

        self.coordinator.continue_task(task["id"], "round two: remove the stale export")
        worker_two = self.coordinator.prepare_external_worker(
            task["id"], [sys.executable, "-c", ""], execution="external"
        )
        self.coordinator.record_worker_message(
            worker_two["id"], "approval-needed", "ready to delete the stale export",
            payload={"action": "delete"},
        )
        self.assertEqual(
            self.coordinator.inspect_task(task["id"])["task"]["status"], "approval-needed"
        )

        items = [e for e in self.coordinator.open_escalations() if e["task_id"] == task["id"]]
        self.assertEqual(len(items), 1)
        entry = items[0]
        self.assertEqual(entry["kind"], "approval-needed")
        self.assertEqual(entry["worker_id"], worker_two["id"])
        self.assertIn("delete the stale export", entry["text"])
        # Round one's own worker never reappears, under any kind.
        self.assertFalse(any(e["worker_id"] == worker_one["id"] for e in items))

    def test_a_hold_pointing_at_a_foreign_message_falls_into_the_diagnostic_path(self) -> None:
        """A hold's `message_id` resolving to a real message that belongs to
        someone else's ask -- wrong kind, wrong task, wrong worker, or wrong
        project -- must never lend that message's text or timestamp to this
        hold's escalation. The hold's own fields are the only thing trusted
        once that mismatch is detected.
        """
        project, task, worker = self._paused_on_approval("foreign-message")
        other_project, other_task, other_worker = self._paused_on_approval(
            "foreign-message-other"
        )
        with self.coordinator.store.locked() as data:
            hold = data["tasks"][task["id"]]["holds"][-1]
            foreign_id = data["tasks"][other_task["id"]]["holds"][-1]["message_id"]
            hold["message_id"] = foreign_id

        items = [e for e in self.coordinator.open_escalations() if e["task_id"] == task["id"]]
        self.assertEqual(len(items), 1)
        entry = items[0]
        self.assertEqual(entry["kind"], "approval-needed")
        self.assertEqual(entry["worker_id"], worker["id"])
        self.assertIn("diagnostic", entry)
        # Never the foreign task's text -- only this hold's own recorded text.
        self.assertNotIn(other_task["id"], entry["text"])
        self.assertIn("ready to publish", entry["text"])
        # The other project's genuine escalation is unaffected.
        other_items = [
            e for e in self.coordinator.open_escalations() if e["task_id"] == other_task["id"]
        ]
        self.assertEqual(len(other_items), 1)
        self.assertNotIn("diagnostic", other_items[0])

    def test_a_removed_tasks_restated_approval_history_collapses_to_one_row(self) -> None:
        """A worker can restate the same unanswered request more than once
        before its task record is later removed entirely -- by state cleanup
        outside Helm, or corruption. Every one of those historical messages
        still names the same worker; they must collapse to a single
        diagnostic row, not one per historical message.
        """
        project, task, worker = self._paused_on_approval("removed-task-restated")
        self.coordinator.record_worker_message(
            worker["id"], "approval-needed", "ready to publish the rendered file",
            payload={"action": "publish"},
        )
        self.coordinator.record_worker_message(
            worker["id"], "approval-needed", "ready to publish the rendered file",
            payload={"action": "publish"},
        )
        approval_needed_count = sum(
            1
            for m in self.coordinator.store.load()["messages"]
            if m.get("kind") == "approval-needed" and m.get("worker_id") == worker["id"]
        )
        self.assertEqual(approval_needed_count, 3)
        with self.coordinator.store.locked() as data:
            del data["tasks"][task["id"]]

        items = [
            e for e in self.coordinator.open_escalations() if e["worker_id"] == worker["id"]
        ]
        self.assertEqual(len(items), 1)
        self.assertIn("diagnostic", items[0])
        self.assertEqual(items[0]["kind"], "approval-needed")

    def test_a_live_hold_with_a_missing_worker_record_appears_exactly_once(self) -> None:
        """The hold itself is genuinely still open -- the task's own record
        says so -- but the worker behind it is gone. That must not be shown
        twice: once from the hold's own liveness and once again from a
        separate orphan pass over messages. It stays actionable (the hold is
        real) and is marked unverified rather than silently trusted or
        dropped, and the CLI must say so plainly.
        """
        project, task, worker = self._paused_on_approval("missing-worker-live-hold")
        with self.coordinator.store.locked() as data:
            del data["workers"][worker["id"]]

        items = [e for e in self.coordinator.open_escalations() if e["task_id"] == task["id"]]
        self.assertEqual(len(items), 1)
        entry = items[0]
        self.assertEqual(entry["kind"], "approval-needed")
        self.assertEqual(entry["worker_id"], worker["id"])
        self.assertIn("diagnostic", entry)
        self.assertIn("ready to publish", entry["text"])

        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            cli._print_status(self.coordinator, None)
        printed = output.getvalue()
        self.assertIn("Needs you (1)", printed)
        self.assertIn("UNVERIFIED", printed)
        self.assertEqual(
            sum(1 for line in printed.splitlines() if worker["id"] in line), 1
        )

    def test_an_authorized_action_that_failed_can_be_asked_about(self) -> None:
        """A worker whose authorized action did not complete must be able to say so.

        An in-flight hold used to close only on a `result` or receipts. So a
        worker whose action FAILED had no honest move: claiming a result would
        be a lie, and anything else left the hold in-flight forever -- which
        then refuses every future approval-needed on that task. A publish that
        exited before its first API call got stuck exactly there, unable to ask
        for the retry that would have been safe.
        """
        project, task, worker = self._paused_on_approval("failed-action")
        self.coordinator.release_task_hold(
            task["id"], action="publish", confirm=True
        )
        self.coordinator.start_authorized_action(worker["id"])

        # The action ran and failed. The worker asks rather than retrying.
        self.coordinator.record_worker_message(
            worker["id"], "question",
            "the upload exited before any API call; nothing reached the service",
        )

        held = self.coordinator.inspect_task(task["id"])["task"]
        open_holds = [
            h for h in held.get("holds", [])
            if h.get("status") not in {"closed", "abandoned"}
        ]
        self.assertEqual(
            open_holds, [], "a failed authorized action left its hold dangling"
        )

        # And a fresh request is now possible -- which is the whole point.
        self.coordinator.record_worker_message(
            worker["id"], self.coordinator.HOLD_MESSAGE_KIND,
            "PREFLIGHT, retry: same snapshot, cause fixed",
            payload={"action": "publish"},
        )
        reopened = self.coordinator.inspect_task(task["id"])["task"]
        self.assertTrue(
            any(h.get("status") == "waiting" for h in reopened.get("holds", [])),
            "the retry could not ask for a fresh authorization",
        )
        self.assertEqual(reopened.get("status"), "approval-needed")


class _LeadAskingForApproval:
    """A worker task with reviewed work, and a lead that may ask about it."""

    def _foreman_asking_to_push(
        self, name: str, *, subject: bool, action: str = "push",
        gates_bound_to: list[str] | None = None, ask: bool = True,
    ):
        root = self.repo(name)
        project = self.coordinator.register_project(name.title(), str(root), project_id=name)
        task = self.coordinator.create_task(project["id"], "make the change")
        self.coordinator.prepare_external_worker(
            task["id"], [sys.executable, "-c", ""], execution="external"
        )
        self.commit_on_task_branch(task, "the change")
        self.pass_review(task)
        foreman_task = self.coordinator.create_foreman_task(project["id"])
        foreman = self.coordinator.prepare_external_worker(
            foreman_task["id"], [sys.executable, "-c", ""], execution="external"
        )
        if gates_bound_to is not None:
            # What spending a confirmed pair leaves on the lead's record: the
            # one task it authorized, and any spent before it.
            bound = [task["id"] if entry == "task" else entry for entry in gates_bound_to]
            with self.coordinator.store.locked() as data:
                gates = data["tasks"][foreman_task["id"]].setdefault("gates", {})
                gates["bound_task_id"] = bound[-1] if bound else None
                gates["spent"] = {entry: {} for entry in bound[:-1]}
        if ask:
            payload = {"action": action}
            if subject:
                payload["subject"] = task["id"]
            self.coordinator.record_worker_message(
                foreman["id"], "approval-needed", "push the worker's branch", payload=payload
            )
        return root, project, task, foreman_task

    def _lead_worker(self, foreman_task: dict) -> dict:
        return next(
            w for w in self.state.load()["workers"].values() if w["task_id"] == foreman_task["id"]
        )


class AForemansApprovalBindsToItsSubjectTests(_LeadAskingForApproval, HelmTestCase):
    """A foreman asking to push a worker's branch is asking about that branch.

    Its request used to bind to the project root's HEAD -- the commander's own
    checkout -- so a fetch or a branch switch there invalidated a push the
    commander had just approved, for a revision the request never mentioned.
    """

    def _move_project_root_head(self, root: Path) -> None:
        (root / "elsewhere.txt").write_text("the commander fetched something\n")
        subprocess.run(["git", "-C", str(root), "add", "elsewhere.txt"], check=True)
        subprocess.run(["git", "-C", str(root), "commit", "-qm", "unrelated"], check=True)

    def test_named_subject_survives_the_project_roots_head_moving(self) -> None:
        root, project, task, foreman_task = self._foreman_asking_to_push("subjected", subject=True)
        hold = self.coordinator.latest_hold(self.coordinator.inspect_task(foreman_task["id"])["task"])
        self.assertEqual(hold["subject_task_id"], task["id"])
        self.assertEqual(hold["snapshot"]["scope"], "subject")
        self.assertEqual(hold["snapshot"]["branch"], task["branch"])
        self._move_project_root_head(root)
        self.coordinator.release_task_hold(foreman_task["id"], action="push", confirm=True)
        hold = self.coordinator.latest_hold(self.coordinator.inspect_task(foreman_task["id"])["task"])
        self.assertTrue(hold["status"].startswith("authorized"), hold["status"])

    def test_named_subject_still_refuses_when_the_subject_itself_changed(self) -> None:
        root, project, task, foreman_task = self._foreman_asking_to_push("subject-moved", subject=True)
        self.commit_on_task_branch(task, "one more commit nobody was shown")
        with self.assertRaisesRegex(SafetyError, r"changed after it asked"):
            self.coordinator.release_task_hold(foreman_task["id"], action="push", confirm=True)

    def test_a_subject_outside_the_project_is_refused(self) -> None:
        root, project, task, foreman_task = self._foreman_asking_to_push("subject-check", subject=True)
        other_root = self.repo("other")
        other = self.coordinator.register_project("Other", str(other_root), project_id="other")
        other_task = self.coordinator.create_task(other["id"], "elsewhere")
        foreman = next(
            w for w in self.state.load()["workers"].values() if w["task_id"] == foreman_task["id"]
        )
        with self.assertRaisesRegex((SafetyError, HelmError), r"not a task of project"):
            self.coordinator.record_worker_message(
                foreman["id"], "approval-needed", "push something else",
                payload={"action": "push", "subject": other_task["id"]},
            )

    def test_a_lead_push_without_a_subject_is_refused_rather_than_bound_to_nothing(self) -> None:
        """The project root's HEAD says nothing about the branch being pushed.

        A lead asking for push with no subject was bound to the commander's own
        checkout, so the release authorized a push of whatever branch the lead
        then chose. With no subject and no single task its gates authorized,
        there is nothing honest to bind, so the request is refused.
        """
        for bound in (None, ["t-000000000001", "task"]):
            with self.subTest(gates_bound_to=bound):
                name = "unsubjected" if bound is None else "ambiguous"
                root, project, task, foreman_task = self._foreman_asking_to_push(
                    name, subject=False, gates_bound_to=bound, ask=False
                )
                for action in ("push", "publish"):
                    with self.assertRaisesRegex(HelmError, r"--subject"):
                        self.coordinator.record_worker_message(
                            self._lead_worker(foreman_task)["id"], "approval-needed",
                            "push it", payload={"action": action},
                        )
                record = self.coordinator.inspect_task(foreman_task["id"])["task"]
                self.assertIsNone(self.coordinator.latest_hold(record))

    def test_a_lead_push_infers_the_one_task_its_gates_authorized(self) -> None:
        root, project, task, foreman_task = self._foreman_asking_to_push(
            "inferred", subject=False, gates_bound_to=["task"]
        )
        hold = self.coordinator.latest_hold(self.coordinator.inspect_task(foreman_task["id"])["task"])
        self.assertEqual(hold["subject_task_id"], task["id"])
        self.assertEqual(hold["snapshot"]["scope"], "subject")
        self.assertEqual(hold["snapshot"]["branch"], task["branch"])
        self.commit_on_task_branch(task, "one more commit nobody was shown")
        with self.assertRaisesRegex(SafetyError, r"changed after it asked"):
            self.coordinator.release_task_hold(foreman_task["id"], action="push", confirm=True)

    def test_a_leads_other_protected_actions_keep_the_project_binding(self) -> None:
        root, project, task, foreman_task = self._foreman_asking_to_push(
            "external", subject=False, action="external"
        )
        hold = self.coordinator.latest_hold(self.coordinator.inspect_task(foreman_task["id"])["task"])
        self.assertEqual(hold["snapshot"]["scope"], "project")
        self._move_project_root_head(root)
        with self.assertRaisesRegex(SafetyError, r"changed after it asked"):
            self.coordinator.release_task_hold(foreman_task["id"], action="external", confirm=True)

    def test_release_names_the_subjects_branch_and_tip(self) -> None:
        root, project, task, foreman_task = self._foreman_asking_to_push("printed", subject=True)
        tip = self._run_git(Path(task["workspace"]), "rev-parse", "HEAD")
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            cli.main([
                "--state-dir", str(self.state.directory), "approval", "release",
                foreman_task["id"], "--action", "push", "--confirm",
            ])
        text = output.getvalue()
        self.assertNotIn("No worktree to bind", text)
        self.assertIn(task["branch"], text)
        self.assertIn(tip[:12], text)
        self.assertIn(task["id"], text)


class OneProtectedActionHasOneHoldTests(_LeadAskingForApproval, HelmTestCase):
    """A lead and its worker asked for the same upload, and both were held.

    Releasing both would have performed it twice. The second request for the
    same action on the same target is refused, naming the hold that has it.
    """

    def _task_worker(self, task: dict) -> dict:
        return next(
            w for w in self.state.load()["workers"].values() if w["task_id"] == task["id"]
        )

    def test_a_leads_request_for_its_workers_pending_action_is_refused(self) -> None:
        root, project, task, foreman_task = self._foreman_asking_to_push(
            "doubled", subject=True, action="publish", ask=False
        )
        worker = self._task_worker(task)
        lead = self._lead_worker(foreman_task)
        held = self.coordinator.record_worker_message(
            worker["id"], "approval-needed", "publish the render", payload={"action": "publish"}
        )
        self.assertEqual(held["status"], "approval-needed")
        hold = self.coordinator.latest_hold(self.coordinator.inspect_task(task["id"])["task"])
        before = self.state.load()
        with self.assertRaises(SafetyError) as refused:
            self.coordinator.record_worker_message(
                lead["id"], "approval-needed", "publish the render",
                payload={"action": "publish", "subject": task["id"]},
            )
        message = str(refused.exception)
        self.assertIn(task["id"], message)
        self.assertIn(worker["id"], message)
        self.assertIn(hold["id"], message)
        # Nothing about the refused request was recorded.
        after = self.state.load()
        self.assertIsNone(self.coordinator.latest_hold(after["tasks"][foreman_task["id"]]))
        self.assertEqual(len(after["messages"]), len(before["messages"]))

    def test_the_workers_request_after_the_leads_is_refused_too(self) -> None:
        root, project, task, foreman_task = self._foreman_asking_to_push(
            "doubledback", subject=True, action="push"
        )
        worker = self._task_worker(task)
        with self.assertRaisesRegex(SafetyError, rf"task {foreman_task['id']} already has a waiting hold"):
            self.coordinator.record_worker_message(
                worker["id"], "approval-needed", "push my branch", payload={"action": "push"}
            )

    def test_a_different_action_or_a_settled_hold_is_not_a_duplicate(self) -> None:
        root, project, task, foreman_task = self._foreman_asking_to_push(
            "distinct", subject=True, action="publish", ask=False
        )
        worker = self._task_worker(task)
        lead = self._lead_worker(foreman_task)
        self.coordinator.record_worker_message(
            worker["id"], "approval-needed", "push my branch", payload={"action": "push"}
        )
        # Publishing is a different action from pushing: both may wait.
        held = self.coordinator.record_worker_message(
            lead["id"], "approval-needed", "publish it",
            payload={"action": "publish", "subject": task["id"]},
        )
        self.assertEqual(held["status"], "approval-needed")
        # Once the worker's push hold is withdrawn, the lead may ask for it.
        self.coordinator.withdraw_task_hold(worker["id"], reason="the lead will carry it")
        self.coordinator.withdraw_task_hold(lead["id"], reason="ask for the push instead")
        held = self.coordinator.record_worker_message(
            lead["id"], "approval-needed", "push it",
            payload={"action": "push", "subject": task["id"]},
        )
        self.assertEqual(held["status"], "approval-needed")


class NoBranchLeavesUnreviewedTests(HelmTestCase):
    """A standard or critical branch is pushed only after a review of that tip.

    No code checked for one: a lead could ask, the commander could release,
    and an unreviewed branch reached the remote.
    """

    def _task_with_work(self, name: str, *, shape: str | None = None, review: bool = True):
        root = self.repo(name)
        project = self.coordinator.register_project(name.title(), str(root), project_id=name)
        if not review:
            with self.coordinator.store.locked() as data:
                data["projects"][project["id"]]["review"] = False
        task = self.coordinator.create_task(project["id"], "make the change", shape=shape)
        worker = self.coordinator.prepare_external_worker(
            task["id"], [sys.executable, "-c", ""], execution="external"
        )
        self.commit_on_task_branch(task, "the change")
        return root, project, task, worker

    def _ask(self, worker: dict, action: str = "push", **extra) -> dict:
        return self.coordinator.record_worker_message(
            worker["id"], "approval-needed", f"ready to {action}",
            payload={"action": action, **extra},
        )

    def test_a_push_request_needs_an_approved_review_of_its_exact_tip(self) -> None:
        root, project, task, worker = self._task_with_work("unreviewed")
        for action in ("push", "publish"):
            with self.assertRaisesRegex(
                SafetyError, rf"no review has been run.*helm review {task['id']}"
            ):
                self._ask(worker, action)
        self.assertIsNone(self.coordinator.latest_hold(self.coordinator.inspect_task(task["id"])["task"]))

        self.pass_review(task, "CHANGES-REQUESTED -- the loop never ends")
        with self.assertRaisesRegex(SafetyError, r"latest review returned CHANGES-REQUESTED"):
            self._ask(worker)

        self.pass_review(task)
        self.assertEqual(self._ask(worker)["status"], "approval-needed")

        # An approval of the old tip says nothing about a commit added since.
        self.coordinator.withdraw_task_hold(worker["id"], reason="one more change")
        self.commit_on_task_branch(task, "added after the review")
        with self.assertRaisesRegex(SafetyError, r"approved review covered [0-9a-f]{12}, not this tip"):
            self._ask(worker)

    def test_a_reviewer_cannot_name_the_tip_it_approved(self) -> None:
        root, project, task, worker = self._task_with_work("forged")
        tip = self._run_git(Path(task["workspace"]), "rev-parse", "HEAD")
        review = self.coordinator.create_task(
            project["id"], "review", role="reviewer", reviews=task["id"], read_only=True
        )
        reviewer = self.coordinator.prepare_external_worker(
            review["id"], [sys.executable, "-c", ""], execution="external"
        )
        # The tip is read from git as the result lands, whatever the payload says.
        self.coordinator.record_worker_message(
            reviewer["id"], "result", "APPROVED", payload={"reviewed_tip": "f" * 40}
        )
        stored = [
            m for m in self.coordinator.inspect_task(review["id"])["messages"] if m["kind"] == "result"
        ][-1]
        self.assertEqual(stored["payload"]["reviewed_tip"], tip)

    def test_a_worker_cannot_borrow_a_small_tasks_exemption_with_subject(self) -> None:
        """--subject on a worker's own request named the review policy, not the bytes.

        The snapshot bound the worker's own checkout while the review check
        read the named task, so naming an exempt small task waved an
        unreviewed standard branch through.
        """
        root, project, task, worker = self._task_with_work("borrowed")
        small = self.coordinator.create_task(project["id"], "a tiny thing", shape="small")
        with self.assertRaisesRegex(HelmError, r"--subject is for a lead"):
            self._ask(worker, subject=small["id"])
        self.assertIsNone(
            self.coordinator.latest_hold(self.coordinator.inspect_task(task["id"])["task"])
        )
        # Naming itself is harmless and binds the same thing.
        with self.assertRaisesRegex(SafetyError, r"no review has been run"):
            self._ask(worker, subject=task["id"])

    def test_action_start_reviews_the_task_the_authorization_binds(self) -> None:
        root, project, task, worker = self._task_with_work("boundstart")
        small = self.coordinator.create_task(project["id"], "a tiny thing", shape="small")
        self.pass_review(task)
        self._ask(worker)
        self.coordinator.release_task_hold(task["id"], action="push", confirm=True)
        # A hold carrying a subject it does not bind (as an older request
        # could), and a review of the bound tip overturned since.
        with self.coordinator.store.locked() as data:
            self.coordinator.task_hold(data["tasks"][task["id"]])["subject_task_id"] = small["id"]
        self.pass_review(task, "CHANGES-REQUESTED -- found a race")
        with self.assertRaisesRegex(SafetyError, r"do not act: .*helm review"):
            self.coordinator.start_authorized_action(worker["id"])

    def test_only_projects_that_declined_review_are_exempt_and_small_is_not(self) -> None:
        root, project, task, worker = self._task_with_work("tiny", shape="small")
        with self.assertRaisesRegex(SafetyError, rf"shaped small.*no review has been run.*helm review {task['id']}"):
            self._ask(worker)
        self.pass_review(task)
        self.assertEqual(self._ask(worker)["status"], "approval-needed")
        root, project, task, worker = self._task_with_work("declined", review=False)
        self.assertEqual(self._ask(worker)["status"], "approval-needed")

    def test_a_lead_push_is_gated_on_its_subjects_review(self) -> None:
        root, project, task, worker = self._task_with_work("lead-gated")
        foreman_task = self.coordinator.create_foreman_task(project["id"])
        lead = self.coordinator.prepare_external_worker(
            foreman_task["id"], [sys.executable, "-c", ""], execution="external"
        )
        with self.assertRaisesRegex(SafetyError, rf"helm review {task['id']}"):
            self._ask(lead, subject=task["id"])
        self.pass_review(task)
        self.assertEqual(self._ask(lead, subject=task["id"])["status"], "approval-needed")

    def test_action_start_refuses_a_tip_whose_review_was_overturned(self) -> None:
        root, project, task, worker = self._task_with_work("overturned")
        self.pass_review(task)
        self._ask(worker)
        self.coordinator.release_task_hold(task["id"], action="push", confirm=True)
        # A later reviewer of the same tip objects; the latest word stands.
        self.pass_review(task, "CHANGES-REQUESTED -- found a race")
        with self.assertRaisesRegex(SafetyError, r"do not act: .*helm review"):
            self.coordinator.start_authorized_action(worker["id"])
        hold = self.coordinator.latest_hold(self.coordinator.inspect_task(task["id"])["task"])
        self.assertEqual(hold["status"], "authorized-pending-delivery")
        self.assertIsNone(hold["authorization"]["ticket_consumed_at"])

    def test_publishing_a_branch_refuses_an_unreviewed_tip(self) -> None:
        root, project, task, worker = self._task_with_work("published")
        remote = Path(self.temp.name) / "published-remote.git"
        subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
        subprocess.run(["git", "-C", str(root), "remote", "add", "origin", str(remote)], check=True)
        with self.assertRaisesRegex(SafetyError, rf"no review has been run.*helm review {task['id']}"):
            self.coordinator.publish_task_branch(task["id"], confirm=True)
        self.assertEqual(self._run_git(remote, "branch", "--list"), "")
        self.pass_review(task)
        pushed = self.coordinator.publish_task_branch(task["id"], confirm=True)
        self.assertEqual(pushed["branch"], task["branch"])
        self.assertIn(task["branch"], self._run_git(remote, "branch", "--list"))


class AReleasedHoldIsTheWorkersMoveTests(HelmTestCase):
    """After release, an open hold waits on the worker, and a gone worker ends it.

    A released hold stays open until the asking session runs action-start.
    `helm pending` listed it as the commander's ask for hours meanwhile, and
    when the push went another way or the session died, nothing ever closed
    it: the task stayed in approval-needed.
    """

    def _asking(self, name: str, action: str = "push", *, status: str = "") -> tuple[Path, dict, dict]:
        root = self.repo(name)
        project = self.coordinator.register_project(name, str(root), project_id=name)
        task = self.coordinator.create_task(project["id"], "write it and push it")
        worker = self.coordinator.prepare_external_worker(
            task["id"], [sys.executable, "-c", ""], execution="external"
        )
        self.commit_on_task_branch(task, "the change")
        self.pass_review(task)
        if status:
            with self.state.locked() as data:
                data["tasks"][task["id"]]["status"] = status
        self.coordinator.record_worker_message(
            worker["id"], "approval-needed", f"ready to {action} the branch",
            payload={"action": action},
        )
        return root, task, worker

    def _released(self, name: str, action: str = "push", *, status: str = "") -> tuple[Path, dict, dict]:
        root, task, worker = self._asking(name, action, status=status)
        self.coordinator.release_task_hold(task["id"], action=action, confirm=True)
        self.coordinator.mark_hold_delivered(task["id"], delivered=True)
        return root, task, worker

    def _hold(self, task_id: str) -> dict:
        return self.coordinator.latest_hold(self.coordinator.inspect_task(task_id)["task"])

    def _pending(self) -> str:
        buffer = io.StringIO()
        with mock.patch.object(type(self.coordinator), "worker_health", return_value=[]), \
             contextlib.redirect_stdout(buffer):
            cli.main(["--state-dir", str(self.state.directory), "pending"])
        return buffer.getvalue()

    def test_a_released_and_delivered_hold_is_the_workers_move_not_an_ask(self) -> None:
        _root, task, worker = self._released("workersmove")
        entry = next(
            e for e in self.coordinator.open_escalations() if e["task_id"] == task["id"]
        )
        self.assertTrue(entry.get("authorized_at"))

        printed = self._pending()
        asks, _sep, authorized = printed.partition("Already authorized, waiting on the worker")
        # Neither the escalation nor the report that raised it is still an ask.
        self.assertNotIn("ready to push", asks)
        self.assertIn(f"authorized, waiting on worker {worker['id']} since", authorized)

    def test_a_request_still_waiting_on_the_commander_stays_an_ask(self) -> None:
        _root, _task, worker = self._asking("stillasks")
        printed = self._pending()
        self.assertIn(f"approval-needed {worker['id']}: ready to push", printed)
        self.assertNotIn("authorized, waiting", printed)

    def test_the_root_pushing_the_branch_closes_the_request_it_made_moot(self) -> None:
        root, task, _worker = self._released("overtaken")
        remote = Path(self.temp.name) / "overtaken-remote.git"
        subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
        subprocess.run(["git", "-C", str(root), "remote", "add", "origin", str(remote)], check=True)

        self.coordinator.publish_task_branch(task["id"], confirm=True)

        self.assertEqual(self._hold(task["id"])["status"], "closed")
        record = self.coordinator.inspect_task(task["id"])["task"]
        self.assertNotEqual(record["status"], "approval-needed")
        self.assertNotIn(
            task["id"], {e["task_id"] for e in self.coordinator.open_escalations()}
        )

    def _origin(self, root: Path, name: str) -> Path:
        remote = Path(self.temp.name) / f"{name}-remote.git"
        subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
        subprocess.run(["git", "-C", str(root), "remote", "add", "origin", str(remote)], check=True)
        return remote

    def test_the_root_push_sends_the_reviewed_commit_not_a_later_one(self) -> None:
        """The tip was checked, then the branch NAME pushed.

        A commit landing between the two went to the remote unreviewed.
        """
        root, task, _worker = self._released("pinnedpush")
        remote = self._origin(root, "pinnedpush")
        reviewed = self._run_git(Path(task["workspace"]), "rev-parse", "HEAD")
        original = self.coordinator._review_refusal

        def then_commit(*args, **kwargs):
            refusal = original(*args, **kwargs)
            self.commit_on_task_branch(task, "slipped in after the check")
            return refusal

        with mock.patch.object(self.coordinator, "_review_refusal", side_effect=then_commit):
            pushed = self.coordinator.publish_task_branch(task["id"], confirm=True)

        self.assertEqual(self._run_git(remote, "rev-parse", f"refs/heads/{task['branch']}"), reviewed)
        self.assertEqual(pushed["tip"], reviewed)
        record = self.coordinator.inspect_task(task["id"])["task"]
        self.assertEqual(record["delivery"]["pushed_tip"], reviewed)
        self.assertEqual(record["delivery"]["events"][-1]["tip"], reviewed)

    def test_a_push_of_another_commit_leaves_a_request_about_this_one_open(self) -> None:
        root, task, _worker = self._released("othertip")
        self._origin(root, "othertip")
        self.commit_on_task_branch(task, "a newer, separately reviewed commit")
        self.pass_review(task)

        self.coordinator.publish_task_branch(task["id"], confirm=True)

        self.assertEqual(self._hold(task["id"])["status"], "authorized-pending-delivery")

    def test_an_authorization_whose_session_ended_is_abandoned(self) -> None:
        _root, task, worker = self._released("sessiongone", action="publish")
        self.coordinator.stop_worker(worker["id"], reason="its session ended")
        # Stopping keeps the hold for repair; nothing has abandoned it yet.
        self.assertEqual(self._hold(task["id"])["status"], "authorized-pending-delivery")

        self.assertEqual(self.coordinator.abandon_unreachable_authorizations(), [task["id"]])

        self.assertEqual(self._hold(task["id"])["status"], "abandoned")
        record = self.coordinator.inspect_task(task["id"])["task"]
        self.assertNotEqual(record["status"], "approval-needed")
        self.assertNotIn(
            task["id"], {e["task_id"] for e in self.coordinator.open_escalations()}
        )
        self.assertEqual(self.coordinator.abandon_unreachable_authorizations(), [])

    def test_a_finished_task_overtaken_by_the_roots_push_goes_back_to_finished(self) -> None:
        root, task, worker = self._released("finished", status="completed")
        self.assertEqual(self._hold(task["id"])["prior_status"], "completed")
        self.coordinator.stop_worker(worker["id"], reason="its session ended")
        remote = Path(self.temp.name) / "finished-remote.git"
        subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
        subprocess.run(["git", "-C", str(root), "remote", "add", "origin", str(remote)], check=True)

        self.coordinator.publish_task_branch(task["id"], confirm=True)

        self.assertEqual(
            self.coordinator.inspect_task(task["id"])["task"]["status"], "completed"
        )

    def test_a_request_not_yet_decided_is_left_for_repair(self) -> None:
        _root, task, worker = self._asking("leftforrepair")
        self.coordinator.stop_worker(worker["id"], reason="its session ended")
        self.assertEqual(self.coordinator.abandon_unreachable_authorizations(), [])
        self.assertEqual(self._hold(task["id"])["status"], "waiting")
