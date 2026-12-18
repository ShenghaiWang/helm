"""`helm review` of a read-only task's outputs, and the same-model refusal."""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path
from unittest import mock

from helm.core import HelmError, SafetyError
from helm.herdr import HerdrAdapter
from helm.preferences import Preferences

from tests.support import FakeHerdr, HelmTestCase

_PICK = {"agent": "codex", "command": None, "independence": "different-runtime", "reason": "test"}


def _handed_round(text: str) -> dict:
    match = re.search(r"--review-round (rv-[0-9a-f]{12})", text)
    assert match, f"the handoff names no review round: {text!r}"
    return {"review_episode": match.group(1)}


class OutputsReviewTests(HelmTestCase):
    def _read_only_task(self, name: str, author_command: list[str] | None = None) -> tuple[dict, dict]:
        root = self.repo(name)
        project = self.coordinator.register_project(name.title(), str(root), project_id=name)
        task = self.coordinator.create_task(project["id"], "find out how X works", read_only=True)
        author = self.coordinator.launch_worker(
            task["id"], author_command or [sys.executable, "-c", ""], wait=False
        )
        return self.coordinator.store.load()["tasks"][task["id"]], author

    def _out(self, task: dict) -> Path:
        return Path(task["workspace"]) / ".helm-out"

    def _reviewer_tasks(self, task_id: str) -> list[dict]:
        return [
            t for t in self.coordinator.store.load()["tasks"].values()
            if t.get("role") == "reviewer" and t.get("reviews") == task_id
        ]

    def test_a_read_only_task_with_outputs_is_reviewed_and_pinned_to_their_bytes(self) -> None:
        task, author = self._read_only_task("outputsreview")
        report = self._out(task) / "report.md"
        report.write_text("X works by Y (see helm/core.py)\n", encoding="utf-8")
        self.coordinator.record_worker_message(
            author["id"], "artifact", "findings", payload={"path": ".helm-out/report.md"}
        )
        adapter = HerdrAdapter(self.coordinator, FakeHerdr())
        briefs: list[str] = []

        def fake_launch(review_task_id, command, wait=False):
            briefs.append(self.coordinator.store.load()["tasks"][review_task_id]["brief"])
            worker = self.coordinator.launch_worker(review_task_id, [sys.executable, "-c", ""], wait=False)
            self.coordinator.record_worker_message(worker["id"], "result", "APPROVED claims check out")
            return worker

        with mock.patch.object(adapter, "launch_task", side_effect=fake_launch), \
             mock.patch.object(self.coordinator, "pick_reviewer_agent", return_value=_PICK):
            outcome = adapter.run_review_cycle(task["id"], rounds=1, timeout=1.0)

        self.assertEqual(outcome["verdict"], "approved")
        [reviewer] = self._reviewer_tasks(task["id"])
        self.assertEqual(reviewer["review_subject"], "outputs")
        self.assertEqual([Path(f["path"]).name for f in reviewer["review_outputs"]], ["report.md"])
        self.assertEqual(
            reviewer["review_tip"],
            HerdrAdapter._outputs_fingerprint(reviewer["review_outputs"]),
        )
        self.assertIn("OUTPUTS of read-only task", briefs[0])
        self.assertIn("report.md", briefs[0])
        self.assertIn("find out how X works", briefs[0])
        self.assertNotIn("Review the change on branch", briefs[0])
        # Reviewing it does not make it deliverable.
        with self.assertRaises(SafetyError):
            self.coordinator.approve_task(task["id"])

    def test_an_unreported_file_under_helm_out_is_reviewed_and_a_link_out_is_not(self) -> None:
        task, _author = self._read_only_task("unreported")
        (self._out(task) / "notes.md").write_text("forgot to report this\n", encoding="utf-8")
        secret = Path(self.temp.name) / "outside.txt"
        secret.write_text("not the task's\n", encoding="utf-8")
        os.symlink(secret, self._out(task) / "link.txt")
        files = HerdrAdapter(self.coordinator, FakeHerdr())._review_outputs(
            self.coordinator.store.load(), task
        )
        self.assertEqual([Path(f["path"]).name for f in files], ["notes.md"])

    def test_a_read_only_task_with_no_outputs_is_refused_before_a_reviewer_starts(self) -> None:
        task, _author = self._read_only_task("nooutputs")
        adapter = HerdrAdapter(self.coordinator, FakeHerdr())
        with mock.patch.object(adapter, "launch_task") as launch, \
             self.assertRaisesRegex(HelmError, r"reported no artifact and wrote nothing"):
            adapter.run_review_cycle(task["id"], rounds=1, timeout=0.1)
        launch.assert_not_called()

    def test_a_revised_output_is_a_new_round_and_the_author_is_told_not_to_commit(self) -> None:
        task, author = self._read_only_task("revised")
        report = self._out(task) / "report.md"
        report.write_text("first draft\n", encoding="utf-8")
        adapter = HerdrAdapter(self.coordinator, FakeHerdr())
        original_launch = adapter.launch_task
        to_author: list[str] = []
        to_reviewer: list[str] = []

        def fake_launch(review_task_id, command, wait=False):
            worker = original_launch(review_task_id, command, wait=wait)
            self.coordinator.record_worker_message(worker["id"], "result", "CHANGES-REQUESTED unsupported claim")
            return worker

        def fake_answer(worker_id, text):
            if worker_id == author["id"]:
                to_author.append(text)
                report.write_text("second draft, with evidence\n", encoding="utf-8")
                self.coordinator.record_worker_message(worker_id, "result", "revised")
            else:
                to_reviewer.append(text)
                self.coordinator.record_worker_message(
                    worker_id, "result", "APPROVED", payload=_handed_round(text)
                )
            return True

        with mock.patch.object(adapter, "launch_task", side_effect=fake_launch), \
             mock.patch.object(adapter, "answer_worker", side_effect=fake_answer), \
             mock.patch.object(self.coordinator, "pick_reviewer_agent", return_value={
                 **_PICK, "command": [sys.executable, "-c", "import time; time.sleep(60)"],
             }):
            outcome = adapter.run_review_cycle(task["id"], rounds=2, timeout=1.0)

        self.assertEqual(outcome["verdict"], "approved")
        self.assertIn("commit nothing", to_author[0])
        self.assertIn("outputs fingerprint", to_reviewer[0])
        [reviewer] = self._reviewer_tasks(task["id"])
        first, second = (r["tip"] for r in reviewer["review_rounds"])
        self.assertNotEqual(first, second)
        self.assertEqual(second, HerdrAdapter._outputs_fingerprint(reviewer["review_outputs"]))


    def test_more_outputs_than_one_review_can_pin_are_refused(self) -> None:
        task, _author = self._read_only_task("toomany")
        for index in range(4):
            (self._out(task) / f"part-{index}.md").write_text(str(index), encoding="utf-8")
        adapter = HerdrAdapter(self.coordinator, FakeHerdr())
        with mock.patch.object(HerdrAdapter, "_OUTPUTS_LIMIT", 3), \
             mock.patch.object(adapter, "launch_task") as launch, \
             self.assertRaisesRegex(HelmError, r"4 output files, more than the 3"):
            adapter.run_review_cycle(task["id"], rounds=1, timeout=0.1)
        launch.assert_not_called()

    def test_an_unreadable_output_is_refused_rather_than_left_out(self) -> None:
        if os.geteuid() == 0:
            self.skipTest("root reads a mode-0 file")
        task, _author = self._read_only_task("unreadable")
        (self._out(task) / "real.md").write_text("ok", encoding="utf-8")
        locked = self._out(task) / "locked.md"
        locked.write_text("hidden", encoding="utf-8")
        locked.chmod(0)
        adapter = HerdrAdapter(self.coordinator, FakeHerdr())
        try:
            with mock.patch.object(adapter, "launch_task") as launch, \
                 self.assertRaisesRegex(HelmError, r"locked\.md cannot be read"):
                adapter.run_review_cycle(task["id"], rounds=1, timeout=0.1)
        finally:
            locked.chmod(0o600)
        launch.assert_not_called()


