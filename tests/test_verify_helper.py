"""The verify-helm helper drives the real CLI and refuses anything but its own sandbox."""

from __future__ import annotations

import importlib.util
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from tests.support import REPO_ROOT

HELPER = REPO_ROOT / "tools" / "verify" / "helm_verify.py"


def _env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if not k.startswith(("HELM_", "HERDR_", "GIT_"))}


def _run(*args: str, env: dict[str, str] | None = None, timeout: float = 300) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(HELPER), *args], text=True, capture_output=True,
                          env=env or _env(), timeout=timeout)


def _sandbox_pids(sandbox: str) -> list[str]:
    listing = subprocess.run(["ps", "-ax", "-o", "pid=,command="], text=True, capture_output=True).stdout
    return [line for line in listing.splitlines() if sandbox in line]


def _load_helper():
    spec = importlib.util.spec_from_file_location("helm_verify", HELPER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class VerifyHelperTests(unittest.TestCase):
    def test_guard_refuses_a_directory_without_the_sandbox_marker(self) -> None:
        helper = _load_helper()
        with tempfile.TemporaryDirectory() as plain:
            with self.assertRaisesRegex(SystemExit, "REFUSED"):
                helper.guard(Path(plain))

    def test_guard_refuses_a_sandbox_overlapping_a_real_checkout(self) -> None:
        helper = _load_helper()
        with tempfile.TemporaryDirectory() as base:
            sandbox = Path(base).resolve()
            (sandbox / helper.MARKER).write_text("x", encoding="utf-8")
            with mock.patch.object(helper, "protected_roots", return_value={sandbox}):
                with self.assertRaisesRegex(SystemExit, "overlaps the real Helm checkout"):
                    helper.guard(sandbox)

    def test_doctor_and_isolation_flows_pass_from_a_fresh_sandbox(self) -> None:
        proc = subprocess.run(
            [sys.executable, str(HELPER), "all", "doctor", "isolation"],
            text=True, capture_output=True, timeout=300,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("SUMMARY 2/2 flows passed", proc.stdout)
        evidence = Path(proc.stdout.split("EVIDENCE=")[1].split()[0])
        self.addCleanup(subprocess.run, ["rm", "-rf", str(evidence)])
        self.assertIn("$ helm doctor", (evidence / "transcript.log").read_text(encoding="utf-8"))

    def _new(self) -> Path:
        proc = _run("new")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        sandbox = Path(proc.stdout.strip().removeprefix("SANDBOX="))
        self.addCleanup(lambda: sandbox.exists() and _run("teardown", str(sandbox)))
        return sandbox

    def test_every_flow_passes_alone_in_a_fresh_sandbox(self) -> None:
        names = _run("flows").stdout.split()
        self.assertIn("small", names)
        for name in names:
            with self.subTest(flow=name):
                sandbox = self._new()
                proc = _run("flow", str(sandbox), name)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertIn(f"FLOW {name} PASS", proc.stdout)
                if name == "gates":
                    self.assertRegex(proc.stdout, r"(KNOWN|PASS) gates: worker stop ends the lead's agent process")
                _run("teardown", str(sandbox))

    def test_an_inherited_git_dir_reaches_no_repository_outside_the_sandbox(self) -> None:
        with tempfile.TemporaryDirectory() as base:
            decoy = Path(base) / "decoy"
            plain = _env()
            subprocess.run(["git", "init", "-q", "-b", "main", str(decoy)], check=True, env=plain)
            (decoy / "real.txt").write_text("real\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(decoy), "add", "real.txt"], check=True, env=plain)
            subprocess.run(["git", "-C", str(decoy), "-c", "user.name=a", "-c", "user.email=a@b.c",
                            "commit", "-qm", "decoy"], check=True, env=plain)
            before = subprocess.run(["git", "-C", str(decoy), "log", "--all", "--format=%H"],
                                    text=True, capture_output=True, env=plain).stdout
            git_vars = {"GIT_DIR": str(decoy / ".git"), "GIT_WORK_TREE": str(decoy),
                        "GIT_INDEX_FILE": str(decoy / ".git" / "index"),
                        "GIT_CONFIG_GLOBAL": str(decoy / "gitconfig")}
            proc = _run("all", "doctor", "small", env={**_env(), **git_vars})
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            after = subprocess.run(["git", "-C", str(decoy), "log", "--all", "--format=%H"],
                                   text=True, capture_output=True, env=plain).stdout
            self.assertEqual(after, before)
            self.assertEqual(subprocess.run(["git", "-C", str(decoy), "status", "--short"], text=True,
                                            capture_output=True, env=plain).stdout, "")
            self.assertFalse((decoy / "gitconfig").exists())
            self.assertFalse((decoy / ".git" / "worktrees").exists())

    def test_teardown_refuses_an_evidence_directory_it_did_not_write(self) -> None:
        with tempfile.TemporaryDirectory() as base:
            precious = Path(base) / "precious"
            (precious / "sub").mkdir(parents=True)
            (precious / "sub" / "data.txt").write_text("keep me\n", encoding="utf-8")
            sandbox = self._new()
            proc = _run("teardown", str(sandbox), str(precious))
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("REFUSED", proc.stderr)
            self.assertEqual((precious / "sub" / "data.txt").read_text(encoding="utf-8"), "keep me\n")
            self.assertTrue(sandbox.is_dir())

            inside = sandbox / "evidence-inside"
            proc = _run("teardown", str(sandbox), str(inside))
            self.assertIn("REFUSED", proc.stderr)
            self.assertFalse(inside.exists())

            fresh = Path(base) / "fresh"
            proc = _run("teardown", str(sandbox), str(fresh))
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertTrue((fresh / ".helm-verify-evidence").is_file())
            self.assertFalse(sandbox.exists())

            again = self._new()
            proc = _run("teardown", str(again), str(fresh))
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("transcript.log", os.listdir(fresh))

    def test_a_refused_sandbox_parent_gets_nothing_created_in_it(self) -> None:
        helper = _load_helper()
        with tempfile.TemporaryDirectory() as base:
            checkout = Path(base).resolve() / "checkout"
            (checkout / "state").mkdir(parents=True)
            link = Path(base) / "link"
            link.symlink_to(checkout / "state")
            with mock.patch.object(helper, "protected_roots", return_value={checkout}):
                for parent in (checkout / "state", link, None):
                    with self.subTest(parent=parent), \
                            mock.patch.object(helper.tempfile, "tempdir", str(checkout / "state")):
                        with self.assertRaisesRegex(SystemExit, "REFUSED"):
                            helper.make_sandbox(str(parent) if parent else None)
                        self.assertEqual(os.listdir(checkout / "state"), [])
                sandbox = helper.make_sandbox(base)
                self.addCleanup(subprocess.run, ["rm", "-rf", str(sandbox)])
                with self.assertRaisesRegex(SystemExit, "REFUSED"):
                    helper.evidence_target(helper.Sandbox(sandbox), checkout / "state" / "evidence")
                self.assertEqual(os.listdir(checkout / "state"), [])

    def test_guard_refuses_a_forged_marker_or_a_symlinked_root(self) -> None:
        helper = _load_helper()
        with tempfile.TemporaryDirectory() as base:
            forged = Path(base).resolve() / "forged"
            forged.mkdir()
            (forged / helper.MARKER).write_text("x\n", encoding="utf-8")
            with self.assertRaisesRegex(SystemExit, "REFUSED.*does not name"):
                helper.guard(forged)
            (forged / helper.MARKER).write_text(f"{forged}\n", encoding="utf-8")
            (forged / "root").symlink_to(base)
            with self.assertRaisesRegex(SystemExit, "REFUSED.*symlink"):
                helper.guard(forged)

    def test_a_signal_mid_run_ends_every_sandbox_process_and_removes_the_sandbox(self) -> None:
        for sig in (signal.SIGTERM, signal.SIGINT):
            with self.subTest(signal=sig.name):
                child = subprocess.Popen([sys.executable, str(HELPER), "all", "gates"], text=True,
                                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=_env())
                first = child.stdout.readline()
                match = re.match(r"SANDBOX=(\S+)", first)
                if not match:
                    child.kill()
                    self.fail(f"SANDBOX= was not the first line: {first!r}")
                sandbox = match.group(1)
                deadline = time.monotonic() + 120
                while not any("fake-agent" in line and " idle" in line for line in _sandbox_pids(sandbox)):
                    self.assertLess(time.monotonic(), deadline, "the idle fake lead never started")
                    time.sleep(0.2)
                child.send_signal(sig)
                output = first + child.communicate(timeout=120)[0]
                self.assertEqual(child.returncode, 128 + sig, output)
                self.assertIn("EVIDENCE=", output)
                self.assertFalse(Path(sandbox).exists(), output)
                self.assertEqual(_sandbox_pids(sandbox), [])
                evidence = Path(output.split("EVIDENCE=")[1].split()[0])
                self.addCleanup(subprocess.run, ["rm", "-rf", str(evidence)])


if __name__ == "__main__":
    unittest.main()
