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


def process_tree(root: int) -> dict[int, ProcessRow]:
    """`root` and every process below it, or {} when root is gone or unreadable."""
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
    rows: dict[int, ProcessRow] = {}
    for line in listing.splitlines():
        fields = line.split(None, 4)
        if len(fields) < 5 or not (fields[0].isdigit() and fields[1].isdigit()):
            continue
        cpu, elapsed = _clock_seconds(fields[2]), _clock_seconds(fields[3])
        if cpu is None or elapsed is None:
            continue
        pid = int(fields[0])
        rows[pid] = ProcessRow(pid, int(fields[1]), cpu, elapsed, Path(fields[4].strip()).name)
    if root not in rows:
        return {}
    children: dict[int, list[int]] = {}
    for row in rows.values():
        children.setdefault(row.ppid, []).append(row.pid)
    linux = Path("/proc/self/stat").exists()
    tree: dict[int, ProcessRow] = {}
    pending = [root]
    while pending:
        pid = pending.pop()
        if pid in tree:
            continue
        row = rows[pid]
        if linux:
            precise = _linux_cpu_seconds(pid)
            if precise is not None:
                row = ProcessRow(row.pid, row.ppid, precise, row.elapsed_seconds, row.command)
        tree[pid] = row
        pending.extend(children.get(pid, []))
    return tree


def busy_child(
    root: int,
    before: dict[int, ProcessRow],
    after: dict[int, ProcessRow],
    *,
    settle_seconds: float,
) -> BusyChild | None:
    """The busiest process below `root` that burned CPU between two samples.

    Only a process started `settle_seconds` or more after `root` counts. What
    starts with a session -- the agent under a wrapper shell, its MCP servers
    -- is the session itself, and an agent idling at a prompt still ticks.
    A command it launched later and that is using CPU is the agent waiting
    on its own tool, which is work, not a stall.
    """
    top = after.get(root)
    if top is None:
        return None
    busiest: tuple[float, ProcessRow] | None = None
    for pid, row in after.items():
        earlier = before.get(pid)
        if pid == root or earlier is None:
            continue
        if row.elapsed_seconds > top.elapsed_seconds - settle_seconds:
            continue
        burned = row.cpu_seconds - earlier.cpu_seconds
        if burned > 0 and (busiest is None or burned > busiest[0]):
            busiest = (burned, row)
    if busiest is None:
        return None
    return BusyChild(busiest[1].command, busiest[1].elapsed_seconds)
