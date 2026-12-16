---
name: verify-helm
description: Drive the real Helm CLI (`python3 -m helm`) end to end in a throwaway Helm root, with fake agents standing in for agent CLIs, and prove behaviour with exit codes, state records and git refs. Use when a Helm change needs runtime proof beyond unit tests, when reviewing a Helm branch, or when asked to verify tasks, gates, reviews, approve, merge, merge --rebase, cleanup, pending or prefs.
---

# verify-helm

Helm's surface is its CLI. This skill drives that CLI as a commander's shell
would, against a sandbox root that `helm init` builds in a temp dir. Every
flow is one command that prints `PASS`/`FAIL` lines and exits 0 or 1, so a
reviewer can rerun exactly what an author ran.

The helper is `tools/verify/helm_verify.py`. It imports nothing from Helm. It
runs `python -m helm` from this checkout as a subprocess for every step.

## Isolation

Read this before anything else. The real root's `state/` holds live tasks.

- Never point Helm at the checkout you are in or at the main checkout it is a
  worktree of. The helper refuses any directory without its
  `.helm-verify-sandbox` marker, and any sandbox whose root overlaps either
  checkout (`REFUSED: ...`, exit 1). The marker names its own sandbox path
  and `root/` may not be a symlink, so a copied or forged marker is refused.
- `new` refuses a parent directory (or `$TMPDIR`) inside either checkout,
  after resolving symlinks, before it creates anything.
