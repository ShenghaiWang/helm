# Orca worker terminals

Orca is a desktop terminal and agent app. Helm can use it the way it uses
Herdr: each worker gets a real terminal the commander can open, and nothing
about delegation depends on it. Without a presentation host the worker still
starts through Helm's core process launcher, in the same isolated worktree.

## Which host a session uses

`default_client()` in `helm/herdr.py` decides once per session:

1. `HELM_PRESENTATION=herdr|hc|orca|process`, when set, wins. `process`
   turns every host off. `herdr` still needs a Herdr session (`HERDR_ENV=1`),
   because Herdr's CLI is session-scoped.
2. Inside Herdr (`HERDR_ENV=1` and a `herdr` executable): Herdr.
3. Inside an Orca terminal (`ORCA_TERMINAL_HANDLE` is set; Orca exports it
   in every terminal it starts), with an Orca CLI found and `orca status`
   reporting the runtime reachable: Orca.
4. hc, on its usual opt-in (see [herdr.md](herdr.md#herdr-core-hc)).
5. Otherwise the process launcher.

Being installed is never enough. A test suite or a background job on a
machine with Orca installed never opens a terminal in it.

The CLI is `HELM_ORCA_BIN`, else `orca` on `PATH`, else the app bundle's
`/Applications/Orca.app/Contents/Resources/bin/orca`. Helm never starts
Orca (`orca open`): if it does not answer, the session uses the process
launcher and `helm doctor` says so under `root.orca`. That check also names
which host the session picks and why.

## What Helm uses, and what it never touches

Helm keeps owning its worktrees, so the Orca client (`helm/orca.py`) uses
Orca terminals only. It never creates or removes an Orca worktree, never
launches an Orca agent and never changes Orca's settings. The host interface
it implements, and the decisions behind it, are in
[workbench-hosts.md](workbench-hosts.md).

Orca places every terminal in an entry of its Projects sidebar. Each
project gets its own entry, beside the one Helm runs in: the project's
repository, `projects/<id>`, registered with `orca repo add --kind git` the
first time a space opens and recorded in the ledger as Helm's. Helm then
turns on that entry's outside worktrees (`orca repo set
--external-worktree-visibility show`, a per-entry override, never Orca's
global setting), so every Helm task worktree, `state/worktrees/<id>/<task>`,
is listed under the project with its branch, diff and changes. The space's
report pane sits on the project's own row, and each task's terminals sit in
that task's worktree entry. Helm lists the entry's worktrees before placing
a terminal, because Orca notices a new Git worktree only when asked and can
answer from an earlier look for a few seconds; it waits up to 20 seconds
for a linked worktree an entry should list. A terminal whose worktree Orca
still does not list lands on the project's row.

Helm still creates and removes every task worktree; Orca only lists them.
When Helm removes one at cleanup, Orca drops its entry by itself and the
terminals in it end, so there is nothing to remove in Orca. Deleting a
task's entry in Orca's own UI runs a real `git worktree remove` (Orca keeps
the branch, and refuses a dirty checkout without its force option). Helm
then reads the task's terminals as gone, places nothing there, and `helm
task cleanup` records the checkout as already gone and still sheds its
branch.

A repository the commander already added to Orca is used as it is: never
recorded as Helm's, never changed, hidden or written on. If it does not
show outside worktrees, the task terminals sit on its own row.
`orca.register_projects` (a root preference: `all`, the default, `none`, or
project ids) leaves a project out; such a project keeps the older layout,
one Helm folder, `state/worktrees/<project>`, registered with `orca repo add
--kind folder`.

When Helm closes a project's space it hides the entry it registered (`orca
repo hide`; Orca has no command to remove a project) and shows it again
(`orca repo unhide`) the next time. `HELM_ORCA_WORKTREE` pins a placement
instead, as an Orca selector. Each terminal starts by `cd`-ing into Helm's
own directory for it.

The layout follows Herdr's: one Helm workspace per project, one tab per
ticket, one pane per agent. The workspace and tab are Helm-minted ids
(`ow-…`, `ot-…`), and a pane is the Orca terminal handle (`term_…`), so
`orca terminal read --terminal <pane id>` shows any worker's pane. A second
agent on a ticket is a split of that ticket's terminal.

**Nothing takes focus.** No call passes `--focus`, `--activate` or
`--run-hooks`, and none runs `terminal switch`, `terminal focus` or `open`.
The client refuses those flags and commands before calling Orca, whatever
the caller asks.

## Ownership

Orca terminals carry no labels, so ownership is a ledger:
`state/orca-terminals.json` records each terminal's handle and the
incarnation Orca gave it when Helm created it. The client acts only on a
handle in that ledger whose live incarnation still matches. A terminal the
commander opened is refused, never typed into, renamed or closed. A
workspace or tab is closed one terminal at a time, never with
`terminal close --all`.

A recorded terminal that Orca no longer knows, has exited, or now runs a
different incarnation reads as gone, the same not-found Herdr gives, so a
worker's pid witness marks it orphaned rather than lost.

## Waking, status and the card

A wake is Orca mail, never typed text. `orca orchestration send --to
<terminal>` carries a one-line pointer at the worker's Helm inbox; Orca
types only its own short notice when the agent is idle, and holds the mail
while the agent sits at a prompt that needs a person. Helm reads the
`--full` receipt: `recipient_delivery_held` is reported as `held`, anything
else as `pinged`. The sender is the Orca terminal Helm runs in, else one
long-lived terminal titled "Helm sender" that Helm opens and records. Orca
does not check `--from`, which is one more reason its mail is never
authority. The inbox stays the message of record.

Status is `orca terminal wait --for tui-idle` with a short timeout:
satisfied means idle, a `blockedReason` (such as `agent-trust-workspace`)
means a prompt only a person can answer, a timeout means busy. `helm
pending` lists every worker at such a prompt; Helm never answers it.

On each `helm pending`, Helm also writes what waits on the commander in a
project (a worker's question or blocker, or a prompt that needs a person)
onto that project's Orca card as a comment, moves it to `in-review` and
marks it unread, and clears it back to `in-progress` once nothing waits.
Only an entry Helm registered is ever written on.

## One host per worker

Each worker records its host (`presentation` on the worker and on its
layout record), and its scrubbed environment gets `HELM_PRESENTATION` and
`HELM_ORCA_BIN` (and `HELM_ORCA_WORKTREE` only when the commander pinned
one), so the worker's own `helm worker message` reaches the same Orca and a
lead's workers land in their project's entry. A session presenting through
one host treats another host's records as "cannot tell", never as gone, and
does not open a second space for a project whose space lives elsewhere: that
project's next worker starts through the process launcher. Records written
before hosts were recorded belong to Herdr and hc.
