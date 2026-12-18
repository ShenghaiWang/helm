#!/usr/bin/env python3
"""Drive the real `helm` CLI end to end inside a throwaway Helm root.

Every flow runs `python -m helm` from this checkout as a subprocess against a
sandbox root built with `helm init`, with fake agents standing in for real
agent CLIs. Nothing here imports Helm, so what passes is what a commander's
shell would see. Usage:

    python3.11 tools/verify/helm_verify.py all                 # every flow, fresh sandbox, teardown
    python3.11 tools/verify/helm_verify.py new                 # prints SANDBOX=<dir>
    python3.11 tools/verify/helm_verify.py flow <dir> <name>   # one flow; PASS/FAIL lines, exit 0/1
    python3.11 tools/verify/helm_verify.py helm <dir> -- <helm args>
    python3.11 tools/verify/helm_verify.py teardown <dir> [<keep>]  # kill its workers, keep evidence, remove it
    python3.11 tools/verify/helm_verify.py flows               # list flow names

Flows: doctor, small, reject, gates, rebase, skillsets, review-method,
archive-during-review, pending, isolation, read-only-rounds, readonly-review. `orca` drives the running Orca
app (a project entry, a task worktree entry, cleanup) and runs only when
named: `all orca` or `flow <dir> orca`.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

CHECKOUT = Path(__file__).resolve().parents[2]
MARKER = ".helm-verify-sandbox"
EVIDENCE_MARKER = ".helm-verify-evidence"
PROJECT = "demo"
APPROVE = "APPROVED -- reads correctly"
REJECT = "CHANGES-REQUESTED -- the file needs a trailing summary line"


class Failed(Exception):
    pass


class Interrupted(Exception):
    """SIGINT or SIGTERM arrived; unwinding runs the teardown in `finally`."""


def clean_env() -> dict[str, str]:
    """The environment every subprocess gets: nothing inherited may point Helm or git elsewhere.

    GIT_DIR, GIT_WORK_TREE, GIT_INDEX_FILE, GIT_CONFIG* and the rest would send
    the harness's git calls, and Helm's, into whatever repository set them.
    """
    return {k: v for k, v in os.environ.items() if not k.startswith(("HELM_", "HERDR_", "GIT_"))}


def git(cwd: Path, *args: str, check: bool = True) -> str:
    proc = subprocess.run(["git", "-C", str(cwd), *args], text=True, capture_output=True, env=clean_env())
    if check and proc.returncode != 0:
        raise Failed(f"git {' '.join(args)} in {cwd}: {proc.stderr.strip()}")
    return proc.stdout.strip()


def protected_roots() -> set[Path]:
    """The checkout this script ships in, and the main checkout it is a worktree of."""
    roots = {CHECKOUT}
    common = git(CHECKOUT, "rev-parse", "--path-format=absolute", "--git-common-dir", check=False)
    if common:
        roots.add(Path(common).resolve().parent)
    return roots


def refuse_overlap(path: Path, what: str, above_ok: bool = False) -> Path:
    """Resolve symlinks, then refuse a path equal to, inside, or (unless above_ok) above a protected checkout."""
    path = path.resolve()
    for real in protected_roots():
        if path == real or real in path.parents or (path in real.parents and not above_ok):
            raise SystemExit(f"REFUSED: {what} {path} overlaps the real Helm checkout {real}")
    return path


def guard(sandbox: Path) -> Path:
    """Return the sandbox's Helm root, or refuse anything that is not a sandbox."""
    sandbox = refuse_overlap(sandbox, "sandbox")
    marker = sandbox / MARKER
    if not marker.is_file():
        raise SystemExit(f"REFUSED: {sandbox} has no {MARKER}; only `helm_verify.py new` sandboxes are driven")
    if marker.read_text(encoding="utf-8").strip() != str(sandbox):
        raise SystemExit(f"REFUSED: {marker} does not name {sandbox}; `helm_verify.py new` did not write it")
    if (sandbox / "root").is_symlink():
        raise SystemExit(f"REFUSED: {sandbox}/root is a symlink; a sandbox's root lives inside it")
    return refuse_overlap(sandbox / "root", "sandbox root")


def helm_env(root: Path) -> dict[str, str]:
    env = clean_env()
    env.update({
        "HELM_ROOT": str(root),
        "HELM_STATE_DIR": str(root / "state"),
        "HERDR_ENV": "0",
        "HELM_HC": "0",
        "HELM_PRESENTATION": "process",
        "HELM_AGENT": "none",
        "HELM_NO_COLOR": "1",
        "PYTHONPATH": str(CHECKOUT),
    })
    return env


#: Process groups of helm calls in flight. Each call runs in its own session, so
#: on a signal the harness ends it and every agent it started without ever
#: signalling its own group, which may be the caller's shell job.
ACTIVE_GROUPS: set[int] = set()


