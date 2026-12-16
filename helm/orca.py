"""Present Helm's spaces through Orca's terminals.

Orca has worktrees, tabs and terminals, but Helm keeps owning its own
worktrees, so this client uses only Orca terminals: a pane is one Orca
terminal, addressed by the handle Orca returned; a tab and a workspace are
Helm-minted ids, as in the hc client. Orca terminals carry no labels, so
ownership is a ledger in Helm's state directory: a handle and the
incarnation Orca gave it when Helm created it. Anything not in that ledger,
or whose incarnation has changed, is refused.

Orca places a terminal in an Orca workspace, and Helm never registers one.
Terminals go to the workspace of the Orca terminal Helm is running in
(`ORCA_WORKTREE_ID`, which Orca exports in its terminals), or to the one
named by `HELM_ORCA_WORKTREE`, and each starts by `cd`-ing into Helm's own
worktree. Nothing here raises or focuses a window.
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
FORBIDDEN_FLAGS = frozenset({"--focus", "--activate", "--run-hooks", "--all"})
FORBIDDEN_COMMANDS = frozenset({
    ("open",), ("terminal", "switch"), ("terminal", "focus"), ("repo", "add"),
    ("agent", "launch"), ("worktree", "create"), ("worktree", "rm"),
})

#: Orca's answer for a handle it does not know, and for one whose process is
#: gone. Both mean the recorded terminal is over.
GONE_CODES = frozenset({"terminal_handle_stale", "terminal_not_writable", "terminal_not_found"})
RETRY_CODES = frozenset({"runtime_unavailable"})


def orca_executable() -> str | None:
    """The Orca CLI to call: `HELM_ORCA_BIN`, `orca` on PATH, or the app bundle's."""
    explicit = os.environ.get("HELM_ORCA_BIN", "").strip()
    if explicit:
        return explicit if os.access(explicit, os.X_OK) else shutil.which(explicit)
    found = shutil.which("orca")
    if found:
        return found
    return APP_BUNDLE_BIN if os.access(APP_BUNDLE_BIN, os.X_OK) else None


def inside_orca() -> bool:
    """True in a terminal Orca started: Orca exports the terminal's own handle there."""
    return bool(os.environ.get("ORCA_TERMINAL_HANDLE", "").strip())


