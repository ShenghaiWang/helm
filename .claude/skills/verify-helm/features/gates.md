# Requirement and solution gates

A task lead may start one state-changing task only after the commander
confirms its requirement and solution proposals; the confirmed pair is spent
on that one task.

## Sub-features

- `refuse-ungated`: a lead's standard task is refused before any proposal.
- `propose`: `gate propose <lead-task> --type requirement|solution` as the lead.
- `decide`: `gate decide ... --confirm` as root; refused for the lead itself.
- `bind`: the next task create records `gates.bound_task_id` on the lead task.
- `spent`: a second state-changing task on the same pair is refused.

## How to get to it (user POV)

- `helm lead demo`, `helm gate propose`, `helm gate decide`, `helm task create` run by the lead.

## Driving it with helm_verify.py

Preconditions: a sandbox from `new`.

- Whole journey: `flow <dir> gates`.
- Lead appointment: `helm lead demo --no-herdr --brief "..." --command "<fake-agent> <root> idle"` records a task with `role: foreman` and a live worker.
- Acting as the lead: the flow sets `HELM_WORKER_ID=<lead worker>`; the transcript marks those calls `(as w-...)`.
- Refusal phrases: `requirement gate has not been proposed`, `already authorized task`, `an agent cannot authorize it`.

## Gotchas

- Root-created tasks are never gated; only a lead's are. Driving gates as root proves nothing.
- A small-shaped task skips the gates (the light path); use `--shape standard`.
- `worker stop` on the fake lead leaves its agent process alive (reported `KNOWN`); teardown kills it.
