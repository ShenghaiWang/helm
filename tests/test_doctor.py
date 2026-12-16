"""`helm doctor`: the contract in docs/doctor.md, held test by test.

The command is a preflight, so its value is entirely in being trusted. Three
things have to stay true or nobody should run it: it changes nothing, a warning
never becomes an error (or the exit code stops meaning anything), and it never
reaches a credential. Each has its own case below.
"""

from __future__ import annotations

import sys
import contextlib
import io
import json
import os
import shutil
import subprocess
from pathlib import Path
from unittest import mock

from helm import cli, doctor, preferences, runtimes
from helm.core import Coordinator, HelmError, SafetyError, StateStore, canonical

from tests.support import SHIPPED_DOMAINS, HelmTestCase, needs_runtimes


class DoctorTestCase(HelmTestCase):
    """A sound root with one committed project, plus the CLI plumbing."""

    def sound_root(self, name: str = "sound") -> tuple[Path, Coordinator]:
        helm_root = self._helm_root(name)
        (helm_root / "domains").mkdir(exist_ok=True)
        return helm_root, Coordinator(
            StateStore(helm_root / "state", helm_root=helm_root)
        )

    def add_project(self, helm_root: Path, name: str) -> Path:
        destination = helm_root / "projects" / name
        shutil.move(str(self.repo(name)), str(destination))
        return destination

    def report(self, helm_root: Path, project: str | None = None) -> doctor.Report:
        # read_only mirrors how `helm doctor` opens the store. A test that
        # opened a repairing store would silently be testing a different
        # command from the one shipped.
        coordinator = Coordinator(
            StateStore(helm_root / "state", helm_root=helm_root, read_only=True)
        )
        return doctor.run(coordinator, helm_root, project)

    def finding(self, report: doctor.Report, check_id: str) -> doctor.Finding:
        for entry in report.findings:
            if entry.id == check_id:
                return entry
        raise AssertionError(
            f"no {check_id} finding; got {[f.id for f in report.findings]}"
        )

    def run_cli(self, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    @contextlib.contextmanager
    def watch_reads(self, opened: list[str]):
        """Record every path doctor actually opens.

        Asserting on the rendered output alone is not enough for the
        never-open-a-credential promise: a file can be read, understood, and
        merely not quoted back. What has to be true is that the read never
        happened, so the fixtures assert on this list.
        """
        real_open = Path.open

        def watched(path, *args, **kwargs):  # type: ignore[no-untyped-def]
            opened.append(str(path))
            return real_open(path, *args, **kwargs)

        with mock.patch.object(Path, "open", watched):
            yield opened


class RootChecksTests(DoctorTestCase):
    def test_a_sound_root_raises_no_error_and_exits_zero(self) -> None:
        helm_root, _ = self.sound_root()
        report = self.report(helm_root)
        self.assertEqual(report.summary[doctor.ERROR], 0)
        self.assertNotEqual(report.status, doctor.ERROR)
        self.assertEqual(report.exit_code, 0)
        self.assertEqual(
            [f.id for f in report.findings][:3],
            ["root.configured", "root.layout", "root.symlinks"],
        )

    def test_doctor_changes_nothing_on_disk_or_in_state(self) -> None:
        """The whole point. A preflight that repairs cannot answer its question."""
        helm_root, coordinator = self.sound_root()
        self.add_project(helm_root, "unregistered")
        before = sorted(str(p.relative_to(helm_root)) for p in helm_root.rglob("*"))
        state_before = json.dumps(coordinator.store.load(), sort_keys=True)

        report = self.report(helm_root, "unregistered")

        self.assertEqual(report.exit_code, 0)
        after = sorted(str(p.relative_to(helm_root)) for p in helm_root.rglob("*"))
        self.assertEqual(before, after)
        self.assertEqual(state_before, json.dumps(coordinator.store.load(), sort_keys=True))
        # Specifically: inspecting a project never registers it.
        self.assertEqual(coordinator.store.load()["projects"], {})

    def test_findings_are_deterministic_across_runs(self) -> None:
        helm_root, _ = self.sound_root()
        self.add_project(helm_root, "alpha")
        first = doctor.render_json(self.report(helm_root, "alpha"))
        second = doctor.render_json(self.report(helm_root, "alpha"))
        self.assertEqual(first, second)

    def test_a_missing_required_layout_directory_is_an_error(self) -> None:
        helm_root, _ = self.sound_root()
        shutil.rmtree(helm_root / "projects")
        finding = self.finding(self.report(helm_root), "root.layout")
        self.assertEqual(finding.severity, doctor.ERROR)
        self.assertIn("projects/", finding.message)
        self.assertTrue(finding.remediation)

    def test_a_missing_optional_layout_directory_is_only_a_warning(self) -> None:
        helm_root, _ = self.sound_root()
        shutil.rmtree(helm_root / "agents")
        report = self.report(helm_root)
        self.assertEqual(self.finding(report, "root.layout").severity, doctor.WARNING)
        self.assertEqual(report.exit_code, 0)

    def test_a_symlinked_helm_owned_directory_is_an_error(self) -> None:
        helm_root, _ = self.sound_root()
        elsewhere = Path(self.temp.name) / "elsewhere-domains"
        elsewhere.mkdir()
        shutil.rmtree(helm_root / "domains")
        (helm_root / "domains").symlink_to(elsewhere)
        finding = self.finding(self.report(helm_root), "root.symlinks")
        self.assertEqual(finding.severity, doctor.ERROR)
        self.assertIn("domains/", finding.message)

    def test_tracked_local_state_is_an_error_and_an_untracked_root_is_a_warning(self) -> None:
        helm_root, _ = self.sound_root()
        # No repository at the root at all: the boundary is unverifiable, which
        # is worth saying but is not a fault.
        self.assertEqual(
            self.finding(self.report(helm_root), "root.boundaries").severity,
            doctor.WARNING,
        )

        subprocess.run(["git", "init", "-q", str(helm_root)], check=True)
        subprocess.run(["git", "-C", str(helm_root), "config", "user.name", "T"], check=True)
        subprocess.run(
            ["git", "-C", str(helm_root), "config", "user.email", "t@example.invalid"],
            check=True,
        )
        (helm_root / preferences.PREFERENCES_FILENAME).write_text(
            json.dumps({"version": preferences.PREFERENCES_VERSION}), encoding="utf-8"
        )
        subprocess.run(
            ["git", "-C", str(helm_root), "add", "-f", preferences.PREFERENCES_FILENAME],
            check=True,
        )
        subprocess.run(["git", "-C", str(helm_root), "commit", "-qm", "oops"], check=True)

        report = self.report(helm_root)
        finding = self.finding(report, "root.boundaries")
        self.assertEqual(finding.severity, doctor.ERROR)
        self.assertIn(preferences.PREFERENCES_FILENAME, finding.message)
        self.assertEqual(report.exit_code, 1)

    def test_a_symlinked_preferences_file_is_refused_not_followed(self) -> None:
        helm_root, _ = self.sound_root()
        target = Path(self.temp.name) / "somebody-elses-preferences.json"
        target.write_text(
            json.dumps({"version": preferences.PREFERENCES_VERSION}), encoding="utf-8"
        )
        (helm_root / preferences.PREFERENCES_FILENAME).symlink_to(target)
        finding = self.finding(self.report(helm_root), "root.preferences")
        self.assertEqual(finding.severity, doctor.ERROR)
        self.assertIn("symlink", finding.message)

    def test_malformed_preferences_are_an_error_naming_the_fix(self) -> None:
        helm_root, _ = self.sound_root()
        (helm_root / preferences.PREFERENCES_FILENAME).write_text("{not json", encoding="utf-8")
        finding = self.finding(self.report(helm_root), "root.preferences")
        self.assertEqual(finding.severity, doctor.ERROR)
        self.assertIn("helm prefs keys", finding.remediation)

    def test_an_unknown_preference_key_is_an_error(self) -> None:
        helm_root, _ = self.sound_root()
        self.write_preferences(helm_root, secrets={"token": "shhh"})
        finding = self.finding(self.report(helm_root), "root.preferences")
        self.assertEqual(finding.severity, doctor.ERROR)

    def test_a_broken_domain_manifest_is_an_error(self) -> None:
        helm_root, _ = self.sound_root()
        broken = helm_root / "domains" / "broken"
        broken.mkdir(parents=True)
        (broken / "knowledge.md").write_text("k", encoding="utf-8")
        (broken / "domain.json").write_text(
            json.dumps({"extends": ["nowhere"]}), encoding="utf-8"
        )
        finding = self.finding(self.report(helm_root), "root.domains")
        self.assertEqual(finding.severity, doctor.ERROR)
        self.assertIn("broken", finding.message)

    def test_a_domain_without_knowledge_is_only_a_warning(self) -> None:
        helm_root, _ = self.sound_root()
        (helm_root / "domains" / "empty").mkdir(parents=True)
        report = self.report(helm_root)
        self.assertEqual(self.finding(report, "root.domains").severity, doctor.WARNING)
        self.assertEqual(report.exit_code, 0)

    def test_a_root_without_a_watchdog_entry_gets_a_warning_not_a_crash(self) -> None:
        """Every machine that never ran `helm watchdog install` takes this branch.

        It called a method that did not exist, so `helm doctor` and `helm
        adopt` died with an AttributeError on any fresh clone, and this whole
        module errored anywhere the developer's own watchdog was not installed.
        """
        helm_root, _ = self.sound_root("nowatchdog")
        with mock.patch.dict(os.environ, {"HOME": str(Path(self.temp.name) / "empty-home")}):
            (Path(self.temp.name) / "empty-home").mkdir(exist_ok=True)
            finding = self.finding(self.report(helm_root), "root.watchdog")
        self.assertEqual(finding.severity, doctor.WARNING)
        self.assertIn("no watchdog scheduler entry", finding.message)
        self.assertIn("helm watchdog install", finding.remediation)

    def test_a_watchdog_plist_without_a_path_is_a_warning_to_reinstall(self) -> None:
        """launchd gives an entry without PATH the bare system one, hiding gh."""
        helm_root, _ = self.sound_root("pathless")
        home = Path(self.temp.name) / "pathless-home"
        agents = home / "Library" / "LaunchAgents"
        agents.mkdir(parents=True)
        entry = agents / "com.helm.watchdog.plist"
        with mock.patch.dict(os.environ, {"HOME": str(home)}), \
             mock.patch("platform.system", return_value="Darwin"):
            entry.write_text("<plist><dict></dict></plist>", encoding="utf-8")
            finding = self.finding(self.report(helm_root), "root.watchdog.path")
            self.assertEqual(finding.severity, doctor.WARNING)
            self.assertIn("helm watchdog install", finding.remediation)
            entry.write_text(
                "<plist><dict><key>PATH</key><string>/usr/bin</string></dict></plist>",
                encoding="utf-8",
            )
            report = self.report(helm_root)
            self.assertFalse(any(f.id == "root.watchdog.path" for f in report.findings))

    def test_the_shipped_domain_pack_loads_cleanly(self) -> None:
        """Guards the repository's own domains, not a fixture's."""
        helm_root, _ = self.sound_root()
        shutil.rmtree(helm_root / "domains")
        shutil.copytree(SHIPPED_DOMAINS, helm_root / "domains")
        self.assertEqual(
            self.finding(self.report(helm_root), "root.domains").severity, doctor.OK
        )

    def test_a_configured_profile_with_a_missing_executable_is_an_error(self) -> None:
        helm_root, _ = self.sound_root()
        (helm_root / "agents.json").write_text(
            json.dumps(
                {"agents": [{"id": "configured", "command": ["helm-agent-not-installed"]}]}
            ),
            encoding="utf-8",
        )
        finding = self.finding(self.report(helm_root), "root.profiles")
        self.assertEqual(finding.severity, doctor.ERROR)
        self.assertIn("configured", finding.message)

    def test_a_named_runtime_with_no_executable_is_an_error(self) -> None:
        """A preference that names a runtime is a dependency, not a wish."""
        helm_root, _ = self.sound_root()
        self.write_preferences(helm_root, agent={"default": "codex"})
        with mock.patch("shutil.which", return_value=None):
            finding = self.finding(self.report(helm_root), "root.runtimes")
        self.assertEqual(finding.severity, doctor.ERROR)
        self.assertIn("agent.default", finding.message)

    def test_an_unnamed_runtime_that_is_absent_is_not_an_error(self) -> None:
        """Nobody depends on it, so its absence is at most worth knowing."""
        helm_root, _ = self.sound_root()
        with mock.patch("shutil.which", return_value=None):
            report = self.report(helm_root)
        finding = self.finding(report, "root.runtimes")
        self.assertEqual(finding.severity, doctor.WARNING)
        self.assertEqual(report.exit_code, 0)

    def test_a_runtime_the_root_excludes_cannot_also_be_its_default(self) -> None:
        helm_root, _ = self.sound_root()
        self.write_preferences(
            helm_root, agent={"default": "codex", "exclude": ["codex"]}
        )
        finding = self.finding(self.report(helm_root), "root.runtimes")
        self.assertEqual(finding.severity, doctor.ERROR)
        self.assertIn("excludes", finding.message)

    def test_herdr_absent_outside_a_herdr_session_is_informational(self) -> None:
        helm_root, _ = self.sound_root()
        with mock.patch.dict(os.environ, {"HERDR_ENV": "0"}), mock.patch(
            "shutil.which", return_value=None
        ):
            finding = self.finding(self.report(helm_root), "root.herdr")
        self.assertEqual(finding.severity, doctor.OK)
        self.assertIn("process launcher", finding.message)

    def test_herdr_declared_but_missing_is_a_broken_requirement(self) -> None:
        helm_root, _ = self.sound_root()
        with mock.patch.dict(os.environ, {"HERDR_ENV": "1"}), mock.patch(
            "shutil.which", return_value=None
        ):
            finding = self.finding(self.report(helm_root), "root.herdr")
        self.assertEqual(finding.severity, doctor.ERROR)

    def test_orca_outside_an_orca_terminal_is_informational_and_never_asked(self) -> None:
        helm_root, _ = self.sound_root()
        with mock.patch.dict(os.environ, {"HERDR_ENV": "0", "ORCA_TERMINAL_HANDLE": "",
                                          "HELM_PRESENTATION": ""}), \
                mock.patch("helm.orca.subprocess.run") as run:
            finding = self.finding(self.report(helm_root), "root.orca")
        self.assertEqual(finding.severity, doctor.OK)
        self.assertIn("presentation: process", finding.message)
        run.assert_not_called()

    def test_orca_wanted_but_not_answering_is_a_broken_requirement(self) -> None:
        helm_root, _ = self.sound_root()
        down = mock.Mock(returncode=0, stderr="", stdout=json.dumps(
            {"ok": True, "result": {"runtime": {"reachable": False}}}
        ))
        with mock.patch.dict(os.environ, {"HERDR_ENV": "0", "ORCA_TERMINAL_HANDLE": "term_1",
                                          "HELM_PRESENTATION": "", "HELM_ORCA_BIN": "/bin/sh"}), \
                mock.patch("helm.orca.subprocess.run", return_value=down):
            finding = self.finding(self.report(helm_root), "root.orca")
        self.assertEqual(finding.severity, doctor.ERROR)
        self.assertIn("did not answer", finding.message)

    def test_orca_reachable_names_the_host_it_picks(self) -> None:
        helm_root, _ = self.sound_root()
        up = mock.Mock(returncode=0, stderr="", stdout=json.dumps(
            {"ok": True, "result": {"runtime": {"reachable": True, "appVersion": "1.2.3"}}}
        ))
        with mock.patch.dict(os.environ, {"HERDR_ENV": "0", "ORCA_TERMINAL_HANDLE": "term_1",
                                          "HELM_PRESENTATION": "", "HELM_ORCA_BIN": "/bin/sh"}), \
                mock.patch("helm.orca.subprocess.run", return_value=up):
            finding = self.finding(self.report(helm_root), "root.orca")
        self.assertEqual(finding.severity, doctor.OK)
        self.assertIn("Orca 1.2.3", finding.message)
        self.assertIn("presentation: orca (inside an Orca terminal", finding.message)

    def test_no_resolvable_root_reports_the_root_and_stops(self) -> None:
        coordinator = Coordinator(self.state)
        report = doctor.run(coordinator, None, "anything")
        self.assertEqual(report.findings[0].id, "root.configured")
        self.assertEqual(report.findings[0].severity, doctor.ERROR)
        self.assertEqual(
            [f.id for f in report.findings[1:]], list(doctor.PROJECT_CHECKS)
        )
        self.assertEqual(report.exit_code, 1)
        self.assertIsNone(report.document()["root"])


class ProjectChecksTests(DoctorTestCase):
    def test_a_sound_project_adds_only_ok_findings(self) -> None:
        helm_root, _ = self.sound_root()
        self.add_project(helm_root, "alpha")
        report = self.report(helm_root, "alpha")
        project_findings = [f for f in report.findings if f.scope == "project"]
        self.assertTrue(project_findings)
        self.assertEqual(
            [f.id for f in project_findings],
            [
                "project.location",
                "project.git",
                "project.isolation",
                "project.config",
                "project.base_branch",
                "project.domains",
                "project.skills",
                "project.retained",
                "project.evidence",
            ],
        )
        self.assertEqual(report.exit_code, 0)

    def test_root_checks_still_run_with_project_scope(self) -> None:
        helm_root, _ = self.sound_root()
        self.add_project(helm_root, "alpha")
        report = self.report(helm_root, "alpha")
        self.assertTrue(any(f.scope == "root" for f in report.findings))

    def test_a_project_that_is_not_a_git_repository_is_an_error(self) -> None:
        helm_root, _ = self.sound_root()
        (helm_root / "projects" / "bare").mkdir()
        finding = self.finding(self.report(helm_root, "bare"), "project.git")
        self.assertEqual(finding.severity, doctor.ERROR)
        self.assertIn("never initializes", finding.remediation)

    def test_a_project_with_no_commit_is_an_error(self) -> None:
        helm_root, _ = self.sound_root()
        empty = helm_root / "projects" / "empty"
        empty.mkdir()
        subprocess.run(["git", "init", "-q", str(empty)], check=True)
        finding = self.finding(self.report(helm_root, "empty"), "project.git")
        self.assertEqual(finding.severity, doctor.ERROR)
        self.assertIn("no commit", finding.message)

    def test_a_symlinked_project_is_an_error_and_stops_project_checks(self) -> None:
        helm_root, _ = self.sound_root()
        outside = self.repo("outside")
        (helm_root / "projects" / "linked").symlink_to(outside)
        report = self.report(helm_root, "linked")
        finding = self.finding(report, "project.location")
        self.assertEqual(finding.severity, doctor.ERROR)
        # The dependent checks are stated as unrun rather than dropped: a
        # missing id reads as "nothing to say", which is not what happened.
        rest = [f for f in report.findings if f.scope == "project"][1:]
        self.assertEqual([f.id for f in rest], list(doctor.PROJECT_CHECKS[1:]))
        for entry in rest:
            self.assertEqual(entry.severity, doctor.WARNING)
            self.assertTrue(entry.message.startswith("not checked: "))

    def test_invalid_project_settings_are_an_error(self) -> None:
        helm_root, _ = self.sound_root()
        project_root = self.add_project(helm_root, "alpha")
        (project_root / ".helm").mkdir()
        (project_root / ".helm" / "project.json").write_text(
            json.dumps({"delivery_policy": "whenever"}), encoding="utf-8"
        )
        finding = self.finding(self.report(helm_root, "alpha"), "project.config")
        self.assertEqual(finding.severity, doctor.ERROR)

    def test_recorded_suite_runs_that_ran_nothing_are_a_project_warning(self) -> None:
        """A green exit from a suite that selected nothing is not evidence."""
        helm_root, coordinator = self.sound_root()
        self.add_project(helm_root, "alpha")
        project = coordinator.discover_project(helm_root, "alpha")
        self.assertEqual(self.finding(self.report(helm_root, "alpha"), "project.evidence").severity, doctor.OK)
        task = coordinator.create_task(project["id"], "a change")
        coordinator.launch_worker(task["id"], [sys.executable, "-c", ""])
        # Evidence is refused when it names a revision the branch has moved
        # past, so this fixture records the tip the task is actually on. The
        # finding under test is about the CASE COUNT, not the revision.
        tip = coordinator._evidence_head(coordinator.store.load()["tasks"][task["id"]])
        coordinator.record_task_evidence(task["id"], tip=tip, command="make test", exit_code=0)
        finding = self.finding(self.report(helm_root, "alpha"), "project.evidence")
        self.assertEqual(finding.severity, doctor.WARNING)
        self.assertIn("say nothing about how many cases ran", finding.message)
        coordinator.record_task_evidence(task["id"], tip=tip, command="make test", exit_code=0, cases=0)
        finding = self.finding(self.report(helm_root, "alpha"), "project.evidence")
        self.assertEqual(finding.severity, doctor.WARNING)
        self.assertIn("ran 0 cases", finding.message)

    def test_a_declared_domain_that_does_not_exist_is_an_error(self) -> None:
        helm_root, _ = self.sound_root()
        project_root = self.add_project(helm_root, "alpha")
        (project_root / ".helm").mkdir()
        (project_root / ".helm" / "project.json").write_text(
            json.dumps({"domains": ["absent"]}), encoding="utf-8"
        )
        finding = self.finding(self.report(helm_root, "alpha"), "project.domains")
        self.assertEqual(finding.severity, doctor.ERROR)
        self.assertIn("absent", finding.message)

    def test_a_declared_domain_missing_guardrails_is_only_a_warning(self) -> None:
        helm_root, _ = self.sound_root()
        thin = helm_root / "domains" / "thin"
        thin.mkdir(parents=True)
        (thin / "knowledge.md").write_text("knowledge", encoding="utf-8")
        project_root = self.add_project(helm_root, "alpha")
        (project_root / ".helm").mkdir()
        (project_root / ".helm" / "project.json").write_text(
            json.dumps({"domains": ["thin"]}), encoding="utf-8"
        )
        report = self.report(helm_root, "alpha")
        self.assertEqual(self.finding(report, "project.domains").severity, doctor.WARNING)
        self.assertEqual(report.exit_code, 0)

    def test_a_pinned_skill_with_no_manifest_is_an_error(self) -> None:
        helm_root, _ = self.sound_root()
        project_root = self.add_project(helm_root, "alpha")
        (project_root / ".helm").mkdir()
        (project_root / ".helm" / "project.json").write_text(
            json.dumps({"skills": {"pin": ["release-build"]}}), encoding="utf-8"
        )
        finding = self.finding(self.report(helm_root, "alpha"), "project.skills")
        self.assertEqual(finding.severity, doctor.ERROR)
        self.assertIn("release-build", finding.message)

    def test_an_unreadable_skill_manifest_is_a_warning(self) -> None:
        helm_root, _ = self.sound_root()
        project_root = self.add_project(helm_root, "alpha")
        skill = project_root / ".agents" / "skills" / "vague"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text("no frontmatter at all\n", encoding="utf-8")
        report = self.report(helm_root, "alpha")
        self.assertEqual(self.finding(report, "project.skills").severity, doctor.WARNING)
        self.assertEqual(report.exit_code, 0)

    def test_a_base_branch_that_does_not_resolve_is_an_error(self) -> None:
        helm_root, _ = self.sound_root()
        project_root = self.add_project(helm_root, "alpha")
        (project_root / ".helm").mkdir()
        (project_root / ".helm" / "project.json").write_text(
            json.dumps({"base_branch": "trunk"}), encoding="utf-8"
        )
        finding = self.finding(self.report(helm_root, "alpha"), "project.base_branch")
        self.assertEqual(finding.severity, doctor.ERROR)

    def test_a_project_with_a_remote_and_no_setting_warns_without_asking_it(self) -> None:
        """Doctor must not reach the network to answer this."""
        helm_root, _ = self.sound_root()
        project_root = self.add_project(helm_root, "alpha")
        subprocess.run(
            ["git", "-C", str(project_root), "remote", "add", "origin",
             "https://helm.invalid/nothing.git"],
            check=True,
        )
        finding = self.finding(self.report(helm_root, "alpha"), "project.base_branch")
        self.assertEqual(finding.severity, doctor.WARNING)
        self.assertIn("base_branch", finding.remediation)

    def test_retained_task_resources_are_reported_as_a_warning(self) -> None:
        helm_root, coordinator = self.sound_root()
        self.add_project(helm_root, "alpha")
        project = coordinator.discover_project(helm_root, "alpha")
        task = coordinator.create_task(project["id"], "do the thing")
        coordinator.allocate_task(task["id"])
        report = self.report(helm_root, "alpha")
        finding = self.finding(report, "project.retained")
        self.assertEqual(finding.severity, doctor.WARNING)
        self.assertIn("helm task cleanup", finding.remediation)
        self.assertEqual(report.exit_code, 0)

    def test_overlapping_project_roots_are_an_error(self) -> None:
        helm_root, coordinator = self.sound_root()
        self.add_project(helm_root, "alpha")
        # A second registered project whose root contains alpha's.
        with coordinator.store.locked() as data:
            data["projects"]["outer"] = {
                "id": "outer",
                "name": "outer",
                "root": str(helm_root / "projects"),
                "created_at": "2020-01-01T00:00:00Z",
                "delivery_policy": "local",
            }
        finding = self.finding(self.report(helm_root, "alpha"), "project.isolation")
        self.assertEqual(finding.severity, doctor.ERROR)
        self.assertIn("outer", finding.message)


class OutputAndExitStatusTests(DoctorTestCase):
    def test_text_output_names_every_finding_and_summarises(self) -> None:
        helm_root, _ = self.sound_root()
        shutil.rmtree(helm_root / "projects")
        lines = doctor.render_text(self.report(helm_root))
        self.assertTrue(lines[0].startswith("helm doctor: root "))
        self.assertTrue(any("root.layout" in line for line in lines))
        self.assertTrue(any(line.strip().startswith("-> ") for line in lines))
        self.assertRegex(lines[-1], r"^\d+ errors?, \d+ warnings?, \d+ ok$")

    def test_text_output_labels_the_project_section(self) -> None:
        helm_root, _ = self.sound_root()
        self.add_project(helm_root, "alpha")
        lines = doctor.render_text(self.report(helm_root, "alpha"))
        self.assertIn("project alpha", lines)

    def test_json_output_has_the_documented_shape(self) -> None:
        helm_root, _ = self.sound_root()
        self.add_project(helm_root, "alpha")
        document = json.loads(doctor.render_json(self.report(helm_root, "alpha")))
        self.assertEqual(document["version"], doctor.REPORT_VERSION)
        self.assertEqual(document["root"], str(canonical(helm_root)))
        self.assertEqual(document["project"], "alpha")
        self.assertEqual(
            set(document), {"version", "root", "project", "status", "summary", "findings"}
        )
        self.assertEqual(set(document["summary"]), {"ok", "warning", "error"})
        for finding in document["findings"]:
            self.assertEqual(
                set(finding), {"id", "scope", "severity", "message", "remediation"}
            )
            self.assertIn(finding["severity"], {"ok", "warning", "error"})
            self.assertIn(finding["scope"], {"root", "project"})
            if finding["severity"] == "ok":
                self.assertEqual(finding["remediation"], "")
            else:
                self.assertTrue(finding["remediation"])
        self.assertEqual(
            sum(document["summary"].values()), len(document["findings"])
        )

    def test_warnings_alone_still_exit_zero_and_errors_exit_one(self) -> None:
        helm_root, _ = self.sound_root()
        shutil.rmtree(helm_root / "agents")
        code, out, _ = self.run_cli("--root", str(helm_root), "doctor")
        self.assertEqual(code, 0)
        self.assertIn("warning", out)

        shutil.rmtree(helm_root / "projects")
        code, out, _ = self.run_cli("--root", str(helm_root), "doctor")
        self.assertEqual(code, 1)
        self.assertIn("error", out)

    def test_an_unknown_project_is_an_invalid_invocation(self) -> None:
        helm_root, _ = self.sound_root()
        code, _, err = self.run_cli("--root", str(helm_root), "doctor", "--project", "ghost")
        self.assertEqual(code, 2)
        self.assertIn("unknown project ghost", err)

    def test_json_mode_prints_only_the_document(self) -> None:
        helm_root, _ = self.sound_root()
        code, out, _ = self.run_cli("--root", str(helm_root), "doctor", "--json")
        self.assertEqual(code, 0)
        json.loads(out)  # nothing else on stdout, or this raises

    def test_doctor_is_available_to_an_agent_because_it_authorizes_nothing(self) -> None:
        helm_root, _ = self.sound_root()
        with mock.patch.dict(os.environ, {"HELM_WORKER_ID": "worker-1"}):
            code, _, err = self.run_cli("--root", str(helm_root), "doctor")
        self.assertEqual(code, 0)
        self.assertEqual(err, "")


class SecretSafetyTests(DoctorTestCase):
    """The hard rule: no credential, and no environment value, reaches output."""

    def test_no_credential_file_is_opened_or_printed(self) -> None:
        helm_root, _ = self.sound_root()
        project_root = self.add_project(helm_root, "alpha")
        secret = "sk-helm-doctor-must-never-print-this"
        for name in ("auth.json", ".env", "credentials"):
            (project_root / name).write_text(f"token={secret}\n", encoding="utf-8")
        (helm_root / "auth.json").write_text(f"token={secret}\n", encoding="utf-8")

        opened: list[str] = []
        with self.watch_reads(opened):
            rendered = doctor.render_json(self.report(helm_root, "alpha"))

        self.assertNotIn(secret, rendered)
        self.assertFalse(
            [path for path in opened if Path(path).name in {"auth.json", ".env", "credentials"}],
            f"doctor opened a credential file: {opened}",
        )

    def test_environment_values_are_never_printed(self) -> None:
        helm_root, _ = self.sound_root()
        with mock.patch.dict(
            os.environ,
            {"ANTHROPIC_API_KEY": "sk-not-in-output", "HELM_AGENT": "claude"},
        ):
            rendered = doctor.render_json(self.report(helm_root))
        self.assertNotIn("sk-not-in-output", rendered)
        # The one variable a check is *about* may be named, never quoted back
        # with its value attached beyond the runtime id it selects.
        self.assertNotIn("ANTHROPIC_API_KEY", rendered)

    def test_no_provider_command_is_executed(self) -> None:
        """Runtime readiness here is executable presence, deliberately.

        Auth, status and catalogue commands print account state and cost money;
        running one from a preflight would make doctor the thing that leaks.
        """
        helm_root, _ = self.sound_root()
        self.write_preferences(helm_root, agent={"default": "claude"})
        (helm_root / "agents.json").write_text(
            json.dumps(
                {
                    "agents": [
                        {
                            "id": "configured",
                            "command": ["git", "--version"],
                            "check_command": ["git", "--version"],
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        with mock.patch("subprocess.run", side_effect=AssertionError("no subprocess")):
            with mock.patch("helm.doctor._git_lines", return_value=[]):
                report = self.report(helm_root)
        self.assertEqual(
            self.finding(report, "root.profiles").severity, doctor.OK
        )
        self.assertIn(
            "not credential readiness",
            self.finding(report, "root.profiles").message,
        )


class ReviewRegressionTests(DoctorTestCase):
    """One case per finding from the independent review of this command.

    They are grouped rather than scattered because they share a subject: each
    is a way a preflight can look healthy while being wrong, which is the only
    failure mode that makes doctor worse than not running it.
    """

    # 1 -- state permissions must report what was found, not what Helm repaired.

    def test_exposed_state_permissions_are_reported_and_left_alone(self) -> None:
        helm_root, _ = self.sound_root()
        state_dir = helm_root / "state"
        state_file = state_dir / "state.json"
        state_file.write_text(
            json.dumps(StateStore.empty() | {"config": {"helm_root": str(helm_root)}}),
            encoding="utf-8",
        )
        os.chmod(state_dir, 0o755)
        os.chmod(state_file, 0o644)

        report = self.report(helm_root)

        finding = self.finding(report, "root.state")
        self.assertEqual(finding.severity, doctor.WARNING)
        self.assertIn("readable beyond its owner", finding.message)
        # The exposure it reports is the exposure that is still there, so the
        # remediation is an action rather than reassurance.
        self.assertIn("chmod 700", finding.remediation)
        self.assertEqual(state_dir.stat().st_mode & 0o777, 0o755)
        self.assertEqual(state_file.stat().st_mode & 0o777, 0o644)

    # 2 -- git probes must not execute a checkout's configured helpers.

    def _fsmonitor_repo(self, project_root: Path) -> Path:
        marker = Path(self.temp.name) / "fsmonitor-ran"
        helper = Path(self.temp.name) / "fsmonitor.sh"
        helper.write_text(
            f"#!/bin/sh\ntouch {marker}\nprintf '/\\0'\n", encoding="utf-8"
        )
        helper.chmod(0o755)
        subprocess.run(
            ["git", "-C", str(project_root), "config", "core.fsmonitor", str(helper)],
            check=True,
        )
        subprocess.run(
            ["git", "-C", str(project_root), "config", "core.fsmonitorHookVersion", "2"],
            check=True,
        )
        return marker

    def test_a_repositorys_own_fsmonitor_helper_is_never_executed(self) -> None:
        helm_root, _ = self.sound_root()
        project_root = self.add_project(helm_root, "alpha")
        marker = self._fsmonitor_repo(project_root)

        report = self.report(helm_root, "alpha")

        self.assertFalse(
            marker.exists(),
            "doctor executed a helper configured by the repository it inspected",
        )
        self.assertIn(
            self.finding(report, "project.git").severity, {doctor.OK, doctor.WARNING}
        )

    def test_git_probes_do_not_rewrite_the_index(self) -> None:
        helm_root, _ = self.sound_root()
        project_root = self.add_project(helm_root, "alpha")
        index = project_root / ".git" / "index"
        before = index.read_bytes()
        os.utime(project_root / "README.txt", (0, 0))

        self.report(helm_root, "alpha")

        self.assertEqual(index.read_bytes(), before)

    # 3 -- configuration is read from the layout, never from a redirect.

    def test_a_preferences_env_override_is_reported_not_followed(self) -> None:
        helm_root, _ = self.sound_root()
        planted = Path(self.temp.name) / "auth.json"
        planted.write_text('{"version": 1, "token": "sk-secret"}', encoding="utf-8")
        with mock.patch.dict(os.environ, {preferences.PREFERENCES_ENV: str(planted)}):
            report = self.report(helm_root)
            rendered = doctor.render_json(report)
        finding = self.finding(report, "root.preferences")
        self.assertEqual(finding.severity, doctor.WARNING)
        self.assertIn(preferences.PREFERENCES_ENV, finding.message)
        self.assertNotIn("sk-secret", rendered)
        self.assertNotIn(str(planted), rendered)

    def test_an_agents_env_override_is_reported_not_followed(self) -> None:
        helm_root, _ = self.sound_root()
        planted = Path(self.temp.name) / "credentials.json"
        planted.write_text('{"agents": []}', encoding="utf-8")
        opened: list[str] = []
        with mock.patch.dict(os.environ, {"HELM_AGENTS_FILE": str(planted)}):
            with self.watch_reads(opened):
                report = self.report(helm_root)
        finding = self.finding(report, "root.profiles")
        self.assertEqual(finding.severity, doctor.WARNING)
        self.assertIn("HELM_AGENTS_FILE", finding.message)
        self.assertNotIn(str(planted), opened)

    def test_a_symlinked_project_settings_file_is_refused_not_resolved(self) -> None:
        """The link stays inside the project, so path resolution allows it."""
        helm_root, _ = self.sound_root()
        project_root = self.add_project(helm_root, "alpha")
        secret = project_root / "auth.json"
        secret.write_text('{"token": "sk-inside-the-project"}', encoding="utf-8")
        (project_root / ".helm").mkdir()
        (project_root / ".helm" / "project.json").symlink_to(secret)

        opened: list[str] = []
        with self.watch_reads(opened):
            report = self.report(helm_root, "alpha")

        finding = self.finding(report, "project.config")
        self.assertEqual(finding.severity, doctor.ERROR)
        self.assertIn("symlink", finding.message)
        self.assertNotIn(str(secret), opened)
        self.assertNotIn("sk-inside-the-project", doctor.render_json(report))

    def test_a_symlinked_agent_configuration_is_refused(self) -> None:
        helm_root, _ = self.sound_root()
        planted = Path(self.temp.name) / "agent-auth.json"
        planted.write_text('{"agents": []}', encoding="utf-8")
        (helm_root / "agents.json").symlink_to(planted)
        opened: list[str] = []
        with self.watch_reads(opened):
            finding = self.finding(self.report(helm_root), "root.profiles")
        self.assertEqual(finding.severity, doctor.ERROR)
        self.assertIn("symlink", finding.message)
        self.assertNotIn(str(planted), opened)

    def test_a_symlinked_domain_manifest_is_refused(self) -> None:
        helm_root, _ = self.sound_root()
        planted = Path(self.temp.name) / "domain-auth.json"
        planted.write_text('{"extends": []}', encoding="utf-8")
        domain = helm_root / "domains" / "linked"
        domain.mkdir(parents=True)
        (domain / "knowledge.md").write_text("k", encoding="utf-8")
        (domain / "domain.json").symlink_to(planted)
        opened: list[str] = []
        with self.watch_reads(opened):
            finding = self.finding(self.report(helm_root), "root.domains")
        self.assertEqual(finding.severity, doctor.ERROR)
        self.assertIn("symlink", finding.message)
        self.assertNotIn(str(planted), opened)

    # 4 -- an environment value never reaches output.

    def test_an_unknown_helm_agent_value_is_never_printed(self) -> None:
        helm_root, _ = self.sound_root()
        with mock.patch.dict(os.environ, {"HELM_AGENT": "sk-looks-like-a-runtime"}):
            report = self.report(helm_root)
            rendered = doctor.render_json(report)
        finding = self.finding(report, "root.runtimes")
        self.assertEqual(finding.severity, doctor.ERROR)
        self.assertNotIn("sk-looks-like-a-runtime", rendered)
        self.assertIn("HELM_AGENT", finding.message)

    def test_a_helm_model_value_is_never_printed(self) -> None:
        helm_root, _ = self.sound_root()
        self.write_preferences(
            helm_root,
            agent={"default": "claude"},
            model={"runtimes": {"claude": ["pi"]}},
        )
        with mock.patch.dict(os.environ, {"HELM_MODEL": "claude-sk-secret-model"}):
            report = self.report(helm_root)
            rendered = doctor.render_json(report)
        self.assertEqual(self.finding(report, "root.runtimes").severity, doctor.ERROR)
        self.assertNotIn("claude-sk-secret-model", rendered)
        self.assertIn("HELM_MODEL", self.finding(report, "root.runtimes").message)

    # 5 -- a symlinked Helm-owned directory is not traversed.

    def test_a_symlinked_projects_directory_stops_every_project_check(self) -> None:
        helm_root, _ = self.sound_root()
        outside = Path(self.temp.name) / "outside-projects"
        outside.mkdir()
        external = outside / "alpha"
        shutil.move(str(self.repo("alpha")), str(external))
        marker = self._fsmonitor_repo(external)
        shutil.rmtree(helm_root / "projects")
        (helm_root / "projects").symlink_to(outside)

        report = self.report(helm_root, "alpha")

        self.assertEqual(self.finding(report, "root.symlinks").severity, doctor.ERROR)
        self.assertEqual(self.finding(report, "project.location").severity, doctor.ERROR)
        self.assertFalse(marker.exists(), "doctor traversed a linked projects/")
        self.assertNotIn("project.git", [
            f.id for f in report.findings if f.severity == doctor.OK
        ])

    def test_a_symlinked_domains_directory_is_not_read(self) -> None:
        helm_root, _ = self.sound_root()
        outside = Path(self.temp.name) / "outside-domains"
        (outside / "planted").mkdir(parents=True)
        planted = outside / "planted" / "domain.json"
        planted.write_text('{"extends": ["nowhere"]}', encoding="utf-8")
        shutil.rmtree(helm_root / "domains")
        (helm_root / "domains").symlink_to(outside)

        opened: list[str] = []
        with self.watch_reads(opened):
            finding = self.finding(self.report(helm_root), "root.domains")

        self.assertEqual(finding.severity, doctor.ERROR)
        self.assertIn("symlink", finding.message)
        self.assertNotIn(str(planted), opened)

    # 6 -- malformed input still produces a valid report.

    def test_unreadable_state_still_produces_a_report_and_exit_one(self) -> None:
        helm_root, _ = self.sound_root()
        (helm_root / "state" / "state.json").write_text("{not json", encoding="utf-8")
        code, out, err = self.run_cli("--root", str(helm_root), "doctor", "--json")
        self.assertEqual(code, 1)
        self.assertEqual(err, "")
        document = json.loads(out)
        state = [f for f in document["findings"] if f["id"] == "root.state"]
        self.assertEqual([f["severity"] for f in state], ["error"])
        self.assertEqual(
            [f["id"] for f in document["findings"] if f["scope"] == "root"],
            list(doctor.ROOT_CHECKS),
        )

    def test_non_utf8_configuration_is_a_finding_not_a_traceback(self) -> None:
        helm_root, _ = self.sound_root()
        project_root = self.add_project(helm_root, "alpha")
        (project_root / ".helm").mkdir()
        (project_root / ".helm" / "project.json").write_bytes(b'{"label": "\xff\xfe"}')
        (helm_root / "agents.json").write_bytes(b'{"agents": [\xff]}')
        domain = helm_root / "domains" / "binary"
        domain.mkdir(parents=True)
        (domain / "knowledge.md").write_text("k", encoding="utf-8")
        (domain / "domain.json").write_bytes(b"\xff\xfe\x00")

        code, out, err = self.run_cli(
            "--root", str(helm_root), "doctor", "--project", "alpha", "--json"
        )

        self.assertEqual(code, 1)
        self.assertEqual(err, "")
        document = json.loads(out)
        for check in ("root.domains", "root.profiles", "project.config"):
            entry = next(f for f in document["findings"] if f["id"] == check)
            self.assertEqual(entry["severity"], "error", check)

    def test_a_state_document_of_the_wrong_shape_is_a_finding(self) -> None:
        helm_root, _ = self.sound_root()
        self.add_project(helm_root, "alpha")
        broken = StateStore.empty() | {
            "config": {"helm_root": str(helm_root)},
            "tasks": [],
        }
        (helm_root / "state" / "state.json").write_text(
            json.dumps(broken), encoding="utf-8"
        )
        code, out, err = self.run_cli(
            "--root", str(helm_root), "doctor", "--project", "alpha", "--json"
        )
        self.assertEqual(code, 1)
        self.assertEqual(err, "")
        document = json.loads(out)
        entry = next(f for f in document["findings"] if f["id"] == "root.state")
        self.assertEqual(entry["severity"], "error")
        self.assertIn("shape", entry["message"])

    # 7 -- the effective configured launch is what gets checked.

    def test_a_missing_project_pinned_runtime_is_an_error(self) -> None:
        helm_root, _ = self.sound_root()
        project_root = self.add_project(helm_root, "alpha")
        (project_root / ".helm").mkdir()
        (project_root / ".helm" / "project.json").write_text(
            json.dumps({"agent": "codex"}), encoding="utf-8"
        )
        with mock.patch("shutil.which", return_value=None):
            report = self.report(helm_root, "alpha")
        finding = self.finding(report, "root.runtimes")
        self.assertEqual(finding.severity, doctor.ERROR)
        self.assertIn("the project's agent pin", finding.message)
        self.assertEqual(report.exit_code, 1)

    def test_a_forbidden_project_model_family_pairing_is_an_error(self) -> None:
        helm_root, _ = self.sound_root()
        self.write_preferences(helm_root, model={"runtimes": {"claude": ["pi"]}})
        project_root = self.add_project(helm_root, "alpha")
        (project_root / ".helm").mkdir()
        (project_root / ".helm" / "project.json").write_text(
            json.dumps({"agent": "codex", "model": "claude-opus-5"}), encoding="utf-8"
        )
        report = self.report(helm_root, "alpha")
        finding = self.finding(report, "root.runtimes")
        self.assertEqual(finding.severity, doctor.ERROR)
        self.assertIn("claude", finding.message)
        self.assertIn("pi", finding.message)

    def test_a_profile_availability_check_executable_must_exist(self) -> None:
        helm_root, _ = self.sound_root()
        (helm_root / "agents.json").write_text(
            json.dumps(
                {
                    "agents": [
                        {
                            "id": "configured",
                            "command": ["git"],
                            "check_command": ["helm-availability-not-installed"],
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        finding = self.finding(self.report(helm_root), "root.profiles")
        self.assertEqual(finding.severity, doctor.ERROR)
        self.assertIn("availability-check", finding.message)

    def test_a_missing_ambient_worker_command_is_an_error_without_its_value(self) -> None:
        helm_root, _ = self.sound_root()
        with mock.patch.dict(
            os.environ, {"HELM_WORKER_COMMAND": "helm-secret-binary --key sk-secret"}
        ):
            report = self.report(helm_root)
            rendered = doctor.render_json(report)
        finding = self.finding(report, "root.profiles")
        self.assertEqual(finding.severity, doctor.ERROR)
        self.assertIn("HELM_WORKER_COMMAND", finding.message)
        self.assertNotIn("sk-secret", rendered)

    # 8 -- a probe that did not answer is not a clean checkout.

    def test_a_git_probe_that_fails_is_not_reported_as_clean(self) -> None:
        helm_root, _ = self.sound_root()
        project_root = self.add_project(helm_root, "alpha")
        real = doctor._git_lines

        def failing(root: Path, *args: str):
            if args[:1] == ("status",):
                return None
            return real(root, *args)

        with mock.patch("helm.doctor._git_lines", failing):
            finding = self.finding(self.report(helm_root, "alpha"), "project.git")
        self.assertEqual(finding.severity, doctor.WARNING)
        self.assertIn("could not report", finding.message)

    def test_an_unresolved_merge_is_reported(self) -> None:
        helm_root, _ = self.sound_root()
        project_root = self.add_project(helm_root, "alpha")
        (project_root / ".git" / "MERGE_HEAD").write_text(
            self._run_git(project_root, "rev-parse", "HEAD") + "\n", encoding="utf-8"
        )
        finding = self.finding(self.report(helm_root, "alpha"), "project.git")
        self.assertEqual(finding.severity, doctor.WARNING)
        self.assertIn("merge", finding.message)

    # 9 -- the boundary allowlist is exact paths, not basenames.

    def test_a_tracked_gitkeep_deeper_in_state_does_not_pass(self) -> None:
        helm_root, _ = self.sound_root()
        subprocess.run(["git", "init", "-q", str(helm_root)], check=True)
        subprocess.run(["git", "-C", str(helm_root), "config", "user.name", "T"], check=True)
        subprocess.run(
            ["git", "-C", str(helm_root), "config", "user.email", "t@example.invalid"],
            check=True,
        )
        planted = helm_root / "state" / "private"
        planted.mkdir()
        (planted / ".gitkeep").write_text("", encoding="utf-8")
        subprocess.run(
            ["git", "-C", str(helm_root), "add", "-f", "state/private/.gitkeep"], check=True
        )
        subprocess.run(["git", "-C", str(helm_root), "commit", "-qm", "oops"], check=True)

        finding = self.finding(self.report(helm_root), "root.boundaries")
        self.assertEqual(finding.severity, doctor.ERROR)
        self.assertIn("state/private/.gitkeep", finding.message)

    def test_the_shipped_placeholders_are_still_allowed(self) -> None:
        helm_root, _ = self.sound_root()
        subprocess.run(["git", "init", "-q", str(helm_root)], check=True)
        subprocess.run(["git", "-C", str(helm_root), "config", "user.name", "T"], check=True)
        subprocess.run(
            ["git", "-C", str(helm_root), "config", "user.email", "t@example.invalid"],
            check=True,
        )
        for name in ("projects", "agents", "state"):
            (helm_root / name / ".gitkeep").write_text("", encoding="utf-8")
            subprocess.run(
                ["git", "-C", str(helm_root), "add", "-f", f"{name}/.gitkeep"], check=True
            )
        subprocess.run(["git", "-C", str(helm_root), "commit", "-qm", "layout"], check=True)
        self.assertEqual(
            self.finding(self.report(helm_root), "root.boundaries").severity, doctor.OK
        )

    # 10 -- the retained scan is linear in the root's history.

    def test_retained_scanning_visits_each_worker_once(self) -> None:
        helm_root, coordinator = self.sound_root()
        self.add_project(helm_root, "alpha")
        project = coordinator.discover_project(helm_root, "alpha")
        with coordinator.store.locked() as data:
            for index in range(30):
                task_id = f"t-{index:04d}"
                data["tasks"][task_id] = {
                    "id": task_id,
                    "project_id": project["id"],
                    "status": "merged",
                    "holds": [],
                    "workspace": str(helm_root / "state" / "worktrees" / task_id),
                }
                worker_id = f"w-{index:04d}"
                data["workers"][worker_id] = {
                    "id": worker_id,
                    "task_id": task_id,
                    "status": "completed",
                }

        seen: list[str] = []
        real = type(coordinator)._task_workers

        def counted(data, task_id):  # type: ignore[no-untyped-def]
            seen.append(task_id)
            return real(data, task_id)

        with mock.patch.object(type(coordinator), "_task_workers", staticmethod(counted)):
            report = self.report(helm_root, "alpha")

        self.assertEqual(self.finding(report, "project.retained").severity, doctor.WARNING)
        # One lookup per task, each over only that task's own workers -- not
        # one lookup per task over every worker in the root.
        self.assertEqual(len(seen), 30)

    # 11 -- a locally recorded remote default counts as a local answer.

    def test_a_recorded_remote_head_resolves_the_base_branch(self) -> None:
        helm_root, _ = self.sound_root()
        project_root = self.add_project(helm_root, "alpha")
        branch = self._run_git(project_root, "symbolic-ref", "--short", "HEAD")
        subprocess.run(
            ["git", "-C", str(project_root), "remote", "add", "origin",
             "https://helm.invalid/nothing.git"],
            check=True,
        )
        subprocess.run(
            ["git", "-C", str(project_root), "symbolic-ref",
             "refs/remotes/origin/HEAD", f"refs/remotes/origin/{branch}"],
            check=True,
        )
        finding = self.finding(self.report(helm_root, "alpha"), "project.base_branch")
        self.assertEqual(finding.severity, doctor.OK)
        self.assertIn(branch, finding.message)

    def test_disagreeing_remote_heads_are_not_an_answer(self) -> None:
        helm_root, _ = self.sound_root()
        project_root = self.add_project(helm_root, "alpha")
        branch = self._run_git(project_root, "symbolic-ref", "--short", "HEAD")
        subprocess.run(
            ["git", "-C", str(project_root), "branch", "other"], check=True
        )
        for remote, head in (("origin", branch), ("mirror", "other")):
            subprocess.run(
                ["git", "-C", str(project_root), "remote", "add", remote,
                 f"https://helm.invalid/{remote}.git"],
                check=True,
            )
            subprocess.run(
                ["git", "-C", str(project_root), "symbolic-ref",
                 f"refs/remotes/{remote}/HEAD", f"refs/remotes/{remote}/{head}"],
                check=True,
            )
        finding = self.finding(self.report(helm_root, "alpha"), "project.base_branch")
        self.assertEqual(finding.severity, doctor.WARNING)


class SecondReviewRegressionTests(DoctorTestCase):
    """One case per finding from the second independent review.

    The theme of round two is that *reporting* a hazard accurately is not the
    same as *not being* one. Doctor described the state permissions it had
    already changed, refused a preferences redirect it then followed by another
    route, and hardened the git config it passed while leaving the environment
    free to point git at other files entirely.
    """

    # 1 -- read-only means the command does not write, not that it says so.

    def test_the_doctor_cli_does_not_change_state_permissions(self) -> None:
        helm_root, _ = self.sound_root()
        state_dir = helm_root / "state"
        state_file = state_dir / "state.json"
        os.chmod(state_dir, 0o755)
        os.chmod(state_file, 0o644)

        code, out, _ = self.run_cli("--root", str(helm_root), "doctor")

        self.assertEqual(code, 0)
        self.assertEqual(state_dir.stat().st_mode & 0o777, 0o755)
        self.assertEqual(state_file.stat().st_mode & 0o777, 0o644)
        self.assertIn("readable beyond its owner", out)

    def test_a_read_only_store_refuses_every_write(self) -> None:
        helm_root, _ = self.sound_root()
        store = StateStore(helm_root / "state", helm_root=helm_root, read_only=True)
        with self.assertRaises(SafetyError):
            store.save(store.load())
        with self.assertRaises(SafetyError):
            with store.locked():
                pass
        with self.assertRaises(SafetyError):
            store.initialize_root(helm_root)
        # Reading is untouched.
        self.assertIsInstance(store.load(), dict)

    def test_an_ordinary_store_still_repairs_permissions(self) -> None:
        """The repair is right for a command about to write; only doctor opts out."""
        helm_root, _ = self.sound_root()
        os.chmod(helm_root / "state", 0o755)
        StateStore(helm_root / "state", helm_root=helm_root)
        self.assertEqual((helm_root / "state").stat().st_mode & 0o777, 0o700)

    def test_doctor_leaves_a_lock_file_uncreated(self) -> None:
        helm_root, _ = self.sound_root()
        lock = helm_root / "state" / ".lock"
        if lock.exists():
            lock.unlink()
        self.run_cli("--root", str(helm_root), "doctor", "--project", "ghost")
        self.assertFalse(lock.exists())

    # 2 -- a refused redirect must not be reached by another route.

    def test_a_preferences_redirect_is_not_opened_through_exclusions(self) -> None:
        helm_root, _ = self.sound_root()
        planted = Path(self.temp.name) / "auth.json"
        planted.write_text(
            json.dumps(
                {"version": preferences.PREFERENCES_VERSION, "agent": {"exclude": ["codex"]}}
            ),
            encoding="utf-8",
        )
        opened: list[str] = []
        with mock.patch.dict(os.environ, {preferences.PREFERENCES_ENV: str(planted)}):
            with self.watch_reads(opened):
                report = self.report(helm_root)
        self.assertNotIn(
            str(planted), opened, "doctor reached the redirected file indirectly"
        )
        # And it says so rather than asserting against an empty preference set.
        runtimes_finding = self.finding(report, "root.runtimes")
        self.assertEqual(runtimes_finding.severity, doctor.WARNING)
        self.assertTrue(runtimes_finding.message.startswith("not checked: "))

    def test_the_pinned_preferences_are_the_roots_own_file(self) -> None:
        helm_root, _ = self.sound_root()
        self.write_preferences(helm_root, agent={"exclude": ["codex"]})
        elsewhere = Path(self.temp.name) / "other-preferences.json"
        elsewhere.write_text(
            json.dumps({"version": preferences.PREFERENCES_VERSION}), encoding="utf-8"
        )
        # With a redirect in play doctor pins the empty set, so no core method
        # called on its behalf can reach the redirected file. It says so rather
        # than passing the empty set off as the root's answer.
        redirected = Coordinator(StateStore(helm_root / "state", helm_root=helm_root))
        with mock.patch.dict(os.environ, {preferences.PREFERENCES_ENV: str(elsewhere)}):
            doctor.run(redirected, helm_root)
            self.assertEqual(redirected.preferences().excluded_agents, frozenset())

        # With no redirect it pins the root's own file, which is what every
        # later exclusion and pairing check then reads.
        pinned = Coordinator(StateStore(helm_root / "state", helm_root=helm_root))
        doctor.run(pinned, helm_root)
        self.assertEqual(pinned.preferences().excluded_agents, frozenset({"codex"}))

    # 3 -- git must not be redirected by the inherited environment.

    def test_git_path_environment_variables_are_dropped(self) -> None:
        helm_root, _ = self.sound_root()
        project_root = self.add_project(helm_root, "alpha")
        planted = Path(self.temp.name) / "planted-gitconfig"
        planted.write_text("[core]\n\tfsmonitor = /nonexistent/helper\n", encoding="utf-8")
        stray = Path(self.temp.name) / "stray-index"

        opened: list[str] = []
        with mock.patch.dict(
            os.environ,
            {
                "GIT_CONFIG_GLOBAL": str(planted),
                "GIT_INDEX_FILE": str(stray),
                "GIT_DIR": str(Path(self.temp.name) / "nonexistent-git-dir"),
                "GIT_WORK_TREE": str(self.temp.name),
            },
        ):
            with self.watch_reads(opened):
                report = self.report(helm_root, "alpha")

        # The redirects are gone, so the real repository still answers.
        self.assertEqual(self.finding(report, "project.git").severity, doctor.OK)
        self.assertFalse(stray.exists())

    def test_the_git_environment_keeps_nothing_from_the_git_namespace(self) -> None:
        seen: dict[str, str] = {}
        real_run = subprocess.run

        def capture(command, **kwargs):  # type: ignore[no-untyped-def]
            seen.update(
                {k: v for k, v in (kwargs.get("env") or {}).items() if k.startswith("GIT_")}
            )
            return real_run(command, **kwargs)

        with mock.patch.dict(os.environ, {"GIT_CONFIG_COUNT": "1", "GIT_ALTERNATE_OBJECT_DIRECTORIES": "/tmp/x"}):
            with mock.patch("helm.doctor.subprocess.run", capture):
                doctor._git_lines(Path(self.temp.name), "rev-parse", "--show-toplevel")

        self.assertTrue(seen, "no git environment was captured")
        self.assertNotIn("GIT_CONFIG_COUNT", seen)
        self.assertNotIn("GIT_ALTERNATE_OBJECT_DIRECTORIES", seen)
        self.assertEqual(seen.get("GIT_CONFIG_GLOBAL"), os.devnull)

    # 4 -- a configured executable is file content and is never quoted.

    def test_a_profile_executable_value_never_reaches_output(self) -> None:
        helm_root, _ = self.sound_root()
        (helm_root / "agents.json").write_text(
            json.dumps(
                {
                    "agents": [
                        {
                            "id": "configured",
                            "command": ["/opt/sk-secret-token-binary", "--run"],
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        report = self.report(helm_root)
        rendered = doctor.render_json(report)
        finding = self.finding(report, "root.profiles")
        self.assertEqual(finding.severity, doctor.ERROR)
        self.assertNotIn("sk-secret-token-binary", rendered)
        # The profile id is enough to find the offending entry.
        self.assertIn("configured", finding.message)

    # 5 -- a supported version is still not a usable shape.

    def test_a_malformed_config_section_is_a_finding_not_a_traceback(self) -> None:
        helm_root, _ = self.sound_root()
        broken = StateStore.empty() | {"config": []}
        (helm_root / "state" / "state.json").write_text(
            json.dumps(broken), encoding="utf-8"
        )
        code, out, err = self.run_cli("--root", str(helm_root), "doctor", "--json")
        self.assertEqual(code, 1)
        self.assertEqual(err, "")
        document = json.loads(out)
        entry = next(f for f in document["findings"] if f["id"] == "root.state")
        self.assertEqual(entry["severity"], "error")
        self.assertIn("config", entry["message"])

    def test_malformed_list_sections_are_findings_too(self) -> None:
        helm_root, _ = self.sound_root()
        broken = StateStore.empty() | {
            "config": {"helm_root": str(helm_root)},
            "messages": {},
        }
        (helm_root / "state" / "state.json").write_text(
            json.dumps(broken), encoding="utf-8"
        )
        code, out, err = self.run_cli("--root", str(helm_root), "doctor", "--json")
        self.assertEqual(code, 1)
        self.assertEqual(err, "")
        entry = next(
            f for f in json.loads(out)["findings"] if f["id"] == "root.state"
        )
        self.assertEqual(entry["severity"], "error")
        self.assertIn("messages", entry["message"])

    # 6 -- the launch that would actually happen is what gets validated.

    def test_a_profile_inheriting_a_restricted_runtime_is_an_error(self) -> None:
        """The launcher refuses this; a presence check cannot see it."""
        helm_root, _ = self.sound_root()
        self.write_preferences(
            helm_root,
            model={"default": "claude-opus-5", "runtimes": {"claude": ["pi"]}},
        )
        (helm_root / "agents.json").write_text(
            json.dumps({"agents": [{"id": "worker", "runtime": "codex"}]}),
            encoding="utf-8",
        )
        report = self.report(helm_root)
        finding = self.finding(report, "root.runtimes")
        self.assertEqual(finding.severity, doctor.ERROR)
        self.assertIn("worker", finding.message)
        self.assertEqual(report.exit_code, 1)

    def test_a_profile_command_baking_a_forbidden_model_is_an_error(self) -> None:
        helm_root, _ = self.sound_root()
        self.write_preferences(helm_root, model={"runtimes": {"claude": ["pi"]}})
        (helm_root / "agents.json").write_text(
            json.dumps(
                {
                    "agents": [
                        {
                            "id": "codex",
                            "runtime": "codex",
                            "command": ["git", "--model", "claude-opus-5"],
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        finding = self.finding(self.report(helm_root), "root.runtimes")
        self.assertEqual(finding.severity, doctor.ERROR)
        self.assertIn("claude", finding.message)

    def test_a_custom_argv_that_cannot_carry_the_model_is_an_error(self) -> None:
        helm_root, _ = self.sound_root()
        self.write_preferences(helm_root, model={"default": "claude-opus-5"})
        with mock.patch.dict(os.environ, {"HELM_WORKER_COMMAND": "git status"}):
            report = self.report(helm_root)
            rendered = doctor.render_json(report)
        finding = self.finding(report, "root.runtimes")
        self.assertEqual(finding.severity, doctor.ERROR)
        self.assertIn("HELM_WORKER_COMMAND", finding.message)
        self.assertNotIn("git status", rendered)

    def test_a_sound_runtime_and_model_pairing_stays_ok(self) -> None:
        """The simulation must not condemn a configuration that would launch."""
        helm_root, _ = self.sound_root()
        self.write_preferences(
            helm_root,
            agent={"default": "claude"},
            model={"default": "claude-opus-5", "runtimes": {"claude": ["claude"]}},
        )
        # The suite pins HELM_AGENT=none, which outranks a root preference and
        # would correctly leave a task naming no agent with nothing to resolve
        # to. Cleared here so the preference under test is the one that decides.
        with mock.patch.dict(os.environ, {"HELM_AGENT": ""}), mock.patch.object(
            Coordinator, "_check_command", staticmethod(lambda *a, **k: (True, "ok"))
        ):
            report = self.report(helm_root)
        finding = self.finding(report, "root.runtimes")
        self.assertEqual(finding.severity, doctor.OK)
        self.assertIn("resolves to claude", finding.message)

    def test_a_configured_profile_cannot_carry_a_resolved_model(self) -> None:
        """Core refuses this at launch, so the preflight has to say so.

        Only a built-in runtime publishes a model flag. A configured profile
        supplies its own command, so Helm has nothing to insert and refuses
        rather than silently dropping a model the commander is paying for.
        """
        helm_root, _ = self.sound_root()
        self.write_preferences(helm_root, model={"default": "claude-opus-5"})
        (helm_root / "agents.json").write_text(
            json.dumps({"agents": [{"id": "worker", "runtime": "claude"}]}),
            encoding="utf-8",
        )
        with mock.patch.object(
            Coordinator, "_check_command", staticmethod(lambda *a, **k: (True, "ok"))
        ):
            report = self.report(helm_root)
        finding = self.finding(report, "root.runtimes")
        self.assertEqual(finding.severity, doctor.ERROR)
        self.assertIn("worker", finding.message)

    # 7 -- symlink scope, at the CLI precheck and inside project.domains.

    def test_an_empty_linked_projects_directory_still_reports_the_symlink(self) -> None:
        helm_root, _ = self.sound_root()
        outside = Path(self.temp.name) / "empty-outside"
        outside.mkdir()
        shutil.rmtree(helm_root / "projects")
        (helm_root / "projects").symlink_to(outside)

        code, out, err = self.run_cli(
            "--root", str(helm_root), "doctor", "--project", "alpha", "--json"
        )

        self.assertEqual(code, 1, f"expected a report, got stderr={err!r}")
        self.assertEqual(err, "")
        document = json.loads(out)
        by_id = {f["id"]: f["severity"] for f in document["findings"]}
        self.assertEqual(by_id["root.symlinks"], "error")
        self.assertEqual(by_id["project.location"], "error")

    def test_an_unknown_project_under_a_real_projects_directory_still_exits_two(self) -> None:
        helm_root, _ = self.sound_root()
        code, _, err = self.run_cli(
            "--root", str(helm_root), "doctor", "--project", "ghost"
        )
        self.assertEqual(code, 2)
        self.assertIn("unknown project ghost", err)

    def test_a_symlinked_declared_domain_is_not_followed_by_project_scope(self) -> None:
        helm_root, _ = self.sound_root()
        outside = Path(self.temp.name) / "outside-domain"
        outside.mkdir()
        (outside / "knowledge.md").write_text("planted", encoding="utf-8")
        (outside / "guardrails.md").write_text("planted", encoding="utf-8")
        (helm_root / "domains" / "linked").symlink_to(outside)
        project_root = self.add_project(helm_root, "alpha")
        (project_root / ".helm").mkdir()
        (project_root / ".helm" / "project.json").write_text(
            json.dumps({"domains": ["linked"]}), encoding="utf-8"
        )

        report = self.report(helm_root, "alpha")

        self.assertEqual(self.finding(report, "root.domains").severity, doctor.ERROR)
        project_domains = self.finding(report, "project.domains")
        self.assertEqual(project_domains.severity, doctor.ERROR)
        self.assertIn("linked", project_domains.message)

    # 8 -- incomplete remote evidence is not agreement.

    def test_a_remote_without_a_recorded_head_is_missing_evidence(self) -> None:
        helm_root, _ = self.sound_root()
        project_root = self.add_project(helm_root, "alpha")
        branch = self._run_git(project_root, "symbolic-ref", "--short", "HEAD")
        for remote in ("origin", "mirror"):
            subprocess.run(
                ["git", "-C", str(project_root), "remote", "add", remote,
                 f"https://helm.invalid/{remote}.git"],
                check=True,
            )
        # Only origin has a recorded default; mirror is silent.
        subprocess.run(
            ["git", "-C", str(project_root), "symbolic-ref",
             "refs/remotes/origin/HEAD", f"refs/remotes/origin/{branch}"],
            check=True,
        )
        finding = self.finding(self.report(helm_root, "alpha"), "project.base_branch")
        self.assertEqual(finding.severity, doctor.WARNING)
        self.assertIn("missing or contested", finding.message)

    def test_every_remote_agreeing_is_still_an_answer(self) -> None:
        helm_root, _ = self.sound_root()
        project_root = self.add_project(helm_root, "alpha")
        branch = self._run_git(project_root, "symbolic-ref", "--short", "HEAD")
        for remote in ("origin", "mirror"):
            subprocess.run(
                ["git", "-C", str(project_root), "remote", "add", remote,
                 f"https://helm.invalid/{remote}.git"],
                check=True,
            )
            subprocess.run(
                ["git", "-C", str(project_root), "symbolic-ref",
                 f"refs/remotes/{remote}/HEAD", f"refs/remotes/{remote}/{branch}"],
                check=True,
            )
        finding = self.finding(self.report(helm_root, "alpha"), "project.base_branch")
        self.assertEqual(finding.severity, doctor.OK)
        self.assertIn(branch, finding.message)

    def test_a_failed_remote_probe_is_not_read_as_no_remotes(self) -> None:
        helm_root, _ = self.sound_root()
        self.add_project(helm_root, "alpha")
        real = doctor._git_lines

        def failing(root: Path, *args: str):
            if args[:1] == ("remote",):
                return None
            return real(root, *args)

        with mock.patch("helm.doctor._git_lines", failing):
            finding = self.finding(self.report(helm_root, "alpha"), "project.base_branch")
        self.assertEqual(finding.severity, doctor.WARNING)
        self.assertIn("could not list the remotes", finding.message)


class ThirdReviewRegressionTests(DoctorTestCase):
    """One case per finding from the third independent review.

    All three are the same species as round two's: a guarantee that held at the
    place it was written and not at the place it was needed. A value was
    redacted at one call site and quoted at another; git's environment was
    scrubbed while the repository's own config still named files to open; the
    launcher's ladder was simulated down to its last rung and not past it.
    """

    # 1 -- a model recovered from profile configuration must not be printed.

    def test_a_model_baked_into_a_profile_command_is_never_printed(self) -> None:
        helm_root, _ = self.sound_root()
        self.write_preferences(helm_root, model={"runtimes": {"claude": ["pi"]}})
        baked = "claude-sk-secret-baked-model"
        (helm_root / "agents.json").write_text(
            json.dumps(
                {
                    "agents": [
                        {
                            "id": "codex",
                            "runtime": "codex",
                            "command": ["git", "--model", baked],
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )

        report = self.report(helm_root)
        rendered = doctor.render_json(report)

        finding = self.finding(report, "root.runtimes")
        self.assertEqual(finding.severity, doctor.ERROR)
        self.assertNotIn(baked, rendered)
        self.assertNotIn("sk-secret", rendered)
        # The validated profile id and the family name are enough to act on.
        self.assertIn("codex", finding.message)
        self.assertIn("claude", finding.message)

    def test_no_launch_argv_reaches_output_from_any_candidate(self) -> None:
        """Belt and braces across every candidate shape at once."""
        helm_root, _ = self.sound_root()
        self.write_preferences(
            helm_root,
            model={"default": "claude-opus-5", "runtimes": {"claude": ["pi"]}},
        )
        (helm_root / "agents.json").write_text(
            json.dumps(
                {
                    "agents": [
                        {"id": "inherits", "runtime": "codex"},
                        {
                            "id": "bakes",
                            "runtime": "codex",
                            "command": ["git", "--model", "claude-sk-one"],
                        },
                    ]
                }
            ),
            encoding="utf-8",
        )
        with mock.patch.dict(
            os.environ, {"HELM_WORKER_COMMAND": "git --model claude-sk-two"}
        ):
            rendered = doctor.render_json(self.report(helm_root))
        for leaked in ("claude-sk-one", "claude-sk-two", "--model", "git "):
            self.assertNotIn(leaked, rendered, f"{leaked!r} reached output")

    def test_a_project_pinned_model_value_is_not_quoted(self) -> None:
        helm_root, _ = self.sound_root()
        self.write_preferences(helm_root, model={"runtimes": {"claude": ["pi"]}})
        project_root = self.add_project(helm_root, "alpha")
        (project_root / ".helm").mkdir()
        (project_root / ".helm" / "project.json").write_text(
            json.dumps({"agent": "codex", "model": "claude-sk-pinned"}), encoding="utf-8"
        )
        report = self.report(helm_root, "alpha")
        rendered = doctor.render_json(report)
        self.assertEqual(self.finding(report, "root.runtimes").severity, doctor.ERROR)
        self.assertNotIn("sk-pinned", rendered)

    # 2 -- a repository include must not cause any external read.

    def test_a_repository_include_stops_the_probe_before_git_runs(self) -> None:
        helm_root, _ = self.sound_root()
        project_root = self.add_project(helm_root, "alpha")
        outside = Path(self.temp.name) / "outside-gitconfig"
        outside.write_text("[core]\n\tbare = notabool\n", encoding="utf-8")
        with (project_root / ".git" / "config").open("a", encoding="utf-8") as stream:
            stream.write(f"[include]\n\tpath = {outside}\n")

        commands: list[tuple[str, ...]] = []
        real = doctor.subprocess.run

        def watched(command, **kwargs):  # type: ignore[no-untyped-def]
            commands.append(tuple(command))
            return real(command, **kwargs)

        with mock.patch("helm.doctor.subprocess.run", watched):
            report = self.report(helm_root, "alpha")

        finding = self.finding(report, "project.git")
        self.assertEqual(finding.severity, doctor.ERROR)
        self.assertIn("include directive", finding.message)
        # The point is the absence of the read, so no git ran against it.
        self.assertFalse(
            [c for c in commands if str(project_root) in c],
            "doctor ran git against a repository that could redirect it",
        )
        self.assertNotIn(str(outside), doctor.render_json(report))

    def test_an_includeif_is_caught_too(self) -> None:
        helm_root, _ = self.sound_root()
        project_root = self.add_project(helm_root, "alpha")
        with (project_root / ".git" / "config").open("a", encoding="utf-8") as stream:
            stream.write('[includeIf "gitdir:/"]\n\tpath = /etc/helm-not-real\n')
        finding = self.finding(self.report(helm_root, "alpha"), "project.git")
        self.assertEqual(finding.severity, doctor.ERROR)
        self.assertIn("include directive", finding.message)

    def test_a_commented_include_is_not_a_false_positive(self) -> None:
        helm_root, _ = self.sound_root()
        project_root = self.add_project(helm_root, "alpha")
        with (project_root / ".git" / "config").open("a", encoding="utf-8") as stream:
            stream.write("# [include]\n; path = /etc/nope\n")
        self.assertEqual(
            self.finding(self.report(helm_root, "alpha"), "project.git").severity,
            doctor.OK,
        )

    def test_a_root_repository_include_stops_the_boundary_probe(self) -> None:
        helm_root, _ = self.sound_root()
        subprocess.run(["git", "init", "-q", str(helm_root)], check=True)
        outside = Path(self.temp.name) / "root-gitconfig"
        outside.write_text("[user]\n\tname = planted\n", encoding="utf-8")
        with (helm_root / ".git" / "config").open("a", encoding="utf-8") as stream:
            stream.write(f"[include]\n\tpath = {outside}\n")
        finding = self.finding(self.report(helm_root), "root.boundaries")
        self.assertEqual(finding.severity, doctor.ERROR)
        self.assertIn("include directive", finding.message)

    def test_a_gitfile_pointing_outside_any_git_directory_is_refused(self) -> None:
        """`gitdir: ~/.aws` would otherwise have doctor read ~/.aws/config."""
        helm_root, _ = self.sound_root()
        project_root = self.add_project(helm_root, "alpha")
        elsewhere = Path(self.temp.name) / "not-a-git-area"
        shutil.move(str(project_root / ".git"), str(elsewhere))
        (project_root / ".git").write_text(f"gitdir: {elsewhere}\n", encoding="utf-8")
        opened: list[str] = []
        with self.watch_reads(opened):
            finding = self.finding(self.report(helm_root, "alpha"), "project.git")
        self.assertEqual(finding.severity, doctor.ERROR)
        self.assertIn("outside any git directory", finding.message)
        self.assertNotIn(str(elsewhere / "config"), opened)

    def test_a_linked_worktree_is_inspected_normally(self) -> None:
        """Helm's own task worktrees are linked worktrees.

        A screen that refused every gitfile pointing outside the checkout would
        refuse the exact layout this repository is built around -- doctor would
        error on every task worktree it was run in.
        """
        helm_root, _ = self.sound_root()
        origin = self.repo("worktree-origin")
        project_root = helm_root / "projects" / "alpha"
        subprocess.run(
            ["git", "-C", str(origin), "worktree", "add", "-q", "-b", "wt",
             str(project_root)],
            check=True,
        )
        self.addCleanup(
            lambda: subprocess.run(
                ["git", "-C", str(origin), "worktree", "remove", "--force",
                 str(project_root)],
                check=False,
            )
        )
        self.assertTrue((project_root / ".git").is_file(), "expected a gitfile")

        finding = self.finding(self.report(helm_root, "alpha"), "project.git")

        self.assertEqual(finding.severity, doctor.OK, finding.message)

    def test_an_include_in_a_linked_worktrees_shared_config_is_caught(self) -> None:
        """The include can sit in the common config, not the per-worktree one."""
        helm_root, _ = self.sound_root()
        origin = self.repo("shared-origin")
        project_root = helm_root / "projects" / "alpha"
        subprocess.run(
            ["git", "-C", str(origin), "worktree", "add", "-q", "-b", "wt2",
             str(project_root)],
            check=True,
        )
        self.addCleanup(
            lambda: subprocess.run(
                ["git", "-C", str(origin), "worktree", "remove", "--force",
                 str(project_root)],
                check=False,
            )
        )
        with (origin / ".git" / "config").open("a", encoding="utf-8") as stream:
            stream.write("[include]\n\tpath = /etc/helm-not-real\n")

        finding = self.finding(self.report(helm_root, "alpha"), "project.git")

        self.assertEqual(finding.severity, doctor.ERROR)
        self.assertIn("include directive", finding.message)

    def test_a_symlinked_git_config_is_refused(self) -> None:
        helm_root, _ = self.sound_root()
        project_root = self.add_project(helm_root, "alpha")
        planted = Path(self.temp.name) / "planted-config"
        planted.write_text("[core]\n", encoding="utf-8")
        (project_root / ".git" / "config").unlink()
        (project_root / ".git" / "config").symlink_to(planted)
        opened: list[str] = []
        with self.watch_reads(opened):
            finding = self.finding(self.report(helm_root, "alpha"), "project.git")
        self.assertEqual(finding.severity, doctor.ERROR)
        self.assertNotIn(str(planted), opened)

    # 3 -- the fallback detector is part of the effective launch.

    def test_a_detected_runtime_refused_by_the_launcher_is_an_error(self) -> None:
        """The exact reproduction: nothing names a runtime, detection picks one."""
        helm_root, _ = self.sound_root()
        self.write_preferences(
            helm_root,
            model={"default": "claude-opus-5", "runtimes": {"claude": ["claude"]}},
        )
        detected = runtimes.builtin_runtime("codex")
        with mock.patch.dict(os.environ, {"HELM_AGENT": ""}), mock.patch.object(
            runtimes, "detect_runtime", lambda *a, **k: detected
        ), mock.patch.object(
            Coordinator, "_check_command", staticmethod(lambda *a, **k: (True, "ok"))
        ):
            report = self.report(helm_root)

        finding = self.finding(report, "root.runtimes")
        self.assertEqual(finding.severity, doctor.ERROR)
        self.assertIn("codex", finding.message)
        self.assertEqual(report.exit_code, 1)

    def test_a_detected_runtime_the_launcher_accepts_stays_ok(self) -> None:
        helm_root, _ = self.sound_root()
        self.write_preferences(
            helm_root,
            model={"default": "claude-opus-5", "runtimes": {"claude": ["claude"]}},
        )
        detected = runtimes.builtin_runtime("claude")
        with mock.patch.dict(os.environ, {"HELM_AGENT": ""}), mock.patch.object(
            runtimes, "detect_runtime", lambda *a, **k: detected
        ), mock.patch.object(
            Coordinator, "_check_command", staticmethod(lambda *a, **k: (True, "ok"))
        ):
            report = self.report(helm_root)
        finding = self.finding(report, "root.runtimes")
        self.assertEqual(finding.severity, doctor.OK)
        self.assertIn("resolves to claude", finding.message)

    def test_doctor_and_the_launcher_agree_on_the_detected_runtime(self) -> None:
        """The invariant itself, asserted against the production selector."""
        helm_root, coordinator = self.sound_root()
        self.write_preferences(
            helm_root,
            model={"default": "claude-opus-5", "runtimes": {"claude": ["claude"]}},
        )
        self.add_project(helm_root, "alpha")
        detected = runtimes.builtin_runtime("codex")
        with mock.patch.dict(os.environ, {"HELM_AGENT": ""}), mock.patch.object(
            runtimes, "detect_runtime", lambda *a, **k: detected
        ), mock.patch.object(
            Coordinator, "_check_command", staticmethod(lambda *a, **k: (True, "ok"))
        ):
            report = self.report(helm_root, "alpha")
            project = coordinator.discover_project(helm_root, "alpha")
            task = coordinator.create_task(project["id"], "do the thing")
            with self.assertRaises(HelmError):
                coordinator._select_agent(
                    coordinator.store.load(), project, task, None
                )

        self.assertEqual(self.finding(report, "root.runtimes").severity, doctor.ERROR)

    @needs_runtimes(1)
    def test_no_resolvable_default_runtime_is_a_warning_not_silence(self) -> None:
        helm_root, _ = self.sound_root()
        with mock.patch.dict(os.environ, {"HELM_AGENT": ""}), mock.patch.object(
            runtimes, "detect_runtime", lambda *a, **k: None
        ):
            report = self.report(helm_root)
        finding = self.finding(report, "root.runtimes")
        self.assertEqual(finding.severity, doctor.WARNING)
        self.assertIn("nothing to resolve to", finding.message)
        self.assertEqual(report.exit_code, 0)

    def test_an_excluded_effective_runtime_is_an_error(self) -> None:
        helm_root, _ = self.sound_root()
        self.write_preferences(helm_root, agent={"exclude": ["codex"]})
        detected = runtimes.builtin_runtime("codex")
        with mock.patch.dict(os.environ, {"HELM_AGENT": ""}), mock.patch.object(
            runtimes, "detect_runtime", lambda *a, **k: detected
        ), mock.patch.object(
            Coordinator, "_check_command", staticmethod(lambda *a, **k: (True, "ok"))
        ):
            finding = self.finding(self.report(helm_root), "root.runtimes")
        self.assertEqual(finding.severity, doctor.ERROR)
        self.assertIn("excluded", finding.message)


class EffortDriftTests(HelmTestCase):
    """The capability table is a shipped default and CLIs rename flags.

    A stale entry fails quietly — the flag is passed, the runtime ignores or
    rejects it, and the work runs at a level nobody chose — so the runtime's
    own --help is checked rather than trusted.
    """

    def test_a_vanished_flag_is_reported(self) -> None:
        from unittest import mock
        from helm import doctor as doctor_module

        helm_root = self._helm_root("effortdrift")
        checker = doctor_module._Doctor(self.coordinator, helm_root)

        class Result:
            stdout = "usage: claude [options]\n  --model <name>\n"
            stderr = ""

        with mock.patch.object(doctor_module.shutil, "which", return_value="/bin/claude"), \
             mock.patch.object(doctor_module.subprocess, "run", return_value=Result()):
            problems = checker._effort_drift_problems()
        self.assertTrue(any("claude" in p and "--effort" in p for p in problems))

    def test_a_config_key_is_not_expected_in_help(self) -> None:
        """Only the option that carries a config key appears in --help; looking
        for the key itself would condemn every config-mechanism runtime."""
        from unittest import mock
        from helm import doctor as doctor_module

        helm_root = self._helm_root("effortconfig")
        checker = doctor_module._Doctor(self.coordinator, helm_root)

        class Result:
            stdout = "usage: codex\n  -c, --config <key=value>\n  --effort x\n"
            stderr = ""

        with mock.patch.object(doctor_module.shutil, "which", return_value="/bin/x"), \
             mock.patch.object(doctor_module.subprocess, "run", return_value=Result()):
            problems = checker._effort_drift_problems()
        self.assertEqual([p for p in problems if "codex" in p], [])


class WatchdogFreshnessTests(HelmTestCase):
    """A daemon older than its own code reports healthy and delivers the old build.

    The watchdog imports Helm once at startup and keeps that copy for its whole
    life. A fix to `helm/watchdog.py` therefore changes nothing about what a
    human receives until it is restarted, and nothing outside says so: git says
    fixed, the tests say fixed, and the process quietly disagrees.

    This is not hypothetical. The notification body was corrected, committed and
    pushed while the commander kept receiving the old contentless one, because
    the agent had been running for a day and a half. It was found by comparing
    a screenshot against the source.
    """

    def test_elapsed_parsing_covers_the_shapes_ps_actually_prints(self) -> None:
        """`etime` is [[DD-]HH:]MM:SS -- and the alternatives do not work.

        `etimes` does not exist in BSD ps at all, so asking for it fails and
        the check reads as "nothing is running" on every Mac. `lstart` exists
        but is locale-formatted, so parsing it breaks on someone else's
        machine. Both were tried here before this.
        """
        import time
        from helm.doctor import _elapsed_to_start

        now = time.time()
        self.assertAlmostEqual(_elapsed_to_start("00:30"), now - 30, delta=2)
        self.assertAlmostEqual(_elapsed_to_start("01:00:00"), now - 3600, delta=2)
        self.assertAlmostEqual(
            _elapsed_to_start("01-11:32:25"),
            now - (86400 + 11 * 3600 + 32 * 60 + 25),
            delta=2,
        )
        self.assertAlmostEqual(_elapsed_to_start("  02:15  "), now - 135, delta=2)

    def test_unparseable_elapsed_is_none_rather_than_a_wrong_number(self) -> None:
        """A guessed timestamp would silently compare against the wrong instant.

        None makes the caller say "no running process was found", which is
        visibly wrong and gets fixed. A plausible-looking number would make the
        check answer confidently and incorrectly, which does not.
        """
        from helm.doctor import _elapsed_to_start

        for bad in ("", "   ", "not-a-time", "12", "aa:bb", "x-01:00:00", "1:2:3:4"):
            self.assertIsNone(_elapsed_to_start(bad), f"{bad!r} should not parse")
