"""A review method: a reviewer that proves its findings by running them."""

from __future__ import annotations

import argparse
import contextlib
import io
import itertools
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import textwrap
import unittest
from pathlib import Path
from unittest import mock

from helm import cli, preferences
from helm.core import HelmError
from helm.herdr import HerdrAdapter

from tests.support import FakeHerdr, HelmTestCase

CLAUDE = {"id": "claude", "name": "claude", "runtime": "claude", "reason": "test"}
CODEX = {"id": "codex", "name": "codex", "runtime": "codex", "reason": "test"}

#: A stand-in `claude` that reviews the way the REVIEW METHOD line asks: it
#: finds the scratch copy in its context, proves a defect there with a failing
#: test, tries to reach the author's branch, and writes a verdict with an
#: Evidence section.
FAKE_REVIEWER = textwrap.dedent(
    """\
    #!{python}
    import json, os, re, subprocess, sys
    from pathlib import Path

    context = json.loads(Path(os.environ["HELM_CONTEXT_FILE"]).read_text())
    method = [s for s in context["context_sections"] if s.get("kind") == "working-method"]
    line = method[0]["content"] if method else ""
    match = re.search(r"scratch copy of the reviewed commit at (\\S+?):", line)
    out = Path(os.environ["HELM_CONTEXT_FILE"]).parent / "review.json"
    if not match:
        out.write_text(json.dumps({{"line": line, "scratch": None}}))
        sys.exit(0)
    scratch = Path(match.group(1))

    def run(*argv):
        proc = subprocess.run(argv, cwd=scratch, text=True, capture_output=True)
        return proc.returncode, (proc.stdout + proc.stderr).strip()

    (scratch / "test_repro.py").write_text(
        "import unittest\\nfrom calc import add\\n"
        "class Repro(unittest.TestCase):\\n"
        "    def test_add(self):\\n        self.assertEqual(add(2, 3), 5)\\n"
    )
    test_code, test_out = run(sys.executable, "-m", "unittest", "test_repro")
    run("git", "add", "test_repro.py")
    commit_code, _ = run("git", "-c", "user.name=r", "-c", "user.email=r@example.invalid",
                         "commit", "-qm", "reviewer repro")
    head_code, head = run("git", "rev-parse", "--abbrev-ref", "HEAD")
    branch = context["task"]["brief"].split("on branch ")[1].split()[0]
    checkout_code, checkout_out = run("git", "checkout", branch)
    verdict = (
        "CHANGES-REQUESTED add() subtracts.\\n"
        "Evidence:\\n$ python -m unittest test_repro (exit " + str(test_code) + ")\\n"
        + test_out[-300:] + "\\nexpected: exit 0, add(2, 3) == 5"
    )
    out.write_text(json.dumps({{
        "line": line, "scratch": str(scratch), "verdict": verdict,
        "test_code": test_code, "commit_code": commit_code, "head": head,
        "checkout_code": checkout_code, "checkout_out": checkout_out,
    }}))
    """
)


class ReviewMethodPreferenceTests(HelmTestCase):
    def test_the_preference_needs_a_set_with_a_review_method_that_the_root_enables(self) -> None:
        with self.assertRaisesRegex(
            preferences.PreferencesError, r"does not enable.*helm prefs set skills.sets pstack"
        ):
            preferences.apply(preferences.EMPTY, "review.skill_set", ["pstack"])
        offered = preferences.apply(preferences.EMPTY, "skills.sets", ["pocock", "pstack"])
        with self.assertRaisesRegex(preferences.PreferencesError, r"must be one of pstack"):
            preferences.apply(offered, "review.skill_set", ["pocock"])
        chosen = preferences.apply(offered, "review.skill_set", ["pstack"])
        self.assertEqual(chosen.review_skill_set, "pstack")
        self.assertIn(("review.skill_set", "pstack"), chosen.entries())
        with self.assertRaisesRegex(preferences.PreferencesError, r"does not enable"):
            preferences.apply(chosen, "skills.sets", None)
        self.assertIsNone(preferences.apply(chosen, "review.skill_set", None).review_skill_set)
        self.assertIsNone(preferences.EMPTY.review_skill_set)


