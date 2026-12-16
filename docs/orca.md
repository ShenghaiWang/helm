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
launches an Orca agent, never adds a repo and never changes Orca's settings.

Orca places every terminal in an Orca workspace, and Helm never registers
one. Its terminals go into the workspace of the Orca terminal Helm runs in
(`ORCA_WORKTREE_ID`, also exported by Orca), or the one
`HELM_ORCA_WORKTREE` names as an Orca selector. Each terminal starts by
`cd`-ing into Helm's own directory for it. With no workspace to place into,
the launch falls back to the process launcher.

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

## One host per worker

Each worker records its host (`presentation` on the worker and on its
layout record), and its scrubbed environment gets `HELM_PRESENTATION`,
`HELM_ORCA_BIN` and `HELM_ORCA_WORKTREE`, so the worker's own `helm worker
message` reaches the same Orca. A session presenting through one host
treats another host's records as "cannot tell", never as gone, and does not
open a second space for a project whose space lives elsewhere: that
project's next worker starts through the process launcher. Records written
before hosts were recorded belong to Herdr and hc.

Helm keeps typing into its own worker terminals. It does not use Orca's
orchestration mail.
