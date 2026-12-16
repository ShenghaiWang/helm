# Delegation: coordinator, task lead, worker

How work moves from a commander's sentence to a worker's worktree, and who
may do what along the way. Read this before driving a project or changing
`helm route`, `helm lead`, `helm gate` or `helm task create`.

## The coordinator never does the work

The agent started in the Helm root is the **coordinator**. It does not edit,
build, test, or commit project files, and it does not do the research,
writing, or production a request asks for. Every substantive request is done
by a worker agent spawned for that task — one worker per task, in that
project's one Helm-owned Herdr space, in a pane of its ticket's tab (or a tab
of its own when the work has no ticket), reusing the workspace and tabs
recorded in Helm state and creating only what Herdr no longer has. The
coordinator then drives that worker and relays its protocol messages.

"It is only one file" is not an exception; neither is a failed or blocked
worker, which is replaced by a new worker for a new task, not finished by
the coordinator.

Herdr is detected only in a managed session (`HERDR_ENV=1` plus an available
`herdr` executable), or, for Herdr Core, inside an hc terminal or with
`HELM_HC=1` (see [herdr.md](herdr.md#herdr-core-hc)). Orca is detected inside
an Orca terminal that can reach a running Orca (see [orca.md](orca.md)), and
`HELM_PRESENTATION` names a host outright. When none is available, delegation still applies: the
worker is spawned through Helm's core process launcher into the same
isolated task worktree, and only the presentation surface is lost. To spawn
a worker the coordinator discovers runtime and tool capabilities from the
active environment rather than assuming a provider-specific command; if no
runtime exists at all it asks for one and explains the limitation instead of
doing the work itself. See [herdr.md](herdr.md) and
[agent-adapters.md](agent-adapters.md).

What stays with the coordinator: choosing the project, resolving the domain
and composing bounded context, creating the task and worktree, spawning and
driving the worker (or appointing the task lead that drives it), relaying its
messages to the commander, holding the approval gate, and raising learning
proposals. Read-only inspection needed to do those is expected.

## `route` hands one input to one task lead, and returns

```sh
helm route PROJECT "the request, in the commander's own words" [--agent ...] [--model ...] [--no-herdr]
```

This is root Helm's whole job for one piece of commander input: identify the
project, make sure a task lead is live for that request, hand it off, and come
straight back. It never waits on what the lead does with the request — a
missing lead is appointed without waiting, an existing one is handed the text
with a fire-and-forget pane send, and either way the call returns without
sitting on that lead's own work. A busy lead can never delay `route`, for
another project or for another unit of work in the same one.

**Which lead gets it.** `--ticket TICKET-123`, or a tracker id in the request
text, reaches the live lead named for that work — a follow-up belongs to
whoever is already on it. A tracker id that matches no live lead is a new
unit of work: it gets its own lead, named for it, and never another ticket's.
Only a request with no tracker id at all goes to the project's existing lead.
`--new` overrides both and appoints a lead for this request, which is what a
separate unit of work wants.

For an *existing* lead the request is recorded on its task first, always,
and only then does `route` check whether anything is there to send it to.
The order matters. Checking reachability first would let a dead pane's
reconciliation settle the worker to `failed` before the request was written,
silently dropping it while still claiming "recorded". Recording first is safe
because an outbound push never refreshes the worker's own liveness signal:
`last_reported_at` reflects only what the worker itself reported.

What `route` reports depends on what it found:

- **A task lead appointed by this call.** Its agent process was just spawned and
  has no pane ready to receive text, so nothing is sent into one. The output
  says `recorded` and `starting`, never `delivered`; the task lead picks the
  request up when it reads its own status (`lead brief`,
  `helm project status`).
- **An existing lead with a live, provider-confirmed pane.** The text is
  sent into that session, and the output says `[delivered]` only if the send
  itself succeeded (`recorded only; the send itself failed` otherwise). A
  lead driving its work hard and one sitting correctly idle both read
  as reachable.
- **An existing lead with no reachable session** — a plain-process lead
  with no input channel, or a pane the provider says is gone. `route` refuses
  to send into a pane nobody is reading and reports `recorded only`, with the
  request already durably on record. Reconciling a dead pane may settle that
  task lead's worker record to `failed`, in which case the output also says how
  to appoint a replacement (`helm lead PROJECT`); `route` never replaces
  one automatically.

Reporting from the task lead back to root is push-based after this one
hand-off, like any worker's: `status`, `result`, `blocker` and
`approval-needed` through the worker protocol, landing in the project's
status record. Root reads that record; nothing asks a live pane to wait or
poll. See [worker-protocol.md](worker-protocol.md).

## A task lead drives one unit of work

```sh
helm lead PROJECT                      # appoint a task lead
helm lead PROJECT --new --ticket T-1   # a second one, for a separate unit
```

One lead per unit of work, not per project. Two leads answering the same
worker is worse than none and is refused; two leads on two separate units is
the point — they hold independent gate pairs, each worker reports to the lead
that started it, and neither queues behind the other. A lead is named for the
work it leads and ends when that work ends. `helm lead` still works for one
release.

`helm watch` tells you a worker is stalled; somebody still has to answer it,
and that somebody does not have to be the coordinator. A task lead is an agent
started with the project's status record as its brief, and it owns the loops
inside that project: turning a goal into a delegated task, launching the
worker, answering its questions, running `helm review` so an independent
agent cross-checks the change, and reporting the outcome upward.

**Every project gets one automatically.** Any command that starts work —
`helm run`, `helm worker launch`, `helm herdr launch` — appoints the project's
task lead first if nothing is driving. Work the root drives itself is the
exception: a task the root created and launched is recorded `driven_by: root`,
and `driver_resolution` answers `root` for it rather than falling through to
"the project's lead", so neither the launch, nor the watchdog's orphan pass,
nor the PR waker appoints a lead beside the root. The same happens to every
task a lead was driving when the root stands that lead down with
`helm worker stop`: standing the lead down is how the root takes the work
over, and the record says so, or the watchdog would read the work as orphaned
and appoint another lead on every pass. A root that wants to hand such work
off does it with `helm lead` or `helm route`. A project that wants no lead at
all says so in its own file, and that is the whole of what a project may say
on the subject:

```json
{ "foreman": false }
```

Two documents reach a task lead, and the split is deliberate. `FOREMAN_RULES` in
`helm/core.py` is the **boundary**: what a task lead is and what it may never
do. That has to be code, because a domain file cannot be allowed to define
authority. The `driving-delegated-work` domain is the **craft**: how to brief
a worker, when to answer instead of escalating, what a review is worth. It
extends `code-review` and `spec-driven-development`, so the coder/reviewer
independence rules and the rubric for [when a change needs a spec
first](knowledge.md#deciding-when-a-change-needs-a-spec-first) arrive
composed rather than restated.

A task lead's authority is narrower than the coordinator's, and narrower in
code rather than in prose. Every agent Helm starts inherits `HELM_WORKER_ID`,
so `helm` knows who is calling it: approving, merging, pushing, publishing,
deleting, and granting a standing approval are refused for any agent, and
spawning is refused for anything that is not a task lead — delegation is one
level deep. A task lead escalates to the coordinator exactly where the
coordinator escalates to the commander.

A task lead produces no branch, so it is never offered as work to merge and
gets no board card. `helm watch` lists task leads first and calls a broken one
urgent: a stalled worker costs one task, while a stalled lead costs
everything the project was going to do next.

### A dead driver is replaced

Sessions die — the laptop sleeps, the OS reclaims memory, a provider
returns errors for an hour. The watchdog settles a worker that reads as
provably dead on two checks a minute apart, replaces a dead lead with one
that reads the project record and carries on, and appoints a task lead to a
project whose workers are running with nobody to answer them — nobody, not
the root: root-driven work is never orphaned by a lead's absence. Nothing acts
on a stall: a silent worker may be thinking, and killing it on a heuristic
is how a healthy reviewer dies.

### One driver per task

A task lead runs the review loop because its brief says to; a coordinator that
also drives the same task directly runs it too, and both are correct alone.
Started seconds apart they put two reviewers on one worktree and let
whichever finishes first set the verdict. So decide who is driving a task
and stand the other down — `helm worker stop <lead-id>` when the
coordinator takes it, or leave it to the task lead and ask for status. Helm
refuses to start a second reviewer for a task that already has a live one,
and stops a reviewer that has already failed or blocked before launching its
replacement. The refusal is a backstop; the boundary is knowing which of you
is driving.

Within that one task's bounded review loop, keep the author and reviewer
sessions live and send each round back to the same two sessions while their
panes still exist. Never carry either session into another task.

## Tasks that wait on other tasks

`helm task create ... --blocked-by <task-id>` records that a task builds on
another's delivered change. Helm refuses to launch it until every blocker is
merged or PR-merged, because its worktree is cut from the base branch and
cannot build on work that is not in it yet; `helm status` and `helm task
inspect` show what a task waits on. A task lead slices a goal into
independently grabbable tasks, declares what blocks what, and launches
everything unblocked in parallel.

## The requirement and solution gates

A requirement proposal says what done means and what is out of scope, or
the commander is told it does not: `helm gate propose` reports the shortfall
to the task lead, the pending list marks the gate `[thin: …]`, and a decision
that confirms it anyway says so. The check is on the record and
deterministic; whether to confirm, skip or send it back stays the
commander's call.

Before a task lead may launch a state-changing worker, it clears two
commander-decided gates on its own driving task, in order:

```sh
helm gate propose <lead-task> --type requirement --text "goal, scope, exclusions, acceptance evidence"
helm gate decide  <lead-task> --type requirement --confirm   # or --skip; root only
helm gate propose <lead-task> --type solution    --text "approach, boundaries, verification, risks"
helm gate decide  <lead-task> --type solution    --confirm   # or --skip; root only
```

The task lead proposes; only the root (the commander, or a capability the root
configured) may confirm or skip — the same authority boundary that guards
`approval release`. `helm task create` from a task lead refuses a
`worker`-role task for that project until both gates on its lead are decided,
unless the task is `--read-only` (pure investigation that changes nothing) or
shaped `small` (see [the light path](#the-light-path-for-small-work)).
The gates bind a lead, not the root: a task the root creates is never refused
for them. When a lead has a confirmed pair nobody has spent, the root's task
spends it, so the lead cannot launch a second worker on the same green light. A material change to
the requirement invalidates both gates; a material change to the solution
invalidates only the solution gate — propose it again rather than reusing a
stale decision.

A confirmed pair authorizes exactly one *new* state-changing task, not an
open stream of them. The pair is spent on the task that consumes it, and
`helm task inspect <lead-task>` shows which one under
`gates.bound_task_id`. A second, separate `helm task create` for the same
project is refused with "already authorized task …" until the task lead
proposes a gate again and the root reconfirms it — even if the first task's
worker never launched, because spending happens at task creation, so the
binding is always on the record. Proposing a new pair overwrites a confirmed
one that no task has bound yet, and a confirmed gate is bound to the task row
of the lead that proposed it, so replacing that lead discards its decision —
and only its own. Another lead's pair is untouched, because gates are looked up
by caller rather than by project.

The gate does not apply to `helm task continue` on the same task: a
continuation round is the same task asking for another pass, so it rides on
the binding it already holds and does not re-prompt the commander. Every
`continue` call must still say which kind of round it opens — `--read-only`
or `--state-changing` — with no default and no inheritance from the round
before. Leaving it unstated would let a finished read-only investigation
silently continue as state-changing work.

### Amending a spent contract

A reviewer judges the change against the requirement and solution its task
spent. When the commander widens a live task after that — "also merge the
base and answer the PR comments" — the root amends that contract instead of
proposing a whole new pair for work that already has a task:

```sh
helm task amend <task> --text "also merge the base and answer the open PR comments" --confirm   # root only
```

An amendment is appended, never substituted: it is recorded on the task with
its time and the authority that verified it, and every later review round's
brief carries the original contract followed by each amendment in order,
labelled as the commander's. Like `gate decide`, it is refused for a task
lead or a worker, because widening what a reviewer accepts is the
commander's scope decision.

Recording it is not delivering it. The command also hands the amendment to
the live lead that owns the task and to any author session still running on
it, by the same inbox-and-wake path as `helm worker answer`, and prints where
each copy landed. Only live sessions in the task's own project get it. When
nothing is live it says so, and the amendment waits in the record for the
next review round. A merged, failed or blocked task, or one whose worktree
is gone, takes no further round, so it is refused there; reopen a failed or
blocked task first.

## The shape of the change sizes the ceremony

Every task carries a shape, stated by whoever creates it with a one-line
reason: `helm task create --shape small|standard|critical --shape-reason
"..."`. Helm sizes the protocol from it rather than applying all of it to
every change:

| Shape | Review rounds | Effort floor | Evidence before approval |
| --- | --- | --- | --- |
| `small` | exactly 1, required before approval or push | low, author and reviewer | no |
| `standard` (default) | up to 2 | the ordinary ladder | no |
| `critical` | up to 3 | high, author and reviewer | the full suite's exit and case count recorded with `helm task evidence --cases N` for the final tip |

Evidence says what ran, not only how it exited. `helm task evidence <task>
--tip <sha> --command '<suite>' --exit 0 --cases 128` (or `--suite unit=100
--suite e2e=28`) records the count; a green run that ran zero cases is
recorded as such and refused as evidence, because a filter that matches
nothing still exits green. A root that wants every standard change approved
on a counted run, as a critical one is, sets `helm prefs set
evidence.standard require`; `helm doctor --project <id>` warns when a
project's recorded runs ran nothing or never said how many cases ran.

`helm review --rounds` and `--reviewer-effort` override the shape for one
review; an effort named on the task outranks the shape's floor; the worker
is told its task's shape and what it means. The shape is the task lead's
word, so the review checks it against the diff: a change that touches a
migration, auth, tokens, billing, a lock or persistence, or a `small`
change of more than 200 lines, is reported to the reviewer as a shape
mismatch and recorded on the task, and a `small` task the check calls
critical cannot be approved until `helm task shape <task> critical` (or
`standard`, if the finding is wrong) puts it right. The rubric — small for an asset,
a string, a colour token; critical for auth, money, data loss, concurrency,
persistence, a migration, a lock — lives in the `driving-delegated-work`
domain, and the shape follows what the change touches, not how big the diff
looks.

### The light path for small work

A `small` state-changing task skips the requirement and solution gates,
whoever creates it. Skipping is recorded on the task as `gate_waiver` (why,
the shape, who created it — `root` or the lead's worker id — and when), and
`helm task inspect` prints it as `gates skipped`. A lead's small task neither
needs nor spends its pair, so the lead's next standard or critical task still
needs one confirmed pair of its own.

The root's small task also gets no task lead: the root drives it
(`driven_by: root`), so launching its worker appoints nobody beside it. When a
lead already holds a confirmed, unspent pair, the root's task spends that pair
instead and carries no waiver.

What the light path keeps is verification. The worker still runs the
project's suite and reports the result, one independent review still runs on
a different model with the shape-against-diff check, and `helm task approve`
refuses a `small` task until a reviewer has APPROVED its current tip. Merge
needs that approval, and a push or publish request needs the same review.

The waiver stands on the shape, so a re-shape voids it. Once `helm task shape
<task> standard|critical` moves a waived task off `small`, approval, push,
publish and a lead's state-changing `helm task continue` are refused until the
gates it skipped are decided on the task itself:

```sh
helm gate propose <task> --type requirement --text "Done means ... Out of scope ..."
helm gate decide  <task> --type requirement --confirm   # or --skip; root only
helm gate propose <task> --type solution    --text "approach, verification"
helm gate decide  <task> --type solution    --confirm   # or --skip; root only
```

The confirmed pair then becomes the contract later review rounds are judged
against. The void is permanent: re-shaping the task back to `small` does not
discharge the gates it owes.

Growing the change does not keep the waiver. Every review records its shape
check against the exact tip it reviews, and when a `small` task's diff is not
small (a risky path, or more than 200 changed lines) Helm re-shapes the task
itself to the shape the check suggests, with the reason `shape check`. That
voids the waiver like any other re-shape. `helm task approve` refuses a small
or waived task until a shape check exists for the tip being approved ("no
shape check for this tip; run helm review"), and refuses one still shaped
`small` whose check found a mismatch. `helm task merge` re-checks the owed
gates, so raising an approved small task's shape stops its merge until they
are decided.

A project that declines review (`"review": false`) gets no light path. Its
small work would otherwise have neither gates nor a review, so a lead's small
task there needs a confirmed pair like any other, and the root's carries no
waiver.

One limit remains. The check sees size and paths, not substance: a change that
is standard work in kind but stays under 200 lines and off every risky path
passes it. The reviewer of a small task is told so, and asked to name the shape
the change should be and return CHANGES-REQUESTED when it is not small.

The size check is coarse in two more ways. It counts a binary file as 0
changed lines, and it matches risky paths by name, so a risky change under an
unremarkable path, or a large binary, reads as small. The reviewer's shape
finding is the backstop for both. Splitting one standard change into several
small tasks also passes each check alone; Helm accepts that as a residual
risk, and the commander's own approve and merge decisions are the backstop.

"Exactly one review" means one review round per `helm review` run. It is not
one review for the life of the task: every new tip needs its own review before
it can be approved.

A read-only task commits nothing, so `helm review <task>` reviews its outputs
instead: every artifact it reported, plus every file under its worktree's
`.helm-out/`. The round is pinned to a sha256 fingerprint of those paths and
their bytes, the way a code review is pinned to a commit. A file rewritten
after the reviewer read it is a new round, and a read-only task with no
outputs is refused. Use this to have a report or an investigation checked.
Don't start a "verifier" task of your own, because one started that way gets
none of the independence below. Reviewing a read-only task does not make it
deliverable. It still cannot be approved, merged or published.

Every review refuses a reviewer that would run on the model its author ran
on, whatever runtime drives it, because an independent review means a
different model and not merely a different process. That covers a model passed
with `--reviewer-model` and one the reviewer would inherit from the project's
pin or a root default. It also covers a model the reviewer's own launch
command selects. A model neither side names, such as a runtime's own default,
cannot be compared and is not guessed. The commander's `review.model`
preference is the standing reviewer model (see
[runtimes.md](runtimes.md#root-local-operator-preferences)). It keeps a
lead's plain `helm review` from inheriting the author's model, and the
refusal names the flag or preference that resolves it.

Only the root lowers a shape. Any caller may raise one, but a lead or worker
that runs `helm task shape` to a smaller shape is refused, so an agent cannot
re-shape standard work to `small` to waive its own checks; a waiver exists
only when a task is created small. Every protected action (approve, merge,
push, publish, delete) keeps the same root-only authority for a small task as
for any other.

## What a worker may start from

Workers start in their assigned `helm/<project>/<ticket>-<task>` worktree, cut
from a fresh, verified base ([worktrees.md](worktrees.md)); one ticket keeps
one worktree across rounds. Pass the tracker id — `--ticket TICKET-192` — so
it lands in the branch name, where a human looks for it.