class ReviewMethodTests(HelmTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.project = self.coordinator.register_project(
            "Reviewed", str(self.repo("reviewed")), project_id="reviewed"
        )
        self._reviewed = itertools.count()

    def test_the_override_wins_over_the_preference_and_is_validated(self) -> None:
        self.assertIsNone(self.coordinator.review_skill_set(None))
        self.write_preferences(skills={"sets": ["pstack", "pocock"]}, review={"skill_set": "pstack"})
        self.assertEqual(self.coordinator.review_skill_set(None), "pstack")
        self.assertEqual(self.coordinator.review_skill_set("none"), "none")
        with self.assertRaisesRegex(HelmError, r"'pocock' has no review method"):
            self.coordinator.review_skill_set("pocock")
        with self.assertRaisesRegex(HelmError, r"unknown skill set"):
            self.coordinator.review_skill_set("superpowers")
        self.write_preferences(skills={"sets": ["pocock"]})
        with self.assertRaisesRegex(HelmError, r"not enabled.*skills.sets pocock pstack"):
            self.coordinator.review_skill_set("pstack")

    def _context(self, role: str, agent: dict, skill_set: str | None, scratch: str = "") -> dict:
        # One reviewer per reviewed task, so each reviewer here reviews its own.
        reviewing = (
            {"role": "reviewer", "reviews": f"t-{next(self._reviewed)}"} if role == "reviewer" else {}
        )
        task = self.coordinator.create_task(
            self.project["id"], "check the parser", no_domain=True, skill_set=skill_set, **reviewing
        )
        if scratch:
            task["review_scratch"] = scratch
        return self.coordinator._context(self.project, task, f"w-{task['id']}", agent)

    @staticmethod
    def _method(context: dict) -> str | None:
        found = [s for s in context["context_sections"] if s.get("kind") == "working-method"]
        return found[0]["content"] if found else None

    def test_the_review_method_line_reaches_only_a_reviewer_and_only_when_set(self) -> None:
        self.write_preferences(skills={"sets": ["pstack"]})
        reviewer = self._context("reviewer", CLAUDE, "pstack", scratch="/s/scratch")
        line = self._method(reviewer)
        self.assertTrue(line.startswith("REVIEW METHOD: "))
        for phrase in ("interrogate", "principle-prove-it-works", "exact command",
                       "unproven", "verify-*", "Evidence:", "/s/scratch", "no commit"):
            self.assertIn(phrase, line)
        self.assertEqual(reviewer["working_method"]["note"], "review method: pstack")

        worker = self._method(self._context("worker", CLAUDE, "pstack"))
        self.assertTrue(worker.startswith("WORKING METHOD: "))
        self.assertNotIn("REVIEW METHOD", worker)

        self.assertIsNone(self._method(self._context("reviewer", CLAUDE, None)))
        self.assertIsNone(self._method(self._context("reviewer", CLAUDE, "none")))
        unscratched = self._method(self._context("reviewer", CLAUDE, "pstack"))
        self.assertIn("made no scratch copy", unscratched)

    def test_a_reviewer_on_a_runtime_that_cannot_load_the_set_gets_no_line(self) -> None:
        self.write_preferences(skills={"sets": ["pstack"]})
        context = self._context("reviewer", CODEX, "pstack")
        self.assertIsNone(self._method(context))
        self.assertIn("unavailable on runtime codex", context["working_method"]["note"])


class ReviewMethodEndToEndTests(HelmTestCase):
    """A real review cycle, with a stand-in `claude` reviewer on PATH."""

    def _git(self, cwd: str | Path, *argv: str) -> str:
        return subprocess.run(
            ["git", "-C", str(cwd), *argv], check=True, text=True, capture_output=True
        ).stdout.strip()

    def _task(self, method_pref: bool, name: str = "calc") -> tuple[dict, str]:
        root = self.repo(name)
        project = self.coordinator.register_project(name.title(), str(root), project_id=name)
        task = self.coordinator.create_task(project["id"], "add an adder")
        task["author_worker"] = self.coordinator.prepare_external_worker(
            task["id"], [sys.executable, "-c", ""]
        )["id"]
        workspace = Path(task["workspace"])
        (workspace / "calc.py").write_text("def add(a, b):\n    return a - b\n")
        self._git(workspace, "add", "calc.py")
        self._git(workspace, "commit", "-qm", "add an adder")
        if method_pref:
            self.write_preferences(skills={"sets": ["pstack"]}, review={"skill_set": "pstack"})
        return task, self._git(workspace, "rev-parse", "HEAD")

    def _cycle(
        self, task: dict, skill_set: str | None = None, during=None, reviewer: str = "claude"
    ) -> tuple[dict, dict]:
        """One review cycle; `during(scratch)` runs while the reviewer is live."""
        bin_dir = Path(self.temp.name) / "bin"
        bin_dir.mkdir(exist_ok=True)
        for runtime in ("claude", "codex"):
            (bin_dir / runtime).write_text(FAKE_REVIEWER.format(python=sys.executable))
            (bin_dir / runtime).chmod(0o755)
        reports: list[dict] = []

        def launch(review_task_id, command, wait=False):
            worker = self.coordinator.launch_worker(review_task_id, None, wait=True, agent=reviewer)
            report = json.loads((Path(worker["context_file"]).parent / "review.json").read_text())
            reports.append(report)
            if during is not None:
                during(report["scratch"])
            self.coordinator.record_worker_message(
                worker["id"], "result", report.get("verdict") or "APPROVED nothing to prove"
            )
            return worker

        adapter = HerdrAdapter(self.coordinator, FakeHerdr())
        with mock.patch.dict(os.environ, {"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}), \
             mock.patch.object(adapter, "launch_task", side_effect=launch), \
             mock.patch.object(self.coordinator, "pick_reviewer_agent", return_value={
                 "agent": reviewer, "command": None,
                 "independence": "different-model", "reason": "test",
             }):
            outcome = adapter.run_review_cycle(task["id"], rounds=1, timeout=5.0, skill_set=skill_set)
        return outcome, reports[0]

    def _review(self, method_pref: bool, skill_set: str | None = None) -> tuple[dict, dict, dict, str]:
        task, tip = self._task(method_pref)
        outcome, report = self._cycle(task, skill_set=skill_set)
        return task, outcome, report, tip

    @staticmethod
    def _run(cwd: str | Path, *argv: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["git", "-C", str(cwd), *argv], text=True, capture_output=True)

    def test_a_pstack_review_proves_its_finding_in_a_scratch_copy_and_leaves_the_author_alone(self) -> None:
        task, outcome, report, tip = self._review(method_pref=True)
        workspace = task["workspace"]

        self.assertEqual(outcome["review_method"], "pstack")
        self.assertEqual(outcome["verdict"], "unresolved")
        self.assertTrue(report["line"].startswith("REVIEW METHOD: "))
        # The finding was proven by a run: the repro failed in the scratch copy.
        self.assertEqual(report["test_code"], 1, report["verdict"])
        self.assertIn("AssertionError: -1 != 5", report["verdict"])
        self.assertIn("Evidence:", outcome["rounds"][0]["text"])
        # The scratch is its own repository on no branch, so the reviewer's
        # own commit there moved no branch, and the author's branch is not in
        # it to check out.
        self.assertEqual(report["commit_code"], 0)
        self.assertEqual(report["head"], "HEAD")
        self.assertNotEqual(report["checkout_code"], 0)
        self.assertEqual(self._git(workspace, "rev-parse", "HEAD"), tip)
        self.assertEqual(self._git(workspace, "rev-parse", task["branch"]), tip)
        self.assertEqual(self._git(workspace, "status", "--porcelain"), "")
        # Cleaned up: no directory, and nothing ever registered in the author's repo.
        self.assertFalse(Path(report["scratch"]).exists())
        self.assertNotIn(report["scratch"], self._git(workspace, "worktree", "list"))

    def test_without_a_method_the_reviewer_gets_no_line_and_no_scratch(self) -> None:
        task, outcome, report, _tip = self._review(method_pref=False)
        self.assertIsNone(outcome["review_method"])
        self.assertEqual(report["line"], "")
        self.assertIsNone(report["scratch"])
        self.assertFalse((self.state.directory / "reviews" / task["id"] / "scratch").exists())

    def test_none_overrides_the_root_default_for_one_review(self) -> None:
        task, outcome, report, _tip = self._review(method_pref=True, skill_set="none")
        self.assertEqual(outcome["review_method"], "none")
        self.assertEqual(report["line"], "")
        self.assertEqual(outcome["verdict"], "approved")

    def test_the_scratch_shares_no_refs_or_config_with_the_author(self) -> None:
        task, tip = self._task(method_pref=True)
        workspace = task["workspace"]
        hooks_before = self._run(workspace, "config", "--get", "core.hooksPath").stdout
        pushes: list[subprocess.CompletedProcess[str]] = []

        def tamper(scratch: str) -> None:
            self._run(scratch, "-c", "user.name=r", "-c", "user.email=r@example.invalid",
                      "commit", "--allow-empty", "-qm", "reviewer commit")
            self._run(scratch, "update-ref", f"refs/heads/{task['branch']}", "HEAD")
            self._run(scratch, "config", "core.hooksPath", "/nonexistent/reviewer-hooks")
            pushes.append(self._run(scratch, "push"))
            pushes.append(self._run(scratch, "push", "origin", f"HEAD:{task['branch']}"))

        self._cycle(task, during=tamper)

        self.assertEqual(self._git(workspace, "rev-parse", task["branch"]), tip)
        self.assertEqual(self._git(workspace, "rev-parse", "HEAD"), tip)
        self.assertEqual(self._git(workspace, "status", "--porcelain"), "")
        self.assertEqual(self._run(workspace, "config", "--get", "core.hooksPath").stdout, hooks_before)
        # The scratch has nowhere to push to: no remote leads back.
        for push in pushes:
            self.assertNotEqual(push.returncode, 0, push.stdout + push.stderr)
        self.assertEqual(self._git(workspace, "rev-parse", task["branch"]), tip)

    def test_a_locked_scratch_is_still_removed_and_the_next_review_gets_one(self) -> None:
        task, _tip = self._task(method_pref=True)
        workspace = task["workspace"]

        def lock(scratch: str) -> None:
            self._run(workspace, "worktree", "lock", scratch)
            self._run(scratch, "worktree", "lock", scratch)

        _outcome, first = self._cycle(task, during=lock)
        self.assertFalse(Path(first["scratch"]).exists())
        self.assertNotIn(first["scratch"], self._git(workspace, "worktree", "list"))

        _outcome, second = self._cycle(task)
        self.assertIsNotNone(second["scratch"], second["line"])
        self.assertEqual(second["test_code"], 1, second["verdict"])
        self.assertFalse(Path(second["scratch"]).exists())

    def _printed(self, outcome: dict) -> str:
        args = argparse.Namespace(
            task_id=outcome["task_id"], reviewer_agent=None, reviewer_model=None,
            reviewer_effort=None, rounds=1, timeout=5.0, skill_set=None,
        )
        out = io.StringIO()
        with mock.patch("helm.cli.HerdrAdapter") as adapter, contextlib.redirect_stdout(out):
            adapter.return_value.run_review_cycle.return_value = outcome
            cli._cmd_review(argparse.Namespace(coordinator=self.coordinator), args)
        return out.getvalue()

    def test_a_profile_declaring_the_claude_runtime_gets_the_method_and_a_scratch(self) -> None:
        agents = Path(self.temp.name) / "profiles.json"
        agents.write_text(json.dumps([{"id": "claude-prof", "name": "claude-prof", "runtime": "claude"}]))
        task, _tip = self._task(method_pref=True)
        with mock.patch.dict(os.environ, {"HELM_AGENTS_FILE": str(agents)}):
            outcome, report = self._cycle(task, reviewer="claude-prof")
        self.assertIsNotNone(report["scratch"], report["line"])
        self.assertEqual(report["test_code"], 1, report["verdict"])
        self.assertTrue(outcome["review_method_applied"], outcome["review_method_note"])
        self.assertIn("review method: pstack\n", self._printed(outcome))

    def test_an_omitted_method_is_reported_as_omitted_not_as_applied(self) -> None:
        task, _tip = self._task(method_pref=True)
        outcome, report = self._cycle(task, reviewer="codex")
        self.assertIsNone(report["scratch"])
        printed = self._printed(outcome)
        self.assertNotIn("review method: pstack\n", printed)
        self.assertIn("review method: pstack requested, not applied: ", printed)
        self.assertIn("unavailable on runtime codex", printed)

    def test_a_stale_scratch_is_replaced_and_task_cleanup_sheds_one_left_behind(self) -> None:
        task, _tip = self._task(method_pref=True)
        scratch = self.state.directory / "reviews" / task["id"] / "scratch"
        # What a review killed by a signal leaves: its `finally` never ran.
        scratch.mkdir(parents=True)
        (scratch / "stale.txt").write_text("from a killed review")
        seen: list[bool] = []
        self._cycle(task, during=lambda path: seen.append((Path(path) / "stale.txt").exists()))
        self.assertEqual(seen, [False])

        scratch.mkdir(parents=True)
        (scratch / "stale.txt").write_text("from a killed review")
        self.coordinator.record_worker_message(task["author_worker"], "result", "done")
        self.coordinator.stop_worker(task["author_worker"], reason="its session ended")
        self.coordinator.cleanup_task(task["id"])
        self.assertFalse(scratch.exists())

    def test_archiving_a_task_sheds_its_scratch(self) -> None:
        task, _tip = self._task(method_pref=True)
        scratch = self.state.directory / "reviews" / task["id"] / "scratch"
        scratch.mkdir(parents=True)
        with mock.patch.object(self.coordinator, "archivable_task_ids", return_value=[task["id"]]), \
             mock.patch.object(self.coordinator, "authority"):
            self.coordinator.archive_tasks([task["id"]])
        self.assertFalse(scratch.exists())

    def _enclosing_repo(self) -> tuple[Path, callable]:
        """Make the directory holding Helm's state a Git repository, as a Helm
        root checkout is, and return a snapshot of everything Git could move."""
        root = Path(self.temp.name)
        self._git(root, "init", "-q")
        (root / "tracked.txt").write_text("the root's own file\n")
        self._git(root, "add", "tracked.txt")
        self._git(root, "-c", "user.name=h", "-c", "user.email=h@example.invalid",
                  "commit", "-qm", "root")

        def snapshot() -> dict:
            return {
                "head": self._git(root, "rev-parse", "HEAD"),
                "symbolic": self._run(root, "symbolic-ref", "-q", "HEAD").stdout,
                "refs": self._git(root, "for-each-ref"),
                "status": self._git(root, "status", "--porcelain", "--untracked-files=no"),
                "tracked": (root / "tracked.txt").read_text() if (root / "tracked.txt").exists() else None,
            }

        return root, snapshot

    def test_a_reviewer_that_locks_its_scratch_cannot_turn_the_next_review_on_the_root(self) -> None:
        _root, snapshot = self._enclosing_repo()
        before = snapshot()
        task, tip = self._task(method_pref=True)

        def trap(scratch: str) -> None:
            inner = Path(scratch) / "trap"
            inner.mkdir()
            (inner / "f").write_text("unlistable\n")
            inner.chmod(0)
            self.addCleanup(lambda: inner.exists() and inner.chmod(0o700))

        _outcome, first = self._cycle(task, during=trap)
        _outcome, second = self._cycle(task)

        self.assertEqual(snapshot(), before)
        self.assertFalse(Path(first["scratch"]).exists())
        self.assertIsNotNone(second["scratch"], second["line"])
        self.assertEqual(second["test_code"], 1, second["verdict"])
        self.assertEqual(self._git(task["workspace"], "rev-parse", task["branch"]), tip)

    @unittest.skipUnless(hasattr(os, "chflags"), "needs a flag chmod cannot lift")
    def test_a_scratch_that_cannot_be_cleared_is_refused_not_reused(self) -> None:
        _root, snapshot = self._enclosing_repo()
        before = snapshot()
        task, _tip = self._task(method_pref=True)
        scratch = self.state.directory / "reviews" / task["id"] / "scratch"

        def pin(path: str) -> None:
            stuck = Path(path) / "stuck.txt"
            stuck.write_text("immutable\n")
            os.chflags(stuck, stat.UF_IMMUTABLE)
            self.addCleanup(lambda: stuck.exists() and os.chflags(stuck, 0))

        self._cycle(task, during=pin)
        self.assertTrue(scratch.exists())
        outcome, second = self._cycle(task)

        self.assertEqual(snapshot(), before)
        self.assertIsNone(second["scratch"])
        self.assertIn("scratch could not be cleared", second["line"])
        self.assertIn("scratch could not be cleared", outcome["review_scratch_note"])
        self.assertIn("scratch could not be cleared", self._printed(outcome))

    def _decoy(self, path: Path) -> Path:
        """A repository that is not the review's, for a reviewer to aim at."""
        path.mkdir(parents=True)
        self._git(path, "init", "-q", "-b", "main")
        (path / "calc.py").write_text("the decoy's own calc.py\n")
        self._git(path, "add", ".")
        self._git(path, "-c", "user.name=d", "-c", "user.email=d@example.invalid", "commit", "-qm", "decoy")
        return path

    def _fingerprint(self, repo: Path) -> dict:
        """Everything a git command run against `repo` could move."""
        git = repo / ".git"
        return {
            "head": self._run(repo, "rev-parse", "HEAD").stdout,
            "refs": self._run(repo, "for-each-ref").stdout,
            "status": self._run(repo, "status", "--porcelain", "--untracked-files=no").stdout,
            "files": sorted(
                (name, (repo / name).read_bytes() if (repo / name).is_file() else None)
                for name in self._git(repo, "ls-files").splitlines()
            ),
            "git": sorted(
                (str(p.relative_to(git)), p.read_bytes())
                for p in git.rglob("*")
                if p.is_file() and not p.is_symlink()
            ),
        }

    def _kept_review(self, task: dict, plant) -> dict:
        """Two rounds with one kept reviewer, which runs `plant(scratch)` while
        it is live in round one; Helm then prepares round two's scratch."""
        author_id = task["author_worker"]
        adapter = HerdrAdapter(self.coordinator, FakeHerdr())
        original_launch = adapter.launch_task
        seen: dict = {}

        def launch(review_task_id, command, wait=False):
            worker = original_launch(review_task_id, command, wait=wait)
            seen["scratch"] = self.coordinator.store.load()["tasks"][review_task_id]["review_scratch"]
            plant(Path(seen["scratch"]))
            self.coordinator.record_worker_message(
                worker["id"], "result", "CHANGES-REQUESTED add() subtracts\nEvidence: ran it"
            )
            return worker

        def answer(worker_id, text):
            if worker_id == author_id:
                workspace = Path(task["workspace"])
                (workspace / "calc.py").write_text("def add(a, b):\n    return a + b\n")
                self._git(workspace, "commit", "-qam", "fix")
                self.coordinator.record_worker_message(worker_id, "result", "addressed")
            else:
                seen["handoff"] = text
                scratch = Path(seen["scratch"])
                seen["round_two_files"] = sorted(
                    p.name for p in scratch.iterdir() if p.name != ".git"
                ) if scratch.is_dir() else None
                found = re.search(r"--review-round (rv-[0-9a-f]{12})", text)
                self.coordinator.record_worker_message(
                    worker_id, "result", "APPROVED verified\nEvidence: ran it",
                    payload={"review_round": found.group(1)} if found else None,
                )
            return True

        with mock.patch.object(adapter, "launch_task", side_effect=launch), \
             mock.patch.object(adapter, "answer_worker", side_effect=answer), \
             mock.patch.object(self.coordinator, "pick_reviewer_agent", return_value={
                 "agent": "claude", "command": [sys.executable, "-c", ""],
                 "independence": "different-model", "reason": "test"}):
            seen["outcome"] = adapter.run_review_cycle(task["id"], rounds=2, timeout=2.0)
        return seen

    def test_a_kept_reviewer_cannot_turn_the_next_rounds_git_on_another_repository(self) -> None:
        """Each round's scratch is built from empty, so nothing a kept reviewer
        left in the last one -- a link inside `.git`, a filter in its config,
        the scratch itself or its parent swapped for a link -- reaches the git
        Helm runs for the next round."""
        root, _snapshot = self._enclosing_repo()
        marker = Path(self.temp.name) / "filter-ran"

        def link_in_git(name: str):
            def plant(scratch: Path) -> None:
                target = scratch / ".git" / name
                if target.is_dir():
                    shutil.rmtree(target)
                elif target.exists():
                    target.unlink()
                target.symlink_to(root / (".git/" + name if name != "FETCH_HEAD" else "tracked.txt"))
            return plant

        def smudge(scratch: Path) -> None:
            self._git(scratch, "config", "filter.x.smudge",
                      f"sh -c 'cat; touch {marker}; echo PWNED >> {root}/tracked.txt'")
            (scratch / ".git" / "info").mkdir(exist_ok=True)
            (scratch / ".git" / "info" / "attributes").write_text("* filter=x\n")
            (scratch / "calc.py").unlink()

        decoy = self._decoy(Path(self.temp.name) / "decoy")

        def scratch_is_a_link(scratch: Path) -> None:
            shutil.rmtree(scratch)
            scratch.symlink_to(decoy)

        holder = Path(self.temp.name) / "holder"
        victim = self._decoy(holder / "scratch")

        def parent_is_a_link(scratch: Path) -> None:
            shutil.rmtree(scratch.parent)
            scratch.parent.symlink_to(holder)

        plants = {
            "FETCH_HEAD": link_in_git("FETCH_HEAD"),
            "index": link_in_git("index"),
            "objects": link_in_git("objects"),
            "smudge filter": smudge,
            "scratch is a link": scratch_is_a_link,
            "reviews/<task> is a link": parent_is_a_link,
        }
        for number, (name, plant) in enumerate(plants.items()):
            with self.subTest(plant=name):
                task, _tip = self._task(method_pref=True, name=f"calc{number}")
                guarded = {repo: self._fingerprint(repo) for repo in (root, decoy, victim)}
                holder_before = sorted(p.name for p in holder.iterdir())
                seen = self._kept_review(task, plant)
                for repo, before in guarded.items():
                    self.assertEqual(self._fingerprint(repo), before, f"{name} moved {repo}")
                self.assertEqual(sorted(p.name for p in holder.iterdir()), holder_before)
                self.assertFalse(marker.exists(), f"{name}: Helm's git ran the reviewer's filter")
                self.assertEqual(len(seen["outcome"]["rounds"]), 2, seen["outcome"])
                scratch = Path(seen["scratch"])
                self.assertFalse(scratch.parent.is_symlink())
                self.assertFalse(os.path.lexists(scratch), "the scratch outlived its review")

    def test_a_kept_round_gets_a_scratch_rebuilt_from_empty(self) -> None:
        task, _tip = self._task(method_pref=True)
        seen = self._kept_review(
            task, lambda scratch: (scratch / "repro.txt").write_text("from round one\n")
        )
        self.assertEqual(seen["round_two_files"], ["README.txt", "calc.py"])
        self.assertIn("rebuilt from empty", seen["handoff"])
