"""Present Helm's spaces through Orca's terminals.

Orca has worktrees, tabs and terminals, but Helm keeps owning its own
worktrees, so this client uses only Orca terminals: a pane is one Orca
terminal, addressed by the handle Orca returned; a tab and a workspace are
Helm-minted ids, as in the hc client. Every terminal Helm opens is an Orca
tab of its own, even a "split" beside a ticket's other agents: an Orca split
halves the pane it splits, and a lead's pane halved for each worker became
unreadable. The ticket's terminals stay one group in Helm's ledger. Orca
terminals carry no labels, so ownership is a ledger in Helm's state
directory: a handle and the incarnation Orca gave it when Helm created it.
Anything not in that ledger, or whose incarnation has changed, is refused.

Orca places a terminal only in an entry of its sidebar. A project's space
goes into the project's own Git repository, registered as an Orca project
(`repo add --kind git`) with its outside worktrees shown, so each task's Helm
worktree is listed under it and a task's terminals sit in that task's entry,
next to its branch and changes. Helm still creates and removes those
worktrees; Orca only lists them. A project the root leaves out of
`orca.register_projects` gets one Helm folder instead,
`<state>/worktrees/<project>`, registered as an Orca folder workspace. An
entry Helm registered is recorded as Helm's and hidden on release (`repo
hide`): Orca has no command to remove a project. `HELM_ORCA_WORKTREE`
overrides the placement. Each terminal starts by `cd`-ing into Helm's own
directory for it. Nothing here raises or focuses a window.

A wake is an Orca orchestration message pointing at Helm's inbox, never
typed text, and Helm's inbox stays the message of record.
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import shlex
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, Iterator, Sequence

from .core import new_id
from .herdr import HerdrNotFound, HerdrUnavailable, _explicit_presentation

APP_BUNDLE_BIN = "/Applications/Orca.app/Contents/Resources/bin/orca"

#: Flags and commands that would move the user's attention or reach beyond
#: the one terminal named. Checked on every call, so no code path can send one.
FORBIDDEN_FLAGS = frozenset({"--focus", "--activate", "--run-hooks", "--all", "--interrupt"})
FORBIDDEN_COMMANDS = frozenset({
    ("open",), ("terminal", "switch"), ("terminal", "focus"), ("repo", "rm"),
    ("agent", "launch"), ("worktree", "create"), ("worktree", "rm"),
})
#: Flags whose next argument is free text, never itself a flag.
VALUE_FLAGS = frozenset({"--text", "--body", "--comment", "--title", "--command", "--subject"})
#: Commands that change Orca's own records. Each is allowed only on a folder
#: Helm registered itself: see `OrcaClient._guard`.
GUARDED_COMMANDS = frozenset({
    ("repo", "add"), ("repo", "set"), ("repo", "hide"), ("repo", "unhide"), ("worktree", "set"),
})
#: The one `repo set` Helm sends: list a project's outside worktrees, which is
#: where Helm's task worktrees are. Never the browser profile.
SHOW_WORKTREES = ["--external-worktree-visibility", "show"]

#: Orca's answer for a handle it does not know, and for one whose process is
#: gone. Both mean the recorded terminal is over.
GONE_CODES = frozenset({"terminal_handle_stale", "terminal_not_writable", "terminal_not_found"})
RETRY_CODES = frozenset({"runtime_unavailable"})

#: The subject an agent sees when it checks the mail a wake left.
WAKE_SUBJECT = "Helm: a message is waiting in your Helm inbox"
#: Orca's default board columns: a card waiting on the commander, and back.
ATTENTION_STATUS, WORKING_STATUS = "in-review", "in-progress"
CARD_COMMENT_LIMIT = 200


def orca_executable() -> str | None:
    """The Orca CLI to call: `HELM_ORCA_BIN`, `orca` on PATH, or the app bundle's."""
    explicit = os.environ.get("HELM_ORCA_BIN", "").strip()
    if explicit:
        return explicit if os.access(explicit, os.X_OK) else shutil.which(explicit)
    found = shutil.which("orca")
    if found:
        return found
    return APP_BUNDLE_BIN if os.access(APP_BUNDLE_BIN, os.X_OK) else None


def _main_checkout(path: str) -> bool:
    """A repository's main checkout: `.git` is a directory, not a linked worktree's file."""
    return os.path.isdir(os.path.join(path, ".git"))


def inside_orca() -> bool:
    """True in a terminal Orca started: Orca exports the terminal's own handle there."""
    return bool(os.environ.get("ORCA_TERMINAL_HANDLE", "").strip())


