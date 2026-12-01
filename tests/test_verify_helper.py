"""The verify-helm helper drives the real CLI and refuses anything but its own sandbox."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.support import REPO_ROOT

HELPER = REPO_ROOT / "tools" / "verify" / "helm_verify.py"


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


if __name__ == "__main__":
    unittest.main()