class OrcaClient:
    presentation = "orca"
    drives_a_terminal = True
    CALL_TIMEOUT = 30.0
    RETRY_SECONDS = 3.0
    KEY_BYTES = {"Enter": "\r", "Escape": "\x1b", "Tab": "\t", "C-c": "\x03"}
    DIRECTIONS = {"right": "vertical", "down": "horizontal"}

    def __init__(self, executable: str | None = None, state_dir: Path | None = None):
        self.executable = executable or orca_executable()
        self.state_dir = Path(state_dir) if state_dir is not None else None
        self._pending_text: dict[str, str] = {}
        self._reachable: bool | None = None
        self._placement: str | None = None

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
        """What a worker's scrubbed environment needs to reach the same Orca."""
        env = {"HELM_PRESENTATION": "orca", "HELM_ORCA_BIN": str(self.executable or "")}
        with contextlib.suppress(HerdrUnavailable):
            env["HELM_ORCA_WORKTREE"] = self._worktree()
        return env

    # -- transport ---------------------------------------------------------

    def _run(self, args: Sequence[str], *, timeout: float | None = None) -> dict[str, Any]:
        args = list(args)
        if FORBIDDEN_FLAGS.intersection(args) or any(
            tuple(args[: len(c)]) == c for c in FORBIDDEN_COMMANDS
        ):
            raise HerdrUnavailable(f"refusing Orca command {' '.join(args[:2])!r}")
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

    # -- ledger ------------------------------------------------------------

    @contextlib.contextmanager
    def _ledger(self) -> Iterator[dict[str, Any]]:
        if self.state_dir is None:
            raise HerdrUnavailable("no Helm state bound to the Orca client")
        path = self.state_dir / "orca-terminals.json"
        lock_path = self.state_dir / "orca-terminals.lock"
        with lock_path.open("a+", encoding="utf-8") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            try:
                ledger = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
                ledger.setdefault("panes", {})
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

    def _mark_closed(self, handle: str) -> None:
        with self._ledger() as ledger:
            entry = ledger["panes"].get(handle)
            if isinstance(entry, dict):
                entry["closed"] = True

    def _show(self, handle: str) -> dict[str, Any]:
        """The live terminal behind an owned handle, refusing a different incarnation."""
        entry = self._entry(handle)
        try:
            reply = self._call(["terminal", "show", "--terminal", handle])
        except HerdrNotFound:
            self._mark_closed(handle)
            raise
        terminal = (reply.get("result") or {}).get("terminal") or {}
        if terminal.get("incarnationId") != entry.get("incarnation"):
            self._mark_closed(handle)
            raise HerdrNotFound(f"Orca terminal {handle!r} is no longer the one Helm started")
        return terminal

    def _live(self, handle: str) -> dict[str, Any]:
        terminal = self._show(handle)
        if terminal.get("orphaned") or terminal.get("connected") is False:
            self._mark_closed(handle)
            raise HerdrNotFound(f"Orca terminal {handle!r} has exited")
        return terminal

    # -- creation ----------------------------------------------------------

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

    @staticmethod
    def _cd(cwd: str | None) -> str:
        return f"cd {shlex.quote(cwd or os.path.expanduser('~'))}"

    @staticmethod
    def _mint(prefix: str) -> str:
        return f"{prefix}-{new_id('x')[-12:].lower()}"

    def _record(self, terminal: dict[str, Any], *, workspace: str, tab: str) -> str:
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
                "created_at": time.time(),
            }
        return str(handle)

    def _create(self, *, workspace: str, tab: str, label: str, cwd: str | None) -> str:
        worktree = self._worktree()
        reply = self._call([
            "terminal", "create", "--worktree", worktree, "--title", label,
            "--command", self._cd(cwd),
        ])
        terminal = (reply.get("result") or {}).get("terminal") or {}
        return self._record(terminal, workspace=workspace, tab=tab)

    def workspace_create(self, label: str, cwd: str | None = None) -> dict[str, Any]:
        workspace_id, tab_id = self._mint("ow"), self._mint("ot")
        pane = self._create(workspace=workspace_id, tab=tab_id, label=label, cwd=cwd)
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
        tab_id = self._mint("ot")
        pane = self._create(workspace=workspace_id, tab=tab_id, label=label, cwd=cwd)
        return {
            "result": {
                "tab": {"tab_id": tab_id, "workspace_id": workspace_id},
                "root_pane": {"pane_id": pane},
            }
        }

    def pane_split(self, pane_id: str, direction: str, cwd: str) -> dict[str, Any]:
        entry = self._entry(pane_id)
        self._live(pane_id)
        reply = self._call([
            "terminal", "split", "--terminal", pane_id,
            "--direction", self.DIRECTIONS.get(direction, "vertical"),
            "--command", self._cd(cwd),
        ])
        result = reply.get("result") or {}
        terminal = result.get("terminal") or result.get("split") or result
        pane = self._record(terminal, workspace=entry["workspace"], tab=entry["tab"])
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
        self._live(pane_id)
        return self._call(["terminal", "set-pane-title", "--terminal", pane_id, "--title", label])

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

    # -- status and close --------------------------------------------------

    def pane_status(self, pane_id: str) -> dict[str, Any]:
        terminal = self._show(pane_id)
        alive = not terminal.get("orphaned") and terminal.get("connected") is not False
        return {
            "result": {
                "pane": {
                    "pane_id": pane_id,
                    "alive": alive,
                    "status": "running" if alive else "exited",
                }
            }
        }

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
        for handle in self._group("workspace", workspace_id):
            self.pane_close(handle)
        return {}

    # Orca reads an agent's state from the terminal itself, so Herdr's
    # agent-presence reports have nothing to update here.
    def pane_report_agent(self, pane_id: str, **_: Any) -> dict[str, Any]:
        return {}

    def pane_release_agent(self, pane_id: str, **_: Any) -> dict[str, Any]:
        return {}

    def pane_report_metadata(self, pane_id: str, **_: Any) -> dict[str, Any]:
        return {}
