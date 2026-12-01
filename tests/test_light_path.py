"""Small work the root creates skips the gate pair and the lead, never the review."""

from __future__ import annotations

import contextlib
import io
import os
import sys
from unittest import mock

from helm import cli
from helm.errors import HelmError, SafetyError
from tests.support import HelmTestCase


class LightPathTests(HelmTestCase):
    def _project(self, name: str):
        root = self.repo(name)
        return self.coordinator.register_project(name.title(), str(root), project_id=name)

    def _live_lead(self, project_id: str) -> tuple[dict, dict]:
        lead_task = self.coordinator.create_foreman_task(project_id)
        lead = self.coordinator.prepare_external_worker(
            lead_task["id"], [sys.executable, "-c", ""], execution="external"
        )
        return lead_task, lead

    def _worked(self, project_id: str, shape: str, *, finish: bool = True) -> tuple[dict, dict]:
        task = self.coordinator.create_task(project_id, "the change", shape=shape)
        worker = self.coordinator.prepare_external_worker(
            task["id"], [sys.executable, "-c", ""], execution="external"
        )
        self.commit_on_task_branch(task)
        if finish:
            self.coordinator.record_worker_message(worker["id"], "result", "done; suite green")
        return task, worker

    def test_a_root_small_task_needs_no_gate_pair_and_says_why_on_the_record(self) -> None:
        project = self._project("lightroot")
        # A live lead whose gates nobody proposed: a lead's create would be refused.
        self._live_lead(project["id"])
        task = self.coordinator.create_task(project["id"], "swap the icon", shape="small")
        self.assertEqual(task["gate_waiver"]["reason"], "shape")
        self.assertEqual(task["gate_waiver"]["by"], "root")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(cli.main(["--state-dir", str(self.state.directory), "inspect", task["id"]]), 0)
        self.assertIn("gates skipped: created by the root shaped small", out.getvalue())
        # Only small is waived on the record; the root's other work is unchanged.
        self.assertIsNone(self.coordinator.create_task(project["id"], "a feature")["gate_waiver"])

    def test_a_settled_lead_pair_is_spent_instead_of_waived(self) -> None:
        project = self._project("lightspent")
        lead_task, lead = self._live_lead(project["id"])
        for gate_type in ("requirement", "solution"):
            with mock.patch.dict(os.environ, {"HELM_WORKER_ID": lead["id"]}):
                self.coordinator.propose_gate(lead_task["id"], gate_type, f"{gate_type}: X")
            self.coordinator.decide_gate(lead_task["id"], gate_type, confirm=True, skip=False)
        task = self.coordinator.create_task(project["id"], "swap the icon", shape="small")
        self.assertIsNone(task["gate_waiver"])
        self.assertEqual(self.state.load()["tasks"][lead_task["id"]]["gates"]["bound_task_id"], task["id"])

    def test_launching_a_root_small_task_appoints_no_lead(self) -> None:
        project = self._project("lightlead")
        task = self.coordinator.create_task(project["id"], "swap the icon", shape="small")
        self.assertEqual(task["driven_by"], "root")
        started: list[str] = []
        with mock.patch.object(
            cli, "_start_foreman", side_effect=lambda c, p, **k: started.append(p) or {"worker": {"id": "w-x"}}
        ):
            self.assertIsNone(cli._ensure_foreman(self.coordinator, project["id"], task_id=task["id"]))
        self.assertEqual(started, [])

    def test_a_leads_small_task_still_needs_its_gate_pair(self) -> None:
        project = self._project("lightlead-gated")
        _lead_task, lead = self._live_lead(project["id"])
        with mock.patch.dict(os.environ, {"HELM_WORKER_ID": lead["id"]}):
            with self.assertRaisesRegex(HelmError, "requirement gate has not been proposed"):
                self.coordinator.create_task(project["id"], "swap the icon", shape="small")

    def test_a_small_task_is_not_approved_or_merged_without_its_review(self) -> None:
        project = self._project("lightreview")
        task, _worker = self._worked(project["id"], "small")
        with self.assertRaisesRegex(SafetyError, rf"shaped small.*no review has been run.*helm review {task['id']}"):
            self.coordinator.approve_task(task["id"], "looks fine")
        with self.assertRaisesRegex(SafetyError, "merge requires an explicit helm task approve"):
            self.coordinator.merge_task(task["id"])
        self.pass_review(task, "CHANGES-REQUESTED -- missed a case")
        with self.assertRaisesRegex(SafetyError, "latest review returned CHANGES-REQUESTED"):
            self.coordinator.approve_task(task["id"], "looks fine")
        self.pass_review(task)
        self.assertEqual(self.coordinator.approve_task(task["id"], "reviewed")["status"], "approved")
        self.assertEqual(self.coordinator.merge_task(task["id"])["status"], "merged")

    def test_reshaping_a_waived_task_away_from_small_makes_its_gates_owed(self) -> None:
        project = self._project("lightreshape")
        task, worker = self._worked(project["id"], "small", finish=False)
        self.pass_review(task)
        self.coordinator.reshape_task(task["id"], "critical", reason="the diff reaches auth")
        refusal = rf"skipped the requirement/solution gates.*shaped critical.*helm gate propose {task['id']}.*helm gate decide {task['id']}"
        with self.assertRaisesRegex(SafetyError, refusal):
            self.coordinator.record_worker_message(
                worker["id"], "approval-needed", "ready to push", payload={"action": "push"}
            )
        self.coordinator.record_worker_message(worker["id"], "result", "done; suite green")
        with self.assertRaisesRegex(SafetyError, refusal):
            self.coordinator.approve_task(task["id"], "ok")
        self.coordinator.propose_gate(task["id"], "requirement", "Done means: X. Out of scope: Y")
        self.coordinator.decide_gate(task["id"], "requirement", confirm=True, skip=False)
        with self.assertRaisesRegex(SafetyError, "the solution gate is owed"):
            self.coordinator.approve_task(task["id"], "ok")
        self.coordinator.propose_gate(task["id"], "solution", "approach: Z; verification: tests")
        self.coordinator.decide_gate(task["id"], "solution", confirm=True, skip=False)
        # The confirmed pair is the contract the next review is judged against.
        self.assertEqual(
            self.coordinator.confirmed_contract_for(task["id"]),
            {"requirement": "Done means: X. Out of scope: Y", "solution": "approach: Z; verification: tests"},
        )
        # Past the gates, critical's own evidence rule still applies.
        with self.assertRaisesRegex(SafetyError, "shaped critical, so approval needs the full suite"):
            self.coordinator.approve_task(task["id"], "ok")

    def test_a_task_that_never_skipped_gates_carries_none(self) -> None:
        project = self._project("lightnone")
        task = self.coordinator.create_task(project["id"], "a feature")
        with self.assertRaisesRegex(HelmError, "only a project's foreman task"):
            self.coordinator.propose_gate(task["id"], "requirement", "goal: X")

    def test_protected_action_authority_is_identical_for_small_and_standard(self) -> None:
        project = self._project("lightauthority")
        refusals: dict[str, list[str]] = {}
        for shape in ("small", "standard"):
            task, worker = self._worked(project["id"], shape)
            self.pass_review(task)
            seen = []
            with mock.patch.dict(os.environ, {"HELM_WORKER_ID": worker["id"]}):
                for act in (
                    lambda: self.coordinator.approve_task(task["id"], "self-approved"),
                    lambda: self.coordinator.merge_task(task["id"]),
                    lambda: self.coordinator.publish_task_branch(task["id"], confirm=True),
                    lambda: self.coordinator.release_task_hold(task["id"], action="push", confirm=True),
                ):
                    with self.assertRaises(SafetyError) as caught:
                        act()
                    seen.append(str(caught.exception).replace(worker["id"], "<worker>"))
            refusals[shape] = seen
            self.assertNotIn(self.state.load()["tasks"][task["id"]]["status"], ("approved", "merged"))
        self.assertEqual(refusals["small"], refusals["standard"])
        self.assertTrue(all("the human's, held at the Helm root" in text for text in refusals["small"]))
