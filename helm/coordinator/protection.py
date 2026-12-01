"""The protected-action lifecycle: the authorization, and the acts it gates.

A mixin over `CoordinatorBase`, split out of `core`. This is the strongest
thing Helm does and it was buried mid-file: a hold is one request bound to one
reviewed snapshot, a standing grant is the same answer given in advance for a
class of action, and approve/merge/publish/cleanup/release are the acts that
authorization exists to gate. They are one subject seen from three distances,
so the transition table and the code that decides whether a transition is
legal stay in one file.

What is deliberately NOT here, despite sitting beside it in `core` for a long
time: the worker message protocol, artifact and PR recording, and escalations.
Those were inside the same line range and a range-based cut would have swept
them in -- which is how a module ends up meaning "authorization AND five other
things", the same drift that turned `status` into a second `core`.

Moved verbatim; it imports nothing from `helm.core`.
"""

from __future__ import annotations

import contextlib
import hashlib
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from ..errors import HelmError, SafetyError
from ..git import _git, base_after_merges, shed_adopted_refs
from ..paths import _file_digest, canonical, inside
from ..values import (
    DELIVERED_TASK_STATES,
    HOLD_OPEN_STATUSES,
    HOLD_RESTORABLE_STATUSES,
    HOLD_TASK_STATUS,
    HOLD_TRANSITIONS,
    PROTECTED_ACTIONS,
    WORKTREELESS_ROLES,
    _safe_text,
    _validate_grantable_action,
    _validate_project_id,
    _validate_protected_action,
    new_id,
    now,
    shape_policy,
    task_owns_branch,
)


#: A reviewer's verdict word, read the way the review loop reads it: the first
#: word of its result, past any markdown a model puts in front of it.
_REVIEW_VERDICT = re.compile(r"^[\s>*#\-•]*(APPROVED|CHANGES-REQUESTED)(?=\s|$)")


def _stamp_epoch(value: Any) -> float | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        import datetime as _dt
        return _dt.datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


#: A merge-time rebase replays reviewed commits and nothing else: no project
#: hook runs, no other branch is dragged along by rebase.updateRefs, and no
#: fixup! commit is silently squashed into its target.
_REPLAY_CONFIG = (
    "-c", "core.hooksPath=/dev/null",
    "-c", "rebase.updateRefs=false",
    "-c", "rebase.autoSquash=false",
    "-c", "commit.gpgsign=false",
)
#: One diff rendering for both sides of the comparison, whatever the
#: commander's own git configuration says about colour, renames or drivers.
_PATCH_DIFF = ("--no-ext-diff", "--no-textconv", "--no-color", "--no-renames")


def _git_bytes(cwd: Path, *args: str, stdin: bytes | None = None) -> bytes:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args], input=stdin, capture_output=True
    )
    if proc.returncode != 0:
        detail = proc.stderr.decode(errors="replace").strip() or "git command failed"
        raise HelmError(detail)
    return proc.stdout


def _is_ancestor(cwd: Path, ancestor: str, descendant: str) -> bool:
    return subprocess.run(
        ["git", "-C", str(cwd), "merge-base", "--is-ancestor", ancestor, descendant],
        capture_output=True,
    ).returncode == 0


def _pinned_review_base(cwd: Path, task: dict[str, Any], revision: str) -> str | None:
    """The task's pinned cut point, when it is the base its review diffed from."""
    pinned = str(task.get("base_revision") or "").strip()
    if not pinned:
        return None
    commit = _git(cwd, "rev-parse", "--verify", "--quiet", f"{pinned}^{{commit}}", check=False)
    if not commit or not _is_ancestor(cwd, commit, revision):
        return None
    if base_after_merges(cwd, task, commit):
        return None
    return commit


def _patch_fingerprint(cwd: Path, base: str, tip: str) -> dict[str, Any]:
    """What `base..tip` changes, independent of where it sits.

    Per-commit and whole-range `git patch-id --stable` are what a rebase
    must preserve. patch-id ignores whitespace, so the exact range diff is
    also digested with only its positions removed (blob ids and hunk line
    numbers), which are the parts a moved base legitimately changes.
    """
    log = _git_bytes(cwd, "log", "--reverse", "-p", "--binary", *_PATCH_DIFF, "--format=commit %H", f"{base}..{tip}")
    commits = [
        line.split()[0].decode()
        for line in _git_bytes(cwd, "patch-id", "--stable", stdin=log).splitlines()
    ]
    diff = _git_bytes(cwd, "diff", "--binary", *_PATCH_DIFF, base, tip)
    whole = _git_bytes(cwd, "patch-id", "--stable", stdin=diff).split()
    positionless = re.sub(rb"(?m)^index [^\n]*\n", b"", diff)
    positionless = re.sub(rb"(?m)^@@ -\d+(?:,\d+)? \+\d+(?:,\d+)? @@", b"@@", positionless)
    return {
        "count": int(_git(cwd, "rev-list", "--count", f"{base}..{tip}")),
        "commit_patch_ids": commits,
        "patch_id": whole[0].decode() if whole else "",
        "diff_sha256": hashlib.sha256(positionless).hexdigest(),
    }


def _ignored_collisions(cwd: Path, tip: str) -> list[str]:
    """Ignored untracked files in `cwd` at a path `tip` tracks, which `read-tree -u` would overwrite."""
    # On a case-insensitive checkout `Foo` and `foo` are one file.
    fold = str.casefold if _git(cwd, "config", "--bool", "core.ignorecase", check=False) == "true" else str
    tracked = {fold(path) for path in _git(cwd, "ls-tree", "-r", "--name-only", tip).splitlines()}
    tracked_dirs = {str(parent) for path in tracked for parent in Path(path).parents}
    ignored = _git(cwd, "ls-files", "-o", "-i", "--exclude-standard").splitlines()
    return [
        path for path in ignored
        if fold(path) in tracked or fold(path) in tracked_dirs
        or any(str(parent) in tracked for parent in Path(fold(path)).parents)
    ]


def _replay_onto(cwd: Path, onto: str, old_base: str, tip: str) -> str | None:
    """Rebase `old_base..tip` onto `onto` in a scratch worktree; the new tip, or None on conflict.

    No ref and no task worktree moves here, so a crash or a conflict leaves
    the reviewed branch exactly as it was; the worst residue is a stale
    scratch registration under the system temp directory.
    """
    config = _REPLAY_CONFIG
    if _git(cwd, "var", "GIT_COMMITTER_IDENT", check=False) == "":
        config += ("-c", "user.name=Helm", "-c", "user.email=helm@localhost")
    scratch = Path(tempfile.mkdtemp(prefix="helm-rebase-"))
    tree = scratch / "tree"
    try:
        _git(cwd, *config, "worktree", "add", "--quiet", "--detach", str(tree), tip)
        replay = subprocess.run(
            ["git", "-C", str(tree), *config, "rebase", "--quiet", "--onto", onto, old_base],
            capture_output=True, text=True,
        )
        if replay.returncode == 0:
            return _git(tree, "rev-parse", "HEAD")
        conflicted = _git(tree, "diff", "--name-only", "--diff-filter=U", check=False)
        _git(tree, "rebase", "--abort", check=False)
        if conflicted:
            return None
        raise HelmError(
            "rebase failed without a conflict: "
            + (replay.stderr.strip() or replay.stdout.strip() or "no detail from git")
        )
    finally:
        _git(cwd, "worktree", "remove", "--force", str(tree), check=False)
        shutil.rmtree(scratch, ignore_errors=True)


