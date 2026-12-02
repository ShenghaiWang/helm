# Task-varying skills

## Problem

Domain knowledge is durable: it applies to every task that resolves a domain,
and it changes rarely. A great deal of what a worker actually needs is not
like that. How to run this repository's screenshot harness, the shape of its
migration files, the checklist for its release build — these vary per task,
live in the repository they describe, and would be wrong to promote into a
shared domain pack.

Repositories already carry that material as **skills**: a directory of
`SKILL.md` manifests, each with a name and a description of when to use it.
Some agents load them automatically from their own directory; other agents
start blind to conventions the repository treats as mandatory.

Helm needs to find them, pick the ones this task actually needs, and get them
in front of the worker — without letting a file in a project decide what Helm
is allowed to do.

## Desired behavior

**Discovery** reads the *selected project only*, from two kinds of root:

| Root | Kind | Read for |
| --- | --- | --- |
| `.agents/skills/<id>/SKILL.md` | portable | every runtime |
| `.claude/skills/<id>/SKILL.md` | runtime | the runtime that owns it |

A manifest contributes an `id` (its directory name), and a `name` and
`description` read from YAML frontmatter. Nothing else is interpreted.

**Selection** picks only skills whose declared metadata bears on this task,
and records what was selected, what was not, and why, durably on the task.
"None, because nothing matched" is a recorded outcome, not silence.

**Composition** puts the selection into the worker's context document after
project knowledge and before the task, with an authority boundary stating
that a skill is guidance a worker reads.

**Runtime auto-loading is respected.** When the chosen runtime already loads a
root by convention, Helm names the paths and does not paste the content in;
duplicating it wastes the worker's context and invites the two copies to
disagree. When the runtime cannot see that root, the content is provided
explicitly, bounded.

## Authority

A skill is guidance, never authority. It cannot:

- authorize merge, push, publish, deletion, or any other protected action;
- expand the task's scope or override the brief;
- override Helm core safety, domain guardrails, or project knowledge;
- reach outside its own project.

The composed precedence is therefore: core safety, domain knowledge, domain
guardrails, project knowledge, **skills**, task. Skills sit below everything
that can constrain them and above nothing.

## Skill sets: a per-task working method

Project skills say how *this repository* does a kind of work. A **skill set**
is a published, general-purpose engineering method a worker can follow on any
project, such as an agent plugin of workflow skills. Helm knows three, in
`SKILL_SETS` in `helm/values.py`:

| Set | Entry point | Loads under |
| --- | --- | --- |
| `pstack` | the `/pstack:poteto-mode` skill and the playbook it routes to | `claude` |
| `pocock` | the `mattpocock-skills` plugin's skills that fit, such as `tdd`, `diagnosing-bugs`, `to-spec`, `to-tickets`, `code-review` | `claude` |
| `osmani` | the `agent-skills` plugin's lifecycle skills (`spec-driven-development`, `planning-and-task-breakdown`, `incremental-implementation`, `test-driven-development`, `code-review-and-quality`) and its quality skills (`security-and-hardening`, `accessibility-engineering`, `performance-optimization`) | `claude` |

**A root opts in.** Helm offers none by default. The commander enables the
sets this root may use, for example all three:

```
helm prefs set skills.sets pstack pocock osmani
```

**The task lead chooses per task**, by fit, with `--skill-set
pstack|pocock|osmani|none` on `helm task create` (or `helm task continue`). An
unknown name is refused, and so is a set the root has not enabled. The
error names the `helm prefs set` command that would enable it. `none` records
an explicit "no method" and needs no enabling. The choice is on the task and
in `helm inspect`.

**Composition.** On a runtime that can load the set, the context document
gets a `working-method` section after project skills and before the task. It
is one `WORKING METHOD:` line naming the entry point. On any other runtime the
section is omitted, and the task's `working_method` record says the set was
unavailable on that runtime. A set the root disabled after the task was
created is omitted the same way, with that reason recorded.

**Authority.** A skill set is guidance, like a project skill, and ranks below
it. It cannot authorize a protected action, widen the brief, or change who
approves. Where a set's own instructions say to push, open a PR, merge, ship,
or act without asking, Helm's rules win and the worker reports through Helm
instead. The `osmani` method line says this outright for the plugin's
`/agent-skills:ship` command and `shipping-and-launch` skill.
Helm installs none of these plugins. A root that enables a set is saying it is
installed for the runtime its workers use.

### A review method

