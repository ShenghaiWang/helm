"""Reading the process table: ancestry and the pid of a worker Helm did not fork."""

from __future__ import annotations

import ctypes
import functools
import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any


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
class ToolActivity:
    """What the processes a session started late did across one sample window.

    `pids` are those still running, the run's identity from one pass to the
    next; `running_seconds` is the age of the oldest. `active` is whether
    the run did work inside the window.
    """

    pids: frozenset[int]
    command: str
    running_seconds: float
    active: bool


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
    # sample move; /proc has it in clock ticks, with the reaped children's
    # beside the process's own.
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
        fields = stat[stat.rindex(")") + 2 :].split()
        return sum(int(field) for field in fields[11:15]) / os.sysconf("SC_CLK_TCK")
    except (OSError, ValueError, IndexError):
        return None


class _RusageInfoV2(ctypes.Structure):
    # <libproc.h> rusage_info_v2: a uuid, then 18 counters; the reaped
    # children's user and system time are the 11th and 12th.
    _fields_ = [("uuid", ctypes.c_uint8 * 16), ("counters", ctypes.c_uint64 * 18)]


class _MachTimebase(ctypes.Structure):
    _fields_ = [("numer", ctypes.c_uint32), ("denom", ctypes.c_uint32)]


@functools.cache
def _darwin_rusage() -> tuple[Any, float] | None:
    """`proc_pid_rusage` and the seconds in one of its ticks, or None."""
    try:
        libproc = ctypes.CDLL("/usr/lib/libproc.dylib")
        system = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
        timebase = _MachTimebase()
        if system.mach_timebase_info(ctypes.byref(timebase)) != 0 or not timebase.denom:
            return None
        return libproc.proc_pid_rusage, timebase.numer / timebase.denom / 1e9
    except (OSError, AttributeError):
        return None


def _darwin_reaped_seconds(pid: int) -> float:
    """CPU time of the children `pid` has reaped; 0.0 when it cannot be read.

    macOS `ps` counts a process's own time only, and its `-S` no longer adds
    the children's, so a burst that starts and ends between two samples is
    invisible to it. The kernel still sums it into the parent.
    """
    rusage = _darwin_rusage()
    if rusage is None:
        return 0.0
    call, tick = rusage
    info = _RusageInfoV2()
    if call(pid, 2, ctypes.byref(info)) != 0:
        return 0.0
    return (info.counters[10] + info.counters[11]) * tick


def process_table() -> dict[int, ProcessRow]:
    """Every process, or {} when the table cannot be read.

    A row's CPU time includes the children the process has reaped, so the
    work of a child that came and went between two samples still shows, on
    its parent.
    """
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
    darwin = sys.platform == "darwin"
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
        if darwin:
            cpu += _darwin_reaped_seconds(pid)
        rows[pid] = ProcessRow(pid, int(fields[1]), cpu, elapsed, Path(fields[4].strip()).name)
    return rows


def _late_processes(
    root: int, table: dict[int, ProcessRow], settle_seconds: float, session_depth: int
) -> dict[int, ProcessRow]:
    """Every process below a session of `root` that started well after it.

    The session is the process `session_depth` levels below `root`: the root
    itself for an agent or a runner that is one, its children for a turns
    runner, which starts a fresh agent every turn. What starts with a session
    -- the agent under a wrapper, its MCP servers -- is the session, and an
    agent idling at a prompt still ticks.
    """
    if root not in table:
        return {}
    children: dict[int, list[int]] = {}
    for row in table.values():
        children.setdefault(row.ppid, []).append(row.pid)
    sessions = [root]
    for _ in range(session_depth):
        sessions = [child for pid in sessions for child in children.get(pid, [])]
    late: dict[int, ProcessRow] = {}
    for session in sessions:
        settled = table[session].elapsed_seconds - settle_seconds
        pending = list(children.get(session, []))
        while pending:
            pid = pending.pop()
            pending.extend(children.get(pid, []))
            if table[pid].elapsed_seconds <= settled:
                late[pid] = table[pid]
    return late


def tool_activity(
    root: int,
    before: dict[int, ProcessRow],
    after: dict[int, ProcessRow],
    *,
    window_seconds: float,
    settle_seconds: float,
    min_share: float,
    session_depth: int = 0,
) -> ToolActivity | None:
    """What a session's late-started processes did between two table samples.

    None when no such process is running at the second sample. The run is
    active when the whole late subtree used `min_share` of a core across the
    window, counting a process born inside it whole and, through its parent,
    a child reaped inside it. A test runner's pool forks a worker per file
    and idles its own main process, so no single process need be busy, or
    even exist in both samples, while the suite runs. A `sleep` in a polling
    loop costs nothing, so a leftover watcher is not work.
    """
    now = _late_processes(root, after, settle_seconds, session_depth)
    if not now:
        return None
    lasting = {pid for pid in now if pid in before}
    burned = {
        pid: max(0.0, row.cpu_seconds - (before[pid].cpu_seconds if pid in lasting else 0.0))
        for pid, row in now.items()
    }
    anchor = max(now.values(), key=lambda row: (row.elapsed_seconds, -row.pid))
    busiest = max((now[pid] for pid in lasting), key=lambda row: burned[row.pid], default=anchor)
    named = busiest if burned[busiest.pid] > 0 else anchor
    return ToolActivity(
        pids=frozenset(now),
        command=named.command,
        running_seconds=anchor.elapsed_seconds,
        active=sum(burned.values()) >= min_share * window_seconds,
    )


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
