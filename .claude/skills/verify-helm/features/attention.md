# Attention surface

`helm pending` lists what waits on the commander and is silent when nothing
does; `--changes` prints only what is new since its last call; `helm ack`
marks a project's owed reports as relayed.

## Sub-features

- `changes-once`: a new worker result appears in the next `pending --changes` and not in the one after.
- `owed`: plain `pending` keeps listing the result until acked.
- `ack`: `ack demo` clears it from plain `pending`.

## How to get to it (user POV)

- `helm pending`, `helm pending --changes`, `helm ack <project>`.

## Driving it with helm_verify.py

Preconditions: a sandbox from `new`.

- Whole journey: `flow <dir> pending`.
- By hand: `helm <dir> -- pending --changes` twice after any worker result; the second prints nothing and exits 0.

## Gotchas

- `--changes` remembers what it announced in `root/state/pending-seen.json`; the first call on a busy sandbox prints the backlog, so the flow primes it first.
- Results from reviewer tasks are listed too; match on the task id, not the count.