class SameModelReviewTests(HelmTestCase):
    def _reviewer_model_created(self, task: dict, review_model: str | None, **kwargs) -> str | None:
        """The model a review would create its reviewer task with, under `review.model`."""
        created: list[str | None] = []

        def capture(project_id, brief, **create_kwargs):
            created.append(create_kwargs.get("model"))
            raise HelmError("captured")

        adapter = HerdrAdapter(self.coordinator, FakeHerdr())
        prefs = Preferences(review_model=review_model)
        with mock.patch.object(self.coordinator, "preferences", return_value=prefs), \
             mock.patch.object(self.coordinator, "create_task", side_effect=capture), \
             mock.patch.object(self.coordinator, "pick_reviewer_agent", return_value=_PICK), \
             self.assertRaisesRegex(HelmError, r"^captured$"):
            adapter.run_review_cycle(task["id"], rounds=1, timeout=0.1, **kwargs)
        return created[0]

    def _pin(self, project_id: str, model: str) -> None:
        with self.coordinator.store.locked() as data:
            data["projects"][project_id]["model"] = model

    def test_review_model_outranks_the_pin_for_the_reviewer_only(self) -> None:
        task = self._committed_task("reviewmodel", "claude-opus-5-5")
        self._pin("reviewmodel", "claude-opus-5-5")
        self.assertEqual(self._reviewer_model_created(task, "gpt-6"), "gpt-6")
        self.assertEqual(
            self._reviewer_model_created(task, "gpt-6", reviewer_model="claude-sonnet-5"),
            "claude-sonnet-5",
        )
        model, _reason = self.coordinator._resolve_model(
            self.coordinator.store.load()["projects"]["reviewmodel"], {"model": None}
        )
        self.assertEqual(model, "claude-opus-5-5", "authors still get the project pin")

    def test_each_refusal_names_the_flag_or_preference_that_fixes_it(self) -> None:
        task = self._committed_task("refusalfix", "claude-opus-5-5")
        adapter = HerdrAdapter(self.coordinator, FakeHerdr())
        cases = [
            ("review.model is the author's", Preferences(review_model="claude-opus-5-5"), {},
             r"helm prefs set review\.model <another-model>`, since this root's review\.model"),
            ("explicit flag", Preferences(), {"reviewer_model": "claude-opus-5-5"},
             r"To fix: pass --reviewer-model <another-model>\.$"),
        ]
        for label, prefs, kwargs, says in cases:
            with self.subTest(label), \
                 mock.patch.object(self.coordinator, "preferences", return_value=prefs), \
                 mock.patch.object(adapter, "launch_task") as launch, \
                 self.assertRaisesRegex(HelmError, says):
                adapter.run_review_cycle(task["id"], rounds=1, timeout=0.1, **kwargs)
            launch.assert_not_called()
        self._pin("refusalfix", "claude-opus-5-5")
        with self.assertRaisesRegex(
            HelmError,
            r"helm prefs set review\.model <another-model>` so reviewers stop inheriting "
            r"what authors run \(project refusalfix pins model claude-opus-5-5\)",
        ):
            adapter.run_review_cycle(task["id"], rounds=1, timeout=0.1)

    def _committed_task(self, name: str, model: str) -> dict:
        root = self.repo(name)
        project = self.coordinator.register_project(name.title(), str(root), project_id=name)
        task = self.coordinator.create_task(project["id"], "write the code")
        self.coordinator.prepare_external_worker(
            task["id"], ["claude", "--model", model, "-p", "x"]
        )
        self.commit_on_task_branch(task)
        return task

    def test_a_reviewer_on_the_authors_own_model_is_refused_on_any_runtime(self) -> None:
        task = self._committed_task("samemodel", "claude-opus-5-5")
        adapter = HerdrAdapter(self.coordinator, FakeHerdr())
        for agent, model in (("claude", "claude-opus-5-5"), ("pi", "anthropic/Claude-Opus-5-5")):
            with self.subTest(agent=agent, model=model), \
                 mock.patch.object(adapter, "launch_task") as launch, \
                 self.assertRaisesRegex(HelmError, r"author ran on that model"):
                adapter.run_review_cycle(
                    task["id"], reviewer_agent=agent, reviewer_model=model, rounds=1, timeout=0.1
                )
            launch.assert_not_called()

    def test_a_reviewer_that_would_inherit_the_authors_pinned_model_is_refused(self) -> None:
        task = self._committed_task("pinnedmodel", "claude-opus-5-5")
        with self.coordinator.store.locked() as data:
            data["projects"]["pinnedmodel"]["model"] = "claude-opus-5-5"
        adapter = HerdrAdapter(self.coordinator, FakeHerdr())
        with mock.patch.object(adapter, "launch_task") as launch, \
             self.assertRaisesRegex(HelmError, r"author ran on that model"):
            adapter.run_review_cycle(task["id"], rounds=1, timeout=0.1)
        launch.assert_not_called()

    def test_a_reviewer_whose_own_command_selects_the_authors_model_is_refused(self) -> None:
        task = self._committed_task("bakedmodel", "claude-opus-5-5")
        adapter = HerdrAdapter(self.coordinator, FakeHerdr())
        baked = {**_PICK, "agent": "baked", "command": ["reviewer", "--model", "Claude-Opus-5-5"]}
        with mock.patch.object(adapter, "launch_task") as launch, \
             mock.patch.object(self.coordinator, "pick_reviewer_agent", return_value=baked), \
             self.assertRaisesRegex(HelmError, r"author ran on that model"):
            adapter.run_review_cycle(task["id"], rounds=1, timeout=0.1)
        launch.assert_not_called()

    def test_a_different_model_is_not_refused(self) -> None:
        task = self._committed_task("othermodel", "claude-opus-5-5")
        adapter = HerdrAdapter(self.coordinator, FakeHerdr())
        with mock.patch.object(adapter, "launch_task", side_effect=HelmError("launched")), \
             mock.patch.object(self.coordinator, "pick_reviewer_agent", return_value=_PICK), \
             self.assertRaisesRegex(HelmError, r"^launched$"):
            adapter.run_review_cycle(
                task["id"], reviewer_model="claude-sonnet-5", rounds=1, timeout=0.1
            )
