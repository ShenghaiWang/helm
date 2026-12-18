"""The Orca presentation client, and how a session picks its presentation host.

These tests drive `OrcaClient` against a fake `orca` executable that keeps its
terminals in a JSON file, so no real Orca terminal is ever touched.
"""
from __future__ import annotations

import dataclasses
import json
import os
import shutil
import stat
import subprocess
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
from helm import cli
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
                                      "title": title, "command": command, "sent": [], "closed": False,
                                      "keep_open": "--keep-open" in args}}
        return handle
    # Reply shapes copied from Orca 1.4.311: `create` names the terminal with
    # its incarnation; `split` names only the handle, tab and leaf.
    def created(handle):
        t = state["terminals"][handle]
        terminal = {{"handle": handle, "incarnationId": t["incarnation"], "tabId": t["tab"],
                     "paneKey": t["tab"] + ":leaf", "worktreeId": t["worktree"], "title": t["title"],
                     "surface": "visible"}}
        if os.environ.get("FAKE_ORCA_DROP_INCARNATION") == "1":
            del terminal["incarnationId"]
        return {{"terminal": terminal}}
    def find(handle):
        t = state["terminals"].get(handle)
        if t is None:
            fail("terminal_handle_stale")
        return t
    def git_worktrees(path):
        import subprocess
        porcelain = subprocess.run(["git", "-C", path, "worktree", "list", "--porcelain"],
                                   capture_output=True, text=True).stdout
        return [line[9:] for line in porcelain.splitlines() if line.startswith("worktree ")]
    cmd = tuple(args[:2])
    if args[:1] == ["status"]:
        reply({{"runtime": {{"reachable": os.environ.get("FAKE_ORCA_DOWN") != "1", "appVersion": "9.9"}}}})
    if cmd == ("terminal", "create"):
        reply(created(new_terminal(opt("--worktree"), opt("--title"), opt("--command"))))
    if cmd == ("terminal", "split"):
        parent = find(opt("--terminal"))
        handle = new_terminal(parent["worktree"], parent["title"], opt("--command"), parent["tab"])
        reply({{"split": {{"handle": handle, "tabId": parent["tab"], "paneRuntimeId": -1, "leafId": "leaf_" + handle}}}})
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
    repos = state.setdefault("repos", {{}})
    if cmd == ("repo", "list"):
        reply({{"repos": list(repos.values())}})
    if cmd == ("repo", "show"):
        reply({{"repo": repos[opt("--repo")[3:]]}})
    if cmd == ("repo", "add"):
        path = opt("--path")
        for r in repos.values():
            if r["path"] == path:
                reply({{"repo": r}})
        rid = "repo_%d" % (len(repos) + 1)
        repos[rid] = {{"id": rid, "path": path, "kind": opt("--kind"), "hiddenAt": None,
                       "externalWorktreeVisibility": "hide"}}
        repos[rid]["cached"] = [path]
        reply({{"repo": repos[rid]}})
    if cmd in (("repo", "hide"), ("repo", "unhide")):
        r = repos[opt("--repo")[3:]]
        r["hiddenAt"] = 1 if cmd[1] == "hide" else None
        reply({{"repo": r}})
    if cmd == ("repo", "set"):
        r = repos[opt("--repo")[3:]]
        # As Orca 1.4.312: setting `show` again on an entry that already
        # shows makes it look at Git now; turning it on waits for its timer.
        if r.get("externalWorktreeVisibility") == "show":
            r["cached"] = git_worktrees(r["path"])
        r["externalWorktreeVisibility"] = opt("--external-worktree-visibility")
        reply({{"repo": r}})
    if cmd == ("worktree", "list"):
        # As Orca 1.4.311: a Git project lists the worktrees Git knows only
        # when its outside worktrees are shown; otherwise just its own row.
        r = repos[opt("--repo")[3:]]
        paths = [r["path"]]
        # Orca can answer from an earlier look for a few seconds.
        stale = int(os.environ.get("FAKE_ORCA_STALE_LISTS") or 0)
        state["lists"] = state.get("lists", 0) + 1
        if r["kind"] == "git" and r.get("externalWorktreeVisibility") == "show" and state["lists"] > stale:
            paths = git_worktrees(r["path"])
            if os.environ.get("FAKE_ORCA_CACHED_LISTS") == "1":
                # As Orca 1.4.312: listing answers from its last look, never prompts one.
                paths = r.get("cached") or [r["path"]]
        reply({{"worktrees": [{{"id": r["id"] + "::" + p, "path": p}} for p in paths]}})
    if cmd == ("worktree", "set"):
        cards = state.setdefault("cards", {{}})
        cards[opt("--worktree")] = {{"comment": opt("--comment"), "status": opt("--workspace-status"),
                                     "unread": "--unread" in args}}
        reply({{"worktree": {{}}}})
    if cmd == ("terminal", "wait"):
        t = find(opt("--terminal"))
        agent = t.get("agent", "working")
        if agent == "working":
            fail("timeout")
        reply({{"wait": {{"satisfied": agent == "idle",
                          "blockedReason": t.get("blocked_reason")}}}})
    if cmd == ("orchestration", "send"):
        t = find(opt("--to"))
        mail = state.setdefault("mail", [])
        mail.append({{"to": opt("--to"), "from": opt("--from"), "subject": opt("--subject"),
                      "body": opt("--body"), "type": opt("--type")}})
        warnings = []
        if t.get("agent") == "blocked":
            warnings.append({{"code": "recipient_delivery_held", "message": "held: needs a person"}})
        reply({{"message": {{"id": "msg_%d" % len(mail)}}, "warnings": warnings}})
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
        # Beside its ticket's terminal in Helm's grouping, but in an Orca tab
        # of its own, so it never halves the terminal it was opened from.
        self.assertEqual(self.ledger_tab(split), self.ledger_tab(worker))
        self.assertNotEqual(self.terminal(split)["tab"], self.terminal(worker)["tab"])
        self.assertEqual(self.terminal(split)["command"], "cd /tmp")

    def test_a_second_agents_terminal_is_recorded_and_driveable(self) -> None:
        tab = self.client.workspace_create("w")["result"]
        lead = tab["root_pane"]["pane_id"]
        split = self.client.pane_split(lead, "right", "/tmp/task")["result"]["pane"]["pane_id"]
        self.client.pane_run(split, "echo worker")
        self.assertEqual(self.terminal(split)["sent"], ["echo worker<enter>"])
        self.assertTrue(self.client.pane_status(split)["result"]["pane"]["alive"])
        self.client.tab_close(self.ledger_tab(lead))
        self.assertTrue(self.terminal(split)["closed"])

    def test_terminals_helm_opens_outlive_whoever_asked_for_them(self) -> None:
        space = self.client.workspace_create("w")["result"]
        split = self.client.pane_split(space["root_pane"]["pane_id"], "down", "/tmp")["result"]["pane"]["pane_id"]
        for handle in (space["root_pane"]["pane_id"], split):
            self.assertTrue(self.terminal(handle)["keep_open"], handle)

    def test_a_terminal_whose_reply_cannot_be_recorded_is_closed_not_orphaned(self) -> None:
        space = self.client.workspace_create("w")["result"]
        lead = space["root_pane"]["pane_id"]
        with mock.patch.dict(os.environ, {"FAKE_ORCA_DROP_INCARNATION": "1"}):
            with self.assertRaises(HerdrUnavailable):
                self.client.pane_split(lead, "right", "/tmp")
        open_terminals = [h for h, t in self.orca_state()["terminals"].items() if not t["closed"]]
        self.assertEqual(open_terminals, [lead])
        touched = {c[1] for c in self.calls() if lead in c and c[:2] != ["terminal", "create"]}
        self.assertEqual(touched, {"show"})

    def test_a_terminal_helm_cannot_write_down_is_closed_not_orphaned(self) -> None:
        lead = self.client.workspace_create("w")["result"]["root_pane"]["pane_id"]
        state_dir = self.client.state_dir
        state_dir.chmod(0o500)
        self.addCleanup(state_dir.chmod, 0o700)
        with self.assertRaises(OSError):
            self.client.pane_split(lead, "right", "/tmp")
        open_terminals = [h for h, t in self.orca_state()["terminals"].items() if not t["closed"]]
        self.assertEqual(open_terminals, [lead])
        touched = {c[1] for c in self.calls() if lead in c and c[:2] != ["terminal", "create"]}
        self.assertEqual(touched, {"show"})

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

    # -- one Orca folder per project -----------------------------------------

    def home(self, project: str = "p") -> str:
        return str(self.client.state_dir / "worktrees" / project)

    def set_terminal(self, handle: str, **fields: object) -> None:
        state = self.orca_state()
        state["terminals"][handle].update(fields)
        self.db.write_text(json.dumps(state))

    def test_a_projects_space_lives_in_its_own_registered_folder(self) -> None:
        space = self.client.workspace_create("p", cwd="/tmp", home=self.home())["result"]
        workspace_id = space["workspace"]["workspace_id"]
        tab = self.client.tab_create(workspace_id, "ticket", "/tmp")["result"]["root_pane"]["pane_id"]
        real = os.path.realpath(self.home())
        [repo] = self.orca_state()["repos"].values()
        self.assertEqual((repo["path"], repo["kind"]), (real, "folder"))
        for handle in (space["root_pane"]["pane_id"], tab):
            self.assertEqual(self.terminal(handle)["worktree"], f"id:{repo['id']}::{real}")
        # A second space for the same project registers nothing new.
        self.client.workspace_create("p again", home=self.home())
        self.assertEqual(sum(c[:2] == ["repo", "add"] for c in self.calls()), 1)

    def test_release_hides_only_a_folder_helm_registered(self) -> None:
        mine = self.client.workspace_create("p", home=self.home("p"))["result"]
        state = self.orca_state()
        theirs_path = os.path.realpath(self.home("q"))
        os.makedirs(theirs_path)
        state.setdefault("repos", {})["repo_user"] = {"id": "repo_user", "path": theirs_path,
                                                      "kind": "folder", "hiddenAt": None}
        self.db.write_text(json.dumps(state))
        theirs = self.client.workspace_create("q", home=self.home("q"))["result"]

        self.client.workspace_close(theirs["workspace"]["workspace_id"])
        self.assertIsNone(self.orca_state()["repos"]["repo_user"]["hiddenAt"])
        self.client.workspace_close(mine["workspace"]["workspace_id"])
        hidden = [r for r in self.orca_state()["repos"].values() if r["hiddenAt"]]
        self.assertEqual([r["id"] for r in hidden], ["repo_1"])
        self.assertFalse(any(c[:2] == ["repo", "rm"] or c[:2] == ["worktree", "rm"] for c in self.calls()))
        # The project's next space shows its folder again.
        self.client.workspace_create("p", home=self.home("p"))
        self.assertIsNone(self.orca_state()["repos"]["repo_1"]["hiddenAt"])

    def test_orca_records_change_only_for_a_folder_helm_owns(self) -> None:
        before = len(self.calls())
        for refused in (["repo", "add", "--path", "/Users/someone/code", "--kind", "folder"],
                        ["repo", "add", "--path", self.home(), "--kind", "git"],
                        ["repo", "hide", "--repo", "id:repo_user"],
                        ["worktree", "set", "--worktree", "id:anything", "--comment", "x"],
                        ["orchestration", "send", "--to", "t", "--interrupt"]):
            with self.assertRaises(HerdrUnavailable, msg=refused):
                self.client._run(refused)
        self.assertEqual(len(self.calls()), before)

    def test_a_wake_is_orca_mail_pointing_at_the_inbox_and_types_nothing(self) -> None:
        pane = self.client.workspace_create("p", home=self.home())["result"]["root_pane"]["pane_id"]
        self.assertEqual(self.client.wake(pane, "read your Helm inbox"), "pinged")
        [mail] = self.orca_state()["mail"]
        self.assertEqual((mail["to"], mail["from"], mail["body"]), (pane, "term_caller", "read your Helm inbox"))
        self.assertEqual(self.terminal(pane)["sent"], [])

        self.set_terminal(pane, agent="blocked", blocked_reason="agent-trust-workspace")
        self.assertEqual(self.client.wake(pane, "again"), "held")
        self.assertTrue(self.client.last_receipt["held"])

    def test_outside_orca_one_sender_terminal_is_opened_and_reused(self) -> None:
        pane = self.client.workspace_create("p", home=self.home())["result"]["root_pane"]["pane_id"]
        with mock.patch.dict(os.environ, {"ORCA_TERMINAL_HANDLE": ""}):
            self.client.wake(pane, "one")
            self.client.wake(pane, "two")
        senders = {m["from"] for m in self.orca_state()["mail"]}
        self.assertEqual(len(senders), 1)
        [sender] = senders
        self.assertEqual(self.terminal(sender)["title"], "Helm sender")
        self.assertNotIn(sender, json.loads((self.client.state_dir / "orca-terminals.json").read_text())["panes"])
        # Releasing the folder it lives in closes it too.
        self.client.workspace_close(self.client._group_entry("tab", self.ledger_tab(pane))["workspace"])
        self.assertTrue(self.terminal(sender)["closed"])

    def test_the_card_mirror_sets_and_clears_only_what_helm_set(self) -> None:
        space = self.client.workspace_create("p", home=self.home())["result"]
        workspace_id = space["workspace"]["workspace_id"]
        self.client.mirror_status(workspace_id, "Helm: w asks: which file?")
        self.client.mirror_status(workspace_id, "Helm: w asks: which file?")
        [card] = self.orca_state()["cards"].values()
        self.assertEqual(card, {"comment": "Helm: w asks: which file?", "status": "in-review", "unread": True})
        self.assertEqual(sum(c[:2] == ["worktree", "set"] for c in self.calls()), 1)
        self.client.mirror_status(workspace_id, "")
        [card] = self.orca_state()["cards"].values()
        self.assertEqual(card, {"comment": "", "status": "in-progress", "unread": False})
        # A space placed by an explicit pin is never written on.
        with mock.patch.dict(os.environ, {"HELM_ORCA_WORKTREE": "id:pinned"}):
            pinned = self.client.workspace_create("pin", home=self.home("pin"))["result"]
        before = len(self.calls())
        self.client.mirror_status(pinned["workspace"]["workspace_id"], "Helm: x")
        self.assertEqual(len(self.calls()), before)

    def test_an_unreadable_ledger_refuses_rather_than_crashing_or_rewriting(self) -> None:
        pane = self.client.workspace_create("p", home=self.home())["result"]["root_pane"]["pane_id"]
        ledger = self.client.state_dir / "orca-terminals.json"
        ledger.write_text("{not json")
        with self.assertRaises(HerdrUnavailable):
            self.client.pane_status(pane)
        self.assertEqual(ledger.read_text(), "{not json")

    def test_text_that_looks_like_a_flag_is_still_sent(self) -> None:
        pane = self.client.workspace_create("p", home=self.home())["result"]["root_pane"]["pane_id"]
        self.client.pane_run(pane, "--all")
        self.assertEqual(self.terminal(pane)["sent"][-1], "--all<enter>")
        with self.assertRaises(HerdrUnavailable):
            self.client._run(["terminal", "close", "--terminal", pane, "--all=true"])

    def test_a_card_that_could_not_be_cleared_stays_owed(self) -> None:
        space = self.client.workspace_create("p", home=self.home())["result"]
        workspace_id = space["workspace"]["workspace_id"]
        self.client.mirror_status(workspace_id, "Helm: needs you")
        real_set_card = self.client._set_card

        def failing(home: dict, text: str) -> None:
            if not text:
                raise HerdrUnavailable("Orca did not answer")
            real_set_card(home, text)

        with mock.patch.object(self.client, "_set_card", failing):
            self.client.workspace_close(workspace_id)
        homes = json.loads((self.client.state_dir / "orca-terminals.json").read_text())["homes"]
        [home] = homes.values()
        self.assertTrue(home["hidden"])
        self.assertEqual(home["mirror"], "Helm: needs you")

    def test_status_names_what_the_agent_is_doing(self) -> None:
        pane = self.client.workspace_create("p", home=self.home())["result"]["root_pane"]["pane_id"]
        pane_of = lambda: self.client.pane_status(pane)["result"]["pane"]
        self.assertEqual(pane_of()["agent_status"], "working")
        self.set_terminal(pane, agent="idle")
        self.assertEqual(pane_of()["agent_status"], "idle")
        self.set_terminal(pane, agent="blocked", blocked_reason="agent-trust-workspace")
        self.assertEqual((pane_of()["agent_status"], pane_of()["blocked_reason"]),
                         ("blocked", "agent-trust-workspace"))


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
        # No placement travels: a lead finds its project's folder in the ledger.
        self.assertNotIn("HELM_ORCA_WORKTREE", env)
        self.assertNotIn("HERDR_ENV", env)
        layout = self.coordinator.store.load()["integrations"]["herdr"]["workers"][worker["id"]]
        self.assertEqual(layout["presentation"], "orca")
        terminal = self.orca_state()["terminals"][layout["pane_id"]]
        self.assertTrue(any("--config" in sent for sent in terminal["sent"]))
        self.assertTrue((self.coordinator.store.directory / "orca-terminals.json").exists())

    def test_a_second_agent_on_a_ticket_launches_in_its_own_orca_tab(self) -> None:
        root = self.repo("orca-ticket")
        project = self.coordinator.register_project("Ticket", str(root), project_id="ticket")
        adapter = self.adapter()
        first, second = (
            adapter.launch_task(
                self.coordinator.create_task(project["id"], brief, ticket="TICKET-3", new=True)["id"],
                [sys.executable, "-c", ""], wait=False,
            )
            for brief in ("one", "two")
        )
        workers = self.coordinator.store.load()["integrations"]["herdr"]["workers"]
        a, b = workers[first["id"]], workers[second["id"]]
        self.assertEqual(second["presentation"], "orca")
        self.assertEqual(a["tab_id"], b["tab_id"])
        terminals = self.orca_state()["terminals"]
        self.assertNotEqual(terminals[a["pane_id"]]["tab"], terminals[b["pane_id"]]["tab"])
        self.assertTrue(any("--config" in sent for sent in terminals[b["pane_id"]]["sent"]))
        self.assertTrue(terminals[b["pane_id"]]["title"].startswith("author"), terminals[b["pane_id"]]["title"])
        # Each task's terminal sits in its own task's worktree entry.
        for worker, layout in ((first, a), (second, b)):
            self.assertTrue(
                terminals[layout["pane_id"]]["worktree"].endswith("::" + os.path.realpath(worker["workspace"])),
                terminals[layout["pane_id"]]["worktree"],
            )
        # A split resizes the pane it splits, under a TUI already drawn there.
        self.assertFalse(any(c[:2] == ["terminal", "split"] for c in self.calls()), self.calls())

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
        # And it says so, on the record and in the launch line, so nobody
        # looks in Orca for a terminal that was never opened.
        note = "shown without a terminal: this project's space lives in Herdr, not Orca"
        self.assertEqual(fallback["presentation_note"], note)
        self.assertEqual(
            self.coordinator.store.load()["workers"][fallback["id"]]["presentation_note"], note
        )
        self.assertEqual(cli._launch_mode(fallback, "process"), f"process; {note}")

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

    def _orca_worker(self, name: str) -> tuple[HerdrAdapter, dict, str]:
        root = self.repo(name)
        project = self.coordinator.register_project(name, str(root), project_id=name)
        task = self.coordinator.create_task(project["id"], "asks things")
        adapter = self.adapter()
        worker = adapter.launch_task(task["id"], [sys.executable, "-c", "import time; time.sleep(30)"], wait=False)
        pane = self.coordinator.store.load()["integrations"]["herdr"]["workers"][worker["id"]]["pane_id"]
        return adapter, worker, pane

    def set_terminal(self, handle: str, **fields: object) -> None:
        state = self.orca_state()
        state["terminals"][handle].update(fields)
        self.db.write_text(json.dumps(state))

    def test_an_answer_under_orca_is_a_wake_not_typing(self) -> None:
        adapter, worker, pane = self._orca_worker("wakes")
        typed_before = list(self.orca_state()["terminals"][pane]["sent"])
        self.assertEqual(adapter.answer_worker(worker["id"], "use the blue file"), "pinged")
        self.assertEqual(adapter.last_wake_outcome, "pinged")
        self.assertEqual(self.orca_state()["terminals"][pane]["sent"], typed_before)
        [mail] = self.orca_state()["mail"]
        self.assertIn("use the blue file", mail["body"])
        self.assertEqual(len(self.coordinator.inbox_notes(worker["id"])), 1)

        # Orca's own one-line notice is the host's, never a person's pane input.
        self.assertTrue(self.coordinator.is_helm_input(
            worker["id"], "You have 1 new message. Run orca orchestration check to read it."
        ))
        self.set_terminal(pane, agent="blocked", blocked_reason="agent-trust-workspace")
        self.assertEqual(adapter.answer_worker(worker["id"], "and again"), "")
        self.assertEqual(adapter.last_wake_outcome, "held")

    def test_a_prompt_only_a_person_can_answer_reaches_the_card_and_clears(self) -> None:
        adapter, worker, pane = self._orca_worker("trust")
        self.assertEqual(adapter.blocked_at_prompt(), [])
        self.set_terminal(pane, agent="blocked", blocked_reason="agent-trust-workspace")
        [blocked] = adapter.blocked_at_prompt()
        self.assertEqual((blocked["worker_id"], blocked["reason"]), (worker["id"], "agent-trust-workspace"))
        adapter.mirror_attention()
        [card] = self.orca_state()["cards"].values()
        self.assertIn("agent-trust-workspace", card["comment"])
        self.assertTrue(card["unread"])
        # Helm never answers it: nothing was typed into the pane.
        self.assertFalse(any("\r" in s for s in self.orca_state()["terminals"][pane]["sent"][1:]))

        self.set_terminal(pane, agent="idle", blocked_reason=None)
        self.coordinator.record_worker_message(worker["id"], "question", "which base branch?")
        adapter.mirror_attention()
        [card] = self.orca_state()["cards"].values()
        self.assertEqual(card["comment"], "Helm: asks-things asks: which base branch?")
        self.coordinator.record_worker_message(worker["id"], "answer", "main")
        adapter.mirror_attention()
        [card] = self.orca_state()["cards"].values()
        self.assertEqual((card["comment"], card["unread"]), ("", False))


