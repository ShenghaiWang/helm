"""The root as a driver: work it launched itself gets no lead appointed beside it."""

from __future__ import annotations

import copy
import sys
from pathlib import Path
from unittest import mock

from helm import cli, watchdog
from tests.support import HelmTestCase


class RootDriverTests(HelmTestCase):
    def _project(self, name: str):
        root = self.repo(name)
        return self.coordinator.register_project(name.title(), str(root), project_id=name)

    def test_a_task_the_root_created_is_driven_by_the_root(self) -> None:
        """No evidence of a lead used to mean "the project's lead, or nobody"."""
        project = self._project("rooted")
        task = self.coordinator.create_task(project["id"], "work the root drives")
        self.assertEqual(task["driven_by"], "root")
        self.assertEqual(self.coordinator.driver_resolution(task["id"]), (None, "root"))
        # A lead task is nobody's charge but its own.
        lead = self.coordinator.create_foreman_task(project["id"])
        self.assertIsNone(lead["driven_by"])

    def test_the_watchdog_does_not_adopt_root_driven_work(self) -> None:
        """Five leads were appointed for one task in a day, each stopped by the root."""
        project = self._project("adopted")
        task = self.coordinator.create_task(project["id"], "root-driven work")
        self.coordinator.prepare_external_worker(task["id"], [sys.executable, "-c", ""])
        appointed: list[str] = []

        def appoint(coordinator, project_id, **kwargs):
            appointed.append(project_id)
            return {"worker": {"id": "w-unwanted"}}

        memory = Path(self.temp.name) / "adopted.json"
        with mock.patch.object(type(self.coordinator), "worker_health", return_value=[]), \
             mock.patch.object(cli, "_start_foreman", side_effect=appoint), \
             mock.patch("helm.core.Coordinator", return_value=self.coordinator), \
             mock.patch.dict("os.environ", {"HELM_STATE_DIR": str(self.state.directory)}):
            reports = watchdog.heal_pass(None, memory)
        self.assertEqual(appointed, [])
        self.assertFalse(any("appointed" in line for line in reports), reports)

    def test_launching_root_driven_work_appoints_no_lead(self) -> None:
        project = self._project("launched")
        task = self.coordinator.create_task(project["id"], "root-driven work")
        started: list[str] = []
        with mock.patch.object(
            cli, "_start_foreman", side_effect=lambda c, p, **k: started.append(p) or {"worker": {"id": "w-x"}}
        ):
            self.assertIsNone(cli._ensure_foreman(self.coordinator, project["id"], task_id=task["id"]))
            # Without a task to judge by, the project-level rule still holds.
            cli._ensure_foreman(self.coordinator, project["id"])
        self.assertEqual(started, [project["id"]])

    def test_stopping_a_lead_hands_its_work_to_the_root(self) -> None:
        """Standing the lead down IS taking over; the record has to say so."""
        project = self._project("handed")
        lead_task = self.coordinator.create_foreman_task(project["id"])
        lead = self.coordinator.prepare_external_worker(lead_task["id"], [sys.executable, "-c", ""])
        with mock.patch.dict("os.environ", {"HELM_WORKER_ID": lead["id"]}):
            for kind, text in (
                ("requirement", "goal: a unit; Done means: X; Out of scope: Y"),
                ("solution", "approach: one; verification: tests"),
            ):
                self.coordinator.propose_gate(lead_task["id"], kind, text)
                with mock.patch.dict("os.environ", {"HELM_WORKER_ID": ""}):
                    self.coordinator.decide_gate(lead_task["id"], kind, confirm=True, skip=False)
            task = self.coordinator.create_task(project["id"], "the lead's work")
        self.assertEqual(self.coordinator.driver_resolution(task["id"])[1], "creator")
        # An open PR still needs a driver; a merged one does not.
        with mock.patch.dict("os.environ", {"HELM_WORKER_ID": lead["id"]}):
            self.coordinator.propose_gate(lead_task["id"], "requirement", "goal: b; Done means: X; Out of scope: Y")
            with mock.patch.dict("os.environ", {"HELM_WORKER_ID": ""}):
                self.coordinator.decide_gate(lead_task["id"], "requirement", confirm=True, skip=False)
            self.coordinator.propose_gate(lead_task["id"], "solution", "approach: two; verification: tests")
            with mock.patch.dict("os.environ", {"HELM_WORKER_ID": ""}):
                self.coordinator.decide_gate(lead_task["id"], "solution", confirm=True, skip=False)
            shipped = self.coordinator.create_task(project["id"], "the lead's shipped work")
        with self.coordinator.store.locked() as data:
            data["tasks"][shipped["id"]]["status"] = "merged"
            # Work another live lead adopted stays that lead's.
            data["tasks"][task["id"]]["adopted_by"] = "w-other-live-lead"
        self.coordinator.stop_worker(lead["id"], reason="the root takes over")
        self.assertEqual(self.coordinator.hand_lead_work_to_root(lead["id"]), [])
        with self.coordinator.store.locked() as data:
            data["tasks"][task["id"]]["adopted_by"] = None
            data["tasks"][task["id"]]["status"] = "pr-open"

        handed = self.coordinator.hand_lead_work_to_root(lead["id"])
        self.assertEqual(handed, [task["id"]])
        self.assertEqual(self.coordinator.driver_resolution(task["id"]), (None, "root"))
        self.assertIsNone(self.coordinator.store.load()["tasks"][shipped["id"]].get("driven_by"))
        # A lead appointed for the ticket takes it back: adoption outranks the root.
        with self.coordinator.store.locked() as data:
            data["tasks"][task["id"]]["ticket"] = "TICKET-7"
        new_lead_task = self.coordinator.create_foreman_task(project["id"], ticket="TICKET-7")
        new_lead = self.coordinator.prepare_external_worker(new_lead_task["id"], [sys.executable, "-c", ""])
        self.assertEqual(self.coordinator.hand_root_work_to_lead(new_lead["id"], ticket="TICKET-7"), [task["id"]])
        self.assertEqual(self.coordinator.driver_resolution(task["id"])[1], "adopted")

    def test_a_reviewer_the_root_started_still_reports_to_the_reviewed_tasks_lead(self) -> None:
        project = self._project("reviewed")
        lead_task = self.coordinator.create_foreman_task(project["id"])
        lead = self.coordinator.prepare_external_worker(lead_task["id"], [sys.executable, "-c", ""])
        with mock.patch.dict("os.environ", {"HELM_WORKER_ID": lead["id"]}):
            for kind, text in (
                ("requirement", "goal: a unit; Done means: X; Out of scope: Y"),
                ("solution", "approach: one; verification: tests"),
            ):
                self.coordinator.propose_gate(lead_task["id"], kind, text)
                with mock.patch.dict("os.environ", {"HELM_WORKER_ID": ""}):
                    self.coordinator.decide_gate(lead_task["id"], kind, confirm=True, skip=False)
            task = self.coordinator.create_task(project["id"], "the lead's work")
        review = self.coordinator.create_task(
            project["id"], "review it", role="reviewer", reviews=task["id"]
        )
        self.assertIsNone(review["driven_by"])
        driver, how = self.coordinator.driver_resolution(review["id"])
        self.assertEqual((driver["id"], how), (lead["id"], "reviewed"))

    def test_root_ownership_survives_reviewer_and_creator_inheritance(self) -> None:
        """A reviewer of the root's work, or a task its worker created, is the
        root's too; read as "reviewed" or "creator" with no driver it would be
        orphaned to the watchdog."""
        project = self._project("inherit")
        task = self.coordinator.create_task(project["id"], "root-driven work")
        review = self.coordinator.create_task(
            project["id"], "review it", role="reviewer", reviews=task["id"]
        )
        self.assertEqual(self.coordinator.driver_resolution(review["id"]), (None, "root"))
        coder = self.coordinator.prepare_external_worker(task["id"], [sys.executable, "-c", ""])
        with mock.patch.dict("os.environ", {"HELM_WORKER_ID": coder["id"]}):
            child = self.coordinator.create_task(project["id"], "a look the worker asked for", read_only=True)
        self.assertEqual(self.coordinator.driver_resolution(child["id"]), (None, "root"))
        self.assertFalse(watchdog._driverless(self.coordinator, review["id"], self.coordinator.store.load()))

    def test_a_lead_named_for_a_ticket_takes_the_roots_work_on_it(self) -> None:
        """`helm lead --ticket` and `helm route --ticket` are the hand-off."""
        import argparse

        project = self._project("handoff")
        task = self.coordinator.create_task(project["id"], "root-driven work", ticket="TICKET-9")
        other = self.coordinator.create_task(project["id"], "unrelated root work")
        args = argparse.Namespace(
            project_id=project["id"], ticket="TICKET-9", brief=None, agent=None, model=None,
            effort=None, herdr=False, worker_command_text=[sys.executable, "-c", ""],
            new_lead=True,
        )
        with mock.patch.object(cli.Coordinator, "launch_worker", side_effect=lambda tid, cmd, wait=False: self.coordinator.prepare_external_worker(tid, cmd)):
            cli._cmd_foreman(cli._Context(self.coordinator, self.coordinator.store, None), args)
        lead = self.coordinator.driver_named(project["id"], "TICKET-9")
        self.assertIsNotNone(lead)
        self.assertEqual(self.coordinator.driver_resolution(task["id"])[1], "adopted")
        self.assertEqual(self.coordinator.driver_resolution(other["id"]), (None, "root"))

    def test_stopping_a_lead_hands_over_held_and_blocked_work_but_not_another_leads(self) -> None:
        project = self._project("states")
        lead_task = self.coordinator.create_foreman_task(project["id"])
        lead = self.coordinator.prepare_external_worker(lead_task["id"], [sys.executable, "-c", ""])
        rival_task = self.coordinator.create_foreman_task(project["id"])
        rival = self.coordinator.prepare_external_worker(rival_task["id"], [sys.executable, "-c", ""])
        with mock.patch.dict("os.environ", {"HELM_WORKER_ID": lead["id"]}):
            for kind, text in (
                ("requirement", "goal: a unit; Done means: X; Out of scope: Y"),
                ("solution", "approach: one; verification: tests"),
            ):
                self.coordinator.propose_gate(lead_task["id"], kind, text)
                with mock.patch.dict("os.environ", {"HELM_WORKER_ID": ""}):
                    self.coordinator.decide_gate(lead_task["id"], kind, confirm=True, skip=False)
            held = self.coordinator.create_task(project["id"], "held work")
            looks = [
                self.coordinator.create_task(project["id"], f"look {n}", read_only=True)
                for n in range(3)
            ]
        with self.coordinator.store.locked() as data:
            data["tasks"][held["id"]]["status"] = "approval-needed"
            for status, look in zip(("blocked", "approved", "pr-merged"), looks):
                data["tasks"][look["id"]]["status"] = status
            data["tasks"][looks[1]["id"]]["adopted_by"] = rival["id"]
        self.coordinator.stop_worker(lead["id"], reason="the root takes over")
        handed = set(self.coordinator.hand_lead_work_to_root(lead["id"]))
        self.assertEqual(handed, {held["id"], looks[0]["id"]})
        self.assertEqual(self.coordinator.driver_resolution(looks[1]["id"])[0]["id"], rival["id"])

    def test_helm_lead_for_a_ticket_with_its_lead_already_live_still_hands_off(self) -> None:
        import argparse

        project = self._project("relead")
        # Another ticket's lead is live first, so "the project's lead" is the wrong one.
        other_task = self.coordinator.create_foreman_task(project["id"], ticket="TICKET-4")
        self.coordinator.prepare_external_worker(other_task["id"], [sys.executable, "-c", ""])
        lead_task = self.coordinator.create_foreman_task(project["id"], ticket="TICKET-5")
        lead = self.coordinator.prepare_external_worker(lead_task["id"], [sys.executable, "-c", ""])
        mine = self.coordinator.create_task(project["id"], "the root's own", ticket="TICKET-5")
        args = argparse.Namespace(
            project_id=project["id"], ticket="TICKET-5", brief=None, agent=None, model=None,
            effort=None, herdr=False, worker_command_text=None, new_lead=False,
        )
        with mock.patch.object(type(self.coordinator), "worker_health", return_value=[]):
            self.assertEqual(cli._cmd_foreman(cli._Context(self.coordinator, self.coordinator.store, None), args), 0)
        driver, how = self.coordinator.driver_resolution(mine["id"])
        self.assertEqual((driver["id"], how), (lead["id"], "adopted"))

    def test_stopping_a_continued_lead_hands_over_what_its_earlier_session_adopted(self) -> None:
        """A continued lead keeps its task and changes its session id, so the
        adopter on the record is an earlier session of the same lead."""
        project = self._project("continued")
        lead_task = self.coordinator.create_foreman_task(project["id"])
        first = self.coordinator.prepare_external_worker(lead_task["id"], [sys.executable, "-c", ""])
        task = self.coordinator.create_task(project["id"], "root work the lead adopted")
        with self.coordinator.store.locked() as data:
            data["tasks"][task["id"]]["adopted_by"] = first["id"]
            data["workers"][first["id"]]["status"] = "completed"
            # The replacement session of the same lead task, already stood down.
            second = dict(data["workers"][first["id"]], id="w-second-session", status="stopped")
            data["workers"][second["id"]] = second
        self.assertEqual(self.coordinator.hand_lead_work_to_root("w-second-session"), [task["id"]])
        self.assertEqual(self.coordinator.driver_resolution(task["id"]), (None, "root"))

    def test_a_recovery_appointment_leaves_the_roots_work_alone(self) -> None:
        """Only an appointment the root asked for by name is a hand-off."""
        project = self._project("recovery")
        mine = self.coordinator.create_task(project["id"], "the root's own", ticket="TICKET-3")
        launch = lambda tid, cmd, wait=False: self.coordinator.prepare_external_worker(tid, cmd)
        with mock.patch.object(cli.Coordinator, "launch_worker", side_effect=launch):
            command = [sys.executable, "-c", ""]
            cli._start_foreman(
                self.coordinator, project["id"], herdr=False, command=command, ticket="TICKET-3"
            )
            self.assertEqual(self.coordinator.driver_resolution(mine["id"]), (None, "root"))
            cli._start_foreman(
                self.coordinator, project["id"], herdr=False, command=command,
                ticket="TICKET-3", hand_off=True,
            )
        self.assertEqual(self.coordinator.driver_resolution(mine["id"])[1], "adopted")

    def test_a_pr_event_on_root_driven_work_goes_to_the_commander_not_a_lead(self) -> None:
        project = self._project("watched")
        task = self.coordinator.create_task(project["id"], "root-driven work")
        event = {"task_id": task["id"], "actionable": True, "text": "CI failed"}
        with mock.patch.object(cli, "_start_foreman") as start:
            lead, how = cli._pr_event_lead(self.coordinator, event)
        self.assertIsNone(lead)
        self.assertEqual(how, "root")
        start.assert_not_called()

    def _lead_with_task(self, name: str):
        project = self._project(name)
        lead_task = self.coordinator.create_foreman_task(project["id"])
        lead = self.coordinator.prepare_external_worker(lead_task["id"], [sys.executable, "-c", ""])
        with mock.patch.dict("os.environ", {"HELM_WORKER_ID": lead["id"]}):
            for kind, text in (
                ("requirement", "goal: a unit; Done means: X; Out of scope: Y"),
                ("solution", "approach: one; verification: tests"),
            ):
                self.coordinator.propose_gate(lead_task["id"], kind, text)
                with mock.patch.dict("os.environ", {"HELM_WORKER_ID": ""}):
                    self.coordinator.decide_gate(lead_task["id"], kind, confirm=True, skip=False)
            task = self.coordinator.create_task(project["id"], "the lead's work")
        self.coordinator.allocate_task(task["id"])
        with self.coordinator.store.locked() as data:
            data["tasks"][task["id"]]["status"] = "completed"
        return project, lead, task

    def test_the_root_continuing_a_finished_leads_task_drives_it(self) -> None:
        """A lead that ended without a root `worker stop` left its task naming
        it, so the root's continue-and-launch appointed an idle lead beside it."""
        project, lead, task = self._lead_with_task("resumed")
        with self.coordinator.store.locked() as data:
            data["workers"][lead["id"]]["status"] = "completed"
        self.assertEqual(self.coordinator.driver_resolution(task["id"]), (None, "creator"))
        self.coordinator.continue_task(task["id"], "another round")
        self.assertEqual(self.coordinator.driver_resolution(task["id"]), (None, "root"))
        with mock.patch.object(cli, "_start_foreman") as start:
            cli._ensure_foreman(self.coordinator, project["id"], task_id=task["id"])
        start.assert_not_called()
        self.assertFalse(watchdog._driverless(self.coordinator, task["id"], self.coordinator.store.load()))

    def test_the_root_launching_a_driverless_task_drives_it(self) -> None:
        _, lead, task = self._lead_with_task("relaunched")
        with self.coordinator.store.locked() as data:
            data["workers"][lead["id"]]["status"] = "completed"
            data["tasks"][task["id"]]["status"] = "allocated"
        self.coordinator.prepare_external_worker(task["id"], [sys.executable, "-c", ""])
        self.assertEqual(self.coordinator.driver_resolution(task["id"]), (None, "root"))

    def test_the_root_continuing_a_live_leads_task_leaves_it_the_leads(self) -> None:
        _, lead, task = self._lead_with_task("stilllead")
        self.coordinator.continue_task(task["id"], "another round")
        driver, how = self.coordinator.driver_resolution(task["id"])
        self.assertEqual((driver["id"], how), (lead["id"], "creator"))

    def test_a_long_routed_request_reaches_the_lead_whole(self) -> None:
        """The role document comes first, so the brief limit cut the request."""
        project = self._project("longask")
        finished = self.coordinator.create_task(project["id"], "a first line\n" + "body " * 500)
        # Only a branch with a commit its base lacks is unmerged work.
        self.coordinator.launch_worker(finished["id"], [sys.executable, "-c", (
            "from pathlib import Path; import subprocess; "
            "Path('change.txt').write_text('worker'); "
            "subprocess.run(['git','add','change.txt'],check=True); "
            "subprocess.run(['git','commit','-m','worker change'],check=True)"
        )])
        self.assertEqual(self.coordinator.store.load()["tasks"][finished["id"]]["status"], "completed")
        request = "please do this: " + "detail " * 3000 + "AND THE LAST STEP"
        lead = self.coordinator.create_foreman_task(project["id"], request=request)
        self.assertLessEqual(len(lead["brief"]), 20_000)
        self.assertIsNone(lead["brief_truncated"])
        spills = list((self.state.directory / "briefs").glob("requests-longask-*.md"))
        self.assertEqual(len(spills), 1)
        self.assertIn("AND THE LAST STEP", spills[0].read_text(encoding="utf-8"))
        self.assertIn(f"READ ALL OF THEM at\n  {spills[0]}", lead["brief"])
        # The unmerged list names each task in one line, not its brief.
        self.assertIn(f"- {finished['id']} [completed] ", lead["brief"])
        self.assertNotIn("body body", lead["brief"])

    def test_a_lead_waiting_on_the_commander_does_not_stand_down(self) -> None:
        """A merge elsewhere in the project stood a lead down on top of its open gate."""
        project = self._project("waiting")
        lead_task = self.coordinator.create_foreman_task(project["id"])
        lead = self.coordinator.prepare_external_worker(lead_task["id"], [sys.executable, "-c", ""])
        with self.coordinator.store.locked() as data:
            data["workers"][lead["id"]]["pid"] = None

        def decide(kind: str) -> None:
            self.coordinator.decide_gate(lead_task["id"], kind, confirm=True, skip=False)

        with mock.patch.dict("os.environ", {"HELM_WORKER_ID": lead["id"]}):
            self.coordinator.propose_gate(lead_task["id"], "requirement", "goal: a; Done means: X; Out of scope: Y")
        self.assertIsNone(self.coordinator.stand_down_idle_foreman(project["id"]))
        decide("requirement")
        with mock.patch.dict("os.environ", {"HELM_WORKER_ID": lead["id"]}):
            self.coordinator.propose_gate(lead_task["id"], "solution", "approach: one; verification: tests")
        decide("solution")
        # Decided but not yet spent on a task: the lead's next move is the launch.
        self.assertIsNone(self.coordinator.stand_down_idle_foreman(project["id"]))
        with self.coordinator.store.locked() as data:
            data["tasks"][lead_task["id"]]["gates"]["bound_task_id"] = "t-spent"
        self.coordinator.record_worker_message(lead["id"], "question", "which of two?")
        self.assertIsNone(self.coordinator.stand_down_idle_foreman(project["id"]))
        self.coordinator.record_worker_message(lead["id"], "answer", "the first")
        self.coordinator.record_worker_message(lead["id"], "status", "on it")
        self.coordinator.record_worker_message(lead["id"], "answer", "now this request too")
        self.assertIsNone(self.coordinator.stand_down_idle_foreman(project["id"]))
        self.coordinator.record_worker_message(lead["id"], "status", "done with both")
        self.assertEqual(self.coordinator.stand_down_idle_foreman(project["id"])["id"], lead["id"])

    def _idle_lead(self, name: str):
        project = self._project(name)
        lead_task = self.coordinator.create_foreman_task(project["id"])
        lead = self.coordinator.prepare_external_worker(lead_task["id"], [sys.executable, "-c", ""])
        with self.coordinator.store.locked() as data:
            data["workers"][lead["id"]]["pid"] = None
        return project, lead_task, lead

    def test_a_routed_request_does_not_answer_the_leads_older_escalation(self) -> None:
        project, lead_task, lead = self._idle_lead("unanswered")
        self.coordinator.record_worker_message(lead["id"], "blocker", "which base?")
        self.coordinator.record_worker_message(
            lead["id"], "answer", "and also this", payload={"via": "route"}
        )
        data = self.coordinator.store.load()
        self.assertEqual(
            self.coordinator.lead_awaits_commander(data, data["tasks"][lead_task["id"]]),
            "its escalation is unanswered",
        )
        self.coordinator.record_worker_message(
            lead["id"], "answer", "main", payload={"via": self.coordinator.ANSWER_VIA_DRIVER}
        )
        data = self.coordinator.store.load()
        self.assertEqual(self.coordinator.lead_awaits_commander(data, data["tasks"][lead_task["id"]]), "")

    def test_an_unspent_gate_pair_or_unread_request_holds_a_lead_for_a_day_only(self) -> None:
        """Held forever, a lead that never acted on them could never stand down."""
        project, lead_task, lead = self._idle_lead("agedhold")
        for kind, text in (
            ("requirement", "goal: a; Done means: X; Out of scope: Y"),
            ("solution", "approach: one; verification: tests"),
        ):
            with mock.patch.dict("os.environ", {"HELM_WORKER_ID": lead["id"]}):
                self.coordinator.propose_gate(lead_task["id"], kind, text)
            self.coordinator.decide_gate(lead_task["id"], kind, confirm=True, skip=False)
        self.coordinator.record_worker_message(lead["id"], "answer", "a routed request", payload={"via": "route"})
        self.assertIsNone(self.coordinator.stand_down_idle_foreman(project["id"]))
        with self.coordinator.store.locked() as data:
            for gate in data["tasks"][lead_task["id"]]["gates"].values():
                if isinstance(gate, dict):
                    gate["proposed_at"] = gate["confirmed_at"] = "2020-01-01T00:00:00Z"
        self.assertIsNone(self.coordinator.stand_down_idle_foreman(project["id"]))
        with self.coordinator.store.locked() as data:
            data["messages"][-1]["created_at"] = "2020-01-01T00:00:00Z"
        self.assertEqual(self.coordinator.stand_down_idle_foreman(project["id"])["id"], lead["id"])

    def test_standing_down_picks_the_idle_lead_not_the_waiting_one(self) -> None:
        project = self._project("twoleads")
        leads = []
        for ticket in ("TICKET-1", "TICKET-2"):
            lead_task = self.coordinator.create_foreman_task(project["id"], ticket=ticket)
            lead = self.coordinator.prepare_external_worker(lead_task["id"], [sys.executable, "-c", ""])
            leads.append((lead_task, lead))
        with self.coordinator.store.locked() as data:
            for _, lead in leads:
                data["workers"][lead["id"]]["pid"] = None
            data["workers"][leads[0][1]["id"]]["started_at"] = "2000-01-01T00:00:00Z"
        waiting_task, waiting = leads[1]
        with mock.patch.dict("os.environ", {"HELM_WORKER_ID": waiting["id"]}):
            self.coordinator.propose_gate(waiting_task["id"], "requirement", "goal: a; Done means: X; Out of scope: Y")
        self.assertEqual(self.coordinator.stand_down_idle_foreman(project["id"])["id"], leads[0][1]["id"])
        self.assertIsNone(self.coordinator.stand_down_idle_foreman(project["id"]))

    def test_a_leads_brief_says_how_to_run_helm(self) -> None:
        """`helm` is not on an agent's PATH; every bare `helm` it was told to run failed."""
        import shlex
        import subprocess

        project = self._project("invoked")
        lead = self.coordinator.create_foreman_task(project["id"])
        first_lines = lead["brief"].splitlines()[:2]
        self.assertIn("`helm` in everything below means this exact command", first_lines[0])
        advertised = first_lines[1].strip().removesuffix(" <arguments>")
        self.assertEqual(advertised, shlex.join(self.coordinator._helm_command()))
        ran = subprocess.run(
            [*shlex.split(advertised), "--help"],
            cwd=self.temp.name, env={"PATH": "/usr/bin:/bin"},
            capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(ran.returncode, 0, ran.stderr)

    def test_a_lead_standing_down_hands_its_work_to_the_root(self) -> None:
        project, lead, task = self._lead_with_task("stooddown")
        with self.coordinator.store.locked() as data:
            data["workers"][lead["id"]]["pid"] = None
        stood = self.coordinator.stand_down_idle_foreman(project["id"])
        self.assertEqual(stood["id"], lead["id"])
        self.assertEqual(self.coordinator.driver_resolution(task["id"]), (None, "root"))

    def test_no_saved_state_shows_a_stood_down_lead_still_driving(self) -> None:
        """The hand-over ran in its own lock after the stand-down's, so a reader
        between the two saw an ended lead's work with no driver."""
        project, lead, task = self._lead_with_task("onelock")
        with self.coordinator.store.locked() as data:
            data["workers"][lead["id"]]["pid"] = None
        saved: list[dict] = []
        real_write = self.coordinator.store._write

        def snapshot(data, *args, **kwargs):
            saved.append(copy.deepcopy(data))
            return real_write(data, *args, **kwargs)

        with mock.patch.object(self.coordinator.store, "_write", side_effect=snapshot):
            self.coordinator.stand_down_idle_foreman(project["id"])
        ended = [state for state in saved if state["workers"][lead["id"]]["status"] != "running"]
        self.assertTrue(ended)
        for state in ended:
            self.assertEqual(state["tasks"][task["id"]].get("driven_by"), "root")
