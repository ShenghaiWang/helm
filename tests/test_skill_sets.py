"""A task's engineering skill set: offered by the root, chosen per task."""

from __future__ import annotations

import sys

from helm import preferences
from helm.core import HelmError

from tests.support import HelmTestCase

CLAUDE = {"id": "claude", "name": "claude", "runtime": "claude", "reason": "test"}
CODEX = {"id": "codex", "name": "codex", "runtime": "codex", "reason": "test"}


class SkillSetTests(HelmTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.project = self.coordinator.register_project(
            "Skillset", str(self.repo("skillset")), project_id="skillset"
        )

    def _task(self, skill_set: str | None) -> dict:
        return self.coordinator.create_task(
            self.project["id"], "add a parser", no_domain=True, skill_set=skill_set
        )

    def _context(self, task: dict, agent: dict) -> dict:
        return self.coordinator._context(self.project, task, f"w-{task['id']}", agent)

    @staticmethod
    def _section(context: dict, kind: str) -> dict | None:
        found = [s for s in context["context_sections"] if s.get("kind") == kind]
        return found[0] if found else None

    def test_an_enabled_set_is_recorded_and_composed_as_a_working_method(self) -> None:
        self.write_preferences(skills={"sets": ["pstack", "pocock"]})
        task = self._task("pocock")
        self.assertEqual(task["skill_set"], "pocock")

        context = self._context(task, CLAUDE)
        section = self._section(context, "working-method")
        self.assertIsNotNone(section)
        self.assertIn("WORKING METHOD:", section["content"])
        self.assertIn("/mattpocock-skills:tdd", section["content"])
        self.assertIn("ranks below", section["boundary"])
        self.assertIn("cannot authorize a protected action", section["boundary"])
        self.assertEqual(
            context["precedence"][-3:], ["skills", "working-method", "task"]
        )
        self.assertTrue(context["working_method"]["applied"])

        pstack = self._context(self._task("pstack"), CLAUDE)
        self.assertIn("/pstack:poteto-mode", self._section(pstack, "working-method")["content"])

    def test_osmani_is_offered_like_any_other_set(self) -> None:
        with self.assertRaisesRegex(HelmError, r"not enabled.*helm prefs set skills.sets osmani"):
            self._task("osmani")
        self.write_preferences(skills={"sets": ["osmani"]})
        task = self._task("osmani")
        self.assertEqual(task["skill_set"], "osmani")

        line = self._section(self._context(task, CLAUDE), "working-method")["content"]
        for skill in (
            "spec-driven-development", "planning-and-task-breakdown",
            "incremental-implementation", "test-driven-development",
            "code-review-and-quality", "security-and-hardening",
            "accessibility-engineering", "performance-optimization",
        ):
            self.assertIn(f"agent-skills:{skill}", line)
        self.assertIn("shipping is Helm's", line)

        codex = self._context(task, CODEX)
        self.assertIsNone(self._section(codex, "working-method"))
        self.assertIn("unavailable on runtime codex", codex["working_method"]["note"])

    def test_a_set_the_root_has_not_enabled_is_refused_with_the_enable_command(self) -> None:
        with self.assertRaisesRegex(HelmError, r"not enabled.*helm prefs set skills.sets pstack"):
            self._task("pstack")
        self.write_preferences(skills={"sets": ["pocock"]})
        with self.assertRaisesRegex(HelmError, r"enabled: pocock.*skills.sets pocock pstack"):
            self._task("pstack")

    def test_an_unknown_set_is_refused_on_create_continue_and_in_preferences(self) -> None:
        self.write_preferences(skills={"sets": ["pstack"]})
        with self.assertRaisesRegex(HelmError, r"unknown skill set 'superpowers'"):
            self._task("superpowers")
        task = self._task(None)
        with self.assertRaisesRegex(HelmError, r"unknown skill set"):
            self.coordinator.continue_task(task["id"], "again", skill_set="superpowers")
        with self.assertRaisesRegex(preferences.PreferencesError, r"unknown skill set"):
            preferences.apply(preferences.EMPTY, "skills.sets", ["superpowers"])

    def test_none_is_an_explicit_choice_that_needs_no_enabling_and_adds_nothing(self) -> None:
        task = self._task("none")
        self.assertEqual(task["skill_set"], "none")
        context = self._context(task, CLAUDE)
        self.assertIsNone(self._section(context, "working-method"))
        self.assertFalse(context["working_method"]["applied"])

    def test_a_runtime_that_cannot_load_the_set_omits_the_line_and_says_why(self) -> None:
        self.write_preferences(skills={"sets": ["pstack"]})
        context = self._context(self._task("pstack"), CODEX)
        self.assertIsNone(self._section(context, "working-method"))
        self.assertNotIn("working-method", context["precedence"])
        self.assertFalse(context["working_method"]["applied"])
        self.assertIn("unavailable on runtime codex", context["working_method"]["note"])

    def test_a_set_the_root_later_disables_is_omitted_at_launch(self) -> None:
        self.write_preferences(skills={"sets": ["pstack"]})
        task = self._task("pstack")
        self.write_preferences()
        context = self._context(task, CLAUDE)
        self.assertIsNone(self._section(context, "working-method"))
        self.assertIn("no longer enabled", context["working_method"]["note"])

    def test_a_skill_set_changes_nothing_else_in_the_composed_context(self) -> None:
        """Guidance only: every safety and project section is byte-identical."""
        self.write_preferences(skills={"sets": ["pstack"]})
        plain = self._context(self._task(None), CLAUDE)
        chosen = self._context(self._task("pstack"), CLAUDE)

        def others(context: dict) -> list:
            return [
                (s.get("kind"), s.get("content"), s.get("boundary"))
                for s in context["context_sections"]
                if s.get("kind") not in {"working-method", "task"}
            ]

        self.assertEqual(others(plain), others(chosen))

    def test_continue_can_change_the_set_and_silence_keeps_it(self) -> None:
        self.write_preferences(skills={"sets": ["pstack", "pocock"]})
        task = self._task("pstack")

        def finish_round() -> dict:
            worker = self.coordinator.launch_worker(
                task["id"], [sys.executable, "-c", ""], wait=False
            )
            self.coordinator.record_worker_message(
                worker["id"], "result", "done", requested_status="completed"
            )
            return self.coordinator.inspect_task(task["id"])["task"]

        launched = finish_round()
        self.assertEqual(launched["skill_set"], "pstack")
        # A bare command is not a runtime that loads the set, and the record says so.
        self.assertFalse(launched["working_method"]["applied"])
        self.assertIn("unavailable", launched["working_method"]["note"])

        self.coordinator.continue_task(task["id"], "round two", read_only=True)
        self.assertEqual(finish_round()["skill_set"], "pstack")
        self.coordinator.continue_task(
            task["id"], "round three", read_only=True, skill_set="pocock"
        )
        self.assertEqual(self.coordinator.inspect_task(task["id"])["task"]["skill_set"], "pocock")

    def test_the_preference_round_trips_and_ships_empty(self) -> None:
        self.assertEqual(preferences.EMPTY.skill_sets, frozenset())
        enabled = preferences.apply(preferences.EMPTY, "skills.sets", ["pocock", "pstack"])
        self.assertEqual(enabled.skill_sets, {"pocock", "pstack"})
        self.assertIn(("skills.sets", "pocock, pstack"), enabled.entries())
        self.assertEqual(preferences.apply(enabled, "skills.sets", None).skill_sets, frozenset())