class OrcaClient:
    presentation = "orca"
    drives_a_terminal = True
    places_in_home = True
    #: Orca types its own one-line notice when it delivers a wake, telling the
    #: agent to run this. A short prompt carrying it is the host's, not a person's.
    WAKE_NOTICE = "orca orchestration check"
    CALL_TIMEOUT = 30.0
    RETRY_SECONDS = 3.0
    STATUS_WAIT_MS = "200"
    LIST_WAIT_SECONDS = 20.0
    KEY_BYTES = {"Enter": "\r", "Escape": "\x1b", "Tab": "\t", "C-c": "\x03"}

    def __init__(self, executable: str | None = None, state_dir: Path | None = None):
        self.executable = executable or orca_executable()
        self.state_dir = Path(state_dir) if state_dir is not None else None
        self._pending_text: dict[str, str] = {}
        self._reachable: bool | None = None
        self._placement: str | None = None
        #: Project repositories this client was asked to place a space in;
        #: the only paths `repo add --kind git` may register.
        self._project_roots: set[str] = set()
        #: What Orca said about the last wake: its message id and, when it
        #: held the message, why.
        self.last_receipt: dict[str, Any] = {}

    def bind_state(self, directory: Path) -> None:
        self.state_dir = Path(directory)

    # -- selection ---------------------------------------------------------

    def chosen(self) -> bool:
        explicit = _explicit_presentation()
        return explicit == "orca" if explicit else inside_orca()

    def reachable(self) -> bool:
        if self._reachable is None:
            self._reachable = self._status_ok()
        return self._reachable

    def _status_ok(self) -> bool:
        if not self.executable:
            return False
        try:
            reply = self._run(["status"], timeout=10.0)
        except HerdrUnavailable:
            return False
        runtime = (reply.get("result") or {}).get("runtime") or {}
        return runtime.get("reachable") is True

    def available(self) -> bool:
        return self.chosen() and bool(self.executable) and self.reachable()

    def worker_environment(self) -> dict[str, str]:
        """What a worker's scrubbed environment needs to reach the same Orca.

        No placement: a lead's workers go into their project's registered
        folder, found in the shared ledger, unless the commander pinned one.
        """
        env = {"HELM_PRESENTATION": "orca", "HELM_ORCA_BIN": str(self.executable or "")}
        explicit = os.environ.get("HELM_ORCA_WORKTREE", "").strip()
        if explicit:
            env["HELM_ORCA_WORKTREE"] = explicit
        return env

    # -- transport ---------------------------------------------------------

    def _run(
        self,
        args: Sequence[str],
        *,
        timeout: float | None = None,
        tolerate: frozenset[str] = frozenset(),
    ) -> dict[str, Any]:
        args = list(args)
        options = [a for i, a in enumerate(args) if i == 0 or args[i - 1] not in VALUE_FLAGS]
        if FORBIDDEN_FLAGS.intersection(a.split("=", 1)[0] for a in options) or any(
            tuple(args[: len(c)]) == c for c in FORBIDDEN_COMMANDS
        ):
            raise HerdrUnavailable(f"refusing Orca command {' '.join(args[:2])!r}")
        if tuple(args[:2]) in GUARDED_COMMANDS:
            self._guard(args)
        if not self.executable:
            raise HerdrUnavailable("no Orca CLI found")
        deadline = time.monotonic() + self.RETRY_SECONDS
        while True:
            try:
                proc = subprocess.run(
                    [self.executable, *args, "--json"],
                    text=True,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    stdin=subprocess.DEVNULL,
                    check=False,
                    timeout=timeout or self.CALL_TIMEOUT,
                )
            except subprocess.TimeoutExpired as exc:
                raise HerdrUnavailable(f"Orca did not answer within {timeout or self.CALL_TIMEOUT}s") from exc
            except OSError as exc:
                raise HerdrUnavailable(f"could not invoke Orca: {exc}") from exc
            try:
                parsed = json.loads(proc.stdout) if proc.stdout.strip() else None
            except json.JSONDecodeError:
                parsed = None
            if not isinstance(parsed, dict):
                raise HerdrUnavailable(
                    proc.stderr.strip() or proc.stdout.strip() or "Orca returned no JSON"
                )
            if parsed.get("ok") is True:
                return parsed
            error = parsed.get("error") if isinstance(parsed.get("error"), dict) else {}
            code = str(error.get("code") or "")
            if code in tolerate:
                return parsed
            if code in RETRY_CODES and time.monotonic() < deadline:
                time.sleep(0.3)
                continue
            detail = str(error.get("message") or code or "Orca reported an error")
            if code in GONE_CODES:
                raise HerdrNotFound(detail)
            raise HerdrUnavailable(detail)

    def _call(self, args: Sequence[str], **kwargs: Any) -> dict[str, Any]:
        if not self.available():
            raise HerdrUnavailable("Orca is unavailable; using Helm's terminal worker path")
        return self._run(args, **kwargs)

    def _homes_root(self) -> str:
        if self.state_dir is None:
            raise HerdrUnavailable("no Helm state bound to the Orca client")
        return os.path.realpath(self.state_dir / "worktrees")

    def _guard(self, args: list[str]) -> None:
        """Refuse a change to Orca's records unless it is to a folder Helm owns.

        `repo add` registers only an ordinary folder inside Helm's own
        worktrees directory, or the main checkout of a project repository a
        space was asked for; `repo set` only shows outside worktrees, and
        `repo hide`/`unhide` and `worktree set` touch only an entry the ledger
        says Helm registered. The ledger is read without its lock because a
        caller may already hold it.
        """
        def value(flag: str) -> str:
            return args[args.index(flag) + 1] if flag in args[:-1] else ""

        command = tuple(args[:2])
        if command == ("repo", "add"):
            path = os.path.realpath(value("--path") or "/")
            if value("--kind") == "folder" and path.startswith(self._homes_root() + os.sep):
                return
            if value("--kind") == "git" and path in self._project_roots and _main_checkout(path):
                return
            raise HerdrUnavailable(f"refusing to register {path!r} in Orca: not a Helm worktree folder")
        owned = [h for h in self._read_ledger().get("homes", {}).values() if h.get("owned")]
        if command == ("repo", "set"):
            repos = {f"id:{h.get('repo_id')}" for h in owned if h.get("kind") == "git"}
            if args[2:] == ["--repo", value("--repo"), *SHOW_WORKTREES] and value("--repo") in repos:
                return
        elif command in (("repo", "hide"), ("repo", "unhide")):
            if value("--repo") in {f"id:{h.get('repo_id')}" for h in owned}:
                return
        elif value("--worktree") in {h.get("worktree") for h in owned if not h.get("hidden")}:
            return
        raise HerdrUnavailable(f"refusing Orca {' '.join(command)}: Helm did not register that folder")

    # -- ledger ------------------------------------------------------------

    def _ledger_path(self) -> Path:
        if self.state_dir is None:
            raise HerdrUnavailable("no Helm state bound to the Orca client")
        return self.state_dir / "orca-terminals.json"

    def _read_ledger(self) -> dict[str, Any]:
        path = self._ledger_path()
        try:
            return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        except (OSError, ValueError):
            return {}

    @contextlib.contextmanager
    def _ledger(self) -> Iterator[dict[str, Any]]:
        path = self._ledger_path()
        lock_path = path.with_suffix(".lock")
        with lock_path.open("a+", encoding="utf-8") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            try:
                try:
                    ledger = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
                except ValueError as exc:
                    # Never rewrite a ledger Helm cannot read: it is the only
                    # record of what Helm owns in Orca.
                    raise HerdrUnavailable(f"the Orca ledger {path} is unreadable: {exc}") from exc
                if not isinstance(ledger, dict):
                    raise HerdrUnavailable(f"the Orca ledger {path} is not a JSON object")
                ledger.setdefault("panes", {})
                ledger.setdefault("homes", {})
                before = json.dumps(ledger, sort_keys=True)
                yield ledger
                if json.dumps(ledger, sort_keys=True) != before:
                    tmp = path.with_suffix(".tmp")
                    tmp.write_text(json.dumps(ledger, indent=2) + "\n", encoding="utf-8")
                    os.chmod(tmp, 0o600)
                    tmp.replace(path)
            finally:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)

    def _entry(self, handle: str) -> dict[str, Any]:
        with self._ledger() as ledger:
            entry = ledger["panes"].get(handle)
        if not isinstance(entry, dict):
            # Not a terminal this root started: never act on it, and never call
            # it gone either -- it is some other host's or the user's.
            raise HerdrUnavailable(f"refusing Orca terminal {handle!r}: Helm did not start it")
        if entry.get("closed"):
            raise HerdrNotFound(f"Orca terminal {handle!r} was closed")
        return entry

    def _group(self, key: str, value: str) -> list[str]:
        with self._ledger() as ledger:
            members = [h for h, e in ledger["panes"].items() if e.get(key) == value]
            live = [h for h in members if not ledger["panes"][h].get("closed")]
        if not members:
            raise HerdrUnavailable(f"refusing Orca {key} {value!r}: Helm did not start it")
        if not live:
            raise HerdrNotFound(f"no live Helm terminals in {key} {value!r}")
        return live

    def _group_entry(self, key: str, value: str) -> dict[str, Any]:
        """Any recorded terminal of a workspace or tab, closed or not."""
        with self._ledger() as ledger:
            for entry in ledger["panes"].values():
                if entry.get(key) == value:
                    return dict(entry)
        raise HerdrUnavailable(f"refusing Orca {key} {value!r}: Helm did not start it")

    def _mark_closed(self, handle: str) -> None:
        with self._ledger() as ledger:
            entry = ledger["panes"].get(handle)
            if isinstance(entry, dict):
                entry["closed"] = True

    def _show_terminal(self, handle: str, incarnation: Any) -> dict[str, Any]:
        reply = self._call(["terminal", "show", "--terminal", handle])
        terminal = (reply.get("result") or {}).get("terminal") or {}
        if terminal.get("incarnationId") != incarnation:
            raise HerdrNotFound(f"Orca terminal {handle!r} is no longer the one Helm started")
        return terminal

    def _show(self, handle: str) -> dict[str, Any]:
        """The live terminal behind an owned handle, refusing a different incarnation."""
        entry = self._entry(handle)
        try:
            return self._show_terminal(handle, entry.get("incarnation"))
        except HerdrNotFound:
            self._mark_closed(handle)
            raise

    def _live(self, handle: str) -> dict[str, Any]:
        terminal = self._show(handle)
        if terminal.get("orphaned") or terminal.get("connected") is False:
            self._mark_closed(handle)
            raise HerdrNotFound(f"Orca terminal {handle!r} has exited")
        return terminal

    # -- placement ---------------------------------------------------------

    def _worktree(self) -> str:
        if self._placement is None:
            explicit = os.environ.get("HELM_ORCA_WORKTREE", "").strip()
            exported = os.environ.get("ORCA_WORKTREE_ID", "").strip()
            caller = os.environ.get("ORCA_TERMINAL_HANDLE", "").strip()
            if explicit:
                self._placement = explicit
            elif exported:
                self._placement = f"id:{exported}"
            elif caller:
                reply = self._run(["terminal", "show", "--terminal", caller])
                worktree = ((reply.get("result") or {}).get("terminal") or {}).get("worktreeId")
                if not worktree:
                    raise HerdrUnavailable("Orca did not say which workspace this terminal is in")
                self._placement = f"id:{worktree}"
            else:
                raise HerdrUnavailable(
                    "no Orca workspace to place terminals in: run Helm in an Orca "
                    "terminal or set HELM_ORCA_WORKTREE"
                )
        return self._placement

    def _register_home(self, home: str, kind: str = "folder") -> str:
        """Register a project's entry in Orca; the selector of its own row.

        `folder`: the project's Helm worktree folder. `git`: the project's
        repository, with its outside worktrees shown so Helm's task worktrees
        are listed under it. Idempotent. An entry already in Orca's sidebar
        that Helm did not add is used but never recorded as Helm's, so Helm
        never changes, hides or writes on it. An entry Helm added and later
        hid is shown again.
        """
        path = os.path.realpath(home)
        if kind == "git":
            if not _main_checkout(path):
                raise HerdrUnavailable(f"refusing to register {path!r} in Orca: not a project repository")
            self._project_roots.add(path)
        elif path.startswith(self._homes_root() + os.sep):
            Path(path).mkdir(mode=0o700, parents=True, exist_ok=True)
        else:
            raise HerdrUnavailable(f"refusing to place Orca terminals in {path!r}: not a Helm worktree folder")
        known = self._read_ledger().get("homes", {}).get(path) or {}
        repos = (self._call(["repo", "list"]).get("result") or {}).get("repos") or []
        repo = next((r for r in repos if os.path.realpath(str(r.get("path") or "")) == path), None)
        # Helm's only while Orca still holds the very entry Helm added: one
        # the commander re-added at the same path has another id.
        owned = (
            bool(known.get("owned")) and known.get("repo_id") == repo.get("id")
            if repo is not None else True
        )
        if repo is None:
            reply = self._call(["repo", "add", "--path", path, "--kind", kind])
            repo = (reply.get("result") or {}).get("repo") or {}
        if not repo.get("id"):
            raise HerdrUnavailable("Orca did not return the entry it registered")
        with self._ledger() as ledger:
            # Recorded before any change to the entry, because `_guard`
            # allows those only on an entry the ledger names Helm's.
            record = ledger["homes"].setdefault(path, {})
            record.update({
                "repo_id": repo["id"], "worktree": f"id:{repo['id']}::{path}",
                "owned": owned, "kind": kind,
            })
            record.setdefault("hidden", False)
            record.setdefault("mirror", "")
        if owned and repo.get("hiddenAt"):
            # Helm hid it on an earlier release. `repo add` would not unhide it.
            self._call(["repo", "unhide", "--repo", f"id:{repo['id']}"])
        shows = repo.get("externalWorktreeVisibility") == "show"
        if owned and kind == "git" and not shows:
            reply = self._call(["repo", "set", "--repo", f"id:{repo['id']}", *SHOW_WORKTREES])
            changed = (reply.get("result") or {}).get("repo") or {}
            shows = changed.get("externalWorktreeVisibility") == "show"
        listed = self._listed(repo["id"])
        if path not in listed:
            raise HerdrUnavailable("Orca did not list a workspace for the entry Helm registered")
        with self._ledger() as ledger:
            ledger["homes"][path].update({
                "worktree": listed[path], "hidden": False, "shows_worktrees": kind == "git" and shows,
            })
        return listed[path]

    def _listed(self, repo_id: str) -> dict[str, str]:
        """Each workspace Orca lists for an entry, by real path, as a selector.

        Orca answers from its last look at Git, and a terminal placed in a
        worktree it has not listed yet is refused.
        """
        listed = (self._call(["worktree", "list", "--repo", f"id:{repo_id}"]).get("result") or {})
        return {
            os.path.realpath(str(w.get("path"))): f"id:{w['id']}"
            for w in listed.get("worktrees") or []
            if w.get("path") and w.get("id")
        }

    def _look_again(self, repo_id: str) -> bool:
        """Make Orca re-read Git for an entry Helm owns that shows outside worktrees.

        Orca does so on its own only about every 30 seconds. Setting `show`
        again on an entry that already shows makes it look now; an entry
        someone set to hide is left as it is.
        """
        with contextlib.suppress(HerdrUnavailable):
            repo = (self._call(["repo", "show", "--repo", f"id:{repo_id}"]).get("result") or {}).get("repo") or {}
            if repo.get("externalWorktreeVisibility") == "show":
                self._call(["repo", "set", "--repo", f"id:{repo_id}", *SHOW_WORKTREES])
                return True
        return False

    def _placement_for(self, home: str | None, cwd: str | None, fallback: str) -> str:
        """Where a terminal working in `cwd` goes: its task's own worktree entry.

        Only under a project repository entry, and only when Orca lists that
        worktree; otherwise the project's own row. A task worktree Orca or the
        commander removed is simply not listed, so its next terminal lands on
        the project row instead of failing.
        """
        record = self._read_ledger().get("homes", {}).get(home or "") or {}
        if record.get("kind") != "git" or not cwd:
            return fallback
        own = record.get("worktree") or fallback
        path = os.path.realpath(cwd)
        # Orca can answer from an earlier look for a while after a worktree
        # appears, so a linked worktree it should list is waited for.
        expected = record.get("shows_worktrees") and os.path.isfile(os.path.join(path, ".git"))
        deadline = time.monotonic() + (self.LIST_WAIT_SECONDS if expected else 0)
        looked = not (expected and record.get("owned"))
        while True:
            try:
                listed = self._listed(str(record["repo_id"]))
            except HerdrUnavailable:
                return own
            if path in listed:
                return listed[path]
            if not looked:
                looked = True
                if self._look_again(str(record["repo_id"])):
                    continue
            if time.monotonic() >= deadline:
                if expected:
                    # Orca is not listing this entry's worktrees after all;
                    # wait no more for this space, which re-registers next time.
                    with self._ledger() as ledger:
                        ledger["homes"][home]["shows_worktrees"] = False
                return own
            time.sleep(0.5)

    def _release_home(self, home: str | None) -> None:
        """Hide a folder Helm registered once no Helm terminal is left in it."""
        if not home:
            return
        with self._ledger() as ledger:
            record = dict(ledger["homes"].get(home) or {})
            busy = any(
                e.get("home") == home and not e.get("closed") for e in ledger["panes"].values()
            )
        if busy or not record.get("owned") or record.get("hidden"):
            return
        # Hiding a project hides its task worktrees with it; Orca drops a
        # task's entry by itself once Helm removes the worktree.
        sender = self._read_ledger().get("sender") or {}
        if sender.get("home") == home:
            self._close_sender()
        cleared = not record.get("mirror")
        if not cleared:
            with contextlib.suppress(HerdrUnavailable):
                self._set_card(record, "")
                cleared = True
        self._call(["repo", "hide", "--repo", f"id:{record['repo_id']}"])
        with self._ledger() as ledger:
            entry = ledger["homes"].setdefault(home, {})
            entry["hidden"] = True
            if cleared:
                entry["mirror"] = ""

    # -- creation ----------------------------------------------------------

    @staticmethod
    def _cd(cwd: str | None) -> str:
        return f"cd {shlex.quote(cwd or os.path.expanduser('~'))}"

    @staticmethod
    def _mint(prefix: str) -> str:
        return f"{prefix}-{new_id('x')[-12:].lower()}"

    def _record(
        self, terminal: dict[str, Any], *, workspace: str, tab: str, placement: str, home: str | None
    ) -> str:
        handle = terminal.get("handle")
        incarnation = terminal.get("incarnationId")
        if not handle or not incarnation:
            raise HerdrUnavailable("Orca did not return a terminal handle and incarnation")
        with self._ledger() as ledger:
            ledger["panes"][handle] = {
                "incarnation": incarnation,
                "workspace": workspace,
                "tab": tab,
                "orca_tab": terminal.get("tabId"),
                "placement": placement,
                "home": home,
                "created_at": time.time(),
            }
        return str(handle)

    def _create(
        self, *, workspace: str, tab: str, label: str, cwd: str | None, placement: str, home: str | None
    ) -> str:
        # --keep-open: a terminal created from an Orca orchestration worker
        # otherwise closes with that worker, and a Helm worker's terminal must
        # outlive whoever launched it. Helm closes its terminals itself.
        reply = self._call([
            "terminal", "create", "--worktree", placement, "--title", label,
            "--command", self._cd(cwd), "--keep-open",
        ])
        terminal = (reply.get("result") or {}).get("terminal") or {}
        try:
            return self._record(terminal, workspace=workspace, tab=tab, placement=placement, home=home)
        except BaseException as exc:
            # The terminal exists but Helm could not take ownership of it, so
            # it could never be proven or closed later: close it now.
            handle = terminal.get("handle")
            if handle:
                try:
                    self._run(["terminal", "close", "--terminal", str(handle)])
                except HerdrUnavailable as close_error:
                    raise HerdrUnavailable(
                        f"{exc}; Orca terminal {handle!r} is left open and unrecorded: {close_error}"
                    ) from exc
            raise

    def workspace_create(
        self, label: str, cwd: str | None = None, home: str | None = None, kind: str = "folder"
    ) -> dict[str, Any]:
        """A project's space: in `home`, the project's own Orca entry.

        `kind` is `git` for the project's repository and `folder` for its
        Helm worktree folder; the space's first terminal (the report pane)
        sits on that entry's own row. `HELM_ORCA_WORKTREE` still wins, and
        without a home the space goes to the workspace of the Orca terminal
        Helm runs in.
        """
        explicit = os.environ.get("HELM_ORCA_WORKTREE", "").strip()
        if home and not explicit:
            placement, home = self._register_home(home, kind), os.path.realpath(home)
        else:
            placement, home = self._worktree(), None
        workspace_id, tab_id = self._mint("ow"), self._mint("ot")
        pane = self._create(
            workspace=workspace_id, tab=tab_id, label=label, cwd=cwd, placement=placement, home=home
        )
        return {
            "result": {
                "workspace": {"workspace_id": workspace_id, "label": label},
                "tab": {"tab_id": tab_id},
                "root_pane": {"pane_id": pane},
            }
        }

    def workspace_get(self, workspace_id: str) -> dict[str, Any]:
        for handle in self._group("workspace", workspace_id):
            with contextlib.suppress(HerdrNotFound):
                self._live(handle)
                return {"result": {"workspace": {"workspace_id": workspace_id}}}
        raise HerdrNotFound(f"no live Helm terminals in Orca workspace {workspace_id!r}")

    def tab_create(self, workspace_id: str, label: str, cwd: str) -> dict[str, Any]:
        self.workspace_get(workspace_id)
        entry = self._group_entry("workspace", workspace_id)
        tab_id = self._mint("ot")
        pane = self._create(
            workspace=workspace_id, tab=tab_id, label=label, cwd=cwd,
            placement=self._placement_for(
                entry.get("home"), cwd, entry.get("placement") or self._worktree()
            ),
            home=entry.get("home"),
        )
        return {
            "result": {
                "tab": {"tab_id": tab_id, "workspace_id": workspace_id},
                "root_pane": {"pane_id": pane},
            }
        }

    def pane_split(self, pane_id: str, direction: str, cwd: str) -> dict[str, Any]:
        """A terminal beside `pane_id` in Helm's tab, as an Orca tab of its own."""
        entry = self._entry(pane_id)
        self._live(pane_id)
        pane = self._create(
            workspace=entry["workspace"], tab=entry["tab"], label=Path(cwd).name or "helm", cwd=cwd,
            placement=self._placement_for(
                entry.get("home"), cwd, entry.get("placement") or self._worktree()
            ),
            home=entry.get("home"),
        )
        return {"result": {"pane": {"pane_id": pane}}}

    # -- naming ------------------------------------------------------------

    def workspace_rename(self, workspace_id: str, label: str) -> dict[str, Any]:
        # A Helm workspace is a group of terminals, not an Orca object.
        self._group("workspace", workspace_id)
        return {}

    def tab_rename(self, tab_id: str, label: str) -> dict[str, Any]:
        live = self._group("tab", tab_id)
        return self._call(["terminal", "rename", "--terminal", live[0], "--title", label])

    def pane_rename(self, pane_id: str, label: str) -> dict[str, Any]:
        # Each Helm terminal is alone in its Orca tab, so its tab title is its name.
        self._live(pane_id)
        return self._call(["terminal", "rename", "--terminal", pane_id, "--title", label])

    # -- input -------------------------------------------------------------

    def _send(self, pane_id: str, text: str, *, enter: bool) -> dict[str, Any]:
        self._live(pane_id)
        args = ["terminal", "send", "--terminal", pane_id, "--text", text]
        try:
            return self._call([*args, "--enter"] if enter else args)
        except HerdrNotFound:
            self._mark_closed(pane_id)
            raise

    def pane_run(self, pane_id: str, command: str) -> dict[str, Any]:
        return self._send(pane_id, command, enter=True)

    def pane_send_text(self, pane_id: str, text: str) -> dict[str, Any]:
        self._live(pane_id)
        self._pending_text[pane_id] = text
        return {}

    def pane_send_keys(self, pane_id: str, keys: str) -> dict[str, Any]:
        pending = self._pending_text.pop(pane_id, None)
        if keys == "Enter" and pending is not None:
            # Text and Enter in one send, so Orca submits it to an agent as a
            # bracketed paste rather than as typed keystrokes.
            return self._send(pane_id, pending, enter=True)
        if pending is not None:
            self._pending_text[pane_id] = pending
        raw = self.KEY_BYTES.get(keys)
        if raw is None:
            raise HerdrUnavailable(f"Helm cannot send key {keys!r} to Orca")
        return self._send(pane_id, raw, enter=False)

    # -- wake --------------------------------------------------------------

    def _sender(self, near: dict[str, Any]) -> str:
        """The terminal a wake is sent from.

        Orca names a sender on every message and does not check it, so the
        name is only a return address: the Orca terminal Helm runs in, else
        one long-lived terminal Helm opened for the purpose and recorded.
        """
        own = os.environ.get("ORCA_TERMINAL_HANDLE", "").strip()
        if own:
            return own
        sender = self._read_ledger().get("sender") or {}
        if sender.get("handle"):
            try:
                terminal = self._show_terminal(sender["handle"], sender.get("incarnation"))
                if not terminal.get("orphaned") and terminal.get("connected") is not False:
                    return str(sender["handle"])
            except HerdrNotFound:
                pass
        # The project's own row, never a task's entry, which can be removed.
        home = self._read_ledger().get("homes", {}).get(near.get("home") or "") or {}
        placement = home.get("worktree") or near.get("placement") or self._worktree()
        reply = self._call([
            "terminal", "create", "--worktree", placement, "--title", "Helm sender",
            "--command", self._cd(near.get("home")),
        ])
        terminal = (reply.get("result") or {}).get("terminal") or {}
        if not terminal.get("handle") or not terminal.get("incarnationId"):
            raise HerdrUnavailable("Orca did not return a sender terminal")
        with self._ledger() as ledger:
            ledger["sender"] = {
                "handle": terminal["handle"],
                "incarnation": terminal["incarnationId"],
                "placement": placement,
                "home": near.get("home"),
                "created_at": time.time(),
            }
        return str(terminal["handle"])

    def _close_sender(self) -> None:
        sender = self._read_ledger().get("sender") or {}
        if not sender.get("handle"):
            return
        with contextlib.suppress(HerdrNotFound, HerdrUnavailable):
            self._show_terminal(sender["handle"], sender.get("incarnation"))
            self._call(["terminal", "close", "--terminal", sender["handle"]])
        with self._ledger() as ledger:
            ledger.pop("sender", None)

    def wake(self, pane_id: str, pointer: str) -> str:
        """Point a worker at its Helm inbox through Orca's mail; nothing is typed.

        `pinged`: Orca accepted it and will notify the agent. `held`: Orca
        queued it because the agent is at a prompt that needs a person, or
        cannot yet be verified to accept input; Orca delivers it later.
        """
        entry = self._entry(pane_id)
        self._live(pane_id)
        sender = self._sender(entry)
        try:
            reply = self._call([
                "orchestration", "send", "--to", pane_id, "--from", sender,
                "--subject", WAKE_SUBJECT, "--body", pointer, "--type", "handoff", "--full",
            ])
        except HerdrNotFound:
            self._mark_closed(pane_id)
            raise
        result = reply.get("result") or {}
        held = next(
            (w for w in result.get("warnings") or []
             if isinstance(w, dict) and w.get("code") == "recipient_delivery_held"),
            None,
        )
        self.last_receipt = {
            "message_id": (result.get("message") or {}).get("id"),
            "held": held is not None,
            "detail": str((held or {}).get("message") or ""),
        }
        return "held" if held else "pinged"

    # -- card --------------------------------------------------------------

    def _set_card(self, home: dict[str, Any], text: str) -> None:
        args = ["worktree", "set", "--worktree", home["worktree"]]
        if text:
            args += ["--comment", text, "--workspace-status", ATTENTION_STATUS, "--unread"]
        else:
            args += ["--comment", "", "--workspace-status", WORKING_STATUS, "--read"]
        self._call(args)

    def mirror_status(self, workspace_id: str, text: str) -> dict[str, Any]:
        """Show `text` on the card of the folder a Helm space lives in.

        Only a folder Helm registered: a pinned or user-owned workspace is
        never written on. "" clears what Helm set, and nothing else.
        """
        text = " ".join(text.split())[:CARD_COMMENT_LIMIT]
        home_path = self._group_entry("workspace", workspace_id).get("home")
        with self._ledger() as ledger:
            home = dict(ledger["homes"].get(home_path or "") or {})
        if not home.get("owned") or home.get("hidden") or (home.get("mirror") or "") == text:
            return {}
        self._set_card(home, text)
        with self._ledger() as ledger:
            ledger["homes"][home_path]["mirror"] = text
        return {}

    # -- status and close --------------------------------------------------

    def pane_status(self, pane_id: str) -> dict[str, Any]:
        """Alive or not, and what the agent in it is doing when it is alive.

        `terminal wait --for tui-idle` answers at once with Orca's reason when
        the agent sits at a prompt that needs a person (such as
        `agent-trust-workspace`), is satisfied when it is idle, and times out
        while it is busy.
        """
        terminal = self._show(pane_id)
        alive = not terminal.get("orphaned") and terminal.get("connected") is not False
        pane: dict[str, Any] = {
            "pane_id": pane_id,
            "alive": alive,
            "status": "running" if alive else "exited",
        }
        if alive:
            with contextlib.suppress(HerdrUnavailable):
                reply = self._call(
                    ["terminal", "wait", "--terminal", pane_id, "--for", "tui-idle",
                     "--timeout-ms", self.STATUS_WAIT_MS],
                    tolerate=frozenset({"timeout"}),
                )
                wait = (reply.get("result") or {}).get("wait") or {}
                reason = str(wait.get("blockedReason") or "")
                if reason:
                    pane["agent_status"], pane["blocked_reason"] = "blocked", reason
                elif reply.get("ok") is True and wait.get("satisfied") is True:
                    pane["agent_status"] = "idle"
                else:
                    pane["agent_status"] = "working"
        return {"result": {"pane": pane}}

    def pane_close(self, pane_id: str) -> dict[str, Any]:
        try:
            self._show(pane_id)
        except HerdrNotFound:
            return {}
        with contextlib.suppress(HerdrNotFound):
            self._call(["terminal", "close", "--terminal", pane_id])
        self._mark_closed(pane_id)
        return {}

    def tab_close(self, tab_id: str) -> dict[str, Any]:
        for handle in self._group("tab", tab_id):
            self.pane_close(handle)
        return {}

    def workspace_close(self, workspace_id: str) -> dict[str, Any]:
        home = self._group_entry("workspace", workspace_id).get("home")
        try:
            handles = self._group("workspace", workspace_id)
        except HerdrNotFound:
            handles = []
        for handle in handles:
            self.pane_close(handle)
        # Released even when its terminals had already gone on their own.
        self._release_home(home)
        if not handles:
            raise HerdrNotFound(f"no live Helm terminals in workspace {workspace_id!r}")
        return {}

    # Orca reads an agent's state from the terminal itself, so Herdr's
    # agent-presence reports have nothing to update here.
    def pane_report_agent(self, pane_id: str, **_: Any) -> dict[str, Any]:
        return {}

    def pane_release_agent(self, pane_id: str, **_: Any) -> dict[str, Any]:
        return {}

    def pane_report_metadata(self, pane_id: str, **_: Any) -> dict[str, Any]:
        return {}
