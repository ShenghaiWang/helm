"""Reading the process table: ancestry and the pid of a worker Helm did not fork."""

from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass
from pathlib import Path


def _process_parents(pid: int) -> list[int]:
    """The pid chain above `pid`, oldest last, or [] when it cannot be read.

    Ancestry is the part of an agent's identity it cannot edit. A worker can
    unset a variable; it cannot make itself not be the child of the runner Helm
    started for it.
    """
    try:
        listing = subprocess.run(
            ["ps", "-Ao", "pid=,ppid="],
            check=True,
            text=True,
            capture_output=True,
            timeout=10,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    parents: dict[int, int] = {}
    for line in listing.splitlines():
        fields = line.split()
        if len(fields) >= 2 and fields[0].isdigit() and fields[1].isdigit():
            parents[int(fields[0])] = int(fields[1])
    chain: list[int] = []
    current = parents.get(pid)
    seen: set[int] = set()
    while current and current > 1 and current not in seen:
        seen.add(current)
        chain.append(current)
        current = parents.get(current)
    return chain


def _scan_worker_pid(worker_id: str, state_dir: Path) -> int | None:
    """Find the running process of a worker Helm did not fork itself.

    A Herdr-launched worker starts inside a pane, so Helm never holds its pid
    and the record keeps `pid: None` -- which makes `_pid_alive` answer "dead"
    for every one of them. Liveness then rests entirely on asking the provider
    whether the *pane* still exists, and a pane is not a process. Closing one
    left an agent running that Helm had already recorded as failed: it could
    no longer be addressed, `worker answer` refused it as gone, and `worker
    stop` had nothing to stop. The process had to be killed by hand.

    The match is the worker's own state path, not its bare id and not the
    executable name. Every runtime is handed `state/workers/<id>/context.json`
    in its prompt or as an `--add-dir`, so the path is in the agent's argv --
    while `helm worker answer <id>` carries only the bare id, and matching that
    would let a coordinator command masquerade as its own worker.

    Best-effort by design: an unreadable process table returns None and leaves
    the caller exactly where it was before. This narrows a blind spot; it does
    not become a second source of truth.
    """
    marker = str(Path(state_dir) / "workers" / worker_id)
    try:
        listing = subprocess.run(
            ["ps", "-Ao", "pid=,command="],
            check=True,
            text=True,
            capture_output=True,
            timeout=10,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    for line in listing.splitlines():
        pid_text, _, command = line.strip().partition(" ")
        if not pid_text.isdigit() or marker not in command:
            continue
        # The scan runs from a coordinator that may itself be inspecting this
        # worker; its own `ps`/`grep` line contains the marker too.
        if any(tool in command for tool in (" grep ", "ps -Ao", "/ps ")):
            continue
        return int(pid_text)
    return None


@dataclass(frozen=True)
class ProcessRow:
    pid: int
    ppid: int
    cpu_seconds: float
    elapsed_seconds: float
    command: str


@dataclass(frozen=True)
class BusyChild:
    command: str
    running_seconds: float


def _clock_seconds(text: str) -> float | None:
    """`[dd-][hh:]mm:ss[.ff]`, the shape both macOS and procps print."""
    days, _, clock = text.rpartition("-")
    try:
        total = 0.0
        for part in clock.split(":"):
            total = total * 60 + float(part)
        return total + (float(days) * 86400 if days else 0.0)
    except ValueError:
        return None


def _linux_cpu_seconds(pid: int) -> float | None:
    # procps prints cpu time in whole seconds, too coarse to see a one-second
    # sample move; /proc has it in clock ticks.
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
        fields = stat[stat.rindex(")") + 2 :].split()
        return (int(fields[11]) + int(fields[12])) / os.sysconf("SC_CLK_TCK")
    except (OSError, ValueError, IndexError):
        return None



def process_table() -> dict[int, ProcessRow]:
    """Every process, or {} when the table cannot be read."""
    try:
        listing = subprocess.run(
            ["ps", "-Ao", "pid=,ppid=,time=,etime=,comm="],
            check=True,
            text=True,
            capture_output=True,
            timeout=10,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return {}
    linux = Path("/proc/self/stat").exists()
    rows: dict[int, ProcessRow] = {}
    for line in listing.splitlines():
        fields = line.split(None, 4)
        if len(fields) < 5 or not (fields[0].isdigit() and fields[1].isdigit()):
            continue
        pid = int(fields[0])
        cpu = (_linux_cpu_seconds(pid) if linux else None) or _clock_seconds(fields[2])
        elapsed = _clock_seconds(fields[3])
        if cpu is None or elapsed is None:
            continue
        rows[pid] = ProcessRow(pid, int(fields[1]), cpu, elapsed, Path(fields[4].strip()).name)
    return rows


def busy_child(
    root: int,
    before: dict[int, ProcessRow],
    after: dict[int, ProcessRow],
    *,
    window_seconds: float,
    settle_seconds: float,
    min_share: float,
    session_depth: int = 0,
) -> BusyChild | None:
    """The busiest command below `root` using CPU between two table samples.

    The session is the process `session_depth` levels below `root`: the root
    itself for an agent or a runner that is one, its children for a turns
    runner, which starts a fresh agent every turn. A process counts only
    when it started `settle_seconds` or more after its session, because what
    starts with a session -- the agent under a wrapper, its MCP servers --
    is the session, and an agent idling at a prompt still ticks. It must
    also have used `min_share` of a core across the window: a timer wakeup
    is not work.
    """
    if root not in after:
        return None
    children: dict[int, list[int]] = {}
    for row in after.values():
        children.setdefault(row.ppid, []).append(row.pid)
    sessions = [root]
    for _ in range(session_depth):
        sessions = [child for pid in sessions for child in children.get(pid, [])]
    busiest: tuple[float, ProcessRow] | None = None
    for session in sessions:
        settled = after[session].elapsed_seconds - settle_seconds
        pending = list(children.get(session, []))
        while pending:
            pid = pending.pop()
            pending.extend(children.get(pid, []))
            row, earlier = after[pid], before.get(pid)
            if earlier is None or row.elapsed_seconds > settled:
                continue
            burned = row.cpu_seconds - earlier.cpu_seconds
            if burned >= min_share * window_seconds and (busiest is None or burned > busiest[0]):
                busiest = (burned, row)
    if busiest is None:
        return None
    return BusyChild(busiest[1].command, busiest[1].elapsed_seconds)


def _command_of(pid: int) -> str | None:
    """The command line `pid` runs, or None when it is gone or unreadable."""
    try:
        command = subprocess.run(
            ["ps", "-o", "command=", "-p", str(pid)],
            text=True,
            capture_output=True,
            timeout=10,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None
    return command or None


def _process_tree(root: int, known: frozenset[int] = frozenset()) -> tuple[set[int], set[int]] | None:
    """The processes `root` started, as (every pid seen, the ones still running).

    A pid belongs when it is `root`, a child of a member, or in a process
    group a member leads. Parentage alone loses a process the moment its
    parent dies and init adopts it; the group alone misses a tool command an
    agent runs in a session of its own, as Claude Code runs its Bash tool. So
    both, and `known` carries an earlier pass's members forward, because the
    runner a stop signals first is the parent the next pass can no longer
    see. Nothing outside that lineage is ever named. None when the process
    table cannot be read.
    """
    try:
        listing = subprocess.run(
            ["ps", "-Ao", "pid=,ppid=,pgid=,stat="],
            check=True,
            text=True,
            capture_output=True,
            timeout=10,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    table: list[tuple[int, int, int, str]] = []
    for line in listing.splitlines():
        fields = line.split()
        if len(fields) >= 4 and all(field.isdigit() for field in fields[:3]):
            table.append((int(fields[0]), int(fields[1]), int(fields[2]), fields[3]))
    members = set(known) | {root}
    grew = True
    while grew:
        grew = False
        for pid, ppid, pgid, _ in table:
            if pid > 1 and pid not in members and (ppid in members or pgid in members):
                members.add(pid)
                grew = True
    running = {pid for pid, _, _, stat in table if pid in members and not stat.startswith("Z")}
    return members, running