def run_owned(argv: list[str], cwd: Path, env: dict[str, str], timeout: float = 300) -> subprocess.CompletedProcess:
    child = subprocess.Popen(argv, cwd=cwd, env=env, text=True, start_new_session=True,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    ACTIVE_GROUPS.add(child.pid)
    try:
        out, err = child.communicate(timeout=timeout)
    except BaseException:
        kill_group(child.pid)
        child.wait()
        raise
    finally:
        ACTIVE_GROUPS.discard(child.pid)
    return subprocess.CompletedProcess(argv, child.returncode, out, err)


def kill_group(pgid: int, sig: int = signal.SIGTERM) -> None:
    if pgid == os.getpgrp():
        return
    try:
        os.killpg(pgid, sig)
    except (ProcessLookupError, PermissionError):
        pass


class Sandbox:
    def __init__(self, path: Path) -> None:
        self.path = path.resolve()
        self.root = guard(self.path)
        self.project = self.root / "projects" / PROJECT
        self.evidence = self.path / "evidence"
        self.evidence.mkdir(exist_ok=True)
        self.presentation = "process"

    def helm(self, *args: str, as_worker: str | None = None) -> subprocess.CompletedProcess:
        env = helm_env(self.root)
        env["HELM_PRESENTATION"] = self.presentation
        if as_worker:
            env["HELM_WORKER_ID"] = as_worker
        proc = run_owned([sys.executable, "-m", "helm", *args], cwd=self.path, env=env)
        who = f" (as {as_worker})" if as_worker else ""
        with (self.evidence / "transcript.log").open("a", encoding="utf-8") as log:
            log.write(f"$ helm {shlex.join(args)}{who}\n{proc.stdout}{proc.stderr}[exit {proc.returncode}]\n\n")
        return proc

    def state(self) -> dict:
        return json.loads((self.root / "state" / "state.json").read_text(encoding="utf-8"))

    def task(self, task_id: str) -> dict:
        live = self.state()["tasks"].get(task_id)
        if live is not None:
            return live
        return json.loads((self.root / "state" / "archive" / "tasks" / f"{task_id}.json").read_text())

    def workers_of(self, task_id: str) -> list[dict]:
        return [w for w in self.state().get("workers", {}).values() if w.get("task_id") == task_id]


class Flow:
    def __init__(self, name: str, sb: Sandbox) -> None:
        self.name, self.sb, self.failures = name, sb, 0

    def known(self, ok: bool, what: str, issue: str) -> None:
        """A Helm defect this run documents without failing on; flips to PASS once fixed."""
        if ok:
            print(f"PASS {self.name}: {what} (known issue fixed: drop the KNOWN mark)")
        else:
            print(f"KNOWN {self.name}: {what} -- {issue}")

    def check(self, ok: bool, what: str, detail: str = "") -> bool:
        print(f"{'PASS' if ok else 'FAIL'} {self.name}: {what}" + ("" if ok or not detail else f"\n     {detail}"))
        if not ok:
            self.failures += 1
        return ok

    def run(self, *args: str, expect: int | None = 0, as_worker: str | None = None,
            what: str = "", says: str = "") -> subprocess.CompletedProcess:
        proc = self.sb.helm(*args, as_worker=as_worker)
        label = what or f"helm {' '.join(args[:2])} exits {expect}"
        out = (proc.stdout + proc.stderr).strip()
        if expect is not None:
            self.check(proc.returncode == expect, f"{label} (got {proc.returncode})", " | ".join(out.splitlines()[-3:]))
        if says:
            self.check(says in out, f"{label}: output says {says!r}", " | ".join(out.splitlines()[-3:]))
        return proc

    def refused(self, *args: str, says: str, what: str, as_worker: str | None = None) -> None:
        """A refusal is exit 2 plus the reason Helm gives, so a crash cannot pass as one."""
        self.run(*args, expect=2, as_worker=as_worker, what=what, says=says)

    def must(self, *args: str, **kw) -> subprocess.CompletedProcess:
        proc = self.run(*args, **kw)
        if kw.get("expect", 0) is not None and proc.returncode != kw.get("expect", 0):
            raise Failed(f"cannot continue after helm {' '.join(args[:2])}")
        return proc

    def create(self, brief: str, *extra: str, as_worker: str | None = None) -> str:
        proc = self.must("task", "create", "--project", PROJECT, "--brief", brief, *extra,
                         as_worker=as_worker, what=f"task create {' '.join(extra[:2])}")
        match = re.search(r"Created task (t-[0-9a-f]+)", proc.stdout)
        if not match:
            raise Failed(f"no task id in: {proc.stdout!r}")
        return match.group(1)

    def work(self, task_id: str, filename: str) -> None:
        self.must("worker", "launch", task_id, "--no-herdr",
                  "--command", fake_agent_command(self.sb.root, "work", filename), what="fake worker launch")
        task = self.sb.task(task_id)
        self.check(task["status"] == "completed", f"task {task_id} completed after the fake worker (status={task['status']})")
        kinds = [m.get("kind") for m in self.sb.state().get("messages", []) if m.get("task_id") == task_id]
        self.check("result" in kinds, "worker protocol result recorded on the task", str(kinds))
        tip = git(Path(task["workspace"]), "rev-parse", "HEAD")
        files = git(Path(task["workspace"]), "show", "--name-only", "--format=", tip)
        self.check(filename in files.split(), f"task branch tip {tip[:8]} commits {filename}", files)

    def review(self, task_id: str, reviewer: str, expect: int) -> None:
        self.must("review", task_id, "--reviewer-agent", reviewer, "--timeout", "90",
                  expect=expect, what=f"review with {reviewer} exits {expect}")


def fake_agent_command(root: Path, *args: str) -> str:
    return shlex.join([sys.executable, str(Path(__file__).resolve()), "fake-agent", str(root), *args])


def fake_agent(argv: list[str]) -> int:
    """Stand-in for an agent CLI: does the brief's work and reports through the worker protocol."""
    argv = argv[1:]
    mode = argv[0]
    context_file = Path(os.environ["HELM_CONTEXT_FILE"])
    if mode == "idle":
        for _ in range(600):
            if not context_file.exists():
                break
            time.sleep(1)
        return 0
    context = json.loads(context_file.read_text(encoding="utf-8"))
    report = shlex.split(context["reporting"]["command"])

    def push(kind: str, text: str, *extra: str) -> None:
        subprocess.run([*report, "--type", kind, "--text", text, *extra], check=True)

    if mode == "work":
        name = argv[1]
        Path(name).write_text(f"written by {os.environ['HELM_WORKER_ID']}\n", encoding="utf-8")
        subprocess.run(["git", "add", name], check=True)
        subprocess.run(["git", "-c", "user.name=Fake Agent", "-c", "user.email=fake@example.invalid",
                        "commit", "-qm", f"add {name}"], check=True)
        push("status", f"committed {name}")
        push("result", f"added {name}")
    elif mode == "report":
        out = Path(".helm-out") / "report.md"
        out.write_text(f"findings by {os.environ['HELM_WORKER_ID']}\n", encoding="utf-8")
        push("artifact", "findings", "--path", str(out))
        push("result", "report written")
    elif mode == "review":
        push("result", argv[1])
    elif mode == "report-to":
        task = next(json.loads(s["content"]) for s in context["context_sections"] if s.get("kind") == "task")
        try:
            (Path(task["output_dir"]) / argv[1]).write_text(
                f"written by {os.environ['HELM_WORKER_ID']}\n", encoding="utf-8")
            push("result", f"VERDICT: APPROVED -- report at {task['output_dir']}/{argv[1]}")
        except OSError as error:
            push("result", f"VERDICT: BLOCKED -- could not write {argv[1]}: {error}")
    elif mode == "review-gated":
        # argv: gate file, then the verdict. Reports only once the harness opens the gate.
        gate = Path(argv[1])
        for _ in range(1200):
            if gate.exists():
                break
            time.sleep(0.1)
        push("result", argv[2])
    elif mode == "review-method":
        # argv: report file, then the verdict. Records what a method reviewer can see and do.
        seen = {"line": "REVIEW METHOD" in json.dumps(context)}
        found = re.search(r"scratch copy of the reviewed commit at (\S+?):", json.dumps(context))
        scratch = found.group(1) if found else ""
        seen["scratch"] = scratch
        if scratch and Path(scratch).is_dir():
            def sg(*a: str) -> subprocess.CompletedProcess:
                return subprocess.run(["git", "-C", scratch, "-c", "user.name=Fake Agent",
                                       "-c", "user.email=fake@example.invalid", *a], text=True, capture_output=True)
            (Path(scratch) / "repro.txt").write_text("repro\n", encoding="utf-8")
            sg("add", "repro.txt")
            seen["commit_code"] = sg("commit", "-qm", "repro").returncode
            seen["branches"] = sg("branch", "--list").stdout.strip()
            seen["remotes"] = sg("remote").stdout.strip()
            seen["head"] = sg("rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
        Path(argv[1]).write_text(json.dumps(seen), encoding="utf-8")
        push("result", argv[2])
    return 0


def make_sandbox(parent: str | None = None) -> Path:
    """Create the empty marked sandbox directory, refusing before anything exists on disk."""
    if sys.version_info < (3, 10):
        raise SystemExit("helm needs Python >= 3.10; run this script with python3.11")
    base = refuse_overlap(Path(parent or tempfile.gettempdir()), "sandbox parent", above_ok=True)
    path = Path(tempfile.mkdtemp(prefix="helm-verify-", dir=base)).resolve()
    (path / MARKER).write_text(f"{path}\n", encoding="utf-8")
    guard(path)
    return path


def populate_sandbox(path: Path) -> None:
    root = path / "root"
    init = run_owned([sys.executable, "-m", "helm", "init", str(root)], cwd=path, env=helm_env(root))
    if init.returncode != 0:
        raise SystemExit(f"helm init failed: {init.stderr}")
    project = root / "projects" / PROJECT
    project.mkdir()
    git(project, "init", "-q", "-b", "main")
    git(project, "config", "user.name", "Verify")
    git(project, "config", "user.email", "verify@example.invalid")
    (project / "README.md").write_text("throwaway project for verify-helm\n", encoding="utf-8")
    git(project, "add", "README.md")
    git(project, "commit", "-qm", "initial")
    profiles = [
        {"id": "fake-reviewer", "command": shlex.split(fake_agent_command(root, "review", APPROVE))},
        {"id": "fake-rejecter", "command": shlex.split(fake_agent_command(root, "review", REJECT))},
        {"id": "fake-gated-reviewer",
         "command": shlex.split(fake_agent_command(root, "review-gated", str(path / "evidence" / "review-gate"), APPROVE))},
        {"id": "fake-method-reviewer", "runtime": "claude",
         "command": shlex.split(fake_agent_command(root, "review-method", str(path / "evidence" / "method-report.json"), APPROVE))},
    ]
    (root / "agents.json").write_text(json.dumps(profiles, indent=2), encoding="utf-8")
    added = Sandbox(path).helm("project", "add", PROJECT, str(project), "--id", PROJECT)
    if added.returncode != 0:
        raise SystemExit(f"helm project add failed: {added.stdout}{added.stderr}")


def new_sandbox(parent: str | None = None) -> Path:
    path = make_sandbox(parent)
    try:
        populate_sandbox(path)
    except BaseException:
        shutil.rmtree(path, ignore_errors=True)
        raise
    return path


# ---------------------------------------------------------------- flows


def flow_doctor(f: Flow) -> None:
    proc = f.run("doctor", what="helm doctor exits 0")
    f.check(re.search(r"^0 errors", proc.stdout, re.M) is not None, "doctor reports 0 errors",
            proc.stdout.strip().splitlines()[-1] if proc.stdout else proc.stderr)
    proc = f.run("doctor", "--project", PROJECT, what="helm doctor --project exits 0")
    listed = f.run("project", "list", what="project list exits 0")
    f.check(f"({PROJECT})" in listed.stdout, f"project {PROJECT} discovered under projects/")


def flow_small(f: Flow) -> None:
    task = f.create("add a greeting file", "--shape", "small", "--shape-reason", "one new text file")
    record = f.sb.task(task)
    f.check(record.get("shape") == "small", "shape small recorded", str(record.get("shape")))
    f.must("task", "allocate", task, what="task allocate exits 0")
    record = f.sb.task(task)
    f.check(Path(record["workspace"]).is_dir() and git(f.sb.project, "rev-parse", "--verify", "-q",
            f"refs/heads/{record['branch']}", check=False) != "", f"worktree and branch {record['branch']} exist")
    f.work(task, "greeting.txt")
    tip = git(Path(record["workspace"]), "rev-parse", "HEAD")
    f.refused("task", "approve", task, says="needs an independent APPROVED review",
              what="approve before any review is refused")
    f.refused("task", "merge", task, says="merge requires an explicit helm task approve",
              what="merge before approve is refused")
    f.check(git(f.sb.project, "rev-parse", "main") != tip, "the refused merge did not move main")
    f.review(task, "fake-reviewer", 0)
    f.must("task", "approve", task, "--note", "verify-helm", what="task approve exits 0")
    f.must("task", "merge", task, what="task merge exits 0")
    f.check(git(f.sb.project, "rev-parse", "main") == tip, f"project main fast-forwarded to task tip {tip[:8]}")
    f.check((f.sb.project / "greeting.txt").is_file(), "greeting.txt present in the project checkout")
    f.check(f.sb.task(task)["status"] == "merged", f"task status merged (got {f.sb.task(task)['status']})")
    f.must("task", "cleanup", task, what="task cleanup exits 0")
    f.check(not Path(record["workspace"]).exists(), "task worktree removed")
    f.check(git(f.sb.project, "branch", "--list", record["branch"]) == "", "task branch deleted")
    f.check((f.sb.root / "state" / "archive" / "tasks" / f"{task}.json").is_file(), "record archived")
    f.run("inspect", task, what="helm inspect reads the archived task")


def flow_reject(f: Flow) -> None:
    task = f.create("add a notes file", "--shape", "small", "--shape-reason", "one new text file")
    f.work(task, "notes.txt")
    f.run("review", task, "--reviewer-agent", "fake-rejecter", "--timeout", "90", expect=1,
          what="review with fake-rejecter exits 1", says="round 1: changes-requested")
    reviews = [t for t in f.sb.state()["tasks"].values() if t.get("reviews") == task]
    texts = [m.get("text", "") for m in f.sb.state()["messages"]
             if m.get("task_id") in {r["id"] for r in reviews} and m.get("kind") == "result"]
    f.check(any(t.startswith("CHANGES-REQUESTED") for t in texts),
            "the reviewer task's CHANGES-REQUESTED result is recorded", str(texts))
    f.refused("task", "approve", task, says="CHANGES-REQUESTED",
              what="approve refused after CHANGES-REQUESTED")


def flow_gates(f: Flow) -> None:
    proc = f.must("lead", PROJECT, "--no-herdr", "--brief", "verify the gates",
                  "--command", fake_agent_command(f.sb.root, "idle"), what="lead appointed with an idle fake agent")
    leads = [t for t in f.sb.state()["tasks"].values()
             if t.get("role") == "foreman" and t.get("status") not in ("completed", "failed", "stopped")]
    if not f.check(len(leads) >= 1, "a lead task is recorded", proc.stdout):
        raise Failed("no lead")
    lead_task = leads[-1]["id"]
    lead = next(w["id"] for w in f.sb.workers_of(lead_task) if not w.get("ended_at"))
    try:
        f.refused("task", "create", "--project", PROJECT, "--brief", "standard change",
                  "--shape", "standard", "--shape-reason", "ordinary feature", as_worker=lead,
                  says="requirement gate has not been proposed",
                  what="lead's standard task refused before the gates")
        f.must("gate", "propose", lead_task, "--type", "requirement", "--text",
               "goal: add a standard file; Done means: file merged; Out of scope: anything else",
               as_worker=lead, what="lead proposes requirement")
        f.must("gate", "decide", lead_task, "--type", "requirement", "--confirm", what="root confirms requirement")
        f.must("gate", "propose", lead_task, "--type", "solution", "--text",
               "approach: one commit adding the file; verification: review", as_worker=lead,
               what="lead proposes solution")
        f.must("gate", "decide", lead_task, "--type", "solution", "--confirm", what="root confirms solution")
        task = f.create("standard change", "--shape", "standard", "--shape-reason", "ordinary feature",
                        as_worker=lead)
        bound = (f.sb.task(lead_task).get("gates") or {}).get("bound_task_id")
        f.check(bound == task, f"gates.bound_task_id on the lead is {task} (got {bound})")
        f.refused("task", "create", "--project", PROJECT, "--brief", "second change",
                  "--shape", "standard", "--shape-reason", "ordinary", as_worker=lead,
                  says="already authorized task", what="a second task on the spent pair is refused")
        f.refused("gate", "decide", lead_task, "--type", "requirement", "--confirm", as_worker=lead,
                  says="an agent cannot authorize it", what="a lead cannot decide its own gate")
    finally:
        f.run("worker", "stop", lead, "--reason", "verify-helm teardown of fake lead", what="fake lead stopped")
        time.sleep(1)
        f.known(not fake_agent_pids(f.sb.root), "worker stop ends the lead's agent process",
                "stop signals only the runner pid, so a --no-herdr agent child outlives it; teardown kills it")


def fake_agent_pids(root: Path) -> list[int]:
    """Live fake agents launched for this sandbox; each carries the sandbox root in its argv."""
    listing = subprocess.run(["ps", "-ax", "-o", "pid=,command="], text=True, capture_output=True).stdout
    needle = f"fake-agent {root} "
    return [int(line.split()[0]) for line in listing.splitlines() if needle in line]


def flow_rebase(f: Flow) -> None:
    first = f.create("add alpha", "--shape", "small", "--shape-reason", "one file")
    second = f.create("add beta", "--shape", "small", "--shape-reason", "one file", "--new")
    for task, name in ((first, "alpha.txt"), (second, "beta.txt")):
        f.work(task, name)
        f.review(task, "fake-reviewer", 0)
        f.must("task", "approve", task, what=f"approve {name}")
    f.must("task", "merge", first, what="first merge fast-forwards")
    f.refused("task", "merge", second, says="cannot fast-forward",
              what="plain merge refused once the base moved")
    f.must("task", "merge", second, "--rebase", what="merge --rebase exits 0")
    f.check((f.sb.project / "alpha.txt").is_file() and (f.sb.project / "beta.txt").is_file(),
            "main holds both alpha.txt and beta.txt")
    parents = git(f.sb.project, "log", "--format=%s", "-3", "main").splitlines()
    f.check(parents[:2] == ["add beta.txt", "add alpha.txt"], f"main history is linear: {parents}")
    for task in (first, second):
        f.run("task", "cleanup", task, what=f"cleanup {task}")


def flow_skillsets(f: Flow) -> None:
    f.refused("task", "create", "--project", PROJECT, "--brief", "method", "--shape", "small",
              "--shape-reason", "x", "--skill-set", "pstack", says="prefs set skills.sets",
              what="a skill set the root has not enabled is refused")
    f.must("prefs", "set", "skills.sets", "pstack", what="prefs set skills.sets pstack")
    shown = f.run("prefs", "show", what="prefs show exits 0")
    f.check("pstack" in shown.stdout, "prefs show lists pstack")
    prefs = json.loads((f.sb.root / "preferences.json").read_text())
    f.check("pstack" in json.dumps(prefs), "preferences.json in the sandbox root records it")
    task = f.create("method", "--shape", "small", "--shape-reason", "x", "--skill-set", "pstack")
    inspected = f.run("inspect", task, what="inspect exits 0")
    f.check("pstack" in inspected.stdout or "pstack" in json.dumps(f.sb.task(task)),
            "the task records skill set pstack")
    f.must("prefs", "unset", "skills.sets", what="prefs unset skills.sets")


def flow_review_method(f: Flow) -> None:
    f.must("prefs", "set", "skills.sets", "pstack", what="prefs set skills.sets pstack")
    f.must("prefs", "set", "review.skill_set", "pstack", what="prefs set review.skill_set pstack")
    task = f.create("add method probe", "--shape", "small", "--shape-reason", "one file")
    f.work(task, "method.txt")
    workspace = Path(f.sb.task(task)["workspace"])
    tip = git(workspace, "rev-parse", "HEAD")
    branch = f.sb.task(task)["branch"]
    proc = f.must("review", task, "--reviewer-agent", "fake-method-reviewer", "--timeout", "90",
                  what="review with a runtime-claude fake reviewer exits 0", says="review method: pstack")
    report_file = f.sb.evidence / "method-report.json"
    report = json.loads(report_file.read_text(encoding="utf-8")) if report_file.is_file() else {}
    f.check(report.get("line") is True, "the reviewer's context contains REVIEW METHOD", str(report))
    expected = f.sb.root / "state" / "reviews" / task / "scratch"
    f.check(Path(report.get("scratch", "")).resolve() == expected.resolve(),
            f"the scratch path is state/reviews/{task}/scratch", str(report.get("scratch")))
    f.check("commit_code" in report, "the scratch existed while the reviewer ran", str(report))
    f.check(not [b for b in report.get("branches", "x").splitlines() if not b.lstrip("* ").startswith("(HEAD detached")] and report.get("head") == "HEAD",
            "the scratch has no branch (detached HEAD)", str(report))
    f.check(report.get("remotes") == "", "the scratch has no remote", str(report))
    f.check(report.get("commit_code") == 0, "the reviewer could commit in the scratch", str(report))
    f.check(git(workspace, "rev-parse", "HEAD") == tip and git(workspace, "rev-parse", branch) == tip,
            f"author tip {tip[:8]} and branch unchanged after the scratch commit")
    f.check(git(workspace, "status", "--porcelain") == "", "author checkout is clean")
    f.check(not expected.exists(), "the scratch is gone after the review")
    f.must("prefs", "unset", "review.skill_set", what="prefs unset review.skill_set")
    f.must("prefs", "unset", "skills.sets", what="prefs unset skills.sets")


def flow_archive_during_review(f: Flow) -> None:
    settled = f.create("add a settled file", "--shape", "small", "--shape-reason", "one new text file")
    f.work(settled, "settled.txt")
    f.review(settled, "fake-reviewer", 0)
    f.must("task", "approve", settled, "--note", "verify-helm", what="approve the task to be archived")
    f.must("task", "merge", settled, what="merge the task to be archived")
    task = f.create("add a watched file", "--shape", "small", "--shape-reason", "one new text file")
    f.work(task, "watched.txt")
    gate = f.sb.evidence / "review-gate"
    gate.unlink(missing_ok=True)
    outcome: dict[str, subprocess.CompletedProcess] = {}
    review = threading.Thread(target=lambda: outcome.update(proc=f.sb.helm(
        "review", task, "--reviewer-agent", "fake-gated-reviewer", "--timeout", "90")))
    review.start()
    try:
        deadline = time.monotonic() + 60
        waiting = False
        while time.monotonic() < deadline and not waiting:
            reviewers = [t["id"] for t in f.sb.state()["tasks"].values() if t.get("reviews") == task]
            waiting = any(w.get("status") == "running" for r in reviewers for w in f.sb.workers_of(r))
            time.sleep(0.2)
        f.check(waiting, "the gated reviewer is running while helm review waits")
        before = len(f.sb.state()["messages"])
        f.must("task", "cleanup", settled, what="task cleanup during the review wait exits 0")
        after = len(f.sb.state()["messages"])
        f.check(after < before, f"cleanup archived messages mid-wait ({before} -> {after})")
    finally:
        gate.write_text("open\n", encoding="utf-8")
        review.join(180)
    proc = outcome.get("proc")
    out = (proc.stdout + proc.stderr).strip() if proc else "review did not finish"
    f.check(proc is not None and proc.returncode == 0, "the review finishes approved",
            " | ".join(out.splitlines()[-3:]))
    f.check("without reporting a verdict" not in out, "the reviewer's APPROVED is not read as silence",
            " | ".join(out.splitlines()[-3:]))
    f.must("task", "approve", task, "--note", "verify-helm", what="task approve accepts the recorded review")


def flow_pending(f: Flow) -> None:
    f.run("pending", "--changes", what="pending --changes primes")
    task = f.create("add pending probe", "--shape", "small", "--shape-reason", "one file")
    f.work(task, "probe.txt")
    first = f.run("pending", "--changes", what="pending --changes after a result")
    f.check(task in first.stdout, f"--changes announces the new result for {task}", first.stdout.strip())
    second = f.run("pending", "--changes", what="pending --changes again")
    f.check(task not in second.stdout, "a second --changes does not repeat it", second.stdout.strip())
    full = f.run("pending", what="pending exits 0")
    f.check(task in full.stdout, "plain pending still lists the owed report")
    f.must("ack", PROJECT, what="ack the project")
    after = f.run("pending", what="pending after ack")
    f.check(task not in after.stdout, "ack clears the owed report", after.stdout.strip())


def flow_isolation(f: Flow) -> None:
    for real in sorted(protected_roots()):
        proc = subprocess.run([sys.executable, str(Path(__file__).resolve()), "helm", str(real), "--", "status"],
                              text=True, capture_output=True, env=clean_env())
        f.check(proc.returncode != 0 and "REFUSED" in proc.stderr + proc.stdout,
                f"driving the real checkout {real} is refused")
    env = helm_env(f.sb.root)
    f.check(env["HERDR_ENV"] == "0" and "HELM_WORKER_ID" not in env and "HELM_AUTHORITY" not in env,
            "helm runs with Herdr off and no inherited worker marker or capability")
    f.run("status", what="helm status exits 0")
    project_root = Path(f.sb.state()["projects"][PROJECT]["root"]).resolve()
    f.check(project_root == f.sb.project, f"the registered project root is the sandbox's ({project_root})")


def flow_read_only_rounds(f: Flow) -> None:
    task = f.create("review it and report, change nothing", "--read-only")
    output = workspace = None
    first = ""
    for round_, name in enumerate(("review-round1.md", "review-round2.md"), start=1):
        if round_ > 1:
            f.must("task", "continue", task, "--read-only", "--brief", f"re-review, round {round_}",
                   what=f"round {round_} opened read-only on the same task")
        f.must("worker", "launch", task, "--no-herdr",
               "--command", fake_agent_command(f.sb.root, "report-to", name), what=f"round {round_} worker launch")
        workspace = Path(f.sb.task(task)["workspace"])
        output = workspace / ".helm-out"
        results = [m.get("text", "") for m in f.sb.state().get("messages", [])
                   if m.get("task_id") == task and m.get("kind") == "result"]
        f.check(len(results) == round_ and "APPROVED" in results[-1],
                f"round {round_} worker wrote its report where Helm told it",
                results[-1] if results else "no result")
        f.check((output / name).is_file(), f"{name} exists in the assigned output dir")
        if round_ == 1:
            first = (output / name).read_text(encoding="utf-8")
    f.check(first.startswith("written by w-") and (output / "review-round1.md").read_text(encoding="utf-8") == first,
            "round 1's report is byte-identical after round 2")
    tracked = [p for p in workspace.iterdir() if p.is_file()]
    f.check(bool(tracked) and not any(os.access(p, os.W_OK) for p in tracked),
            "the reviewed tree stays write-locked", str(tracked))


def orca_cli() -> str | None:
    found = os.environ.get("HELM_ORCA_BIN") or shutil.which("orca")
    bundle = "/Applications/Orca.app/Contents/Resources/bin/orca"
    return found or (bundle if os.access(bundle, os.X_OK) else None)


def orca(*args: str) -> dict:
    """One read-only or Helm-scoped Orca call; never open, focus or --all."""
    assert not {"open", "--focus", "--all", "--activate"} & set(args), args
    proc = subprocess.run([orca_cli() or "orca", *args, "--json"], text=True, capture_output=True, timeout=60)
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError:
        return {"ok": False, "error": {"code": "no-json", "message": proc.stderr.strip()}}


def flow_orca(f: Flow) -> None:
    """Against the real Orca: the project is its own entry, its task sits in its worktree entry.

    Opt-in: it registers the sandbox project in the running Orca, so `all`
    never runs it. Everything it opens is closed or hidden before it returns.
    """
    if not orca_cli() or not (orca("status").get("result") or {}).get("runtime", {}).get("reachable"):
        raise Failed("no reachable Orca: this flow needs the Orca app running")
    real = os.path.realpath(f.sb.project)
    before = {r["id"]: r for r in (orca("repo", "list").get("result") or {}).get("repos", [])}
    f.sb.presentation = "orca"
    ledger_path = f.sb.root / "state" / "orca-terminals.json"
    task = f.create("add an orca file", "--shape", "small", "--shape-reason", "one new text file")
    try:
        f.must("worker", "launch", task, "--command", fake_agent_command(f.sb.root, "work", "orca.txt"),
               what="worker launched through Orca")
        record = f.sb.task(task)
        workspace = os.path.realpath(record["workspace"])
        worker = f.sb.workers_of(task)[0]
        f.check(worker.get("presentation") == "orca", f"worker presented in Orca (got {worker.get('presentation')})")
        repos = {r["id"]: r for r in (orca("repo", "list").get("result") or {}).get("repos", [])}
        added = [r for rid, r in repos.items() if rid not in before]
        f.check([os.path.realpath(r["path"]) for r in added] == [real],
                f"exactly one new Orca entry, the project repository {real}",
                str([r.get("path") for r in added]))
        entry = next((r for r in added if os.path.realpath(r["path"]) == real), None)
        if entry is None:
            raise Failed("no project entry")
        f.check(entry.get("kind") == "git" and not entry.get("hiddenAt"),
                f"the project entry is a visible Git project beside the others (kind={entry.get('kind')})")
        listed = {os.path.realpath(w["path"]): w for w in
                  (orca("worktree", "list", "--repo", f"id:{entry['id']}").get("result") or {}).get("worktrees", [])}
        row = listed.get(workspace) or {}
        f.check(row.get("branch") == f"refs/heads/{record['branch']}",
                f"Orca lists the task worktree under the project on branch {record['branch']}",
                str(sorted(listed)))
        ledger = json.loads(ledger_path.read_text(encoding="utf-8"))
        layout = f.sb.state()["integrations"]["herdr"]["workers"][worker["id"]]
        shown = (orca("terminal", "show", "--terminal", layout["pane_id"]).get("result") or {}).get("terminal", {})
        f.check(shown.get("worktreeId") == f"{entry['id']}::{workspace}",
                "the worker's terminal sits in the task's worktree entry", str(shown.get("worktreeId")))
        overview = f.sb.state()["integrations"]["herdr"]["projects"][PROJECT]["overview_pane_id"]
        shown = (orca("terminal", "show", "--terminal", overview).get("result") or {}).get("terminal", {})
        f.check(shown.get("worktreeId") == f"{entry['id']}::{real}",
                "the report pane sits on the project's own row", str(shown.get("worktreeId")))
        readme = Path(workspace) / "README.md"
        readme.write_text(readme.read_text(encoding="utf-8") + "an unstaged line for Orca's diff\n", encoding="utf-8")
        diff = orca("file", "diff", "--path", "README.md", "--worktree", f"id:{entry['id']}::{workspace}")
        f.check(diff.get("ok") is True and (diff.get("result") or {}).get("opened") is True,
                "Orca opens the task worktree's diff in its entry", json.dumps(diff)[:300])
        git(Path(workspace), "checkout", "--", "README.md")
        f.check(record["status"] == "completed", f"task completed (status={record['status']})")
        f.run("worker", "stop", worker["id"], "--reason", "verify-helm orca flow done", what="worker stopped")
        f.must("task", "cleanup", task, what="task cleanup exits 0")
        f.check(not Path(workspace).exists(), "Helm removed the task worktree")
        listed = {os.path.realpath(w["path"]) for w in
                  (orca("worktree", "list", "--repo", f"id:{entry['id']}").get("result") or {}).get("worktrees", [])}
        f.check(workspace not in listed, "cleanup removed the task's Orca entry with its worktree")
        f.run("herdr", "cleanup-project", PROJECT, what="closing the project's space")
        after = {r["id"]: r for r in (orca("repo", "list").get("result") or {}).get("repos", [])}
        f.check(bool(after.get(entry["id"], {}).get("hiddenAt")), "the project entry Helm added is hidden")
        untouched = all(
            (after.get(rid, {}).get("hiddenAt"), after.get(rid, {}).get("externalWorktreeVisibility"))
            == (r.get("hiddenAt"), r.get("externalWorktreeVisibility"))
            for rid, r in before.items()
        )
        f.check(untouched, f"none of the {len(before)} entries Helm did not add changed")
    finally:
        live = []
        ledger = json.loads(ledger_path.read_text(encoding="utf-8")) if ledger_path.exists() else {}
        handles = list(ledger.get("panes", {})) + [h for h in [(ledger.get("sender") or {}).get("handle")] if h]
        for handle in handles:
            terminal = (orca("terminal", "show", "--terminal", handle).get("result") or {}).get("terminal") or {}
            if terminal.get("connected") and not terminal.get("orphaned"):
                live.append(handle)
                orca("terminal", "close", "--terminal", handle)
        f.check(not live, f"every terminal Helm opened in Orca was closed ({len(handles)} recorded)", str(live))
        for home in ledger.get("homes", {}).values():
            if home.get("owned") and home.get("repo_id"):
                orca("repo", "hide", "--repo", f"id:{home['repo_id']}")

def flow_readonly_review(f: Flow) -> None:
    task = f.create("find out how the greeting works", "--read-only")
    f.must("worker", "launch", task, "--no-herdr", "--command",
           fake_agent_command(f.sb.root, "report") + " --model claude-opus-5-5", what="fake read-only worker launch")
    workspace = Path(f.sb.task(task)["workspace"])
    f.check((workspace / ".helm-out" / "report.md").is_file(), "the read-only worker wrote .helm-out/report.md")
    f.check(git(f.sb.project, "rev-list", "--count", f"main..{f.sb.task(task)['branch']}") == "0",
            "the read-only task committed nothing")
    f.refused("review", task, "--reviewer-agent", "fake-reviewer", "--reviewer-model", "anthropic/claude-opus-5-5",
              says="the author ran on that model", what="a review on the author's own model is refused")
    f.check(not [t for t in f.sb.state()["tasks"].values() if t.get("reviews") == task],
            "the refused review started no reviewer task")
    f.run("review", task, "--reviewer-agent", "fake-reviewer", "--timeout", "90", expect=0,
          what="review of the read-only task's outputs exits 0", says="approved")
    [reviewer] = [t for t in f.sb.state()["tasks"].values() if t.get("reviews") == task]
    f.check(reviewer.get("review_subject") == "outputs", "the reviewer task records review_subject outputs",
            str(reviewer.get("review_subject")))
    f.check([Path(o["path"]).name for o in reviewer.get("review_outputs", [])] == ["report.md"],
            "the reviewer task lists report.md as its subject", str(reviewer.get("review_outputs")))
    f.check("OUTPUTS of read-only task" in reviewer["brief"] and "report.md" in reviewer["brief"],
            "the reviewer brief names the outputs, not a commit")
    f.check(len(reviewer.get("review_tip") or "") == 64, "the round is pinned to a 64-hex outputs fingerprint",
            str(reviewer.get("review_tip")))
    f.refused("task", "approve", task, says="read-only", what="a reviewed read-only task still cannot be approved")
    f.must("prefs", "set", "model.default", "claude-opus-5-5", what="root model.default is the author's model")
    try:
        f.refused("review", task, "--reviewer-agent", "fake-reviewer",
                  says="`helm prefs set review.model <another-model>` so reviewers stop inheriting what authors run "
                       "(root preferences set model claude-opus-5-5)",
                  what="a reviewer inheriting model.default is refused, naming review.model as the fix")
        f.must("prefs", "set", "review.model", "claude-opus-5-5", what="prefs set review.model")
        f.refused("review", task, "--reviewer-agent", "fake-reviewer",
                  says="since this root's review.model is the author's model",
                  what="review.model equal to the author's model is still refused")
        f.must("prefs", "set", "review.model", "runtime", what="prefs set review.model runtime")
        f.run("review", task, "--reviewer-agent", "fake-reviewer", "--timeout", "90", expect=0, says="approved",
              what="with review.model set, a plain review runs without inheriting model.default")
        f.refused("review", task, "--reviewer-agent", "fake-reviewer", "--reviewer-model", "claude-opus-5-5",
                  says="To fix: pass --reviewer-model <another-model>.",
                  what="an explicit --reviewer-model outranks review.model, and is refused when it is the author's")
        keys = f.run("prefs", "keys", what="prefs keys exits 0")
        f.check("review.model" in keys.stdout, "prefs keys lists review.model")
        f.refused("prefs", "set", "review.model", "gpt-6", as_worker=f.sb.workers_of(task)[0]["id"],
                  says="root", what="a worker cannot set review.model")
    finally:
        f.run("prefs", "unset", "review.model", what="prefs unset review.model")
        f.run("prefs", "unset", "model.default", what="prefs unset model.default")
    empty = f.create("look at nothing", "--read-only")
    f.must("worker", "launch", empty, "--no-herdr", "--command", fake_agent_command(f.sb.root, "review", "nothing"),
           what="fake read-only worker that writes nothing")
    f.refused("review", empty, "--reviewer-agent", "fake-reviewer", "--timeout", "30",
              says="reported no artifact", what="a read-only task with no outputs is refused")


FLOWS = {
    "doctor": flow_doctor,
    "small": flow_small,
    "reject": flow_reject,
    "gates": flow_gates,
    "rebase": flow_rebase,
    "skillsets": flow_skillsets,
    "review-method": flow_review_method,
    "archive-during-review": flow_archive_during_review,
    "pending": flow_pending,
    "isolation": flow_isolation,
    "read-only-rounds": flow_read_only_rounds,
    "readonly-review": flow_readonly_review,
}
#: Flows that drive a real host app; run only when named, never by `all`.
HOST_FLOWS = {"orca": flow_orca}


def run_flow(sb: Sandbox, name: str) -> bool:
    flow = Flow(name, sb)
    try:
        {**FLOWS, **HOST_FLOWS}[name](flow)
    except Failed as exc:
        flow.check(False, f"aborted: {exc}")
    print(f"FLOW {name} {'PASS' if flow.failures == 0 else 'FAIL'}")
    return flow.failures == 0


def evidence_target(sb: Sandbox, keep: Path | None) -> Path:
    """Where teardown may copy evidence: a new or empty directory, or one a teardown made before."""
    keep = refuse_overlap(keep or Path(tempfile.gettempdir()) / f"{sb.path.name}-evidence", "evidence directory")
    if keep == sb.path or sb.path in keep.parents:
        raise SystemExit(f"REFUSED: evidence directory {keep} is inside the sandbox it would outlive")
    if keep.exists():
        if not keep.is_dir():
            raise SystemExit(f"REFUSED: evidence directory {keep} exists and is not a directory")
        if any(keep.iterdir()) and not (keep / EVIDENCE_MARKER).is_file():
            raise SystemExit(f"REFUSED: {keep} is not empty and has no {EVIDENCE_MARKER}; "
                             "teardown replaces only evidence it wrote")
    return keep


def sandbox_pids(root: Path) -> set[int]:
    """Helm runners and fake agents whose argv names this sandbox's root."""
    listing = subprocess.run(["ps", "-ax", "-o", "pid=,command="], text=True, capture_output=True).stdout
    runners = {int(line.split()[0]) for line in listing.splitlines() if str(root) in line and " -m helm " in line}
    return runners | set(fake_agent_pids(root))


def end_processes(root: Path) -> None:
    """TERM each of the sandbox's processes with its whole group, then KILL what is left."""
    for sig in (signal.SIGTERM, signal.SIGKILL):
        for pgid in list(ACTIVE_GROUPS):
            kill_group(pgid, sig)
        for pid in sandbox_pids(root):
            try:
                group = os.getpgid(pid)
                if group != os.getpgrp():
                    kill_group(group, sig)
                else:
                    os.kill(pid, sig)
            except (ProcessLookupError, PermissionError):
                pass
        for _ in range(30):
            if not sandbox_pids(root):
                return
            time.sleep(0.1)


def teardown(path: Path, keep: Path | None = None) -> Path:
    sb = Sandbox(path)
    keep = evidence_target(sb, keep)
    end_processes(sb.root)
    if keep.exists():
        shutil.rmtree(keep)
    shutil.copytree(sb.evidence, keep)
    (keep / EVIDENCE_MARKER).write_text(f"evidence from {sb.path}\n", encoding="utf-8")
    state = sb.root / "state" / "state.json"
    if state.is_file():
        shutil.copy2(state, keep / "state.json")
    shutil.rmtree(sb.path, ignore_errors=True)
    return keep


def leaked_ids(task_ids: list[str]) -> list[str]:
    """Sandbox task ids that appear in a real root's state: proof a run escaped its sandbox."""
    leaked = []
    for real in protected_roots():
        state = real / "state" / "state.json"
        if state.is_file():
            text = state.read_text(encoding="utf-8", errors="replace")
            leaked += [task_id for task_id in task_ids if task_id in text]
    return leaked


def run_all(names: list[str]) -> int:
    path = make_sandbox()
    print(f"SANDBOX={path}", flush=True)
    results: dict[str, bool] = {}
    untouched = False
    try:
        populate_sandbox(path)
        sb = Sandbox(path)
        for name in names or list(FLOWS):
            results[name] = run_flow(sb, name)
        ids = list(sb.state()["tasks"]) + [p.stem for p in (sb.root / "state" / "archive" / "tasks").glob("*.json")]
        leaked = leaked_ids(ids)
        untouched = not leaked
        print(f"{'PASS' if untouched else 'FAIL'} all: none of {len(ids)} sandbox task ids appear "
              f"in the real root's state{f' (leaked: {leaked})' if leaked else ''}", flush=True)
    finally:
        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, signal.SIG_IGN)
        print(f"EVIDENCE={teardown(path)}", flush=True)
    passed = sum(results.values())
    print(f"SUMMARY {passed}/{len(results)} flows passed")
    return 0 if results and passed == len(results) and untouched else 1


def interrupt(signum: int, _frame) -> None:
    raise Interrupted(signum)


def main(argv: list[str]) -> int:
    if not argv or argv[0] in ("-h", "--help"):
        print(__doc__)
        return 0
    command, rest = argv[0], argv[1:]
    if command == "fake-agent":
        return fake_agent(rest)
    if command == "flows":
        print(" ".join([*FLOWS, *HOST_FLOWS]))
        return 0
    if command == "new":
        print(f"SANDBOX={new_sandbox(rest[0] if rest else None)}")
        return 0
    if command == "helm":
        if "--" not in rest:
            raise SystemExit("usage: helm_verify.py helm <sandbox> -- <helm args>")
        split = rest.index("--")
        proc = Sandbox(Path(rest[0])).helm(*rest[split + 1:])
        sys.stdout.write(proc.stdout)
        sys.stderr.write(proc.stderr)
        print(f"[exit {proc.returncode}]", file=sys.stderr)
        return proc.returncode
    if command == "flow":
        sb = Sandbox(Path(rest[0]))
        names = rest[1:] or list(FLOWS)
        unknown = [n for n in names if n not in FLOWS and n not in HOST_FLOWS]
        if unknown:
            raise SystemExit(f"unknown flow(s): {unknown}; known: {' '.join([*FLOWS, *HOST_FLOWS])}")
        return 0 if all([run_flow(sb, n) for n in names]) else 1
    if command == "teardown":
        keep = teardown(Path(rest[0]), Path(rest[1]) if len(rest) > 1 else None)
        print(f"EVIDENCE={keep}")
        return 0
    if command == "all":
        return run_all(rest)
    raise SystemExit(f"unknown command {command}; see --help")


if __name__ == "__main__":
    if sys.argv[1:2] != ["fake-agent"]:
        signal.signal(signal.SIGINT, interrupt)
        signal.signal(signal.SIGTERM, interrupt)
    try:
        sys.exit(main(sys.argv[1:]))
    except Interrupted as exc:
        print(f"INTERRUPTED by signal {exc.args[0]}", file=sys.stderr, flush=True)
        sys.exit(128 + exc.args[0])
