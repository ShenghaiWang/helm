"""The Orca presentation client, and how a session picks its presentation host.

These tests drive `OrcaClient` against a fake `orca` executable that keeps its
terminals in a JSON file, so no real Orca terminal is ever touched.
"""
from __future__ import annotations

import json
import os
import shutil
import stat
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

from helm.herdr import (
    HcHerdrClient,
    HerdrAdapter,
    HerdrNotFound,
    HerdrUnavailable,
    SubprocessHerdrClient,
    default_client,
)
from helm.orca import OrcaClient

from tests.support import FakeHerdr, HelmTestCase

FAKE_ORCA = textwrap.dedent(
    """\
    #!{python}
    import json, os, shlex, sys
    from pathlib import Path
    db = os.environ["FAKE_ORCA_DB"]
    state = json.load(open(db)) if os.path.exists(db) else {{"terminals": {{}}, "calls": [], "n": 0}}
    args = sys.argv[1:]
    state["calls"].append(args)
    def save():
        json.dump(state, open(db, "w"))
    def reply(result):
        save(); print(json.dumps({{"id": "r", "ok": True, "result": result}})); sys.exit(0)
    def fail(code):
        save(); print(json.dumps({{"id": "r", "ok": False, "error": {{"code": code, "message": code}}}})); sys.exit(1)
    if args[-1:] != ["--json"]:
        fail("usage_no_json")
    args = args[:-1]
    def opt(name):
        return args[args.index(name) + 1] if name in args else None
    def new_terminal(worktree, title, command, tab=None):
        state["n"] += 1
        n = state["n"]
        handle, tab = "term_%d" % n, tab or "tab_%d" % n
        state["terminals"][handle] = {{"incarnation": "inc_%d" % n, "worktree": worktree, "tab": tab,
                                      "title": title, "command": command, "sent": [], "closed": False}}
        return {{"terminal": {{"handle": handle, "incarnationId": "inc_%d" % n, "tabId": tab,
                               "worktreeId": worktree}}}}
    def find(handle):
        t = state["terminals"].get(handle)
        if t is None:
            fail("terminal_handle_stale")
        return t
    cmd = tuple(args[:2])
    if args[:1] == ["status"]:
        reply({{"runtime": {{"reachable": os.environ.get("FAKE_ORCA_DOWN") != "1", "appVersion": "9.9"}}}})
    if cmd == ("terminal", "create"):
        reply(new_terminal(opt("--worktree"), opt("--title"), opt("--command")))
    if cmd == ("terminal", "split"):
        parent = find(opt("--terminal"))
        reply(new_terminal(parent["worktree"], None, opt("--command"), parent["tab"]))
    if cmd == ("terminal", "show"):
        handle = opt("--terminal"); t = find(handle)
        reply({{"terminal": {{"handle": handle, "incarnationId": t["incarnation"], "orphaned": t["closed"],
                              "connected": not t["closed"], "worktreeId": t["worktree"]}}}})
    if cmd == ("terminal", "send"):
        t = find(opt("--terminal"))
        if t["closed"]:
            fail("terminal_not_writable")
        text = opt("--text"); enter = "--enter" in args
        t["sent"].append(text + ("<enter>" if enter else ""))
        parts = shlex.split(text) if enter else []
        if "--config" in parts:
            config = json.loads(Path(parts[parts.index("--config") + 1]).read_text())
            Path(config["log"]).write_text("[helm] worker started\\n")
        reply({{"send": {{}}}})
    if cmd in (("terminal", "rename"), ("terminal", "set-pane-title")):
        find(opt("--terminal"))["title"] = opt("--title"); reply({{}})
    if cmd == ("terminal", "close"):
        t = find(opt("--terminal")); t["closed"] = True; reply({{"close": {{}}}})
    fail("unknown_command")
    """
)