A reviewer can work by a set too. Only a set with a review method qualifies,
and today that is `pstack`. Under it the reviewer follows pstack's
`interrogate` and `principle-prove-it-works` skills for the one change: it
tries to break the change, and a finding counts only when a run proves it.
Each finding carries the exact command, its output, and the output the
intent requires. A finding no run proved is dropped, or kept as a NIT marked
unproven that never requests changes. The reviewer runs the project's own
tests for the change and, where the project has a `verify-*` skill under
`.claude/skills/` or `.agents/skills/`, drives the real artifact with it.
The verdict keeps its format, APPROVED or CHANGES-REQUESTED first, and ends
with an `Evidence:` section listing what was run and what it returned. Helm
records it as it records any verdict.

The root sets a default, and a single review can override it:

```
helm prefs set skills.sets pstack
helm prefs set review.skill_set pstack
helm review <task> --skill-set pstack   # or --skill-set none for this one review
```

`review.skill_set` must name a set `skills.sets` enables. Preferences refuse
it otherwise and print the command that would enable it. `--skill-set` is
checked the same way. The method line is `REVIEW METHOD:` in the reviewer's
`working-method` section, and only a reviewer gets it. A worker task with the
same set still gets `WORKING METHOD:`. It is composed only on a runtime that
can load the set. pstack loads under `claude` alone, so a review that the
independence rule sends to another runtime gets no method line, and the
reviewer task's `working_method` record says why. Pin `review.agent claude`
when the authors run elsewhere and every review should prove its findings.

**Scratch copy.** Proving a finding means writing a repro or a failing test,
and the author's checkout is not the place for it. So when the method
applies, Helm makes a standalone repository at `state/reviews/<task>/scratch`
and fetches the reviewed commit into it before the reviewer starts. The method
line names the path. It is not a linked worktree: a worktree shares refs and
config with the author's repository, so `git update-ref` or `git config`
there would reach the author's branch and hooks. The scratch has no branch,
no remote and no worktree registration, so nothing the reviewer does there
leads back and a plain `git push` has nowhere to go. Helm rebuilds it from
empty every round, a kept reviewer's next one included, so nothing the
reviewer left there last round survives: a link planted inside `.git` or a
filter set in its config would otherwise act on another repository the
next time Helm ran git in it. Helm also refuses to follow a link standing in
for the scratch or for `state/reviews/<task>`. It holds tracked files only, with no installed dependencies, build
outputs or submodules. A run that needs those goes read-only against the
author's checkout. Helm deletes the scratch when the review loop ends. A
review killed by a signal never reaches that step, so the next review of the
task starts from a fresh scratch, and `helm task cleanup`, discard and
archive delete one left behind.

The method is decided by the reviewer's runtime, and a configured profile is
judged by the runtime it declares (`"runtime": "claude"`), not by its id.
`helm review` prints `review method: pstack` only when the method reached the
reviewer. When it was requested and left out, it prints
`pstack requested, not applied:` with the reason.

The reviewer's authority is unchanged. It edits, stages and commits nothing
in the author's checkout, its verdict is the same verdict, and
`SKILL_SET_BOUNDARY` still ranks the method below Helm's rules.

## Non-goals

- Helm does not install, enable, scaffold, or write skills. It reads them.
- Helm ships no skill of its own for managed projects to inherit.
  The repository's own `.claude/skills/` holds skills for developing Helm
  itself (`verify-helm`). Discovery reads only the selected project, and a
  Helm root is never a project, so those never reach a worker; the test that
  guards this names each one.
- No skill content is copied into Helm's tracked files or its state; a
  project's skills stay in the project.
- Skills do not participate in the learning-proposal flow. That promotes
  durable domain knowledge, which is the other thing.

## Acceptance criteria

1. Portable and runtime-specific roots are both discovered; a runtime root is
   read only for the runtime that owns it.
2. A skill present in both roots is one skill, with the runtime-specific copy
   preferred for that runtime and the duplication recorded.
3. A malformed, unreadable, or metadata-less manifest is reported as a problem
   and never guessed at.
4. A symlinked skill directory or manifest, or any path escaping the project
   root, is refused.
5. Selection is bounded in count and in bytes, and truncation is stated rather
   than silent.
6. An explicitly pinned skill that does not exist is a reported problem, not
   an empty selection.
7. A denylisted skill is never selected, even when pinned.
8. The selection is visible on the task record, in `helm inspect`, and through
   `helm skills`.
9. The context document carries skills after project knowledge and before the
   task, with the authority boundary text.
10. Discovery for one project never reads another project's files.

## Verification

Unit tests over discovery, precedence, dedupe, path-escape refusal, bounds,
runtime differences, missing/malformed manifests, project isolation, context
ordering, and the CLI surface. No managed-project material in any fixture.

## Open questions

None outstanding. Matching is deliberately conservative and explainable rather
than clever: a driver that wants an exact set pins it.
