# Task lifecycle

A commander records a task, a worker commits on its isolated branch and
reports, an independent reviewer judges the tip, and the commander approves,
merges and cleans it up.

## Sub-features

- `create`: `task create --shape small|standard|critical` records the shape and reason.
- `allocate`: `task allocate` makes the worktree under `state/worktrees/` and branch `helm/demo/<task>`.
- `protocol`: a worker's `status` and `result` land on the task; the task reaches `completed`.
- `review`: `review --reviewer-agent <profile>` exits 0 on APPROVED, 1 on CHANGES-REQUESTED.
- `approve`: refused without an APPROVED review of the current tip.
- `merge`: refused before approve; fast-forwards `main` after it.
- `cleanup`: removes worktree and branch, archives the record; `inspect` still reads it.

## How to get to it (user POV)

- `helm task create`, `helm task allocate`, `helm worker launch`, `helm review`,
  `helm task approve`, `helm task merge`, `helm task cleanup`, `helm inspect`.

## Driving it with helm_verify.py

Preconditions: a sandbox from `new`.

- Whole journey: `flow <dir> small` and `flow <dir> reject`.
- Worker step by hand: `helm <dir> -- worker launch <task> --no-herdr --command "python3.11 <checkout>/tools/verify/helm_verify.py fake-agent <dir>/root work hello.txt"` prints `Worker w-... [completed]`; `inspect <task>` lists `result: added hello.txt`.
- Approve end state: `root/projects/demo` `main` equals the task branch tip; `state.json` task `status` is `merged`.
- Cleanup end state: no worktree dir, no branch, `root/state/archive/tasks/<task>.json` exists.

## Gotchas

- `worker launch` without `--no-herdr` and with `HERDR_ENV=1` would open a real Herdr tab; the helper forces `HERDR_ENV=0`.
- A small task needs an APPROVED review even for approve, not only merge.
- The reviewer's first word must be `APPROVED` or `CHANGES-REQUESTED` (hyphen).
- `cleanup` refuses a dirty worktree; a fake worker always commits.