class FakeOrcaMixin:
    def install_fake_orca(self, base: Path) -> str:
        self.db = base / "orca.json"
        exe = base / "orca"
        exe.write_text(FAKE_ORCA.format(python=sys.executable))
        exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
        return str(exe)

    def orca_state(self) -> dict:
        return json.loads(self.db.read_text()) if self.db.exists() else {"terminals": {}, "calls": []}

    def calls(self) -> list[list[str]]:
        return self.orca_state()["calls"]

    def add_user_terminal(self, handle: str = "term_user") -> None:
        """A terminal the user opened in Orca: Helm never started it."""
        state = self.orca_state()
        state.setdefault("n", 0)
        state["terminals"][handle] = {"incarnation": "inc_user", "worktree": "w", "tab": "t",
                                      "title": "mine", "command": None, "sent": [], "closed": False}
        self.db.write_text(json.dumps(state))


class OrcaClientTests(FakeOrcaMixin, unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name)
        exe = self.install_fake_orca(base)
        env = mock.patch.dict(os.environ, {
            "FAKE_ORCA_DB": str(self.db), "HELM_PRESENTATION": "orca", "HELM_ORCA_WORKTREE": "",
            "ORCA_WORKTREE_ID": "repo::/work/space", "ORCA_TERMINAL_HANDLE": "term_caller",
            "FAKE_ORCA_DOWN": "",
        })
        env.start()
        self.addCleanup(env.stop)
        (base / "state").mkdir()
        self.client = OrcaClient(exe, state_dir=base / "state")

    def terminal(self, handle: str) -> dict:
        return self.orca_state()["terminals"][handle]

    def ledger_tab(self, handle: str) -> str:
        ledger = json.loads((self.client.state_dir / "orca-terminals.json").read_text())
        return ledger["panes"][handle]["tab"]

    def test_layout_maps_onto_orca_terminals_in_the_callers_workspace(self) -> None:
        space = self.client.workspace_create("🟦 media", cwd="/tmp/a b")["result"]
        workspace_id = space["workspace"]["workspace_id"]
        overview = space["root_pane"]["pane_id"]
        tab = self.client.tab_create(workspace_id, "ticket A", "/tmp")["result"]
        worker = tab["root_pane"]["pane_id"]
        split = self.client.pane_split(worker, "right", "/tmp")["result"]["pane"]["pane_id"]

        self.assertEqual(len({overview, worker, split}), 3)
        for handle in (overview, worker, split):
            self.assertEqual(self.terminal(handle)["worktree"], "id:repo::/work/space")
        # Each terminal starts in Helm's own directory, quoted for the shell.
        self.assertEqual(self.terminal(overview)["command"], "cd '/tmp/a b'")
        self.assertEqual(self.terminal(worker)["title"], "ticket A")
        self.assertEqual(self.terminal(split)["tab"], self.terminal(worker)["tab"])

    def test_no_call_can_take_focus_or_reach_beyond_one_terminal(self) -> None:
        space = self.client.workspace_create("w")["result"]
        pane = space["root_pane"]["pane_id"]
        self.client.pane_run(pane, "echo hi")
        self.client.workspace_close(space["workspace"]["workspace_id"])
        for call in self.calls():
            self.assertFalse({"--focus", "--activate", "--run-hooks", "--all"} & set(call), call)
            self.assertNotIn(call[:2], (["terminal", "switch"], ["terminal", "focus"]))
            self.assertNotEqual(call[:1], ["open"])
        before = len(self.calls())
        for refused in (["terminal", "switch", "--terminal", pane], ["open"],
                        ["terminal", "create", "--focus"], ["terminal", "close", "--worktree", "x", "--all"],
                        ["repo", "add", "/x"], ["agent", "launch"]):
            with self.assertRaises(HerdrUnavailable):
                self.client._run(refused)
        self.assertEqual(len(self.calls()), before)

    def test_typed_text_is_submitted_by_the_enter_that_follows_it(self) -> None:
        pane = self.client.workspace_create("w")["result"]["root_pane"]["pane_id"]
        self.client.pane_send_text(pane, "line one\nline two")
        self.client.pane_send_keys(pane, "Enter")
        self.client.pane_send_keys(pane, "Escape")
        self.client.pane_send_keys(pane, "C-c")
        self.assertEqual(self.terminal(pane)["sent"], ["line one\nline two<enter>", "\x1b", "\x03"])

    def test_a_terminal_helm_did_not_start_is_never_touched(self) -> None:
        self.add_user_terminal("term_user")
        before = len(self.calls())
        for act in (lambda: self.client.pane_run("term_user", "rm -rf ~"),
                    lambda: self.client.pane_close("term_user"),
                    lambda: self.client.pane_status("term_user"),
                    lambda: self.client.tab_close("tab_user"),
                    lambda: self.client.workspace_close("ow-user")):
            with self.assertRaises(HerdrUnavailable) as caught:
                act()
            # Refused as not Helm's, never reported as gone.
            self.assertNotIsInstance(caught.exception, HerdrNotFound)
        self.assertEqual(len(self.calls()), before)
        self.assertEqual(self.terminal("term_user")["sent"], [])
        self.assertFalse(self.terminal("term_user")["closed"])

    def test_a_closed_or_replaced_terminal_reads_as_gone(self) -> None:
        pane = self.client.workspace_create("w")["result"]["root_pane"]["pane_id"]
        self.assertTrue(self.client.pane_status(pane)["result"]["pane"]["alive"])
        state = self.orca_state()
        state["terminals"][pane]["closed"] = True
        self.db.write_text(json.dumps(state))
        self.assertFalse(self.client.pane_status(pane)["result"]["pane"]["alive"])
        with self.assertRaises(HerdrNotFound):
            self.client.pane_run(pane, "echo late")
        # An exited terminal is over: its tab is not renamed as if it were live.
        before = len(self.calls())
        with self.assertRaises(HerdrNotFound):
            self.client.tab_rename(self.ledger_tab(pane), "renamed")
        self.assertEqual(len(self.calls()), before)

        other = self.client.workspace_create("w2")["result"]["root_pane"]["pane_id"]
        state = self.orca_state()
        state["terminals"][other]["incarnation"] = "someone-else"
        self.db.write_text(json.dumps(state))
        with self.assertRaises(HerdrNotFound):
            self.client.pane_run(other, "echo hi")
        self.assertEqual(self.terminal(other)["sent"], [])

        gone = self.client.workspace_create("w3")["result"]["root_pane"]["pane_id"]
        state = self.orca_state()
        del state["terminals"][gone]
        self.db.write_text(json.dumps(state))
        with self.assertRaises(HerdrNotFound):
            self.client.pane_status(gone)

    def test_closing_a_workspace_closes_only_its_own_terminals(self) -> None:
        self.add_user_terminal("term_user")
        first = self.client.workspace_create("a")["result"]
        second = self.client.workspace_create("b")["result"]
        self.client.workspace_close(first["workspace"]["workspace_id"])
        self.assertTrue(self.terminal(first["root_pane"]["pane_id"])["closed"])
        self.assertFalse(self.terminal(second["root_pane"]["pane_id"])["closed"])
        self.assertFalse(self.terminal("term_user")["closed"])
        with self.assertRaises(HerdrNotFound):
            self.client.workspace_get(first["workspace"]["workspace_id"])

    def test_without_a_workspace_to_place_into_it_refuses(self) -> None:
        with mock.patch.dict(os.environ, {"ORCA_WORKTREE_ID": "", "ORCA_TERMINAL_HANDLE": "",
                                          "HELM_ORCA_WORKTREE": ""}):
            client = OrcaClient(self.client.executable, state_dir=self.client.state_dir)
            with self.assertRaises(HerdrUnavailable):
                client.workspace_create("w")
        self.assertFalse(any(c[:2] == ["terminal", "create"] for c in self.calls()))


