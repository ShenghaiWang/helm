"""The on-disk Helm state document: its schema version, migration and store."""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import tempfile
import time
from pathlib import Path
from typing import Any, Iterator

from .errors import HelmError, SafetyError
from .paths import _private_dir, _private_file, canonical


SCHEMA_VERSION = 2
#: Versions this build can open. An older document is migrated on load rather
#: than refused: the state that most needs repairing is the state written by
#: the build with the bug in it.
SUPPORTED_SCHEMA_VERSIONS = (1, 2)


def _migrate_state(data: dict[str, Any], version: int) -> dict[str, Any]:
    """Bring an older state document up to this build's schema, conservatively.

    v1 -> v2 moves each task's single `hold` into the `holds` history and
    downgrades any authorization it carried. A v1 `authorized` hold cannot say
    whether it was ever delivered, consumed, or acted on, and the safe reading
    of an unknown authorization is that it is not one: it becomes `invalidated`,
    so the commander is asked again rather than a stale agreement being spent.
    """
    if version >= 2:
        return data
    downgrade = {
        "waiting": "waiting",
        "authorized": "invalidated",
        "closed": "closed",
        "invalidated": "invalidated",
        "abandoned": "abandoned",
    }
    for task in data.get("tasks", {}).values():
        if not isinstance(task, dict):
            continue
        holds = task.get("holds")
        if not isinstance(holds, list):
            holds = []
        legacy = task.pop("hold", None)
        if isinstance(legacy, dict) and legacy.get("id"):
            legacy["status"] = downgrade.get(str(legacy.get("status")), "invalidated")
            legacy["migrated_from_schema"] = version
            if not any(
                isinstance(entry, dict) and entry.get("id") == legacy["id"] for entry in holds
            ):
                holds.append(legacy)
        task["holds"] = holds
    data["version"] = SCHEMA_VERSION
    return data