class OrcaProjectEntryTests(FakeOrcaMixin, HelmTestCase):
    """Each project is its own Orca entry and each task sits in its worktree's entry."""

    def setUp(self) -> None:
        super().setUp()
        self.exe = self.install_fake_orca(Path(self.temp.name))
        env = mock.patch.dict(os.environ, {
            "FAKE_ORCA_DB": str(self.db), "HELM_PRESENTATION": "orca", "FAKE_ORCA_DOWN": "",
            "ORCA_WORKTREE_ID": "repo::/work/space", "ORCA_TERMINAL_HANDLE": "term_caller",
            "HELM_ORCA_WORKTREE": "",
        })
        env.start()
        self.addCleanup(env.stop)

    def adapter(self) -> HerdrAdapter:
        return HerdrAdapter(self.coordinator, OrcaClient(self.exe))

    def launch(self, adapter: HerdrAdapter, project_id: str, brief: str) -> tuple[dict, dict]:
        task = self.coordinator.create_task(project_id, brief)
        worker = adapter.launch_task(task["id"], [sys.executable, "-c", ""], wait=False)
        layout = self.coordinator.store.load()["integrations"]["herdr"]["workers"][worker["id"]]
        return worker, layout

    def space(self, project_id: str) -> dict:
        return self.coordinator.store.load()["integrations"]["herdr"]["projects"][project_id]

    def placed(self, pane: str) -> str:
        return self.orca_state()["terminals"][pane]["worktree"]

    def set_terminal(self, handle: str, **fields: object) -> None:
        state = self.orca_state()
        state["terminals"][handle].update(fields)
        self.db.write_text(json.dumps(state))

    def test_a_project_is_its_own_entry_and_a_task_sits_in_its_worktree(self) -> None:
        root = self.repo("entries")
        project = self.coordinator.register_project("Entries", str(root), project_id="entries")
        adapter = self.adapter()
        worker, layout = self.launch(adapter, project["id"], "first")
        [repo] = self.orca_state()["repos"].values()
        real = os.path.realpath(root)
        self.assertEqual((repo["path"], repo["kind"]), (real, "git"))
        self.assertEqual(repo["externalWorktreeVisibility"], "show")
        self.assertEqual(self.placed(self.space("entries")["overview_pane_id"]), f"id:{repo['id']}::{real}")
        self.assertEqual(
            self.placed(layout["pane_id"]), f"id:{repo['id']}::{os.path.realpath(worker['workspace'])}"
        )
        # A second task gets its own entry; nothing is registered twice.
        other, other_layout = self.launch(adapter, project["id"], "second")
        self.assertEqual(
            self.placed(other_layout["pane_id"]), f"id:{repo['id']}::{os.path.realpath(other['workspace'])}"
        )
        self.assertEqual(sum(c[:2] == ["repo", "add"] for c in self.calls()), 1)
        self.assertFalse(any(c[:2] in (["worktree", "create"], ["worktree", "rm"]) for c in self.calls()))

    def test_a_task_worktree_orca_lists_late_is_waited_for(self) -> None:
        root = self.repo("late")
        project = self.coordinator.register_project("Late", str(root), project_id="late")
        with mock.patch.dict(os.environ, {"FAKE_ORCA_STALE_LISTS": "3"}):
            worker, layout = self.launch(self.adapter(), project["id"], "listed late")
        self.assertEqual(self.placed(layout["pane_id"]), f"id:repo_1::{os.path.realpath(worker['workspace'])}")

    def test_a_task_worktree_orca_lists_only_after_a_fresh_look_is_placed_in_its_entry(self) -> None:
        root = self.repo("cached")
        project = self.coordinator.register_project("Cached", str(root), project_id="cached")
        adapter = self.adapter()
        adapter.client.LIST_WAIT_SECONDS = 1.0
        with mock.patch.dict(os.environ, {"FAKE_ORCA_CACHED_LISTS": "1"}):
            worker, layout = self.launch(adapter, project["id"], "cached listing")
            other, other_layout = self.launch(adapter, project["id"], "second task")
        self.assertEqual(self.placed(layout["pane_id"]), f"id:repo_1::{os.path.realpath(worker['workspace'])}")
        self.assertEqual(
            self.placed(other_layout["pane_id"]), f"id:repo_1::{os.path.realpath(other['workspace'])}"
        )

    def test_an_entry_the_commander_re_added_at_the_same_path_is_theirs(self) -> None:
        root = self.repo("readded")
        project = self.coordinator.register_project("Readded", str(root), project_id="readded")
        adapter = self.adapter()
        self.launch(adapter, project["id"], "first")
        adapter.client.workspace_close(self.space("readded")["workspace_id"])
        state = self.orca_state()
        del state["repos"]["repo_1"]
        state["repos"]["repo_user"] = {"id": "repo_user", "path": os.path.realpath(root), "kind": "git",
                                       "hiddenAt": None, "externalWorktreeVisibility": "hide"}
        self.db.write_text(json.dumps(state))
        before = len(self.calls())
        self.launch(adapter, project["id"], "second")
        adapter.client.workspace_close(self.space("readded")["workspace_id"])
        changed = [c for c in self.calls()[before:]
                   if c[:2] in (["repo", "set"], ["repo", "hide"], ["repo", "unhide"], ["worktree", "set"])]
        self.assertEqual(changed, [])
        self.assertIsNone(self.orca_state()["repos"]["repo_user"]["hiddenAt"])

    def test_an_entry_that_stops_listing_worktrees_is_waited_on_once(self) -> None:
        root = self.repo("unlisted")
        project = self.coordinator.register_project("Unlisted", str(root), project_id="unlisted")
        adapter = self.adapter()
        adapter.client.LIST_WAIT_SECONDS = 1.0
        self.launch(adapter, project["id"], "listed")
        state = self.orca_state()
        state["repos"]["repo_1"]["externalWorktreeVisibility"] = "hide"
        self.db.write_text(json.dumps(state))
        lists = lambda: sum(c[:2] == ["worktree", "list"] for c in self.calls())
        before = lists()
        _, first = self.launch(adapter, project["id"], "waits once")
        waited = lists() - before
        before = lists()
        _, second = self.launch(adapter, project["id"], "waits no more")
        self.assertGreater(waited, 1)
        self.assertEqual(lists() - before, 1)
        self.assertEqual(self.placed(second["pane_id"]), f"id:repo_1::{os.path.realpath(root)}")

    def test_a_root_orca_cannot_take_as_a_project_keeps_the_helm_folder(self) -> None:
        main = self.repo("main-checkout")
        linked = Path(self.temp.name) / "linked-root"
        subprocess.run(["git", "-C", str(main), "worktree", "add", "-q", "-b", "R-1", str(linked)], check=True)
        project = self.coordinator.register_project("Linked", str(linked), project_id="linked")
        worker, layout = self.launch(self.adapter(), project["id"], "folder fallback")
        self.assertEqual(worker["presentation"], "orca")
        [repo] = self.orca_state()["repos"].values()
        self.assertEqual(repo["kind"], "folder")

    def test_a_project_the_root_leaves_out_keeps_one_helm_folder(self) -> None:
        root = self.repo("left-out")
        project = self.coordinator.register_project("Left", str(root), project_id="left-out")
        self.coordinator._preferences_source = dataclasses.replace(
            self.coordinator.preferences(), orca_projects=("someone-else",)
        )
        self.addCleanup(setattr, self.coordinator, "_preferences_source", None)
        worker, layout = self.launch(self.adapter(), project["id"], "folder")
        [repo] = self.orca_state()["repos"].values()
        home = os.path.realpath(self.coordinator.store.directory / "worktrees" / "left-out")
        self.assertEqual((repo["path"], repo["kind"]), (home, "folder"))
        self.assertEqual(self.placed(layout["pane_id"]), f"id:{repo['id']}::{home}")
        self.assertFalse(any(c[:2] == ["repo", "set"] for c in self.calls()))

    def test_a_repository_the_commander_added_is_used_and_never_changed(self) -> None:
        root = self.repo("theirs")
        real = os.path.realpath(root)
        self.db.write_text(json.dumps({"terminals": {}, "calls": [], "n": 0, "repos": {"repo_user": {
            "id": "repo_user", "path": real, "kind": "git", "hiddenAt": None,
            "externalWorktreeVisibility": "hide",
        }}}))
        project = self.coordinator.register_project("Theirs", str(root), project_id="theirs")
        adapter = self.adapter()
        worker, layout = self.launch(adapter, project["id"], "on their entry")
        # Their entry does not list outside worktrees, and Helm never changes
        # that: the task's terminal sits on the project's own row.
        self.assertEqual(self.placed(layout["pane_id"]), f"id:repo_user::{real}")
        adapter.client.workspace_close(self.space("theirs")["workspace_id"])
        changed = [c for c in self.calls()
                   if c[:2] in (["repo", "add"], ["repo", "set"], ["repo", "hide"], ["worktree", "set"])]
        self.assertEqual(changed, [])
        self.assertIsNone(self.orca_state()["repos"]["repo_user"]["hiddenAt"])

    def test_a_task_worktree_removed_outside_helm_is_gone_not_a_crash(self) -> None:
        root = self.repo("removed")
        project = self.coordinator.register_project("Removed", str(root), project_id="removed")
        adapter = self.adapter()
        worker, layout = self.launch(adapter, project["id"], "will vanish")
        # The commander deletes the task's entry in Orca: Orca runs a real
        # `git worktree remove`, and the terminal in it is orphaned.
        subprocess.run(
            ["git", "-C", str(root), "worktree", "remove", "--force", worker["workspace"]], check=True
        )
        self.set_terminal(layout["pane_id"], closed=True)
        status = adapter.client.pane_status(layout["pane_id"])["result"]["pane"]
        self.assertFalse(status["alive"])
        # A terminal for a worktree Orca no longer lists lands on the project row.
        home = os.path.realpath(root)
        self.assertEqual(
            adapter.client._placement_for(home, worker["workspace"], "fallback"), f"id:repo_1::{home}"
        )
        # The project's next task still lands in its own entry.
        other, other_layout = self.launch(adapter, project["id"], "still works")
        self.assertEqual(
            self.placed(other_layout["pane_id"]), f"id:repo_1::{os.path.realpath(other['workspace'])}"
        )

    def test_closing_the_space_hides_only_the_project_entry_helm_added(self) -> None:
        root = self.repo("closing")
        project = self.coordinator.register_project("Closing", str(root), project_id="closing")
        adapter = self.adapter()
        self.launch(adapter, project["id"], "close me")
        adapter.client.workspace_close(self.space("closing")["workspace_id"])
        self.assertEqual(self.orca_state()["repos"]["repo_1"]["hiddenAt"], 1)
        self.assertFalse(any(
            c[:1] == ["open"] or c[:2] in (["repo", "rm"], ["worktree", "rm"], ["worktree", "create"])
            for c in self.calls()
        ))
        self.assertTrue(all(t["closed"] for t in self.orca_state()["terminals"].values()))
        # The project's next space shows its entry again.
        self.launch(adapter, project["id"], "back again")
        self.assertIsNone(self.orca_state()["repos"]["repo_1"]["hiddenAt"])

    def test_registering_a_repository_is_refused_unless_a_space_asked_for_it(self) -> None:
        root = self.repo("guarded")
        client = OrcaClient(self.exe, state_dir=self.coordinator.store.directory)
        for refused in (["repo", "add", "--path", str(root), "--kind", "git"],
                        ["repo", "set", "--repo", "id:repo_1", "--external-worktree-visibility", "show"],
                        ["repo", "set", "--repo", "id:repo_1", "--browser-profile", "x"]):
            with self.assertRaises(HerdrUnavailable, msg=refused):
                client._run(refused)
        # A linked worktree is never registered as a project of its own.
        linked = Path(self.temp.name) / "linked"
        subprocess.run(["git", "-C", str(root), "worktree", "add", "-q", "-b", "L-1", str(linked)], check=True)
        with self.assertRaises(HerdrUnavailable):
            client._register_home(str(linked), "git")
        self.assertEqual(self.calls(), [])


if __name__ == "__main__":
    unittest.main()