class PresentationChoiceTests(FakeOrcaMixin, unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name)
        self.exe = self.install_fake_orca(base)
        env = mock.patch.dict(os.environ, {
            "FAKE_ORCA_DB": str(self.db), "HELM_ORCA_BIN": self.exe, "FAKE_ORCA_DOWN": "",
            "HELM_PRESENTATION": "", "HERDR_ENV": "0", "HELM_HC": "", "HC_TERMINAL_ID": "",
            "ORCA_TERMINAL_HANDLE": "", "ORCA_WORKTREE_ID": "",
        })
        env.start()
        self.addCleanup(env.stop)

    def choose(self, **env: str) -> object:
        with mock.patch.dict(os.environ, env), \
                mock.patch("helm.herdr.shutil.which", return_value="/bin/fake"):
            return default_client()

    def test_inside_orca_picks_orca(self) -> None:
        self.assertIsInstance(self.choose(ORCA_TERMINAL_HANDLE="term_1"), OrcaClient)

    def test_installed_but_not_inside_is_never_enough(self) -> None:
        client = self.choose()
        self.assertNotIsInstance(client, OrcaClient)
        self.assertFalse(client.available())
        self.assertFalse(any(c[:1] == ["status"] for c in self.calls()))

    def test_herdr_wins_over_orca_when_inside_both(self) -> None:
        client = self.choose(HERDR_ENV="1", ORCA_TERMINAL_HANDLE="term_1")
        self.assertIsInstance(client, SubprocessHerdrClient)

    def test_orca_wins_over_an_hc_opt_in(self) -> None:
        self.assertIsInstance(self.choose(HELM_HC="1", ORCA_TERMINAL_HANDLE="term_1"), OrcaClient)
        self.assertIsInstance(self.choose(HELM_HC="1"), HcHerdrClient)

    def test_an_explicit_choice_wins(self) -> None:
        self.assertIsInstance(self.choose(HELM_PRESENTATION="orca"), OrcaClient)
        self.assertIsInstance(
            self.choose(HELM_PRESENTATION="hc", HERDR_ENV="1", ORCA_TERMINAL_HANDLE="t"), HcHerdrClient
        )
        herdr = self.choose(HELM_PRESENTATION="herdr", HERDR_ENV="1", ORCA_TERMINAL_HANDLE="t")
        self.assertIsInstance(herdr, SubprocessHerdrClient)
        for env in ({"HERDR_ENV": "1"}, {"ORCA_TERMINAL_HANDLE": "t"}, {"HELM_HC": "1"}):
            client = self.choose(HELM_PRESENTATION="process", **env)
            self.assertFalse(client.available(), env)

    def test_an_explicit_choice_ignores_case_and_spaces(self) -> None:
        for value in ("ORCA", " Orca "):
            self.assertIsInstance(self.choose(HELM_PRESENTATION=value), OrcaClient, value)

    def test_an_unreachable_orca_falls_back(self) -> None:
        client = self.choose(ORCA_TERMINAL_HANDLE="term_1", FAKE_ORCA_DOWN="1")
        self.assertNotIsInstance(client, OrcaClient)
        self.assertFalse(client.available())
        self.assertFalse(any(c[:1] == ["open"] for c in self.calls()))