class StateStore:
    """A tiny JSON store with a process lock and atomic replacement."""

    def __init__(
        self,
        state_dir: str | os.PathLike[str] | None = None,
        *,
        helm_root: str | os.PathLike[str] | None = None,
        read_only: bool = False,
    ):
        configured = state_dir or os.environ.get("HELM_STATE_DIR") or "~/.helm"
        requested_directory = Path(configured).expanduser()
        if requested_directory.is_symlink():
            raise SafetyError(f"Helm state directory must not be a symlink: {requested_directory}")
        self.directory = canonical(configured)
        self._helm_root = canonical(helm_root) if helm_root else None
        self.state_file = self.directory / "state.json"
        self.lock_file = self.directory / ".lock"
        #: A store that must not change the root it is opened against. Opening
        #: a store normally *repairs* it -- the permissions below are tightened
        #: on the way in -- which is right for a command about to write, and
        #: wrong for one whose whole contract is that it changes nothing. A
        #: read-only store performs no repair and refuses every write, so
        #: "inspect without touching" is a property of the object rather than a
        #: promise each caller has to keep.
        self.read_only = read_only
        self._validate_open()
        #: The permission bits found on the way in. A read-only store leaves
        #: them exactly as found; an ordinary one repairs them immediately
        #: below, so anything wanting to report on the *found* state has to
        #: read it here rather than off the disk afterwards.
        self.opened_modes: dict[str, int] = {}
        if self.directory.exists():
            for path in (self.directory, self.state_file, self.lock_file):
                with contextlib.suppress(OSError):
                    if path.exists() and not path.is_symlink():
                        self.opened_modes[str(path)] = path.stat().st_mode & 0o777
            if not read_only:
                _private_dir(self.directory)
                _private_file(self.state_file)
                _private_file(self.lock_file)

    @staticmethod
    def empty() -> dict[str, Any]:
        return {
            "version": SCHEMA_VERSION,
            "projects": {},
            "tasks": {},
            "workers": {},
            "messages": [],
            "artifacts": [],
            "learning_proposals": [],
            # Standing approvals a human granted in advance.  Helm-owned
            # state, never a project file: a project's own files are untrusted
            # guidance and must never be able to authorize a protected action.
            "approval_grants": {},
            "config": {},
            # Presentation adapters own this generic namespace. Helm core
            # never interprets provider IDs or talks to a presentation service.
            "integrations": {},
        }

    def _validate_paths(self) -> None:
        """The half of the open check that reads no state at all.

        Split out from `_validate_open` so `load` can run it, parse once, and
        check the parsed document -- rather than parsing the whole file here
        and again immediately afterwards. It stays first, and separate,
        because refusing a symlinked state file is only meaningful before
        anything has read through that symlink.
        """
        if self.directory.is_symlink():
            raise SafetyError(f"Helm state directory must not be a symlink: {self.directory}")
        if self.state_file.is_symlink() or self.lock_file.is_symlink():
            raise SafetyError("Helm state and lock files must not be symlinks")
        if self._helm_root is not None and self.directory != self._helm_root / "state":
            raise SafetyError(
                f"Helm root state must be {self._helm_root / 'state'} (got {self.directory})"
            )

    def _validate_document(self, raw: Any) -> None:
        """The half that needs the parsed document, given one already parsed."""
        if not isinstance(raw, dict):
            raise HelmError(f"unsupported or corrupt Helm state: {self.state_file}")
        configured = raw.get("config", {}).get("helm_root") if isinstance(raw.get("config"), dict) else None
        if not configured:
            return
        if not isinstance(configured, str):
            raise HelmError(f"invalid persisted Helm root in {self.state_file}")
        persisted_root = canonical(configured)
        if self.directory != persisted_root / "state":
            raise SafetyError(
                f"state directory does not match its persisted Helm root: {self.directory} vs {persisted_root / 'state'}"
            )
        if self._helm_root is not None and self._helm_root != persisted_root:
            raise SafetyError(
                f"state is already configured for a different Helm root: {configured}"
            )

    def _validate_open(self) -> None:
        """Enforce one immutable root/state namespace on every store open."""
        self._validate_paths()
        if not self.state_file.exists():
            return
        self._validate_document(self._read_document()[1])

    def _read_document(self) -> tuple[str, Any]:
        """Read and parse the state file, or refuse in the one shape every reader here uses."""
        try:
            text = self.state_file.read_text(encoding="utf-8")
            return text, json.loads(text)
        # `UnicodeDecodeError` is raised by the decode, before json ever sees
        # the bytes, so a file that is merely not UTF-8 used to escape every
        # handler here as a traceback rather than the "cannot read" this
        # promises. Every JSON read in this module catches it for that reason.
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise HelmError(f"cannot read state {self.state_file}: {exc}") from exc

    def load(self) -> dict[str, Any]:
        return self._load()[0]

    def _load(self) -> tuple[dict[str, Any], str]:
        """The checked document, and the exact text it was parsed from.

        One parse, checks included: paths first, before anything reads
        through a symlink, then the persisted root against the document just
        parsed. There is no parse cache. One used to hand back a deep copy of
        the last parse, and on a mature root (tens of megabytes) that copy
        cost nearly twice what re-reading and re-parsing the file does.
        """
        self._validate_paths()
        if not self.state_file.exists():
            # The text an untouched empty root would be written as, so a
            # transaction that only looks never creates the file.
            empty = self.empty()
            return empty, self._encode(empty)
        text, data = self._read_document()
        self._validate_document(data)
        if not isinstance(data, dict) or data.get("version") not in SUPPORTED_SCHEMA_VERSIONS:
            raise HelmError(f"unsupported or corrupt Helm state: {self.state_file}")
        for key in ("projects", "tasks", "workers", "messages", "artifacts", "learning_proposals"):
            data.setdefault(key, {} if key in {"projects", "tasks", "workers"} else [])
        data.setdefault("approval_grants", {})
        data.setdefault("config", {})
        data.setdefault("integrations", {})
        # Migration on read, so a root written by the build that had the bug
        # opens here instead of being refused as corrupt. The upgraded document
        # is persisted by the next save; reading alone changes nothing on disk.
        # A document can carry a supported version and still be unwalkable --
        # `tasks` as a list parses, passes the version check, and then raises
        # an AttributeError from whichever caller iterates it first. That is a
        # traceback where every other corrupt-state path gives a clear refusal,
        # so the containers are checked here, once, for everybody.
        for key in ("projects", "tasks", "workers", "config", "approval_grants",
                    "integrations"):
            if not isinstance(data.get(key), dict):
                raise HelmError(
                    f"unusable Helm state shape in {self.state_file}: "
                    f"{key} is not an object"
                )
        for key in ("messages", "artifacts", "learning_proposals"):
            if not isinstance(data.get(key), list):
                raise HelmError(
                    f"unusable Helm state shape in {self.state_file}: "
                    f"{key} is not a list"
                )
        version = int(data.get("version") or 1)
        if version != SCHEMA_VERSION:
            data = _migrate_state(data, version)
        for task in data.get("tasks", {}).values():
            if isinstance(task, dict) and not isinstance(task.get("holds"), list):
                task["holds"] = []
        return data, text

    def configured_root(self) -> Path | None:
        """Return the persisted Helm root, if this store belongs to one."""
        # Paths only: every path below that reads anything reaches `load`,
        # which runs the document half itself. Asking for the full open check
        # here parsed the file a third time to reach the same verdict. The
        # write paths check the document too: `locked` the one it read under
        # the lock, `save` the one it is about to write.
        self._validate_paths()
        if self._helm_root is not None:
            if self.state_file.exists():
                data = self.load()
                configured = data.get("config", {}).get("helm_root")
                if configured and canonical(configured) != self._helm_root:
                    raise SafetyError(
                        f"state is already configured for a different Helm root: {configured}"
                    )
            return self._helm_root
        if not self.state_file.exists():
            return self.directory.parent if self.directory.name == "state" else None
        data = self.load()
        raw_root = data.get("config", {}).get("helm_root")
        if isinstance(raw_root, str) and raw_root:
            return canonical(raw_root)
        return self.directory.parent if self.directory.name == "state" else None

    def initialize_root(self, root: str | os.PathLike[str]) -> Path:
        """Create the root layout while preserving existing projects and state."""
        self._refuse_if_read_only("initializing a root")
        helm_root = canonical(root)
        if self.directory != helm_root / "state":
            raise SafetyError(
                f"Helm root state must be {helm_root / 'state'} (got {self.directory})"
            )
        self._validate_open()
        if helm_root.exists() and not helm_root.is_dir():
            raise HelmError(f"Helm root is not a directory: {helm_root}")
        helm_root.mkdir(parents=True, exist_ok=True)
        _private_dir(helm_root / "state")
        for child in ("projects", "domains", "agents"):
            child_path = helm_root / child
            if child_path.exists() and child_path.is_symlink():
                raise SafetyError(f"Helm-owned directory must not be a symlink: {child_path}")
            child_path.mkdir(exist_ok=True)
        with self.locked() as data:
            configured = data.get("config", {}).get("helm_root")
            if configured and canonical(configured) != helm_root:
                raise SafetyError(
                    f"state is already configured for a different Helm root: {configured}"
                )
            data.setdefault("config", {})["helm_root"] = str(helm_root)
        self._helm_root = helm_root
        return helm_root

    #: A save that is interrupted between writing its temporary file and
    #: renaming it leaves the temporary behind, and nothing collected those --
    #: each is a near-complete copy of the state file, so they accumulate into
    #: real disk. Swept only once old enough that no live save could own one.
    _ORPHAN_TEMP_AGE_SECONDS = 3600.0

    def _sweep_orphan_temporaries(self) -> None:
        cutoff = time.time() - self._ORPHAN_TEMP_AGE_SECONDS
        with contextlib.suppress(OSError):
            for candidate in self.directory.glob("state.*.tmp"):
                with contextlib.suppress(OSError):
                    if candidate.stat().st_mtime < cutoff:
                        candidate.unlink()

    def _refuse_if_read_only(self, operation: str) -> None:
        """A read-only store fails loudly rather than quietly writing.

        Enforced here, not left to each caller, because "this command does not
        write" is exactly the kind of claim that stays true only until someone
        adds a line to it.
        """
        if self.read_only:
            raise SafetyError(
                f"this Helm state store was opened read-only; {operation} is refused"
            )

    @staticmethod
    def _encode(data: dict[str, Any]) -> str:
        """The on-disk form: one sorted line, so equal documents are equal text.

        Not indented. `indent` sends json to its pure-Python encoder, which on
        a mature root took twice as long as the whole C-encoded document, and
        this runs under the global lock on every write. The default separators
        keep `"key": value` greppable.
        """
        return json.dumps(data, sort_keys=True) + "\n"

    def save(self, data: dict[str, Any]) -> None:
        self._write(data, self._encode(data))

    def _write(self, data: dict[str, Any], encoded: str) -> None:
        self._refuse_if_read_only("saving state")
        # The document being written is what must belong to this root. The
        # one on disk was checked when it was read: under the lock, by `locked`.
        self._validate_paths()
        self._validate_document(data)
        _private_dir(self.directory)
        _private_file(self.state_file)
        self._sweep_orphan_temporaries()
        fd, temporary = tempfile.mkstemp(prefix="state.", suffix=".tmp", dir=self.directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(encoded)
                stream.flush()
                os.fsync(stream.fileno())
            os.chmod(temporary, 0o600)
            os.replace(temporary, self.state_file)
            os.chmod(self.state_file, 0o600)
            # The file's bytes were fsynced above; the rename lives in the
            # directory, and a power loss before the directory reaches disk
            # can revert it to the previous document.
            with contextlib.suppress(OSError):
                dir_fd = os.open(self.directory, os.O_RDONLY)
                try:
                    os.fsync(dir_fd)
                finally:
                    os.close(dir_fd)
        finally:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(temporary)

    @contextlib.contextmanager
    def locked(self) -> Iterator[dict[str, Any]]:
        # Refused rather than merely unused: taking the lock creates and
        # chmods the lock file, which is a write to the root before the block
        # body has done anything at all.
        self._refuse_if_read_only("taking the state lock")
        # Paths only before the lock: the document is read, and its persisted
        # root checked, exactly once, under the lock, where it cannot change
        # between the check and the write.
        self._validate_paths()
        _private_dir(self.directory)
        _private_file(self.lock_file)
        with self.lock_file.open("a+", encoding="utf-8") as lock:
            os.chmod(self.lock_file, 0o600)
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            data, on_disk = self._load()
            # Write only what changed. This block used to save unconditionally,
            # and most callers under it observe rather than mutate -- a poll
            # that finds a worker still running changes nothing at all. Saving
            # anyway meant a directory sweep, a full sorted re-serialisation of
            # the whole document, an fsync and a rename, under the global
            # exclusive lock, for every look. On a mature root that document is
            # tens of megabytes, and one `worker launch` polling in its wait
            # loop held the lock so continuously that status pushes from every
            # other project queued behind it for forty-five minutes.
            #
            # The comparison is against the text just read, so a look costs one
            # serialisation, and a change writes that same serialisation. A file
            # not yet in this form (an older indented one, or a document `_load`
            # migrated or defaulted) differs, and is rewritten once.
            try:
                yield data
                encoded = self._encode(data)
                if encoded != on_disk:
                    self._write(data, encoded)
            finally:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