- Every Helm call goes through `helm_verify.py helm <sandbox> -- ...`, which
  strips every inherited `HELM_*`, `HERDR_*` and `GIT_*` variable (an
  inherited `GIT_DIR` or `GIT_WORK_TREE` would aim git at another
  repository; the helper's own git calls are stripped the same way) and sets
  `HELM_ROOT=<sandbox>/root`, `HELM_STATE_DIR=<sandbox>/root/state`,
  `HERDR_ENV=0` (no real Herdr workspaces), `HELM_HC=0`,
  `HELM_PRESENTATION=process` (no Orca terminals either), `HELM_AGENT=none`
  (no runtime detection) and `HELM_NO_COLOR=1`. A plain `python3 -m helm` in
  an agent shell inherits `HERDR_ENV=1` and the session's root; do not use it
  here.
- No real agent CLI runs. Workers, the reviewer and the lead are
  `helm_verify.py fake-agent <root> <mode>` processes, launched by Helm itself
  through `worker launch --command`, `lead --command`, and the sandbox's
  `agents.json` profiles `fake-reviewer` and `fake-rejecter`.
- Never run `helm watchdog install` or `helm authority init` in a sandbox.
  The first writes a scheduler entry under your home directory; the second is
  not needed because the sandbox runs on session-role authority.
- Sandboxes are independent. Two can run side by side.

## Launch

Python 3.10 or later is required; `python3` on macOS is often 3.9, so use
`python3.11`. There is nothing to build.

```sh
python3.11 tools/verify/helm_verify.py new      # prints SANDBOX=<dir>
```

Ready means the line `SANDBOX=<dir>` printed and exit 0. The sandbox holds
`root/` (made by `helm init`), `root/projects/demo` (a committed git repo on
`main`, registered with `helm project add`), `root/agents.json` (the two
fake reviewer profiles) and `evidence/`. Every flow runs alone against a
fresh sandbox.
Shell state does not persist between agent tool calls, so repeat the literal
sandbox path in each command.

## Doctor

```sh
python3.11 tools/verify/helm_verify.py flow <dir> doctor
```

Runs `helm doctor` and `helm doctor --project demo` (read-only) and requires
`0 errors` and the project discovered. Expect three warnings on a sandbox:
the root is not a git repo, no runtime is pinned, and no watchdog. Run this
first whenever anything looks off.

## Drive

Each flow is one command against an existing sandbox. Run several by listing
them; run none to run all.

```sh
python3.11 tools/verify/helm_verify.py flows                       # list names
python3.11 tools/verify/helm_verify.py flow <dir> small gates      # chosen flows
python3.11 tools/verify/helm_verify.py all                         # new sandbox, every flow, teardown
python3.11 tools/verify/helm_verify.py all small rebase            # same, chosen flows
```

| Flow | What it proves |
| --- | --- |
| `doctor` | the sandbox root and project pass `helm doctor` |
| `small` | `task create --shape small`, `allocate`, a fake worker's commit and protocol `result`, approve and merge refused before review, `review` APPROVED, `approve`, `merge` fast-forwards `main` to the task tip, `cleanup` removes worktree and branch and archives the record, `inspect` reads the archive |
| `reject` | a `CHANGES-REQUESTED` reviewer makes `review` exit 1, the verdict is recorded on the reviewer task, and `approve` is refused naming it |
| `gates` | a lead (`helm lead --command`) is refused a standard task before gates; `gate propose` as the lead and `gate decide` as root; the task binds `gates.bound_task_id`; a second task on the spent pair is refused; a lead cannot decide its own gate |
| `rebase` | two approved tasks off one base: the second plain `merge` is refused once the base moved, `merge --rebase` lands it, history stays linear |
| `skillsets` | `--skill-set pstack` refused until `prefs set skills.sets pstack`, then recorded on the task; `prefs unset` restores |
| `review-method` | with `skills.sets pstack` and `review.skill_set pstack`, `review` by a fake reviewer whose profile declares runtime claude: its context carries REVIEW METHOD, a scratch repo at `state/reviews/<task>/scratch` exists with no branch and no remote, a commit there leaves the author tip and checkout unchanged, the scratch is gone afterwards, the outcome prints `review method: pstack` |
| `pending` | `pending --changes` announces a new result once and stays silent on the next call; `ack demo` clears plain `pending` |
| `isolation` | the helper refuses both real checkouts; Helm runs with Herdr off and no worker marker; the project registered is the sandbox's |

To drive one command by hand, for a case no flow covers:

```sh
python3.11 tools/verify/helm_verify.py helm <dir> -- task create --project demo --brief "..." --shape small --shape-reason "..."
python3.11 tools/verify/helm_verify.py helm <dir> -- worker launch <task> --no-herdr --command "python3.11 <checkout>/tools/verify/helm_verify.py fake-agent <dir>/root work hello.txt"
python3.11 tools/verify/helm_verify.py helm <dir> -- review <task> --reviewer-agent fake-reviewer --timeout 90
```

It prints Helm's stdout and stderr and `[exit N]`, and exits with Helm's code.
To act as an agent rather than root, a flow passes `HELM_WORKER_ID=<worker>`;
Helm trusts that marker only when no recorded worker is in the caller's
process ancestry, which holds for the helper.

Fake agent modes: `work <file>` writes the file in the task worktree,
commits it, pushes `status` then `result` through the reporting command in
its `HELM_CONTEXT_FILE`; `review "<verdict>"` pushes one `result` whose first
word is `APPROVED` or `CHANGES-REQUESTED`; `idle` sleeps until killed or its
context file disappears.

The feature map in `features/README.md` lists every flow's entry points,
preconditions and gotchas.

## Evidence

- Proof is the action plus the resulting state. Each check reads one of: the
  exit code, a phrase in Helm's own output, a field in
  `root/state/state.json` or `state/archive/tasks/<task>.json`, or a git ref
  in `root/projects/demo` or the task worktree. A refusal must exit 2 and say
  why, so a crash cannot pass as one.
- `<sandbox>/evidence/transcript.log` records every Helm call: the argv, who
  it ran as, stdout, stderr and `[exit N]`.
- `all` also checks that none of the sandbox's task ids appear in the real
  root's `state/state.json`.
- Output lines: `PASS <flow>: <check>`, `FAIL <flow>: <check>` plus the last
  output lines, `KNOWN <flow>: <check> -- <defect>` for a documented Helm
  defect that does not fail the run (it prints PASS with a note once fixed),
  `FLOW <name> PASS|FAIL`, and `SUMMARY n/m flows passed` for `all`.

## Cleanup

```sh
python3.11 tools/verify/helm_verify.py teardown <dir> [<evidence-dir>]
```

Terminates only this sandbox's processes (Helm runners whose argv names the
sandbox root, and fake agents whose argv names it), copies `evidence/` and the
final `state.json` to `<evidence-dir>` (default `$TMPDIR/<sandbox-name>-evidence`),
then removes the sandbox. It prints `EVIDENCE=<dir>`; that directory survives
and carries a `.helm-verify-evidence` marker. An `<evidence-dir>` must be new,
empty, or one an earlier teardown wrote; anything else, a path inside the
sandbox, or one overlapping either checkout is refused before anything is
killed or removed. Each process is ended with its whole process group, then
killed if it lingers.

`all` runs teardown itself, also when it fails or gets SIGINT or SIGTERM: it
prints `SANDBOX=<dir>` (flushed) before any work, tears down in a `finally`,
and exits 130 or 143 on a signal. Run teardown after any other failed run.

## Known Helm behaviour this skill works around

- `helm worker stop` on a plain-process worker signals only the runner pid it
  recorded. The runner forks and `setsid`s, so the agent child survives and is
  reparented to init. The `gates` flow reports this as `KNOWN`; teardown kills
  the orphan.
- `helm review` reads a verdict only from a first word of exactly `APPROVED`
  or `CHANGES-REQUESTED`. `CHANGES REQUESTED` (a space) records
  `review-unavailable`, which also blocks approve but for the wrong reason.
- A protocol-launched worker gets an allowlisted environment with no
  `HELM_ROOT` or `PYTHONPATH`; it must use the reporting command in its
  context file, which pins `--state-dir` and `PYTHONPATH`.
