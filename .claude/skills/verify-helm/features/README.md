# Helm verification map

The maintained source for verifying Helm's user-facing CLI behaviour. Read
this index, then the feature file for the behaviour you are proving.

## Baseline preconditions

- Python 3.10 or later as `python3.11`; git on `PATH`.
- A sandbox from `python3.11 tools/verify/helm_verify.py new`: a `helm init`
  root, one committed project `demo` on `main`, fake reviewer profiles.
- Every Helm call goes through `helm_verify.py helm <dir> -- ...` or a flow.
  Never drive the checkout's own root.

## Driving conventions

- One flow per feature: `helm_verify.py flow <dir> <name>`. Flows create
  their own tasks, so they run in any order on one sandbox.
- A refusal is proved by exit 2 plus Helm's reason, never by exit != 0 alone.
- Act as an agent with `HELM_WORKER_ID` only through a flow; root commands
  run with no marker.

## Proof and skip reporting

- Report the flow's `PASS`/`FAIL` lines and `<sandbox>/evidence/transcript.log`
  (every argv, stdout, stderr, exit code).
- State proof reads `root/state/state.json` or the task archive; git proof
  reads refs in `root/projects/demo`.
- A `KNOWN` line is a documented Helm defect; report it as such, not as a pass.

## Features

- [Task lifecycle](./task-lifecycle.md) covers create, allocate, worker protocol, review, approve, merge, cleanup and inspect (`small`, `reject`).
- [Requirement and solution gates](./gates.md) covers lead appointment, propose, decide and the one-task binding (`gates`).
- [Merge after the base moved](./merge-rebase.md) covers the fast-forward refusal and `merge --rebase` (`rebase`).
- [Attention surface](./attention.md) covers `pending`, `pending --changes` and `ack` (`pending`).
- [Skill sets](./skill-sets.md) covers `prefs set skills.sets` and `--skill-set` (`skillsets`).
- [Review method](./review-method.md) covers the review skill set and its scratch repository (`review-method`).