class OrcaAdapterTests(FakeOrcaMixin, HelmTestCase):
    def setUp(self) -> None:
        super().setUp()
        exe = self.install_fake_orca(Path(self.temp.name))
        env = mock.patch.dict(os.environ, {
            "FAKE_ORCA_DB": str(self.db), "HELM_PRESENTATION": "orca", "FAKE_ORCA_DOWN": "",
            "ORCA_WORKTREE_ID": "repo::/work/space", "ORCA_TERMINAL_HANDLE": "term_caller",
            "HELM_ORCA_WORKTREE": "",
        })
        env.start()
        self.addCleanup(env.stop)
        self.exe = exe

    def adapter(self) -> HerdrAdapter:
        return HerdrAdapter(self.coordinator, OrcaClient(self.exe))

    def test_a_worker_launched_through_orca_records_its_host(self) -> None:
        root = self.repo("orca-launch")
        project = self.coordinator.register_project("Orca", str(root), project_id="orca")
        task = self.coordinator.create_task(project["id"], "present in orca")
        worker = self.adapter().launch_task(task["id"], [sys.executable, "-c", ""], wait=False)

        self.assertEqual(worker["execution"], "herdr")
        self.assertEqual(worker["presentation"], "orca")
        config = json.loads(Path(worker["config_file"]).read_text(encoding="utf-8"))
        env = config["worker_env"]
        self.assertEqual(env["HELM_PRESENTATION"], "orca")
        self.assertEqual(env["HELM_ORCA_BIN"], self.exe)
        self.assertEqual(env["HELM_ORCA_WORKTREE"], "id:repo::/work/space")
        self.assertNotIn("HERDR_ENV", env)
        layout = self.coordinator.store.load()["integrations"]["herdr"]["workers"][worker["id"]]
        self.assertEqual(layout["presentation"], "orca")
        terminal = self.orca_state()["terminals"][layout["pane_id"]]
        self.assertTrue(any("--config" in sent for sent in terminal["sent"]))
        self.assertTrue((self.coordinator.store.directory / "orca-terminals.json").exists())

    def test_an_unreachable_orca_launches_through_the_process_launcher(self) -> None:
        root = self.repo("orca-down")
        project = self.coordinator.register_project("Down", str(root), project_id="down")
        task = self.coordinator.create_task(project["id"], "fall back")
        with mock.patch.dict(os.environ, {"FAKE_ORCA_DOWN": "1"}):
            worker = self.adapter().launch_task(task["id"], [sys.executable, "-c", ""], wait=False)
        self.assertEqual(worker["execution"], "process")
        self.assertFalse(any(c[:2] == ["terminal", "create"] for c in self.calls()))

    def test_a_record_from_another_host_is_never_read_as_gone(self) -> None:
        root = self.repo("cross-host")
        project = self.coordinator.register_project("Cross", str(root), project_id="cross")
        task = self.coordinator.create_task(project["id"], "launched in herdr")
        herdr = FakeHerdr()
        worker = HerdrAdapter(self.coordinator, herdr).launch_task(
            task["id"], [sys.executable, "-c", ""], wait=False
        )
        orca_adapter = self.adapter()
        self.assertIsNone(orca_adapter._provider_worker_alive({**worker, "pid": None}))
        self.assertFalse(any(c[:1] == ["terminal"] for c in self.calls()))

        # A project's space lives in one host: Orca does not open a second
        # one beside Herdr's, it falls back to the process launcher.
        same = self.coordinator.create_task(project["id"], "same project, other host")
        fallback = orca_adapter.launch_task(same["id"], [sys.executable, "-c", ""], wait=False)
        self.assertEqual(fallback["execution"], "process")

        # And the other way round: an Orca worker is not Herdr's to judge.
        other_root = self.repo("cross-host-orca")
        other_project = self.coordinator.register_project("Other", str(other_root), project_id="other")
        other = self.coordinator.create_task(other_project["id"], "launched in orca")
        orca_worker = orca_adapter.launch_task(other["id"], [sys.executable, "-c", ""], wait=False)
        self.assertEqual(orca_worker["presentation"], "orca")
        herdr.missing.add(
            self.coordinator.store.load()["integrations"]["herdr"]["workers"][orca_worker["id"]]["pane_id"]
        )
        self.assertIsNone(
            HerdrAdapter(self.coordinator, herdr)._provider_worker_alive({**orca_worker, "pid": None})
        )

        # Stopping it from Herdr leaves its Orca pane and record for Orca to close.
        record = self.coordinator.store.load()["integrations"]["herdr"]["workers"][orca_worker["id"]]
        herdr.missing.add(record["tab_id"])
        stopped = HerdrAdapter(self.coordinator, herdr).stop_worker(orca_worker["id"], "test")
        self.assertFalse(stopped["tab_closed"])
        self.assertIn(orca_worker["id"], self.coordinator.store.load()["integrations"]["herdr"]["workers"])
        self.assertNotIn(record["tab_id"], herdr.closed_tabs)
        self.assertFalse(self.orca_state()["terminals"][record["pane_id"]]["closed"])


if __name__ == "__main__":
    unittest.main()
