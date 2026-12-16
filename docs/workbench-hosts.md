# Workbench hosts

Helm can show its workers inside an agent workbench: Herdr, hc, Orca, and
later others. A workbench is a pluggable *host*. It presents a worker's
session, says what the agent in it is doing, wakes it, and closes what Helm
opened. Helm stays the authority. Per-task domain and project knowledge,
gates only the commander decides, approvals bound to a branch tip,
independent cross-model review, per-task runtime, model and effort, and the
status record all stay in Helm, whichever host shows the work.

Helm detects the host it runs in. Inside Herdr it uses Herdr, inside Orca it
uses Orca, and otherwise its own process launcher.
`HELM_PRESENTATION=herdr|hc|orca|process` overrides the detection. The
order and its reasons are in [orca.md](orca.md#which-host-a-session-uses).

## The invariant

Helm's inbox and status record are the source of truth. A host only
presents, wakes and mirrors. Nothing arriving through a host can produce
authority: not a message, not a card, not text typed into a worker's
session.

## The interface

`WorkbenchHost` in `helm/hosts.py` is what `HerdrAdapter` drives.

| Verb | Required | What Helm calls |
| --- | --- | --- |
| present | yes | `workspace_create` (one space per project), `tab_create` (one tab per ticket), optional `pane_split` (one pane per agent). Helm controls the command, environment and directory exactly. |
| status | yes | `pane_status`: alive or gone, and when the host knows, `agent_status` (idle, working, blocked) and `blocked_reason`. |
| wake | yes | A native `wake(pane, pointer)` when the host has one, else the typing pair `pane_send_text` + `pane_send_keys("Enter")`. Either way it only points at the Helm inbox. |
| close | yes | `tab_close`, `workspace_close`, optional `pane_close`. Only what Helm recorded opening. |
| mirror_status | no | `mirror_status(workspace, text)` puts what waits on the commander on the host's own card. `""` clears what Helm set. |
| interrupt | no | `pane_send_keys("Escape")`. |
| feedback | no | Not read from the host. A worker's prompt hook records what reached its session (see below). |
| transcript | no | Not used yet. |

`places_in_home = True` marks a host that places terminals only in an entry
registered with it. `workspace_create` then also gets `home=` and `kind=`:
the project's repository (`git`), or, for a project the root left out of
`orca.register_projects`, the project's own Helm worktree folder
(`folder`). Under a repository, the host places each later terminal by its
directory, in the task worktree's own entry.

| Capability | Herdr | Orca |
| --- | --- | --- |
| present | a pane | `orca terminal create --worktree <task worktree entry> --command ... --title ...` |
| status | Herdr's agent hooks | `orca terminal wait --for tui-idle`: satisfied when idle, a `blockedReason` such as `agent-trust-workspace` at a prompt that needs a person, a timeout while busy |
| wake | typing | `orca orchestration send --to <terminal> --from <sender>`, with the receipt read from `--full` |
| mirror_status | none | `orca worktree set --comment ... --workspace-status ... --unread`, and back |
| close | close the pane | `orca terminal close --terminal <handle>` |

## Decisions

| Topic | Decision |
| --- | --- |
| Worktrees | Helm creates and owns them. Never Orca `worktree create` or `rm`, never `orca agent launch`. |
| Surface | Orca terminals, not Orca chat agents, so Helm keeps full control of the command, environment, settings and model. |
| Orca's global status hooks | Allowed in Helm workers, so Orca can show and wake them. |
| Placement | One Orca project entry per project: its repository, registered with `orca repo add --kind git`, recorded as Helm's, with outside worktrees shown on that entry only. Each task's terminals go in the entry Orca lists for the task's Helm worktree; the report pane and the card stay on the project's row. An entry already in the sidebar is used, never recorded as Helm's, never changed, hidden or written on. A project left out of `orca.register_projects` gets one Helm folder entry instead. On release Helm runs `orca repo hide`: Orca has no command to remove a project. `HELM_ORCA_WORKTREE` pins a placement instead. |
| Wake | Orca mail pointing at the Helm inbox. The sender is the Orca terminal Helm runs in (`ORCA_TERMINAL_HANDLE`), else one long-lived "Helm sender" terminal Helm opened and recorded. Orca does not check `--from`, so the sender is a return address and nothing more. |
| Trust prompt | When the host reports a prompt only a person can answer, `helm pending` lists it and the project's card shows it. Helm never answers another agent's menu. Helm already writes a trust entry for each Claude worktree it builds; an opt-in pre-trust beyond that is out of scope. |
| Commander feedback | Recorded automatically as attributed but unverified steering, and promotable by the root. Neither form approves anything. |
| Orca mail and Orca gates | Never authority. The sender is self-asserted. |
| Knowledge | Never installed globally through a host (`orca skills install` would give every project's knowledge to every agent). Per-task composition stays. |
| Host not running | Fall back to the process launcher. Never `orca open`, never take focus. |

## Commander feedback

A Claude worker's composed settings carry a `UserPromptSubmit` hook,
`helm worker feedback <worker>`. Each prompt that reaches the session is
recorded on the task as:

```json
{"source": "pane-input", "author": "unverified-human-surface",
 "task_id": "...", "tip": "<HEAD when it was typed>", "text": "..."}
```

That covers the commander typing into the pane and a workbench's review
comment sent to the agent, which Orca types as a prompt beginning
`File: ... Line: ... User comment: "..."`. The label is plain text anyone
typing could forge, so it proves nothing.

The hook prints nothing and always exits 0, so it never changes or blocks
the prompt. Helm notes its own input first (the launch prompt, an answer
typed into the session, a host's wake notice), and the hook skips those.
Turns-mode workers carry no hook: nothing is typed into a turn.

`helm project status` lists recent records. `helm feedback accept <id>` is
root-only and marks one record as the commander's own words. A verified
record still steers only. No record, verified or not, satisfies
`gate decide`, an approval or a merge. Codex has no composed hook in Helm
yet, so its sessions record nothing.

## What the experiments against real Orca showed

1. Status and wake work. Orca tracked a Claude worker's state, flagged the
   folder-trust prompt as blocked (`agent-trust-workspace` from
   `terminal wait`), held a wake while blocked, and delivered it once the
   agent was idle. The worker read its inbox and replied.
2. A wake to a terminal Orca cannot yet verify returns the warning
   `recipient_delivery_held` in the `--full` receipt. So does a wake to an
   agent at a prompt that needs a person.
3. Orca accepts any `--from` value without checking it.
4. "Send to agent" from Orca's diff view is typed into the worker's prompt,
   not sent as mail.
5. The card mirror works: comment, status column, unread dot, set and
   cleared.
6. `orca repo add` on a path already registered returns the same entry.
   It does not unhide a hidden one, so Helm runs `orca repo unhide` for a
   folder it hid earlier.
7. Terminal mail is not durable. After a terminal closes it cannot be
   woken, and sends fail with `terminal_not_found`. Helm's inbox must stay
   canonical.
8. A Git project entry lists worktrees made outside Orca only when its
   outside worktrees are shown (`repo set --external-worktree-visibility
   show`; new entries inherit Orca's global default, hide). Then any
   worktree Git knows is listed, wherever it lives, with its branch, and
   `orca file diff --worktree <entry>` opens its changes. A worktree added
   later is listed by the next `worktree list --repo`; a terminal placed in
   it before that listing is refused with `selector_not_found`.
9. A task worktree registered as a folder entry instead shows no branch and
   sits apart from its project, so Helm does not use that route.
10. `orca worktree rm` on such an entry runs `git worktree remove`: a clean
    checkout is deleted (the branch kept), a dirty one refused without
    `--force`, and its terminals end. When Helm removes the worktree
    itself, the entry disappears from Orca and its terminals end.

## Adding a new host

Answer each before writing the client:

- Can Helm dictate the exact argv, environment and directory?
- Is a session's handle stable across restarts, and can Helm prove it
  opened it (a label, or an incarnation to record)?
- Is there an idle, working or blocked signal, pushed or polled?
- Is there delivery without typing, with a receipt?
- Is there a readable feedback store with author provenance? Without one,
  the prompt hook is the feedback path.
- Does it auto-load global skills or config, or rewrite agent configs
  globally? Either is an isolation risk.
- Does it push events, or must Helm poll?
- What happens to messages when a session closes or crashes?
- Which of its commands could take focus or reach beyond one session?
  Refuse those in the client, before the call.
