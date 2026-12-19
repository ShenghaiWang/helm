# Helm

**Hand real work to autonomous agents while authority, knowledge, context
and verification stay explicitly governed.**

Helm lets one person run many software projects through agent CLIs at once.
You say what you want in plain words. Helm gives each piece of work its own
agent, its own git worktree and its own independent reviewer, and asks you
only for the decisions that need a person: what a change is for, how it will
be built, and whether it lands. It is this repository plus an optional `helm`
command. It runs locally, needs no service, and never merges, pushes or
publishes on its own.

## Quickstart

You need:

- Python 3.10 or newer, and git.
- At least one agent CLI on your `PATH`, already logged in:
  [Claude Code](https://claude.com/claude-code),
  [Codex CLI](https://github.com/openai/codex), [Cursor CLI](https://cursor.com),
  [pi](https://pi.dev), [opencode](https://opencode.ai), omp, Devin CLI or
  Antigravity CLI (`agy`). Agents run on your own accounts and bill them.
- Access to at least two models, through one runtime or two. Every change is
  reviewed on a different model than the one that wrote it, and Helm refuses
  a same-model reviewer.
- Optional: the [GitHub CLI](https://cli.github.com), logged in, for
  pull-request delivery, and a workbench host (Herdr or Orca) to see one pane
  per agent.

Then, from a terminal:

1. Clone Helm. The checkout is already a working Helm root.
   There is no Helm installation step and no `helm init`.

   ```sh
   git clone https://github.com/ShenghaiWang/helm.git && cd helm
   ```

2. Give yourself a `helm` command. Every command in this README is written
   as `helm`, and each one is the same as `python3 -m helm` run from the Helm
   root. The simplest way is an alias, which lasts for this terminal only:

   ```sh
   alias helm='python3 -m helm'
   ```

   To have `helm` everywhere, run `python3 -m pip install --editable .`
   inside a virtual environment.

3. Check the root and the agents this machine can start. Both commands
   change nothing.

   ```sh
   helm doctor          # exit 0 means healthy; it names anything to fix
   helm agent check     # which agent CLIs Helm found on PATH
   ```

4. Adopt a project. The source must be a git repository with at least one
   commit. Helm clones it into `projects/<id>`, where the id is the
   directory name (`api` below) unless you pass `--id`. It clones from the
   repository's `origin` remote when it has one, so push first. Your original
   checkout is never touched. `--delivery` sets how finished work lands:
   `local` merges into the clone, `pr` opens a pull request.

   ```sh
   helm domain list                                              # domains you can pick
   helm adopt ~/code/api --domain software-delivery --delivery local
   ```

   Adopt ends by running `helm doctor --project api`. If it reports an
   error, fix what it names before your first task.

5. Start your agent CLI in the Helm root, for example `claude` or `codex`
   run from the `helm` directory. Put differently: start any supported agent
   with this directory as its working root. Claude Code reads `CLAUDE.md`
   and the others read `AGENTS.md`; both lead to the same instructions. That
   agent is now your **coordinator**. It runs `helm` commands for you, so
   allow it shell access when your CLI asks.

## Your first task, step by step

You are the **commander**: the person who decides. The coordinator relays
between you and the agents. Each request gets a **task lead**, an agent that
drives that one piece of work, and the lead starts a **worker** that writes
the code in its own worktree. Every `helm` command below is one you can type
yourself, or ask the coordinator to run once you have said yes.

You will see two kinds of id. The lead's own task (`<lead-task>`, shown as
"foreman task" in some output) holds the gates. The worker's task (`<task>`)
holds the code, and it is the one you approve, merge and clean up.
`helm status` lists every open decision with its task id.

Helm does not wake you while you are away. The coordinator only acts inside
a conversation turn, so check in with `helm pending`, or ask the coordinator
"anything for me?". `helm pending` prints only what waits on you, with clock
time and age, and nothing when nothing does.

1. **Ask for the work.** Tell the coordinator what you want, naming the
   project id:

   ```text
   work on api: add rate limiting to the login route
   ```

   It runs `helm route api "add rate limiting to the login route"`, which
   appoints a task lead and returns at once.

2. **Decide the requirement gate.** The lead writes down what the change is
   for: goal, scope, what is out of scope, and what done means.
   `helm pending` shows a line like
   `GATE waiting: Decide the requirement gate for foreman task <lead-task>: ...`.
   Copy the id from it, read the full proposal with
   `helm inspect <lead-task>`, then decide:

   ```sh
   helm gate decide <lead-task> --type requirement --confirm
   ```

   If the proposal is wrong, do not confirm it. Tell the coordinator what to
   change (or `helm route api "..."`), and the lead proposes again. A
   proposal missing its done or out-of-scope line is marked `[thin: ...]`.
   `--skip` waives a gate on the record; use it only when the gate adds
   nothing, such as an obvious one-line fix.

3. **Decide the solution gate.** The lead then proposes how it will build
   the change: approach, boundaries, verification, risks. Decide it the same
   way:

   ```sh
   helm gate decide <lead-task> --type solution --confirm
   ```

   One confirmed pair authorizes exactly one state-changing task. Nothing
   edits code before both gates are decided. Later rounds on the same task
   reuse that authorization. A task the lead shapes `small` skips both gates
   with a recorded waiver, so you may not see steps 2 and 3 for tiny changes.

4. **Let it run.** The lead cuts a fresh worktree and branch, launches the
   worker, answers its questions, and runs `helm review`: an independent
   reviewer on a different model reads the change, and the rounds go on
   until author and reviewer agree. You do not run the review yourself.

   ```sh
   helm pending     # what waits on you
   helm status      # the whole board
   helm watch       # flags workers that have gone silent
   ```

   If a worker asks something only you can answer, it appears in
   `helm pending`. Reply with `helm worker answer <worker-id> --text "..."`.

5. **Make the delivery decision.** When no driver is left (the lead
   reported, stood down, or the project declined one), Helm records a
   **delivery decision**: read the result with `helm inspect <task>`, then
   choose. You answer it by doing the thing you chose:

   - Merge it locally or open a pull request: step 6.
   - Another round: tell the coordinator what to change. It runs
     `helm task continue <task> --state-changing --brief "..."`.
   - Drop it: `helm task cleanup <task>` (step 7).

   The decision shows in `helm status` and `helm pending`, repeats in
   `helm watch` until answered, and closes itself once the task is merged,
   continued, or cleaned up. A free-text follow-up from
   `helm project action` is never auto-closed. Helm routes the result to the
   lead, the project's overview pane and the durable record before any of
   that runs and a tab is released, and keeps any tab whose outcome reached
   nothing, because that pane is then the only copy.

6. **Approve and merge.** Approval binds to the exact reviewed tip and
   tree. Any change after it needs another review. Use the command that
   matches the project's `--delivery`.

   ```sh
   helm task approve <task>
   helm task merge <task>            # local: fast-forwards the task branch into the base branch of projects/api
   helm task pr <task> --confirm     # pr: pushes the branch and opens a pull request (needs gh)
   ```

   After a local merge the change is on the base branch of `projects/api`,
   whose `origin` is your real remote when the source had one. Push from
   there when you are ready.

7. **Clean up.** Delivery is not finalization. A merged task still holds
   its worktree, its branch and its worker directories, so Helm raises a
   cleanup decision naming what `helm task cleanup <task>` would remove.
   Cleanup deletes a checkout and a branch, so Helm never runs it by itself,
   and the work is not finalized until that approved cleanup decision is
   resolved. Running the command yourself is that approval.

   ```sh
   helm task cleanup <task>
   ```

   To have Helm clean up right after every clean fast-forward merge instead,
   opt in with `helm prefs set cleanup.after_merge auto`.

If something looks stuck, `helm doctor --project api` checks the project and
`helm pending --heal` settles workers whose process is provably gone. See
[docs/delegation.md](docs/delegation.md) for routing and gates and
[docs/delivery.md](docs/delivery.md) for delivery and cleanup.

## Everyday commands

| Command | What it does |
| --- | --- |
| `helm pending` | Only what waits on you. Silent when nothing does. |
| `helm status` | Every active task and every decision waiting on you. |
| `helm route <project> "<text>"` | Hand a request to that project's task lead. `--ticket T` reaches the lead on that work, `--new` appoints another. |
| `helm inspect <task>` | A task's full record, including gate proposals. |
| `helm gate decide <lead-task> --type requirement\|solution --confirm` | Decide a gate (`--skip` to waive it). |
| `helm worker answer <worker-id> --text "..."` | Answer a worker's question. |
| `helm task approve <task>` | Approve the reviewed tip. |
| `helm task merge <task>` | Merge an approved task locally. |
| `helm task cleanup <task>` | Remove a delivered task's worktree and branch. |
| `helm prefs show` / `helm prefs set <key> <value>` | Read or set this machine's preferences. |
| `helm doctor [--project <id>]` | Read-only health check of the root or one project. |
| `helm watch` | Flag workers that have gone silent. |
| `helm ledger` | What each task cost and what review caught. |

## How it works

Five roles:

- **Commander.** You. You own approval and anything irreversible.
- **Coordinator.** The agent started in the Helm root. It picks the project,
  composes context and holds the approval gate. It never edits project files.
- **Task lead.** One per unit of work. It turns a goal into a task, drives
  the worker, and ends when the work does.
- **Worker.** One per task. It works only in its own worktree and reports by
  protocol messages (`status`, `question`, `result`, `blocker`,
  `approval-needed`).
- **Reviewer.** An independent agent on a different model. Helm refuses a
  reviewer on the author's model. `review.model` names the model reviewers
  use.

A task's shape (small, standard or critical) sizes its review rounds, effort
floor and evidence, so a colour change and a migration do not get the same
ceremony. A small task may skip the gate pair with a recorded waiver. An open
pull request is watched, and a red check or new review thread wakes the
task's lead. Text you type into a worker's pane is recorded as unverified
feedback until `helm feedback accept` marks it as yours, and even then it
approves nothing.

Four things stay governed however much the agents do:

- **Authority.** Every protected operation needs an authority only the root
  holds, and an approval binds to the exact revision and tree it was given
  for. See [docs/security.md](docs/security.md) for what this does and does
  not defend against.
- **Knowledge.** Each task's context is composed from core safety rules, one
  domain and one project's own files. Each layer can narrow a choice, never
  widen it.
- **Context.** One project per worker, with its own worktree, branch, agent
  and context document.
- **Verification.** A state-changing task cannot start until both gates are
  decided, and every change is reviewed on a different model than the
  author's.

## Agent runtimes

A worker is an agent CLI. Helm ships launch definitions for `claude` (Claude
Code), `codex` (Codex CLI), `pi`, `opencode`, `cursor` (executable
`cursor-agent`), `omp` (Oh My Pi), `devin` (Devin CLI) and `antigravity`
(executable `agy`) in [`helm/runtimes.py`](helm/runtimes.py). A runtime is
available only when its executable is on `PATH`. A worker runs in its
interactive form inside a Herdr pane or an Orca terminal, and in its print
form otherwise.

```sh
helm agent check                    # which runtimes this machine can start
helm adopt ~/code/api --agent pi    # pin a project's runtime
```

Runtime, model and effort each resolve most specific first: the task, the
project's pin in `.helm/project.json`, `HELM_AGENT` / `HELM_MODEL` /
`HELM_EFFORT`, the root's preferences, and for the runtime alone, the runtime
the coordinator itself runs under. A model comes from the runtime's live
catalogue and is never guessed. A root can restrict a model family to some
runtimes with `helm prefs set model.runtimes.<family> <runtime>`. Details in
[docs/runtimes.md](docs/runtimes.md).

## Root-local operator preferences

Helm ships no operator choices. Your default agent, model, effort and
excluded runtimes live in `preferences.json` at the root, which git ignores.
The repository carries the schema and the CLI and never carries the answers.

```sh
helm prefs show
helm prefs set agent.default claude
helm prefs set agent.exclude codex omp
helm prefs set effort.default medium
helm prefs set review.model <model>     # what reviewers run; never the author's model
```

Every key is enumerated and every value validated, so the file cannot hold a
credential. Only you can write it; a project cannot add or remove an
exclusion. Run `helm prefs keys` for the full list. See
[docs/runtimes.md](docs/runtimes.md#root-local-operator-preferences).

## Workbench hosts: Herdr and Orca

If Helm runs inside the Herdr terminal or the Orca app, it shows one pane per
agent in one Helm-owned space per project. It never adopts or touches a space
or terminal it did not create. Without a host, agents run as plain processes
and you lose only the view. A host presents and wakes workers; it never
carries authority. See [docs/workbench-hosts.md](docs/workbench-hosts.md),
[docs/herdr.md](docs/herdr.md) and [docs/orca.md](docs/orca.md).

## Knowledge: domains, learning, skills

A **domain** is shared know-how in `domains/<id>/knowledge.md` and
`guardrails.md`. Every project that resolves a domain gets it, and a domain
can `extend` another, so a practice is written once. An optional pack is two
files, such as `domains/publishing/knowledge.md` and `guardrails.md`. Helm
records a project's first resolved domain as its default and never guesses
one from a brief.

Knowledge grows from the work. `helm learning teach` applies a rule you state
at once. Recurring review findings and finished tasks become proposals that
you approve with `helm learning triage`. Nothing approves its own knowledge.

A repository's own **skills** (`SKILL.md` files under `.agents/skills/`, or a
runtime's root such as `.claude/skills/`) attach per task. `helm skills
<project>` shows what a project declares and what a brief would select. A
skill is guidance, never authority: it cannot authorize a protected action
or reach outside its project. See [docs/knowledge.md](docs/knowledge.md) and
[docs/skills.md](docs/skills.md).

## Safety boundaries

Helm reads guidance from four layers. Only the first is authority:

| Layer | Lives in | Tracked | Authority |
| --- | --- | --- | --- |
| Shipped product policy | [`helm/policy.py`](helm/policy.py), [`helm/core.py`](helm/core.py), [`helm/cli.py`](helm/cli.py) | yes | the boundary; nothing below can weaken it |
| Shared domain knowledge | `domains/<id>/` | yes | generic guidance a worker reads |
| Project-local knowledge | `projects/<id>/.helm/` | no | one project's conventions; cannot widen scope |
| Root-local operator preferences | `preferences.json` | no | this installation's defaults and restrictions |

The other three can make a choice more specific, never wider. None can
authorize a merge, push, publish or deletion, or carry a credential. Worker
text is data too: it cannot approve, merge or widen a brief.

Projects are strictly isolated. One worker serves one project, and nothing
(workers, worktrees, conversations, findings) is reused across projects. A
request that seems to span projects stops and asks. Your own project
checkout is never edited; every task gets its own worktree cut from a fresh,
verified base.

Tracked Helm files stay generic. They never carry real project names, ticket
histories, branch names, task ids, prices or one commander's dated
decisions. Those belong in ignored `projects/`, `state/` or
`preferences.json`.

Helm has no remote knowledge service, no general policy engine, and no
autonomous merge, push or PR automation.

## Helm root layout

Only placeholder files are tracked. Everything else is local and ignored,
except the shared domain packs allowlisted in `.gitignore`.

```text
<helm-root>/
  AGENTS.md                          # canonical agent entry point (CLAUDE.md links to it)
  projects/<project-id>/             # direct-child, isolated Git repositories
    .helm/project.json               # optional label, domain, agent, model, effort, base-branch, skills
    .helm/knowledge.md               # optional project guidance
  domains/<domain-id>/
    knowledge.md                     # what a worker in this domain should know
    guardrails.md                    # what it must not do
    domain.json                      # optional {"extends": [...]} composition
  state/                             # private Helm state, proposals, task worktrees, evaluation
  agents/<agent-id>/profile.json     # optional advanced profile override
  agents.json                        # optional advanced profile override
  preferences.json                   # optional root-local operator preferences
```

`helm init <other-root>` exists only to create a separate custom root.
Worker automation overrides (`helm run --command`, profiles,
`HELM_WORKER_COMMAND`) and the conventions in
[docs/agent-adapters.md](docs/agent-adapters.md) are advanced inputs, not
prerequisites. See [docs/cli.md](docs/cli.md).

## Running the tests

```sh
python3 -m unittest discover -s tests        # the whole suite, serially (what CI runs)
python3 tools/run_tests.py                   # the same suite sharded across processes
```

More in [docs/cli.md](docs/cli.md#running-the-tests).

## Documentation map

| Read | For |
| --- | --- |
| [docs/delegation.md](docs/delegation.md) | the coordinator, `route`, the task lead, the requirement and solution gates, one driver per task |
| [docs/task-lead.md](docs/task-lead.md) | why the task lead exists, what it owns, how leads are named, how much work runs at once |
| [docs/worker-protocol.md](docs/worker-protocol.md) | worker messages, the inbox and answers, confirmations, `watch`, `stop` |
| [docs/worker-lifecycle.md](docs/worker-lifecycle.md) | the state machine that reconciles a worker's messages with what the OS observed |
| [docs/approvals.md](docs/approvals.md) | the authority boundary, standing grants, a paused task and its release, repair |
| [docs/security.md](docs/security.md) | the threat model: what the boundary defends against, and what it does not |
| [docs/delivery.md](docs/delivery.md) | the delivery decision, local and PR delivery, the PR watch, build outputs, the cleanup gate |
| [docs/worktrees.md](docs/worktrees.md) | the fresh verified base, naming the base branch, one ticket one worktree |
| [docs/knowledge.md](docs/knowledge.md) | bounded domain context, domain chains, learning proposals, skills, when a change needs a spec |
| [docs/skills.md](docs/skills.md) | the skills contract in full, including non-goals |
| [docs/runtimes.md](docs/runtimes.md) | runtime, model and effort selection, family restrictions, `preferences.json` |
| [docs/workbench-hosts.md](docs/workbench-hosts.md) | how Helm places, wakes and mirrors workers, and why a host never carries authority |
| [docs/herdr.md](docs/herdr.md) | Herdr spaces, labels, when a space closes |
| [docs/orca.md](docs/orca.md) | Orca project and task worktree entries, one tab per worker, what Helm never touches |
| [docs/agent-adapters.md](docs/agent-adapters.md) | adapter conventions for a new provider |
| [docs/evaluation.md](docs/evaluation.md) | `helm eval`: replaying closed tickets on three arms, closed-book |
| [docs/doctor.md](docs/doctor.md) | every `helm doctor` check and its JSON |
| [docs/cli.md](docs/cli.md) | installing, `helm adopt`, the preflight, the tests, automation overrides, reporting surfaces |

The safety invariants live in code: [`helm/policy.py`](helm/policy.py) for
the rules every agent inherits, [`helm/core.py`](helm/core.py) for isolation,
state validation, context boundaries and approval immutability, and
[`helm/herdr.py`](helm/herdr.py) and [`helm/orca.py`](helm/orca.py) for
workbench ownership.

## Command index

```text
helm init [ROOT]
helm adopt PATH [--id ID] [--label L] [--delivery local|pr] [--domain D]... [--base-branch B] [--no-lead] [--no-review] [--agent A] [--model M] [--effort E]
helm doctor [--project PROJECT_ID] [--json] [--probe-runtimes]
helm status [--project PROJECT_ID] · pending [--changes] [--heal] · ack PROJECT · ask record|show
helm watch [--silence SECONDS] [--nudge] · watchdog install|run|restart|uninstall
helm route PROJECT TEXT [--agent A] [--model M] [--ticket T] [--new] [--no-herdr]
helm pr watch [--once] [--interval SECONDS]
helm lead PROJECT [--agent A] [--model M] [--effort E] [--command CMD] [--no-herdr] [--new] [--ticket T]
helm gate propose LEAD_TASK --type requirement|solution --text TEXT
helm gate decide LEAD_TASK --type requirement|solution --confirm|--skip [--note N]
helm run PROJECT [TASK] [--domain D] [--agent A] [--model M] [--effort E] [--no-herdr] [--async|--wait]
helm task create --project P --brief TEXT [--read-only] [--shape small|standard|critical] [--shape-reason TEXT] [--ticket T] [--skill-set S] [--blocked-by TASK_ID]... [--base B] [--new] [--adopt-dirty-base]
helm task shape TASK_ID small|standard|critical [--reason TEXT]
helm task amend TASK_ID --text TEXT [--confirm]
helm task evidence TASK_ID --tip SHA --command CMD --exit N [--cases N] [--suite NAME=COUNT]... [--check NAME]
helm task allocate|inspect|continue|reopen|approve|merge|deliver|delivery|pr|pr-status|pr-sync|outcome|cost|provenance TASK_ID
helm task cleanup TASK_ID [--delete-branch]
helm task discard TASK_ID --confirm --note TEXT [--force-dirty]
helm review TASK_ID [--reviewer-agent A] [--reviewer-model M] [--reviewer-effort E] [--skill-set S] [--rounds N] [--timeout SECONDS]
helm worker launch|round|poll|wait|message|report|answer|feedback|inbox|interrupt|action-start|withdraw|reconcile|stop
helm feedback accept FEEDBACK_ID
helm approval grant ACTION --note N [--project P] [--stale-days D] · list|check|revoke|release|repair
helm authority init|status
helm learning teach FACT (--domain D | --project P) [--note N] · mine [--days N] [--dry-run] · triage [--approve IDS] [--reject IDS] [--scope S] · stats
helm learning propose|list|inspect|edit|approve|reject|apply
helm project add|list|status|note|action|resolve|domain|release|remove
helm state stats|archive [--dry-run] [--reconcile] [TASK_ID ...] · tidy [--project P] [--dry-run]
helm domain list · guide DOMAIN_ID · skills PROJECT [--agent A] [--brief TEXT]
helm agent list|check|models · prefs path|show|keys|set|unset|migrate
helm herdr launch|poll|wait|relabel|cleanup|cleanup-project|cleanup-coordinator
helm eval add|list|settings|run|status|checks|judge|sanitize|note|report
helm ledger [--days N] [--project P] [--json]
helm board [--out PATH] [--open] · tail WORKER_ID [-n LINES] · reflect [--hours N] · inspect TASK_ID
```