class ProtectionMixin:
    """Holds, standing grants, and the protected acts they gate."""

    def _snapshot_now(self, task_id: str, *, data: dict[str, Any] | None = None) -> dict[str, Any]:
        """The task's content snapshot from a read-only view, outside any lock."""
        data = self.store.load() if data is None else data
        task = self._task(data, task_id)
        project = self._project(data, task["project_id"])
        return self._snapshot(data, project, task)

    def _authorization_target(
        self, data: dict[str, Any], task: dict[str, Any], snapshot: dict[str, Any]
    ) -> dict[str, Any]:
        """The one task an authorization is about: the task its snapshot binds.

        Read from the binding itself, so the review policy and the bytes an
        authorization covers can never be two different tasks. A snapshot
        scoped to a subject is that subject's branch; any other is the asking
        task's own.
        """
        if snapshot.get("scope") == "subject":
            subject_id = snapshot.get("subject_task_id")
            subject = data.get("tasks", {}).get(subject_id) if subject_id else None
            if subject is None:
                raise SafetyError(
                    f"the authorization is bound to task {subject_id}, which no longer exists"
                )
            return subject
        return task

    def _snapshot(
        self,
        data: dict[str, Any],
        project: dict[str, Any],
        task: dict[str, Any],
        *,
        subject_task_id: str | None = None,
    ) -> dict[str, Any]:
        """Exactly what an authorization is about, by content, or an exception.

        The previous binding hashed the *text* of `git status --porcelain`,
        which is path/status pairs. Rewriting every byte of an already-untracked
        render left that text identical, so the authorization to publish one
        file silently covered a different one -- the common publish case this is
        for. Ignored build outputs were not in it at all.

        So this binds content: the committed revision and tree, the index, the
        full tracked diff against HEAD (staged and unstaged, binary included),
        every untracked path by digest, and every artifact this task declared --
        by artifact id, path and digest -- plus whatever sits under the
        project's declared delivery directories, which is where ignored outputs
        live. Workspace identity is verified first, through the same isolation
        check every other operation uses, so a swapped or missing worktree is a
        refusal rather than an empty binding.
        """
        if task.get("role") in WORKTREELESS_ROLES:
            # A foreman asking to push a worker's branch is asking about THAT
            # branch. Binding its request to the project root's HEAD -- the
            # commander's own checkout -- tied an approval to a revision the
            # request never mentioned, and any fetch or checkout there
            # invalidated a push the commander had just approved. The
            # subject is named on the request and kept on the hold, so every
            # later comparison looks at the same tree.
            subject_id = subject_task_id or (self.task_hold(task) or {}).get("subject_task_id")
            if subject_id:
                subject = data.get("tasks", {}).get(subject_id)
                if subject is None or subject.get("project_id") != project["id"]:
                    raise SafetyError(
                        f"approval subject {subject_id} is not a task of project "
                        f"{project['id']}"
                    )
                if subject.get("role") in WORKTREELESS_ROLES:
                    raise SafetyError(
                        f"approval subject {subject_id} has no worktree of its own to bind to"
                    )
                bound = self._snapshot(data, project, subject)
                bound["scope"] = "subject"
                bound["subject_task_id"] = subject_id
                return bound
            # No checkout and no branch. There is no content to bind, and
            # pretending otherwise would be a fiction; the scope says so
            # explicitly instead of returning nothing and being read as absent.
            root = canonical(project["root"])
            return {
                "scope": "project",
                "project_root": str(root),
                "revision": _git(root, "rev-parse", "HEAD"),
            }
        workspace = self._verify_workspace_record(data, project, task)
        branch = task.get("branch")
        if not branch:
            raise SafetyError(
                f"task {task['id']} has no branch to bind an authorization to"
            )
        head = _git(workspace, "rev-parse", "--abbrev-ref", "HEAD").strip()
        if head != branch:
            raise SafetyError(
                f"task worktree is on {head}, not its own branch {branch}; "
                "refusing to bind an authorization to it"
            )
        untracked = [
            entry
            for entry in _git(
                workspace, "ls-files", "--others", "--exclude-standard", "-z"
            ).split("\0")
            if entry
        ]
        artifacts = sorted(
            (
                {
                    "id": artifact["id"],
                    "path": artifact["path"],
                    "digest": self._content_digest(workspace / artifact["path"]),
                }
                for artifact in data.get("artifacts", [])
                if artifact.get("task_id") == task["id"] and artifact.get("path")
            ),
            key=lambda entry: entry["id"],
        )
        delivered: list[dict[str, str]] = []
        for folder in self._discovery_settings(canonical(project["root"])).get("deliver", []):
            source = workspace / folder
            if not source.is_dir():
                continue
            for found in sorted(source.rglob("*")):
                if found.is_file():
                    delivered.append({
                        "path": found.relative_to(workspace).as_posix(),
                        "digest": self._content_digest(found),
                    })
        return {
            "scope": "workspace",
            "workspace": str(workspace),
            "branch": branch,
            "branch_tip": _git(workspace, "rev-parse", f"refs/heads/{branch}").strip(),
            "revision": _git(workspace, "rev-parse", "HEAD").strip(),
            "tree": _git(workspace, "rev-parse", "HEAD^{tree}").strip(),
            "index": hashlib.sha256(
                _git(workspace, "ls-files", "--stage", "-z").encode("utf-8")
            ).hexdigest(),
            # Content, not status: every tracked byte that differs from HEAD,
            # staged or not, in one comparable digest.
            "diff": hashlib.sha256(
                _git(workspace, "diff", "HEAD", "--binary").encode(
                    "utf-8", errors="surrogateescape"
                )
            ).hexdigest(),
            "untracked": [
                {"path": path, "digest": self._content_digest(workspace / path)}
                for path in sorted(untracked)
            ],
            "artifacts": artifacts,
            "delivered": delivered,
        }
    #: What a snapshot records but an authorization is NOT bound to. Declared
    #: artifacts are outputs *about* the work, not the work: filing evidence is
    #: what a careful worker does while it waits for an approval, and waiting is
    #: exactly when it has the time. Binding them made that behaviour cancel the
    #: authorization it was waiting on -- observed twice in ten minutes on one
    #: push, same commit both times, only the artifact count moving 3 -> 6 --
    #: and it can loop: each refusal prompts a report, each report invalidates
    #: the next approval. Their FILES are still covered, by `diff` when tracked,
    #: `untracked` when not, and `delivered` when they sit in a declared
    #: delivery folder. What leaves the binding is the declaration.
    _UNBOUND_SNAPSHOT_KEYS = ("artifacts",)

    #: Each comparable part of a snapshot and how to say it moved. Ordered from
    #: the coarsest change to the finest, so a refusal leads with the thing a
    #: reader would look at first.
    _SNAPSHOT_COMPONENTS: tuple[tuple[str, str], ...] = (
        ("revision", "the commit"),
        ("branch_tip", "the branch tip"),
        ("tree", "the committed tree"),
        ("index", "the staged index"),
        ("diff", "the tracked changes in the working tree"),
        ("untracked", "the untracked files"),
        ("delivered", "the delivery outputs"),
    )

    @classmethod
    def _binding_of(cls, snapshot: dict[str, Any] | None) -> dict[str, Any]:
        """A snapshot reduced to the parts an authorization compares by equality.

        Artifacts are excluded here and compared by `_artifacts_intact`
        instead, because the rule for them is not equality -- see there.
        """
        return {
            key: value
            for key, value in (snapshot or {}).items()
            if key not in cls._UNBOUND_SNAPSHOT_KEYS
        }

    @staticmethod
    def _artifacts_intact(
        approved: dict[str, Any] | None, current: dict[str, Any] | None
    ) -> bool:
        """Does every artifact the commander was shown still have those bytes?

        THE DECLARATION AND THE CONTENT ARE DIFFERENT FACTS, and binding them
        together was wrong in both directions.

        Binding the whole artifact list by equality made FILING evidence
        cancel the approval it was waiting on: the list grew, the snapshot
        differed, the authorization died. That is the behaviour the rest of
        Helm asks for, punished.

        But dropping the list entirely -- the first fix -- reopened the exact
        hole the content binding exists to close. An IGNORED file outside a
        declared delivery folder is invisible to every other component: `git
        ls-files --others --exclude-standard` skips it and `git diff HEAD`
        never sees it. So an agent could declare one as an artifact, have the
        commander approve a publish, then rewrite every byte of it, and
        `action-start` would re-hash a snapshot that had not changed. That is
        the failure the original binding comment describes almost word for
        word: "the authorization to publish one file silently covered a
        different one".

        So the rule is neither equality nor absence. Every artifact present
        when the commander decided must still be there with the same digest;
        artifacts added since are ignored. Filing evidence stays free, and
        tampering with approved evidence still refuses.
        """
        was = {
            entry.get("id"): entry.get("digest")
            for entry in ((approved or {}).get("artifacts") or [])
        }
        if not was:
            return True
        now = {
            entry.get("id"): entry.get("digest")
            for entry in ((current or {}).get("artifacts") or [])
        }
        # A missing id is a DELETED artifact, and it fails the same way a
        # rewritten one does: what the commander approved is no longer there.
        return all(artifact in now and now[artifact] == digest
                   for artifact, digest in was.items())

    @classmethod
    def _snapshot_difference(
        cls, approved: dict[str, Any] | None, current: dict[str, Any] | None
    ) -> str:
        """What moved between two snapshots, in words a reader can act on.

        The refusal used to print the requested revision and the current one,
        which are IDENTICAL in the common case -- the tree moved, not the
        commit. A reader is then sent to compare two matching hashes and
        concludes the refusal is wrong; it cost a full investigation to find
        36 files staged in the index. A correct refusal that misdescribes
        itself teaches people to distrust correct refusals.
        """
        approved = approved or {}
        current = current or {}
        moved: list[str] = []
        for key, phrase in cls._SNAPSHOT_COMPONENTS:
            before, after = approved.get(key), current.get(key)
            if before == after:
                continue
            if isinstance(before, list) or isinstance(after, list):
                count_before = len(before or [])
                count_after = len(after or [])
                if count_before != count_after:
                    moved.append(f"{phrase} ({count_before} -> {count_after})")
                else:
                    moved.append(f"{phrase} (same count, different contents)")
            else:
                moved.append(phrase)
        if not cls._artifacts_intact(approved, current):
            # Named specifically, because "an artifact changed" sends a reader
            # somewhere completely different from "the working tree changed".
            was = {e.get("id"): e.get("digest") for e in (approved.get("artifacts") or [])}
            now = {e.get("id"): e.get("digest") for e in (current.get("artifacts") or [])}
            gone = [a for a in was if a not in now]
            rewritten = [a for a in was if a in now and now[a] != was[a]]
            if rewritten:
                moved.append(
                    f"the contents of {len(rewritten)} approved artifact(s)"
                )
            if gone:
                moved.append(f"{len(gone)} approved artifact(s) no longer declared")
        for key in set(approved) | set(current):
            if key in dict(cls._SNAPSHOT_COMPONENTS) or key in cls._UNBOUND_SNAPSHOT_KEYS:
                continue
            if approved.get(key) != current.get(key):
                moved.append(str(key))
        if not moved:
            return "nothing this authorization binds"
        return ", ".join(moved)

    def _hold_history(self, task: dict[str, Any]) -> list[dict[str, Any]]:
        holds = task.get("holds")
        if not isinstance(holds, list):
            holds = []
            task["holds"] = holds
        return holds
    def task_hold(self, task: dict[str, Any]) -> dict[str, Any] | None:
        """The task's open hold, or None. History is never overwritten."""
        for hold in reversed(self._hold_history(task)):
            if hold.get("status") in HOLD_OPEN_STATUSES:
                return hold
        return None
    def latest_hold(self, task: dict[str, Any]) -> dict[str, Any] | None:
        history = self._hold_history(task)
        return history[-1] if history else None
    def _move_hold(
        self,
        data: dict[str, Any],
        project: dict[str, Any],
        task: dict[str, Any],
        hold: dict[str, Any],
        event: str,
        *,
        detail: str = "",
        payload: dict[str, Any] | None = None,
        worker: dict[str, Any] | None = None,
        message_kind: str = "",
    ) -> dict[str, Any]:
        """The only way a hold changes state, and the only place task status follows.

        Every route is in `HOLD_TRANSITIONS`. A movement that is not written
        there is a bug in the caller, not a state to fall into: five call sites
        each doing their own local update is how a failed task kept a live hold
        that could then be released back into `running`.
        """
        current = str(hold.get("status"))
        target = HOLD_TRANSITIONS.get((current, event))
        if target is None:
            raise SafetyError(
                f"hold {hold.get('id')} cannot {event} from {current}"
            )
        hold["status"] = target
        hold.setdefault("history", []).append(
            {"at": now(), "event": event, "from": current, "to": target, "detail": detail}
        )
        if target not in HOLD_OPEN_STATUSES:
            hold["closed_at"] = now()
        implied = HOLD_TASK_STATUS.get(target)
        if implied:
            task["status"] = implied
        if message_kind:
            self._message(
                data,
                project,
                task,
                worker,
                message_kind,
                detail,
                {"hold_id": hold["id"], "hold_status": target, **(payload or {})},
            )
        return hold
    def _abandon_open_hold(
        self,
        data: dict[str, Any],
        project: dict[str, Any],
        task: dict[str, Any],
        reason: str,
    ) -> None:
        """Let go of a hold nobody can act on, whatever ended the task.

        Keyed on the task no longer being answerable rather than on how it said
        so: abandonment used to depend on the message *kind*, so `--status
        failed` left a waiting hold behind that a later release resurrected
        into `running`.
        """
        hold = self.task_hold(task)
        if hold is None:
            return
        self._move_hold(
            data, project, task, hold, "abandon",
            detail=f"Approval hold abandoned: {reason}",
            message_kind="approval-abandoned",
        )
        if task["status"] == "approval-needed":
            # Nothing is waiting on a human any more, and a task parked in
            # `approval-needed` with no answerable hold is residue: cleanup
            # refuses it and no round can reopen it. Failed is the honest,
            # cleanable, retryable state, and its log is still the evidence.
            # Not the status it asked from: that depends on whether the exit
            # or the request was recorded first, and the two orders must end
            # in the same place.
            task["status"] = "failed"

    @staticmethod
    def _status_after_hold(hold: dict[str, Any]) -> str | None:
        """The settled status a task asked from, if it had one."""
        prior = hold.get("prior_status")
        return prior if prior in HOLD_RESTORABLE_STATUSES else None

    def _fulfil_branch_holds(
        self,
        data: dict[str, Any],
        project: dict[str, Any],
        task: dict[str, Any],
        *,
        branch: str,
        remote: str,
        tip: str | None = None,
    ) -> list[tuple[str, str]]:
        """Close every unspent push or publish request for a branch that just landed.

        A request released and then overtaken -- the root pushed the branch
        itself -- stayed `authorized-pending-delivery` for good, since only
        the asking session's action-start moves it, and that session had no
        reason to run it. `helm pending` kept it on the commander's list for
        hours, and the task sat in `approval-needed`.

        Matches the task's own hold and any lead's hold whose subject is this
        task, and only when the commit pushed is the one the request was
        about: a request bound to another commit asked about work this push
        did not deliver. An in-flight hold is left alone: its worker is acting
        now.
        """
        closed: list[tuple[str, str]] = []
        for holder in data.get("tasks", {}).values():
            if holder.get("project_id") != project["id"]:
                continue
            hold = self.task_hold(holder)
            if hold is None or hold.get("action") not in self._BRANCH_ACTIONS:
                continue
            if hold.get("status") not in {"waiting", "authorized-pending-delivery"}:
                continue
            about = hold.get("subject_task_id") or holder["id"]
            if about != task["id"]:
                continue
            asked_tip = (hold.get("snapshot") or {}).get("branch_tip")
            if tip and asked_tip and asked_tip != tip:
                continue
            self._move_hold(
                data, project, holder, hold, "fulfil",
                detail=(
                    f"Approval request closed: {branch} was pushed to {remote} by "
                    "the root, so there is nothing left to authorize"
                ),
                message_kind="status",
            )
            if holder.get("status") == "approval-needed":
                # A session still live goes on working; one that has ended
                # leaves finished work, which the push just published.
                asker = data.get("workers", {}).get(str(hold.get("worker_id") or "")) or {}
                holder["status"] = (
                    "running" if asker.get("status") == "running"
                    else self._status_after_hold(hold) or "completed"
                )
            closed.append((holder["id"], hold["id"]))
        return closed

    def abandon_unreachable_authorizations(self) -> list[str]:
        """Abandon released holds whose asking session has ended. Returns task ids.

        An authorization is spent only by the session that asked, at
        `action-start`. Once that session is gone nothing can spend it, and
        the hold sat open with the task in `approval-needed` indefinitely. A
        hold still `waiting` is left for `helm approval repair`: the decision
        is still the commander's to make. Run by the watchdog.
        """
        abandoned: list[tuple[str, str, str]] = []
        with self.store.locked() as data:
            for task in data.get("tasks", {}).values():
                hold = self.task_hold(task)
                if hold is None or hold.get("status") != "authorized-pending-delivery":
                    continue
                worker = data.get("workers", {}).get(str(hold.get("worker_id") or ""))
                if worker is not None and worker.get("status") == "running":
                    continue
                project = data.get("projects", {}).get(task.get("project_id"))
                if project is None:
                    continue
                self._abandon_open_hold(
                    data, project, task,
                    f"its session ({hold.get('worker_id')}) ended before it used the "
                    f"{hold.get('action')} authorization",
                )
                abandoned.append((project["id"], task["id"], hold["id"]))
        # The commander's item for each, closed once the decision is recorded.
        for project_id, task_id, hold_id in abandoned:
            with contextlib.suppress(HelmError, OSError):
                self.resolve_project_action_items(project_id, hold_id)
            self._settle_request_report(project_id, task_id, "abandoned")
        return [task_id for _project_id, task_id, _hold_id in abandoned]
    def withdraw_task_hold(self, worker_id: str, *, reason: str = "") -> dict[str, Any]:
        """Let a session take back its own unspent approval request.

        Every other way out of an open hold costs a root intervention, and the
        one that exists -- `helm approval repair` -- abandons the hold and
        FAILS the task, including tasks whose work was in fact delivered. So a
        worker told to stand down while holding an unspent request had nothing
        it could do and no way to say so.

        The asymmetry this corrects: Helm is strict about the HARMLESS
        direction. Spending an authorization is the dangerous one and stays
        with the root, at `release` and again at `action-start`. Withdrawing a
        *request* authorizes nothing -- it leaves strictly less permission than
        before -- so the session that asked may take it back.

        Two bounds. Only the session that asked, or the root, may withdraw:
        another agent cancelling a pending decision is a way to make a
        commander's answer land on nothing. And never an `in-flight` hold --
        the action may already be happening, and abandoning that record would
        hide it. That one still needs its outcome reported.
        """
        identity = self.caller_identity()
        with self.store.locked() as data:
            worker = data.get("workers", {}).get(worker_id)
            if worker is None:
                raise HelmError(f"unknown worker: {worker_id}")
            if identity["role"] != "root" and identity.get("worker_id") != worker_id:
                raise SafetyError(
                    f"only {worker_id} or the root may withdraw its approval request; "
                    f"this command was identified as {identity.get('worker_id') or 'the root'}"
                )
            task = self._task(data, worker["task_id"])
            project = self._project(data, task["project_id"])
            hold = self.task_hold(task)
            if hold is None:
                raise HelmError(f"task {task['id']} has no open approval request")
            if hold.get("worker_id") != worker_id:
                raise SafetyError(
                    f"hold {hold['id']} was asked for by {hold.get('worker_id')}, "
                    f"not by {worker_id}"
                )
            if hold["status"] == "in-flight":
                raise SafetyError(
                    f"hold {hold['id']} is in flight: the authorized {hold['action']} "
                    "may already have happened, so it is reported, not withdrawn. "
                    "Push a result with its receipts, or a question saying what went wrong."
                )
            self._move_hold(
                data, project, task, hold, "abandon",
                detail=(
                    f"Approval request for {hold['action']} withdrawn by {worker_id}"
                    + (f": {_safe_text(reason).strip()}" if reason else "")
                ),
                payload={"withdrawn_by": worker_id},
                worker=worker,
                message_kind="approval-abandoned",
            )
            if task["status"] == "approval-needed":
                # It is answerable again: nothing is waiting on a human, and the
                # session is still live and still holding the work.
                task["status"] = "running"
            return {
                "task_id": task["id"],
                "hold_id": hold["id"],
                "action": hold["action"],
                "task_status": task["status"],
            }

    def _branch_tip(self, data: dict[str, Any], task: dict[str, Any]) -> str | None:
        """The commit a task's own branch points at now, or None."""
        branch = task.get("branch")
        project = data.get("projects", {}).get(task.get("project_id"))
        if not branch or project is None:
            return None
        tip = _git(
            canonical(project["root"]), "rev-parse", "--verify", "--quiet",
            f"refs/heads/{branch}", check=False,
        ).strip()
        return tip or None

    def _pinned_review_tip(
        self, data: dict[str, Any], reviewed_id: str, review_tip: str | None
    ) -> str | None:
        """The commit a new reviewer task reviews: the one named, or the branch now.

        The review loop names the commit it built the diff from. A reviewer
        created any other way reviews the branch as it stands at creation --
        still a commit fixed before the reviewer reads anything, which is the
        property that matters. Naming a commit other than the branch's is the
        review loop's alone: the root's, or the lead's driving the reviewed
        task -- never the author's.
        """
        if review_tip is not None:
            review_tip = str(review_tip).strip().lower()
            if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", review_tip):
                raise HelmError("a review tip must be a full commit id")
            self._require_review_driver(
                data, reviewed_id, "naming the commit a reviewer judges"
            )
            return review_tip
        reviewed = data.get("tasks", {}).get(reviewed_id)
        return self._branch_tip(data, reviewed) if reviewed else None

    def _require_review_driver(
        self, data: dict[str, Any], reviewed_id: str, action: str
    ) -> str:
        """Refuse anyone but the root or the lead driving `reviewed_id`.

        Naming the commit a reviewer is judging decides which bytes its
        verdict approves. An author that could name it could have a genuine
        approval of A recorded against its own unreviewed B, so only the side
        that runs the review loop may: the root, or the lead that drives the
        reviewed task. Returns who did it, for the record.
        """
        identity = self.caller_identity()
        if identity["role"] == "root":
            return "root"
        caller = data.get("workers", {}).get(identity.get("worker_id") or "") or {}
        driver = (
            self.driver_of_task(reviewed_id, data=data)
            if identity["role"] == "foreman" else None
        )
        if driver is not None and caller.get("task_id") and driver.get("task_id") == caller.get("task_id"):
            return str(identity["worker_id"])
        raise SafetyError(
            f"{action} refused: only the root or the lead driving task {reviewed_id} "
            "names the commit its reviewer judges. This caller was identified as "
            f"{identity['role']} {identity.get('worker_id') or ''} by {identity['evidence']}."
        )

    @staticmethod
    def _current_review_round(task: dict[str, Any]) -> dict[str, Any] | None:
        """The review round this reviewer task was last handed, or None."""
        rounds = task.get("review_rounds") or []
        return rounds[-1] if rounds else None

    #: What Helm issues as a review round's episode, and all it accepts back.
    REVIEW_EPISODE = re.compile(r"rv-[0-9a-f]{12}")

    @staticmethod
    def new_review_episode() -> str:
        """A fresh identifier for one review round's handoff."""
        return new_id("rv")

    def _review_result_round(
        self, task: dict[str, Any], payload: dict[str, Any]
    ) -> tuple[str, dict[str, Any] | None]:
        """Which round of `task` a reviewer's result answers, and how it binds.

        A kept reviewer is asked again in the same session, so arrival order
        says nothing about which question a result answers: a retried push of
        round one's verdict can land after round two was handed off. Each
        round is therefore issued an episode, the handoff names it, and the
        result names it back. Returns one of:

        - ("bound", round): the result answers the round still waiting on it.
        - ("duplicate", round): that round already has its verdict.
        - ("stale", round-or-None): it names a round already closed, one this
          task never issued, or none at all once there is more than one
          round it could be -- it answers nothing current.
        - ("legacy", round-or-None): a reviewer recorded before episodes; the
          current round, as before.

        With only one round ever issued, a result that names none can answer
        nothing else, so it binds there.
        """
        rounds = task.get("review_rounds") or []
        current = rounds[-1] if rounds else None
        if current is None or not current.get("episode"):
            return "legacy", current
        named = str((payload or {}).get("review_episode") or "").strip()
        if named:
            target = next((r for r in rounds if r.get("episode") == named), None)
        elif len(rounds) == 1:
            target = current
        else:
            return "stale", None
        if target is None or target is not current:
            return "stale", target
        if current.get("result"):
            return "duplicate", current
        return "bound", current

    def _record_review_base(self, task_id: str, review_tip: str, review_base: str) -> str:
        """Record the commit a review round of `task_id` diffed `review_tip` from.

        Only the review knows what its reviewer was shown: `review_base...tip`,
        whose left side is the merge-base taken here, at review time. Approval
        reads it back rather than re-deriving it from refs that may have moved
        since. Keyed by the reviewed commit; a later review of the same commit
        replaces the earlier one.
        """
        with self.store.locked() as data:
            task = self._task(data, task_id)
            self._require_review_driver(data, task_id, "recording what a review diffed")
            base = _git(
                Path(task["workspace"]), "merge-base", review_base, review_tip, check=False
            ).strip()
            task.setdefault("review_bases", {})[review_tip] = base or None
            return base

    def _open_review_round(self, reviewer_task_id: str, review_tip: str) -> dict[str, Any]:
        """Hand a kept reviewer its next round: one new, immutable commit.

        Only the review loop calls this, between a round's verdict and the
        message that asks for the next one, and only for the root or the lead
        driving the reviewed task. A round already handed off is never moved:
        while it has no verdict, the verdict it is about to produce belongs to
        the commit it was handed, so a new round cannot open over it. Each
        round is appended, never edited, and is issued its own episode: the
        handoff names it, and a result fills this round only by naming it
        back (see `_review_result_round`).
        """
        review_tip = str(review_tip).strip().lower()
        if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", review_tip):
            raise HelmError("a review tip must be a full commit id")
        with self.store.locked() as data:
            task = self._task(data, reviewer_task_id)
            if task.get("role") != "reviewer" or not task.get("reviews"):
                raise HelmError(f"task {reviewer_task_id} is not a reviewer task")
            opened_by = self._require_review_driver(
                data, str(task["reviews"]), "moving a reviewer to a new commit"
            )
            rounds = task.setdefault("review_rounds", [])
            if not rounds and task.get("review_tip"):
                # A reviewer created before rounds were recorded: its first
                # round is the commit it was pinned to at creation.
                rounds.append({
                    "round": 1, "tip": task["review_tip"],
                    "handed_off_at": task.get("created_at"), "opened_by": None,
                    "result": None,
                })
            current = self._current_review_round(task)
            if current is not None and not current.get("result"):
                raise SafetyError(
                    f"reviewer task {reviewer_task_id} was handed round "
                    f"{current['round']} at {str(current.get('tip'))[:12]} and has not "
                    "given its verdict; that round's commit cannot be moved"
                )
            episode = {
                "round": len(rounds) + 1,
                "tip": review_tip,
                "episode": self.new_review_episode(),
                "handed_off_at": now(),
                "opened_by": opened_by,
                "result": None,
            }
            rounds.append(episode)
            task["review_tip"] = review_tip
            return dict(episode)

    def _review_verdicts(
        self, data: dict[str, Any], task: dict[str, Any]
    ) -> list[tuple[str, str | None]]:
        """Every reviewer result for this task, oldest first, as (verdict, reviewed tip)."""
        reviewers = {
            other["id"]
            for other in data.get("tasks", {}).values()
            if other.get("role") == "reviewer" and other.get("reviews") == task["id"]
        }
        verdicts = []
        for message in data.get("messages", []):
            if message.get("task_id") not in reviewers or message.get("kind") != "result":
                continue
            match = _REVIEW_VERDICT.match(str(message.get("text") or "").strip().upper())
            verdicts.append((
                match.group(1) if match else "NO-VERDICT",
                (message.get("payload") or {}).get("reviewed_tip"),
            ))
        return verdicts

    def _review_passed(
        self, data: dict[str, Any], task: dict[str, Any], tip: str | None
    ) -> bool:
        """Whether the latest review of exactly this tip said APPROVED."""
        if not tip:
            return False
        at_tip = [
            verdict for verdict, reviewed in self._review_verdicts(data, task)
            if reviewed == tip
        ]
        return bool(at_tip) and at_tip[-1] == "APPROVED"

    def _review_refusal(
        self, data: dict[str, Any], task: dict[str, Any], tip: str | None, action: str
    ) -> str | None:
        """Why this task's branch may not leave the machine unreviewed, or None.

        Nothing in code checked for a review before a push: a lead could ask,
        the commander could release, and the branch reached the remote with no
        independent reader. Every shape owes one, and a project that declined
        review declines it here too. The review must cover the tip being sent
        -- an approval of an earlier commit says nothing about the ones added
        since. A task that skipped its gates as small and has been re-shaped
        owes those gates first.
        """
        waived = self._gate_waiver_refusal(task)
        if waived is not None:
            return waived
        if not shape_policy(task).get("review_required"):
            return None
        project = data.get("projects", {}).get(task.get("project_id"))
        if project is None or not self._project_wants_review(project):
            return None
        if self._review_passed(data, task, tip):
            return None
        verdicts = self._review_verdicts(data, task)
        shown = (tip or "")[:12] or "(no branch tip)"
        if not verdicts:
            missing = "no review has been run on it"
        elif verdicts[-1][0] != "APPROVED":
            missing = f"its latest review returned {verdicts[-1][0]}"
        elif verdicts[-1][1]:
            missing = f"its approved review covered {verdicts[-1][1][:12]}, not this tip"
        else:
            missing = "its approved review recorded no tip, so it covers none"
        return (
            f"task {task['id']} is shaped {task.get('shape') or 'standard'}, so its "
            f"branch needs an independent APPROVED review of tip {shown} before a "
            f"{action}; {missing}. Run: helm review {task['id']}"
        )

    @staticmethod
    def _gate_waiver_refusal(task: dict[str, Any]) -> str | None:
        """Why a task that skipped its gates as small may not be delivered now, or None.

        The root's small task skips the requirement/solution pair on the
        strength of its shape. A re-shape away from small says that premise
        was wrong, so the pair it skipped is owed on the task itself, and a
        later re-shape back to small does not discharge it.
        """
        waiver = task.get("gate_waiver")
        if not waiver or ((task.get("shape") or "standard") == "small" and not waiver.get("voided_at")):
            return None
        gates = task.get("gates") or {}
        owed = [
            gate_type for gate_type in ("requirement", "solution")
            if not ((gates.get(gate_type) or {}).get("confirmed_at") or (gates.get(gate_type) or {}).get("skipped"))
        ]
        if not owed:
            return None
        return (
            f"task {task['id']} skipped the requirement/solution gates because it was "
            f"shaped small, and it is now shaped {task.get('shape')}; the {' and '.join(owed)} "
            f"gate{'s are' if len(owed) > 1 else ' is'} owed before it is delivered: "
            f"helm gate propose {task['id']} --type <requirement|solution> --text '...', "
            f"then helm gate decide {task['id']} --type <requirement|solution> --confirm|--skip"
        )

    #: Protected actions that send a branch somewhere. From a role with no
    #: branch of its own they are always about another task's.
    _BRANCH_ACTIONS = frozenset({"push", "publish"})

    @staticmethod
    def _only_authorized_task(task: dict[str, Any]) -> str | None:
        """The one task a lead's gate pairs authorized, or None when not exactly one.

        A lead that drove exactly one state-changing task can only mean that
        task's branch. Two or more is a question Helm does not answer for it.
        """
        gates = task.get("gates") or {}
        authorized = set(gates.get("spent") or {})
        if gates.get("bound_task_id"):
            authorized.add(gates["bound_task_id"])
        return next(iter(authorized)) if len(authorized) == 1 else None

    def _hold_target(
        self, task: dict[str, Any], snapshot: dict[str, Any]
    ) -> tuple[str, str]:
        """What a hold would act on, normalized so two requests can be compared.

        A request bound to a branch -- a worker's own, or the one a lead names
        with --subject -- targets that task. A lead's request with no branch to
        bind is scoped to the lead itself: nothing recorded says which resource
        it means, and guessing would refuse requests that were never the same.
        """
        if snapshot.get("scope") == "subject" and snapshot.get("subject_task_id"):
            return ("task", str(snapshot["subject_task_id"]))
        if snapshot.get("scope") == "project":
            return ("lead", str(task["id"]))
        return ("task", str(task["id"]))

    def _duplicate_open_hold(
        self,
        data: dict[str, Any],
        project: dict[str, Any],
        task: dict[str, Any],
        action: str,
        snapshot: dict[str, Any],
    ) -> tuple[dict[str, Any], dict[str, Any]] | None:
        """Another task's open hold for the same action on the same target, if any.

        A lead and the worker it drives both asked for one upload, and
        releasing both would have performed it twice. "Same" is narrow on
        purpose: the same project, the same action and the same normalized
        target (see `_hold_target`). A different branch, a different action or
        a project-scoped lead request never matches, so nothing that could be a
        separate action is refused. Only this project's tasks are read.
        """
        target = self._hold_target(task, snapshot)
        for other in data.get("tasks", {}).values():
            if other.get("id") == task["id"] or other.get("project_id") != project["id"]:
                continue
            holds = other.get("holds")
            # Read, never initialized: `task_hold` would write an empty
            # history onto every task this scan merely looked at.
            for other_hold in holds if isinstance(holds, list) else ():
                if other_hold.get("status") not in HOLD_OPEN_STATUSES:
                    continue
                if other_hold.get("action") != action:
                    continue
                if self._hold_target(other, other_hold.get("snapshot") or {}) == target:
                    return other, other_hold
        return None

    def _hold_request(
        self,
        data: dict[str, Any],
        project: dict[str, Any],
        task: dict[str, Any],
        worker: dict[str, Any],
        message: dict[str, Any],
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        """Open, or restate, the pause a worker's `approval-needed` push asks for.

        Every hold names an exact action. An unspecified request used to be
        stored as an empty string, and release then accepted whichever action
        the commander happened to type -- a request for nothing authorizing a
        `delete`. `merge` is refused here rather than at release, because a
        worker cannot perform Helm's merge at all: it finishes and reports, and
        the branch is reviewed through `helm task approve`.

        A repeat of the same unanswered request restates it. Anything else while
        a hold is open is refused, so a live authorization cannot be replaced by
        a different request and lose its state and outcome linkage.
        """
        action = payload.get("action")
        if action not in PROTECTED_ACTIONS:
            raise HelmError(
                "an approval request must name the exact protected action with "
                f"--action (one of {', '.join(sorted(PROTECTED_ACTIONS - {'merge'}))})"
            )
        if action == "merge":
            raise HelmError(
                "merging is Helm's own operation and no worker performs it: "
                "finish and report your result, and the branch is reviewed with "
                "helm task approve before Helm merges it"
            )
        subject_task_id = payload.get("subject") or None
        if subject_task_id is not None and not isinstance(subject_task_id, str):
            raise HelmError("--subject names one task id")
        if task.get("role") not in WORKTREELESS_ROLES and subject_task_id is not None:
            # A task with a branch of its own is only ever asking about that
            # branch: its snapshot binds its own checkout, whatever it names.
            # Accepting another task here let the review check read the
            # subject while the authorization bound this task's bytes -- so
            # naming an exempt small task waved through an unreviewed branch.
            if subject_task_id != task["id"]:
                raise HelmError(
                    f"--subject is for a lead asking about another task's branch; a "
                    f"{task.get('role') or 'worker'} task's request is about its own "
                    f"branch only, so drop --subject {subject_task_id}"
                )
            subject_task_id = None
        if (
            task.get("role") in WORKTREELESS_ROLES
            and action in self._BRANCH_ACTIONS
            and subject_task_id is None
        ):
            subject_task_id = self._only_authorized_task(task)
            if subject_task_id is None:
                # Binding to the project root's HEAD bound nothing about the
                # branch actually pushed: the release then covered whatever
                # branch the lead went on to push.
                raise HelmError(
                    f"a {action} from a {task.get('role')} is about another task's "
                    "branch, and this role has none of its own: name that task with "
                    "--subject <task-id> so the authorization binds to its branch "
                    "and tip"
                )
        snapshot = self._snapshot(data, project, task, subject_task_id=subject_task_id)
        if action in self._BRANCH_ACTIONS:
            # Asked before the commander is: a release they cannot safely give
            # should not reach them as a question at all.
            refusal = self._review_refusal(
                data, self._authorization_target(data, task, snapshot),
                snapshot.get("branch_tip"), action,
            )
            if refusal is not None:
                raise SafetyError(refusal)
        duplicate = self._duplicate_open_hold(data, project, task, action, snapshot)
        if duplicate is not None:
            other_task, other_hold = duplicate
            raise SafetyError(
                f"task {other_task['id']} already has a {other_hold['status']} hold "
                f"({other_hold['id']}) for {action} on the same target, raised by "
                f"worker {other_hold.get('worker_id')}. Releasing both would perform "
                f"the {action} twice, so this request is refused: let that hold carry "
                "it, or withdraw it there first and ask again here."
            )
        open_hold = self.task_hold(task)
        # What the task was before it paused, so a hold that ends without
        # failing the work can hand it back. A request superseding an earlier
        # one inherits that one's, since the task was already paused.
        prior_status = task.get("status")
        if prior_status == "approval-needed":
            prior_status = (self.latest_hold(task) or {}).get("prior_status")
        if open_hold is not None:
            if open_hold["status"] != "waiting" or open_hold["action"] != action:
                raise HelmError(
                    f"task {task['id']} already has a {open_hold['status']} hold for "
                    f"{open_hold['action']} ({open_hold['id']}); resolve it before "
                    "asking for something else"
                )
            if open_hold.get("snapshot") == snapshot:
                # The same unanswered request, unchanged. One thing for the
                # commander to decide, not two.
                return self._move_hold(
                    data, project, task, open_hold, "restate",
                    detail=f"Approval request restated: {action}",
                    worker=worker,
                )
            # Same action, different work. Refreshing the old hold in place
            # would let a request the commander is already reading change
            # underneath them, so the old one is superseded visibly and this
            # becomes a new request with its own id and its own snapshot.
            self._move_hold(
                data, project, task, open_hold, "abandon",
                detail=(
                    f"Superseded: the {action} request was restated for different "
                    "work, so the earlier one no longer describes anything"
                ),
                worker=worker,
                message_kind="approval-abandoned",
            )
        hold = {
            "id": new_id("h"),
            "status": "waiting",
            "action": action,
            "worker_id": worker["id"],
            "message_id": message["id"],
            "text": _safe_text(message.get("text", ""))[:900],
            "requested_at": now(),
            "prior_status": prior_status,
            # The exact state being asked about. Bound now, compared later, and
            # never silently replaced: this is what the commander is deciding.
            "snapshot": snapshot,
            "subject_task_id": subject_task_id,
            "authorization": None,
            "delivery": {"attempts": 0, "delivered_at": None, "acknowledged_at": None},
            "outcome": {"started_at": None, "receipts": [], "reported_at": None},
            "history": [{"at": now(), "event": "request", "from": None, "to": "waiting",
                         "detail": f"Approval requested: {action}"}],
        }
        self._hold_history(task).append(hold)
        task["status"] = "approval-needed"
        return hold
    def _hold_abandoned_situation(self, task: dict[str, Any]) -> str:
        return self._situation_line(
            f"worker: task {task['id']} [{task.get('status')}] ",
            self._HOLD_ABANDONED_NOTE,
        )
    def _hold_resolved_event(
        self, task: dict[str, Any], worker: dict[str, Any], hold_id: str
    ) -> dict[str, Any]:
        """The unlocked half of abandoning a hold nobody can answer.

        Exit observation runs entirely under the lock, so without this the
        commander kept an "Authorize or refuse" item for a hold that had
        already been abandoned and a task that had already failed.
        """
        event = self._noop_event(task, worker, "approval-abandoned")
        event["resolve_key"] = hold_id
        event["situation"] = self._hold_abandoned_situation(task)
        return event
    def _reconcile_hold_attention(self, event: dict[str, Any]) -> None:
        """Make the commander's view true whatever order the effects ran in.

        The request's own effects run with the state lock released, so a poll
        can abandon that hold in between -- resolving an action item that does
        not exist yet, after which this thread creates it and appends
        "Approval request" as the newest word on a task that has already
        failed. Both halves are then wrong, and neither is at fault.

        So the request re-reads the hold once its effects have landed: if it is
        no longer open, the item it just created is closed and the abandonment
        is restated as the latest line. Idempotent and order-free -- whichever
        of the two runs last leaves the same record, and a run where nothing
        raced does nothing.
        """
        hold_id = event.get("action_item_key")
        if event.get("hold_event") != "request" or not hold_id:
            return
        data = self.store.load()
        task = data.get("tasks", {}).get(event["task_id"]) or {}
        holds = task.get("holds") if isinstance(task.get("holds"), list) else []
        hold = next((h for h in holds if h.get("id") == hold_id), None)
        if hold is None or hold.get("status") in HOLD_OPEN_STATUSES:
            return
        project_id = event["project_id"]
        with contextlib.suppress(HelmError, OSError):
            self.resolve_project_action_items(project_id, hold_id)
        line = self._hold_abandoned_situation(task)
        with contextlib.suppress(HelmError, OSError):
            status = self.project_status(project_id)
            live = [
                entry for entry in status.get("situation", [])
                if not entry.get("superseded_by")
            ]
            if live and live[-1].get("text") == line:
                return
        with contextlib.suppress(HelmError, OSError):
            self.record_situation(project_id, line)
    def _resolve_hold_on_event(
        self,
        data: dict[str, Any],
        project: dict[str, Any],
        task: dict[str, Any],
        worker: dict[str, Any],
        hold: dict[str, Any],
        kind: str,
        receipts: list[Any],
    ) -> str:
        """What one non-approval event does to the open hold. Keyed on outcome."""
        if task["status"] in {"blocked", "failed"}:
            self._abandon_open_hold(
                data, project, task, f"task ended {task['status']} with the hold open"
            )
            return "abandon"
        if hold["status"] == "in-flight" and kind == "question":
            # THE ACTION WAS ATTEMPTED AND DID NOT COMPLETE, and the worker is
            # asking what to do about it. Before this, an in-flight hold closed
            # only on a `result` or receipts -- so a worker whose authorized
            # action FAILED had no way to say so: claiming a result would be a
            # lie, and anything else left the hold in-flight forever, which
            # then refuses every future approval-needed on that task. A publish
            # that exited before its first API call got stuck exactly there,
            # unable to ask for the retry that would have been safe.
            #
            # Closing it here spends nothing and hides nothing: the
            # authorization was already spent at action-start, the question
            # carries the account of what happened, and a retry needs a FRESH
            # authorization bound to a fresh snapshot -- which is precisely the
            # protection that was unreachable while the hold dangled.
            self._move_hold(
                data, project, task, hold, "outcome",
                detail=(
                    f"Authorized {hold['action']} did not complete; the worker "
                    "asked rather than retrying. A fresh authorization is needed."
                ),
                payload={"receipts": hold["outcome"].get("receipts", [])},
                worker=worker,
                message_kind="approval-outcome",
            )
            return "outcome"
        if hold["status"] == "in-flight" and (kind == "result" or receipts):
            # The authorized action ran and this is its outcome. Receipts are
            # recorded as outcome data; they are never a precondition.
            hold["outcome"]["receipts"] = list(hold["outcome"].get("receipts", [])) + list(receipts)
            hold["outcome"]["reported_at"] = now()
            self._move_hold(
                data, project, task, hold, "outcome",
                detail=f"Authorized {hold['action']} reported complete",
                payload={"receipts": hold["outcome"]["receipts"]},
                worker=worker,
                message_kind="approval-outcome",
            )
            if kind == "result":
                task["status"] = "completed"
            return "outcome"
        if receipts and hold["status"] != "in-flight":
            # An action reported without the one-use ticket ever being consumed.
            # Helm has no evidence the precondition held when it happened, so
            # the authorization is spent and a human has to look.
            self._move_hold(
                data, project, task, hold, "invalidate",
                detail=(
                    f"Reported acting on {hold['action']} without consuming the "
                    "authorization; it must be approved again"
                ),
                worker=worker,
                message_kind="approval-invalidated",
            )
            return "invalidate"
        if kind == "result":
            # It finished without ever using the authorization. That is not a
            # failure and not an approved action either; the record says so
            # rather than closing the hold as if it had been used.
            self._abandon_open_hold(
                data, project, task, "worker finished without using the authorization"
            )
            task["status"] = "completed"
            return "abandon"
        return ""
    def _late_delivery(self, worker: dict[str, Any], kind: str) -> str:
        """What to do with a push that arrived after the worker settled.

        `accept` for the word the worker was trying to get out when its own
        process exit won the lock race -- including a repeat of a verdict
        already given, which the one intake then folds away -- `noop` for a
        second late `approval-needed`, and `refuse` otherwise. Narrow on purpose: only a worker settled
        by observation alone qualifies, because an explicit stop, a foreman
        stand-down and `settle_reported_worker` are decisions rather than
        races. See docs/worker-lifecycle.md.
        """
        if kind in self._TERMINAL_MESSAGE_TASK_STATE and self.terminal_protocol_outcome(worker):
            # Already gave a verdict, whichever way it settled. Admitted rather
            # than refused so the one intake decides: a repeat records nothing,
            # a contradiction is kept once as evidence and changes no outcome.
            return "accept"
        if not worker.get("exit_observed") or not worker.get("process_settled"):
            return "refuse"
        if kind in self._TERMINAL_MESSAGE_TASK_STATE:
            return "accept"
        if kind == self.HOLD_MESSAGE_KIND:
            return "noop" if worker.get("late_hold_recorded") else "accept"
        return "refuse"
    def grant_approval(
        self,
        action: str,
        *,
        project_id: str | None = None,
        note: str,
        granted_by: str = "user",
        stale_days: int | None = None,
    ) -> dict[str, Any]:
        """Record one scoped standing approval a human decided in advance.

        A grant is the human's own policy, written once instead of re-answered
        per task. It lives here, in Helm-owned state: a project or domain file
        is untrusted guidance and must never be able to authorize a protected
        action, and neither can a worker message.

        A `cleanup` grant lets `helm watch` and the watchdog shed what a
        delivered task still holds; with `stale_days` it also sheds failed,
        never-launched and undelivered-completed tasks older than that.
        """
        action = _validate_grantable_action(action)
        self.authority(f"granting a standing approval for {action}")
        note = _safe_text(note).strip()
        if not note:
            # A grant outlives the conversation that created it. Without a
            # reason, nobody reviewing it later can tell whether it still
            # reflects what the human wanted.
            raise HelmError("a standing approval requires --note explaining what it permits and why")
        if stale_days is not None:
            if action != "cleanup":
                raise HelmError("--stale-days applies to a cleanup grant only")
            if int(stale_days) < 1:
                raise HelmError("--stale-days must be at least 1")
        with self.store.locked() as data:
            if project_id is not None:
                project_id = _validate_project_id(project_id)
                self._project(data, project_id)
            grant_id = new_id("g")
            grant = {
                "id": grant_id,
                "action": action,
                "project_id": project_id,
                "note": note,
                "granted_by": _safe_text(granted_by),
                "created_at": now(),
                "revoked_at": None,
                "revoked_note": "",
                "stale_days": int(stale_days) if stale_days is not None else None,
            }
            data["approval_grants"][grant_id] = grant
            return dict(grant)
    def revoke_approval_grant(self, grant_id: str, note: str = "") -> dict[str, Any]:
        self.authority("revoking a standing approval")
        with self.store.locked() as data:
            grant = data["approval_grants"].get(grant_id)
            if grant is None:
                raise HelmError(f"unknown approval grant: {grant_id}")
            if grant["revoked_at"] is None:
                grant["revoked_at"] = now()
                grant["revoked_note"] = _safe_text(note)
            return dict(grant)
    def list_approval_grants(self, *, include_revoked: bool = False) -> list[dict[str, Any]]:
        data = self.store.load()
        grants = [
            dict(grant)
            for grant in data.get("approval_grants", {}).values()
            if include_revoked or grant.get("revoked_at") is None
        ]
        return sorted(grants, key=lambda grant: grant["created_at"])
    def approval_grant_for(
        self, action: str, project_id: str | None = None
    ) -> dict[str, Any] | None:
        """Find the live grant covering one action, or ``None``.

        A project-scoped grant is preferred over an all-project one so the
        narrower policy is the one recorded as the authority. Scope never
        widens: a grant for one project says nothing about another.
        """
        action = _validate_grantable_action(action)
        candidates = [
            grant
            for grant in self.list_approval_grants()
            if grant["action"] == action
            and (grant["project_id"] is None or grant["project_id"] == project_id)
        ]
        if not candidates:
            return None
        candidates.sort(key=lambda grant: (grant["project_id"] is None, grant["created_at"]))
        return candidates[0]
    def _authorizing_grant(
        self,
        data: dict[str, Any],
        action: str,
        project_id: str,
        grant_id: str | None,
    ) -> dict[str, Any]:
        """The live standing grant that covers one action here, or an error.

        Checked at the moment it is used, against this task's own project. A
        revoked or differently scoped grant is not an approval, and acting
        anyway would make both revocation and scope meaningless.
        """
        if grant_id:
            grant = data.get("approval_grants", {}).get(grant_id)
            if grant is None:
                raise HelmError(f"unknown approval grant: {grant_id}")
        else:
            grant = self.approval_grant_for(action, project_id)
            if grant is None:
                raise SafetyError(
                    f"no standing approval covers {action} for project {project_id}; "
                    "this is the commander's decision: ask, then pass --confirm"
                )
        if grant.get("revoked_at") is not None:
            raise SafetyError(f"approval grant {grant['id']} was revoked; it cannot approve")
        if grant["action"] != action:
            raise SafetyError(
                f"approval grant {grant['id']} covers {grant['action']}, not {action}"
            )
        if grant["project_id"] is not None and grant["project_id"] != project_id:
            raise SafetyError(
                f"approval grant {grant['id']} is scoped to project {grant['project_id']}"
            )
        return grant
    def release_task_hold(
        self,
        task_id: str,
        *,
        action: str,
        note: str = "",
        grant_id: str | None = None,
        confirm: bool = False,
    ) -> dict[str, Any]:
        """Authorize the protected action a paused task asked for, and resume it.

        This is the other side of `approval-needed`. A worker that needs a
        merge, push, publish, deletion, or other external action stops and
        asks; nothing could then answer it, so the work it had been authorized
        to do could never be reported. Releasing records the human's decision,
        binds it to the worktree state they were deciding about, and puts the
        task back to `running` so the same session can finish and report.

        Deliberately not `helm task approve`. That command gates a *reviewed
        branch* on its way to a merge -- it requires a finished worker and a
        clean tree, and merging stays Helm's own operation. This one answers a
        live worker mid-task, which is a different question with different
        preconditions, and conflating them would let a merge be authorized
        without the review that gate exists for.
        """
        action = _validate_protected_action(action)
        if confirm and grant_id:
            raise HelmError(
                "authorize either by explicit confirmation or under one standing "
                "grant, not both: --confirm and --grant say different things about "
                "who decided"
            )
        if action == "merge":
            raise SafetyError(
                "merging is Helm's own gated operation, not something a worker "
                "performs: review the branch with helm task approve, then land it "
                "with helm task merge"
            )
        authority = self.authority(f"authorizing {action}")
        # The worktree is hashed before the global lock is taken. It walks
        # every untracked file and every declared artifact of one task, and
        # holding every other project's writer behind that once cost
        # forty-five minutes. The content belongs to the worktree, not to the
        # state document, so the lock is held only to re-read the records and
        # write the decision; a change in the window is caught the same way a
        # change after release is, by `start_authorized_action` re-hashing.
        current = self._snapshot_now(task_id)
        with self.store.locked() as data:
            task = self._task(data, task_id)
            project = self._project(data, task["project_id"])
            hold = self.task_hold(task)
            if hold is None or hold["status"] not in {"waiting", "authorized-pending-delivery"}:
                state = (hold or self.latest_hold(task) or {}).get("status", "none")
                raise HelmError(
                    f"task {task_id} is not waiting on an approval (hold: {state})"
                )
            if hold["action"] != action:
                # The commander answers the question that was asked. Releasing
                # a different action would authorize something nobody reviewed.
                raise SafetyError(
                    f"task {task_id} asked for {hold['action']}, not {action}; "
                    "authorize the action that was asked for"
                )
            worker = data.get("workers", {}).get(hold.get("worker_id"))
            if worker is None or worker.get("status") != "running":
                raise HelmError(
                    f"the session that asked ({hold.get('worker_id')}) is no longer "
                    "running, so an authorization cannot reach it; repair the task "
                    f"with helm approval repair {task_id}"
                )
            if not self._resumable_session(worker):
                # A print-mode process worker has no input channel, so nothing
                # can hand it the go-ahead. Refusing here leaves the hold
                # untouched: a spent authorization nobody could deliver is worse
                # than an honest refusal.
                raise SafetyError(
                    f"worker {worker['id']} runs as a plain process with no input "
                    "channel, so same-session resume is not available; it cannot be "
                    f"told. Repair the task with helm approval repair {task_id} and "
                    "run the work in an interactive session"
                )
            grant = None
            if not confirm:
                grant = self._authorizing_grant(data, action, project["id"], grant_id)
            # The precondition is the state the commander was shown, not
            # whatever the worktree has become since. Rebinding here silently
            # authorized a revision nobody had read.
            recorded = hold.get("snapshot")
            if recorded and (
                self._binding_of(current) != self._binding_of(recorded)
                or not self._artifacts_intact(recorded, current)
            ):
                moved = self._snapshot_difference(recorded, current)
                self._move_hold(
                    data, project, task, hold, "abandon",
                    detail=(
                        "The work changed after the approval was requested; the "
                        "commander was shown a different state. Ask again from the "
                        "state that exists now."
                    ),
                    payload={
                        "requested_revision": recorded.get("revision"),
                        "current_revision": current.get("revision"),
                        "moved": moved,
                    },
                    worker=worker,
                    message_kind="approval-invalidated",
                )
                self.store.save(data)
                raise SafetyError(
                    f"task {task_id} changed after it asked: {moved} moved since "
                    "the request. Nothing was authorized; have the worker request "
                    "approval for the state it is actually in."
                )
            first_release = hold["status"] == "waiting"
            authorization = hold.get("authorization") or {}
            self._move_hold(
                data, project, task, hold, "authorize",
                detail=(
                    (
                        f"Authorized {action} under standing grant {grant['id']}"
                        if grant
                        else f"Authorized {action} on an explicit confirmation"
                    )
                    if first_release
                    else f"Re-delivering the existing authorization for {action}"
                ),
                payload={"action": action, "note": note, "authority": authority.mode},
                worker=worker,
                message_kind="approval" if first_release else "",
            )
            if first_release:
                hold["authorization"] = {
                    "authorized_at": now(),
                    "action": action,
                    "note": _safe_text(note),
                    "worker_id": worker["id"],
                    # Which authority answered: a person confirming now, or a
                    # standing grant they wrote earlier, and which boundary
                    # actually verified them.
                    "grant_id": grant["id"] if grant else None,
                    "grant_note": grant["note"] if grant else "",
                    "authority": authority.record(),
                    # One use, spent by the worker's own action-start call
                    # immediately before it acts.
                    "ticket": new_id("k"),
                    "ticket_consumed_at": None,
                    "snapshot": recorded,
                }
            else:
                hold["authorization"] = authorization
            hold["delivery"]["attempts"] = int(hold["delivery"].get("attempts", 0)) + 1
            released = dict(task)
            released["hold"] = dict(hold)
        if first_release:
            # The commander's decision belongs in the project's own record, not
            # only in this conversation: whoever takes the project over next has
            # to be able to see what was authorized without reading a transcript.
            with contextlib.suppress(HelmError, OSError):
                self.record_situation(
                    project["id"],
                    f"Commander authorized {action} for task {task_id} "
                    f"(awaiting delivery to {released['hold']['worker_id']})"
                    + (f": {_safe_text(note).strip()[:200]}" if note else ""),
                )
            # Deciding the request is the commander acting on it, so neither
            # the report that raised it nor its "Authorize or refuse" item is
            # still owed to them.
            self._settle_request_report(project["id"], task_id, "release")
            with contextlib.suppress(HelmError, OSError):
                self.resolve_project_action_items(project["id"], released["hold"]["id"])
        return released

    def _settle_request_report(self, project_id: str, task_id: str, by: str) -> None:
        """Mark a task's owed "Approval request" report as dealt with.

        That report is owed until acknowledged, and nothing acknowledged it on
        release: `helm pending` kept the request on the commander's list
        after they had answered it.
        """
        with contextlib.suppress(HelmError, OSError):
            with self._status_transaction(project_id) as status:
                for entry in status.get("situation", []):
                    if (
                        entry.get("task_id") == task_id
                        and entry.get("surface")
                        and not entry.get("acknowledged_at")
                        and str(entry.get("text", "")).startswith("Approval request")
                    ):
                        entry["acknowledged_at"] = now()
                        entry["acknowledged_by"] = by
    def mark_hold_delivered(self, task_id: str, *, delivered: bool) -> dict[str, Any]:
        """Record whether the authorization actually reached the worker's session.

        Delivery is a separate fact from the decision. Recording it here keeps
        the retry honest: an undelivered authorization stays pending, the task
        stays paused, and the escalation stays open, so `helm approval release`
        can be run again for the same hold without a second decision.
        """
        with self.store.locked() as data:
            task = self._task(data, task_id)
            hold = self.task_hold(task)
            if hold is None or hold["status"] != "authorized-pending-delivery":
                raise HelmError(f"task {task_id} has no authorization awaiting delivery")
            if delivered:
                hold["delivery"]["delivered_at"] = now()
            return dict(hold)
    def hold_worker_id(self, task_id: str) -> str:
        """Which session a task's open hold belongs to, or "" when there is none.

        Exists so a caller can gather provider evidence about that exact session
        before asking core to act on it.
        """
        data = self.store.load()
        hold = self.task_hold(self._task(data, task_id))
        if hold is None:
            # A legacy request has no hold yet; name the session that asked, so
            # repair can still check whether it is alive.
            requests = [
                message
                for message in data.get("messages", [])
                if message.get("task_id") == task_id
                and message.get("kind") == self.HOLD_MESSAGE_KIND
            ]
            return str((requests[-1].get("worker_id") if requests else "") or "")
        return str(hold.get("worker_id") or "")
    def start_authorized_action(self, worker_id: str) -> dict[str, Any]:
        """The worker's own gate, immediately before it performs the action.

        This is where an authorization is validated and spent, and it is the
        only route from "approved" to "acting". Checking at result time was
        bookkeeping: the side effect had already happened, so an authorization
        that had gone stale could not be stopped, and a publish that wrote its
        own receipt invalidated itself for succeeding.

        Consuming the ticket here also *is* the delivery acknowledgement --
        only the live session that received the go-ahead can make this call --
        which is why the task stays paused until it happens.
        """
        preview = self.store.load()
        previewed = preview.get("workers", {}).get(worker_id)
        if previewed is None:
            raise HelmError(f"unknown worker: {worker_id}")
        # Hashed before the lock for the same reason as at release; the
        # single-use ticket is still consumed under the lock.
        current = self._snapshot_now(previewed["task_id"], data=preview)
        with self.store.locked() as data:
            worker = data["workers"].get(worker_id)
            if worker is None:
                raise HelmError(f"unknown worker: {worker_id}")
            if worker["status"] != "running":
                raise HelmError("worker is no longer running")
            task = self._task(data, worker["task_id"])
            project = self._project(data, worker["project_id"])
            hold = self.task_hold(task)
            if hold is None:
                raise HelmError(
                    f"task {task['id']} has no approval hold; ask for one with "
                    "--type approval-needed --action <action>"
                )
            if hold["worker_id"] != worker_id:
                raise SafetyError(
                    f"hold {hold['id']} belongs to worker {hold['worker_id']}"
                )
            if hold["status"] == "in-flight":
                raise SafetyError(
                    f"the authorization for {hold['action']} has already been used; "
                    "report the outcome, and ask again if you need to act twice"
                )
            if hold["status"] != "authorized-pending-delivery":
                raise SafetyError(
                    f"{hold['action']} is not authorized (hold: {hold['status']}); "
                    "wait for the commander's decision and do not act"
                )
            authorization = hold.get("authorization") or {}
            if authorization.get("ticket_consumed_at"):
                raise SafetyError("this authorization has already been spent")
            approved = authorization.get("snapshot") or hold.get("snapshot")
            if approved and (
                self._binding_of(current) != self._binding_of(approved)
                or not self._artifacts_intact(approved, current)
            ):
                moved = self._snapshot_difference(approved, current)
                self._move_hold(
                    data, project, task, hold, "invalidate",
                    detail=(
                        "The work changed after the commander approved it; the "
                        f"authorization for {hold['action']} no longer covers it "
                        f"({moved} moved)"
                    ),
                    payload={
                        "approved_revision": approved.get("revision"),
                        "current_revision": current.get("revision"),
                        "moved": moved,
                    },
                    worker=worker,
                    message_kind="approval-invalidated",
                )
                self.store.save(data)
                raise SafetyError(
                    f"do not act: {moved} changed since the commander approved it, "
                    "so the authorization was invalidated and must be given again"
                )
            if hold["action"] in self._BRANCH_ACTIONS:
                # Re-checked where the authorization is spent: a release given
                # before this gate existed, or a review superseded since, must
                # not send an unreviewed tip. Nothing is spent by refusing.
                refusal = self._review_refusal(
                    data, self._authorization_target(data, task, current),
                    current.get("branch_tip"), hold["action"],
                )
                if refusal is not None:
                    raise SafetyError(f"do not act: {refusal}")
            authorization["ticket_consumed_at"] = now()
            hold["delivery"]["acknowledged_at"] = now()
            hold["outcome"]["started_at"] = now()
            self._move_hold(
                data, project, task, hold, "consume",
                detail=f"Authorized {hold['action']} started by worker {worker_id}",
                payload={"action": hold["action"]},
                worker=worker,
                message_kind="approval-consumed",
            )
            return {
                "task_id": task["id"],
                "hold_id": hold["id"],
                "action": hold["action"],
                "note": authorization.get("note", ""),
                "authorized_at": authorization.get("authorized_at"),
                "status": hold["status"],
            }
    def repair_task_hold(
        self, task_id: str, *, session_live: bool, note: str = ""
    ) -> dict[str, Any]:
        """Recover a task stranded on an approval, including one from an older build.

        A pre-change root has the shape this whole change came from: an
        `approval-needed` message, no hold, and a worker already marked failed.
        Nothing could release it and nothing could report against it, so the
        session that prompted all of this stayed mute after upgrading.

        Repair is evidence-led, never inventive. `session_live` is supplied by
        the caller from provider evidence, because core does not talk to a
        presentation service and must not guess. With a live session and an
        unambiguous action, the hold is reconstructed from the state that exists
        now and that same worker is revived. Otherwise the hold is abandoned so
        the task can be retried or cleaned up, and an ambiguous request is
        handed back to the worker to restate rather than filled in by Helm.
        """
        self.authority("repairing an approval hold")
        with self.store.locked() as data:
            task = self._task(data, task_id)
            project = self._project(data, task["project_id"])
            open_hold = self.task_hold(task)
            legacy = [
                message
                for message in data.get("messages", [])
                if message.get("task_id") == task_id
                and message.get("kind") == self.HOLD_MESSAGE_KIND
            ]
            if open_hold is None and not legacy:
                raise HelmError(
                    f"task {task_id} has no approval request to repair"
                )
            request = legacy[-1] if legacy else None
            worker_id = (
                open_hold["worker_id"] if open_hold else str((request or {}).get("worker_id") or "")
            )
            worker = data.get("workers", {}).get(worker_id)
            action = (
                open_hold["action"]
                if open_hold
                else ((request or {}).get("payload") or {}).get("action")
            )
            if not session_live or worker is None:
                if open_hold is not None:
                    self._abandon_open_hold(
                        data, project, task,
                        note or "its session is gone; repaired so the task can be retried",
                    )
                else:
                    task["status"] = "failed"
                    self._message(
                        data, project, task, worker, "approval-abandoned",
                        "Legacy approval request abandoned: its session is gone. "
                        "The task is failed so it can be cleaned up or retried.",
                        {"message_id": (request or {}).get("id")},
                    )
                return {"task_id": task_id, "outcome": "abandoned", "hold": None}
            if action not in PROTECTED_ACTIONS or action == "merge":
                # Never invent the action. An unusable request is handed back to
                # the live worker to restate in the supported form.
                self._message(
                    data, project, task, worker, "answer",
                    "Your approval request did not name a usable protected action. "
                    "Re-report it as: --type approval-needed --action "
                    f"<{'|'.join(sorted(PROTECTED_ACTIONS - {'merge'}))}> with what "
                    "you would do.",
                    {"repair": "restate"},
                )
                return {"task_id": task_id, "outcome": "restate-requested", "hold": None}
            if worker.get("status") != "running":
                # Provider evidence says this session is alive, so the record is
                # what is wrong. Only this same worker is revived, and only here.
                worker["status"] = "running"
                worker["exit_code"] = None
                worker["ended_at"] = None
                self.begin_worker_episode(worker)
                self._message(
                    data, project, task, worker, "status",
                    "Worker revived on provider evidence that its session is live",
                    {"repair": "revive"},
                )
            if open_hold is None:
                hold = {
                    "id": new_id("h"),
                    "status": "waiting",
                    "action": action,
                    "worker_id": worker["id"],
                    "message_id": (request or {}).get("id"),
                    "text": _safe_text((request or {}).get("text", ""))[:900],
                    "requested_at": now(),
                    "snapshot": self._snapshot(data, project, task),
                    "authorization": None,
                    "delivery": {"attempts": 0, "delivered_at": None, "acknowledged_at": None},
                    "outcome": {"started_at": None, "receipts": [], "reported_at": None},
                    "history": [{
                        "at": now(), "event": "repair", "from": None, "to": "waiting",
                        "detail": "Hold reconstructed from a legacy approval request",
                    }],
                }
                self._hold_history(task).append(hold)
                task["status"] = "approval-needed"
                self._message(
                    data, project, task, worker, "approval-repaired",
                    f"Reconstructed the {action} approval hold from the recorded "
                    "request, bound to the work as it stands now",
                    {"hold_id": hold["id"], "action": action},
                )
                open_hold = hold
            return {
                "task_id": task_id,
                "outcome": "reconstructed",
                "hold": dict(open_hold),
            }
    @staticmethod
    def _refuse_read_only_delivery(task: dict[str, Any], verb: str) -> None:
        """Refuse a `read_only` task at every reachable delivery path.

        The locked worktree stops a worker from *authoring* new content, but
        an index-only commit (`git rm --cached` + commit, or
        `hash-object`/`update-index`) needs no worktree write and so is not
        stopped by it. A read-only task was never meant to reach delivery at
        all -- not local merge, not a PR push, not artifact copy-out, and not
        recording a PR opened or merged against its branch -- so every one of
        those entry points refuses it here regardless of how a commit landed
        on its branch.
        """
        if task.get("read_only") and not task.get("was_state_changing"):
            # `read_only` reflects the LATEST round; a delivery task that
            # closed with a read-only verification round is still a delivery
            # task. Only work that was never state-changing is refused here.
            raise SafetyError(
                f"task {task['id']} is read-only and was never a candidate for "
                f"delivery; a --read-only task cannot be {verb}"
            )
    def approve_task(
        self, task_id: str, note: str = "", *, grant_id: str | None = None
    ) -> dict[str, Any]:
        authority = self.authority("approving a reviewed branch")
        with self.store.locked() as data:
            task = self._task(data, task_id)
            self._refuse_read_only_delivery(task, "approved")
            project = self._project(data, task["project_id"])
            worker = self._require_terminal_worker(
                data, task, "approval", require_completed=True
            )
            if task["status"] not in {"completed", "approval-needed"}:
                raise SafetyError(f"task requires completion or approval-needed status, got {task['status']}")
            workspace = self._verify_workspace_record(data, project, task)
            if not self._workspace_clean(workspace):
                raise SafetyError("approval requires a clean reviewed worker workspace")
            if task.get("shape") == "small" or task.get("gate_waiver"):
                # Small work skips the gates and the lead, never the review:
                # with no lead running the loop, this is where it is held.
                tip = self._branch_tip(data, task)
                refusal = self._review_refusal(data, task, tip, "approval")
                if refusal is not None:
                    raise SafetyError(refusal)
                check = task.get("shape_check") or {}
                if self._project_wants_review(project) and (not check or check.get("tip") != tip):
                    raise SafetyError(
                        f"task {task_id} skipped its gates as small, and there is no shape check "
                        f"for this tip ({tip}); run helm review {task_id}"
                    )
                if task.get("shape") == "small" and check.get("mismatch"):
                    suggested = check.get("suggested") or "standard"
                    raise SafetyError(
                        f"task {task_id} is shaped small, but its review found "
                        f"{'; '.join(check.get('findings') or [])[:300]}. Re-shape it and decide the "
                        f"gates it skipped before approving: helm task shape {task_id} {suggested} "
                        f"--reason '...', then helm gate propose {task_id} --type <requirement|solution> "
                        f"--text '...' and helm gate decide {task_id} --type <requirement|solution> --confirm|--skip"
                    )
            policy = shape_policy(task)
            shape = _safe_text(task.get("shape") or "standard")
            required = bool(policy.get("evidence_required")) or (
                shape == "standard" and self.preferences().evidence_standard == "require"
            )
            declared = list(self._project(data, task["project_id"]).get("checks") or [])
            head = _git(workspace, "rev-parse", "HEAD").strip()
            reports = [
                (message.get("payload") or {}).get("full_suite")
                for message in data.get("messages", [])
                if message.get("task_id") == task_id
                and isinstance((message.get("payload") or {}).get("full_suite"), dict)
            ]
            green = [
                report for report in reports
                if head.startswith(str(report.get("tip") or "\0")) or str(report.get("tip") or "").startswith(head)
            ]
            if declared and shape != "small":
                # The project's own checks, each with a green record at the
                # tip; a check that asks for a case count is not satisfied by
                # a run that says nothing about what ran. Helm ran none of
                # them: the worker did, and the record is what is judged.
                missing = []
                for check in declared:
                    satisfied = [
                        report for report in green
                        if int(report.get("exit", 1) or 0) == 0
                        and (report.get("check") == check["name"] or report.get("command") == check["command"])
                        and (not check.get("cases") or (isinstance(report.get("cases"), int) and report["cases"] > 0))
                    ]
                    if not satisfied:
                        missing.append(check)
                if missing:
                    wanted = "; ".join(
                        f"{check['name']} (`{check['command']}`{', with --cases' if check.get('cases') else ''})"
                        for check in missing
                    )
                    raise SafetyError(
                        f"the project declares checks with no green record for revision {head[:10]}: {wanted}. "
                        f"The worker runs each and records it: helm task evidence {task_id} --tip {head[:10]} "
                        "--check <name> --command '<command>' --exit 0 [--cases <n>]"
                    )
            if required:
                # A critical change is approved on evidence, not on a
                # reviewer's word: the full suite's exit, recorded against
                # the exact revision being approved -- and how many cases
                # ran, because a suite that selected nothing exits green.
                passed = [report for report in green if int(report.get("exit", 1) or 0) == 0]
                if not passed:
                    raise SafetyError(
                        f"task is shaped {shape}, so approval needs the full suite's exit and case "
                        f"count recorded for revision {head[:10]}: helm task evidence {task_id} "
                        f"--tip {head[:10]} --command '<suite command>' --exit 0 --cases <n>"
                    )
                if policy.get("cases_required") and not any(
                    isinstance(report.get("cases"), int) and report["cases"] > 0 for report in passed
                ):
                    raise SafetyError(
                        f"task is shaped {shape}, and the green suite recorded for revision {head[:10]} "
                        "does not say how many cases ran (or ran none). A green run proves nothing "
                        "until you know what ran: re-record it with --cases <n> or --suite <name>=<count>"
                    )
            grant = None
            if grant_id is not None:
                grant = data["approval_grants"].get(grant_id)
                if grant is None:
                    raise HelmError(f"unknown approval grant: {grant_id}")
                # A grant is checked at the moment it is used, against this
                # task's own project. A revoked or differently scoped grant is
                # not an approval, and silently approving anyway would make
                # revocation meaningless.
                if grant["revoked_at"] is not None:
                    raise SafetyError(f"approval grant {grant_id} was revoked; it cannot approve")
                if grant["action"] != "merge":
                    raise SafetyError(
                        f"approval grant {grant_id} covers {grant['action']}, not merge"
                    )
                if grant["project_id"] is not None and grant["project_id"] != project["id"]:
                    raise SafetyError(
                        f"approval grant {grant_id} is scoped to project {grant['project_id']}"
                    )
            revision = _git(workspace, "rev-parse", "HEAD")
            branch_tip = _git(workspace, "rev-parse", f"refs/heads/{task['branch']}")
            tree = _git(workspace, "rev-parse", "HEAD^{tree}")
            # What the reviewer was shown, recorded so `--rebase` replays
            # exactly that range and nothing below it. Only the pinned cut
            # point is known without re-reading refs: it is fixed at task
            # creation, so while it is an ancestor of the approved revision
            # and nothing advanced the review past it, the review diffed
            # `base_revision..revision`. Every other resolution is a
            # merge-base of live refs, which a reset between review and
            # approval moves, widening the range over a commit the review
            # never showed. Those record no base, and `--rebase` refuses.
            review_base = _pinned_review_base(workspace, task, revision)
            if review_base != (task.get("review_bases") or {}).get(revision):
                review_base = None
            reviewed_fingerprint = None
            if review_base:
                with contextlib.suppress(HelmError):
                    reviewed_fingerprint = _patch_fingerprint(workspace, review_base, revision)
            task["approval"] = {
                "approved_at": now(),
                "note": _safe_text(note),
                "worker_id": worker["id"],
                "branch": task["branch"],
                "branch_tip": branch_tip,
                "revision": revision,
                "tree": tree,
                "review_base": review_base,
                "reviewed_fingerprint": reviewed_fingerprint,
                # Which authority approved this: a person answering now, or a
                # standing grant they wrote earlier. Both are recorded; the
                # binding to revision and tree is identical either way.
                "grant_id": grant["id"] if grant else None,
                "grant_note": grant["note"] if grant else "",
                # Which boundary verified the human: a configured capability, or
                # this session's role alone. An audit that cannot tell them apart
                # claims more than was checked.
                "authority": authority.record(),
            }
            task["status"] = "approved"
            self._message(
                data,
                project,
                task,
                None,
                "approval",
                (
                    f"Approval recorded under standing grant {grant['id']} for an immutable worker revision"
                    if grant
                    else "Explicit approval recorded for an immutable worker revision"
                ),
                {
                    "note": note,
                    "worker_id": worker["id"],
                    "revision": revision,
                    "tree": tree,
                    "grant_id": grant["id"] if grant else None,
                },
            )
            return task
    def deliver_task_artifacts(
        self, task_id: str, *, force: bool = False
    ) -> list[dict[str, Any]]:
        """Copy a task's build outputs from its worktree into the project.

        A merge moves tracked files only, so a rendered video -- the actual
        product -- stays in the task worktree and dies with it. Delivery moves
        the outputs the worker declared as artifacts, plus anything under the
        directories the project names in `.helm/project.json` `deliver`, which
        catches outputs a worker forgot to report.

        Copying never leaves the project root, never escapes the worktree, and
        never silently replaces a different existing file.
        """
        data = self.store.load()
        task = self._task(data, task_id)
        self._refuse_read_only_delivery(task, "delivered")
        project = self._project(data, task["project_id"])
        workspace = canonical(task["workspace"])
        if not workspace.is_dir():
            raise HelmError(f"task worktree is gone; nothing to deliver: {workspace}")
        project_root = canonical(project["root"])

        wanted: list[str] = []
        for artifact in data.get("artifacts", []):
            if artifact.get("task_id") == task_id and artifact.get("path"):
                wanted.append(str(artifact["path"]))
        for folder in self._discovery_settings(project_root).get("deliver", []):
            source_dir = workspace / folder
            if not source_dir.is_dir():
                continue
            for found in sorted(source_dir.rglob("*")):
                if found.is_file():
                    wanted.append(str(found.relative_to(workspace)))

        delivered: list[dict[str, Any]] = []
        seen: set[str] = set()
        for relative in wanted:
            if relative in seen:
                continue
            seen.add(relative)
            source = self._safe_configuration_path(
                workspace / relative, workspace, "task artifact"
            )
            if not source.is_file():
                delivered.append({"path": relative, "status": "missing"})
                continue
            destination = self._safe_configuration_path(
                project_root / relative, project_root, "delivered artifact"
            )
            if destination.exists():
                if destination.stat().st_size == source.stat().st_size and (
                    _file_digest(destination) == _file_digest(source)
                ):
                    delivered.append({"path": relative, "status": "identical"})
                    continue
                if not force:
                    delivered.append({"path": relative, "status": "exists"})
                    continue
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, destination)
            delivered.append({"path": relative, "status": "delivered"})

        copied = [entry for entry in delivered if entry["status"] == "delivered"]
        if copied:
            with self.store.locked() as live:
                live_task = self._task(live, task_id)
                live_project = self._project(live, live_task["project_id"])
                self._message(
                    live,
                    live_project,
                    live_task,
                    None,
                    "status",
                    f"Delivered {len(copied)} output(s) into the project: "
                    + ", ".join(entry["path"] for entry in copied),
                    {"delivered": [entry["path"] for entry in copied]},
                )
        return delivered
    def publish_task_branch(
        self,
        task_id: str,
        *,
        remote: str = "origin",
        grant_id: str | None = None,
        confirm: bool = False,
    ) -> dict[str, Any]:
        """Push a task branch so the change can be reviewed on the remote.

        This is the other way to see a change: a PR shows it where review
        tooling lives, instead of landing it on main first. Pushing is a
        protected action and leaves the machine, so it happens only on an
        explicit confirmation or a standing `push` grant -- never as a side
        effect of finishing work.
        """
        self.authority("pushing a task branch")
        data = self.store.load()
        task = self._task(data, task_id)
        project = self._project(data, task["project_id"])
        self._refuse_read_only_delivery(task, "published")
        if not confirm:
            grant = (
                data.get("approval_grants", {}).get(grant_id)
                if grant_id
                else self.approval_grant_for("push", project["id"])
            )
            if grant is None or grant.get("revoked_at") is not None:
                raise SafetyError(
                    "pushing leaves this machine and needs explicit authorization: "
                    "pass --confirm, or grant it once with "
                    f"helm approval grant push --project {project['id']} --note '...'"
                )
            grant_id = grant["id"]
        workspace = canonical(task["workspace"])
        if not workspace.is_dir():
            raise HelmError(f"task worktree is gone; nothing to push: {workspace}")
        if not self._workspace_clean(workspace):
            # Uncommitted work is not in the branch, so the PR would silently
            # show less than the task actually produced.
            raise SafetyError(
                "worktree has uncommitted changes; commit them or the push omits them"
            )
        # Read once, and this commit -- not the branch name -- is what gets
        # pushed. Checking the tip and then pushing the name let a commit
        # added in between reach the remote with nobody having reviewed it.
        tip = self._branch_tip(data, task)
        if not tip:
            raise HelmError(f"cannot read the commit {task['branch']} points at; nothing to push")
        refusal = self._review_refusal(data, task, tip, "push")
        if refusal is not None:
            raise SafetyError(refusal)
        root = canonical(project["root"])
        remotes = _git(root, "remote", check=False).split()
        if remote not in remotes:
            raise HelmError(
                f"project {project['id']} has no '{remote}' remote; add one or pass --remote"
            )
        branch = task["branch"]
        _git(workspace, "push", remote, f"{tip}:refs/heads/{branch}")
        # A pushed commit id cannot set an upstream by itself; the branch is
        # pointed at the remote-tracking ref the push just updated, which is
        # a local convenience and never a reason to fail a push that landed.
        _git(
            workspace, "branch", f"--set-upstream-to={remote}/{branch}", branch,
            check=False,
        )
        url = _git(root, "remote", "get-url", remote, check=False).strip()
        with self.store.locked() as live:
            live_task = self._task(live, task_id)
            live_project = self._project(live, live_task["project_id"])
            delivery = live_task.setdefault(
                "delivery", {
                    "policy": live_task["delivery_policy"],
                    "state": "worktree",
                    "events": [],
                },
            )
            delivery.update({
                "policy": live_task["delivery_policy"],
                "last_pushed_at": now(),
                "remote": remote,
                "remote_url": url,
                "branch": branch,
                # The exact commit that left the machine: the reviewed one.
                "pushed_tip": tip,
            })
            delivery.setdefault("events", []).append({
                "at": delivery["last_pushed_at"],
                "state": "branch-pushed",
                "remote": remote,
                "remote_url": url,
                "branch": branch,
                "tip": tip,
                "grant_id": grant_id,
            })
            self._message(
                live,
                live_project,
                live_task,
                None,
                "status",
                f"Pushed {branch} at {tip[:12]} to {remote} for review",
                {"remote": remote, "branch": branch, "tip": tip, "grant_id": grant_id},
            )
            fulfilled = self._fulfil_branch_holds(
                live, live_project, live_task, branch=branch, remote=remote, tip=tip
            )
        for holder_id, hold_id in fulfilled:
            with contextlib.suppress(HelmError, OSError):
                self.resolve_project_action_items(project["id"], hold_id)
            self._settle_request_report(project["id"], holder_id, "fulfilled")
        return {
            "task_id": task_id,
            "branch": branch,
            "tip": tip,
            "remote": remote,
            "remote_url": url,
            "base_branch": task["base_branch"],
            "authorized_by": grant_id or "explicit --confirm",
        }
    def _workspace_clean(self, workspace: Path) -> bool:
        """Whether THIS workspace is clean -- never whether some other repo is.

        `git status` run in a directory that is not a repository silently
        ascends to the nearest enclosing one. A worktreeless role's directory
        lives under the Helm state tree and has no boundary of its own, so the
        question "is this workspace dirty" was being answered by the HELM
        REPOSITORY: an empty reviewer directory read as dirty because Helm's own
        checkout had an untracked file, and cleanup refused. A reviewer reported
        the same ascent from the other side, seeing Helm's commits when it asked
        for the project's.

        Answering from the wrong repository is the fault, not the direction of
        the answer -- the same read would have called a directory CLEAN because
        the parent happened to be. So the toplevel is resolved first, and git is
        trusted only when it is describing this directory. Otherwise the honest
        measure of a plain directory is whether it holds anything.
        """
        toplevel = _git(workspace, "rev-parse", "--show-toplevel", check=False).strip()
        if not toplevel or canonical(toplevel) != canonical(workspace):
            with contextlib.suppress(OSError):
                return not any(workspace.iterdir())
            return True
        status = _git(workspace, "status", "--porcelain=v1", "--untracked-files=all")
        unresolved = _git(workspace, "diff", "--name-only", "--diff-filter=U")
        return not self._dirt_worth_keeping(status) and not unresolved
    #: Helm's own output directory is not the worker's uncommitted work, and a
    #: guard that cannot tell them apart blocks cleanup on the evidence Helm
    #: put there itself. Four tasks were held open by exactly one untracked
    #: file under `.helm-out/`, written by the read-only lane that has nowhere
    #: else to put a deliverable. The task was finished, the checkout carried
    #: nothing of the worker's, and no operator action could clear it: deleting
    #: the file by hand is the one move that discards the report.
    #:
    #: Only this directory is disregarded, and only as a porcelain path. Build
    #: output, editor state and a genuinely modified tracked file all still
    #: count, because those are the cases the guard exists for.
    def _dirt_worth_keeping(self, status: str) -> str:
        kept = []
        for line in status.splitlines():
            path = line[3:].strip() if len(line) > 3 else ""
            if path.startswith('"') and path.endswith('"'):
                path = path[1:-1]
            path = path.split(" -> ")[-1]
            if path == self.READ_ONLY_OUTPUT_DIR or path.startswith(
                self.READ_ONLY_OUTPUT_DIR + "/"
            ):
                continue
            kept.append(line)
        return "\n".join(kept)
    def merge_task(self, task_id: str, *, rebase: bool = False) -> dict[str, Any]:
        self.authority("merging a task branch")
        with self.store.locked() as data:
            task = self._task(data, task_id)
            self._refuse_read_only_delivery(task, "merged")
            project = self._project(data, task["project_id"])
            if task["delivery_policy"] != "local":
                raise SafetyError("PR delivery has no merge automation in v1; merge it through the approved external flow")
            if task["status"] != "approved" or not task.get("approval"):
                raise SafetyError("merge requires an explicit helm task approve command")
            waived = self._gate_waiver_refusal(task)
            if waived is not None:
                raise SafetyError(waived)
            self._require_terminal_worker(data, task, "merge", require_completed=True)
            workspace = self._verify_workspace_record(data, project, task)
            self._settle_pending_rebase(data, project, task, workspace)
            approval = task["approval"]
            current_revision = _git(workspace, "rev-parse", "HEAD")
            current_branch_tip = _git(workspace, "rev-parse", f"refs/heads/{task['branch']}")
            current_tree = _git(workspace, "rev-parse", "HEAD^{tree}")
            reviewed_revision = approval.get("revision", approval.get("branch_tip"))
            reviewed_branch_tip = approval.get("branch_tip", reviewed_revision)
            if (
                approval.get("branch") != task["branch"]
                or current_revision != reviewed_revision
                or current_branch_tip != reviewed_branch_tip
                or current_tree != approval.get("tree")
            ):
                task["approval"] = None
                task["status"] = "approval-needed"
                self._message(
                    data,
                    project,
                    task,
                    None,
                    "approval-invalidated",
                    "Reviewed worker revision changed; re-review is required",
                    {"reviewed_revision": reviewed_revision, "current_revision": current_revision},
                )
                # The rejection itself is durable: the old approval must not
                # remain usable after the lock context rolls back exceptions.
                self.store.save(data)
                raise SafetyError("reviewed worker content changed after approval; re-review is required")
            if not self._workspace_clean(workspace):
                raise SafetyError("refusing merge: worker workspace is dirty or unresolved")
            root = canonical(project["root"])
            # Helm's own project-local directory sits untracked in the base
            # checkout by design -- `.helm/project.json` is where a project
            # pins its agent or opts into turns -- so it is not dirtiness. It
            # refused every local merge on a project that had one.
            if _git(root, "status", "--porcelain", "--", ":!.helm", check=False):
                raise SafetyError("refusing merge: project main worktree is dirty")
            branch = _git(root, "symbolic-ref", "--quiet", "--short", "HEAD", check=False)
            if branch != task["base_branch"]:
                raise SafetyError(
                    f"refusing merge: project is on {branch or 'detached HEAD'}, expected {task['base_branch']}"
                )
            ahead = _git(root, "rev-list", "--count", f"{task['base_branch']}..{task['branch']}")
            if ahead == "0":
                raise SafetyError("worker branch has no commit to merge")
            base_tip = _git(root, "rev-parse", f"refs/heads/{task['base_branch']}")
            if not _is_ancestor(root, base_tip, current_revision):
                if not rebase:
                    raise SafetyError(
                        f"refusing merge: {task['base_branch']} moved on after {task['branch']} was cut, "
                        "so it cannot fast-forward. To replay the approved commits onto it, kept only "
                        f"if the patch is unchanged: helm task merge {task_id} --rebase"
                    )
                self._rebase_approved_task(data, project, task, workspace, base_tip)
            _git(root, "merge", "--ff-only", task["branch"])
            task["status"] = "merged"
            task["merged_at"] = now()
            # The delivery record is what the ledger and the outcome read;
            # left at "worktree" it reported a merged task as undelivered.
            delivery = task.setdefault(
                "delivery", {"policy": task.get("delivery_policy"), "state": "worktree", "events": []}
            )
            delivery["state"] = "merged"
            delivery.setdefault("events", []).append({"at": task["merged_at"], "event": "merged"})
            self._message(data, project, task, None, "merged", "Approved local fast-forward merge completed", {})
            self.resolve_delivery_decisions(
                project["id"], reason="merged", data=data
            )
            with contextlib.suppress(HelmError, OSError):
                self.refresh_finalization_decisions(project["id"], data=data)
        # Auto-cleanup, behind the root's own opt-in (cleanup.after_merge =
        # auto). The merge above was --ff-only into the base the task was cut
        # from, so the branch is provably contained in what just landed and
        # the residue holds nothing. This is the ONLY case the preference can
        # reach: failed, blocked, completed-unmerged and PR-delivery work all
        # still require the commander's word, and so does every root that
        # never opted in. A refusal here (dirty workspace, held branch)
        # un-merges nothing -- the manual path remains exactly as it was.
        if self.preferences().cleanup_after_merge == "auto":
            # Deliver BEFORE the worktree is destroyed. The comment above says
            # the residue holds nothing, and that is true of TRACKED files --
            # which is exactly the set a merge already moved. A build output
            # is the other set: gitignored, living only in the worktree, and
            # the actual product. Cleaning first deleted a finished render and
            # the caller's own delivery call then found no worktree and said
            # so into a suppressed exception, so nothing anywhere reported
            # that the deliverable was gone.
            with contextlib.suppress(HelmError, SafetyError, OSError):
                # Reported back on the returned record so the caller does not
                # have to ask again. Asking again is what produced a "build
                # outputs were NOT delivered" warning on every healthy
                # auto-cleaning merge: delivery had just succeeded, and the
                # second attempt found the worktree correctly gone.
                task["delivered_artifacts"] = self.deliver_task_artifacts(task_id)
            with contextlib.suppress(HelmError, SafetyError, OSError):
                self.cleanup_task(task_id, delete_branch=True)
        return task
    def _rebase_approved_task(
        self,
        data: dict[str, Any],
        project: dict[str, Any],
        task: dict[str, Any],
        workspace: Path,
        base_tip: str,
    ) -> None:
        """Replay an approved branch onto a moved base, keeping the approval only for the same patch.

        Runs under the state lock with a clean workspace whose branch still
        matches the approval. The replay happens in a scratch worktree, so a
        conflict or a changed patch refuses with the branch untouched. The
        intent is saved before the branch moves, which is what lets
        `_settle_pending_rebase` finish a move that a crash interrupted.
        """
        task_id, base, branch = task["id"], task["base_branch"], task["branch"]
        # The binding check just proved HEAD is the approved revision; an
        # older approval record may carry only `branch_tip`.
        reviewed = _git(workspace, "rev-parse", "HEAD")
        next_step = f'helm task continue {task_id} --state-changing --brief "rebase onto {base}"'
        unchanged = f"nothing was rebased, and the approval still covers {reviewed[:10]}"
        shape = _safe_text(task.get("shape") or "standard")
        if (
            shape_policy(task).get("evidence_required")
            or (shape == "standard" and self.preferences().evidence_standard == "require")
            or (shape != "small" and project.get("checks"))
        ):
            raise SafetyError(
                f"refusing --rebase: task is shaped {shape}, and its approval stands on suite evidence "
                f"recorded for {reviewed[:10]}. A rebased tip is a new revision that needs fresh suite "
                f"evidence of its own, which a merge cannot produce, so {unchanged}. Rebase it in a "
                f"round that records that evidence: {next_step}; then helm task evidence and "
                f"helm task approve {task_id}"
            )
        # Only the range the reviewer was shown may move: from the base its
        # diff was taken against (or the base a verified rebase already put it
        # on) to the approved revision. Nothing about that base is re-derived
        # from refs, which a force-push rewrites; instead the new base must
        # still contain all of it. A base rewritten anywhere below that point
        # -- before approval, after it, or after a round rebased onto it --
        # dropped something the reviewed range sits on, and replaying would
        # carry that commit back in under this approval.
        approval = task["approval"]
        old_base = approval.get("rebased_onto") or approval.get("review_base") or ""
        fingerprint = approval.get("reviewed_fingerprint")
        if not (old_base and fingerprint):
            raise SafetyError(
                f"refusing --rebase: this task's review base is not pinned to a review recorded for "
                f"this revision, so the reviewed range "
                f"cannot be told apart from {base}; {unchanged}. Rebase it in a --state-changing "
                f"round and re-approve: {next_step}; then helm task approve {task_id}"
            )
        if not (_is_ancestor(workspace, old_base, base_tip) and _is_ancestor(workspace, old_base, reviewed)):
            raise SafetyError(
                f"refusing --rebase: {base} was rewritten under {branch}, so it no longer contains "
                f"the base {old_base[:10]} the reviewed commits were reviewed against; "
                f"{unchanged}. Rebase it in a round and re-approve: {next_step}; "
                f"then helm task approve {task_id}"
            )
        if _git(workspace, "rev-list", "--merges", f"{old_base}..{reviewed}"):
            raise SafetyError(
                f"refusing --rebase: {branch} contains merge commits, which a replay would flatten; "
                f"{unchanged}. Rebase it in a round: {next_step}"
            )
        new_tip = _replay_onto(workspace, base_tip, old_base, reviewed)
        if new_tip is None:
            raise SafetyError(
                f"refusing --rebase: replaying {branch} onto {base} ({base_tip[:10]}) conflicts; "
                f"{unchanged}. Resolve it in a round: {next_step}"
            )
        replayed = _patch_fingerprint(workspace, base_tip, new_tip)
        if replayed != fingerprint:
            changed = ", ".join(key for key in fingerprint if fingerprint[key] != replayed.get(key))
            raise SafetyError(
                f"refusing --rebase: replayed onto {base} ({base_tip[:10]}), {branch} no longer carries "
                f"the patch that was reviewed ({changed} differ); {unchanged}. Rebase it in a "
                f"reviewed round: {next_step}"
            )
        task["approval"]["pending_rebase"] = {
            "from": reviewed,
            "onto": base_tip,
            "new_tip": new_tip,
            "fingerprint": replayed,
            "at": now(),
        }
        self.store.save(data)
        self._settle_pending_rebase(data, project, task, workspace, forward=True)
    def _settle_pending_rebase(
        self,
        data: dict[str, Any],
        project: dict[str, Any],
        task: dict[str, Any],
        workspace: Path,
        *,
        forward: bool = False,
    ) -> None:
        """Move a task onto its verified rebased tip and re-bind the approval, or forget the intent.

        The workspace stays on its branch throughout. The branch moves by
        compare-and-swap from the reviewed tip, then the index and files
        follow with a two-tree `read-tree`, which refuses to overwrite
        anything it does not own. Each step is derived from what the
        workspace shows, so a merge after a crash between them finishes the
        move. Any other state is left alone, and the approval binding check
        that follows refuses it.
        """
        approval = task.get("approval") or {}
        pending = approval.get("pending_rebase")
        if not pending:
            return
        ref = f"refs/heads/{task['branch']}"
        reviewed, onto, new_tip = pending["from"], pending["onto"], pending["new_tip"]
        branch_tip = _git(workspace, "rev-parse", "--verify", "--quiet", ref, check=False)
        if _git(workspace, "symbolic-ref", "--quiet", "HEAD", check=False) != ref:
            return
        if reviewed != approval.get("revision", approval.get("branch_tip")):
            del approval["pending_rebase"]
            self.store.save(data)
            raise SafetyError(
                f"refusing merge: a pending rebase from {reviewed[:10]} does not start at the approved "
                f"revision, so it was discarded; re-review is required: helm task approve {task['id']}"
            )
        if branch_tip == reviewed and not forward:
            # Nothing moved before the crash: this merge decides afresh.
            del approval["pending_rebase"]
            self.store.save(data)
            return
        if (
            branch_tip not in {reviewed, new_tip}
            or not _is_ancestor(workspace, onto, new_tip)
            or _patch_fingerprint(workspace, onto, new_tip) != pending["fingerprint"]
        ):
            return
        clobbered = _ignored_collisions(workspace, new_tip)
        if clobbered:
            if branch_tip == reviewed:
                del approval["pending_rebase"]
                self.store.save(data)
            raise SafetyError(
                f"refusing --rebase: {onto[:10]} tracks {', '.join(clobbered)}, which the task worktree "
                "holds as ignored untracked file(s) a rebase would overwrite; move them aside and retry"
            )
        if branch_tip == reviewed:
            if not self._workspace_clean(workspace):
                return
            _git(workspace, "update-ref", "-m", "helm: verified merge rebase", ref, new_tip, reviewed)
            files_at_reviewed = True
        else:
            files_at_reviewed = (
                _git(workspace, "write-tree") == _git(workspace, "rev-parse", f"{reviewed}^{{tree}}")
                and not _git(workspace, "diff", "--name-only")
            )
            if not files_at_reviewed and not self._workspace_clean(workspace):
                return
        if files_at_reviewed:
            _git(workspace, "read-tree", "-m", "-u", reviewed, new_tip)
        fingerprint = pending["fingerprint"]
        approval.setdefault("approved_revision", reviewed)
        approval.update({
            "revision": new_tip,
            "branch_tip": new_tip,
            "tree": _git(workspace, "rev-parse", f"{new_tip}^{{tree}}"),
            "rebased_from": reviewed,
            "rebased_onto": onto,
            "reviewed_fingerprint": fingerprint,
            "patch_id": fingerprint["patch_id"],
            "rebased_at": now(),
        })
        del approval["pending_rebase"]
        self._message(
            data,
            project,
            task,
            None,
            "approval-rebased",
            f"Approval re-bound to {task['branch']} rebased from {reviewed[:12]} onto {onto[:12]}: "
            f"the same {fingerprint['count']} commit(s) and patch {fingerprint['patch_id'][:12]}",
            {
                "rebased_from": reviewed,
                "rebased_onto": onto,
                "revision": new_tip,
                "patch_id": fingerprint["patch_id"],
                "commit_patch_ids": fingerprint["commit_patch_ids"],
            },
        )
        self.store.save(data)
    def _remove_task_branch(
        self,
        data: dict[str, Any],
        project: dict[str, Any],
        task: dict[str, Any],
        *,
        force: bool,
    ) -> None:
        """Delete a cleaned task's own branch without discarding its work.

        Cleanup refuses a dirty workspace to preserve work; commits the base
        branch does not have are that same work one step further along, so an
        unmerged branch survives cleanup too and says so. Without this the
        worktree went away and the branch stayed forever, so every cleaned
        task leaked a `helm/<project>/<task>` ref nobody could account for.
        """
        branch = task["branch"]
        # Only ever the branch Helm itself named for this task -- including the
        # ticketed form, which this test used to miss, leaking every ticketed
        # task's ref. A record that somehow carried a base or user branch must
        # not be deletable here.
        if not task_owns_branch(task):
            return
        root = canonical(project["root"])
        ref = f"refs/heads/{branch}"
        if not _git(root, "rev-parse", "--verify", "--quiet", ref, check=False):
            task["branch_removed"] = True
            self._shed_adopted_refs(data, project, task, root)
            return
        # A registration whose directory is already gone still makes git call
        # the branch checked out, which would refuse the delete below.
        _git(root, "worktree", "prune", check=False)
        if task.get("status") == "discarded" and task.get("discard"):
            # The commander already decided this work is unwanted, and the
            # discard recorded the tip that recovers it. Keeping the branch as
            # "the only copy" would undo that decision, so cleanup finishes
            # what the discard could not.
            _git(root, "branch", "-D", branch, check=False)
            removed = not _git(root, "rev-parse", "--verify", "--quiet", ref, check=False)
            task["branch_removed"] = removed
            self._message(
                data, project, task, None, "cleanup",
                f"Discarded task branch {branch} deleted" if removed
                else f"Discarded task branch {branch} could not be deleted; it may be checked out elsewhere",
                {"branch": branch},
            )
            if removed:
                task["branch_removed_at"] = now()
                (task.get("discard") or {})["incomplete"] = None
                self._shed_adopted_refs(data, project, task, root)
            return
        # Forced or not, a branch that is the ONLY copy of its commits is never
        # deleted. --delete-branch used to skip even the base comparison below,
        # so a stopped PR task's branch went with commits no remote had. Only
        # reachability counts as "somewhere else": any remote ref, or the base
        # branch a local merge lands on.
        elsewhere = ["--remotes"]
        base_ref = f"refs/heads/{task['base_branch']}"
        if _git(root, "rev-parse", "--verify", "--quiet", base_ref, check=False):
            elsewhere.append(base_ref)
        # A merged PR is the forge holding its commits: a squash merge leaves
        # the branch's own commits unreachable from main, and the forge deletes
        # the head branch after merging, so no remote ref may name them -- yet
        # the pull request keeps them. But only the commits it merged. The
        # merged flag alone once covered the whole local branch, so a
        # follow-up commit made after the merge -- on no remote, in no PR --
        # was deleted with it. So the head the forge confirmed it merged is
        # what counts as delivered, and only what that head reaches.
        merged_head = self._merged_pr_head(root, task)
        if merged_head:
            elsewhere.append(merged_head)
        only_here = _git(
            root, "rev-list", "--count", branch, "--not", *elsewhere, check=False
        ).strip()
        unpushed = int(only_here) if only_here.isdigit() else None
        if unpushed != 0:
            task["branch_removed"] = False
            detail = (
                f"{unpushed} commit(s) on it are not on any remote, on "
                f"{task['base_branch']}"
                + (f", or in the merged pull request (head {merged_head[:12]})" if merged_head else "")
                + ", so this branch is their only copy"
                if unpushed
                else "whether its commits exist anywhere else could not be determined"
            )
            self._message(
                data, project, task, None, "cleanup",
                f"Task branch {branch} kept: {detail}. Push it, or delete it "
                f"yourself with git branch -D {branch} if the work is unwanted",
                {"branch": branch, "unpushed": unpushed},
            )
            return
        counted = _git(
            root, "rev-list", "--count", f"{task['base_branch']}..{branch}", check=False
        )
        unmerged = int(counted) if counted.isdigit() else None
        if not force and unmerged != 0:
            task["branch_removed"] = False
            detail = (
                f"{unmerged} commit(s) not in {task['base_branch']}"
                if unmerged
                else f"its state against {task['base_branch']} could not be determined"
            )
            self._message(
                data, project, task, None, "cleanup",
                f"Task branch {branch} kept: {detail}; discard it with --delete-branch",
                {"branch": branch, "unmerged": unmerged},
            )
            return
        _git(root, "branch", "-D" if force else "-d", branch, check=False)
        removed = not _git(root, "rev-parse", "--verify", "--quiet", ref, check=False)
        task["branch_removed"] = removed
        self._message(
            data, project, task, None, "cleanup",
            f"Task branch {branch} deleted" if removed
            else f"Task branch {branch} could not be deleted; it may be checked out elsewhere",
            {"branch": branch, "unmerged": unmerged},
        )
        if removed:
            self._shed_adopted_refs(data, project, task, root)
    def _shed_adopted_refs(
        self,
        data: dict[str, Any],
        project: dict[str, Any],
        task: dict[str, Any],
        root: Path,
    ) -> None:
        """Let go of the refs `--adopt-dirty-base` anchored, with the branch.

        Only once the task's first commit -- the adopted changes -- is on a
        remote, the base branch or a merged pull request's head. Until then
        the refs may be the only copy, so they stay and are named as held.
        """
        adopted = task.get("adopted_base_changes")
        if not adopted or adopted.get("refs_removed"):
            return
        elsewhere = ["--remotes"]
        base_ref = f"refs/heads/{task['base_branch']}"
        if _git(root, "rev-parse", "--verify", "--quiet", base_ref, check=False):
            elsewhere.append(base_ref)
        merged_head = self._merged_pr_head(root, task)
        if merged_head:
            elsewhere.append(merged_head)
        kept = shed_adopted_refs(root, adopted, elsewhere)
        if kept:
            self._message(
                data, project, task, None, "cleanup",
                f"Adopted-changes refs kept: {kept}",
                {"refs": list(adopted.get("refs") or [])},
            )
            return
        adopted["refs_removed"] = True
        adopted["refs_removed_at"] = now()
    def _merged_pr_head(self, root: Path, task: dict[str, Any]) -> str | None:
        """The PR head commit the forge confirmed it merged, if this checkout has it."""
        delivery = task.get("delivery") or {}
        if delivery.get("state") != "pr-merged":
            return None
        head = str(delivery.get("merged_head") or "").strip().lower()
        if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", head):
            return None
        found = _git(
            root, "rev-parse", "--verify", "--quiet", f"{head}^{{commit}}", check=False
        ).strip()
        return head if found == head else None

    def _live_work_refusal(self, task: dict[str, Any]) -> str | None:
        """Why cleanup must not touch this task whatever its status says, or None.

        Read from the records that describe the work -- the PR Helm recorded
        and the approval hold -- never from `status`, because status is the
        one word other paths overwrite. A stopped worker once wrote `failed`
        over `pr-open`, the sweep then judged a live PR by that word, and its
        branch went with commits that existed nowhere else.
        """
        delivery = task.get("delivery") or {}
        url = str(delivery.get("url") or "").strip()
        if url and delivery.get("state") not in {"pr-merged", "pr-closed"}:
            return (
                f"its pull request {url} is not merged or closed; if it has "
                f"since settled, record it first with: helm task pr-sync {task['id']}"
            )
        hold = self.task_hold(task)
        if hold is not None:
            return (
                f"it has an open approval hold for {hold.get('action')} "
                f"({hold.get('id')}, {hold.get('status')}); answer it, or recover "
                f"it with: helm approval repair {task['id']}"
            )
        return None
    def _release_hold(
        self, data: dict[str, Any], project: dict[str, Any], task: dict[str, Any]
    ) -> str | None:
        """Why this task still holds something, or None when it can be released."""
        if task.get("role") in WORKTREELESS_ROLES:
            # No checkout and no branch; there is no work product to lose.
            return None
        if task["status"] in {"blocked", "failed"}:
            return f"{task['status']}: its log is the diagnosis"
        if task["status"] == "approval-needed":
            return "waiting on a human decision"
        if task["status"] in {"created", "allocated", "running"}:
            return f"still {task['status']}"
        if task["status"] == "discarded":
            # Settled, but only released once it actually holds nothing: a
            # discard that could not delete its branch must not be reported
            # as released while the branch is still there.
            retained = self.task_retained_resources(task, data)
            if not retained:
                return None
            why = (task.get("discard") or {}).get("incomplete")
            return (
                f"discarded, but still holds {', '.join(retained)}"
                + (f" ({why})" if why else "")
                + f"; finish it with helm task discard {task['id']} --confirm --note \"...\""
            )
        if task["status"] in {"merged", "pr-merged"}:
            return None
        if task["status"] == "pr-open":
            return "PR open; monitor comments/checks until it merges"
        live = self._live_work_refusal(task)
        if live is not None:
            return live
        branch = task.get("branch")
        if not branch:
            return None
        root = canonical(project["root"])
        if not _git(root, "show-ref", "--verify", f"refs/heads/{branch}", check=False):
            return None
        ahead = _git(
            root, "rev-list", "--count", f"{task['base_branch']}..{branch}", check=False
        ).strip()
        if ahead and ahead != "0":
            # The change itself. Completed is not delivered: it is still
            # awaiting review, and review reads the branch.
            return f"holds {ahead} unmerged commit(s) on {branch}"
        return None
    @staticmethod
    def _escalation_awaiting(data: dict[str, Any], worker_id: str) -> bool:
        """Has this worker asked something that nothing has answered yet?

        Ordered by position in the message log rather than by timestamp,
        because two records written inside the same second are ordered by the
        log and not by their stamps, and the whole question is which came
        last.
        """
        asked = answered = -1
        for index, message in enumerate(data.get("messages", [])):
            if message.get("worker_id") != worker_id:
                continue
            if message.get("kind") in {"question", "blocker"}:
                asked = index
            elif message.get("kind") == "answer":
                answered = index
        return asked > answered

    def sweep_residue_under_grants(self, *, now_epoch: float | None = None) -> dict[str, Any]:
        """Shed what delivered and stale tasks still hold, where a cleanup grant says so.

        Cleanup stays the commander's decision; a grant is that decision made
        once. A delivered task (`merged`, `pr-merged`) holds nothing worth
        keeping, so its worktree, worker directories and branch go. With
        `stale_days` on the grant, a failed or never-launched task older than
        that goes too, branch included, and a completed-but-undelivered one
        sheds its worktree and directories while its branch -- finished work
        nobody decided on -- is kept and named. Every refusal cleanup would
        make by hand it still makes here, and is reported.
        """
        import time

        current = time.time() if now_epoch is None else now_epoch
        data = self.store.load()
        cleaned: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []
        without_grant = 0
        for task in sorted(data.get("tasks", {}).values(), key=lambda t: t.get("created_at") or ""):
            retained = self.task_retained_resources(task, data)
            if not retained:
                continue
            status = task.get("status")
            if status in {"approval-needed", "approved", "pr-open"} or task.get("role") == "foreman":
                continue
            grant = self.approval_grant_for("cleanup", task.get("project_id"))
            if grant is None:
                without_grant += 1
                continue
            delivered = status in DELIVERED_TASK_STATES
            stale_days = grant.get("stale_days")
            created = _stamp_epoch(task.get("created_at"))
            age_days = (current - created) / 86400 if created else 0.0
            if delivered:
                reason, delete_branch = f"delivered ({status})", True
            elif stale_days is not None and age_days >= stale_days and status in {"failed", "created", "allocated", "blocked"}:
                reason, delete_branch = f"{status} for {age_days:.0f} days", True
            elif stale_days is not None and age_days >= stale_days and status == "completed":
                reason, delete_branch = f"completed but undelivered for {age_days:.0f} days", False
            else:
                continue
            # The status check above is a first cut, not the protection: the
            # status is exactly what a stopped worker used to overwrite.
            live = self._live_work_refusal(task)
            if live is not None:
                skipped.append({"task_id": task["id"], "reason": _safe_text(live)[:160]})
                continue
            # A SWEEP THAT CAN SHED NOTHING MUST NOT RUN. A completed but
            # undelivered task keeps its branch by design -- that is finished
            # work nobody has decided on -- so once its worktree and worker
            # directories are gone, the branch is the only thing left and this
            # pass is forbidden to touch it. Cleanup would run, report the
            # branch as kept, and leave the task holding exactly what it held
            # before, which makes it eligible again on the very next pass.
            #
            # Unguarded that is not a harmless no-op. Every pass writes a
            # cleanup record and re-answers the task's own escalation, so one
            # such task grows the state document without bound -- it reached
            # two thousand cleanup records and twenty-four megabytes here, and
            # every command every live worker runs reads and rewrites that
            # file. Counted structurally, on the same two predicates that put
            # the branch in the list, rather than by matching its wording.
            holds_branch = task_owns_branch(task) and not task.get("branch_removed")
            if not delete_branch and len(retained) - (1 if holds_branch else 0) <= 0:
                skipped.append({
                    "task_id": task["id"],
                    "reason": f"{reason}; only its branch is left and this sweep keeps branches",
                })
                continue
            try:
                self.cleanup_task(task["id"], delete_branch=delete_branch)
            except (SafetyError, HelmError) as exc:
                skipped.append({"task_id": task["id"], "reason": _safe_text(str(exc))[:160]})
                continue
            with self.store.locked() as live:
                record = live["tasks"].get(task["id"])
                if record is not None:
                    record["cleaned_under_grant"] = grant["id"]
                    record["cleaned_under_grant_reason"] = reason
            cleaned.append({"task_id": task["id"], "reason": reason, "grant_id": grant["id"]})
        return {"cleaned": cleaned, "skipped": skipped, "without_grant": without_grant}

    def release_project(self, project_id: str) -> dict[str, Any]:
        """Release what a finished project still holds, and report what it kept.

        Closing a project's space releases the pane and nothing else, so the
        worktrees, worker directories and branches stayed. That is each
        decision behaving correctly and no step ever saying "this project is
        done, let go of what it holds" -- which is how tens of gigabytes
        accumulated behind projects Helm considered finished, with nothing
        reporting it.

        Deliberately a command rather than a side effect of the space closing.
        A human closing their own pane must not delete work, and a health check
        must not either: a completed task is not a delivered one, and its
        branch is what a review reads.

        What is kept is returned with the reason, because residue nobody is
        told about is how this got to 35 GB in the first place.
        """
        data = self.store.load()
        project = self._project(data, project_id)
        running = [
            worker["id"]
            for worker in data["workers"].values()
            if worker.get("project_id") == project_id and worker.get("status") == "running"
        ]
        if running:
            raise SafetyError(
                f"{project_id} still has running worker(s): {', '.join(sorted(running))}. "
                "Let them finish or stop them first."
            )
        released: list[str] = []
        kept: list[dict[str, str]] = []
        for task in sorted(
            (t for t in data["tasks"].values() if t.get("project_id") == project_id),
            key=lambda t: t.get("created_at") or "",
        ):
            hold = self._release_hold(data, project, task)
            if hold is not None:
                kept.append({"task_id": task["id"], "reason": hold})
                continue
            try:
                self.cleanup_task(task["id"])
                released.append(task["id"])
            except (SafetyError, HelmError) as exc:
                kept.append({"task_id": task["id"], "reason": _safe_text(str(exc))[:160]})
        return {"project_id": project_id, "released": released, "kept": kept}
    def cleanup_task(self, task_id: str, *, delete_branch: bool = False) -> dict[str, Any]:
        with self.store.locked() as data:
            task = self._task(data, task_id)
            project = self._project(data, task["project_id"])
            # Before anything else, and whatever the status says: a live PR or
            # an open approval is work someone is still deciding about.
            live = self._live_work_refusal(task)
            if live is not None:
                raise SafetyError(f"refusing cleanup of task {task_id}: {live}")
            # A task that never launched a worker is shed here too: it holds a
            # checkout and nothing else, and it is the one shape that could
            # never satisfy "a terminal worker" no matter how long it waited.
            self._require_terminal_worker(data, task, "cleanup", allow_never_started=True)
            # Cleaning up a task that escalated IS the human answering it. The
            # ask stays live until something is recorded as an answer, and
            # nothing was: `helm worker answer` refuses a settled session, and
            # cleanup left the task `blocked`, so the escalation sat in the
            # attention list permanently. Twelve of them accumulated, some for
            # days, crowding out the asks a human could still act on -- and
            # every one of them had already been dealt with or abandoned.
            #
            # Recorded as an explicit answer rather than by deleting the
            # blocker, so what the worker reported survives in the log and the
            # decision to stop pursuing it is visible beside it.
            #
            # Only where an escalation is actually still open. Answering
            # unconditionally means a second cleanup of the same task writes a
            # second answer to a question already settled -- and a cleanup that
            # repeats writes one every time, which is how the same worker
            # collected eighteen hundred identical answers. The predicate is
            # the one the health check uses: the last escalation this worker
            # made is later than the last answer it was given.
            for worker in data.get("workers", {}).values():
                if worker.get("task_id") != task["id"]:
                    continue
                if not self._escalation_awaiting(data, worker["id"]):
                    continue
                self._message(
                    data, project, task, worker, "answer",
                    "Resolved by cleanup: the commander cleared this task's "
                    "residue, so its escalation is no longer awaiting an answer.",
                    {"source": "cleanup"},
                )
            # A task no worker was ever assigned to holds a checkout with
            # nothing in it. The gate below exists to stop a directory being
            # pulled out from under work that is not reviewed yet -- and there
            # is no such work here, because none ever ran. Keyed on "never had
            # a worker" rather than on the status, so a task that is merely
            # *between* create and launch is still protected the moment one is
            # assigned, and `_require_terminal_worker` above already refuses
            # while any worker of this task is running.
            never_ran = not self._task_workers(data, task["id"])
            if (
                not never_ran
                # A discarded task was already let go of by the commander;
                # cleaning it again only reconciles what is left.
                and task["status"] not in {"completed", "failed", "merged", "pr-merged", "discarded"}
                # The status gate protects a checkout: work not yet reviewed,
                # or waiting on approval, must not have the directory holding
                # it removed underneath. A role with no worktree has no such
                # directory -- a foreman's workspace is empty and its branch
                # does not exist -- and the record of why it stopped is its
                # blocker message, which lives in state and outlives cleanup.
                #
                # Applying the gate to them meant a foreman that escalated --
                # which is how a foreman is supposed to end -- left an empty
                # directory that nothing could ever shed, one per escalation,
                # for the life of the root.
                and task.get("role") not in WORKTREELESS_ROLES
            ):
                # `pr-open` is the one status here that is routinely stale
                # rather than genuinely unfinished. Nothing polls a pull
                # request after Helm hands it over, so a PR that merged hours
                # ago still reads as open, and this refusal -- correct on the
                # record it can see -- is the only thing the commander meets.
                # It said "preserve work awaiting approval" about work that had
                # already landed, with no hint that a command exists to settle
                # the question. Naming it costs nothing and turns a dead end
                # into one step.
                if task["status"] == "pr-open":
                    raise SafetyError(
                        "task is recorded as pr-open, so cleanup would remove a checkout whose "
                        "review may still be live. If the PR has since merged or closed, settle "
                        f"the record first with: helm task pr-sync {task['id']}"
                    )
                raise SafetyError(
                    "cleanup is allowed only for completed, failed, or merged tasks; preserve work awaiting approval"
                )
            # A worktree removed outside Helm -- by hand, or by a tool that
            # got there first -- left the record claiming it still exists,
            # with cleanup the only command that could correct it and cleanup
            # refusing because the directory was gone. Reconcile instead:
            # there is nothing to protect in a directory that is not there,
            # and a record nobody can correct is its own kind of failure.
            if task.get("workspace_removed") or not canonical(task["workspace"]).exists():
                if not task.get("workspace_removed"):
                    task["workspace_removed"] = True
                    task["workspace_removed_at"] = now()
                    self._message(
                        data, project, task, None, "cleanup",
                        "Worker workspace was already gone; record reconciled", {},
                    )
                # A reconciled record still owns its branch, and this early
                # return was the one cleanup path that could never shed it.
                # It owns its worker directories for the same reason: a task
                # cleaned before those were removed at all would otherwise have
                # no command able to reach them again.
                self._remove_worker_directories_locked(data, task)
                self._remove_task_branch(data, project, task, force=delete_branch)
                self.resolve_delivery_decisions(
                    project["id"], reason="cleaned up", data=data
                )
                with contextlib.suppress(HelmError, OSError):
                    self.refresh_finalization_decisions(project["id"], data=data)
                return task
            workspace = self._verify_workspace_record(data, project, task)
            # WORKTREELESS_ROLES own a directory, not a checkout, so neither has
            # git state to be dirty. The exemption named only `foreman`, which
            # left every reviewer cleanup running a git check against a
            # directory that is not a repository -- see `_workspace_clean`.
            if task.get("role") not in WORKTREELESS_ROLES and not self._workspace_clean(workspace):
                raise SafetyError("refusing cleanup: workspace is dirty or has unresolved changes")
            # The clean check above is a snapshot; a session still alive in
            # this directory can write to it a moment later, and the removal
            # below is forced. Stopping the worker is what ends the session,
            # and it records the exit this looks for.
            still_live = [
                worker
                for worker in self._task_workers(data, task["id"])
                if self._session_still_live(worker)
            ]
            if still_live:
                raise SafetyError(
                    f"refusing cleanup: worker {still_live[0]['id']} reported a terminal result "
                    f"but its session has not ended; end it with "
                    f"helm worker stop {still_live[0]['id']} first"
                )
            # --force is safe here and necessary. Git refuses outright to
            # remove a worktree containing populated submodules, which made
            # cleanup impossible for any project that has one -- their
            # worktrees accumulated forever with no supported way to remove
            # them. The check --force overrides is git's own dirty check, and
            # Helm has already done that itself two lines above and refused;
            # so this widens nothing, it only gets past the submodule refusal.
            # A read-only task's directory tree was locked to keep an agent
            # from writing into it; removal is Helm's own doing and needs the
            # write bit back first, or `rmtree`/`worktree remove` cannot even
            # unlink the files it just confirmed are clean.
            if task.get("read_only"):
                self._set_workspace_writable(workspace, writable=True)
            if task.get("role") in WORKTREELESS_ROLES:
                # A plain Helm-owned directory, so there is no worktree to
                # deregister -- and _verify_workspace_record has just confirmed
                # it is inside Helm's own state before anything is removed.
                shutil.rmtree(workspace)
            else:
                _git(canonical(project["root"]), "worktree", "remove", "--force", str(workspace))
            task["workspace_removed"] = True
            task["workspace_removed_at"] = now()
            self._remove_worker_directories_locked(data, task)
            self._message(data, project, task, None, "cleanup", "Clean worker workspace removed", {})
            self._remove_task_branch(data, project, task, force=delete_branch)
            self.resolve_delivery_decisions(
                project["id"], reason="cleaned up", data=data
            )
            # Cleanup is what answers this gate -- but only for what it
            # actually shed. A branch kept because it holds unmerged commits
            # leaves the item open, now naming just the branch.
            with contextlib.suppress(HelmError, OSError):
                self.refresh_finalization_decisions(project["id"], data=data)
            return task

    def discard_task(
        self, task_id: str, *, note: str, force_dirty: bool = False
    ) -> dict[str, Any]:
        """Throw away a task's unwanted work: its worktree and its branch.

        Cleanup keeps work on purpose. It refuses a task waiting on approval,
        and it never deletes a branch that is the only copy of its commits.
        That is right while nobody has decided, and a dead end once somebody
        has: an approved change the commander no longer wants could only be
        removed by hand-editing state. This is that decision, made explicitly
        and only at the root.

        Before anything is deleted, the branch, its tip and how many of its
        commits no remote holds are written to the task record and saved, so
        a discard can always be undone from that sha while the reflog keeps
        it. Nothing outside this one task's worktree, worker directories and
        branch is touched.
        """
        authority = self.authority("discarding a task's work")
        reason = _safe_text(note).strip()
        if not reason:
            raise HelmError("say why the work is being discarded with --note")
        with self.store.locked() as data:
            task = self._task(data, task_id)
            project = self._project(data, task["project_id"])
            status = task.get("status")
            # A discard that could not finish -- a branch checked out
            # elsewhere, a worktree git would not remove -- is finished by
            # running it again. The decision was already made and recorded,
            # so the second run only removes what is left.
            finishing = status == "discarded"
            if finishing and not self.task_retained_resources(task, data):
                raise HelmError(f"task {task_id} is already discarded and holds nothing")
            if status in DELIVERED_TASK_STATES:
                raise SafetyError(
                    f"refusing discard of task {task_id}: it is {status}, so its work "
                    "is already delivered and there is nothing to throw away"
                )
            # Read from the PR record as well as the status, for the reason
            # `_live_work_refusal` gives: status is the word other paths
            # overwrite, and a PR is a copy someone else is still reviewing.
            delivery = task.get("delivery") or {}
            url = str(delivery.get("url") or "").strip()
            if status == "pr-open" or (url and delivery.get("state") not in {"pr-merged", "pr-closed"}):
                raise SafetyError(
                    f"refusing discard of task {task_id}: its pull request "
                    f"{url or '(recorded as open)'} still exists. Close the PR first, "
                    f"then record it with: helm task pr-sync {task_id}"
                )
            live = [
                worker
                for worker in self._task_workers(data, task_id)
                if worker.get("status") == "running"
                # A removed directory took the exit record with it; it was
                # only removed because the session had already ended.
                or (not worker.get("directory_removed") and self._session_still_live(worker))
            ]
            if live:
                raise SafetyError(
                    f"refusing discard of task {task_id}: worker {live[0]['id']} is still "
                    f"live; stop it first with helm worker stop {live[0]['id']}"
                )
            if task.get("role") == "foreman":
                tasks = data.get("tasks", {})
                driving = [
                    worker
                    for worker in data.get("workers", {}).values()
                    if worker.get("status") == "running"
                    and (tasks.get(worker.get("task_id")) or {}).get("created_by_task") == task_id
                ]
                if driving:
                    raise SafetyError(
                        f"refusing discard of lead task {task_id}: worker "
                        f"{driving[0]['id']} it started is still running; settle it first"
                    )
            hold = self.task_hold(task)
            if hold is not None and hold.get("status") == "in-flight":
                raise SafetyError(
                    f"refusing discard of task {task_id}: hold {hold['id']} is in flight, "
                    f"so the authorized {hold.get('action')} may already be happening; "
                    "its outcome has to be reported first"
                )
            checkout = task.get("role") not in WORKTREELESS_ROLES
            workspace = canonical(task["workspace"]) if task.get("workspace") else None
            present = (
                workspace is not None
                and not task.get("workspace_removed")
                and workspace.exists()
            )
            verified = False
            if present:
                try:
                    workspace = self._verify_workspace_record(data, project, task)
                    verified = True
                except SafetyError:
                    # A removal that failed part-way can leave a directory git
                    # no longer calls a worktree, and verification then refuses
                    # it forever. On a finishing run the commander's decision
                    # already covers it -- but only inside Helm's own state,
                    # where task worktrees are made; anything else is not ours
                    # to delete.
                    if (
                        not finishing
                        or not inside(workspace, self.store.directory)
                        or workspace == canonical(project["root"])
                    ):
                        raise
            previous = task.get("discard") or {}
            dirt = ""
            if verified and checkout and not self._workspace_clean(workspace):
                porcelain = _git(
                    workspace, "status", "--porcelain=v1", "--untracked-files=all", check=False
                )
                dirt = self._dirt_worth_keeping(porcelain) or "unresolved merge conflicts"
                # A finishing run does not ask again about changes the first
                # run already agreed to throw away.
                if not force_dirty and not previous.get("dirty_discarded"):
                    lines = dirt.splitlines()
                    shown = "; ".join(line.strip() for line in lines[:10])
                    more = f" and {len(lines) - 10} more" if len(lines) > 10 else ""
                    raise SafetyError(
                        f"refusing discard of task {task_id}: its worktree has uncommitted "
                        f"changes ({shown}{more}); commit or remove them, or pass "
                        "--force-dirty to throw them away too"
                    )
            # What is about to go is recorded, and saved, before anything goes.
            root = canonical(project["root"])
            branch = task.get("branch") if task_owns_branch(task) else None
            tip: str | None = None
            unpushed: int | None = None
            if branch and _git(
                root, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}", check=False
            ):
                tip = _git(root, "rev-parse", f"refs/heads/{branch}", check=False).strip() or None
                elsewhere = ["--remotes"]
                base_ref = f"refs/heads/{task.get('base_branch')}"
                if task.get("base_branch") and _git(
                    root, "rev-parse", "--verify", "--quiet", base_ref, check=False
                ):
                    elsewhere.append(base_ref)
                counted = _git(
                    root, "rev-list", "--count", branch, "--not", *elsewhere, check=False
                ).strip()
                unpushed = int(counted) if counted.isdigit() else None
            attempt = {
                "at": now(),
                "note": reason,
                "tip": tip,
                "unpushed_commits": unpushed,
                "dirty_discarded": dirt.splitlines() if dirt else [],
                "authority": authority.mode,
            }
            if finishing:
                # The first run's record is the decision and keeps its tip; a
                # finishing run is appended beside it, with the tip it saw in
                # case the branch moved in between.
                record = previous
                record.setdefault("finishes", []).append(attempt)
            else:
                record = {
                    "at": attempt["at"],
                    "from_status": status,
                    "note": reason,
                    "branch": branch,
                    "tip": tip,
                    "unpushed_commits": unpushed,
                    "dirty_discarded": attempt["dirty_discarded"],
                    "authority": authority.mode,
                }
            task["discard"] = record
            recovery = ""
            if tip:
                counted_text = "an unknown number of" if unpushed is None else str(unpushed)
                recovery = (
                    f". Branch {branch} is at {tip} with {counted_text} commit(s) no "
                    f"remote holds; recover it with: git branch {branch} {tip}"
                )
            self._message(
                data, project, task, None, "status",
                (
                    f"Commander is finishing the discard of this task: {reason}{recovery}"
                    if finishing
                    else f"Commander discarded this task's work: {reason}{recovery}"
                ),
                {"discard": attempt if finishing else record},
            )
            # Durable before the first deletion, so a failure part-way through
            # still leaves the sha that recovers the branch.
            self.store.save(data)
            # An open approval is a question nobody is going to answer now.
            if hold is not None:
                self._move_hold(
                    data, project, task, hold, "abandon",
                    detail=f"Approval hold withdrawn: the commander discarded the task ({reason})",
                    message_kind="approval-abandoned",
                )
            for worker in self._task_workers(data, task_id):
                if self._escalation_awaiting(data, worker["id"]):
                    self._message(
                        data, project, task, worker, "answer",
                        "Resolved by discard: the commander threw this task's work away, "
                        "so its escalation is no longer awaiting an answer.",
                        {"source": "discard"},
                    )
            # From here a failure is recorded, never raised. Raising would roll
            # back the hold withdrawal and the status with it, and a worktree
            # git half-removed would then be refused by verification forever.
            # Recorded, the task is `discarded`, the leftover is named in a
            # commander decision, and running discard again finishes it.
            problems: list[str] = []
            if present:
                try:
                    if task.get("read_only"):
                        self._set_workspace_writable(workspace, writable=True)
                    if checkout and verified:
                        _git(root, "worktree", "remove", "--force", str(workspace))
                    else:
                        # A plain Helm-owned directory, or a checkout git no
                        # longer recognises, both confirmed above to sit
                        # inside Helm's own state.
                        shutil.rmtree(workspace)
                        if checkout:
                            _git(root, "worktree", "prune", check=False)
                    present = False
                except (HelmError, OSError) as exc:
                    problems.append(
                        f"its worktree could not be removed: {_safe_text(str(exc)).strip()[:200]}"
                    )
            if not present and not task.get("workspace_removed"):
                task["workspace_removed"] = True
                task["workspace_removed_at"] = now()
            self._remove_worker_directories_locked(data, task)
            if tip:
                _git(root, "worktree", "prune", check=False)
                try:
                    _git(root, "branch", "-D", branch)
                except HelmError as exc:
                    problems.append(
                        f"branch {branch} could not be deleted: "
                        f"{_safe_text(str(exc)).strip()[:200]}"
                    )
                removed = not _git(
                    root, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}", check=False
                )
                task["branch_removed"] = removed
                if removed:
                    task["branch_removed_at"] = now()
                    self._shed_adopted_refs(data, project, task, root)
                elif not any(problem.startswith(f"branch {branch}") for problem in problems):
                    problems.append(f"branch {branch} is still there after deletion")
            elif branch:
                task["branch_removed"] = True
            record["incomplete"] = "; ".join(problems) if problems else None
            task["status"] = "discarded"
            task.setdefault("discarded_at", record["at"])
            if problems:
                self._message(
                    data, project, task, None, "cleanup",
                    f"Task discarded, but not everything could be removed: {record['incomplete']}. "
                    f"Fix that, then run helm task discard {task_id} again to finish",
                    {"discard": record},
                )
            else:
                self._message(
                    data, project, task, None, "cleanup",
                    "Task discarded: worktree removed"
                    + (f", branch {branch} deleted" if branch and task.get("branch_removed") else ""),
                    {"discard": record},
                )
            self.resolve_delivery_decisions(project["id"], reason="discarded", data=data)
            with contextlib.suppress(HelmError, OSError):
                self.refresh_finalization_decisions(project["id"], data=data)
            with contextlib.suppress(HelmError, OSError):
                self.refresh_failure_decisions(project["id"], data=data)
            result = dict(task)
        if hold is not None:
            with contextlib.suppress(HelmError, OSError):
                self.resolve_project_action_items(project["id"], hold["id"])
            self._settle_request_report(project["id"], task_id, "discarded")
        return result
